"""Dependency rules must sit where npm and Renovate really apply them."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _members_with_overrides(root: Path) -> list[str]:
    """Name the workspace members with an overrides block; npm reads only the root's."""
    members = json.loads((root / "package.json").read_bytes())["workspaces"]
    manifests = [path for member in members for path in sorted(root.glob(f"{member}/package.json"))]
    return [
        path.parent.relative_to(root).as_posix() for path in manifests if "overrides" in json.loads(path.read_bytes())
    ]


def _version_limits_lost_on_security_updates(rules: list[dict]) -> list[list[str]]:
    """Name the packages of each allowedVersions rule; Renovate replaces that limit in a security update."""
    return [rule.get("matchPackageNames", []) for rule in rules if "allowedVersions" in rule]


def test_no_workspace_member_has_overrides() -> None:
    """An override outside the root changes nothing but still gets update proposals."""
    assert _members_with_overrides(ROOT) == []


def test_an_override_in_a_member_is_named(tmp_path: Path) -> None:
    """Members listed by path and by pattern are both read."""
    (tmp_path / "package.json").write_text(json.dumps({"workspaces": ["docs", "tools/*"], "overrides": {"a": "1"}}))
    for member, manifest in {"docs": {"overrides": {"a": "1"}}, "tools/x": {"overrides": {}}, "tools/y": {}}.items():
        (tmp_path / member).mkdir(parents=True)
        (tmp_path / member / "package.json").write_text(json.dumps(manifest))
    assert _members_with_overrides(tmp_path) == ["docs", "tools/x"]


def test_renovate_rules_hold_for_security_updates() -> None:
    """Block an update with matchUpdateTypes and enabled: false instead of allowedVersions."""
    rules = json.loads((ROOT / "renovate.json").read_bytes())["packageRules"]
    assert _version_limits_lost_on_security_updates(rules) == []


def test_a_version_limit_is_named() -> None:
    """Only the rule with allowedVersions is reported."""
    rules = [
        {"matchPackageNames": ["tar"], "allowedVersions": "<8.0.0"},
        {"matchPackageNames": ["left"], "matchUpdateTypes": ["major"], "enabled": False},
    ]
    assert _version_limits_lost_on_security_updates(rules) == [["tar"]]


def test_tar_majors_are_disabled_where_tar_is_overridden() -> None:
    """Each package that overrides tar for pacote is covered by one rule, and no other rule names tar."""
    manifests = sorted((ROOT / "hindsight-integrations").glob("*/package.json"))
    overriding = [
        path.relative_to(ROOT).as_posix()
        for path in manifests
        if "tar" in json.loads(path.read_bytes()).get("overrides", {})
    ]
    assert overriding, "no package overrides tar any more: remove the renovate.json rule and this test"
    rules = json.loads((ROOT / "renovate.json").read_bytes())["packageRules"]
    tar_rules = [rule for rule in rules if "tar" in rule.get("matchPackageNames", [])]
    assert [{key: value for key, value in rule.items() if key != "description"} for rule in tar_rules] == [
        {
            "matchManagers": ["npm"],
            "matchFileNames": overriding,
            "matchPackageNames": ["tar"],
            "matchUpdateTypes": ["major"],
            "enabled": False,
        }
    ]
