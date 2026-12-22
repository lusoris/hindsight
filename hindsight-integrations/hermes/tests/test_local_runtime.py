"""local_embedded's in-process requirements and the out-of-process daemon handoff.

The server used to be imported into Hermes' own venv (``from hindsight import
HindsightEmbedded``, provided by ``hindsight-all``). It cannot be installed there —
hindsight-api-slim needs protobuf>=7.35.1 against mem0ai's and modal's protobuf<7.0, and
otel-semconv>=0.65b0 against mistralai's <0.61 — so the daemon runs as a separate process and
this venv keeps only a client plus the daemon manager.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Never

import pytest
from hindsight_hermes import embedded

if TYPE_CHECKING:
    from hindsight_embed import DaemonEmbedManager


def test_the_probe_requires_only_the_client_and_the_daemon_manager(monkeypatch):
    """Probing for in-process ``hindsight`` / ``sentence_transformers`` is what dragged the whole
    server into Hermes' venv. Both are gone; neither may come back by accident."""
    asked = []
    monkeypatch.setattr(embedded.importlib, "import_module", lambda name: asked.append(name))

    assert embedded._check_local_runtime() == embedded.LocalRuntimeStatus(available=True)
    assert asked == ["hindsight_client", "hindsight_embed.daemon_embed_manager"]


def test_a_missing_plugin_package_reports_it_with_the_repair_hint(monkeypatch):
    def _boom(name):
        raise ModuleNotFoundError("No module named 'hindsight_embed'")

    monkeypatch.setattr(embedded.importlib, "import_module", _boom)
    status = embedded._check_local_runtime()
    assert status.available is False and "hindsight_embed" in status.reason
    hint = embedded._local_runtime_hint(status.reason)
    assert "hermes pm repair" in hint
    assert "hindsight-all" not in hint


def test_an_unrelated_import_failure_gets_no_install_hint(monkeypatch):
    """An old CPU raising inside NumPy is not a missing-package problem."""
    monkeypatch.setattr(
        embedded.importlib,
        "import_module",
        lambda name: (_ for _ in ()).throw(RuntimeError("numpy: this CPU lacks AVX support")),
    )
    status = embedded._check_local_runtime()
    assert embedded._local_runtime_hint(status.reason) == ""


def _fake_embed_module(monkeypatch, hermes_env, *, running=True, url="http://127.0.0.1:54321", scrubs=True):
    """Stand in for hindsight_embed. *scrubs* says whether the installed release drops our
    PYTHONPATH from the daemon child itself (the release after 0.10.2 does).

    *hermes_env* is required: a start with no daemon running runs the database pin, which reads HOME
    and HINDSIGHT_* variables, so a caller must never reach it with the developer's own."""
    assert os.environ["HOME"] == str(hermes_env), "use the hermes_env fixture with this fake"
    calls = {}

    class _Manager:
        def ensure_running(self, config, profile):
            calls["ensure_running"] = (config, profile)
            return running

        def get_url(self, profile):
            calls["get_url"] = profile
            return url

        def is_running(self, profile):
            return running

        def get_database_url(self, profile: str) -> str:
            """Use the default database for this profile."""
            return "pg0://hindsight-embed-" + profile

        def stop(self, profile):
            calls["stop"] = profile
            return True

    manager_module = SimpleNamespace()
    if scrubs:
        manager_module._strip_parent_interpreter_env = lambda env: env
    monkeypatch.setitem(
        sys.modules,
        "hindsight_embed",
        SimpleNamespace(get_embed_manager=lambda: _Manager(), daemon_embed_manager=manager_module),
    )
    monkeypatch.setitem(sys.modules, "hindsight_embed.daemon_embed_manager", manager_module)
    return calls


def test_starting_the_daemon_passes_the_config_through_and_returns_its_url(monkeypatch, hermes_env):
    calls = _fake_embed_module(monkeypatch, hermes_env)
    config = {"HINDSIGHT_API_LLM_PROVIDER": "ollama", "HINDSIGHT_API_LLM_MODEL": "gemma3:12b"}

    url = embedded._start_daemon(config, "hermes")

    assert url == "http://127.0.0.1:54321"
    assert calls["ensure_running"] == (config, "hermes")
    assert calls["get_url"] == "hermes"


def test_a_daemon_that_will_not_start_raises_naming_the_profile(monkeypatch, hermes_env):
    _fake_embed_module(monkeypatch, hermes_env, running=False)
    with pytest.raises(RuntimeError, match="hermes"):
        embedded._start_daemon({}, "hermes")


def test_daemon_status_and_stop_never_raise(monkeypatch, hermes_env):
    calls = _fake_embed_module(monkeypatch, hermes_env)
    assert embedded._daemon_is_running("hermes") is True
    assert embedded._stop_daemon("hermes") is True
    assert calls["stop"] == "hermes"

    monkeypatch.setitem(sys.modules, "hindsight_embed", SimpleNamespace())  # no get_embed_manager
    assert embedded._daemon_is_running("hermes") is False
    assert embedded._stop_daemon("hermes") is False


def test_the_plugin_never_depends_on_hindsight_all_again():
    """The package that cannot be installed next to Hermes must not reappear as a dependency, and
    the retired lazy installer must not be imported again. Checked on the parsed AST, so the
    docstrings explaining this history do not count as usage."""
    import ast
    import tomllib
    from pathlib import Path

    root = Path(embedded.__file__).resolve().parent
    declared = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert not [s for s in declared["project"]["dependencies"] if "hindsight-all" in s]

    # Hermes' runtime installers: the retired lazy_deps shim and PM's ensure_import. Dependencies
    # reach the environment through PM admission (pyproject.toml), never from plugin code.
    banned_modules = {"hindsight", "tools.lazy_deps", "pm"}

    def banned(module: str) -> bool:
        return module in banned_modules or module.startswith("pm.")

    for name in ("__init__.py", "embedded.py", "setup.py"):
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert not banned(node.module or ""), f"{name}:{node.lineno} imports from {node.module}"
                if node.module == "tools":
                    assert all(a.name != "lazy_deps" for a in node.names), f"{name}:{node.lineno} imports lazy_deps"
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not banned(alias.name), f"{name}:{node.lineno} imports {alias.name}"


def test_the_embed_floor_excludes_daemons_that_cannot_start_on_openai_3() -> None:
    """hindsight-embed starts the hindsight-api release of its own version. Releases before 1.3.1
    allow openai 3 but raise TypeError on it, and a rebuild keeps whatever satisfies the floor."""
    import tomllib
    from pathlib import Path

    from packaging.requirements import Requirement

    root = Path(embedded.__file__).resolve().parent
    declared = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = [Requirement(spec) for spec in declared["project"]["dependencies"]]
    (embed,) = [r for r in requirements if r.name == "hindsight-embed"]
    assert not embed.specifier.contains("0.10.3")
    assert not embed.specifier.contains("1.3.0")
    assert embed.specifier.contains("1.3.1")


def test_the_start_worker_reconciles_the_profile_env_before_the_daemon_boots(monkeypatch, hermes_env):
    """Ordering is load-bearing: the daemon reads the profile .env at boot, so a drifted file must
    be rewritten (and a running daemon stopped) BEFORE the client is built — building it is what
    starts the daemon now. Booting first would pin the stale values for the life of the process.
    """
    from hindsight_hermes import HindsightMemoryProvider

    order = []
    provider = HindsightMemoryProvider()
    provider._config = {"profile": "orderingtest", "llm_provider": "ollama"}

    monkeypatch.setattr("hindsight_hermes._profile_env_drifted", lambda cfg: True)
    monkeypatch.setattr("hindsight_hermes._may_rewrite_profile_env", lambda cfg: True)
    monkeypatch.setattr("hindsight_hermes._embedded_profile_env_path", lambda cfg: hermes_env / "p.env")
    monkeypatch.setattr("hindsight_hermes._materialize_embedded_profile_env", lambda cfg: order.append("rewrote env"))
    monkeypatch.setattr("hindsight_hermes._daemon_is_running", lambda profile: True)
    monkeypatch.setattr("hindsight_hermes._stop_daemon", lambda profile: order.append("stopped daemon"))
    monkeypatch.setattr(type(provider), "_get_client", lambda self: order.append("built client"))

    provider._daemon_start_worker()

    assert order == ["rewrote env", "stopped daemon", "built client"]


