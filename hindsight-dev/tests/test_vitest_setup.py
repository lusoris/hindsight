"""Every Vitest fork needs the shared watchdog, including packages outside npm workspaces."""

import json
import os
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SETUP = Path("scripts/vitest/exit-with-parent.mjs")


def _uses_vitest(manifest: Path) -> bool:
    """Include script-only consumers such as packages running npx vitest."""
    for section, entries in json.loads(manifest.read_bytes()).items():
        if section in {"devDependencies", "dependencies"} and "vitest" in entries:
            return True
        if section == "scripts" and any(re.search(r"\bvitest(?:\s|@|$)", cmd) for cmd in entries.values()):
            return True
    return False


def _vitest_packages(root: Path) -> list[Path]:
    """Discover packages at any depth without descending into dependencies or build caches."""
    packages = []
    for directory, children, files in os.walk(root):
        children[:] = [name for name in children if not name.startswith(".") and name != "node_modules"]
        if "package.json" in files and _uses_vitest(Path(directory) / "package.json"):
            packages.append(Path(directory))
    return sorted(packages)


def _has_setup(config: Path, setup: Path) -> bool:
    """Match the repository's literal test.setupFiles arrays and verify the relative path."""
    relative = Path(os.path.relpath(setup, config.parent)).as_posix()
    source = re.sub(r"//[^\n]*|/\*.*?\*/", "", config.read_text(encoding="utf-8"), flags=re.DOTALL)
    files = re.search(r"\btest\s*:\s*\{[^{}]*?\bsetupFiles\s*:\s*\[([^\]]*)\]", source)
    return files is not None and relative in re.findall(r"""["']([^"']+)["']""", files[1])


def _unprotected(package: Path, setup: Path) -> list[Path]:
    """Report each unprotected config, or the package itself if it has no config."""
    configs = sorted(path for path in package.glob("vitest*.config.*") if path.is_file())
    if not configs:
        return [package]
    return [config for config in configs if not _has_setup(config, setup)]


def test_every_vitest_package_registers_watchdog() -> None:
    """A missing config and a path at the wrong directory depth both leave forks unprotected."""
    packages = _vitest_packages(ROOT)
    assert packages, "found no Vitest packages"
    missing = [path.relative_to(ROOT) for package in packages for path in _unprotected(package, ROOT / SETUP)]
    assert not missing, f"Register {SETUP} in setupFiles for {missing}"
    assert (ROOT / SETUP).is_file()


def test_unprotected_package_is_detected(tmp_path: Path) -> None:
    """Catch missing, commented, misdirected and partial registrations in a nested package."""
    package = tmp_path / "nested" / "new"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{"scripts":{"test":"npx vitest run"}}')
    assert _vitest_packages(tmp_path) == [package]
    setup = tmp_path / SETUP
    assert _unprotected(package, setup) == [package]
    config = package / "vitest.config.ts"
    config.write_text(f'// test: {{ setupFiles: ["../../{SETUP}"] }}')
    assert _unprotected(package, setup) == [config]
    config.write_text(f'test: {{ setupFiles: ["../{SETUP}"] }}')
    assert _unprotected(package, setup) == [config]
    config.write_text(f'test: {{ setupFiles: ["../../{SETUP}"] }}')
    integration = package / "vitest.integration.config.mts"
    integration.write_text("test: {}")
    assert _unprotected(package, setup) == [integration]


def test_ci_runs_vitest_consumers_on_shared_changes() -> None:
    """Every existing package filter must also match changes to the shared setup."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/test.yml").read_text())
    jobs = workflow["jobs"]
    steps = jobs["detect-changes"]["steps"]
    filters = yaml.safe_load(next(step["with"]["filters"] for step in steps if step.get("id") == "filter"))
    paths = {f"{package.relative_to(ROOT).as_posix()}/**" for package in _vitest_packages(ROOT)}
    for name, rules in filters.items():
        if any(isinstance(rule, str) and rule in paths for rule in rules):
            assert "scripts/vitest/**" in rules, name
    for pattern in ("**/package.json", "**/vitest*.config.*", "scripts/vitest/**"):
        assert pattern not in filters["dev"]
        assert pattern in filters["vitest-setup"]
    assert jobs["detect-changes"]["outputs"]["vitest-setup"] == "${{ steps.filter.outputs.vitest-setup }}"
    trigger = "needs.detect-changes.outputs.vitest-setup == 'true'"
    assert {name for name, job in jobs.items() if trigger in job.get("if", "")} == {"test-dev"}
