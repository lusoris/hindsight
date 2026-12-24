"""Every setup-uv step names its cache pruning, and a pruned cache has a key of its own.

setup-uv changed the default of `prune-cache` between two major versions, and the cache key
depends on it. A step without the input changes its key, and so the jobs it shares a cache with,
through a version update alone.

Jobs with the same key share one cache, and the first job to finish saves it. A job that prunes
does so to keep wheels it compiled itself. Without a `cache-suffix` a faster job takes the key,
and the compiled wheels are never saved.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import BaseModel, Field

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
ACTION = "astral-sh/setup-uv@"


class _Inputs(BaseModel):
    """The two inputs of setup-uv that decide the cache key."""

    prune_cache: bool | None = Field(default=None, alias="prune-cache")
    cache_suffix: str = Field(default="", alias="cache-suffix")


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


def _cache_problems(text: str) -> list[str]:
    """Name each setup-uv step of a workflow whose cache settings are incomplete."""
    problems: list[str] = []
    for job_name, job in _Workflow.model_validate(yaml.safe_load(text)).jobs.items():
        for step in job.steps:
            if not step.uses.startswith(ACTION):
                continue
            inputs = _Inputs.model_validate(step.inputs or {})
            if inputs.prune_cache is None:
                problems.append(f"{job_name}: set prune-cache to true or false")
            elif inputs.prune_cache and not inputs.cache_suffix:
                problems.append(f"{job_name}: prune-cache: true needs a cache-suffix")
    return problems


def _workflow(inputs: str) -> str:
    """Build a workflow with one setup-uv step that has the given `with` line."""
    return f"jobs:\n  build:\n    steps:\n    - uses: {ACTION}0000 # v1\n{inputs}"


def test_every_setup_uv_step_names_its_cache_settings():
    """Read the real workflows, and fail if none of them uses the action."""
    texts = {path.name: path.read_text() for path in sorted(WORKFLOWS.glob("*.y*ml"))}
    assert any(ACTION in text for text in texts.values()), f"no {ACTION} step found in {WORKFLOWS}"
    problems = [f"{name}: {problem}" for name, text in texts.items() for problem in _cache_problems(text)]
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize(
    ("inputs", "problem"),
    [
        ("", "build: set prune-cache to true or false"),
        ("      with: {enable-cache: true}\n", "build: set prune-cache to true or false"),
        ("      with: {prune-cache: true}\n", "build: prune-cache: true needs a cache-suffix"),
    ],
)
def test_an_incomplete_step_is_reported(inputs: str, problem: str):
    """A missing input and a pruned cache under the shared key are both named."""
    assert _cache_problems(_workflow(inputs)) == [problem]


@pytest.mark.parametrize("inputs", ["{prune-cache: false}", "{prune-cache: true, cache-suffix: build}"])
def test_a_complete_step_passes(inputs: str):
    """An unpruned shared cache and a pruned cache with its own key are both fine."""
    assert _cache_problems(_workflow(f"      with: {inputs}\n")) == []
