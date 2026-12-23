"""Dependency rules must sit where npm and Renovate really apply them."""

import json
from pathlib import Path

import pytest
import yaml
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[2]

# Before adding one, check that a security update still cannot pass a rule with enabled: false.
CHECKED_PRESETS = {"github>plurano/horistes", "helpers:pinGitHubActionDigestsToSemver"}
CHECKED_KEYS = {"$schema", "description", "extends", "forkProcessing", "packageRules"}


def _members_with_overrides(root: Path) -> list[str]:
    """Name the workspace members with an overrides block; npm reads only the root's."""
    members = json.loads((root / "package.json").read_bytes())["workspaces"]
    manifests = [path for member in members for path in sorted(root.glob(f"{member}/package.json"))]
    return [
        path.parent.relative_to(root).as_posix() for path in manifests if "overrides" in json.loads(path.read_bytes())
    ]


def _unchecked_settings(config: dict) -> list[str]:
    """Name each setting in renovate.json that is not known to keep a block in a security update.

    Renovate appends one rule per advisory after ours. That rule replaces allowedVersions, and it forces
    every key of vulnerabilityAlerts, so enabled: true there overrides enabled: false here. Presets can set
    that key too, so this lists what is allowed and names the rest. The family preset is a separate file
    and is not read; it does not set the key.
    """
    found = [f"extends: {preset}" for preset in config["extends"] if preset not in CHECKED_PRESETS]
    found += [key for key in config if key not in CHECKED_KEYS]
    for number, rule in enumerate(config["packageRules"]):
        found += [
            f"packageRules[{number}].{key}"
            for key, value in rule.items()
            if not (key == "description" or key.startswith("match") or (key == "enabled" and value is False))
        ]
    return found


class _StepInputs(BaseModel):
    python_version: str | float | None = Field(default=None, alias="python-version")


class _Step(BaseModel):
    inputs: _StepInputs | None = Field(default=None, alias="with")

    def writes_out_python_version(self) -> bool:
        """Tell a number from an expression, which gets its value from somewhere else."""
        version = self.inputs.python_version if self.inputs else None
        return version is not None and not str(version).startswith("${{")


class _Job(BaseModel):
    steps: list[_Step] = []  # a job that calls a reusable workflow has none


class _Workflow(BaseModel):
    jobs: dict[str, _Job]


def _literal_python_versions(workflow: _Workflow) -> list[str]:
    """Name each job with a step that is given a written-out Python version; Renovate moves such a number."""
    return [name for name, job in workflow.jobs.items() if any(step.writes_out_python_version() for step in job.steps)]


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


def test_renovate_uses_only_checked_settings() -> None:
    """Block an update with matchUpdateTypes and enabled: false; check any other setting before allowing it."""
    assert _unchecked_settings(json.loads((ROOT / "renovate.json").read_bytes())) == []


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (
            {"extends": [":enableVulnerabilityAlertsWithLabel(security)"]},
            "extends: :enableVulnerabilityAlertsWithLabel(security)",
        ),
        ({"extends": ["security:only-security-updates"]}, "extends: security:only-security-updates"),
        ({"vulnerabilityAlerts": {"enabled": True}}, "vulnerabilityAlerts"),
        ({"force": {"enabled": True}}, "force"),
        ({"npm": {"packageRules": [{"enabled": True}]}}, "npm"),
        ({"packageRules": [{"allowedVersions": "<8.0.0"}]}, "packageRules[0].allowedVersions"),
        ({"packageRules": [{"force": {"enabled": True}}]}, "packageRules[0].force"),
        ({"packageRules": [{"matchDepNames": ["tar"], "enabled": True}]}, "packageRules[0].enabled"),
    ],
)
def test_an_unchecked_setting_is_named(change: dict, named: str) -> None:
    """A rule that only disables an update is allowed; each of these settings is named."""
    config = {
        "extends": ["github>plurano/horistes"],
        "packageRules": [{"description": "Stay on 7.x.", "matchDepNames": ["tar"], "enabled": False}],
    }
    assert _unchecked_settings(config) == []
    assert _unchecked_settings(config | change) == [named]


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


def test_no_job_writes_out_its_python_version() -> None:
    """Use python-version-file, or read the version from the file that decides it."""
    paths = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
    assert paths
    found = {
        path.name: _literal_python_versions(_Workflow.model_validate(yaml.safe_load(path.read_bytes())))
        for path in paths
    }
    assert {name: jobs for name, jobs in found.items() if jobs} == {}


def test_a_written_out_python_version_is_named() -> None:
    """Quoted and unquoted numbers are named; an expression and a version file are not."""
    inputs = {
        "quoted": {"python-version": "3.12"},
        "unquoted": {"python-version": 3.12},
        "expression": {"python-version": "${{ matrix.python-version }}"},
        "file": {"python-version-file": ".python-version"},
    }
    jobs = {name: {"steps": [{"run": "true"}, {"with": value}]} for name, value in inputs.items()}
    workflow = _Workflow.model_validate({"jobs": jobs | {"reusable": {"uses": "a/b"}}})
    assert _literal_python_versions(workflow) == ["quoted", "unquoted"]
