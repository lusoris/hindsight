#!/usr/bin/env python3
"""Refuse an osv-scanner.toml that osv-scanner would skip or apply to nothing.

osv-scanner logs "Ignored invalid config file" and carries on when a config does
not parse, so a broken exception file silently drops every exception in its
directory. This check fails instead. For each osv-scanner.toml it is given it
requires:

- a strict TOML parse (duplicate keys refused);
- only the keys listed below (allow-list, not a deny-list);
- id, ignoreUntil (a date) and reason on every [[IgnoredVulns]] entry, with the
  reason naming its exception category;
- no id listed twice in one file;
- a lockfile next to it, since osv-scanner applies the file only to lockfiles in
  its own directory (the gate passes no --config).

With --osv-api it fetches each distinct advisory once across all files. When
OSV lists fixes, the entry's "Trigger:" must name a first fixed release for
an affected package named in the trigger. If the trigger names no affected
package, compare against those named in the reason, or all affected packages
if the reason names none. This check is a floor. It does not parse the
condition's wording to decide whether the exception actually ends at that release.

An id OSV does not serve (an unreviewed GitHub advisory) is listed as unchecked.
Other API failures and exceeding the lookup limit fail the check. CI runs it
(scripts/check-osv-config.sh with CHECK_OSV_API=1). Local hooks run offline.

With --changed it instead reads the paths a pull request changes from stdin,
one per line, and fails when any of them is an exception file or part of this
gate, unless OSV_EXCEPTION_APPROVED=1. The osv-exception-approval workflow sets
that only when the pull request carries the osv-exception label, which needs
triage or write access to apply, so the author of a pull request cannot add an
exception for an advisory their own change brings in, nor weaken the check.
That workflow runs from the base branch (pull_request_target) and executes no
pull request code, so the pull request cannot change the copy that judges it.

scripts/check-osv-config.sh builds the file lists from git.

usage: check-osv-config.py [--osv-api] FILE...
       git diff --name-only BASE HEAD | check-osv-config.py --changed
"""

from __future__ import annotations

import argparse
import datetime
import http.client
import json
import os
import re
import ssl
import sys
import time
import urllib.parse
from collections.abc import Callable, Iterable
from contextlib import closing
from pathlib import Path
from typing import Any

# isort: split
# tomllib is stdlib from 3.11 on; the split keeps the block sorted for linters
# that assume an older target and would file it under third-party.
try:
    import tomllib
except ModuleNotFoundError:
    sys.exit("check-osv-config: needs Python 3.11 or newer (tomllib)")

TOP_KEYS = {"IgnoredVulns"}
ENTRY_KEYS = {"id", "ignoreUntil", "reason"}
LOCKFILES = {
    "Cargo.lock",
    "go.mod",
    "package-lock.json",
    "pnpm-lock.yaml",
    "poetry.lock",
    "requirements.txt",
    "uv.lock",
    "yarn.lock",
}

# Paths whose change needs the osv-exception label: every exception file, and
# the files that make up this gate.
GATED = re.compile(
    r"(?:^|/)osv-scanner\.toml$"
    r"|^scripts/check-osv-config\.(?:py|sh)$"
    r"|^\.github/workflows/osv-(?:scanner|exception-approval)\.yml$"
)


def check_changed(paths: list[str]) -> int:
    gated = [p for p in paths if GATED.search(p)]
    if not gated:
        print(f"check-osv-config: {len(paths)} paths changed, none gated")
        return 0
    if os.environ.get("OSV_EXCEPTION_APPROVED") == "1":
        print(f"check-osv-config: {len(gated)} gated paths changed, approved by label")
        return 0
    for p in gated:
        print(f"{p}: changed without the osv-exception label", file=sys.stderr)
    return 1


