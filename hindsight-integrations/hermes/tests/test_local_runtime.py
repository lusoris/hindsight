"""local_embedded's in-process requirements and the out-of-process daemon handoff.

The server used to be imported into Hermes' own venv (``from hindsight import
HindsightEmbedded``, provided by ``hindsight-all``). It cannot be installed there —
hindsight-api-slim needs protobuf>=7.35.1 against mem0ai's and modal's protobuf<7.0, and
otel-semconv>=0.65b0 against mistralai's <0.61 — so the daemon runs as a separate process and
this venv keeps only a client plus the daemon manager.
"""

import contextlib
import http.server
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hindsight_hermes import embedded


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

        def get_database_url(self, profile):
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


def test_the_embed_floor_excludes_daemons_that_cannot_start_on_openai_3():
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


def test_the_start_worker_reconciles_the_profile_env_before_the_daemon_boots(monkeypatch, tmp_path):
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
    monkeypatch.setattr("hindsight_hermes._embedded_profile_env_path", lambda cfg: tmp_path / "p.env")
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


def _profile_with_database(tmp_path, env_text: str, *, has_database: bool = True):
    """A profile env under the test's HOME, with or without the profile's own pg0 instance."""
    path = tmp_path / ".hindsight" / "profiles" / "my.team.env"
    path.parent.mkdir(parents=True)
    path.write_text(env_text, encoding="utf-8")
    if has_database:
        (tmp_path / ".pg0" / "instances" / "hindsight-embed-my-team").mkdir(parents=True)
    return path


def _run_start(monkeypatch, path, *, running=False):
    """Start the daemon through a fake manager; return the profile env it would have read at boot."""
    seen = []
    manager = SimpleNamespace(
        get_database_url=lambda profile: "pg0://hindsight-embed-" + profile.replace(".", "-"),
        is_running=lambda profile: running,
        ensure_running=lambda config, profile: seen.append(path.read_text(encoding="utf-8")) or True,
        get_url=lambda profile: _closed_url(),
    )
    monkeypatch.setitem(sys.modules, "hindsight_embed", SimpleNamespace(get_embed_manager=lambda: manager))
    monkeypatch.setattr(embedded, "_embed_scrubs_parent_env", lambda: True)
    embedded._start_daemon({}, "my.team")
    return seen[0]


_OWN_DATABASE = "HINDSIGHT_EMBED_API_DATABASE_URL=pg0://hindsight-embed-my-team\n"
_OTHER_URL = "postgresql://u:hunter2@db/other"


@pytest.mark.parametrize("where", ["process", "profile"])
def test_an_existing_profile_keeps_its_database_when_an_api_url_is_set(monkeypatch, hermes_env, caplog, where):
    """hindsight-embed < 1 ignored HINDSIGHT_API_DATABASE_URL, 1.3.1 connects to it: updating must not move
    a profile off the database that holds its memories."""
    text = "# mine\nHINDSIGHT_API_PORT=9100"
    if where == "process":
        monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    else:
        text += f"\nHINDSIGHT_API_DATABASE_URL={_OTHER_URL}"
    path = _profile_with_database(hermes_env, text)

    assert _run_start(monkeypatch, path) == f"{text}\n{_OWN_DATABASE}"
    assert "keeping that one" in caplog.text
    assert "hunter2" not in caplog.text
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in path.parent.iterdir() if p.suffix != ".lock"] == [path.name]
    # The next start finds the line and leaves the file alone.
    assert _run_start(monkeypatch, path) == f"{text}\n{_OWN_DATABASE}"


@pytest.mark.parametrize(
    ("text", "process", "has_database"),
    [
        ("", {}, True),  # no URL in play
        ("", {"HINDSIGHT_API_DATABASE_URL": _OTHER_URL}, False),  # new profile: the URL is the user's choice
        (f"HINDSIGHT_EMBED_API_DATABASE_URL={_OTHER_URL}\n", {"HINDSIGHT_API_DATABASE_URL": _OTHER_URL}, True),
        ("", {"HINDSIGHT_EMBED_API_DATABASE_URL": _OTHER_URL, "HINDSIGHT_API_DATABASE_URL": _OTHER_URL}, True),
        ("HINDSIGHT_API_DATABASE_URL=pg0://hindsight-embed-my-team\n", {}, True),  # already its own
        # Chosen with the forms the daemon parser accepts.
        (f"export HINDSIGHT_EMBED_API_DATABASE_URL={_OTHER_URL}\n", {"HINDSIGHT_API_DATABASE_URL": _OTHER_URL}, True),
        (f'HINDSIGHT_EMBED_API_DATABASE_URL="{_OTHER_URL}"\n', {"HINDSIGHT_API_DATABASE_URL": _OTHER_URL}, True),
    ],
)
def test_a_chosen_database_is_left_alone(monkeypatch, hermes_env, text, process, has_database):
    for key, value in process.items():
        monkeypatch.setenv(key, value)
    path = _profile_with_database(hermes_env, text, has_database=has_database)
    assert _run_start(monkeypatch, path) == text


