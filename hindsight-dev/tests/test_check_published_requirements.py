"""Unit tests for hindsight-integrations/_shared/check_published_requirements.py."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "hindsight-integrations" / "_shared" / "check_published_requirements.py"


def _load_checker():
    """Import check_published_requirements.py by path."""
    spec = importlib.util.spec_from_file_location("check_published_requirements", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_published_requirements"] = module
    spec.loader.exec_module(module)
    return module


@dataclass
class RecordedUvCall:
    """One invocation recorded by the stub ``uv`` executable."""

    argv: list[str]
    stdin: str
    cwd_entries: list[str]
    leaked_uv_vars: dict[str, str]


def _make_wheel(
    directory: Path,
    *,
    name: str = "sample-pkg",
    version: str = "0.1.0",
    extras: tuple[str, ...] = (),
) -> Path:
    """Create a minimal standards-compliant ``.whl`` archive with ``METADATA``."""
    dist_name = name.replace("-", "_")
    wheel_path = directory / f"{dist_name}-{version}-py3-none-any.whl"
    metadata_lines = [
        "Metadata-Version: 2.1",
        f"Name: {name}",
        f"Version: {version}",
    ]
    for extra in extras:
        metadata_lines.append(f"Provides-Extra: {extra}")
    metadata_text = "\n".join(metadata_lines) + "\n"

    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr(f"{dist_name}-{version}.dist-info/METADATA", metadata_text)
        zf.writestr(f"{dist_name}-{version}.dist-info/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
        zf.writestr(f"{dist_name}/__init__.py", "")
    return wheel_path


def _install_uv_stub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    responses: dict[str, tuple[int, str, str]],
) -> Path:
    """Install a Python stub ``uv`` on ``PATH`` mapping ``<req>|<py>[|<resolution>]`` to its result."""
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir(exist_ok=True)
    responses_file = tmp_path / "responses.json"
    log_file = tmp_path / "uv-calls.jsonl"
    responses_file.write_text(json.dumps(responses), encoding="utf-8")

    stub_source = f"""#!{sys.executable}
import json
import os
import sys

argv = sys.argv[1:]
stdin_text = sys.stdin.read()
py_ver = argv[argv.index("--python-version") + 1] if "--python-version" in argv else ""
req_head = stdin_text.strip().split(" @ ", 1)[0]
key = f"{{req_head}}|{{py_ver}}"
resolution = argv[argv.index("--resolution") + 1]

leaked = {{
    k: v for k, v in os.environ.items()
    if k in {{
        "UV_BUILD_CONSTRAINT",
        "UV_CONFIG_FILE",
        "UV_CONSTRAINT",
        "UV_EXCLUDE",
        "UV_OVERRIDE",
        "UV_PROJECT",
        "UV_WORKING_DIR",
    }}
}}
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "argv": argv,
        "stdin": stdin_text,
        "cwd_entries": os.listdir(os.getcwd()),
        "leaked_uv_vars": leaked,
    }}) + "\\n")

table = json.loads(open({str(responses_file)!r}, encoding="utf-8").read())
rc, out, err = table.get(f"{{key}}|{{resolution}}") or table.get(key, table.get("*", [2, "", f"unmapped key {{key}}"]))
if out:
    sys.stdout.write(out)
if err:
    sys.stderr.write(err)
sys.exit(rc)
"""
    uv_path = bin_dir / "uv"
    uv_path.write_text(stub_source, encoding="utf-8")
    uv_path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return log_file


def _read_calls(log_file: Path) -> list[RecordedUvCall]:
    """Read recorded stub ``uv`` invocations."""
    if not log_file.exists():
        return []
    return [RecordedUvCall(**json.loads(line)) for line in log_file.read_text(encoding="utf-8").splitlines()]


def test_clean_wheel_resolves_bare_and_every_extra_from_empty_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify clean bare and extras resolutions pass from an empty cwd with UV overrides stripped."""
    checker = _load_checker()
    wheel = _make_wheel(tmp_path, name="hindsight-demo", extras=("alpha", "beta"))

    clean_out = (
        "hindsight-demo @ file:///wheel.whl\nhttpx==0.28.1\n    # via hindsight-demo\nidna==3.10\n    # via httpx\n"
    )
    log_file = _install_uv_stub(
        tmp_path,
        monkeypatch,
        {
            "hindsight-demo|3.11": (0, clean_out, ""),
            "hindsight-demo[alpha]|3.11": (0, clean_out, ""),
            "hindsight-demo[beta]|3.11": (0, clean_out, ""),
            "hindsight-demo|3.12": (0, clean_out, ""),
            "hindsight-demo[alpha]|3.12": (0, clean_out, ""),
            "hindsight-demo[beta]|3.12": (0, clean_out, ""),
        },
    )
    # Plant UV_EXCLUDE / UV_OVERRIDE to verify the checker strips them before running uv.
    monkeypatch.setenv("UV_EXCLUDE", "orjson")
    monkeypatch.setenv("UV_OVERRIDE", "overrides.txt")

    rc = checker.main([str(wheel), "--forbid", "orjson", "--python", "3.11", "--python", "3.12"])
    captured = capsys.readouterr()

    assert rc == 0
    assert captured.err == ""

    calls = _read_calls(log_file)
    assert len(calls) == 12
    assert sum(call.argv[call.argv.index("--resolution") + 1] == "lowest" for call in calls) == 6
    for call in calls:
        assert "--no-config" in call.argv
        assert call.cwd_entries == []
        assert call.leaked_uv_vars == {}


