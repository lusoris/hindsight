"""Tests for scripts/check-integration-lockfiles.sh on a small repository of its own."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check-integration-lockfiles.sh"
NAME = "node_modules/@opencode/util"
TARGET = "compat/opencode-util"
FILES = ("index.js", "package.json")

Packages = dict[str, dict[str, str | bool]]


def _link(name: str = NAME, target: str = TARGET, *, dev: bool = True) -> Packages:
    """The two entries npm writes for a linked package."""
    return {target: {"dev": True} if dev else {}, name: {"resolved": target, "link": True}}


def _write(folder: Path, files: tuple[str, ...]) -> None:
    """Write small files below a folder."""
    folder.mkdir(parents=True, exist_ok=True)
    for file in files:
        (folder / file).write_text("{}")


def _repository(root: Path, packages: Packages, integration: str = "coding-agents") -> Path:
    """Start a repository with one integration, whose lock holds `packages`."""
    directory = root / "hindsight-integrations" / integration
    _write(directory, ())
    (directory / "package-lock.json").write_text(json.dumps({"packages": {"": {}, **packages}}))
    _write(root / "scripts", ())
    shutil.copyfile(SCRIPT, root / "scripts" / "check.sh")
    subprocess.run(["git", "init", "-q", root], check=True)
    return directory


def _check(root: Path) -> subprocess.CompletedProcess[str]:
    """Track every file of the repository and run its check."""
    subprocess.run(["git", "-C", root, "add", "-A"], check=True)
    script = root / "scripts" / "check.sh"
    return subprocess.run(["bash", script], capture_output=True, text=True)


def test_accepts_the_listed_link(tmp_path: Path) -> None:
    """A release checkout holds this package, so npm ci can link it."""
    _write(_repository(tmp_path, _link()) / TARGET, FILES)
    result = _check(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("packages", "integration"),
    [
        (_link(), "demo"),
        (_link(name="node_modules/util"), "coding-agents"),
        (_link(target="compat/other"), "coding-agents"),
        (_link(target="../../hindsight-clients/typescript"), "coding-agents"),
    ],
    ids=["other-integration", "other-name", "other-folder", "outside"],
)
def test_refuses_every_other_link(tmp_path: Path, packages: Packages, integration: str) -> None:
    """Such a link can lead to files that a release checkout or a user lacks."""
    directory = _repository(tmp_path, packages, integration)
    for target in (TARGET, "compat/other", "../../hindsight-clients/typescript"):
        _write(directory / target, FILES)
    result = _check(tmp_path)
    assert result.returncode == 1
    assert "(link=true" in result.stdout


def test_refuses_a_listed_link_that_a_runtime_dependency_needs(tmp_path: Path) -> None:
    """A published package does not carry the folder, so its users would lack it."""
    _write(_repository(tmp_path, _link(dev=False)) / TARGET, FILES)
    result = _check(tmp_path)
    assert result.returncode == 1
    assert f"{NAME}: (accepted link to {TARGET}, but a runtime dependency" in result.stdout


def _assert_names_wrong_files(result: subprocess.CompletedProcess[str], wrong: str) -> None:
    """The report must name the folder and the files, as a new install does not repair them."""
    assert result.returncode == 1
    assert f"{NAME}: (accepted link to hindsight-integrations/coding-agents/{TARGET}, but git" in result.stdout
    assert f"wrong: {wrong})" in result.stdout


@pytest.mark.parametrize(
    ("files", "wrong"),
    [
        ((), "index.js, package.json"),
        (("package.json",), "index.js"),
        (("index.js",), "package.json"),
        ((*FILES, "extra.js"), "extra.js"),
    ],
    ids=["no-folder", "no-code", "no-manifest", "unlisted-file"],
)
def test_refuses_a_package_with_other_files_than_listed(tmp_path: Path, files: tuple[str, ...], wrong: str) -> None:
    """npm ci would link a folder that lacks a file, or one that nobody reviewed."""
    _write(_repository(tmp_path, _link()) / TARGET, files)
    _assert_names_wrong_files(_check(tmp_path), wrong)


def test_refuses_files_that_git_does_not_hold(tmp_path: Path) -> None:
    """Files on this machine alone are missing in a release checkout."""
    _write(_repository(tmp_path, _link()) / TARGET, FILES)
    (tmp_path / ".gitignore").write_text("compat/\n")
    _assert_names_wrong_files(_check(tmp_path), "index.js, package.json")


def test_refuses_a_symlinked_file(tmp_path: Path) -> None:
    """A symlink can lead to a file outside the integration."""
    package = _repository(tmp_path, _link()) / TARGET
    _write(package, ("package.json",))
    _write(tmp_path / "elsewhere", FILES)
    (package / "index.js").symlink_to(tmp_path / "elsewhere" / "index.js")
    _assert_names_wrong_files(_check(tmp_path), "index.js")


def test_refuses_a_symlinked_folder(tmp_path: Path) -> None:
    """Git holds the symlink, not the files behind it."""
    package = _repository(tmp_path, _link()) / TARGET
    _write(package.parent, ())
    _write(tmp_path / "elsewhere", FILES)
    package.symlink_to(tmp_path / "elsewhere")
    _assert_names_wrong_files(_check(tmp_path), "., index.js, package.json")


def test_checks_dependencies_below_a_linked_package(tmp_path: Path) -> None:
    """A dependency that npm does not hoist is listed below the linked package."""
    nested = f"{TARGET}/node_modules/client"
    packages: Packages = {**_link(), nested: {"resolved": "../../hindsight-clients/typescript", "link": True}}
    _write(_repository(tmp_path, packages) / TARGET, FILES)
    result = _check(tmp_path)
    assert result.returncode == 1
    assert nested in result.stdout
    assert f"    {NAME}:" not in result.stdout


def test_skips_the_own_entry_of_a_package_in_a_folder_named_like_node_modules(tmp_path: Path) -> None:
    """A package's own entry has no `resolved`; only a folder named exactly node_modules holds dependencies."""
    _repository(tmp_path, {"compat/my_node_modules/util": {}})
    result = _check(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
