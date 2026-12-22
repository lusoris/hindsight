"""Local-embedded Hindsight runtime: import probe, install hint, the per-profile env
file the standalone ``hindsight-embed`` daemon consumes, and the health-grace export."""

from __future__ import annotations

import contextlib
import importlib
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
import uuid
from codecs import BOM_UTF8
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.secret_scope import UnscopedSecretError, get_secret

from .settings import _DEFAULT_IDLE_TIMEOUT, _daemon_llm_provider, _parse_int_setting

logger = logging.getLogger(__name__.rpartition(".")[0])

# Read by hindsight_embed.daemon_embed_manager AT IMPORT TIME: how long to wait
# for a slow /health before killing the daemon as stale. Busy hosts exceed the
# upstream 2s check and get needlessly restarted, so it's plugin config.
# Env var the embedded daemon manager reads (at import time, as a module-level constant) to size the grace
# window it waits for a slow /health before declaring a daemon stale and killing it. We surface it as plugin
# config so users can raise it without hand-setting an env var, consistent with "config.json, not raw env
# vars". See #13125.
_PORT_HEALTH_GRACE_ENV = "HINDSIGHT_EMBED_PORT_HEALTH_GRACE_TIMEOUT"

# The daemon's database: hindsight-embed reads the first name before the second.
_EMBED_DATABASE_URL = "HINDSIGHT_EMBED_API_DATABASE_URL"
_API_DATABASE_URL = "HINDSIGHT_API_DATABASE_URL"

# Stale embedded-daemon connection markers (client recreated, operation retried once).
_RETRIABLE_CONNECTION_MARKERS = (
    "cannot connect to host",
    # Connection-establishment / DNS failure message patterns. These surface when the exception TYPE is
    # generic (RuntimeError/Exception from a local shim, MCP bridge, subprocess wrapper, or an SDK that
    # re-raises without chaining) so the _TRANSPORT_ERROR_TYPES check never fires, and the error carries no
    # HTTP status. Without message-level matching they fall through to FailoverReason.unknown, which misses
    # the transport eager-fallback path in the retry loop (unknown retries the same dead endpoint for the
    # full budget before fallback). Ported from anomalyco/opencode#40707, which hit the same bug shape:
    # serialized midstream errors matched by type only. Deliberately EXCLUDES mid-stream disconnect strings
    # ("connection reset by peer", "peer closed connection", "unexpected eof", "socket hang up") — those
    # belong to _SERVER_DISCONNECT_PATTERNS, whose classification step runs later and routes large sessions
    # to context-overflow compression. A connection that was never established cannot be a server-side
    # overflow rejection, so these are safe to classify as plain retryable transport.
    "connection refused",
    "connect call failed",
    "clientconnectorerror",
)


def _export_port_health_grace_timeout(config: dict[str, Any]) -> None:
    """Export the daemon health grace timeout BEFORE ``daemon_embed_manager`` is
    imported. Only when configured; ``setdefault`` so an explicit env override wins."""
    raw = config.get("port_health_grace_timeout")
    if raw is None or raw == "":
        return
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return logger.warning("Invalid Hindsight port_health_grace_timeout %r; ignoring.", raw)
    if seconds < 0:
        return logger.warning("Negative Hindsight port_health_grace_timeout %r; ignoring.", raw)
    os.environ.setdefault(_PORT_HEALTH_GRACE_ENV, repr(seconds))


@dataclass(frozen=True)
class LocalRuntimeStatus:
    """Whether local_embedded can run in this process, and why not when it cannot."""

    available: bool
    reason: str | None = None


def _check_local_runtime() -> LocalRuntimeStatus:
    """Whether what local_embedded needs IN THIS PROCESS imports cleanly: an HTTP client and
    the daemon manager. Nothing else belongs here.

    The server itself (``hindsight-api``, its embedding/reranking stack, pg0) runs as a separate
    process that ``hindsight_embed`` starts — from an installed ``hindsight-api`` binary, else a
    ``uvx hindsight-api`` fallback in its own environment. So we no longer probe for the
    top-level ``hindsight`` module or ``sentence_transformers``: requiring those in-process is
    what forced ``hindsight-all`` (the whole hindsight-api-slim tree) into Hermes' single pinned
    venv, where it cannot resolve — api-slim needs protobuf>=7.35.1 against mem0ai's and modal's
    protobuf<7.0, and otel-semconv>=0.65b0 against mistralai's <0.61. Both packages probed here
    are declared in this plugin's pyproject and conflict with nothing.
    """
    try:
        for module in ("hindsight_client", "hindsight_embed.daemon_embed_manager"):
            importlib.import_module(module)
        return LocalRuntimeStatus(available=True)
    except Exception as exc:
        return LocalRuntimeStatus(available=False, reason=str(exc))