def test_forbidden_package_exits_1_naming_package_extra_python_and_chain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify a forbidden resolved package exits 1 naming package, extra, Python, and chain."""
    checker = _load_checker()
    wheel = _make_wheel(tmp_path, name="hindsight-langgraph", extras=("langgraph",))

    bare_out = "hindsight-langgraph @ file:///wheel.whl\nlangchain-core==1.2.22\n    # via hindsight-langgraph\n"
    extra_with_orjson = (
        "hindsight-langgraph @ file:///wheel.whl\n"
        "langgraph==0.6.8\n"
        "    # via hindsight-langgraph\n"
        "langgraph-sdk==0.3.1\n"
        "    # via\n"
        "    #   langgraph\n"
        "orjson==3.13.0\n"
        "    # via langgraph-sdk\n"
    )
    _install_uv_stub(
        tmp_path,
        monkeypatch,
        {
            "hindsight-langgraph|3.11": (0, bare_out, ""),
            "hindsight-langgraph[langgraph]|3.11": (0, extra_with_orjson, ""),
        },
    )

    rc = checker.main([str(wheel), "--forbid", "orjson", "--python", "3.11"])
    captured = capsys.readouterr()

    assert rc == 1
    assert "package=hindsight-langgraph" in captured.err
    assert "extra=langgraph" in captured.err
    assert "python=3.11" in captured.err
    assert (
        "hindsight-langgraph[langgraph] -> langgraph==0.6.8 -> langgraph-sdk==0.3.1 -> orjson==3.13.0" in captured.err
    )


def test_forbidden_package_only_at_lowest_versions_exits_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify a minimum version that still pulls in the package fails although the newest is clean."""
    checker = _load_checker()
    wheel = _make_wheel(tmp_path, name="hindsight-langgraph")
    root = "hindsight-langgraph @ file:///wheel.whl\n"
    newest = root + "langsmith==0.18.3\n    # via hindsight-langgraph\n"
    lowest = root + "langsmith==0.3.45\n    # via hindsight-langgraph\norjson==3.9.14\n    # via langsmith\n"
    _install_uv_stub(
        tmp_path,
        monkeypatch,
        {
            "hindsight-langgraph|3.11|highest": (0, newest, ""),
            "hindsight-langgraph|3.11|lowest": (0, lowest, ""),
        },
    )

    rc = checker.main([str(wheel), "--forbid", "orjson", "--python", "3.11"])
    captured = capsys.readouterr()

    assert rc == 1
    assert "resolution=lowest: hindsight-langgraph -> langsmith==0.3.45 -> orjson==3.9.14" in captured.err
    assert "resolution=highest" not in captured.err


def test_uv_failure_exits_2_never_0(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify uv non-zero exit or empty output exits 2 and never 0."""
    checker = _load_checker()
    wheel = _make_wheel(tmp_path, name="hindsight-crewai", extras=("dev",))

    _install_uv_stub(
        tmp_path,
        monkeypatch,
        {
            "*": (1, "", "error: No solution found when resolving dependencies\n"),
        },
    )

    rc = checker.main([str(wheel), "--forbid", "orjson", "--python", "3.11"])
    captured = capsys.readouterr()

    assert rc == 2
    assert "No solution found" in captured.err

    # Empty output from uv with exit 0 also fails closed with exit 2.
    _install_uv_stub(tmp_path, monkeypatch, {"*": (0, "   \n", "")})
    rc_empty = checker.main([str(wheel), "--forbid", "orjson", "--python", "3.11"])
    assert rc_empty == 2


def test_missing_or_invalid_wheel_exits_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify missing or corrupt wheel files exit 2."""
    checker = _load_checker()
    _install_uv_stub(tmp_path, monkeypatch, {"*": (0, "pkg==1.0\n", "")})

    missing = tmp_path / "does-not-exist.whl"
    rc_missing = checker.main([str(missing), "--forbid", "orjson", "--python", "3.11"])
    err_missing = capsys.readouterr().err
    assert rc_missing == 2
    assert "wheel file not found" in err_missing

    bad_whl = tmp_path / "corrupt-0.1.0-py3-none-any.whl"
    bad_whl.write_bytes(b"not a zip")
    rc_corrupt = checker.main([str(bad_whl), "--forbid", "orjson", "--python", "3.11"])
    assert rc_corrupt == 2
