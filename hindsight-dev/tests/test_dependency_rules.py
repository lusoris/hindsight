"""Dependency rules must sit where npm and Renovate really apply them."""

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _members_with_overrides(root: Path) -> list[str]:
    """Name the workspace members with an overrides block; npm reads only the root's."""
    members = json.loads((root / "package.json").read_bytes())["workspaces"]
    manifests = [path for member in members for path in sorted(root.glob(f"{member}/package.json"))]
    return [
        path.parent.relative_to(root).as_posix() for path in manifests if "overrides" in json.loads(path.read_bytes())
    ]


def _settings_that_lift_a_block(config: dict) -> list[str]:
    """Name each setting in renovate.json that lets a security update past a rule that blocks it.

    Renovate appends one rule per advisory after ours. That rule replaces allowedVersions, and it forces
    every key of vulnerabilityAlerts, so enabled: true there overrides enabled: false here. The family
    preset is a separate file and is not read; it does not set the key.

    Rules are reported whichever package they match: a limit or an enabled: true that is harmless today
    stops being so when an advisory or a blocking rule for that package is added.
    """
    found = [preset for preset in config["extends"] if "enableVulnerabilityAlerts" in preset]
    if config.get("vulnerabilityAlerts", {}).get("enabled") is True:
        found.append("vulnerabilityAlerts.enabled")
    for number, rule in enumerate(config["packageRules"]):
        found += [f"packageRules[{number}].{key}" for key in ("allowedVersions", "force") if key in rule]
        if rule.get("enabled") is True:
            found.append(f"packageRules[{number}].enabled")
    return found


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


def test_no_setting_lifts_a_block_in_a_security_update() -> None:
    """Block an update with matchUpdateTypes and enabled: false, and do not force security updates on."""
    assert _settings_that_lift_a_block(json.loads((ROOT / "renovate.json").read_bytes())) == []


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (
            {"extends": [":enableVulnerabilityAlertsWithLabel(security)"]},
            ":enableVulnerabilityAlertsWithLabel(security)",
        ),
        (
            {"extends": ["default:enableVulnerabilityAlertsWithLabel(security)"]},
            "default:enableVulnerabilityAlertsWithLabel(security)",
        ),
        ({"vulnerabilityAlerts": {"enabled": True}}, "vulnerabilityAlerts.enabled"),
        ({"packageRules": [{"allowedVersions": "<8.0.0"}]}, "packageRules[0].allowedVersions"),
        ({"packageRules": [{"force": {"enabled": True}}]}, "packageRules[0].force"),
        ({"packageRules": [{"matchDepNames": ["tar"], "enabled": True}]}, "packageRules[0].enabled"),
    ],
)
def test_a_setting_that_lifts_a_block_is_named(change: dict, named: str) -> None:
    """A rule that only disables an update is not reported; each of these settings is."""
    config = {
        "extends": ["github>plurano/horistes"],
        "packageRules": [{"enabled": False}],
        "vulnerabilityAlerts": {"enabled": False},
    }
    assert _settings_that_lift_a_block(config) == []
    assert _settings_that_lift_a_block(config | change) == [named]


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