def check_file(path: Path) -> list[str]:
    errors: list[str] = []
    try:
        data = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        return [f"{path}: does not parse ({exc}); osv-scanner would skip it"]
    for key in sorted(set(data) - TOP_KEYS):
        errors.append(f"{path}: unknown top-level key {key!r}")
    seen: set[str] = set()
    for n, entry in enumerate(data.get("IgnoredVulns", []), start=1):
        where = f"{path}: IgnoredVulns #{n}"
        for key in sorted(set(entry) - ENTRY_KEYS):
            errors.append(f"{where}: unknown key {key!r}")
        for key in sorted(ENTRY_KEYS - set(entry)):
            errors.append(f"{where}: missing {key!r}")
        vid = entry.get("id")
        if vid in seen:
            errors.append(f"{where}: id {vid} listed twice")
        seen.add(vid)
        if "ignoreUntil" in entry and not isinstance(entry["ignoreUntil"], datetime.date):
            errors.append(f"{where}: ignoreUntil is not a date")
        if not str(entry.get("reason", "")).startswith("category "):
            errors.append(f"{where}: reason must start with its exception category")
    if not any((path.parent / name).exists() for name in LOCKFILES):
        errors.append(f"{path}: no lockfile in {path.parent}; the file applies to nothing")
    return errors


# Certificate chain and hostname verification, stated rather than left to the interpreter default.
_TLS = ssl.create_default_context()
OSV_ID = re.compile(r"[A-Za-z0-9._:-]+")
MAX_OSV_LOOKUPS = 200
OsvRecord = dict[str, Any]
# Fetches one OSV record by id; None when OSV does not serve that id.
Fetch = Callable[[str], OsvRecord | None]


# A 429, a 5xx or a dropped connection is retried, so one OSV hiccup does not
# turn the daily scheduled scan red; a 404 means OSV does not serve the id.
FETCH_ATTEMPTS = 3
FETCH_BACKOFF_SECONDS = 2.0


def fetch_osv(vid: str) -> OsvRecord | None:
    """Fetch one OSV record, retrying transient failures and returning None for a 404."""
    # Quoting leaves dots intact, so reject path segments that navigate directories.
    if not isinstance(vid, str) or not OSV_ID.fullmatch(vid) or vid in (".", ".."):
        raise ValueError(f"Invalid OSV ID: {vid!r}")
    path = "/v1/vulns/" + urllib.parse.quote(vid, safe="")
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            # nosemgrep: python.lang.security.audit.httpsconnection-detected.httpsconnection-detected -- the rule flags any HTTPSConnection because old Pythons skipped certificate checks; this passes ssl.create_default_context() explicitly, which verifies the chain and the hostname on every supported Python, to the fixed host api.osv.dev (the urlopen it replaced accepted file:// URLs); category D, expires 2027-04-20, ends when the scanner rule is retired or the fetch moves to an HTTP client library
            with closing(http.client.HTTPSConnection("api.osv.dev", timeout=30, context=_TLS)) as connection:
                connection.request("GET", path)
                with closing(connection.getresponse()) as response:
                    status = response.status
                    if 200 <= status < 300:
                        return json.load(response)
            if status == 404:
                return None
            if attempt == FETCH_ATTEMPTS or not (status == 429 or 500 <= status < 600):
                raise RuntimeError(f"OSV lookup of {vid} failed: HTTP {status}")
        except (OSError, http.client.HTTPException) as exc:
            if attempt == FETCH_ATTEMPTS:
                raise RuntimeError(f"OSV lookup of {vid} failed: {exc}") from exc
        time.sleep(FETCH_BACKOFF_SECONDS * attempt)
    raise AssertionError("unreachable")


class LookupLimitExceeded(RuntimeError):
    """The run has exhausted its budget for distinct advisory IDs."""


def bounded_fetch(fetch: Fetch) -> Fetch:
    """Share one lookup budget and cache, including 404s, across a run's files."""
    records: dict[str, OsvRecord | None] = {}

    def lookup(vid: str) -> OsvRecord | None:
        """Charge only the first lookup of each advisory ID."""
        if vid not in records:
            if len(records) >= MAX_OSV_LOOKUPS:
                raise LookupLimitExceeded(f"OSV lookup limit of {MAX_OSV_LOOKUPS} distinct IDs exceeded")
            records[vid] = fetch(vid)
        return records[vid]

    return lookup


