"""Tests verifying the step wiring of the OSV-Scanner workflow."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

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
    uses: str
    inputs: ScanInputs = Field(alias="with")
    condition: str | None = Field(default=None, alias="if")


@dataclass(frozen=True)
class ScanJob:
    """The three steps of the scan job that decide what gets reported."""

    check: CheckStep
    normal: ScanStep
    unfiltered: ScanStep


def _scan_job(workflow: str) -> ScanJob:
    """Parse the steps under test; an unexpected or repeated key and a repeated step name fail here."""
    job = _UniqueKeyLoader(workflow).get_single_data()["jobs"]["scan"]
    assert "continue-on-error" not in job and "if" not in job
    named = [step for step in job["steps"] if "name" in step]
    steps = {step["name"]: step for step in named}
    assert len(steps) == len(named), "repeated step name"
    return ScanJob(
        check=CheckStep.model_validate(steps["Check exception files"]),
        normal=ScanStep.model_validate(steps["Scan lockfiles"]),
        unfiltered=ScanStep.model_validate(steps["Scan lockfiles without exceptions"]),
    )


def test_a_failed_exception_check_still_reports_all_lockfile_findings() -> None:
    """The refused exceptions must neither hide the scan nor filter its findings.

    The check fails, for example, once OSV lists a fixed release that an exception's trigger does not
    name. The normal scan is then skipped, so a second one runs with an empty config; the job still
    fails because the check step failed.
    """
    job = _scan_job(WORKFLOW_PATH.read_text(encoding="utf-8"))
    # The whole command is compared, so "|| true" shows up.
    assert job.check.id == "exceptions"
    assert job.check.run == "scripts/check-osv-config.sh"
    assert job.check.env == {"CHECK_OSV_API": "1"}
    assert job.normal.condition is None
    assert job.unfiltered.condition == "${{ failure() && steps.exceptions.outcome == 'failure' }}"
    assert job.normal.uses == job.unfiltered.uses
    assert job.normal.inputs.scan_args.split() == ["--recursive", "./"]
    assert job.unfiltered.inputs.scan_args.split() == ["--config=/dev/null", "--recursive", "./"]


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("        run: scripts/check-osv-config.sh || true\n", "repeated key"),
        ("      - name: Check exception files\n        run: 'true'\n", "repeated step name"),
    ],
)
def test_a_repeated_key_or_step_is_refused(line: str, message: str) -> None:
    """An earlier duplicate would otherwise be hidden by the last one, which is the one checked."""
    step = "      - name: Check exception files\n"
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert workflow.count(step) == 1
    planted = line + step if line.startswith("      - ") else step + line
    with pytest.raises(AssertionError, match=message):
        _scan_job(workflow.replace(step, planted))
