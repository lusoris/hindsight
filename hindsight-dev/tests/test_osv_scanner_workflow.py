"""Tests verifying the step wiring of the OSV-Scanner workflow."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

WORKFLOW_PATH = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "osv-scanner.yml"


def _steps() -> dict[str, dict[str, Any]]:
    """The scan job's steps by name; a plain dict because the YAML has no fixed schema here."""
    with open(WORKFLOW_PATH, encoding="utf-8") as f:
        data: dict[str, Any] = yaml.safe_load(f)
    return {step["name"]: step for step in data["jobs"]["scan"]["steps"] if "name" in step}


def test_a_failed_exception_check_still_reports_all_lockfile_findings() -> None:
    """The refused exceptions must neither hide the scan nor filter its findings.

    The check fails, for example, once OSV lists a fixed release that an exception's trigger does not
    name. The normal scan is then skipped, so a second one runs with an empty config; the job still
    fails because the check step failed.
    """
    steps = _steps()
    assert steps["Check exception files"]["id"] == "exceptions"
    assert "continue-on-error" not in steps["Check exception files"]
    normal, unfiltered = steps["Scan lockfiles"], steps["Scan lockfiles without exceptions"]
    assert "if" not in normal
    assert unfiltered["if"] == "${{ failure() && steps.exceptions.outcome == 'failure' }}"
    assert normal["uses"] == unfiltered["uses"]
    assert unfiltered["with"]["scan-args"].split() == ["--config=/dev/null", *normal["with"]["scan-args"].split()]
