"""Tests for the OSV trigger check in scripts/check-osv-config.py (--osv-api).

An exception ends when its trigger fires, so the trigger must name the first release that fixes
the advisory. Review of an exception once caught a trigger naming filelock 4.2.1 for an advisory
fixed in 4.0.9: the entry would have outlived a usable fix. These tests stub the OSV API.
"""

from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "check-osv-config.py"


def _load_check_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_osv_config", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


check_mod = _load_check_module()


def _record(*fixed_per_range: list[str]) -> dict:
    """An OSV record with one ECOSYSTEM range per list of fixed versions."""
    return {
        "affected": [
            {"ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, *({"fixed": v} for v in fixed)]}]}
            for fixed in fixed_per_range
        ]
    }


def _exceptions(tmp_path: Path, *entries: tuple[str, str]) -> Path:
    body = "".join(
        f'[[IgnoredVulns]]\nid = "{vid}"\nignoreUntil = 2027-01-01\nreason = "category D, entered 2026-12-18: {reason}"\n\n'
        for vid, reason in entries
    )
    path = tmp_path / "osv-scanner.toml"
    path.write_text(body)
    (tmp_path / "uv.lock").write_text("")
    return path


@dataclass
class TriggerCheck:
    errors: list[str]
    unchecked: list[str]


def _check(path: Path, records: dict[str, dict | None]) -> TriggerCheck:
    unchecked: list[str] = []
    errors = check_mod.check_triggers(path, records.__getitem__, unchecked)
    return TriggerCheck(errors=errors, unchecked=unchecked)


def test_a_trigger_past_the_fix_fails(tmp_path: Path) -> None:
    """The reviewed case: fixed in 4.0.9, trigger waits for 4.2.1."""
    path = _exceptions(
        tmp_path, ("GHSA-a", "capped by litellm. Trigger: a litellm release that allows filelock>=4.2.1.")
    )
    result = _check(path, {"GHSA-a": _record(["4.0.9"])})
    assert len(result.errors) == 1 and "GHSA-a" in result.errors[0] and "4.0.9" in result.errors[0]


@pytest.mark.parametrize(
    "trigger",
    [
        "a litellm release that allows filelock>=4.0.9.",  # sentence ends right after the version
        "filelock 4.0.9 or later, or litellm dropping it",
        "the 3.x backport (3.20.4) or 4.0.9",
    ],
)
def test_a_trigger_naming_a_fixed_version_passes(tmp_path: Path, trigger: str) -> None:
    path = _exceptions(tmp_path, ("GHSA-a", f"capped. Trigger: {trigger}"))
    result = _check(path, {"GHSA-a": _record(["4.0.9"], ["3.20.4"])})
    assert result.errors == []


@pytest.mark.parametrize(
    "trigger", ["filelock>=14.0.9", "filelock>=4.0.90", "filelock>=4.0.9-rc1", "4.0.9.1", "0.4.0.9"]
)
def test_a_longer_version_does_not_count_as_the_fixed_one(tmp_path: Path, trigger: str) -> None:
    path = _exceptions(tmp_path, ("GHSA-a", f"capped. Trigger: {trigger}"))
    result = _check(path, {"GHSA-a": _record(["4.0.9"])})
    assert len(result.errors) == 1


def test_the_version_must_be_in_the_trigger_not_elsewhere_in_the_reason(tmp_path: Path) -> None:
    path = _exceptions(tmp_path, ("GHSA-a", "fixed only in 4.0.9, capped. Trigger: a litellm release."))
    result = _check(path, {"GHSA-a": _record(["4.0.9"])})
    assert len(result.errors) == 1


def test_an_advisory_without_a_fix_needs_no_version(tmp_path: Path) -> None:
    path = _exceptions(tmp_path, ("GHSA-a", "unfixed. Trigger: an orjson release that fixes it."))
    result = _check(path, {"GHSA-a": _record([])})
    assert result.errors == [] and result.unchecked == []


def test_an_id_osv_does_not_serve_is_listed_not_passed_silently(tmp_path: Path) -> None:
    path = _exceptions(tmp_path, ("GHSA-a", "unreviewed. Trigger: a release."))
    result = _check(path, {"GHSA-a": None})
    assert result.errors == [] and result.unchecked == [f"{path}: GHSA-a"]


class _FakeResponse(io.BytesIO):
    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _urlopen(*outcomes: int | str) -> list[str]:
    """A urlopen that answers each call with the next outcome: an HTTP status to raise,
    "drop" for a URLError, or "ok" for a record. Returns the list of URLs it was called with."""
    calls: list[str] = []
    pending = list(outcomes)

    def urlopen(url: str, timeout: float) -> _FakeResponse:
        calls.append(url)
        outcome = pending.pop(0)
        if outcome == "ok":
            return _FakeResponse(b'{"affected": []}')
        if outcome == "drop":
            raise urllib.error.URLError("connection reset")
        raise urllib.error.HTTPError(url, int(outcome), "x", {}, io.BytesIO())

    urlopen.calls = calls  # type: ignore[attr-defined]
    return urlopen  # type: ignore[return-value]


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check_mod.time, "sleep", lambda seconds: None)


