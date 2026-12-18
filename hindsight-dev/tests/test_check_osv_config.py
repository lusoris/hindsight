"""Tests for the OSV trigger check in scripts/check-osv-config.py (--osv-api).

An exception ends when its trigger fires, so the trigger must name the first release that fixes
the advisory. Review of an exception once caught a trigger naming filelock 4.2.1 for an advisory
fixed in 4.0.9: the entry would have outlived a usable fix. These tests stub the OSV API.
"""

from __future__ import annotations

import importlib.util
import io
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


@pytest.mark.parametrize("trigger", ["filelock>=14.0.9", "filelock>=4.0.90", "filelock>=4.0.9-rc1", "4.0.9.1"])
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


def test_fetch_maps_404_to_none_and_raises_on_other_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(code: int):
        def urlopen(url, timeout):
            raise urllib.error.HTTPError(url, code, "x", {}, io.BytesIO())

        return urlopen

    monkeypatch.setattr(check_mod.urllib.request, "urlopen", fail(404))
    assert check_mod.fetch_osv("GHSA-a") is None
    monkeypatch.setattr(check_mod.urllib.request, "urlopen", fail(503))
    with pytest.raises(urllib.error.HTTPError):
        check_mod.fetch_osv("GHSA-a")


def test_main_fails_with_osv_api_and_passes_without(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _exceptions(tmp_path, ("GHSA-a", "capped. Trigger: filelock>=4.2.1."))
    monkeypatch.setattr(check_mod, "fetch_osv", lambda vid: _record(["4.0.9"]))
    monkeypatch.setattr(sys, "argv", ["check-osv-config.py", str(path)])
    assert check_mod.main() == 0
    monkeypatch.setattr(sys, "argv", ["check-osv-config.py", "--osv-api", str(path)])
    assert check_mod.main() == 1
    assert "names none of the fixed versions 4.0.9" in capsys.readouterr().err
