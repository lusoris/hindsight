#!/usr/bin/env python3
"""Check that a built wheel's published requirements resolve no forbidden packages.

Resolves the wheel once bare and once per declared extra across each requested
Python version using ``uv pip compile --no-config`` from an empty temporary
directory, so repository lockfiles, dependency overrides, and exclusions cannot
mask transitive dependencies that published installs would pull in.

Every target is resolved twice: to the newest and to the lowest versions the
requirements allow. The newest alone would pass a package whose minimum versions
still pull in a forbidden dependency, which an install into an existing
environment can keep. The lowest pass uses wheels only, because uv would otherwise
build very old source archives just to read their metadata.

Exit codes:
- 0: no forbidden package resolved for any target
- 1: at least one forbidden package resolved
- 2: missing/invalid wheel, missing ``uv``, or ``uv pip compile`` failure
"""

from __future__ import annotations

import argparse
import email.parser
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

_NORMALIZE_RE = re.compile(r"[-_.]+")
_REQ_NAME_RE = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
_VIA_LINE_RE = re.compile(r"^# via(?:\s+(.*))?$")
_VIA_CONT_RE = re.compile(r"^#\s{2,}(\S.*)$")

# Environment variables that let uv inject project-level overrides, exclusions,
# constraints, or configuration even when --no-config is passed on the CLI.
_STRIPPED_UV_ENV_VARS = frozenset(
    {
        "UV_BUILD_CONSTRAINT",
        "UV_CONFIG_FILE",
        "UV_CONSTRAINT",
        "UV_EXCLUDE",
        "UV_OVERRIDE",
        "UV_PROJECT",
        "UV_WORKING_DIR",
    }
)


# uv resolution strategy -> extra arguments for that pass.
_RESOLUTIONS: dict[str, tuple[str, ...]] = {
    "highest": (),
    "lowest": ("--only-binary", ":all:"),
}


class _ExecutionError(Exception):
    """Raised on wheel inspection or uv execution failures (exit code 2)."""


@dataclass(frozen=True)
class _WheelMetadata:
    """Distribution name and declared extras read from a wheel's METADATA."""

    name: str
    normalized_name: str
    extras: tuple[str, ...]


@dataclass(frozen=True)
class _ResolvedPackage:
    """One resolved package stanza from ``uv pip compile`` output."""

    name: str
    normalized_name: str
    spec: str
    parents: tuple[str, ...]


@dataclass(frozen=True)
class _Violation:
    """A forbidden package found during one resolution pass."""

    package: str
    extra: str | None
    python_version: str
    resolution: str
    forbidden_spec: str
    chain: str


@dataclass
class _CompileOutputParser:
    """Stateful line-by-line parser for ``uv pip compile`` annotation stanzas."""

    resolved: dict[str, _ResolvedPackage] = field(default_factory=dict)
    current_name: str | None = None
    current_spec: str | None = None
    current_parents: list[str] = field(default_factory=list)
    in_via_block: bool = False

    def flush(self) -> None:
        """Commit the active package stanza, if any, into ``resolved``."""
        if self.current_name is None or self.current_spec is None:
            return
        norm = _normalize_name(self.current_name)
        self.resolved[norm] = _ResolvedPackage(
            name=self.current_name,
            normalized_name=norm,
            spec=self.current_spec,
            parents=tuple(self.current_parents),
        )

    def _add_parent(self, raw_parent: str) -> None:
        """Record a normalized parent package token when valid and not duplicate."""
        parsed = _parse_parent_token(raw_parent)
        if parsed and parsed not in self.current_parents:
            self.current_parents.append(parsed)

    def _consume_comment(self, comment: str) -> None:
        """Process an indented annotation comment belonging to the current stanza."""
        via_match = _VIA_LINE_RE.match(comment)
        if via_match:
            inline_parent = via_match.group(1)
            if inline_parent:
                self._add_parent(inline_parent)
                self.in_via_block = False
            else:
                self.in_via_block = True
            return

        if not self.in_via_block:
            return
        cont_match = _VIA_CONT_RE.match(comment)
        if cont_match:
            self._add_parent(cont_match.group(1))
        else:
            self.in_via_block = False

    def consume_line(self, raw_line: str) -> None:
        """Process one line from ``uv pip compile`` stdout."""
        stripped = raw_line.strip()
        if not stripped:
            return
        if raw_line[0].isspace():
            self._consume_comment(stripped)
            return
        if stripped.startswith("#"):
            return
        self.flush()
        self.current_name = _extract_req_name(stripped)
        self.current_spec = stripped
        self.current_parents = []
        self.in_via_block = False


