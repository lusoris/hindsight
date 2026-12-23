"""Tests verifying the step wiring of the OSV-Scanner workflow."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

WORKFLOW_PATH = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "osv-scanner.yml"


def _scan_job() -> dict[str, Any]:
    """The scan job; a plain dict because the YAML has no fixed schema here."""
    with open(WORKFLOW_PATH, encoding="utf-8") as f:
        data: dict[str, Any] = yaml.safe_load(f)
    return data["jobs"]["scan"]


def test_a_failed_exception_check_still_reports_all_lockfile_findings() -> None:
    """The refused exceptions must neither hide the scan nor filter its findings.

    The check fails, for example, once OSV lists a fixed release that an exception's trigger does not
    name. The normal scan is then skipped, so a second one runs with an empty config; the job still
    fails because the check step failed.
    """
    job = _scan_job()
    assert "continue-on-error" not in job and "if" not in job
    steps = {step["name"]: step for step in job["steps"] if "name" in step}
    # Whole steps are compared, so "|| true", another shell, continue-on-error or an extra condition shows up.
    assert steps["Check exception files"] == {
        "name": "Check exception files",
        "id": "exceptions",
        "run": "scripts/check-osv-config.sh",
        "env": {"CHECK_OSV_API": "1"},
    }
    normal, unfiltered = steps["Scan lockfiles"], steps["Scan lockfiles without exceptions"]
    assert normal.keys() == {"name", "uses", "with"}
    assert unfiltered.keys() == {"name", "if", "uses", "with"}
    assert unfiltered["if"] == "${{ failure() && steps.exceptions.outcome == 'failure' }}"
    assert normal["uses"] == unfiltered["uses"]
    assert normal["with"].keys() == unfiltered["with"].keys() == {"scan-args"}
    assert normal["with"]["scan-args"].split() == ["--recursive", "./"]
    assert unfiltered["with"]["scan-args"].split() == ["--config=/dev/null", "--recursive", "./"]