def test_fetch_maps_404_to_none(monkeypatch: pytest.MonkeyPatch, no_sleep: None) -> None:
    monkeypatch.setattr(check_mod.urllib.request, "urlopen", _urlopen(404))
    assert check_mod.fetch_osv("GHSA-a") is None


@pytest.mark.parametrize("first", [429, 503, "drop"])
def test_fetch_retries_a_transient_failure(monkeypatch: pytest.MonkeyPatch, no_sleep: None, first: int | str) -> None:
    opener = _urlopen(first, "ok")
    monkeypatch.setattr(check_mod.urllib.request, "urlopen", opener)
    assert check_mod.fetch_osv("GHSA-a") == {"affected": []}
    assert len(opener.calls) == 2


def test_fetch_gives_up_after_the_last_attempt_naming_the_id(monkeypatch: pytest.MonkeyPatch, no_sleep: None) -> None:
    opener = _urlopen(*[503] * check_mod.FETCH_ATTEMPTS)
    monkeypatch.setattr(check_mod.urllib.request, "urlopen", opener)
    with pytest.raises(RuntimeError, match="GHSA-a.*HTTP 503"):
        check_mod.fetch_osv("GHSA-a")
    assert len(opener.calls) == check_mod.FETCH_ATTEMPTS


def test_fetch_does_not_retry_a_client_error(monkeypatch: pytest.MonkeyPatch, no_sleep: None) -> None:
    opener = _urlopen(400)
    monkeypatch.setattr(check_mod.urllib.request, "urlopen", opener)
    with pytest.raises(RuntimeError, match="HTTP 400"):
        check_mod.fetch_osv("GHSA-a")
    assert len(opener.calls) == 1


def test_the_wrapper_runs_offline_without_the_flag() -> None:
    """Local hooks run the wrapper with no CHECK_OSV_API: the flag array is empty, and the
    run must neither need the network nor abort on that empty array under set -u."""
    env = {k: v for k, v in os.environ.items() if k != "CHECK_OSV_API"}
    run = subprocess.run(
        ["bash", "scripts/check-osv-config.sh"], cwd=REPO_ROOT, env=env, capture_output=True, text=True
    )
    assert run.returncode == 0, run.stderr
    assert "OSV does not serve" not in run.stdout + run.stderr


def test_the_wrapper_expands_the_flags_safely_for_old_bash() -> None:
    """bash before 4.4 (macOS ships 3.2) aborts on "${flags[@]}" when the array is empty
    under set -u; the ${flags[@]+...} form expands to nothing instead. No bash 3.2 here to
    run it, so pin the form."""
    script = (REPO_ROOT / "scripts" / "check-osv-config.sh").read_text()
    line = next(ln for ln in script.splitlines() if "xargs -0" in ln)
    assert line.rstrip().endswith('${flags[@]+"${flags[@]}"}')