def _normalize_name(name: str) -> str:
    """Normalize a Python distribution name per PEP 503."""
    return _NORMALIZE_RE.sub("-", name.strip()).lower()


def _extract_req_name(text: str) -> str | None:
    """Extract the leading PEP 508 package name from a requirement or via entry."""
    match = _REQ_NAME_RE.match(text.strip())
    return match.group(1) if match else None


def _find_metadata_member(zf: zipfile.ZipFile) -> str:
    """Locate the top-level ``*.dist-info/METADATA`` member inside a wheel zip."""
    for member in zf.namelist():
        parts = member.split("/")
        if len(parts) == 2 and parts[0].endswith(".dist-info") and parts[1] == "METADATA":
            return member
    raise _ExecutionError("wheel archive contains no *.dist-info/METADATA entry")


def _read_raw_wheel_metadata(wheel_path: Path) -> str:
    """Read and decode the ``METADATA`` file from ``wheel_path``."""
    if not wheel_path.is_file():
        raise _ExecutionError(f"wheel file not found: {wheel_path}")
    if wheel_path.suffix.lower() != ".whl":
        raise _ExecutionError(f"expected a .whl file, got: {wheel_path}")
    try:
        with zipfile.ZipFile(wheel_path) as zf:
            member = _find_metadata_member(zf)
            return zf.read(member).decode("utf-8")
    except (OSError, zipfile.BadZipFile, UnicodeDecodeError) as exc:
        raise _ExecutionError(f"failed to read wheel {wheel_path}: {exc}") from exc


def _read_wheel_metadata(wheel_path: Path) -> _WheelMetadata:
    """Read package ``Name`` and ``Provides-Extra`` headers from ``wheel_path``."""
    raw_text = _read_raw_wheel_metadata(wheel_path)
    parsed = email.parser.Parser().parsestr(raw_text)
    raw_name = (parsed.get("Name") or "").strip()
    if not raw_name:
        raise _ExecutionError(f"wheel METADATA in {wheel_path} has no Name header")

    extras = list(dict.fromkeys(extra.strip() for extra in (parsed.get_all("Provides-Extra") or []) if extra.strip()))
    return _WheelMetadata(
        name=raw_name,
        normalized_name=_normalize_name(raw_name),
        extras=tuple(extras),
    )


def _clean_uv_env() -> dict[str, str]:
    """Return an environment mapping without project/override uv variables."""
    return {key: val for key, val in os.environ.items() if key not in _STRIPPED_UV_ENV_VARS}


