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


def test_the_scan_runs_when_the_exception_check_fails() -> None:
    """A failed exception check must not hide the lockfile findings of the same run.

    The check fails, for example, once OSV lists a fixed release that an exception's trigger does not
    name. Without the condition the scan step is skipped, so a scheduled run reports no lockfile
    findings at all; the job still fails because the check step failed.
    """
    steps = _steps()
    assert "Check exception files" in steps
    assert str(steps["Scan lockfiles"].get("if", "")).replace(" ", "") == "${{!cancelled()}}"