def test_an_old_embed_starts_the_daemon_from_a_child_without_our_pythonpath(monkeypatch, hermes_env):
    """hindsight-embed <= 0.10.2 copies os.environ into the daemon, so Hermes' PYTHONPATH (its own
    3.14 generation) reaches a server that uvx may run on another Python — which then imports
    Hermes' pydantic and dies. Start it from a child that drops those variables before the spawn."""
    calls = _fake_embed_module(monkeypatch, hermes_env, running=False, scrubs=False)
    monkeypatch.setenv("PYTHONPATH", "/hermes/venv/lib/python3.14/site-packages")
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setattr(embedded, "_managed_uvx_dir", lambda path: None)
    recorded = {}

    def _run(cmd, **kwargs):
        recorded["cmd"] = cmd
        recorded.update(kwargs)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(embedded.subprocess, "run", _run)

    assert embedded._start_daemon({"HINDSIGHT_API_LLM_API_KEY": "sk-secret"}, "hermes") == "http://127.0.0.1:54321"
    assert "ensure_running" not in calls  # started by the child, not in this process
    assert recorded["env"]["PATH"] == "/usr/bin"  # everything else is inherited
    assert set(recorded["cmd"][4:]) == embedded._PARENT_INTERPRETER_ENV  # the helper drops these
    # the key travels on stdin; argv is visible to every user on the box
    assert "sk-secret" not in " ".join(recorded["cmd"])
    assert "sk-secret" in recorded["input"]


def test_the_helper_imports_embed_through_pythonpath_and_hides_it_from_the_daemon(tmp_path, monkeypatch):
    """#5006: where PYTHONPATH is the only way the plugin's packages are found, the helper must keep
    it for its own imports, then drop it before hindsight-embed copies os.environ into the daemon."""
    package = tmp_path / "hindsight_embed"
    package.mkdir()
    seen = tmp_path / "daemon_env.json"
    (package / "__init__.py").write_text(
        "import json, os\n"
        "class _Manager:\n"
        "    def ensure_running(self, config, profile):\n"
        f"        open({str(seen)!r}, 'w').write(json.dumps([profile, config, 'PYTHONPATH' in os.environ]))\n"
        "        return True\n"
        "def get_embed_manager():\n"
        "    return _Manager()\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))

    assert embedded._start_daemon_in_clean_child({"HINDSIGHT_API_LLM_MODEL": "m"}, "hermes") is True
    assert json.loads(seen.read_text()) == ["hermes", {"HINDSIGHT_API_LLM_MODEL": "m"}, False]


def test_the_helper_finds_the_uvx_hermes_installed_when_path_has_none(tmp_path, monkeypatch):
    """#5192: a package-manager Hermes keeps uvx under ~/.hermes/tools/uv-*/, off PATH."""
    uv_dir = tmp_path / ".hermes" / "tools" / "uv-0.12.3-darwin-arm64"
    uv_dir.mkdir(parents=True)
    (uv_dir / "uvx").write_text("#!/bin/sh\n")
    (uv_dir / "uvx").chmod(0o755)
    monkeypatch.setattr(embedded.Path, "home", lambda: tmp_path)

    assert embedded._managed_uvx_dir(str(tmp_path / "empty")) == str(uv_dir)
    assert embedded._managed_uvx_dir(str(uv_dir)) is None  # already on PATH: leave it


def test_the_helper_finds_the_uvx_under_the_hermes_install_root(tmp_path, monkeypatch):
    """#5580: in the Docker image uv lives under /opt/hermes/tools, beside /opt/hermes/.venv."""
    uv_dir = tmp_path / "opt" / "hermes" / "tools" / "uv-0.12.3-linux-x64"
    uv_dir.mkdir(parents=True)
    (uv_dir / "uvx").write_text("#!/bin/sh\n")
    (uv_dir / "uvx").chmod(0o755)
    monkeypatch.setattr(embedded.Path, "home", lambda: tmp_path / "data")
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "opt" / "hermes" / ".venv"))

    assert embedded._managed_uvx_dir(str(tmp_path / "empty")) == str(uv_dir)


def test_a_keyless_openai_compatible_server_gets_a_placeholder_key():
    """#5603: the daemon runs it as "openai", which the server refuses to start without a key."""
    config = {"llm_provider": "openai_compatible", "llm_model": "m", "llm_base_url": "http://localhost:8000/v1"}
    assert embedded._build_embedded_profile_env(config, llm_api_key="")["HINDSIGHT_API_LLM_API_KEY"] == "not-needed"
    assert embedded._build_embedded_profile_env(config, llm_api_key="sk-1")["HINDSIGHT_API_LLM_API_KEY"] == "sk-1"


def test_a_new_embed_is_left_to_scrub_the_env_itself(monkeypatch, hermes_env):
    calls = _fake_embed_module(monkeypatch, hermes_env, scrubs=True)
    monkeypatch.setattr(
        embedded.subprocess, "run", lambda *a, **k: pytest.fail("must not spawn a helper when embed scrubs")
    )

    assert embedded._start_daemon({}, "hermes") == "http://127.0.0.1:54321"
    assert calls["ensure_running"] == ({}, "hermes")


def test_a_running_daemon_is_reused_instead_of_respawning_the_helper(monkeypatch, hermes_env):
    _fake_embed_module(monkeypatch, hermes_env, running=True, scrubs=False)
    monkeypatch.setattr(
        embedded.subprocess, "run", lambda *a, **k: pytest.fail("must not spawn a helper for a live daemon")
    )

    assert embedded._start_daemon({}, "hermes") == "http://127.0.0.1:54321"


def test_a_failing_helper_raises_naming_the_profile(monkeypatch, hermes_env):
    _fake_embed_module(monkeypatch, hermes_env, running=False, scrubs=False)
    monkeypatch.setattr(
        embedded.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="ModuleNotFoundError: pydantic_core"),
    )

    with pytest.raises(RuntimeError, match="hermes"):
        embedded._start_daemon({}, "hermes")


def test_an_unreadable_embed_defaults_to_the_safe_path(monkeypatch):
    """If we cannot tell whether the installed embed scrubs the env, assume it does not: the child
    is correct either way, while skipping it on a release that needs it breaks the daemon."""
    monkeypatch.setitem(sys.modules, "hindsight_embed", SimpleNamespace())  # no daemon_embed_manager
    assert embedded._embed_scrubs_parent_env() is False


def test_the_binary_probe_checks_the_scripts_dir_the_manager_uses(monkeypatch):
    """No hindsight-api installed means the daemon comes down through uvx first. The probe must
    look where the manager looks — the sysconfig scripts path — not only beside the interpreter."""
    monkeypatch.setattr(embedded.shutil, "which", lambda name, path=None: None)
    assert embedded._installed_api_binary_exists() is False

    scripts = embedded.sysconfig.get_path("scripts")
    monkeypatch.setattr(
        embedded.shutil, "which", lambda name, path=None: "/s/hindsight-api" if path == scripts else None
    )
    assert embedded._installed_api_binary_exists() is True


