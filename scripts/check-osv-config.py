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
  A second "Evidence:" or "Trigger:" anywhere in the reason is invalid, so
  every check reads the same trigger. Separate items with "; " and put any
  explanation after a space. Only the first token of each item is checked. It
  must name a tracked file or a directory containing a tracked file, relative
  to the nearest directory with a .git entry at or above the TOML file. A
  symlink and its resolved target must both be tracked. The root itself is
  invalid. Tracked means in the tree git would commit from the index it uses
  now: inside a hook for a commit that names its paths, that is the hook's
  GIT_INDEX_FILE. Symlinks are followed inside that tree, never on disk.
  Commands in the explanation are never rerun;
- no id listed twice in one file;
- a lockfile next to it, since osv-scanner applies the file only to lockfiles in
  its own directory (the gate passes no --config).

With --staged it checks every exception file of the given tree, with the content
and the lockfiles that tree holds. Files given by name are read from disk.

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
NUL-separated, and fails when any of them is an exception file or part of this
gate, unless OSV_EXCEPTION_APPROVED=1. The osv-exception-approval workflow sets
that only when the pull request carries the osv-exception label, which needs
triage or write access to apply, so the author of a pull request cannot add an
exception for an advisory their own change brings in, nor weaken the check.
That workflow runs from the base branch (pull_request_target) and executes no
pull request code, so the pull request cannot change the copy that judges it.

scripts/check-osv-config.sh builds the file lists from git.

usage: check-osv-config.sh [--files FILE...]
       check-osv-config.py [--osv-api] --tree ROOT LIST BLOBS (--staged | FILE...)
       git diff --name-only -z BASE HEAD | check-osv-config.py --changed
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
from dataclasses import dataclass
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


CONFIG_NAME = "osv-scanner.toml"
SYMLINK_MODE = "120000"
# Linux gives up after 40 links in one lookup.
MAX_LINKS = 40


@dataclass(frozen=True)
class TreeEntry:
    """One file or symlink of a tree, as git ls-tree reports it."""

    mode: str
    blob: str
    path: Path

    @property
    def needs_content(self) -> bool:
        """Only link targets and exception files are read; every other file only has to exist."""
        return self.mode == SYMLINK_MODE or self.path.name == CONFIG_NAME


def read_listing(listing: Path) -> list[TreeEntry]:
    """Decode git ls-tree -r -z without treating quotes or newlines as separators."""
    output = listing.read_bytes()
    if output and not output.endswith(b"\0"):
        raise ValueError("incomplete git ls-tree record")
    entries = []
    for record in output.split(b"\0")[:-1]:
        meta, _, name = record.partition(b"\t")
        mode, kind, blob = meta.decode("ascii").split(" ")
        # A submodule is a commit of another repository, not content of this one.
        if kind == "blob":
            entries.append(TreeEntry(mode, blob, Path(os.fsdecode(name))))
    return entries


def read_blobs(batch: Path) -> dict[str, bytes]:
    """Decode git cat-file --batch: a header with the size, that many bytes and a newline."""
    blobs: dict[str, bytes] = {}
    with batch.open("rb") as stream:
        while header := stream.readline():
            fields = header.decode("ascii").split()
            if len(fields) != 3 or fields[1] != "blob":
                raise ValueError(f"unexpected git cat-file record {header!r}")
            size = int(fields[2])
            content = stream.read(size + 1)
            if len(content) != size + 1:
                raise ValueError("incomplete git cat-file record")
            blobs[fields[0]] = content[:-1]
    return blobs


@dataclass(frozen=True)
class StagedTree:
    """What one worktree's next commit would contain, shared across its exception files."""

    files: set[Path]
    directories: set[Path]
    links: dict[Path, str]
    configs: dict[Path, bytes]

    @classmethod
    def load(cls, listing: Path, batch: Path) -> StagedTree:
        """Combine a listing with the content of its links and exception files."""
        entries = read_listing(listing)
        blobs = read_blobs(batch)
        missing = [str(entry.path) for entry in entries if entry.needs_content and entry.blob not in blobs]
        if missing:
            raise ValueError(f"no content for {', '.join(missing)}")
        links = {e.path: os.fsdecode(blobs[e.blob]) for e in entries if e.mode == SYMLINK_MODE}
        return cls(
            files={e.path for e in entries},
            directories={parent for e in entries for parent in e.path.parents if parent.parts},
            links=links,
            configs={e.path: blobs[e.blob] for e in entries if e.needs_content and e.path not in links},
        )

    def resolve(self, name: str) -> Path | None:
        """Follow a path's symlinks as a clean checkout would, or None when it leaves the tree or cannot resolve."""
        resolved: list[str] = []
        pending = name.split("/")[::-1]
        followed = 0
        while pending:
            part = pending.pop()
            if part in ("", ".", ".."):
                # The system looks these up in a directory, so "file/.." fails there too.
                if resolved and Path(*resolved) not in self.directories:
                    return None
                if part == "..":
                    if not resolved:
                        return None
                    resolved.pop()
                continue
            target = self.links.get(Path(*resolved, part))
            if target is None:
                resolved.append(part)
                continue
            followed += 1
            # No checkout can create a link with an empty target.
            if not target or target.startswith("/") or followed > MAX_LINKS:
                return None
            pending.extend(target.split("/")[::-1])
        return Path(*resolved)


