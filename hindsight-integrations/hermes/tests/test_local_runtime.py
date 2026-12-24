"""local_embedded's in-process requirements and the out-of-process daemon handoff.

The server used to be imported into Hermes' own venv (``from hindsight import
HindsightEmbedded``, provided by ``hindsight-all``). It cannot be installed there —
hindsight-api-slim needs protobuf>=7.35.1 against mem0ai's and modal's protobuf<7.0, and
otel-semconv>=0.65b0 against mistralai's <0.61 — so the daemon runs as a separate process and
this venv keeps only a client plus the daemon manager.
"""

from __future__ import annotations

import itertools
import json
import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import IO, TYPE_CHECKING, Any, Never

import pytest
from hindsight_hermes import embedded

if TYPE_CHECKING:
    from hindsight_hermes import HindsightMemoryProvider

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

    url = embedded._start_daemon(config, "hermes").url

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

    assert embedded._start_daemon({"HINDSIGHT_API_LLM_API_KEY": "sk-secret"}, "hermes").url == "http://127.0.0.1:54321"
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

    assert embedded._start_daemon({}, "hermes").url == "http://127.0.0.1:54321"
    assert calls["ensure_running"] == ({}, "hermes")


def test_a_running_daemon_is_reused_instead_of_respawning_the_helper(monkeypatch, hermes_env):
    _fake_embed_module(monkeypatch, hermes_env, running=True, scrubs=False)
    monkeypatch.setattr(
        embedded.subprocess, "run", lambda *a, **k: pytest.fail("must not spawn a helper for a live daemon")
    )

    assert embedded._start_daemon({}, "hermes").url == "http://127.0.0.1:54321"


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


# Every way these parts combine into one line of a profile env, two lines for one key, and files with several keys.
# The last two give the keys "export KEY" and "#KEY": both readers drop one "export " before they look for a comment.
_ENV_PREFIXES = ("", "  ", "export ", "  export   ", "export\t", "#", "# export ", "export export ", "export  #")
_ENV_SEPARATORS = ("=", " = ", "", ": ")
_ENV_VALUES = (
    *("", "v", "  v  ", "a b", "a=b", "v # note", "v\t# note", "#v", "$HOME", "a\\nb", "\u00e4", "a\u2028b", "a\x0cb"),
    *('"', "'", '""', '"v"', "'v'", '" v "', "\"v'", '"v', 'v"', '""v""', "'\"v\"'", "\"'v'\""),
    *('"v" # note', '"a # b"', '"a\\nb"', '"$HOME"'),
)
_ENV_LINES = tuple(
    f"{prefix}KEY{separator}{value}"
    for prefix, separator, value in itertools.product(_ENV_PREFIXES, _ENV_SEPARATORS, _ENV_VALUES)
)
_ENV_ASSIGNMENTS = ("KEY=v", "export KEY='w'", 'KEY = "x"', "#KEY=y", "KEY", "KEY=")
_ENV_SEVERAL_KEYS = ("A=1", "export B='2'", "C=\"'3'\"  # note", "# D=4", "E=")
_ENV_TEXTS = (
    *_ENV_LINES,
    *("\n".join(lines) for lines in itertools.permutations(_ENV_SEVERAL_KEYS)),
    *("\n".join(pair) for pair in itertools.product(_ENV_ASSIGNMENTS, repeat=2)),
    *("\r\n".join(pair) + "\r\n" for pair in itertools.product(_ENV_ASSIGNMENTS, repeat=2)),
)


def test_the_profile_env_reads_as_the_daemon_reads_it(tmp_path: Path) -> None:
    """The plugin has its own env reader, and it decides from it whether a database was chosen. The expected
    values come from the installed hindsight-embed, not from this file, so a change on either side fails here if
    it shows in one of these files.
    A byte order mark and bytes that are not UTF-8 are left out: the plugin accepts both on purpose."""
    from hindsight_embed.profile_manager import parse_env_file

    path = tmp_path / "hermes.env"
    differing = {}
    for text in _ENV_TEXTS:
        path.write_bytes(text.encode())
        ours, daemon = embedded._load_simple_env(path), parse_env_file(path)
        if ours != daemon:
            differing[text] = (ours, daemon)
    assert differing == {}


