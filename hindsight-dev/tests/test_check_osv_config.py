"""Tests for the OSV trigger check in scripts/check-osv-config.py (--osv-api).

An exception ends when its trigger fires, so the trigger must name the first release that fixes
the advisory. Review of an exception once caught a trigger naming filelock 4.2.1 for an advisory
fixed in 4.0.9: the entry would have outlived a usable fix. These tests stub the OSV API.
"""

from __future__ import annotations

import importlib.util
import os
import ssl
import subprocess
import sys
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import Mock, call

import pytest

CHECKER_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check-osv-config.py"
REPO_ROOT = CHECKER_PATH.parents[1]


def _load_check_module() -> ModuleType:
    """Load the checker by its reviewed path without running the CLI."""
    spec = importlib.util.spec_from_file_location("check_osv_config", CHECKER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_osv_config"] = mod
    spec.loader.exec_module(mod)
    return mod


check_mod = _load_check_module()


def _record(*fixed_per_range: list[str], package: str = "filelock") -> dict[str, Any]:
    """An OSV record with one ECOSYSTEM range per list of fixed versions."""
    return {
        "affected": [
            {
                "package": {"name": package},
                "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, *({"fixed": v} for v in fixed)]}],
            }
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
    """Check triggers using only the supplied advisory records."""
    unchecked: list[str] = []
    errors = check_mod.check_triggers(path, lambda vid: records[vid], unchecked)
    return TriggerCheck(errors=errors, unchecked=unchecked)


def test_a_trigger_past_the_fix_fails(tmp_path: Path) -> None:
    """The reviewed case: fixed in 4.0.9, trigger waits for 4.2.1."""
    path = _exceptions(
        tmp_path, ("GHSA-a", "capped by litellm. Trigger: a litellm release that allows filelock>=4.2.1.")
    )
    result = _check(path, {"GHSA-a": _record(["4.0.9"])})
    assert len(result.errors) == 1 and "GHSA-a" in result.errors[0] and "4.0.9" in result.errors[0]


def test_fixed_versions_groups_release_ranges_by_package() -> None:
    """Combine repeated packages and ignore GIT commit hashes."""
    record = _record(["4.0.9"], ["3.20.4"])
    other = _record(["2.1.0"], ["deadbeef"], package="@scope/other")
    other["affected"][0]["ranges"][0]["type"] = "SEMVER"
    other["affected"][1]["ranges"][0]["type"] = "GIT"
    record["affected"].extend(other["affected"])
    assert check_mod.fixed_versions(record) == {"filelock": {"4.0.9", "3.20.4"}, "@scope/other": {"2.1.0"}}


@pytest.mark.parametrize(
    "reason",
    [
        "FILELOCK capped. Trigger: upgrade to 2.1.0.",
        "Trigger: FileLock 2.1.0.",
        "filelock capped by lock. Trigger: filelock>=2.1.0",
    ],
)
def test_another_packages_fix_does_not_count(tmp_path: Path, reason: str) -> None:
    """Prefer a package in the trigger even when the reason also names another one."""
    path = _exceptions(tmp_path, ("GHSA-a", reason))
    record = _record(["4.0.9"])
    record["affected"].extend(_record(["2.1.0"], package="lock")["affected"])
    result = _check(path, {"GHSA-a": record})
    assert len(result.errors) == 1
    assert "filelock" in result.errors[0] and "4.0.9" in result.errors[0] and "2.1.0" not in result.errors[0]


def test_version_only_trigger_uses_the_package_in_the_reason(tmp_path: Path) -> None:
    """A sentence-ending period still leaves the package name intact."""
    path = _exceptions(tmp_path, ("GHSA-a", "capped by lock. Trigger: 2.1.0"))
    record = _record(["4.0.9"])
    record["affected"].extend(_record(["2.1.0"], package="lock")["affected"])
    assert _check(path, {"GHSA-a": record}).errors == []


@pytest.mark.parametrize("package", ["@scope/foo", "@foo", "bar.foo", "bar-foo", "foo/bar", "foo.bar", "foo-bar"])
def test_package_segments_cannot_supply_a_fix(tmp_path: Path, package: str) -> None:
    """Only the complete package name can supply a fix for this trigger."""
    path = _exceptions(tmp_path, ("GHSA-a", f"Trigger: {package}>=4.0.9"))
    record = _record(["4.0.9"], package="foo")
    record["affected"].extend(_record(["2.1.0"], package=package)["affected"])
    result = _check(path, {"GHSA-a": record})
    assert len(result.errors) == 1
    assert f"{package}: 2.1.0" in result.errors[0] and "4.0.9" not in result.errors[0]


def test_plain_package_name_restricts_the_fix(tmp_path: Path) -> None:
    """A standalone foo must exclude another package's fix."""
    path = _exceptions(tmp_path, ("GHSA-a", "capped by foo. Trigger: 2.1.0"))
    record = _record(["4.0.9"], package="foo")
    record["affected"].extend(_record(["2.1.0"], package="foo.bar")["affected"])
    result = _check(path, {"GHSA-a": record})
    assert len(result.errors) == 1 and "foo: 4.0.9" in result.errors[0]


def test_no_whole_package_name_allows_any_fix(tmp_path: Path) -> None:
    """Neither an embedded name nor a regex wildcard should restrict the fallback."""
    path = _exceptions(tmp_path, ("GHSA-a", "filelocker and aXb capped. Trigger: upgrade to 2.1.0."))
    record = _record(["4.0.9"], package="lock")
    record["affected"].extend(_record(["1.0.1"], package="a.b")["affected"])
    record["affected"].extend(_record(["2.1.0"], package="other")["affected"])
    assert _check(path, {"GHSA-a": record}).errors == []


def test_a_named_package_without_a_fix_cannot_borrow_one(tmp_path: Path) -> None:
    """A scoped name still restricts the check when only another package has a fix."""
    path = _exceptions(tmp_path, ("GHSA-a", "@scope/pkg capped. Trigger: upgrade to 2.1.0."))
    record = _record([], package="@scope/pkg")
    record["affected"].extend(_record(["2.1.0"], package="other")["affected"])
    result = _check(path, {"GHSA-a": record})
    assert len(result.errors) == 1 and "@scope/pkg" in result.errors[0]


def test_unmatched_trigger_lists_each_packages_fixes(tmp_path: Path) -> None:
    """Without a package in the reason, diagnostics must identify all choices."""
    path = _exceptions(tmp_path, ("GHSA-a", "Trigger: upgrade to 9.0.0."))
    record = _record(["4.0.9"])
    record["affected"].extend(_record(["2.1.0"], package="other")["affected"])
    result = _check(path, {"GHSA-a": record})
    assert len(result.errors) == 1
    assert "filelock: 4.0.9" in result.errors[0] and "other: 2.1.0" in result.errors[0]


def test_trigger_check_documents_its_wording_limit(tmp_path: Path) -> None:
    """Mentioning the fix meets the documented floor even if the condition waits longer."""
    path = _exceptions(tmp_path, ("GHSA-a", "Trigger: skip filelock 4.0.9 and wait for 4.2.1."))
    assert _check(path, {"GHSA-a": _record(["4.0.9"])}).errors == []
    description = " ".join(check_mod.__doc__.split())
    assert "floor" in description and "does not parse" in description


@pytest.mark.parametrize(
    "trigger",
    [
        "a litellm release that allows filelock>=4.0.9.",  # sentence ends right after the version
        "upgrade to 4.0.9. Then remove the exception.",
        "filelock 4.0.9 or later, or litellm dropping it",
        "the 3.x backport (3.20.4) or 4.0.9",
        ">=4.0.9",
        "(4.0.9)",
        "glob 4.0.9",
        "4.0.9",
        "4.0.9.",
        "4.0.9,",
        "-4.0.9",
        "+4.0.9",
    ],
)
def test_a_trigger_naming_a_fixed_version_passes(tmp_path: Path, trigger: str) -> None:
    """A fixed release may end a sentence or appear alongside another release."""
    path = _exceptions(tmp_path, ("GHSA-a", f"capped. Trigger: {trigger}"))
    result = _check(path, {"GHSA-a": _record(["4.0.9"], ["3.20.4"])})
    assert result.errors == []


@pytest.mark.parametrize(
    "trigger",
    [
        "filelock>=14.0.9",
        "filelock>=4.0.90",
        "filelock>=4.0.9-rc1",
        "4.0.9.1",
        "4.0.9.post1",
        "4.0.9.rc1",
        "0.4.0.9",
        "upgrade to 1.0.0-4.0.9",
        "upgrade to 1.0.0+4.0.9",
    ],
)
def test_a_longer_version_does_not_count_as_the_fixed_one(tmp_path: Path, trigger: str) -> None:
    """Reject prefixes, suffixes and dotted extensions of the fixed release."""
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


def test_main_fetches_once_per_id_per_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reuse records and 404s across files while checking each trigger independently."""
    other = tmp_path / "other"
    other.mkdir()
    missing = ("GHSA-b", "unreviewed")
    first = _exceptions(tmp_path, ("GHSA-a", "Trigger: filelock 4.0.9"), missing)
    second = _exceptions(other, ("GHSA-a", "Trigger: filelock 4.2.1"), missing)
    records = {"GHSA-a": _record(["4.0.9"]), "GHSA-b": None}
    fetch = Mock(side_effect=lambda vid: records[vid])
    monkeypatch.setattr(check_mod, "fetch_osv", fetch)
    monkeypatch.setattr("sys.argv", [str(CHECKER_PATH), "--osv-api", str(first), str(second)])
    for _ in range(2):
        assert check_mod.main() == 1
        output = capsys.readouterr()
        assert str(second) in output.err and str(first) not in output.err
        assert output.out.count("GHSA-b: not served") == 2
    assert fetch.call_args_list == [call("GHSA-a"), call("GHSA-b")] * 2


def test_main_limits_distinct_lookups_across_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """At the cap a repeat is free, but the next distinct ID must fail before fetching."""
    other = tmp_path / "other"
    other.mkdir()
    entries = [(f"GHSA-{n}", "unreviewed") for n in range(201)]
    first = _exceptions(tmp_path, *entries[:200])
    second = _exceptions(other, entries[0], entries[200])
    fetch = Mock(return_value=None)
    monkeypatch.setattr(check_mod, "fetch_osv", fetch)
    monkeypatch.setattr("sys.argv", [str(CHECKER_PATH), "--osv-api", str(first), str(second)])
    status = check_mod.main()
    output = capsys.readouterr()
    assert status == 1
    assert "OSV lookup limit of 200" in output.err
    assert f"{second}: GHSA-0: not served" in output.out
    assert fetch.call_args_list == [call(vid) for vid, _ in entries[:200]]


@pytest.fixture
def https(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Replace the HTTPS constructor and record backoff without network access or delays."""
    constructor = Mock()
    monkeypatch.setattr(check_mod.http.client, "HTTPSConnection", constructor)
    monkeypatch.setattr(check_mod.time, "sleep", Mock())
    return constructor


def _response(status: int) -> Mock:
    """Serve a JSON record on success and no usable body on error."""
    return Mock(status=status, read=Mock(return_value=b'{"affected": []}' if status == 200 else b""))


@pytest.mark.parametrize("vid", ["", ".", "..", "GHSA-a/b", "GHSA-ä", "GHSA-a?x", "GHSA-a\n", "GHSA-%2F"])
def test_fetch_rejects_invalid_ids_before_connecting(https: Mock, vid: str) -> None:
    """Only a single advisory ID can occupy the request path segment."""
    with pytest.raises(ValueError, match="Invalid OSV ID"):
        check_mod.fetch_osv(vid)
    assert https.call_args_list == []


def test_fetch_quotes_the_id(https: Mock) -> None:
    """Send only an escaped path to the fixed OSV host."""
    connection = https.return_value
    connection.getresponse.return_value = _response(200)
    assert check_mod.fetch_osv("RHSA-2026:ab_1.2") == {"affected": []}
    assert https.call_args_list == [call("api.osv.dev", timeout=30, context=check_mod._TLS)]
    assert connection.request.call_args_list == [call("GET", "/v1/vulns/RHSA-2026%3Aab_1.2")]
    assert connection.close.call_args_list == [call()]


def test_fetch_maps_404_to_none(https: Mock) -> None:
    """An unserved advisory is not retried."""
    https.return_value.getresponse.return_value = _response(404)
    assert check_mod.fetch_osv("GHSA-a") is None
    assert check_mod.time.sleep.call_args_list == []


@pytest.mark.parametrize("first", [_response(429), _response(503), TimeoutError("timeout"), HTTPException("dropped")])
def test_fetch_retries_a_transient_failure(https: Mock, first: Mock | OSError | HTTPException) -> None:
    """Close each attempt and retry a transient status or transport failure after backoff."""
    connection = https.return_value
    connection.getresponse.side_effect = [first, _response(200)]
    assert check_mod.fetch_osv("GHSA-a") == {"affected": []}
    assert connection.request.call_args_list == [call("GET", "/v1/vulns/GHSA-a")] * 2
    assert connection.close.call_args_list == [call(), call()]
    assert check_mod.time.sleep.call_args_list == [call(2.0)]


@pytest.mark.parametrize("failure,cause", [(_response(500), "HTTP 500"), (OSError("reset"), "reset")])
def test_fetch_gives_up_after_the_last_attempt_naming_the_id(https: Mock, failure: Mock | OSError, cause: str) -> None:
    """Report the final cause with the ID and never sleep after the last attempt."""
    https.return_value.getresponse.side_effect = [failure] * 3
    with pytest.raises(RuntimeError, match=f"GHSA-a.*{cause}"):
        check_mod.fetch_osv("GHSA-a")
    assert https.call_args_list == [call("api.osv.dev", timeout=30, context=check_mod._TLS)] * 3
    assert check_mod.time.sleep.call_args_list == [call(2.0), call(4.0)]


@pytest.mark.parametrize("status", [302, 400])
def test_fetch_does_not_retry_or_follow_a_redirect(https: Mock, status: int) -> None:
    """Fail immediately for redirects and permanent client errors."""
    https.return_value.getresponse.return_value = _response(status)
    with pytest.raises(RuntimeError, match=f"HTTP {status}"):
        check_mod.fetch_osv("GHSA-a")
    assert check_mod.time.sleep.call_args_list == []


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


def test_fetch_verifies_certificate_and_hostname() -> None:
    """The context handed to HTTPSConnection checks the chain and the hostname."""
    assert check_mod._TLS.verify_mode == ssl.CERT_REQUIRED
    assert check_mod._TLS.check_hostname is True