def _profile_env(text: str) -> Path:
    path = embedded._embedded_profile_env_path({"profile": "hermes"})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


_CFG = {"profile": "hermes", "llm_provider": "openai", "llm_model": "gpt", "llmApiKey": "sk"}
_OWNED = "HINDSIGHT_API_LLM_PROVIDER=openai\nHINDSIGHT_API_LLM_API_KEY=sk\nHINDSIGHT_API_LLM_MODEL=gpt\nHINDSIGHT_API_LOG_LEVEL=info\n"


def test_keys_the_plugin_does_not_own_are_not_drift(hermes_env):
    """#5222: the port hindsight-embed adds at daemon start must not restart the daemon."""
    _profile_env(_OWNED + "HINDSIGHT_API_PORT=9077\nHINDSIGHT_API_TENANT_API_KEY=t\n")
    assert embedded._profile_env_drifted(_CFG) is False


def test_a_changed_or_removed_plugin_key_is_drift(hermes_env):
    _profile_env(_OWNED.replace("gpt", "old-model"))
    assert embedded._profile_env_drifted(_CFG) is True
    _profile_env(_OWNED + "HINDSIGHT_API_LLM_BASE_URL=http://gone\n")  # no longer configured
    assert embedded._profile_env_drifted(_CFG) is True


def test_a_rewrite_keeps_the_keys_the_plugin_does_not_own(hermes_env):
    """#5252: the rewrite replaced the whole file, dropping the daemon's port and operator keys."""
    path = _profile_env(
        _OWNED.replace("gpt", "old-model") + "HINDSIGHT_API_PORT=9077\nHINDSIGHT_API_TENANT_API_KEY=t\n"
    )

    embedded._materialize_embedded_profile_env(_CFG)

    assert embedded._load_simple_env(path) == {
        "HINDSIGHT_API_LLM_PROVIDER": "openai",
        "HINDSIGHT_API_LLM_API_KEY": "sk",
        "HINDSIGHT_API_LLM_MODEL": "gpt",
        "HINDSIGHT_API_LOG_LEVEL": "info",
        "HINDSIGHT_API_PORT": "9077",
        "HINDSIGHT_API_TENANT_API_KEY": "t",
    }
    assert embedded._profile_env_drifted(_CFG) is False


@pytest.fixture
def registering_manager(monkeypatch: pytest.MonkeyPatch, hermes_env: Path) -> DaemonEmbedManager:
    """Run embed's real healthy-daemon registration under the fixture HOME, without network or launch."""
    import hindsight_embed

    manager = hindsight_embed.DaemonEmbedManager()
    monkeypatch.setattr(manager, "is_running", lambda profile: True)
    monkeypatch.setattr(hindsight_embed, "get_embed_manager", lambda: manager)
    monkeypatch.setattr(embedded, "_embed_scrubs_parent_env", lambda: True)
    return manager


_REGISTER_CONFIG = {"HINDSIGHT_API_LLM_MODEL": "gpt"}


def test_last_profile_assignment_wins(hermes_env: Path) -> None:
    """Keep the last raw value and decode only that assignment."""
    path = _profile_env("X=first\nexport X='last'\n")
    assert embedded._load_simple_env(path) == {"X": "last"}
    assert embedded._load_simple_env(path, unquote=False) == {"X": "'last'"}


@pytest.mark.parametrize("linked", [False, True])
def test_an_editor_save_after_the_first_restoration_read_is_kept(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path, registering_manager: DaemonEmbedManager, linked: bool
) -> None:
    """Reapply quote restoration to the editor's version of the registered file."""
    path = _profile_env("HINDSIGHT_API_PORT=9100\nHINDSIGHT_API_X='  spaced  '\n")
    if linked:
        target = path.rename(hermes_env / "managed.env")
        path.symlink_to(target)
    read = Path.read_bytes
    saved = False

    def save_after_registration(self: Path) -> bytes:
        """Change the port just after Hermes reads the manager's new file."""
        nonlocal saved
        data = read(self)
        if self == path and not saved and b"HINDSIGHT_API_LLM_MODEL=gpt" in data:
            saved = True
            path.write_bytes(data.replace(b"HINDSIGHT_API_PORT=9100", b"HINDSIGHT_API_PORT=9200"))
        return data

    monkeypatch.setattr(Path, "read_bytes", save_after_registration)
    assert embedded._start_daemon(_REGISTER_CONFIG, "hermes") == "http://127.0.0.1:9200"
    assert saved and path.is_symlink() == linked
    assert embedded._load_simple_env(path)["HINDSIGHT_API_X"] == "  spaced  "


@pytest.mark.parametrize("linked", [False, True])
def test_an_editor_save_during_bom_removal_is_kept(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path, linked: bool
) -> None:
    """Strip the BOM from the latest save, preserving the editor's changes."""
    path = _profile_env("")
    path.write_bytes(b"\xef\xbb\xbfX=old\n")
    if linked:
        target = path.rename(hermes_env / "managed.env")
        path.symlink_to(target)
    read = Path.read_bytes

    def save_after_read(self: Path) -> bytes:
        """Save a new first assignment after the initial snapshot."""
        data = read(self)
        if self == path and data == b"\xef\xbb\xbfX=old\n":
            path.write_bytes(b"\xef\xbb\xbfX=new\n")
        return data

    monkeypatch.setattr(Path, "read_bytes", save_after_read)
    embedded._strip_profile_bom("hermes")
    assert path.is_symlink() == linked
    assert read(path) == b"X=new\n"


@pytest.mark.parametrize("bom", [False, True])
def test_profile_repair_stops_if_the_editor_keeps_saving(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path, caplog: pytest.LogCaptureFixture, bom: bool
) -> None:
    """Keep the editor's last save even when every staged file is stale."""
    path = _profile_env("X='  spaced  '\n")
    saved = b"\xef\xbb\xbfX=old\n" if bom else b"X=  spaced  \n"
    attempts = 0

    def save_during_staging(fd: int) -> None:
        """Invalidate the snapshot as each staged file is flushed."""
        nonlocal attempts, saved
        attempts += 1
        assert attempts <= 5
        saved += b"# edit\n"
        path.write_bytes(saved)

    monkeypatch.setattr(os, "fsync", save_during_staging)
    if bom:
        path.write_bytes(saved)
        with pytest.raises(OSError, match="kept changing"):
            embedded._strip_profile_bom("hermes")
    else:
        with embedded._preserve_profile_env("hermes"):
            path.write_bytes(saved)
        assert "kept changing" in caplog.text
    assert attempts > 1
    assert path.read_bytes() == saved
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("route", ["reuse", "clean-child", "failed-start"])
def test_registration_preserves_quoted_values(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path, registering_manager: DaemonEmbedManager, linked: bool, route: str
) -> None:
    """Repeated registration must keep the original decoded value and the manager's additions."""
    from hindsight_embed.profile_manager import parse_env_file

    raw = """'"quoted"'"""
    path = _profile_env(f"export HINDSIGHT_API_X={raw}\nHINDSIGHT_API_PORT=9100\nHINDSIGHT_API_Y='  spaced  '\n")
    if linked:
        target = path.rename(hermes_env / "managed.env")
        path.symlink_to(target)
    path.chmod(0o600)
    register = registering_manager.ensure_running
    installed = []

    def register_once(config: dict[str, str], profile: str) -> bool:
        """Record the published inode and simulate a failure after registration."""
        register(config, profile)
        installed.append(path.stat())
        if route == "failed-start":
            raise RuntimeError("launch failed")
        return True

    if route == "clean-child":
        import hindsight_embed

        parent = SimpleNamespace(is_running=lambda profile: False, get_url=registering_manager.get_url)
        monkeypatch.setattr(hindsight_embed, "get_embed_manager", lambda: parent)
        monkeypatch.setattr(embedded, "_embed_scrubs_parent_env", lambda: False)
        monkeypatch.setattr(embedded, "_start_daemon_in_clean_child", register_once)
    else:
        monkeypatch.setattr(registering_manager, "ensure_running", register_once)

    for _ in range(2):
        if route == "failed-start":
            with pytest.raises(RuntimeError, match="launch failed"):
                embedded._start_daemon(_REGISTER_CONFIG, "hermes")
        else:
            embedded._start_daemon(_REGISTER_CONFIG, "hermes")
        values = parse_env_file(path)
        assert values["HINDSIGHT_API_X"] == '"quoted"'
        assert values["HINDSIGHT_API_Y"] == "  spaced  "
        assert values["HINDSIGHT_API_LLM_MODEL"] == "gpt"
        assert f"HINDSIGHT_API_X={raw}\n" in path.read_text(encoding="utf-8")
        assert path.is_symlink() == linked
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert not os.path.samestat(installed[-1], path.stat())