def test_a_rewrite_changes_nothing_the_daemon_reads(hermes_env: Path) -> None:
    """Setup rewrites the whole profile env. The daemon must read each setting the plugin does not own in
    these files as before, after the first rewrite and after a second one. That includes the odd keys of
    ``export export KEY=v`` and ``export  #KEY=v``, which a bare ``key=value`` line would change or lose."""
    from hindsight_embed.profile_manager import parse_env_file

    def foreign(path: Path) -> dict[str, str]:
        """What the daemon reads from *path*, without the settings the plugin writes."""
        return {
            key: value for key, value in parse_env_file(path).items() if key not in embedded._PLUGIN_PROFILE_ENV_KEYS
        }

    changed = {}
    for text in _ENV_TEXTS:
        path = _profile_env("")
        path.write_bytes(text.encode())
        before = foreign(path)
        for _ in range(2):
            embedded._materialize_embedded_profile_env(_CFG)
            assert "HINDSIGHT_API_LLM_PROVIDER" in parse_env_file(path), "the rewrite wrote nothing"
            after = foreign(path)
            if after != before:
                changed[text] = (before, after)
    assert changed == {}


def _linked(path: Path, target: Path) -> Path:
    """Move the profile env to *target* and leave a relative link in its place."""
    path.rename(target)
    path.symlink_to(os.path.relpath(target, path.parent))
    return target


# What a rewrite by hindsight-embed would lose: a comment, the outer quotes, "export", a missing last newline.
_SAVED = """# mine\nexport HINDSIGHT_API_X='"quoted"'\nHINDSIGHT_API_Y='  spaced  '"""


@pytest.mark.parametrize("linked", [False, True])
def test_registration_only_appends_the_port(
    hermes_env: Path, registering_manager: DaemonEmbedManager, linked: bool
) -> None:
    """Starting or reusing a daemon keeps the link, the mode and every line, however often it happens."""
    path = _profile_env(_SAVED)
    target = _linked(path, hermes_env / "managed.env") if linked else path
    target.chmod(0o640)
    port = registering_manager.get_url("hermes").rsplit(":", 1)[-1]
    for _ in range(2):
        assert embedded._start_daemon(_REGISTER_CONFIG, "hermes").url == f"http://127.0.0.1:{port}"
        assert target.read_text(encoding="utf-8") == f"{_SAVED}\nHINDSIGHT_API_PORT={port}\n"
        assert path.is_symlink() == linked
        assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert [profile.name for profile in registering_manager._profile_manager.list_profiles()] == ["hermes"]


def test_a_missing_profile_env_is_written_by_embed(registering_manager: DaemonEmbedManager) -> None:
    """With no file to protect, the manager creates it with the settings the daemon got."""
    path = embedded._embedded_profile_env_path({"profile": "hermes"})
    url = embedded._start_daemon(_REGISTER_CONFIG, "hermes").url
    values = embedded._load_simple_env(path)
    assert values["HINDSIGHT_API_LLM_MODEL"] == "gpt"
    assert url == f"http://127.0.0.1:{values['HINDSIGHT_API_PORT']}"


def test_a_dangling_profile_link_gets_its_target(hermes_env: Path, registering_manager: DaemonEmbedManager) -> None:
    """The port is written where the link points, readable by the owner only."""
    path = embedded._embedded_profile_env_path({"profile": "hermes"})
    target = hermes_env / "managed.env"
    path.symlink_to(target)
    url = embedded._start_daemon(_REGISTER_CONFIG, "hermes").url
    assert path.is_symlink()
    assert target.read_text(encoding="utf-8") == f"\nHINDSIGHT_API_PORT={url.rsplit(':', 1)[-1]}\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes a file of any mode")