def _local_runtime_hint(reason: str | None) -> str:
    """Guidance when what local_embedded needs in-process is missing.

    Both packages are declared in this plugin's ``pyproject.toml``, so a miss means the
    environment was rebuilt without them (a pm generation that dropped the plugin member, a
    stripped venv), not that the user has to install a server by hand. ``hermes pm repair`` is the
    fix; Hermes' own missing-dependency warning names the same command. NousResearch/hermes-agent#7718, #123784.
    """
    text = (reason or "").lower()
    if "no module named" in text and any(m in text for m in ("hindsight_client", "hindsight_embed")):
        return (
            " The plugin's own packages (hindsight-client, hindsight-embed) are missing from "
            "this environment: run 'hermes pm repair' and restart Hermes to rebuild them. The Hindsight server itself is NOT needed here — it runs as a "
            "separate process."
        )
    return ""


# Interpreter-selection variables of this process: meaningful only for the interpreter that set
# them. hindsight-embed drops them from the daemon child itself since the release after 0.10.2;
# on 0.10.1/0.10.2 we have to keep them away from it ourselves (see _start_daemon_in_clean_child).
_PARENT_INTERPRETER_ENV = frozenset({"PYTHONPATH", "PYTHONHOME", "PYTHONSAFEPATH", "VIRTUAL_ENV"})

# Ask the installed hindsight-embed to start the daemon, reading the config off stdin so an LLM
# API key never appears in the process list. The helper starts with our interpreter's env so it can
# import hindsight_embed (on package-manager and store-Python installs PYTHONPATH is the only way the
# plugin's packages are found, #5006), then drops the interpreter-selection variables before the
# manager copies os.environ into the daemon child.
_DAEMON_START_SNIPPET = (
    "import json, os, sys\n"
    "from hindsight_embed import get_embed_manager\n"
    "for key in sys.argv[2:]:\n"
    "    os.environ.pop(key, None)\n"
    "sys.exit(0 if get_embed_manager().ensure_running(json.load(sys.stdin), sys.argv[1]) else 1)\n"
)

# Generous: the first start on a machine with no hindsight-api binary downloads the server through
# uvx before the manager's own 180s health deadline even begins.
_DAEMON_START_TIMEOUT = 900


def _embed_scrubs_parent_env() -> bool:
    """Whether the installed hindsight-embed keeps our PYTHONPATH out of the daemon child itself.

    Unreadable for any reason reads as "no", so the safe path (our own clean child) is the default.
    """
    try:
        from hindsight_embed import daemon_embed_manager

        return hasattr(daemon_embed_manager, "_strip_parent_interpreter_env")
    except Exception:
        return False


def _managed_uvx_dir(path: str) -> str | None:
    """Directory of the ``uvx`` Hermes installed for itself, when *path* has none.

    The daemon manager falls back to ``uvx hindsight-api`` when no server is installed, and a
    package-manager Hermes keeps its uvx under ``~/.hermes/tools/uv-*/``, which is not always on
    PATH (#5192). Only the helper's env gets it; the parent's PATH is left alone."""
    if shutil.which("uvx", path=path):
        return None
    # The Docker image keeps its uv under the install root instead (/opt/hermes/tools, next to the
    # /opt/hermes/.venv this interpreter runs from) while HOME is /opt/data (#5580). Hermes' own
    # pm.install.uv_launcher would name it directly, but the plugin must not import pm.
    for tools in (Path.home() / ".hermes" / "tools", Path(sys.prefix).parent / "tools"):
        for candidate in sorted(tools.glob("uv-*"), reverse=True):
            if shutil.which("uvx", path=str(candidate)):
                return str(candidate)
    return None