def test_the_client_gets_the_quoted_tenant_key_after_registration(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager
) -> None:
    """The daemon checks the decoded key, so the client must send the same one after every registration."""
    import hindsight_client
    import hindsight_hermes

    _profile_env("""HINDSIGHT_API_TENANT_API_KEY='"t"'\nHINDSIGHT_API_PORT=9100\n""")
    keys: list[str | None] = []

    def record_client(base_url: str, api_key: str | None) -> None:
        """Keep the key that would reach the daemon."""
        keys.append(api_key)

    monkeypatch.setattr(hindsight_client, "Hindsight", record_client)
    monkeypatch.setattr(hindsight_hermes, "_check_local_runtime", lambda: embedded.LocalRuntimeStatus(available=True))
    instance = hindsight_hermes.HindsightMemoryProvider()
    instance._config = dict(_CFG)
    monkeypatch.setattr(instance, "_announce_slow_first_start", lambda profile: None)
    for _ in range(2):
        instance._new_embedded_client()
    assert keys == ['"t"', '"t"']


@pytest.mark.parametrize("linked", [False, True])
def test_registration_sees_the_first_database_choice_after_a_bom(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path, registering_manager: DaemonEmbedManager, linked: bool
) -> None:
    """The daemon must see the same first key as Hermes before it chooses a database."""
    from hindsight_embed.profile_manager import parse_env_file

    choice = "pg0://chosen"
    path = _profile_env(f"\ufeff{embedded._EMBED_DATABASE_URL}={choice}\nHINDSIGHT_API_PORT=9100\n")
    if linked:
        target = path.rename(hermes_env / "managed.env")
        path.symlink_to(target)
    monkeypatch.setenv(embedded._API_DATABASE_URL, "pg0://inherited")
    assert embedded._load_simple_env(path)[embedded._EMBED_DATABASE_URL] == choice
    register = registering_manager.ensure_running

    def check_database(config: dict[str, str], profile: str) -> bool:
        """Check the manager's actual inputs before registration can rewrite the file."""
        values = parse_env_file(path)
        assert registering_manager.resolve_database_url(profile, {**values, **config}) == choice, values
        return register(config, profile)

    monkeypatch.setattr(registering_manager, "ensure_running", check_database)
    embedded._start_daemon(_REGISTER_CONFIG, "hermes")
    assert path.is_symlink() == linked
    assert parse_env_file(path)[embedded._EMBED_DATABASE_URL] == choice


@pytest.mark.parametrize("running", [True, False])
def test_a_bom_that_cannot_be_removed_only_blocks_a_launch(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager, running: bool
) -> None:
    """A healthy daemon is reused. A new one would ignore the database chosen on the first line, so none starts."""
    path = _profile_env(f"\ufeff{embedded._EMBED_DATABASE_URL}=pg0://chosen\nHINDSIGHT_API_PORT=9100\n")

    def refuse(target: Path, content: bytes, *, expected: bytes | None = None) -> Never:
        """Stand in for a file and directory that both refuse the write."""
        raise PermissionError("cannot write")

    monkeypatch.setattr(embedded, "_write_link_target", refuse)
    monkeypatch.setattr(registering_manager, "is_running", lambda profile: running)
    monkeypatch.setattr(registering_manager, "ensure_running", lambda *args: pytest.fail("must not register"))
    if running:
        assert embedded._start_daemon(_REGISTER_CONFIG, "hermes") == registering_manager.get_url("hermes")
    else:
        with pytest.raises(PermissionError):
            embedded._start_daemon(_REGISTER_CONFIG, "hermes")
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
def test_registration_repairs_a_profile_link_loop(
    registering_manager: DaemonEmbedManager, caplog: pytest.LogCaptureFixture
) -> None:
    """A link that leads nowhere is not worth putting back: the registered file must stay readable."""
    path = embedded._embedded_profile_env_path({"profile": "hermes"})
    path.symlink_to(path)
    with embedded._preserve_profile_env("hermes"):
        path.unlink()
        path.write_text("HINDSIGHT_API_LLM_MODEL=gpt\n", encoding="utf-8")
    assert not path.is_symlink()
    assert embedded._load_simple_env(path)["HINDSIGHT_API_LLM_MODEL"] == "gpt"
    assert str(path) in caplog.text


@pytest.mark.skipif(os.name != "posix", reason="symlinks and mode bits")
@pytest.mark.parametrize("kind", ["absolute", "relative", "dangling", "clean-child", "failed-start"])
def test_registration_preserves_the_profile_symlink(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path, registering_manager: DaemonEmbedManager, kind: str
) -> None:
    """Even a reused daemon registers the profile, seeding missing keys and keeping the user's settings."""
    path = embedded._embedded_profile_env_path({"profile": "hermes"})
    target = hermes_env / "managed.env"
    if kind != "dangling":
        target.write_text("HINDSIGHT_API_PORT=9100\n", encoding="utf-8")
        target.chmod(0o640)
    link = "../.././managed.env" if kind == "relative" else str(target)
    path.symlink_to(link)

    if kind == "clean-child":
        import hindsight_embed

        parent = SimpleNamespace(is_running=lambda profile: False, get_url=registering_manager.get_url)
        monkeypatch.setattr(hindsight_embed, "get_embed_manager", lambda: parent)
        monkeypatch.setattr(embedded, "_embed_scrubs_parent_env", lambda: False)
        monkeypatch.setattr(embedded, "_start_daemon_in_clean_child", registering_manager.ensure_running)

    if kind == "failed-start":
        register = registering_manager.ensure_running

        def fail_after_registration(config: dict[str, str], profile: str) -> Never:
            """Raise after the real profile write to exercise exceptional exit."""
            register(config, profile)
            raise RuntimeError("launch failed")

        monkeypatch.setattr(registering_manager, "ensure_running", fail_after_registration)
        with pytest.raises(RuntimeError, match="launch failed"):
            embedded._start_daemon(_REGISTER_CONFIG, "hermes")
    else:
        assert embedded._start_daemon(_REGISTER_CONFIG, "hermes") == registering_manager.get_url("hermes")

    assert path.is_symlink()
    assert os.readlink(path) == link
    assert stat.S_IMODE(target.stat().st_mode) == (0o600 if kind == "dangling" else 0o640)
    values = embedded._load_simple_env(target)
    assert values["HINDSIGHT_API_LLM_MODEL"] == "gpt"
    if kind != "dangling":
        assert values["HINDSIGHT_API_PORT"] == "9100"