def test_a_read_only_profile_env_does_not_stop_the_start(
    registering_manager: DaemonEmbedManager, caplog: pytest.LogCaptureFixture
) -> None:
    """The daemon runs on the port it was given; only saving that port fails, and that is said."""
    path = _profile_env("HINDSIGHT_API_X=1\n")
    path.chmod(0o400)
    assert embedded._start_daemon(_REGISTER_CONFIG, "hermes").url == registering_manager.get_url("hermes")
    assert path.read_text(encoding="utf-8") == "HINDSIGHT_API_X=1\n"
    assert "Could not save port" in caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes to a folder of any mode")
@pytest.mark.parametrize("scrubs", [True, False], ids=["current embed", "old embed"])
@pytest.mark.parametrize(
    "text",
    ["HINDSIGHT_API_PORT=9100\n", "HINDSIGHT_API_X=1\n", "\ufeffHINDSIGHT_API_PORT=9100\n", None],
    ids=["port saved", "no port", "byte order mark", "no file"],
)
def test_a_running_daemon_is_reused_when_its_profile_folder_is_read_only(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager, text: str | None, scrubs: bool
) -> None:
    """Reuse needs no write: no lock, sidecar, port or metadata that cannot be saved may stop it."""

    def refuse(*_args: object, **_kwargs: object) -> Never:
        """Stand in for a launch; the daemon already runs."""
        raise AssertionError("launched a second daemon")

    monkeypatch.setattr(registering_manager, "_start_daemon", refuse)
    monkeypatch.setattr(embedded, "_start_daemon_in_clean_child", refuse)
    monkeypatch.setattr(embedded, "_embed_scrubs_parent_env", lambda: scrubs)
    path = _profile_env(text or "")
    path.chmod(0o400)
    if text is None:
        path.unlink()
    path.with_name("other.env").write_text("HINDSIGHT_API_PORT=9200\n", encoding="utf-8")
    folders = [path.parent, path.parent.parent]

    def snapshot() -> dict[Path, tuple[int, bytes | None]]:
        """Mode and content of everything under the folder: a changed file is a write too."""
        return {p: (p.stat().st_mode, p.read_bytes() if p.is_file() else None) for p in folders[1].rglob("*")}

    for folder in folders:
        folder.chmod(0o500)
    try:
        before = snapshot()
        url = embedded._start_daemon(_REGISTER_CONFIG, "hermes").url
        assert url == registering_manager.get_url("hermes")
        assert snapshot() == before
    finally:
        for folder in reversed(folders):
            folder.chmod(0o700)


def test_unwritable_embed_metadata_does_not_stop_the_start(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager, caplog: pytest.LogCaptureFixture
) -> None:
    """The metadata only lists profiles for the CLI."""

    def refuse(metadata: object) -> Never:
        """Stand in for a full disk."""
        raise OSError("no space")

    monkeypatch.setattr(registering_manager._profile_manager, "_save_metadata", refuse)
    _profile_env("HINDSIGHT_API_PORT=9100\n")
    assert embedded._start_daemon(_REGISTER_CONFIG, "hermes").url == "http://127.0.0.1:9100"
    assert "Could not list profile" in caplog.text


@pytest.mark.parametrize("linked", [False, True])
def test_an_editor_save_during_the_start_keeps_the_daemons_url(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path, registering_manager: DaemonEmbedManager, linked: bool
) -> None:
    """The new port is for the next daemon. This one listens on the port it was started with."""
    path = _profile_env("HINDSIGHT_API_PORT=9100\n")
    if linked:
        _linked(path, hermes_env / "managed.env")
    saved = "HINDSIGHT_API_PORT=9200\nHINDSIGHT_API_X='  spaced  '\n"

    def launch(config: dict[str, str], profile: str, extra_args: list[str] | None = None) -> bool:
        """Save from an editor after the daemon took its port, then register as the manager does."""
        port = registering_manager._profile_manager.resolve_profile_paths(profile).port
        path.write_text(saved, encoding="utf-8")
        registering_manager._register_profile(profile, port, config)
        return True

    monkeypatch.setattr(registering_manager, "is_running", lambda profile: False)
    monkeypatch.setattr(registering_manager, "_start_daemon", launch)
    assert embedded._start_daemon(_REGISTER_CONFIG, "hermes").url == "http://127.0.0.1:9100"
    assert path.read_text(encoding="utf-8") == saved
    assert path.is_symlink() == linked