def test_the_daemon_does_not_start_when_the_database_cannot_be_pinned(monkeypatch, hermes_env):
    monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    path = _profile_with_database(hermes_env, "HINDSIGHT_API_PORT=9100\n")

    def refuse(*_args):
        raise PermissionError("read-only")

    monkeypatch.setattr(embedded.os, "replace", refuse)
    with pytest.raises(PermissionError):
        _run_start(monkeypatch, path)
    assert path.read_text(encoding="utf-8") == "HINDSIGHT_API_PORT=9100\n"
    assert [p.name for p in path.parent.iterdir() if p.suffix != ".lock"] == [path.name]


def test_a_running_daemon_starts_even_when_the_profile_env_cannot_be_written(monkeypatch, hermes_env):
    """The pin only matters to a daemon that boots now; a running one already serves the profile."""
    monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    path = _profile_with_database(hermes_env, "HINDSIGHT_API_PORT=9100\n")

    def refuse(*_args):
        raise PermissionError("read-only")

    monkeypatch.setattr(embedded.os, "replace", refuse)
    assert _run_start(monkeypatch, path, running=True) == "HINDSIGHT_API_PORT=9100\n"


def _pause_the_pin_between_write_and_swap(monkeypatch):
    """Hold the first pin after it wrote its temp file and before os.replace; return (paused, go) events."""
    paused, go = threading.Event(), threading.Event()
    write = embedded._secure_write_profile_env

    def write_then_wait(target, text):
        write(target, text)
        if target.suffix == ".tmp" and not paused.is_set():
            paused.set()
            assert go.wait(5), "the test never released the pin"

    monkeypatch.setattr(embedded, "_secure_write_profile_env", write_then_wait)
    return paused, go


def _in_thread(fn, errors):
    def run():
        try:
            fn()
        except BaseException as exc:  # surfaced by the test, not lost in the thread
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    return thread


_PIN_MANAGER = SimpleNamespace(get_database_url=lambda profile: "pg0://hindsight-embed-" + profile.replace(".", "-"))


def test_two_starts_of_one_profile_pin_one_after_the_other(monkeypatch, hermes_env):
    """The second start waits for the first to swap its file in, then finds the pin and leaves the file alone."""
    monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    path = _profile_with_database(hermes_env, "HINDSIGHT_API_PORT=9100\n")
    paused, go = _pause_the_pin_between_write_and_swap(monkeypatch)
    errors = []

    first = _in_thread(lambda: embedded._keep_profile_database(_PIN_MANAGER, "my.team"), errors)
    assert paused.wait(5)
    second = _in_thread(lambda: embedded._keep_profile_database(_PIN_MANAGER, "my.team"), errors)
    second.join(0.5)
    waited = second.is_alive()
    go.set()
    first.join(5)
    second.join(5)

    assert errors == []
    assert waited, "the second start did not wait for the first one's lock"
    assert path.read_text(encoding="utf-8") == f"HINDSIGHT_API_PORT=9100\n{_OWN_DATABASE}"
    assert [p.name for p in path.parent.iterdir() if p.suffix != ".lock"] == [path.name]


def test_a_profile_rewrite_during_the_pin_is_not_lost(monkeypatch, hermes_env):
    """The pin swaps in a copy read before its write; a rewrite that lands in between must survive it."""
    monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    path = _profile_with_database(hermes_env, "HINDSIGHT_API_PORT=9100\n")
    paused, go = _pause_the_pin_between_write_and_swap(monkeypatch)
    errors = []

    pin = _in_thread(lambda: embedded._keep_profile_database(_PIN_MANAGER, "my.team"), errors)
    assert paused.wait(5)
    rewrite = _in_thread(lambda: embedded._materialize_embedded_profile_env({**_CFG, "profile": "my.team"}), errors)
    rewrite.join(0.5)
    go.set()
    pin.join(5)
    rewrite.join(5)

    assert errors == []
    env = embedded._load_simple_env(path)
    assert env["HINDSIGHT_API_LLM_MODEL"] == "gpt"  # the rewrite
    assert env["HINDSIGHT_EMBED_API_DATABASE_URL"] == "pg0://hindsight-embed-my-team"  # the pin
    assert env["HINDSIGHT_API_PORT"] == "9100"


