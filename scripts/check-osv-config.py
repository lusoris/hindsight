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
- one "Evidence: " clause preceded by a space and ending at ". Trigger:".
  A second "Evidence:" anywhere in the reason is invalid. Separate items with
  "; " and put any explanation after a space. Only the first token of each
  item is checked. It must name an existing tracked file or a directory
  containing a tracked file, relative to the nearest directory with a .git
  entry at or above the TOML file. A symlink and its resolved target must
  both be tracked. The root itself and paths containing a .git component
  are invalid. Tracked means in the index git uses for this commit: inside a
  hook for a commit that names its paths, that is the hook's GIT_INDEX_FILE.
  Commands in the explanation are never rerun;
- no id listed twice in one file;
- a lockfile next to it, since osv-scanner applies the file only to lockfiles in
  its own directory (the gate passes no --config).

With --osv-api it fetches each distinct advisory once across all files. When
OSV lists fixes, the entry's "Trigger:" must name a first fixed release for
an affected package mentioned in the reason, or any affected package if none
is mentioned. This check is a floor. It does not parse the condition's wording
to decide whether the exception actually ends at that release.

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
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable
from contextlib import closing
from functools import cache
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


def git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"}}


@cache
def git_directory(root: Path) -> Path:
    output = subprocess.check_output(["git", "-C", root, "rev-parse", "--absolute-git-dir"], env=git_env())
    return Path(os.fsdecode(output).removesuffix("\n"))


def tracked_paths(root: Path) -> tuple[set[Path], set[Path]]:
    """Use a partial commit's temporary index only for its own worktree."""
    if index := os.environ.get("GIT_INDEX_FILE"):
        # Resolve relative to the hook's working directory before git -C changes it.
        candidate = Path(index).resolve()
        if git_directory(root) in candidate.parents:
            return _tracked_paths(root, candidate)
        _note_foreign_index(candidate, root)
    return _tracked_paths(root, None)


@cache
def _note_foreign_index(index: Path, root: Path) -> None:
    print(
        f"check-osv-config: GIT_INDEX_FILE {index} is not in the git directory of {root}; using its default index",
        file=sys.stderr,
    )


@cache
def _tracked_paths(root: Path, index: Path | None) -> tuple[set[Path], set[Path]]:
    """Read each worktree and index pair once."""
    env = git_env()
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    output = subprocess.check_output(["git", "-C", root, "ls-files", "-z"], env=env)
    files = {Path(os.fsdecode(name)) for name in output.split(b"\0") if name}
    directories = {parent for path in files for parent in path.parents if parent.parts}
    return files, directories


def check_evidence(reason: str, root: Path, where: str) -> list[str]:
    before, marker, rest = reason.partition("Evidence: ")
    if not marker or reason.count("Evidence:") != 1 or not before.endswith(" ") or "Trigger:" in before:
        return [f"{where}: reason must contain exactly one Evidence: clause before Trigger:"]
    evidence, trigger, _ = rest.partition(". Trigger:")
    if not trigger:
        return [f"{where}: Evidence: clause must end with '. Trigger:'"]

    try:
        files, directories = tracked_paths(root)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        return [f"{where}: cannot list tracked Evidence: paths in {root} ({exc})"]

    problems = (
        evidence_item_problem(item.partition(" ")[0], root, files, directories) for item in evidence.split("; ")
    )
    return [f"{where}: Evidence: {problem}" for problem in problems if problem]


def evidence_item_problem(name: str, root: Path, files: set[Path], directories: set[Path]) -> str | None:
    """Why one evidence path is refused, or None when it names tracked repository content."""
    if not name:
        return "item must start with a repository path"
    path = Path(name)
    if path.is_absolute() or ".." in path.parts:
        return f"path {name!r} must be relative to the repository root"
    try:
        target = (root / path).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return f"path {name!r} does not exist or cannot be resolved"
    if not target.is_relative_to(root) or not (target.is_file() or target.is_dir()):
        return f"path {name!r} must be a file or directory in the repository"
    relative = target.relative_to(root)
    if target == root or ".git" in path.parts or ".git" in relative.parts:
        return f"path {name!r} must not name the repository root or Git metadata"
    # Git indexes a symlink as a file even when it points to a directory.
    if path != relative and path not in files:
        if (root / path).is_symlink():
            return f"path {name!r} must be a tracked symlink"
        return f"path {name!r} goes through a symlinked directory; name the real path {str(relative)!r}"
    if relative not in (directories if target.is_dir() else files):
        if path != relative:
            return f"path {name!r} resolves to untracked target {str(relative)!r}"
        return f"path {name!r} must be a tracked file or contain a tracked file"
    return None


def repository_root(path: Path) -> Path | None:
    """The nearest directory at or above path's directory that holds a .git entry.

    Not `git rev-parse --show-toplevel`: inside a git hook GIT_DIR is set, and git then
    takes the current directory as the work tree, so the root would be the toml's own
    directory and every evidence path would look missing.
    """
    for directory in [path.resolve().parent, *path.resolve().parent.parents]:
        if (directory / ".git").exists():
            return directory
    return None


def check_entry(entry: dict, root: Path, where: str) -> list[str]:
    errors = [f"{where}: unknown key {key!r}" for key in sorted(set(entry) - ENTRY_KEYS)]
    errors += [f"{where}: missing {key!r}" for key in sorted(ENTRY_KEYS - set(entry))]
    if "ignoreUntil" in entry and not isinstance(entry["ignoreUntil"], datetime.date):
        errors.append(f"{where}: ignoreUntil is not a date")
    reason = str(entry.get("reason", ""))
    if not reason.startswith("category "):
        errors.append(f"{where}: reason must start with its exception category")
    errors.extend(check_evidence(reason, root, where))
    return errors


def check_file(path: Path) -> list[str]:
    errors: list[str] = []
    try:
        data = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        return [f"{path}: does not parse ({exc}); osv-scanner would skip it"]
    root = repository_root(path)
    if root is None:
        return [f"{path}: no .git at or above it; cannot resolve Evidence: paths"]
    for key in sorted(set(data) - TOP_KEYS):
        errors.append(f"{path}: unknown top-level key {key!r}")
    seen: set[str] = set()
    for n, entry in enumerate(data.get("IgnoredVulns", []), start=1):
        where = f"{path}: IgnoredVulns #{n}"
        errors.extend(check_entry(entry, root, where))
        vid = entry.get("id")
        if vid in seen:
            errors.append(f"{where}: id {vid} listed twice")
        seen.add(vid)
    if not any((path.parent / name).exists() for name in LOCKFILES):
        errors.append(f"{path}: no lockfile in {path.parent}; the file applies to nothing")
    return errors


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
            with closing(http.client.HTTPSConnection("api.osv.dev", timeout=30)) as connection:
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
    """Whether *text* names *version* itself, not a longer one it is a prefix or part of."""
    return re.search(rf"(?<![\w.]){re.escape(version)}(?![\w-]|\.\w)", text) is not None


def check_triggers(path: Path, fetch: Fetch, unchecked: list[str]) -> list[str]:
    """Check each trigger against the fixes for packages named in its reason."""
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
        mentioned = [
            name for name in fixed if name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", reason, re.IGNORECASE)
        ]
        packages = mentioned or fixed.keys()
        trigger = reason.partition("Trigger:")[2]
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