@pytest.mark.parametrize("key", [embedded._EMBED_DATABASE_URL, embedded._API_DATABASE_URL])
@pytest.mark.parametrize("bom_saved", ["before the start", "during the start"])
def test_a_byte_order_mark_does_not_hide_the_database_choice(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager, key: str, bom_saved: str
) -> None:
    """hindsight-embed misses the first key of such a file, so the saved settings also travel in the config."""
    text = f"{key}=pg0://chosen\nHINDSIGHT_API_PORT=9100\n"
    path = _profile_env("\ufeff" + text if bom_saved == "before the start" else text)
    monkeypatch.setenv(embedded._API_DATABASE_URL, "pg0://inherited")
    launched = []

    def launch(config: dict[str, str], profile: str) -> bool:
        """Resolve the database as _start_daemon_locked does, from the file merged with the config."""
        path.write_text("\ufeff" + text, encoding="utf-8")
        merged = {**registering_manager._profile_manager.load_profile_config(profile), **config}
        launched.append(registering_manager.resolve_database_url(profile, merged))
        return True

    monkeypatch.setattr(registering_manager, "ensure_running", launch)
    embedded._start_daemon(_REGISTER_CONFIG, "hermes")
    assert launched == ["pg0://chosen"]


def test_a_port_behind_a_byte_order_mark_is_used(registering_manager: DaemonEmbedManager) -> None:
    """hindsight-embed takes the port from the file alone, so it gets a line it can read."""
    path = _profile_env("\ufeffHINDSIGHT_API_PORT=9100\n")
    for _ in range(2):
        assert embedded._start_daemon(_REGISTER_CONFIG, "hermes").url == "http://127.0.0.1:9100"
        assert path.read_text(encoding="utf-8") == "\ufeffHINDSIGHT_API_PORT=9100\n\nHINDSIGHT_API_PORT=9100\n"


@pytest.mark.parametrize("key", ["HINDSIGHT_EMBED_API_VERSION", "HINDSIGHT_EMBED_CP_VERSION"])
def test_a_version_behind_a_byte_order_mark_is_used(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager, key: str
) -> None:
    """The version of the API and UI commands comes from the file alone as well."""
    monkeypatch.delenv(key, raising=False)
    path = _profile_env(f"\ufeff{key}=9.8.7\nHINDSIGHT_API_PORT=9100\n")
    for _ in range(2):
        embedded._start_daemon(_REGISTER_CONFIG, "hermes")
        assert registering_manager._component_version("hermes", key) == "9.8.7"
        assert path.read_text(encoding="utf-8") == f"\ufeff{key}=9.8.7\nHINDSIGHT_API_PORT=9100\n\n{key}=9.8.7\n"


def test_a_ui_port_behind_a_byte_order_mark_is_used(registering_manager: DaemonEmbedManager) -> None:
    """The port of the control plane comes from the file alone as well."""
    path = _profile_env("\ufeffHINDSIGHT_EMBED_CP_PORT=9555\nHINDSIGHT_API_PORT=9100\n")
    for _ in range(2):
        embedded._start_daemon(_REGISTER_CONFIG, "hermes")
        assert registering_manager._profile_manager.resolve_profile_paths("hermes").ui_port == 9555
        assert path.read_text(encoding="utf-8").count("HINDSIGHT_EMBED_CP_PORT=9555\n") == 2


def test_a_byte_order_mark_added_during_the_start_hides_no_port(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager
) -> None:
    """An editor can save the file while the daemon starts, after hidden settings were repeated."""
    path = _profile_env("HINDSIGHT_API_PORT=9100\n")

    def launch(config: dict[str, str], profile: str) -> bool:
        """Register the port that was read before the launch, as hindsight-embed does; the save falls in between."""
        path.write_text("\ufeffHINDSIGHT_API_PORT=9100\n", encoding="utf-8")
        registering_manager._register_profile(profile, 9100, config)
        return True

    monkeypatch.setattr(registering_manager, "ensure_running", launch)
    assert embedded._start_daemon(_REGISTER_CONFIG, "hermes").url == "http://127.0.0.1:9100"
    assert path.read_text(encoding="utf-8") == "\ufeffHINDSIGHT_API_PORT=9100\n\nHINDSIGHT_API_PORT=9100\n"