def _closed_url() -> str:
    """A local URL where nothing listens: the port was bound and released."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"


@contextlib.contextmanager
def _health_server(delay: float = 0.0, body: bytes = b'{"status": "healthy", "database": "connected"}'):
    """A local daemon stand-in that answers /health with 200 and *body* after *delay* seconds."""

    class Health(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            time.sleep(delay)
            self.send_response(200 if self.path == "/health" else 404)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Health)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("answers", [True, False])
def test_a_daemon_the_short_probe_missed_is_reused_only_when_it_answers_a_longer_probe(
    monkeypatch, hermes_env, answers
):
    """is_running is a 2 s probe: when the pin cannot be written, a daemon that answers the longer, non-starting
    health probe is reused as it is and nothing starts; a daemon that does not answer keeps the failure fatal."""
    monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    for var in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)  # else the proxy half below proves nothing
    monkeypatch.setenv("HTTP_PROXY", _closed_url())  # a proxy must not answer for the local daemon
    path = _profile_with_database(hermes_env, "HINDSIGHT_API_PORT=9100\n")
    started = []

    def refuse(*_args):
        raise PermissionError("read-only")

    monkeypatch.setattr(embedded.os, "replace", refuse)
    monkeypatch.setattr(embedded, "_embed_scrubs_parent_env", lambda: True)
    with _health_server(delay=0.3) as live:
        url = live if answers else _closed_url()
        manager = SimpleNamespace(
            get_database_url=_PIN_MANAGER.get_database_url,
            is_running=lambda profile: False,  # every short probe misses
            ensure_running=lambda config, profile: started.append(profile) or True,
            get_url=lambda profile: url,
        )
        monkeypatch.setitem(sys.modules, "hindsight_embed", SimpleNamespace(get_embed_manager=lambda: manager))
        if answers:
            assert embedded._start_daemon({}, "my.team") == url
        else:
            with pytest.raises(PermissionError):
                embedded._start_daemon({}, "my.team")

    assert started == []
    assert path.read_text(encoding="utf-8") == "HINDSIGHT_API_PORT=9100\n"


def test_a_rewrite_keeps_values_it_does_not_own_as_written(hermes_env):
    """The daemon unquotes on read; a rewrite that also unquoted would strip one more layer every time."""
    kept = 'HINDSIGHT_API_TENANT_API_KEY=\'"t"\'\nHINDSIGHT_API_EXTRA="a b"\nHINDSIGHT_API_PORT=9077\n'
    path = _profile_env(_OWNED.replace("gpt", "old-model") + kept)

    for _ in range(2):
        embedded._materialize_embedded_profile_env(_CFG)

    assert path.read_text(encoding="utf-8").endswith(kept)
    assert embedded._load_simple_env(path)["HINDSIGHT_API_TENANT_API_KEY"] == '"t"'


def test_a_pin_waits_for_the_embed_registration_of_a_running_daemon(monkeypatch, hermes_env):
    """hindsight-embed rewrites the profile env from a snapshot when it registers a running daemon's profile.
    A second start whose short probe missed that daemon must not pin in between, or the rewrite drops the pin."""
    monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", _OTHER_URL)
    path = _profile_with_database(hermes_env, "HINDSIGHT_API_PORT=9100\n")
    registering, go = threading.Event(), threading.Event()

    def register(config, profile):  # what ensure_running does for a daemon it finds running
        snapshot = path.read_text(encoding="utf-8")
        registering.set()
        assert go.wait(5), "the test never released the registration"
        path.write_text(snapshot, encoding="utf-8")
        return True

    def manager(running):
        return SimpleNamespace(
            get_database_url=_PIN_MANAGER.get_database_url,
            is_running=lambda profile: running,
            ensure_running=register,
            get_url=lambda profile: "http://127.0.0.1:54321",
        )

    monkeypatch.setattr(embedded, "_embed_scrubs_parent_env", lambda: True)
    errors = []
    monkeypatch.setitem(sys.modules, "hindsight_embed", SimpleNamespace(get_embed_manager=lambda: manager(True)))
    reuse = _in_thread(lambda: embedded._start_daemon({}, "my.team"), errors)
    assert registering.wait(5)
    missed = manager(False)
    pin = _in_thread(lambda: embedded._keep_profile_database(missed, "my.team"), errors)
    pin.join(0.5)
    go.set()
    reuse.join(5)
    pin.join(5)

    assert errors == []
    assert embedded._load_simple_env(path)["HINDSIGHT_EMBED_API_DATABASE_URL"] == "pg0://hindsight-embed-my-team"


@pytest.mark.parametrize("body", [b"ok", b'{"status": "healthy", "database": "disconnected"}', b"[]"])
def test_the_longer_probe_accepts_only_a_hindsight_health_answer(body):
    """Any 200 on the port is not the daemon: only Hindsight's healthy, connected payload counts."""
    with _health_server(body=body) as url:
        assert embedded._daemon_answers(url) is False
    with _health_server() as url:
        assert embedded._daemon_answers(url) is True