def check_evidence(reason: str, where: str, tree: StagedTree) -> list[str]:
    """Check each evidence token against the config's own repository."""
    before, marker, rest = reason.partition("Evidence: ")
    if not marker or reason.count("Evidence:") != 1 or not before.endswith(" ") or "Trigger:" in before:
        return [f"{where}: reason must contain exactly one Evidence: clause before Trigger:"]
    evidence, delimiter, trigger = rest.partition(". Trigger:")
    if not delimiter:
        return [f"{where}: Evidence: clause must end with '. Trigger:'"]
    if reason.count("Trigger:") != 1:
        return [f"{where}: reason must contain Trigger: once, after the Evidence: clause"]
    if not trigger.strip():
        return [f"{where}: Trigger: clause is empty; name the condition that ends the exception"]

    # Split on every semicolon so no path hides behind a separator without its space.
    first, *others = evidence.split(";")
    if any(not item.startswith(" ") for item in others):
        return [f"{where}: Evidence: separate items with '; ' (a semicolon and one space)"]
    items = [first, *(item[1:] for item in others)]
    problems = (evidence_item_problem(item.partition(" ")[0], tree) for item in items)
    return [f"{where}: Evidence: {problem}" for problem in problems if problem]


def evidence_item_problem(name: str, tree: StagedTree) -> str | None:
    """Why one evidence path is refused, or None when it names tracked repository content."""
    if not name:
        return "item must start with a repository path"
    path = Path(name)
    if path.is_absolute() or ".." in path.parts:
        return f"path {name!r} must be relative to the repository root"
    target = tree.resolve(name)
    if target is None:
        return f"path {name!r} does not resolve to a file or directory in the repository"
    if not target.parts:
        return f"path {name!r} must not name the repository root"
    if target not in tree.files and target not in tree.directories:
        if path != target:
            return f"path {name!r} resolves to untracked target {str(target)!r}"
        return f"path {name!r} must be a tracked file or contain a tracked file"
    # Git lists a symlink as a file even when it points to a directory.
    if path != target and path not in tree.files:
        return f"path {name!r} goes through a symlinked directory; name the real path {str(target)!r}"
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


@dataclass(frozen=True)
class Config:
    """One exception file, with the content and surroundings it is judged by."""

    path: Path
    root: Path | None
    content: bytes
    has_lockfile: bool

    @classmethod
    def from_disk(cls, path: Path) -> Config:
        """Read a file that was given by name."""
        has_lockfile = any((path.parent / name).exists() for name in LOCKFILES)
        return cls(path, repository_root(path), path.read_bytes(), has_lockfile)

    def parse(self) -> dict[str, Any]:
        """Parse the content; TOML is UTF-8, and a decoding error is a ValueError like a syntax error."""
        return tomllib.loads(self.content.decode("utf-8"))


@dataclass(frozen=True)
class StagedConfigs:
    """Every exception file of a tree, and an error for each link that leads to none."""

    configs: list[Config]
    errors: list[str]


def staged_configs(root: Path, tree: StagedTree) -> StagedConfigs:
    """Collect the exception files of a tree.

    A link has to lead to a file that is itself named osv-scanner.toml. The label gate
    (GATED) matches paths by that name, so exceptions kept under another name could
    change later without the osv-exception label.
    """
    configs: list[Config] = []
    errors: list[str] = []
    for path in sorted(path for path in tree.files if path.name == CONFIG_NAME):
        target = tree.resolve(str(path))
        if target not in tree.configs:
            errors.append(
                f"{path}: symlink to {tree.links[path]} does not lead to a tracked {CONFIG_NAME}"
                f" in the repository being checked ({root}); the osv-exception label gate"
                f" only sees changes to files of that name"
            )
            continue
        has_lockfile = any(tree.resolve(str(path.parent / name)) in tree.files for name in LOCKFILES)
        configs.append(Config(path, root, tree.configs[target], has_lockfile))
    return StagedConfigs(configs, errors)


def check_entry(entry: dict, where: str, tree: StagedTree) -> list[str]:
    """Validate one exception and its evidence against the same tree."""
    errors = [f"{where}: unknown key {key!r}" for key in sorted(set(entry) - ENTRY_KEYS)]
    errors += [f"{where}: missing {key!r}" for key in sorted(ENTRY_KEYS - set(entry))]
    if "ignoreUntil" in entry and not isinstance(entry["ignoreUntil"], datetime.date):
        errors.append(f"{where}: ignoreUntil is not a date")
    reason = str(entry.get("reason", ""))
    if not reason.startswith("category "):
        errors.append(f"{where}: reason must start with its exception category")
    errors.extend(check_evidence(reason, where, tree))
    return errors


