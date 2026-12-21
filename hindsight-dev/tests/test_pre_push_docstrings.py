"""The pre-push hook must run the engine's diff-scoped docstring coverage check.

CodeRabbit's "Docstring Coverage" pre-merge check flagged lusoris/hindsight PRs 13
(25%) and 14 (0%) after they were pushed. `.githooks/pre-push` hands git's pushed ref
lines to `praetorctl docstrings check --pre-push` (Praetor engine, tekmora/praetor),
so the same push is refused locally. The stub tests pin the wiring on any machine;
the planted case runs the real checker where praetorctl is installed.
"""

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

SOURCE_ROOT = Path(__file__).resolve().parents[2]
# Points at another hooks directory for the negative control (main without the hook).
HOOKS_DIR = Path(os.environ.get("PRE_PUSH_HOOKS_DIR", str(SOURCE_ROOT / ".githooks")))

UNDOCUMENTED = "def planted(value):\n    if value:\n        return 1\n    return 2\n"
DOCUMENTED = 'def planted(value):\n    """Return 1 for a truthy value, else 2."""\n    if value:\n        return 1\n    return 2\n'


@dataclass
class PushFixture:
    """A clone whose origin is a local bare repository, with the hook under test."""

    work: Path
    env: dict[str, str]


def _git(cwd: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    """Run git in cwd and fail the test on a non-zero exit."""
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True, timeout=30)


def _make_fixture(tmp_path: Path) -> PushFixture:
    """Create a bare origin with one commit on main and a clone using the hooks under test."""
    # An inherited PRAETORCTL would replace the binary each test chooses.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_") and key != "PRAETORCTL"}
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["HOME"] = str(tmp_path)
    origin = tmp_path / "origin.git"
    _git(tmp_path, env, "init", "--bare", "--initial-branch=main", str(origin))
    seed = tmp_path / "seed"
    _git(tmp_path, env, "clone", "-q", str(origin), str(seed))
    _git(seed, env, "config", "user.name", "Hook Test")
    _git(seed, env, "config", "user.email", "hook-test@example.invalid")
    (seed / "README.md").write_text("fixture\n", encoding="utf-8")
    _git(seed, env, "add", "README.md")
    _git(seed, env, "commit", "-q", "-m", "seed")
    _git(seed, env, "push", "-q", "origin", "main")
    work = tmp_path / "work"
    _git(tmp_path, env, "clone", "-q", str(origin), str(work))
    _git(work, env, "config", "user.name", "Hook Test")
    _git(work, env, "config", "user.email", "hook-test@example.invalid")
    _git(work, env, "config", "core.hooksPath", str(HOOKS_DIR))
    _git(work, env, "switch", "-q", "-c", "feature")
    return PushFixture(work=work, env=env)


def _commit(fixture: PushFixture, source: str) -> None:
    """Commit source as planted.py on the current branch."""
    (fixture.work / "planted.py").write_text(source, encoding="utf-8")
    _git(fixture.work, fixture.env, "add", "planted.py")
    _git(fixture.work, fixture.env, "commit", "-q", "-m", "plant")