def _compile_target(
    uv_bin: str,
    wheel_uri: str,
    package_name: str,
    extra: str | None,
    python_version: str,
    resolution: str,
) -> str:
    """Run ``uv pip compile`` for one `(extra, python_version, resolution)` target in an empty directory."""
    target_req = f"{package_name}[{extra}] @ {wheel_uri}\n" if extra else f"{package_name} @ {wheel_uri}\n"
    extra_label = extra if extra is not None else "none"
    target = f"{package_name} (extra={extra_label}, python={python_version}, resolution={resolution})"
    with tempfile.TemporaryDirectory(prefix="check-published-reqs-") as empty_dir:
        try:
            proc = subprocess.run(
                [
                    uv_bin,
                    "pip",
                    "compile",
                    "--no-config",
                    "--python-version",
                    python_version,
                    "--resolution",
                    resolution,
                    *_RESOLUTIONS[resolution],
                    "-",
                ],
                input=target_req,
                cwd=empty_dir,
                env=_clean_uv_env(),
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            raise _ExecutionError(f"uv failed to start for {target}: {exc}") from exc

    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit status {proc.returncode}"
        raise _ExecutionError(f"uv pip compile failed for {target}: {detail}")
    if not proc.stdout.strip():
        raise _ExecutionError(f"uv pip compile produced empty output for {target}")
    return proc.stdout


def _parse_parent_token(raw_parent: str) -> str | None:
    """Parse one ``# via ...`` entry into a normalized package name, ignoring ``-r``."""
    token = raw_parent.strip()
    if not token or token.startswith("-"):
        return None
    pkg_name = _extract_req_name(token)
    return _normalize_name(pkg_name) if pkg_name else None


def _parse_compiled_output(output: str) -> dict[str, _ResolvedPackage]:
    """Parse ``uv pip compile`` stdout into normalized-name -> ``_ResolvedPackage``."""
    parser = _CompileOutputParser()
    for raw_line in output.splitlines():
        parser.consume_line(raw_line)
    parser.flush()
    return parser.resolved


def _format_node(norm_name: str, root_norm: str, root_label: str, resolved: dict[str, _ResolvedPackage]) -> str:
    """Format one node in a reported dependency chain."""
    if norm_name == root_norm:
        return root_label
    entry = resolved.get(norm_name)
    return entry.spec if entry is not None else norm_name


def _reconstruct_chain(
    target_norm: str,
    root_norm: str,
    root_label: str,
    resolved: dict[str, _ResolvedPackage],
) -> str:
    """Find the shortest dependency chain from ``root_norm`` to ``target_norm``."""
    target_pkg = resolved[target_norm]
    if target_norm == root_norm:
        return root_label

    queue: deque[tuple[str, ...]] = deque([(target_norm,)])
    visited: set[str] = {target_norm}

    while queue:
        reverse_path = queue.popleft()
        pkg = resolved.get(reverse_path[-1])
        for parent in pkg.parents if pkg is not None else ():
            candidate = (*reverse_path, parent)
            if parent == root_norm:
                return " -> ".join(_format_node(n, root_norm, root_label, resolved) for n in reversed(candidate))
            if parent not in visited:
                visited.add(parent)
                queue.append(candidate)

    return f"{root_label} -> {target_pkg.spec}"


def _find_target_violations(
    meta: _WheelMetadata,
    extra: str | None,
    python_version: str,
    resolution: str,
    forbidden_norms: list[str],
    resolved: dict[str, _ResolvedPackage],
) -> list[_Violation]:
    """Check one compiled dependency set for any forbidden normalized names."""
    root_label = f"{meta.name}[{extra}]" if extra else meta.name
    found: list[_Violation] = []
    for forbidden_norm in forbidden_norms:
        hit = resolved.get(forbidden_norm)
        if hit is not None:
            chain = _reconstruct_chain(forbidden_norm, meta.normalized_name, root_label, resolved)
            found.append(
                _Violation(
                    package=meta.name,
                    extra=extra,
                    python_version=python_version,
                    resolution=resolution,
                    forbidden_spec=hit.spec,
                    chain=chain,
                )
            )
    return found


def _check_wheel(
    wheel_path: Path,
    forbidden_names: list[str],
    python_versions: list[str],
) -> list[_Violation]:
    """Resolve ``wheel_path`` across bare and declared extras and return any violations."""
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        raise _ExecutionError("uv executable not found on PATH")

    meta = _read_wheel_metadata(wheel_path)
    wheel_uri = wheel_path.resolve().as_uri()
    forbidden_norms = [_normalize_name(name) for name in forbidden_names]
    targets: tuple[str | None, ...] = (None, *meta.extras)

    violations: list[_Violation] = []
    for python_version in python_versions:
        for extra in targets:
            for resolution in _RESOLUTIONS:
                compiled = _compile_target(uv_bin, wheel_uri, meta.name, extra, python_version, resolution)
                resolved = _parse_compiled_output(compiled)
                if not resolved:
                    extra_label = extra if extra is not None else "none"
                    raise _ExecutionError(
                        f"uv pip compile resolved zero packages for {meta.name} "
                        f"(extra={extra_label}, python={python_version}, resolution={resolution})"
                    )
                violations.extend(
                    _find_target_violations(meta, extra, python_version, resolution, forbidden_norms, resolved)
                )
    return violations


def _build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Verify that a built wheel resolves no forbidden packages across bare and extras installs."
    )
    parser.add_argument("wheel", type=Path, help="Path to the built .whl archive")
    parser.add_argument(
        "--forbid",
        action="append",
        required=True,
        dest="forbidden",
        metavar="PACKAGE",
        help="Forbidden package name (repeatable)",
    )
    parser.add_argument(
        "--python",
        action="append",
        dest="python_versions",
        metavar="VERSION",
        help="Target Python version for resolution, e.g. 3.11 (repeatable; defaults to 3.11)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning 0 (clean), 1 (forbidden dependency), or 2 (error)."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    python_versions: list[str] = args.python_versions or ["3.11"]

    try:
        violations = _check_wheel(
            wheel_path=args.wheel,
            forbidden_names=args.forbidden,
            python_versions=python_versions,
        )
    except _ExecutionError as exc:
        print(f"check_published_requirements: error: {exc}", file=sys.stderr)
        return 2

    if violations:
        for violation in violations:
            extra_label = violation.extra if violation.extra is not None else "none"
            print(
                f"check_published_requirements: forbidden requirement in package={violation.package} "
                f"extra={extra_label} python={violation.python_version} resolution={violation.resolution}: {violation.chain}",
                file=sys.stderr,
            )
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