def test_a_port_hidden_before_the_launch_is_reported(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager, caplog: pytest.LogCaptureFixture
) -> None:
    """hindsight-embed picked another port because a save hid the user's; say so, for the file now names both."""
    path = _profile_env("HINDSIGHT_API_PORT=9100\n")

    def launch(config: dict[str, str], profile: str) -> bool:
        """The save falls before the port is read, so the daemon gets a fresh one."""
        path.write_text("\ufeffHINDSIGHT_API_PORT=9100\n", encoding="utf-8")
        registering_manager._register_profile(profile, 9222, config)
        return True

    monkeypatch.setattr(registering_manager, "ensure_running", launch)
    assert embedded._start_daemon(_REGISTER_CONFIG, "hermes").url == "http://127.0.0.1:9222"
    assert "HINDSIGHT_API_PORT=9100" in caplog.text
    assert "port 9222" in caplog.text


@pytest.mark.parametrize("saved", [True, False])
def test_an_old_metadata_port_goes_once_the_file_has_one(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager, saved: bool
) -> None:
    """Left behind it stays reserved; dropped too early the profile would lose its port."""
    _profile_env("HINDSIGHT_API_X=1\n")
    profiles = registering_manager._profile_manager
    metadata = profiles._load_metadata()
    metadata.profiles["hermes"] = {"created_at": "then", "port": 9333}
    profiles._save_metadata(metadata)
    if not saved:

        def refuse(*_args: object) -> Never:
            """Stand in for a file that cannot be written."""
            raise PermissionError("read-only")

        monkeypatch.setattr(embedded, "_append_setting", refuse)
    embedded._start_daemon(_REGISTER_CONFIG, "hermes")
    entry = profiles._load_metadata().profiles["hermes"]
    assert entry["created_at"] == "then"
    assert ("port" not in entry) == saved


def test_an_editor_dropping_the_last_newline_does_not_join_two_settings(
    monkeypatch: pytest.MonkeyPatch, hermes_env: Path
) -> None:
    """The save falls right before the append, after anything that could have looked at the file."""
    path = _profile_env("HINDSIGHT_API_X=old\n")
    real_fdopen = os.fdopen

    class SavedInBetween:
        """A file whose first write comes just after an editor's save."""

        def __init__(self, handle: IO[bytes]) -> None:
            self.handle = handle

        def __enter__(self) -> SavedInBetween:
            """Serve the with statement."""
            return self

        def __exit__(self, *_exc: object) -> None:
            """Close the real file."""
            self.handle.close()

        def read(self) -> bytes:
            """Look at the file before the save."""
            return self.handle.read()

        def write(self, data: bytes) -> int:
            """Save from the editor, then write."""
            path.write_text("HINDSIGHT_API_X=new", encoding="utf-8")
            return self.handle.write(data)

    monkeypatch.setattr(embedded.os, "fdopen", lambda fd, mode: SavedInBetween(real_fdopen(fd, mode)))
    embedded._append_setting(path, "HINDSIGHT_API_PORT", "9100")
    monkeypatch.undo()
    assert path.read_text(encoding="utf-8") == "HINDSIGHT_API_X=new\nHINDSIGHT_API_PORT=9100\n"


def test_a_setting_removed_during_the_start_stays_removed(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager
) -> None:
    """Only a byte order mark is a reason to repeat a setting, not its absence from a later read."""
    path = _profile_env("HINDSIGHT_EMBED_API_VERSION=9.8.7\nHINDSIGHT_API_PORT=9100\n")
    removed = "HINDSIGHT_API_PORT=9100\n"
    read_text = Path.read_text
    reads: list[Path] = []

    def read_then_remove(self: Path, *args: Any, **kwargs: Any) -> str:
        """Let an editor remove the version right after the first read."""
        text = read_text(self, *args, **kwargs)
        if self == path and not reads:
            reads.append(self)
            path.write_text(removed, encoding="utf-8")
        return text

    monkeypatch.setattr(Path, "read_text", read_then_remove)
    embedded._start_daemon(_REGISTER_CONFIG, "hermes")
    assert reads
    assert path.read_text(encoding="utf-8") == removed