def _push(fixture: PushFixture, remote: str = "origin") -> subprocess.CompletedProcess[str]:
    """Push the feature branch to remote, letting the pre-push hook decide."""
    return subprocess.run(
        ["git", "push", remote, "feature"],
        cwd=fixture.work,
        env=fixture.env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _write_stub(tmp_path: Path, exit_code: int) -> Path:
    """Write a praetorctl stand-in that records its arguments and stdin, then exits."""
    stub = tmp_path / "praetorctl-stub"
    stub.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > "{tmp_path}/argv"\ncat > "{tmp_path}/stdin"\nexit {exit_code}\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return stub


def test_hook_hands_pushed_refs_to_the_engine_check_and_refuses_on_failure(tmp_path: Path) -> None:
    """A failing check refuses the push, after the hook passed git's ref lines and the repo root."""
    fixture = _make_fixture(tmp_path)
    _commit(fixture, UNDOCUMENTED)
    fixture.env["PRAETORCTL"] = str(_write_stub(tmp_path, exit_code=1))

    push = _push(fixture)

    assert push.returncode != 0, push.stdout + push.stderr
    argv = (tmp_path / "argv").read_text(encoding="utf-8").splitlines()
    assert argv == ["docstrings", "check", "--pre-push", f"--path={fixture.work}"]
    head = _git(fixture.work, fixture.env, "rev-parse", "HEAD").stdout.strip()
    stdin = (tmp_path / "stdin").read_text(encoding="utf-8")
    assert f"refs/heads/feature {head} refs/heads/feature " in stdin
    remote = _git(fixture.work, fixture.env, "ls-remote", "origin", "refs/heads/feature").stdout
    assert remote == ""


def test_hook_lets_the_push_through_when_the_check_passes(tmp_path: Path) -> None:
    """A passing check lets the push reach origin."""
    fixture = _make_fixture(tmp_path)
    _commit(fixture, DOCUMENTED)
    fixture.env["PRAETORCTL"] = str(_write_stub(tmp_path, exit_code=0))

    push = _push(fixture)

    assert push.returncode == 0, push.stdout + push.stderr
    # The push passed because the checker ran and passed, not because the hook skipped it.
    argv = (tmp_path / "argv").read_text(encoding="utf-8").splitlines()
    assert argv == ["docstrings", "check", "--pre-push", f"--path={fixture.work}"]
    head = _git(fixture.work, fixture.env, "rev-parse", "HEAD").stdout.strip()
    assert f"refs/heads/feature {head} refs/heads/feature " in (tmp_path / "stdin").read_text(encoding="utf-8")
    assert "pre-push:" not in push.stderr


def test_hook_names_origin_as_the_base_for_a_push_to_another_remote(tmp_path: Path) -> None:
    """A push to another remote is still checked, and the hook says origin supplies the base."""
    fixture = _make_fixture(tmp_path)
    _commit(fixture, DOCUMENTED)
    origin_url = _git(fixture.work, fixture.env, "remote", "get-url", "origin").stdout.strip()
    _git(fixture.work, fixture.env, "remote", "add", "fork", origin_url)
    fixture.env["PRAETORCTL"] = str(_write_stub(tmp_path, exit_code=1))

    push = _push(fixture, remote="fork")

    assert push.returncode != 0, push.stdout + push.stderr
    assert "to 'fork' is judged against origin's default branch" in push.stderr
    assert (tmp_path / "argv").read_text(encoding="utf-8").splitlines()[:3] == ["docstrings", "check", "--pre-push"]


def test_hook_refuses_by_name_when_praetorctl_is_missing(tmp_path: Path) -> None:
    """A missing checker refuses the push and names the binary, never skipping the check."""
    fixture = _make_fixture(tmp_path)
    _commit(fixture, DOCUMENTED)
    fixture.env["PRAETORCTL"] = str(tmp_path / "no-such-praetorctl")

    push = _push(fixture)

    assert push.returncode != 0, push.stdout + push.stderr
    assert "no-such-praetorctl" in push.stderr
    assert "refusing the push" in push.stderr


@pytest.mark.skipif(
    shutil.which("praetorctl") is None, reason="praetorctl not installed: planted case needs the real engine checker"
)
def test_planted_undocumented_function_is_refused_by_the_real_checker(tmp_path: Path) -> None:
    """The engine refuses an undocumented function and accepts it once documented."""
    fixture = _make_fixture(tmp_path)
    _commit(fixture, UNDOCUMENTED)

    push = _push(fixture)

    assert push.returncode != 0, push.stdout + push.stderr
    assert "planted.py:1 planted" in push.stdout + push.stderr

    _commit(fixture, DOCUMENTED)
    assert _push(fixture).returncode == 0
