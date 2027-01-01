"""Tests for scripts/check-integration-lockfiles.sh on a small folder of its own."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check-integration-lockfiles.sh"
NAME = "node_modules/@opencode/util"
TARGET = "compat/opencode-util"

Packages = dict[str, dict[str, str | bool]]


def _link(name: str = NAME, target: str = TARGET, *, dev: bool = True) -> Packages:
    """The two entries npm writes for a linked package."""
    return {target: {"dev": True} if dev else {}, name: {"resolved": target, "link": True}}


def _check(root: Path, packages: Packages, integration: str = "coding-agents") -> subprocess.CompletedProcess[str]:
    """Check one integration whose lock holds `packages`."""
    directory = root / "hindsight-integrations" / integration
    directory.mkdir(parents=True)
    (directory / "package-lock.json").write_text(json.dumps({"packages": {"": {}, **packages}}))
    (root / "scripts").mkdir()
    script = root / "scripts" / "check.sh"
    shutil.copyfile(SCRIPT, script)
    return subprocess.run(["bash", script], capture_output=True, text=True)


def test_accepts_the_listed_link(tmp_path: Path) -> None:
    """A release checkout holds this package, so npm ci can link it."""
    result = _check(tmp_path, _link())
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("packages", "integration"),
    [
        (_link(), "demo"),
        (_link(name="node_modules/util"), "coding-agents"),
        (_link(target="compat/other"), "coding-agents"),
        (_link(target="../../hindsight-clients/typescript"), "coding-agents"),
        (_link(dev=False), "coding-agents"),
    ],
    ids=["other-integration", "other-name", "other-folder", "outside", "runtime-dependency"],
)
def test_refuses_every_other_link(tmp_path: Path, packages: Packages, integration: str) -> None:
    """Such a link can lead to files that a release checkout or a user lacks."""
    result = _check(tmp_path, packages, integration)
    assert result.returncode == 1
    assert "(link=true" in result.stdout


def test_checks_dependencies_below_a_linked_package(tmp_path: Path) -> None:
    """A dependency that npm does not hoist is listed below the linked package."""
    nested = f"{TARGET}/node_modules/client"
    result = _check(tmp_path, {**_link(), nested: {"resolved": "../../hindsight-clients/typescript", "link": True}})
    assert result.returncode == 1
    assert nested in result.stdout
    assert f"    {NAME}:" not in result.stdout


def test_skips_the_own_entry_of_a_package_in_a_folder_named_like_node_modules(tmp_path: Path) -> None:
    """A package's own entry has no `resolved`; only a folder named exactly node_modules holds dependencies."""
    result = _check(tmp_path, {"compat/my_node_modules/util": {}})
    assert result.returncode == 0, result.stdout + result.stderr