def test_registration_leaves_the_managers_regular_file_in_place(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager
) -> None:
    """The plugin must leave the exact file installed by create_profile in place for a regular env."""
    # create_profile normalizes the port to an integer. That deliberate change must win,
    # and removing the quotes around plain doesn't change how it is read.
    path = _profile_env("HINDSIGHT_API_PORT=' 9100 '\nHINDSIGHT_API_X='plain'\n")
    register = registering_manager.ensure_running
    installed = []

    def record_registration(config: dict[str, str], profile: str) -> bool:
        """Capture the registered file before returning to the plugin."""
        started = register(config, profile)
        installed.append(path.lstat())
        return started

    monkeypatch.setattr(registering_manager, "ensure_running", record_registration)
    assert embedded._start_daemon(_REGISTER_CONFIG, "hermes") == "http://127.0.0.1:9100"
    assert os.path.samestat(installed[0], path.lstat())
    assert embedded._load_simple_env(path)["HINDSIGHT_API_PORT"] == "9100"
    assert embedded._load_simple_env(path)["HINDSIGHT_API_LLM_MODEL"] == "gpt"


@dataclass(frozen=True)
class ManagedProfile:
    """A profile link and the file it points to."""

    path: Path
    target: Path


@pytest.fixture
def managed_profile(hermes_env: Path, registering_manager: DaemonEmbedManager) -> ManagedProfile:
    """Give the real manager a profile linked into a separately managed directory."""
    path = embedded._embedded_profile_env_path({"profile": "hermes"})
    target = hermes_env / "managed" / "profile.env"
    target.parent.mkdir()
    target.write_text("HINDSIGHT_API_PORT=9100\nHINDSIGHT_API_X='\"quoted\"'\n", encoding="utf-8")
    target.chmod(0o640)
    path.symlink_to(os.path.relpath(target, path.parent))
    return ManagedProfile(path, target)


@pytest.mark.parametrize("kind", ["existing", "dangling", "in-place"])
def test_registration_keeps_an_editor_save_to_the_link_target(
    monkeypatch: pytest.MonkeyPatch,
    managed_profile: ManagedProfile,
    registering_manager: DaemonEmbedManager,
    caplog: pytest.LogCaptureFixture,
    kind: str,
) -> None:
    """Keep a direct save even if it lands between a refused rename and the in-place write."""
    path = managed_profile.path
    target = managed_profile.target
    link = os.readlink(path)
    if kind == "dangling":
        target.unlink()
    saved = b"HINDSIGHT_API_PORT=9200\nUSER_ADDED=keep-me\n"
    replace = os.replace

    def save_before_fallback(src: str | Path, dst: str | Path) -> None:
        """A read-only directory can still contain a writable file."""
        if Path(dst) == target:
            target.write_bytes(saved)
            raise PermissionError("cannot replace")
        replace(src, dst)

    with embedded._preserve_profile_env("hermes"):
        assert registering_manager.ensure_running(_REGISTER_CONFIG, "hermes")
        if kind == "in-place":
            monkeypatch.setattr(os, "replace", save_before_fallback)
        else:
            target.write_bytes(saved)

    assert os.readlink(path) == link
    assert target.read_bytes() == saved
    assert registering_manager.get_url("hermes") == "http://127.0.0.1:9200"
    assert len(caplog.records) == 1 and caplog.records[0].levelno == logging.WARNING
    message = caplog.messages[0]
    assert str(path) in message and str(target) in message
    assert "registered settings were not saved" in message and "file changed" in message
    assert "keep-me" not in message and "gpt" not in message


def test_registration_keeps_a_target_it_could_not_read(
    monkeypatch: pytest.MonkeyPatch, managed_profile: ManagedProfile, registering_manager: DaemonEmbedManager
) -> None:
    """A failed snapshot gives no permission to overwrite an existing target."""
    path = managed_profile.path
    target = managed_profile.target
    original = target.read_bytes()
    read = Path.read_bytes

    def refuse_snapshot(self: Path) -> bytes:
        """Fail only the inspection before registration."""
        if self == path and self.is_symlink():
            raise PermissionError("cannot read profile")
        return read(self)

    monkeypatch.setattr(Path, "read_bytes", refuse_snapshot)
    with embedded._preserve_profile_env("hermes"):
        assert registering_manager.ensure_running(_REGISTER_CONFIG, "hermes")
    assert path.is_symlink() and path.resolve() == target
    assert target.read_bytes() == original


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="root bypasses POSIX write permissions")
@pytest.mark.parametrize("writable", [True, False])
def test_registration_in_a_read_only_directory(
    managed_profile: ManagedProfile, caplog: pytest.LogCaptureFixture, writable: bool
) -> None:
    """An existing writable target needs no directory writes. A read-only one must survive unchanged."""
    path = managed_profile.path
    target = managed_profile.target
    if not writable:
        target.chmod(0o440)
    before = target.stat()
    original = target.read_bytes()
    target.parent.chmod(0o555)
    try:
        assert embedded._start_daemon(_REGISTER_CONFIG, "hermes") == "http://127.0.0.1:9100"
    finally:
        target.parent.chmod(0o755)
    assert path.is_symlink() and path.resolve() == target
    assert os.path.samestat(before, target.stat())
    assert before.st_mode == target.stat().st_mode
    if writable:
        assert embedded._load_simple_env(target)["HINDSIGHT_API_LLM_MODEL"] == "gpt"
        assert embedded._load_simple_env(target)["HINDSIGHT_API_X"] == '"quoted"'
        assert "not saved" not in caplog.text
    else:
        assert target.read_bytes() == original
        assert "may be incomplete" not in caplog.text
        assert str(path) in caplog.text and "registered settings were not saved" in caplog.text
        assert "gpt" not in caplog.text and "quoted" not in caplog.text