def _start_daemon_in_clean_child(config: dict[str, str], profile: str) -> bool:
    """Start the daemon from a short-lived child that never had our interpreter's PYTHONPATH.

    Workaround for hindsight-embed <= 0.10.2, which copies ``os.environ`` into the daemon process.
    Hermes' package-manager install exports ``PYTHONPATH=<repo>:<its 3.14 generation>``
    (pm/environments.py), and the daemon usually runs through ``uvx hindsight-api`` on whatever
    Python uv picks. When those minor versions differ the server imports Hermes' pydantic and dies
    on ``ModuleNotFoundError: No module named 'pydantic_core._pydantic_core'``; when they happen to
    match it works, which is why this fails on some machines and not others.

    Deliberately NOT done by scrubbing ``os.environ`` around ``ensure_running``: that hole would be
    process-wide for the whole spawn *and* health wait — minutes while uvx downloads the server on
    a first run — and Hermes' own children rely on that PYTHONPATH. A child process confines it.

    The child used to be started with those variables already removed, which also hid
    ``hindsight_embed`` from the helper itself wherever PYTHONPATH is how the plugin's packages are
    found (#5006); the helper now drops them only after its imports.
    """
    env = dict(os.environ)
    if uvx_dir := _managed_uvx_dir(env.get("PATH", "")):
        env["PATH"] = os.pathsep.join(part for part in (uvx_dir, env.get("PATH", "")) if part)
    try:
        result = subprocess.run(
            [sys.executable, "-c", _DAEMON_START_SNIPPET, profile, *sorted(_PARENT_INTERPRETER_ENV)],
            input=json.dumps(config),
            env=env,
            capture_output=True,
            text=True,
            timeout=_DAEMON_START_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not start the Hindsight daemon helper for profile %r: %s", profile, exc)
        return False
    if result.returncode != 0:
        logger.warning(
            "Hindsight daemon helper failed for profile %r: %s",
            profile,
            (result.stderr or result.stdout or "").strip()[-500:],
        )
    return result.returncode == 0


def _installed_api_binary_exists() -> bool:
    """Whether a ``hindsight-api`` entry point is installed in this environment, i.e. the daemon
    starts from disk instead of being fetched.

    False means the daemon manager falls back to ``uvx hindsight-api@<version>``, which downloads
    the server before it can boot — the case worth warning the user about. Checks the same
    scripts directory the manager prefers (``_find_api_command`` reads the sysconfig scripts path),
    plus the interpreter's own directory for layouts where they differ. A ``pip install --target``
    bundle is not covered, so such a user may see the notice and then no download; that way round
    is harmless, while missing the notice is the stall this exists to explain.
    """
    candidates = {sysconfig.get_path("scripts"), str(Path(sys.executable).parent)}
    return any(shutil.which("hindsight-api", path=path) for path in candidates if path)


def _pg0_instance(url: str) -> str | None:
    """The instance a ``pg0://[user[:password]@]instance[:port][?settings]`` URL names, else None. The URL may carry
    a port, credentials or settings for the profile's own instance, which a pin would drop."""
    if not url.startswith("pg0://"):
        return None
    return url.removeprefix("pg0://").rsplit("@", 1)[-1].partition("?")[0].partition(":")[0]


def _database_pin(manager: Any, profile: str) -> str | None:
    """The profile's own pg0 URL when an inherited database URL would move *profile* off it, else None.

    The hindsight-embed releases this plugin allowed before (< 1) ignored ``HINDSIGHT_API_DATABASE_URL``
    and always used the profile's own pg0. Since 1.2.0 the daemon connects to that URL, so an update alone
    would hide every stored memory and send new ones to another database. A profile whose pg0 exists keeps
    it, unless ``HINDSIGHT_EMBED_API_DATABASE_URL`` was chosen in the profile env or the environment."""
    on_disk = _load_simple_env(_embedded_profile_env_path({"profile": profile}))
    if on_disk.get(_EMBED_DATABASE_URL) or os.environ.get(_EMBED_DATABASE_URL):
        return None  # chosen on purpose
    url = on_disk.get(_API_DATABASE_URL) or os.environ.get(_API_DATABASE_URL)
    if not url:
        return None
    own = manager.get_database_url(profile)
    if (
        _pg0_instance(url) == _pg0_instance(own)
        or not (Path.home() / ".pg0" / "instances" / own.removeprefix("pg0://")).is_dir()
    ):
        return None
    return own


_PINNED_PROFILES: set[str] = set()


def _pin_profile_database(manager: Any, config: dict[str, str], profile: str) -> dict[str, str]:
    """*config* with the profile's own database added when an inherited URL would move it (see _database_pin).

    The pin travels in the config handed to ``ensure_running``, never in a file: hindsight-embed 1.3.1 merges
    that config over the profile env and reads ``HINDSIGHT_EMBED_API_DATABASE_URL`` from it first when it
    launches a daemon (``resolve_database_url``), and its profile registration keeps only ``HINDSIGHT_API_*``
    keys. So the pin applies exactly at the manager's own launch decision, whether a daemon was running or
    not, and the profile env stays the user's. A daemon started outside Hermes (the ``hindsight-embed`` CLI)
    gets no pin; the warning says how to make it permanent."""
    own = _database_pin(manager, profile)
    if own is None:
        # Hand a choice saved in the profile env over too, in case an editor puts a BOM back after
        # _strip_profile_bom: it hides the first key from hindsight-embed, whose daemon would then follow an
        # inherited URL.
        chosen = _load_simple_env(_embedded_profile_env_path({"profile": profile})).get(_EMBED_DATABASE_URL)
        return {**config, _EMBED_DATABASE_URL: chosen} if chosen else config
    if profile not in _PINNED_PROFILES:
        _PINNED_PROFILES.add(profile)
        # Never log the URL itself: it can hold a password.
        logger.warning(
            "%s is set, but profile %r already has its own database; a daemon Hermes starts for it uses that one. "
            "A daemon started outside Hermes, including one already running, uses the other database: add %s=%s "
            "to %s to keep it everywhere, or set it to the other database's URL to move.",
            _API_DATABASE_URL,
            profile,
            _EMBED_DATABASE_URL,
            own,
            _embedded_profile_env_path({"profile": profile}),
        )
    return {**config, _EMBED_DATABASE_URL: own}


def _replace_profile_bytes(target: Path, content: bytes, mode: int = 0o600, *, expected: bytes | None) -> bool:
    """Publish a complete file only if the snapshot still matches. None means the file was missing."""
    with contextlib.ExitStack() as cleanup:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            cleanup.callback(Path(tmp.name).unlink, missing_ok=True)
            tmp.write(content)
            tmp.flush()
            os.chmod(tmp.name, mode)
            os.fsync(tmp.fileno())
        if expected is None:
            # A hard link publishes the staged file without replacing a newly created target.
            try:
                os.link(tmp.name, target)
            except FileExistsError:
                return False
            return True
        # Editors take no lock, so the window between the last check and the write cannot be closed.
        if target.read_bytes() != expected:
            return False
        os.replace(tmp.name, target)
        return True


class _IncompleteProfileWrite(OSError):
    """An in-place write failed and rollback could not verify the original contents."""


def _rollback_profile_write(target: Path, previous: bytes) -> None:
    """Try to restore the saved bytes even if the damaged file can no longer be read."""
    with contextlib.suppress(OSError):
        if target.write_bytes(previous) == len(previous):
            return
    # Both opens can fail on a read-only file without changing a single byte.
    with contextlib.suppress(OSError):
        if target.read_bytes() == previous:
            return
    logger.error("Hindsight profile file %s may be incomplete after a failed rollback. Check the file.", target)
    raise _IncompleteProfileWrite(target)


def _write_link_target(target: Path, content: bytes, *, expected: bytes | None) -> bool:
    """Preserve mode even on an in-place write. Return False if the source changed before publication."""
    if expected is None:
        return _replace_profile_bytes(target, content, expected=None)
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        return False
    try:
        return _replace_profile_bytes(target, content, mode, expected=expected)
    except OSError:
        previous = target.read_bytes()
        if previous != expected:
            return False
        try:
            if target.write_bytes(content) != len(content):
                raise OSError("Incomplete profile write")
            return True
        except OSError:
            _rollback_profile_write(target, previous)
            raise


@dataclass
class _ProfileLink:
    """Track the last known target contents across retries of the profile swap."""

    text: str
    target: Path
    expected: bytes | None = None
    save_settings: bool = True

    def publish(self, path: Path, content: bytes) -> None:
        """Once an editor changes the target, restore only the link on this and later attempts."""
        if not self.save_settings:
            return
        try:
            if _write_link_target(self.target, content, expected=self.expected):
                self.expected = content
                return
            self.save_settings = False
            logger.warning(
                "Hindsight profile %s: registered settings were not saved to %s because the file changed",
                path,
                self.target,
            )
        except _IncompleteProfileWrite:
            pass  # Rollback already reported the damaged file.
        except OSError:
            logger.warning("Hindsight profile %s: registered settings were not saved to %s", path, self.target)


def _restore_profile_link(path: Path, link: _ProfileLink, content: bytes, registered: bytes) -> bool:
    """Publish the target before swapping the link back. Return False to recompute after an editor save."""
    try:
        with contextlib.ExitStack() as cleanup:
            pending_link = path.with_name(f".{uuid.uuid4().hex}.tmp")
            pending_link.symlink_to(link.text)
            cleanup.callback(pending_link.unlink, missing_ok=True)
            if path.read_bytes() != registered:
                return False
            link.publish(path, content)
            for attempt in range(4):
                if path.read_bytes() != registered:
                    return False
                try:
                    os.replace(pending_link, path)
                    break
                except PermissionError:
                    if attempt == 3:
                        raise
                    time.sleep(0.05)  # Windows can refuse the swap while another process has the file open.
    except OSError:
        logger.warning(
            "Hindsight profile %s is a plain file. The link was not restored (%s) and later edits to the target "
            "no longer reach the profile.",
            path,
            link.text,
        )
    return True


@dataclass(frozen=True)
class _QuotedValue:
    """A saved value whose quotes embed's renderer would lose."""

    raw: str
    decoded: str


def _restore_profile_quotes(content: bytes, quoted: dict[str, _QuotedValue]) -> bytes:
    """Undo only a lossy decode by embed's renderer, keeping its template and intentional edits."""
    lines = content.decode("utf-8").splitlines(keepends=True)
    for found in _env_assignments(lines):
        saved = quoted.get(found.key)
        if saved is not None and found.value == saved.decoded:
            lines[found.index] = lines[found.index].replace("=" + found.value, "=" + saved.raw, 1)
    return "".join(lines).encode("utf-8")


def _strip_profile_bom(profile: str) -> None:
    """Remove a UTF-8 BOM from the profile env. hindsight-embed reads the file as plain UTF-8, so the BOM would
    become part of the first key, and a database chosen there would be ignored by the daemon but not by Hermes."""
    path = _embedded_profile_env_path({"profile": profile})
    for _ in range(3):
        try:
            content = path.read_bytes()
        except FileNotFoundError:
            return
        if not content.startswith(BOM_UTF8):
            return
        if _write_link_target(path.resolve(), content.removeprefix(BOM_UTF8), expected=content):
            return
    raise OSError(f"Hindsight profile env {path} kept changing during BOM removal")


@contextlib.contextmanager
def _preserve_profile_env(profile: str) -> Iterator[None]:
    """Protect links and quoted values across hindsight-embed 1.3.1 registration, including daemon reuse.

    Registration there replaces a linked profile env with a plain file and writes decoded values without their
    quotes. Remove this workaround once the dependency floor reaches a release that does neither."""
    path = _embedded_profile_env_path({"profile": profile})
    target = path
    link = None
    before = b""
    try:
        if path.is_symlink():
            found = os.readlink(path)
            target = (path.parent / found).resolve()
            if target.is_symlink():  # a loop: Python 3.13 and later return it instead of raising
                raise OSError("symlink loop")
            link = _ProfileLink(found, target)
        with contextlib.suppress(FileNotFoundError):
            before = path.read_bytes()
            if link is not None:
                link.expected = before
    except (OSError, RuntimeError):  # RuntimeError: a loop on Python before 3.13
        if link is not None:
            link.save_settings = False
        logger.warning("Could not inspect Hindsight profile env %s", path)

    quoted: dict[str, _QuotedValue] = {}
    for key, raw in _parse_simple_env(before.decode("utf-8", errors="replace"), unquote=False).items():
        decoded = _unquote_env_value(raw)
        if raw != decoded and _unquote_env_value(decoded.strip()) != decoded:
            quoted[key] = _QuotedValue(raw, decoded)
    try:
        yield
    finally:
        try:
            if (link is not None or quoted) and not path.is_symlink():
                for _ in range(3):
                    registered = path.read_bytes()
                    content = _restore_profile_quotes(registered, quoted) if quoted else registered
                    if link is not None:
                        if _restore_profile_link(path, link, content, registered):
                            break
                    elif content == registered or _replace_profile_bytes(path, content, expected=registered):
                        break
                else:
                    logger.warning("Hindsight profile env %s kept changing during restoration", path)
        except (OSError, UnicodeError):
            logger.warning("Could not restore Hindsight profile env %s (target %s)", path, target)


def _start_daemon(config: dict[str, str], profile: str) -> str:
    """Start (or reuse) the out-of-process daemon for *profile* and return its base URL.

    This is what ``hindsight.HindsightEmbedded`` does internally — it is a composition of
    ``hindsight_client.Hindsight`` + ``hindsight_embed.get_embed_manager()`` and nothing more
    (see hindsight-all/hindsight/embedded.py). Calling the manager directly keeps the identical
    daemon, profile, profile ``.env`` and pg0 database while dropping the ``hindsight-all``
    dependency that cannot be installed alongside Hermes.

    *config* is an environment mapping, not a structured record — it is handed straight to the
    daemon manager as the subprocess's env, so a dict of ``HINDSIGHT_*`` names is the interface.
    It carries only explicitly-set keys: an omitted key is resolved by the
    daemon from the profile's ``.env``, then the parent environment, then its own default, and
    sending a placeholder instead would overwrite the profile's real value (#3253).
    """
    from hindsight_embed import get_embed_manager

    manager = get_embed_manager()
    try:
        _strip_profile_bom(profile)
        config = _pin_profile_database(manager, config, profile)
    except OSError:
        # A running daemon can be reused if the BOM could not be removed but the file is readable.
        # In hindsight-embed 1.3.1 is_running calls get_url, which reads the same file and can raise.
        # Never launch a daemon when the database choice is uncertain.
        if manager.is_running(profile):
            return manager.get_url(profile)
        raise
    with _preserve_profile_env(profile):
        if _embed_scrubs_parent_env():
            started = manager.ensure_running(config, profile)
        else:
            started = manager.is_running(profile) or _start_daemon_in_clean_child(config, profile)
    if not started:
        raise RuntimeError(f"Failed to start the Hindsight daemon for profile {profile!r}")
    return manager.get_url(profile)


def _stop_daemon(profile: str) -> bool:
    """Stop the daemon for *profile* (used when the profile env drifted and must be re-read).
    The database lives outside the process, so a stop loses no data."""
    try:
        from hindsight_embed import get_embed_manager

        return bool(get_embed_manager().stop(profile))
    except Exception as exc:
        logger.warning("Could not stop the Hindsight daemon for profile %r: %s", profile, exc)
        return False


def _daemon_is_running(profile: str) -> bool:
    """Whether the daemon for *profile* is up (used for status reporting, never to gate a call:
    the retry path in ``_run_hindsight_operation`` recreates the client, which restarts it)."""
    try:
        from hindsight_embed import get_embed_manager

        return bool(get_embed_manager().is_running(profile))
    except Exception:
        return False


def _load_simple_env(path, *, unquote: bool = True) -> dict[str, str]:
    """Parse a KEY=VALUE env file the way the daemon does (``hindsight_embed.profile_manager.parse_env_file``):
    comments and blank lines skipped, ``export KEY=value`` accepted, one pair of matching surrounding quotes
    dropped, the last assignment of a key kept. utf-8-sig: also used on the Hermes .env during post_setup,
    where a Notepad BOM would stick to the first key. ``unquote=False`` keeps each value as written, quotes
    included, for a rewrite that must hand the daemon the same text it would have read."""
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except FileNotFoundError:  # not exists(): that also calls a file in an inaccessible folder missing
        return {}
    return _parse_simple_env(text, unquote=unquote)


def _parse_simple_env(text: str, *, unquote: bool) -> dict[str, str]:
    """Read the last assignment of each key from one snapshot."""
    env: dict[str, str] = {}
    for found in _env_assignments(text.splitlines()):
        value = found.value.strip()
        env[found.key] = _unquote_env_value(value) if unquote else value
    return env


@dataclass(frozen=True)
class _EnvAssignment:
    """One env line. The value is the literal text after '=' so quoted whitespace can be recovered."""

    index: int
    key: str
    value: str


def _env_assignments(lines: list[str]) -> Iterator[_EnvAssignment]:
    for index, raw in enumerate(lines):
        line = raw.rstrip("\r\n").lstrip()
        if line.startswith("export "):
            line = line[len("export ") :]
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        yield _EnvAssignment(index, key.strip(), value)


def _unquote_env_value(value: str) -> str:
    """Drop one pair of matching surrounding quotes, as ``parse_env_file`` does."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _embedded_profile_env_path(config: dict[str, Any]) -> Path:
    profile = str(config.get("profile", "hermes") or "hermes")
    return Path.home() / ".hindsight" / "profiles" / f"{profile}.env"


def _on_disk_llm_api_key(config: dict[str, Any]) -> str:
    """The key currently persisted in the profile env file ("" when absent)."""
    with contextlib.suppress(Exception):
        return _load_simple_env(_embedded_profile_env_path(config)).get("HINDSIGHT_API_LLM_API_KEY", "") or ""
    return ""


def _embedded_llm_api_key(config: dict[str, Any]) -> str:
    """Resolve the LLM API key: explicit config first, then the profile secret
    scope, then the on-disk profile env as a last resort.

    The disk fallback is the durability core: the background daemon-start
    worker usually runs with no secret scope, and without it the client would
    be built keyless — its ``ensure_running(config)`` merge would then
    overwrite the file's good key with emptiness inside the upstream manager
    (``_register_profile`` → ``create_profile`` rewrite). Falling back to the
    persisted key keeps the in-process client, the file compare, and the
    daemon subprocess all keyed from the same surviving copy.
    """
    if config.get("llmApiKey") or config.get("llm_api_key"):
        return config.get("llmApiKey") or config.get("llm_api_key")
    # NOTE: the vault item is named HINDSIGHT_API_LLM_API_KEY (matching the
    # daemon's env var), not HINDSIGHT_LLM_API_KEY (the setup-wizard name).
    # Accept both so vault-fed scopes resolve regardless of which name the
    # secret source carries.
    try:
        scoped = get_secret("HINDSIGHT_API_LLM_API_KEY", "") or get_secret("HINDSIGHT_LLM_API_KEY", "")
    except UnscopedSecretError:
        # Multiplexed gateway with no profile scope on this thread: never let
        # a missing scope read os.environ (another profile's key may live
        # there). Fall through to the on-disk copy below.
        scoped = ""
    if scoped:
        return scoped
    return _on_disk_llm_api_key(config)


def _may_rewrite_profile_env(config: dict[str, Any]) -> bool:
    """Whether rewriting the profile env file is safe right now.

    False exactly when the build has no key (no scope, no config key) but the
    file holds one: a rewrite would clobber live credentials with emptiness.
    All other mismatches (model/provider/base-url/idle-timeout drift, missing
    file, key rotation to a new non-empty value) remain writable.
    """
    if _build_embedded_profile_env(config).get("HINDSIGHT_API_LLM_API_KEY"):
        return True
    return not _on_disk_llm_api_key(config)


# Every key _build_embedded_profile_env can write. The profile env also holds keys this plugin does
# not own — HINDSIGHT_API_PORT that hindsight-embed adds when the daemon starts, and anything an
# operator sets by hand (a tenant extension and its key, a log format) — so drift is judged, and a
# rewrite done, on these keys alone. A full-file compare used to read the daemon's own port as a
# config change and restart the daemon on every new Hermes process (#5222); the rewrite truncated
# the file and dropped every key outside this set (#5252).
_PLUGIN_PROFILE_ENV_KEYS = frozenset(
    {
        "HINDSIGHT_API_LLM_PROVIDER",
        "HINDSIGHT_API_LLM_API_KEY",
        "HINDSIGHT_API_LLM_MODEL",
        "HINDSIGHT_API_LOG_LEVEL",
        "HINDSIGHT_API_LLM_BASE_URL",
        "HINDSIGHT_EMBED_DAEMON_IDLE_TIMEOUT",
    }
)


def _profile_env_drifted(config: dict[str, Any]) -> bool:
    """Whether the plugin-owned keys in the profile env differ from what *config* builds.
    A key the build no longer sets (a removed base URL) still counts as drift."""
    on_disk = _load_simple_env(_embedded_profile_env_path(config))
    owned = {key: value for key, value in on_disk.items() if key in _PLUGIN_PROFILE_ENV_KEYS}
    return owned != _build_embedded_profile_env(config)


def _build_embedded_profile_env(config: dict[str, Any], *, llm_api_key: str | None = None) -> dict[str, str]:
    """Build the profile-scoped env that standalone hindsight-embed consumes."""
    if llm_api_key is None:
        llm_api_key = _embedded_llm_api_key(config)
    env_values = {
        "HINDSIGHT_API_LLM_PROVIDER": str(_daemon_llm_provider(config.get("llm_provider", ""))),
        # A keyless local OpenAI-style server still runs as "openai", which the server refuses without a key (#5603).
        "HINDSIGHT_API_LLM_API_KEY": str(
            llm_api_key or ("not-needed" if config.get("llm_provider") == "openai_compatible" else "")
        ),
        "HINDSIGHT_API_LLM_MODEL": str(config.get("llm_model", "")),
        "HINDSIGHT_API_LOG_LEVEL": "info",
    }
    # Base URL is per-profile like the key beside it (the scoped key must not go to the default's host);
    # on the scopeless daemon worker a miss is a miss, never os.environ (same rule as the key above).
    base_url = config.get("llm_base_url")
    if not base_url:
        try:
            base_url = get_secret("HINDSIGHT_API_LLM_BASE_URL", "") or ""
        except UnscopedSecretError:
            base_url = ""
    if base_url:
        env_values["HINDSIGHT_API_LLM_BASE_URL"] = str(base_url)
    if (idle_timeout := config.get("idle_timeout")) is None:
        idle_timeout = os.environ.get("HINDSIGHT_IDLE_TIMEOUT")
    if idle_timeout is not None and idle_timeout != "":
        env_values["HINDSIGHT_EMBED_DAEMON_IDLE_TIMEOUT"] = str(_parse_int_setting(idle_timeout, _DEFAULT_IDLE_TIMEOUT))
    return env_values


def _secure_write_profile_env(profile_env: Path, content: str) -> None:
    """Create/overwrite *profile_env* owner-only (0600); a pre-existing file is
    tightened BEFORE the plaintext LLM API key is written."""
    if profile_env.exists():
        with contextlib.suppress(OSError):
            os.chmod(profile_env, 0o600)
    fd = os.open(str(profile_env), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)


def _validate_profile_env_permissions(profile_env: Path) -> None:
    """Post-write check: owner-only on POSIX (Windows ACLs aren't mode bits; skipped)."""
    if os.name != "posix":
        return
    if stat.S_IMODE(profile_env.stat().st_mode) != 0o600:
        with contextlib.suppress(OSError):
            os.chmod(profile_env, 0o600)
        if stat.S_IMODE(profile_env.stat().st_mode) != 0o600:
            raise PermissionError(f"Embedded Hindsight profile environment is not owner-only: {profile_env}")


def _materialize_embedded_profile_env(config: dict[str, Any], *, llm_api_key: str | None = None) -> Path:
    """Write the profile env file; never leave a plaintext key in a file whose
    permissions could not be verified."""
    profile_env = _embedded_profile_env_path(config)
    profile_env.parent.mkdir(parents=True, exist_ok=True)
    env_values = _build_embedded_profile_env(config, llm_api_key=llm_api_key)
    # Keep values as written where they stay the same: the keys this plugin does not own (see
    # _PLUGIN_PROFILE_ENV_KEYS), and owned keys whose value did not change (a saved LLM key the build fell back
    # to). The daemon unquotes on read, so writing the decoded value would strip one more layer of quotes from
    # a value that itself starts and ends with one, on every rewrite.
    # One read: a second one could see an editor's save, which would then make a configured value look unchanged
    # and be replaced by the saved one.
    for key, value in _load_simple_env(profile_env, unquote=False).items():
        if key not in _PLUGIN_PROFILE_ENV_KEYS:
            env_values.setdefault(key, value)
        elif env_values.get(key) == _unquote_env_value(value):
            env_values[key] = value
    content = "".join(f"{key}={value}\n" for key, value in env_values.items())
    try:
        _secure_write_profile_env(profile_env, content)
        _validate_profile_env_permissions(profile_env)
    except BaseException:
        with contextlib.suppress(OSError):
            profile_env.unlink()
        raise
    return profile_env