def check_config(config: Config, trees: dict[Path, StagedTree]) -> list[str]:
    """Validate a config using only the tree supplied for its nearest Git root."""
    errors: list[str] = []
    path = config.path
    try:
        data = config.parse()
    except ValueError as exc:
        return [f"{path}: does not parse ({exc}); osv-scanner would skip it"]
    if config.root is None:
        return [f"{path}: no .git at or above it; cannot resolve Evidence: paths"]
    if config.root not in trees:
        return [f"{path}: cannot list tracked Evidence: paths in {config.root} (no index listing)"]
    for key in sorted(set(data) - TOP_KEYS):
        errors.append(f"{path}: unknown top-level key {key!r}")
    seen: set[str] = set()
    for n, entry in enumerate(data.get("IgnoredVulns", []), start=1):
        where = f"{path}: IgnoredVulns #{n}"
        errors.extend(check_entry(entry, where, trees[config.root]))
        vid = entry.get("id")
        if vid in seen:
            errors.append(f"{where}: id {vid} listed twice")
        seen.add(vid)
    if not config.has_lockfile:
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


def check_triggers(config: Config, fetch: Fetch, unchecked: list[str]) -> list[str]:
    """Prefer packages named in the trigger, then the reason, then all affected packages."""
    errors: list[str] = []
    path = config.path
    try:
        data = config.parse()
    except ValueError:
        return errors  # check_config reports it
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


def validate_configs(configs: list[Config], trees: dict[Path, StagedTree], osv_api: bool, errors: list[str]) -> int:
    """Share the advisory cache and lookup budget across all configs, adding to the errors found while loading them."""
    errors = errors + [e for config in configs for e in check_config(config, trees)]
    unchecked: list[str] = []
    if osv_api:
        fetch = bounded_fetch(fetch_osv)
        for config in configs:
            errors.extend(check_triggers(config, fetch, unchecked))
    for e in errors:
        print(e, file=sys.stderr)
    for u in unchecked:
        print(f"{u}: not served by OSV, trigger not checked")
    summary = f"check-osv-config: {len(configs)} files, {len(errors)} errors"
    if osv_api:
        summary += f", {len(unchecked)} ids OSV does not serve"
    print(summary)
    return 1 if errors else 0


def parse_args() -> argparse.Namespace:
    """Read the options of the wrapper."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("files", nargs="*", type=Path)
    parser.add_argument("--roots", action="store_true", help="print distinct config roots, NUL-separated")
    parser.add_argument("--needed-blobs", type=Path, metavar="LIST", help="print the blob ids to read for a listing")
    parser.add_argument("--tree", nargs=3, action="append", default=[], type=Path, metavar=("ROOT", "LIST", "BLOBS"))
    parser.add_argument("--staged", action="store_true", help="check every exception file of the given trees")
    parser.add_argument("--changed", action="store_true", help="gate NUL-separated paths read from stdin")
    parser.add_argument("--osv-api", action="store_true", help="check each trigger against OSV's fixed versions")
    args = parser.parse_args()
    if args.changed and args.files:
        parser.error("--changed reads paths from stdin, not arguments")
    return args


def print_needed_blobs(listing: Path) -> None:
    """Print the blob ids whose content the check of a listing needs, one per line."""
    for blob in dict.fromkeys(entry.blob for entry in read_listing(listing) if entry.needs_content):
        print(blob)


def print_roots(paths: list[Path]) -> None:
    """Print the distinct repository roots of the configs, NUL-separated."""
    for root in dict.fromkeys(repository_root(path) for path in paths):
        if root is not None:  # check_config reports configs outside a repository.
            sys.stdout.buffer.write(os.fsencode(root) + b"\0")


def validate(args: argparse.Namespace) -> int:
    """Load the staged trees, then check the given and the staged configs against them."""
    trees: dict[Path, StagedTree] = {}
    for root, listing, blobs in args.tree:
        try:
            trees[root] = StagedTree.load(listing, blobs)
        except (OSError, ValueError) as exc:
            print(f"check-osv-config: cannot list tracked Evidence: paths in {root} ({exc})", file=sys.stderr)
            return 1
    configs = [Config.from_disk(path) for path in args.files]
    errors: list[str] = []
    if args.staged:
        for root, tree in trees.items():
            staged = staged_configs(root, tree)
            configs += staged.configs
            errors += staged.errors
    if not configs and not errors:
        print("check-osv-config: no osv-scanner.toml given", file=sys.stderr)
        return 1
    return validate_configs(configs, trees, args.osv_api, errors)


def main() -> int:
    """Handle the change gate, root discovery and validation modes of the wrapper."""
    args = parse_args()
    if args.changed:
        return check_changed([os.fsdecode(path) for path in sys.stdin.buffer.read().split(b"\0") if path])
    if args.needed_blobs:
        print_needed_blobs(args.needed_blobs)
        return 0
    if args.roots:
        print_roots(args.files)
        return 0
    return validate(args)


if __name__ == "__main__":
    sys.exit(main())