@pytest.mark.parametrize("failure", ["none", "short", "error", "rollback"])
def test_registration_when_target_replace_fails(
    monkeypatch: pytest.MonkeyPatch, managed_profile: ManagedProfile, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    """A refused rename falls back to writing in place, rolling back short or failed writes."""
    path = managed_profile.path
    target = managed_profile.target
    original = target.read_bytes()
    replace = os.replace
    write = Path.write_bytes
    read = Path.read_bytes
    attempts = []

    def refuse_target_swap(src: str | Path, dst: str | Path) -> None:
        """Let the manager register normally, refusing only the final target swap."""
        if Path(dst) == target:
            raise PermissionError("cannot replace")
        return replace(src, dst)

    def partial_write(self: Path, data: bytes) -> int:
        """Damage the file on the first attempt so rollback has real work to do."""
        if self == target:
            attempts.append(data)
            if len(attempts) == 1 and failure != "none":
                written = write(self, data[:4])
                if failure == "error":
                    raise OSError("simulated failure with quoted value")
                return written
            if failure == "rollback":
                raise OSError("rollback denied")
        return write(self, data)

    def read_before_write(self: Path) -> bytes:
        """A damaged target may not be readable again until rollback succeeds."""
        if self == target and failure == "error" and len(attempts) == 1:
            raise OSError("cannot read damaged file")
        return read(self)

    monkeypatch.setattr(os, "replace", refuse_target_swap)
    monkeypatch.setattr(Path, "write_bytes", partial_write)
    monkeypatch.setattr(Path, "read_bytes", read_before_write)
    embedded._start_daemon(_REGISTER_CONFIG, "hermes")
    assert path.is_symlink() and path.resolve() == target
    assert list(target.parent.iterdir()) == [target]
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    if failure == "none":
        assert embedded._load_simple_env(path)["HINDSIGHT_API_LLM_MODEL"] == "gpt"
        assert embedded._load_simple_env(path)["HINDSIGHT_API_X"] == '"quoted"'
    else:
        assert len(attempts) == 2 and attempts[1] == original
        if failure == "rollback":
            assert target.read_bytes() == attempts[0][:4]
            assert caplog.records[-1].levelno == logging.ERROR
            assert str(target) in caplog.messages[-1]
            assert "may be incomplete" in caplog.messages[-1] and "check" in caplog.messages[-1].lower()
            assert "registered settings were not saved" not in caplog.text
        else:
            assert target.read_bytes() == original
            assert str(path) in caplog.text and "registered settings were not saved" in caplog.text
        assert "quoted" not in caplog.text and "gpt" not in caplog.text


@pytest.mark.parametrize("failure", ["symlink", "replace", "busy"])
def test_failed_link_restore_cleans_both_temporary_files(
    monkeypatch: pytest.MonkeyPatch, managed_profile: ManagedProfile, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    """Report a detached profile with its original link text, and clean up both temporary files."""
    path = managed_profile.path
    target = managed_profile.target
    link = os.readlink(path)
    replace = os.replace
    delays: list[float] = []

    def refuse_link(self: Path, dest: str) -> Never:
        """Simulate a file system that refuses new links."""
        raise PermissionError("quoted")

    def refuse_swaps(src: str | Path, dst: str | Path) -> None:
        """Refuse restoration only, after create_profile has replaced the link."""
        if Path(dst) == target:
            raise PermissionError("cannot replace")
        if Path(dst) == path and Path(src).is_symlink():
            if failure == "busy":
                raise PermissionError("quoted")
            raise OSError("quoted")
        return replace(src, dst)

    if failure == "symlink":
        monkeypatch.setattr(Path, "symlink_to", refuse_link)
    monkeypatch.setattr(time, "sleep", delays.append)
    monkeypatch.setattr(os, "replace", refuse_swaps)
    assert embedded._start_daemon(_REGISTER_CONFIG, "hermes") == "http://127.0.0.1:9100"
    assert not path.is_symlink()
    assert embedded._load_simple_env(path)["HINDSIGHT_API_LLM_MODEL"] == "gpt"
    assert list(target.parent.iterdir()) == [target]
    assert not list(path.parent.glob("*.tmp"))
    assert caplog.records[-1].levelno == logging.WARNING
    message = caplog.messages[-1]
    assert str(path) in message and link in message
    assert "link was not restored" in message and "later edits" in message and "no longer reach" in message
    assert "Could not restore" not in caplog.text
    assert "quoted" not in caplog.text and "gpt" not in caplog.text
    if failure == "busy":
        assert 2 <= len(delays) <= 5
    else:
        assert not delays


def test_a_busy_profile_link_swap_is_retried(
    monkeypatch: pytest.MonkeyPatch, managed_profile: ManagedProfile, caplog: pytest.LogCaptureFixture
) -> None:
    """Retry a sharing violation without losing a save during the delay."""
    path = managed_profile.path
    replace = os.replace
    delays: list[float] = []

    def busy_twice(src: str | Path, dst: str | Path) -> None:
        """Hold the registered file open for the first two attempts."""
        if Path(dst) == path and Path(src).is_symlink() and len(delays) < 2:
            raise PermissionError("busy")
        replace(src, dst)

    def save_while_busy(delay: float) -> None:
        """Simulate an editor saving before it lets go of the file."""
        delays.append(delay)
        if len(delays) == 1:
            path.write_bytes(path.read_bytes().replace(b"HINDSIGHT_API_PORT=9100", b"HINDSIGHT_API_PORT=9200"))

    monkeypatch.setattr(time, "sleep", save_while_busy)
    monkeypatch.setattr(os, "replace", busy_twice)
    assert embedded._start_daemon(_REGISTER_CONFIG, "hermes") == "http://127.0.0.1:9200"
    assert path.is_symlink() and path.resolve() == managed_profile.target
    assert len(delays) == 2 and all(0 < delay < 1 for delay in delays)
    assert "not restored" not in caplog.text and "Could not restore" not in caplog.text


def test_registered_target_is_published_before_the_link(
    monkeypatch: pytest.MonkeyPatch, managed_profile: ManagedProfile
) -> None:
    """There must be no instant at which the restored link exposes the old target."""
    path = managed_profile.path
    target = managed_profile.target
    replace = os.replace
    published = []

    def record_link_swap(src: str | Path, dst: str | Path) -> None:
        """Observe the target at the moment the link becomes visible."""
        if Path(dst) == path and Path(src).is_symlink():
            published.append(target.read_bytes())
        return replace(src, dst)

    monkeypatch.setattr(os, "replace", record_link_swap)
    embedded._start_daemon(_REGISTER_CONFIG, "hermes")
    assert published == [target.read_bytes()]
    assert b"HINDSIGHT_API_LLM_MODEL=gpt\n" in published[0]


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
def test_missing_target_directory_keeps_the_link_and_start_result(
    hermes_env: Path, registering_manager: DaemonEmbedManager, caplog: pytest.LogCaptureFixture
) -> None:
    """Keep the original dangling link even if registration cannot create its destination."""
    path = embedded._embedded_profile_env_path({"profile": "hermes"})
    target = hermes_env / "missing" / "managed.env"
    path.symlink_to(target)

    assert embedded._start_daemon(_REGISTER_CONFIG, "hermes") == registering_manager.get_url("hermes")
    assert path.is_symlink() and path.readlink() == target
    assert not target.exists()
    assert str(path) in caplog.text and str(target.parent) in caplog.text
    assert "registered settings were not saved" in caplog.text and "gpt" not in caplog.text


def _profile_with_database(tmp_path: Path, env_text: str, *, has_database: bool = True) -> Path:
    """A profile env under the test's HOME, with or without the profile's own pg0 instance."""
    path = tmp_path / ".hindsight" / "profiles" / "my.team.env"
    path.parent.mkdir(parents=True)
    path.write_text(env_text, encoding="utf-8")
    if has_database:
        (tmp_path / ".pg0" / "instances" / "hindsight-embed-my-team").mkdir(parents=True)
    return path


def _own_database(profile: str) -> str:
    """Mirror the manager's pg0 naming for dotted test profiles."""
    return "pg0://hindsight-embed-" + profile.replace(".", "-")


def _start(
    monkeypatch: pytest.MonkeyPatch,
    *,
    running: bool = False,
    scrubs: bool = True,
    ensure_running: Callable[[dict[str, str], str], bool] | None = None,
) -> dict[str, str] | None:
    """Start the daemon through a fake manager; return the config the launch decision received."""
    seen = []

    def record(config: dict[str, str], profile: str) -> bool:
        """Capture the configuration at launch."""
        seen.append(config)
        return True

    manager = SimpleNamespace(
        get_database_url=_own_database,
        is_running=lambda profile: running,
        ensure_running=ensure_running or record,
        get_url=lambda profile: "http://127.0.0.1:54321",
    )
    monkeypatch.setitem(sys.modules, "hindsight_embed", SimpleNamespace(get_embed_manager=lambda: manager))
    monkeypatch.setattr(embedded, "_embed_scrubs_parent_env", lambda: scrubs)
    monkeypatch.setattr(embedded, "_start_daemon_in_clean_child", record)
    monkeypatch.setattr(embedded, "_PINNED_PROFILES", set())
    assert embedded._start_daemon({"HINDSIGHT_API_LLM_MODEL": "gpt"}, "my.team") == "http://127.0.0.1:54321"
    return seen[0] if seen else None


_OWN = "pg0://hindsight-embed-my-team"
_OTHER_URL = "postgresql://u:hunter2@db/other"


def _no_profile_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test on any write the plugin could make to a profile env during a start."""

    def refuse(*_args: object, **_kwargs: object) -> Never:
        """Reject both direct writes and renames."""
        raise AssertionError("a daemon start wrote to the profile env")

    monkeypatch.setattr(embedded, "_secure_write_profile_env", refuse)
    monkeypatch.setattr(embedded.os, "replace", refuse)


@pytest.mark.parametrize("where", ["process", "profile"])
def test_an_existing_profile_keeps_its_database_when_an_api_url_is_set(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path, caplog: pytest.LogCaptureFixture, where: str
) -> None:
    """hindsight-embed < 1 ignored HINDSIGHT_API_DATABASE_URL, 1.3.1 connects to it: updating must not move
    a profile off the database that holds its memories. The pin goes to the launch, not into the file."""
    text = "# mine\nHINDSIGHT_API_PORT=9100"
    if where == "process":
        monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    else:
        text += f"\nHINDSIGHT_API_DATABASE_URL={_OTHER_URL}"
    path = _profile_with_database(hermes_env, text)
    _no_profile_writes(monkeypatch)

    config = _start(monkeypatch)

    assert config == {"HINDSIGHT_API_LLM_MODEL": "gpt", "HINDSIGHT_EMBED_API_DATABASE_URL": _OWN}
    assert path.read_text(encoding="utf-8") == text
    assert [p.name for p in path.parent.iterdir()] == [path.name]
    assert "own database" in caplog.text and "hindsight-embed" not in caplog.text.split("own database")[0]
    assert "hunter2" not in caplog.text


def test_the_warning_is_logged_once_per_profile(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Repeated starts should warn only once about the inherited database."""
    monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    _profile_with_database(hermes_env, "")
    manager = SimpleNamespace(get_database_url=_own_database)
    monkeypatch.setattr(embedded, "_PINNED_PROFILES", set())
    (hermes_env / ".pg0" / "instances" / "hindsight-embed-other").mkdir()
    for profile in ("my.team", "other") * 3:
        embedded._pin_profile_database(manager, {}, profile)
    warned = [record.args[1] for record in caplog.records if "own database" in record.getMessage()]
    assert warned == ["my.team", "other"]


@pytest.mark.parametrize(
    ("text", "process", "has_database"),
    [
        ("", {}, True),  # no URL in play
        ("", {"HINDSIGHT_API_DATABASE_URL": _OTHER_URL}, False),  # new profile: the URL is the user's choice
        (f"HINDSIGHT_EMBED_API_DATABASE_URL={_OTHER_URL}\n", {"HINDSIGHT_API_DATABASE_URL": _OTHER_URL}, True),
        ("", {"HINDSIGHT_EMBED_API_DATABASE_URL": _OTHER_URL, "HINDSIGHT_API_DATABASE_URL": _OTHER_URL}, True),
        ("HINDSIGHT_API_DATABASE_URL=pg0://hindsight-embed-my-team\n", {}, True),  # already its own
        # Its own, with a port, credentials and settings a pin would drop.
        ("", {"HINDSIGHT_API_DATABASE_URL": "pg0://u:p@w@hindsight-embed-my-team:5544?max_connections=300"}, True),
        # Chosen with the forms the daemon parser accepts.
        (f"export HINDSIGHT_EMBED_API_DATABASE_URL={_OTHER_URL}\n", {"HINDSIGHT_API_DATABASE_URL": _OTHER_URL}, True),
        (f'HINDSIGHT_EMBED_API_DATABASE_URL="{_OTHER_URL}"\n', {"HINDSIGHT_API_DATABASE_URL": _OTHER_URL}, True),
    ],
)
def test_a_chosen_database_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path, text: str, process: dict[str, str], has_database: bool
) -> None:
    """Leave explicit choices and new profiles unpinned."""
    for key, value in process.items():
        monkeypatch.setenv(key, value)
    path = _profile_with_database(hermes_env, text, has_database=has_database)
    chosen = {"HINDSIGHT_EMBED_API_DATABASE_URL": _OTHER_URL} if "HINDSIGHT_EMBED_API_DATABASE_URL" in text else {}
    assert _start(monkeypatch) == {"HINDSIGHT_API_LLM_MODEL": "gpt", **chosen}
    assert path.read_text(encoding="utf-8") == text


def test_a_choice_behind_a_byte_order_mark_reaches_the_daemon(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path
) -> None:
    """hindsight-embed misreads the first key of a file with a BOM, so the choice has to travel in the config."""
    chosen = "postgresql://u@db/chosen"
    monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    _profile_with_database(hermes_env, f"\ufeffHINDSIGHT_EMBED_API_DATABASE_URL={chosen}\n")
    assert _start(monkeypatch)["HINDSIGHT_EMBED_API_DATABASE_URL"] == chosen


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a folder of any mode")
def test_an_inaccessible_profile_folder_is_not_a_missing_file(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path
) -> None:
    """A choice saved there cannot be seen, so nothing may start on another database."""
    monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    path = _profile_with_database(hermes_env, f"HINDSIGHT_EMBED_API_DATABASE_URL={_OTHER_URL}\n")
    path.parent.chmod(0)
    try:
        with pytest.raises(PermissionError):
            _start(monkeypatch)
    finally:
        path.parent.chmod(0o700)


def test_a_daemon_that_answers_and_then_exits_is_replaced_on_the_profile_database(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path
) -> None:
    """The pin does not depend on Hermes seeing the daemon down: a daemon that answers is_running and exits
    before hindsight-embed decides to launch is replaced on the profile's database. The launch resolves the
    URL with hindsight-embed's own resolve_database_url over its own profile-then-config merge."""
    from hindsight_embed.daemon_embed_manager import DaemonEmbedManager

    monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    path = _profile_with_database(hermes_env, "HINDSIGHT_API_PORT=9100\n")
    launched = []

    def exited_then_launch(config: dict[str, str], profile: str) -> bool:
        """Resolve the database again as the replacement daemon starts."""
        merged = {**embedded._load_simple_env(path), **config}  # _start_daemon_locked's merge
        resolver = SimpleNamespace(get_database_url=_own_database)
        launched.append(DaemonEmbedManager.resolve_database_url(resolver, profile, merged))
        return True

    _start(monkeypatch, running=True, ensure_running=exited_then_launch)
    assert launched == [_OWN]


def test_the_old_embed_path_hands_the_pin_to_the_child(monkeypatch: pytest.MonkeyPatch, hermes_env: Path) -> None:
    """The child needs the same pin as a direct launch."""
    monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    _profile_with_database(hermes_env, "")
    assert _start(monkeypatch, scrubs=False)["HINDSIGHT_EMBED_API_DATABASE_URL"] == _OWN


@pytest.mark.skipif(os.name != "posix", reason="symlinks and mode bits")
def test_a_start_leaves_a_symlinked_or_read_only_profile_env_untouched(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path
) -> None:
    """No sidecar, no swap: a start reads the profile env and writes nothing next to it."""
    monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    target = hermes_env / "managed" / "my.team.env"
    target.parent.mkdir()
    target.write_text("HINDSIGHT_API_PORT=9100\n", encoding="utf-8")
    path = _profile_with_database(hermes_env, "")
    path.unlink()
    path.symlink_to(target)
    path.parent.chmod(0o555)
    try:
        assert _start(monkeypatch)["HINDSIGHT_EMBED_API_DATABASE_URL"] == _OWN
    finally:
        path.parent.chmod(0o755)
    assert path.is_symlink()
    assert target.read_text(encoding="utf-8") == "HINDSIGHT_API_PORT=9100\n"
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]


