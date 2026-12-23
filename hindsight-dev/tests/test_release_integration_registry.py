"""The release script and the changelog generator must know the same integrations.

`scripts/release-integration.sh` validates its argument against a bash `VALID_INTEGRATIONS`
array; the changelog step it later calls validates against `INTEGRATIONS` here. Nothing tied
the two together, so they drifted: `agno` sat in the bash array and not in the registry, which
means `release-integration.sh agno <v>` would bump the version, commit nothing, and die at the
changelog step — a half-finished release someone has to unpick by hand.

The failure is invisible until the first release of whichever integration was forgotten, and by
construction nobody writes a test for the one they forgot. So assert over the whole set.
"""

import re
from pathlib import Path
from typing import Any

import yaml

from hindsight_dev.generate_changelog import INTEGRATIONS

RELEASE_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "release-integration.sh"
WORKFLOWS = RELEASE_SCRIPT.parent.parent / ".github" / "workflows"


def _bash_valid_integrations() -> set[str]:
    """The names `release-integration.sh` accepts, read from its VALID_INTEGRATIONS array."""
    match = re.search(r"^VALID_INTEGRATIONS=\((.*?)\)$", RELEASE_SCRIPT.read_text(), re.M | re.S)
    assert match, f"VALID_INTEGRATIONS array not found in {RELEASE_SCRIPT}"
    return set(re.findall(r'"([^"]+)"', match.group(1)))


def test_release_script_and_changelog_registry_agree():
    bash_names = _bash_valid_integrations()
    registry_names = set(INTEGRATIONS)

    missing_from_registry = sorted(bash_names - registry_names)
    assert not missing_from_registry, (
        "release-integration.sh accepts these, but the changelog generator does not know them, so "
        f"a release would fail after bumping the version: {missing_from_registry}. "
        "Add an IntegrationMeta for each in generate_changelog.py."
    )

    missing_from_script = sorted(registry_names - bash_names)
    assert not missing_from_script, (
        "These are in the changelog registry but release-integration.sh refuses them, so they "
        f"cannot be released at all: {missing_from_script}. Add them to VALID_INTEGRATIONS."
    )


def test_every_releasable_integration_has_a_directory():
    """A name in either list with no `hindsight-integrations/<name>/` is a typo: the release
    script exits on the missing directory, after it has already resolved the version."""
    root = RELEASE_SCRIPT.parent.parent / "hindsight-integrations"
    missing = sorted(name for name in _bash_valid_integrations() if not (root / name).is_dir())
    assert not missing, f"listed as releasable but no integration directory exists: {missing}"


def _node_majors(job: dict[str, Any]) -> list[int]:
    """The Node majors a workflow job sets up with a literal version."""
    versions = [str(step.get("with", {}).get("node-version", "")) for step in job["steps"]]
    return [int(version.split(".")[0]) for version in versions if version[:1].isdigit()]


def test_release_builds_on_a_node_every_integration_accepts() -> None:
    """One release job installs and builds every TypeScript integration. If an integration's CI job needs a newer
    Node, its pull requests pass and its release fails, after the version tag is already pushed."""
    release = yaml.safe_load((WORKFLOWS / "release-integration.yml").read_text())
    release_node = [major for job in release["jobs"].values() for major in _node_majors(job)]
    assert len(release_node) == 1, release_node

    jobs = yaml.safe_load((WORKFLOWS / "test.yml").read_text())["jobs"]
    ci_node = {
        name: max(majors)
        for name, job in jobs.items()
        if re.fullmatch(r"(test|build)-.*-integration", name) and (majors := _node_majors(job))
    }
    assert "test-n8n-integration" in ci_node
    newer = {name: major for name, major in ci_node.items() if major > release_node[0]}
    assert not newer, f"release-integration.yml builds on Node {release_node[0]}, but these jobs need: {newer}"