@pytest.mark.parametrize("mark", ["", "\ufeff"])
def test_an_edit_during_the_start_reaches_the_daemon(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager, mark: str
) -> None:
    """Of the settings that hindsight-embed can read, the ones in the file at the launch count."""
    text = mark + "HINDSIGHT_API_X=1\nHINDSIGHT_API_LLM_BASE_URL=http://old\nHINDSIGHT_API_PORT=9100\n"
    path = _profile_env(text)
    launched: list[dict[str, str]] = []

    def launch(config: dict[str, str], profile: str) -> bool:
        """Merge the file with the config as _start_daemon_locked does, after an editor's save."""
        path.write_text(text.replace("old", "new"), encoding="utf-8")
        launched.append({**registering_manager._profile_manager.load_profile_config(profile), **config})
        return True

    monkeypatch.setattr(registering_manager, "ensure_running", launch)
    embedded._start_daemon(_REGISTER_CONFIG, "hermes")
    assert launched[0]["HINDSIGHT_API_LLM_BASE_URL"] == "http://new"
    assert launched[0]["HINDSIGHT_API_X"] == "1"


@pytest.mark.parametrize("port", ["", "auto"])
def test_an_unusable_saved_port_is_replaced(registering_manager: DaemonEmbedManager, port: str) -> None:
    """hindsight-embed ignores such a port and allocates one, which the next start must find."""
    path = _profile_env(f"HINDSIGHT_API_PORT={port}\n")
    url = embedded._start_daemon(_REGISTER_CONFIG, "hermes").url
    saved = path.read_text(encoding="utf-8")
    assert saved == f"HINDSIGHT_API_PORT={port}\n\nHINDSIGHT_API_PORT={url.rsplit(':', 1)[-1]}\n"
    assert embedded._start_daemon(_REGISTER_CONFIG, "hermes").url == url
    assert path.read_text(encoding="utf-8") == saved


def test_an_embed_that_registers_differently_is_reported(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager, caplog: pytest.LogCaptureFixture
) -> None:
    """If a release stops calling _register_profile, the file is no longer protected; say so."""
    _profile_env("HINDSIGHT_API_PORT=9100\n")
    monkeypatch.setattr(registering_manager, "ensure_running", lambda config, profile: True)
    assert embedded._start_daemon(_REGISTER_CONFIG, "hermes").url == "http://127.0.0.1:9100"
    assert "did not register profile" in caplog.text


