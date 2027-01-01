"""Tests for scripts/check-integration-lockfiles.sh on a small repository of its own."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check-integration-lockfiles.sh"


def _integration(root: Path, packages: dict[str, dict[str, str | bool]]) -> Path:
    """Start a repository with one integration, whose lock holds `packages`."""
    integration = root / "hindsight-integrations" / "demo"
    integration.mkdir(parents=True)
    (integration / "package-lock.json").write_text(json.dumps({"packages": {"": {}, **packages}}))
    (root / "scripts").mkdir()
    shutil.copyfile(SCRIPT, root / "scripts" / "check.sh")
    subprocess.run(["git", "init", "-q", root], check=True)
    return integration


def _write_package(directory: Path, name: str) -> None:
    """Write a package that holds only its name."""
    directory.mkdir(parents=True)
    (directory / "package.json").write_text(json.dumps({"name": name}))


def _check(root: Path) -> subprocess.CompletedProcess[str]:
    """Run the check of the repository."""
    script = root / "scripts" / "check.sh"
    return subprocess.run(["bash", script], capture_output=True, text=True)


def _run(
    root: Path, name: str, target: str, *, committed: str | None, own_name: str = "util"
) -> subprocess.CompletedProcess[str]:
    """Check a lock that links `name` to `target`, with a package `own_name` tracked at `committed`."""
    integration = _integration(root, {f"node_modules/{name}": {"resolved": target, "link": True}})
    if committed is not None:
        _write_package(integration / committed, own_name)
        subprocess.run(["git", "-C", root, "add", "-A"], check=True)
    return _check(root)


def test_accepts_a_package_committed_in_the_integration(tmp_path: Path) -> None:
    """A release checkout holds the package, so npm ci can link it."""
    result = _run(tmp_path, "@opencode/util", "compat/util", committed="compat/util")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("name", "target", "committed"),
    [
        ("client", "../../hindsight-clients/typescript", "../../hindsight-clients/typescript"),
        ("client", "compat/../../other", "../other"),
        ("client", "compat/util", None),
        ("client", "compat/util[1]", "compat/util1"),
        ("@vectorize-io/hindsight-client", "compat/util", "compat/util"),
    ],
    ids=["outside", "outside-through-inside", "untracked", "untracked-pattern", "own-package"],
)
def test_refuses_other_links(tmp_path: Path, name: str, target: str, committed: str | None) -> None:
    """These links point at a workspace copy or at files a release checkout lacks."""
    result = _run(tmp_path, name, target, committed=committed)
    assert result.returncode == 1
    assert f"node_modules/{name}" in result.stdout


def test_refuses_an_own_package_behind_an_alias(tmp_path: Path) -> None:
    """A link under another name still leads to a package that belongs on the registry."""
    own_name = "@vectorize-io/hindsight-client"
    result = _run(tmp_path, "client", "compat/util", committed="compat/util", own_name=own_name)
    assert result.returncode == 1
    assert "node_modules/client" in result.stdout


@pytest.mark.parametrize(
    ("linked", "target"),
    [("compat/util/package.json", "outside/package.json"), ("compat/util", "outside")],
    ids=["manifest", "directory"],
)
def test_refuses_a_symlink_to_untracked_files(tmp_path: Path, linked: str, target: str) -> None:
    """Git tracks the symlink, but a release checkout lacks the files behind it."""
    integration = _integration(tmp_path, {"node_modules/client": {"resolved": "compat/util", "link": True}})
    _write_package(tmp_path / "outside", "util")
    link = integration / linked
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path / target)
    subprocess.run(["git", "-C", tmp_path, "add", "hindsight-integrations"], check=True)
    result = _check(tmp_path)
    assert result.returncode == 1
    assert "node_modules/client: (link=true" in result.stdout


def test_checks_dependencies_below_a_linked_package(tmp_path: Path) -> None:
    """A dependency that npm does not hoist is listed below the linked package."""
    nested = "compat/util/node_modules/client"
    packages: dict[str, dict[str, str | bool]] = {
        "compat/util": {},
        "node_modules/util": {"resolved": "compat/util", "link": True},
        nested: {"resolved": "../../hindsight-clients/typescript", "link": True},
    }
    integration = _integration(tmp_path, packages)
    _write_package(integration / "compat" / "util", "util")
    subprocess.run(["git", "-C", tmp_path, "add", "-A"], check=True)
    result = _check(tmp_path)
    assert result.returncode == 1
    assert nested in result.stdout
    assert "    node_modules/util" not in result.stdout


def test_accepts_a_linked_package_in_a_folder_named_like_node_modules(tmp_path: Path) -> None:
    """The package's own entry has no `resolved`; only a folder named exactly node_modules holds dependencies."""
    target = "compat/my_node_modules/util"
    packages: dict[str, dict[str, str | bool]] = {
        target: {},
        "node_modules/util": {"resolved": target, "link": True},
    }
    integration = _integration(tmp_path, packages)
    _write_package(integration / target, "util")
    subprocess.run(["git", "-C", tmp_path, "add", "-A"], check=True)
    result = _check(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
