"""Every setup-uv step states whether it prunes its cache.

setup-uv changed the default of `prune-cache` between two major versions, and the cache key
depends on it. A step without the input changes its key, and so the jobs it shares a cache with,
through a version update alone.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import BaseModel, Field

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
ACTION = "astral-sh/setup-uv@"


class _Inputs(BaseModel):
    """The input of setup-uv that this check reads."""

    prune_cache: str = Field(default="", alias="prune-cache")


class _Step(BaseModel):
    """A workflow step, as far as this check reads it."""

    uses: str = ""
    # Every action has its own inputs, so they are parsed only for a setup-uv step.
    inputs: object = Field(default=None, alias="with")


class _Job(BaseModel):
    """A workflow job. One that calls a reusable workflow has no steps."""

    steps: list[_Step] = []


class _Workflow(BaseModel):
    """A workflow file."""

    jobs: dict[str, _Job]


def _jobs_without_prune_cache(text: str) -> list[str]:
    """Name the job of each setup-uv step that does not set prune-cache to true or false."""
    # BaseLoader keeps every value as written. The default loader turns `yes` and `on` into true,
    # which setup-uv does not. It builds only text, lists and mappings, so it is as safe as safe_load;
    # it is called directly because Bandit (B506) reports every yaml.load without a safe loader.
    workflow = _Workflow.model_validate(yaml.BaseLoader(text).get_single_data())
    return [
        job_name
        for job_name, job in workflow.jobs.items()
        for step in job.steps
        # GitHub does not tell upper and lower case apart in the name of an action.
        if step.uses.lower().startswith(ACTION)
        and _Inputs.model_validate(step.inputs or {}).prune_cache not in ("true", "false")
    ]


def _workflow(inputs: str, action: str = ACTION) -> str:
    """Build a workflow with one step that uses the action and has the given `with` line."""
    return f"jobs:\n  build:\n    steps:\n    - uses: {action}0000 # v1\n{inputs}"


def test_every_setup_uv_step_states_prune_cache() -> None:
    """Read the real workflows, and fail if none of them uses the action."""
    texts = {path.name: path.read_text() for path in sorted(WORKFLOWS.glob("*.y*ml"))}
    assert any(ACTION in text for text in texts.values()), f"no {ACTION} step found in {WORKFLOWS}"
    missing = [f"{name}: {job}" for name, text in texts.items() for job in _jobs_without_prune_cache(text)]
    assert not missing, f"set prune-cache to true or false on the setup-uv step of: {missing}"


@pytest.mark.parametrize(
    "text",
    [
        _workflow(""),
        _workflow("      with: {enable-cache: true}\n"),
        _workflow("      with: {prune-cache: yes}\n"),
        _workflow('      with: {prune-cache: "yes"}\n'),
        _workflow("", action="Astral-sh/Setup-uv@"),
    ],
)
def test_a_step_that_does_not_state_it_is_named(text: str) -> None:
    """No inputs, another input, a word the action ignores, and another spelling of the name."""
    assert _jobs_without_prune_cache(text) == ["build"]


@pytest.mark.parametrize("value", ["true", "false"])
def test_a_step_that_states_it_passes(value: str) -> None:
    """Both values are a choice. The check asks only that one is made."""
    assert _jobs_without_prune_cache(_workflow(f"      with: {{prune-cache: {value}}}\n")) == []