@pytest.fixture
def client_keys(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """Record the key of every client that is built."""
    import hindsight_client

    keys: list[str | None] = []

    def record_client(base_url: str, api_key: str | None) -> None:
        """Keep the key that would reach the daemon."""
        keys.append(api_key)

    monkeypatch.setattr(hindsight_client, "Hindsight", record_client)
    return keys


def _embedded_provider(monkeypatch: pytest.MonkeyPatch) -> HindsightMemoryProvider:
    """Build a provider that can start its client without a real runtime."""
    import hindsight_hermes

    monkeypatch.setattr(hindsight_hermes, "_check_local_runtime", lambda: embedded.LocalRuntimeStatus(available=True))
    instance = hindsight_hermes.HindsightMemoryProvider()
    instance._config = dict(_CFG)
    monkeypatch.setattr(instance, "_announce_slow_first_start", lambda profile: None)
    return instance


def test_the_client_gets_the_quoted_tenant_key_after_registration(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager, client_keys: list[str | None]
) -> None:
    """The daemon checks the decoded key, so the client must send the same one after every registration."""
    _profile_env("""HINDSIGHT_API_TENANT_API_KEY='"t"'\nHINDSIGHT_API_PORT=9100\n""")
    instance = _embedded_provider(monkeypatch)
    for _ in range(2):
        instance._new_embedded_client()
    assert client_keys == ['"t"', '"t"']


@pytest.mark.parametrize("before", ["old", None])
@pytest.mark.parametrize("while_launching", [False, True])
def test_a_tenant_key_saved_during_the_start_does_not_split_client_and_daemon(
    monkeypatch: pytest.MonkeyPatch,
    registering_manager: DaemonEmbedManager,
    client_keys: list[str | None],
    before: str | None,
    while_launching: bool,
) -> None:
    """Whichever key the daemon ends up with, the client sends that one."""
    key = "HINDSIGHT_API_TENANT_API_KEY"
    path = _profile_env("HINDSIGHT_API_PORT=9100\n" + (f"{key}={before}\n" if before else ""))
    daemon_keys: list[str] = []

    def save_new_key() -> None:
        path.write_text(f"HINDSIGHT_API_PORT=9100\n{key}=new\n", encoding="utf-8")

    def launch(config: dict[str, str], profile: str) -> bool:
        """Merge the file with the config as _start_daemon_locked does."""
        if while_launching:
            save_new_key()
        daemon_keys.append({**registering_manager._profile_manager.load_profile_config(profile), **config}[key])
        return True

    monkeypatch.setattr(registering_manager, "ensure_running", launch)
    instance = _embedded_provider(monkeypatch)
    if not while_launching:
        monkeypatch.setattr(instance, "_announce_slow_first_start", lambda profile: save_new_key())
    instance._new_embedded_client()
    assert client_keys == daemon_keys == [before or "new"]


def test_a_tenant_key_saved_twice_during_the_start_does_not_split_client_and_daemon(
    monkeypatch: pytest.MonkeyPatch, registering_manager: DaemonEmbedManager, client_keys: list[str | None]
) -> None:
    """The client sends the key the daemon was launched with, not the one the file holds afterwards."""
    key = "HINDSIGHT_API_TENANT_API_KEY"
    path = _profile_env("HINDSIGHT_API_PORT=9100\n")

    def launch(config: dict[str, str], profile: str) -> bool:
        """Merge and register as _start_daemon_locked does, with one save before the launch and one after it."""
        path.write_text(f"HINDSIGHT_API_PORT=9100\n{key}=launched\n", encoding="utf-8")
        merged = {**registering_manager._profile_manager.load_profile_config(profile), **config}
        path.write_text(f"HINDSIGHT_API_PORT=9100\n{key}=later\n", encoding="utf-8")
        registering_manager._register_profile(profile, 9100, merged)
        return True

    monkeypatch.setattr(registering_manager, "ensure_running", launch)
    _embedded_provider(monkeypatch)._new_embedded_client()
    assert client_keys == ["launched"]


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
    assert embedded._start_daemon({"HINDSIGHT_API_LLM_MODEL": "gpt"}, "my.team").url == "http://127.0.0.1:54321"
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

    saved = {"HINDSIGHT_API_DATABASE_URL": _OTHER_URL} if where == "profile" else {}
    assert config == {"HINDSIGHT_API_LLM_MODEL": "gpt", "HINDSIGHT_EMBED_API_DATABASE_URL": _OWN, **saved}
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
        embedded._pin_profile_database(manager, {}, profile, {})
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
    assert _start(monkeypatch) == {"HINDSIGHT_API_LLM_MODEL": "gpt", **embedded._load_simple_env(path)}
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
    """Whether to pin is unknown then, and the manager needs the same file even to locate a running daemon."""
    import hindsight_embed

    path = _profile_with_database(hermes_env, f"{embedded._API_DATABASE_URL}={_OTHER_URL}\n")
    manager = hindsight_embed.get_embed_manager()
    real_read_text = Path.read_text
    reads = []

    def unreadable(self: Path, *args: Any, **kwargs: Any) -> str:
        """Refuse both the plugin's pin lookup and the manager's port lookup."""
        if self == path:
            reads.append(kwargs)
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
    # The plugin's own read, before anything asks the manager, which reads without errors="replace".
    assert reads == [{"encoding": "utf-8", "errors": "replace"}]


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