def test_an_editor_save_during_a_start_is_kept(monkeypatch: pytest.MonkeyPatch, hermes_env: Path) -> None:
    """An editor that takes no lock of ours (the hindsight-embed control center) saves while Hermes starts the
    daemon: nothing in the start writes the file, so the save stands."""
    monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    path = _profile_with_database(hermes_env, "HINDSIGHT_API_PORT=9100\n")
    saved = f"HINDSIGHT_API_PORT=9100\nHINDSIGHT_EMBED_API_DATABASE_URL={_OTHER_URL}\n"

    def editor_saves_during_launch(config: dict[str, str], profile: str) -> bool:
        """Save before the launch decision returns."""
        path.write_text(saved, encoding="utf-8")
        return True

    _start(monkeypatch, ensure_running=editor_saves_during_launch)
    assert path.read_text(encoding="utf-8") == saved


def test_a_rewrite_keeps_values_it_does_not_own_as_written(hermes_env: Path) -> None:
    """The daemon unquotes on read; a rewrite that also unquoted would strip one more layer every time."""
    kept = 'HINDSIGHT_API_TENANT_API_KEY=\'"t"\'\nHINDSIGHT_API_EXTRA="a b"\nHINDSIGHT_API_PORT=9077\n'
    path = _profile_env(_OWNED.replace("gpt", "old-model") + kept)

    for _ in range(2):
        embedded._materialize_embedded_profile_env(_CFG)

    assert path.read_text(encoding="utf-8").endswith(kept)
    assert embedded._load_simple_env(path)["HINDSIGHT_API_TENANT_API_KEY"] == '"t"'


