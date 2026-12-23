"""Tests verifying the step wiring of the OSV-Scanner workflow."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest
import yaml
from pydantic import BaseModel, ConfigDict, Field

WORKFLOW_PATH = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "osv-scanner.yml"


class _UniqueKeyLoader(yaml.SafeLoader):
    """Refuses a repeated key; the plain loader keeps the last value and hides the others."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[object, object]:
        """Compare the keys as written, then build the mapping as usual."""
        keys = [self.construct_object(key, deep=True) for key, _ in node.value]
        assert len(keys) == len(set(keys)), f"repeated key in {keys}"
        return super().construct_mapping(node, deep)


class _Strict(BaseModel):
    """Refuses unknown keys, so "continue-on-error" or another shell fails the parse."""

    model_config = ConfigDict(extra="forbid")


class ScanInputs(_Strict):
    """Inputs of the osv-scanner action."""

    scan_args: str = Field(alias="scan-args")


class CheckStep(_Strict):
    """The step that checks the exception files."""

    name: str
    id: str
    run: str
    env: dict[str, str]


class ScanStep(_Strict):
    """A step that runs the osv-scanner action."""

    name: str
    uses: str = Field(pattern=r"^google/osv-scanner-action/osv-scanner-action@[0-9a-f]{40}$")
    inputs: ScanInputs = Field(alias="with")
    condition: str | None = Field(default=None, alias="if")


class CheckoutInputs(_Strict):
    """Inputs of the checkout action."""

    persist_credentials: Literal[False] = Field(alias="persist-credentials")


class CheckoutStep(_Strict):
    """The step that checks out the repository."""

    uses: str = Field(pattern=r"^actions/checkout@[0-9a-f]{40}$")
    inputs: CheckoutInputs = Field(alias="with")


class ScanJob(_Strict):
    """The scan job with its steps in the order they run; another step or order fails the parse."""

    runs_on: str = Field(alias="runs-on")
    steps: tuple[CheckoutStep, CheckStep, ScanStep, ScanStep]


class Jobs(_Strict):
    """The jobs of the workflow."""

    scan: ScanJob


class Permissions(_Strict):
    """The token permissions of the workflow."""

    contents: Literal["read"]


class Workflow(_Strict):
    """The whole workflow except its triggers; "defaults" or "env" would change how the steps run."""

    name: str
    permissions: Permissions
    jobs: Jobs


def _scan_job(workflow: str) -> ScanJob:
    """Parse the scan job; an unexpected or repeated key and any other list of steps fail here."""
    content = _UniqueKeyLoader(workflow).get_single_data()
    # YAML 1.1 reads the key "on" as true.
    del content[True]
    job = Workflow.model_validate(content).jobs.scan
    _, check, normal, unfiltered = job.steps
    # The check has to run first: the last step reads its outcome.
    assert [check.name, normal.name, unfiltered.name] == [
        "Check exception files",
        "Scan lockfiles",
        "Scan lockfiles without exceptions",
    ]
    return job


def test_a_failed_exception_check_still_reports_all_lockfile_findings() -> None:
    """The refused exceptions must neither hide the scan nor filter its findings.

    The check fails, for example, once OSV lists a fixed release that an exception's trigger does not
    name. The normal scan is then skipped, so a second one runs with an empty config; the job still
    fails because the check step failed.
    """
    job = _scan_job(WORKFLOW_PATH.read_text(encoding="utf-8"))
    _, check, normal, unfiltered = job.steps
    # The whole command is compared, so "|| true" shows up.
    assert check.id == "exceptions"
    assert check.run == "scripts/check-osv-config.sh"
    assert check.env == {"CHECK_OSV_API": "1"}
    assert normal.condition is None
    assert unfiltered.condition == "${{ failure() && steps.exceptions.outcome == 'failure' }}"
    assert normal.uses == unfiltered.uses
    assert normal.inputs.scan_args.split() == ["--recursive", "./"]
    assert unfiltered.inputs.scan_args.split() == ["--config=/dev/null", "--recursive", "./"]


def test_a_repeated_key_is_refused() -> None:
    """The last value would otherwise hide the one before it."""
    line = "        run: scripts/check-osv-config.sh\n"
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert workflow.count(line) == 1
    with pytest.raises(AssertionError, match="repeated key"):
        _scan_job(workflow.replace(line, "        run: 'true'\n" + line))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("permissions:\n", "defaults:\n  run:\n    shell: bash {0} || true\npermissions:\n"),
        ("  contents: read", "  contents: write"),
        ("actions/checkout@", "example/checkout@"),
        ("persist-credentials: false", "persist-credentials: true"),
        ("google/osv-scanner-action/osv-scanner-action@", "example/always-green@"),
    ],
)
def test_a_changed_setting_or_action_is_refused(old: str, new: str) -> None:
    """Each change could hide findings or a failed check while the steps look the same."""
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert old in workflow
    # Both scan steps change together, so comparing them with each other is not enough.
    with pytest.raises(ValueError, match="validation error"):
        _scan_job(workflow.replace(old, new))


@pytest.mark.parametrize("order", [(1, 1, 2, 3), (2, 1, 3), (3, 1, 2), (1, 3, 2), (1, 2)])
def test_a_repeated_moved_or_missing_step_is_refused(order: tuple[int, ...]) -> None:
    """Every step has a wanted place: a step that runs before the check cannot read its outcome."""
    marker = "      - name: "
    parts = WORKFLOW_PATH.read_text(encoding="utf-8").split(marker)
    assert len(parts) == 4
    # Each part ends with the comment of the next step, which YAML ignores.
    with pytest.raises((AssertionError, ValueError)):
        _scan_job(parts[0] + "".join(marker + parts[number] for number in order))