def fixed_versions(record: OsvRecord) -> dict[str, set[str]]:
    """Keep every affected package, collecting only ECOSYSTEM and SEMVER fixes."""
    fixed: dict[str, set[str]] = {}
    for affected in record.get("affected", []):
        package = affected.get("package", {}).get("name", "")
        # An empty set still prevents a named package from borrowing another's fix.
        fixed.setdefault(package, set()).update(
            event["fixed"]
            for rng in affected.get("ranges", [])
            if rng.get("type") in ("ECOSYSTEM", "SEMVER")
            for event in rng.get("events", [])
            if "fixed" in event
        )
    return fixed


def names_version(text: str, version: str) -> bool:
    """Match a complete release, excluding fragments of prerelease and build identifiers."""
    return re.search(rf"(?<![\w.])(?<![\w.][+-]){re.escape(version)}(?![\w-]|\.\w)", text) is not None


def named_packages(text: str, packages: Iterable[str]) -> list[str]:
    """Match whole package names while allowing a sentence to end after the name."""
    return [
        name
        for name in packages
        if name and re.search(rf"(?<![\w/@.-]){re.escape(name)}(?![\w/-]|\.\w)", text, re.IGNORECASE)
    ]


def check_triggers(path: Path, fetch: Fetch, unchecked: list[str]) -> list[str]:
    """Prefer packages named in the trigger, then the reason, then all affected packages."""
    errors: list[str] = []
    try:
        data = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError:
        return errors  # check_file reports it
    for n, entry in enumerate(data.get("IgnoredVulns", []), start=1):
        vid = entry.get("id")
        if not vid:
            continue
        try:
            record = fetch(vid)
        except LookupLimitExceeded as exc:
            errors.append(f"{path}: IgnoredVulns #{n} {vid}: {exc}")
            break
        if record is None:
            unchecked.append(f"{path}: {vid}")
            continue
        fixed = fixed_versions(record)
        if not any(fixed.values()):
            continue
        reason = str(entry.get("reason", ""))
        # tomllib drops comments, so a package named only there cannot narrow the check.
        trigger = reason.partition("Trigger:")[2]
        packages = named_packages(trigger, fixed) or named_packages(reason, fixed) or fixed.keys()
        if not any(names_version(trigger, version) for name in packages for version in fixed[name]):
            choices = "; ".join(
                f"{name or 'unknown package'}: {', '.join(sorted(fixed[name])) or 'no fixed release'}"
                for name in sorted(packages)
            )
            errors.append(
                f"{path}: IgnoredVulns #{n} {vid}: the trigger names none of the fixed versions "
                f"({choices}); name the first release that fixes this advisory"
            )
    return errors


def main() -> int:
    """Check changed paths or validate the supplied configs with one optional OSV budget."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("files", nargs="*", type=Path)
    parser.add_argument("--changed", action="store_true", help="gate paths read from stdin")
    parser.add_argument("--osv-api", action="store_true", help="check each trigger against OSV's fixed versions")
    args = parser.parse_args()
    configs: list[Path] = args.files
    if args.changed:
        if configs:
            parser.error("--changed reads paths from stdin, not arguments")
        return check_changed([line for line in sys.stdin.read().splitlines() if line])
    if not configs:
        print("check-osv-config: no osv-scanner.toml given", file=sys.stderr)
        return 1
    errors = [e for p in configs for e in check_file(p)]
    unchecked: list[str] = []
    if args.osv_api:
        fetch = bounded_fetch(fetch_osv)
        for path in configs:
            errors.extend(check_triggers(path, fetch, unchecked))
    for e in errors:
        print(e, file=sys.stderr)
    for u in unchecked:
        print(f"{u}: not served by OSV, trigger not checked")
    summary = f"check-osv-config: {len(configs)} files, {len(errors)} errors"
    if args.osv_api:
        summary += f", {len(unchecked)} ids OSV does not serve"
    print(summary)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