def _run_embedded_setup(monkeypatch: pytest.MonkeyPatch, hermes_home: Path) -> None:
    """Run local setup with a blank key prompt."""
    from hindsight_hermes import setup

    choices = iter(["local_embedded", "openai"])
    monkeypatch.setattr(setup, "_select", lambda *a, **k: next(choices))
    monkeypatch.setattr(setup, "_secret_prompt", lambda label: "")  # blank: keep the saved key
    monkeypatch.setattr(setup, "_check_mode_dependencies", lambda mode: None)
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    provider = SimpleNamespace(_config={"profile": "hermes"}, save_config=lambda *a, **k: None)
    setup.run_setup(provider, str(hermes_home), {"memory": {}})


def test_setup_passes_the_raw_profile_fallback_to_materialization(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path
) -> None:
    """Check setup's handoff before the writer can independently recover the raw key."""
    from hindsight_hermes import setup

    raw = """'"saved"'"""
    _profile_env(f"HINDSIGHT_API_LLM_API_KEY={raw}\n")
    received = []
    monkeypatch.setattr(
        setup, "_materialize_embedded_profile_env", lambda config, *, llm_api_key: received.append(llm_api_key)
    )
    _run_embedded_setup(monkeypatch, hermes_env)
    assert received == [raw]


@pytest.mark.parametrize("saved_in", ["hermes", "profile"])
def test_setup_keeps_a_saved_llm_key_as_written(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path, saved_in: str
) -> None:
    """A key that itself starts and ends with a quote, kept through a blank prompt: decoding and saving it back
    would strip a layer the next reader strips again, and the daemon would get a different key."""
    line = """'"k"'"""
    hermes_env_file = hermes_env / ".env"
    profile = embedded._embedded_profile_env_path({"profile": "hermes"})
    profile.parent.mkdir(parents=True, exist_ok=True)
    if saved_in == "hermes":
        hermes_env_file.write_text(f"HINDSIGHT_LLM_API_KEY={line}\n", encoding="utf-8-sig")
    else:
        profile.write_text(f"HINDSIGHT_API_LLM_API_KEY={line}\n", encoding="utf-8")

    _run_embedded_setup(monkeypatch, hermes_env)

    assert f"HINDSIGHT_API_LLM_API_KEY={line}\n" in profile.read_text(encoding="utf-8")
    assert embedded._load_simple_env(profile)["HINDSIGHT_API_LLM_API_KEY"] == '"k"'
    if saved_in == "hermes":
        assert f"HINDSIGHT_LLM_API_KEY={line}\n" in hermes_env_file.read_text(encoding="utf-8")


def test_a_rewrite_keeps_a_saved_key_it_fell_back_to_as_written(hermes_env: Path) -> None:
    """No key in config or secret scope: the build falls back to the saved one. A rewrite for other drift must
    write it back as it was, not decoded, or a key that starts and ends with a quote loses a layer."""
    key_line = """HINDSIGHT_API_LLM_API_KEY='"k"'\n"""
    path = _profile_env(key_line + "HINDSIGHT_API_LLM_PROVIDER=openai\nHINDSIGHT_API_LLM_MODEL=old-model\n")
    config = {"profile": "hermes", "llm_provider": "openai", "llm_model": "gpt"}
    assert embedded._profile_env_drifted(config)

    embedded._materialize_embedded_profile_env(config)

    assert key_line in path.read_text(encoding="utf-8")
    assert embedded._load_simple_env(path)["HINDSIGHT_API_LLM_MODEL"] == "gpt"
    assert embedded._profile_env_drifted(config) is False


def test_an_unreadable_profile_env_prevents_reuse_and_never_launches_unpinned(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path
) -> None:
    """The real manager needs the unreadable file even to locate a running daemon."""
    import hindsight_embed

    path = _profile_with_database(hermes_env, f"{embedded._API_DATABASE_URL}={_OTHER_URL}\n")
    manager = hindsight_embed.get_embed_manager()
    real_read_text = Path.read_text
    reads = []

    def unreadable(self: Path, *args: Any, **kwargs: Any) -> str:
        """Refuse both the plugin's pin lookup and the manager's port lookup."""
        if self == path:
            reads.append(kwargs.get("encoding"))
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    def must_not_launch(config: dict[str, str], profile: str) -> Never:
        """Fail on either launch path before any process starts."""
        pytest.fail("a daemon was launched without knowing the pin")

    monkeypatch.setattr(Path, "read_text", unreadable)
    monkeypatch.setattr(hindsight_embed, "get_embed_manager", lambda: manager)
    monkeypatch.setattr(manager, "ensure_running", must_not_launch)
    monkeypatch.setattr(embedded, "_start_daemon_in_clean_child", must_not_launch)
    with pytest.raises(PermissionError) as error:
        embedded._start_daemon(_REGISTER_CONFIG, "my.team")
    assert error.value.filename == str(path)
    assert reads == ["utf-8-sig", "utf-8"]


def test_a_rewrite_compares_and_keeps_values_from_one_read(monkeypatch: pytest.MonkeyPatch, hermes_env: Path) -> None:
    """A configured key must win over an editor's save that lands between two reads of the profile env: compare
    and keep values from the same snapshot."""
    path = _profile_env("HINDSIGHT_API_LLM_API_KEY=new-key\nHINDSIGHT_API_LLM_MODEL=old-model\n")
    config = {"profile": "hermes", "llm_provider": "openai", "llm_model": "gpt", "llm_api_key": "new-key"}
    real_read_text = Path.read_text
    reads = []

    def editor_saves_after_the_first_read(self: Path, *args: Any, **kwargs: Any) -> str:
        """Change the saved key between the snapshot and any later reads."""
        text = real_read_text(self, *args, **kwargs)
        if self == path:
            reads.append(text)
            if len(reads) == 1:
                self.write_text(
                    "HINDSIGHT_API_LLM_API_KEY=other-key\nHINDSIGHT_API_LLM_MODEL=old-model\n", encoding="utf-8"
                )
        return text

    monkeypatch.setattr(Path, "read_text", editor_saves_after_the_first_read)
    embedded._materialize_embedded_profile_env(config)
    monkeypatch.setattr(Path, "read_text", real_read_text)

    assert embedded._load_simple_env(path)["HINDSIGHT_API_LLM_API_KEY"] == "new-key"
