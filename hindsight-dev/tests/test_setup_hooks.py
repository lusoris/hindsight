"""Hook setup must survive the removal of a linked worktree, and the pre-push hook must check docstrings."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SOURCE_ROOT = Path(__file__).resolve().parents[2]
HOOK_MESSAGE = "setup-hooks regression hook"
UNDOCUMENTED = "def _helper(value):\n    return value or None\n"
DOCUMENTED = 'def _helper(value):\n    """Return value, or None when it is empty."""\n    return value or None\n'


def _git(cwd: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )


def _setup(checkout: Path, cwd: Path, env: dict[str, str]) -> None:
    subprocess.run(
        ["bash", str(checkout / "scripts/setup-hooks.sh")],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )


def _assert_hook_blocks_commit(root: Path, env: dict[str, str]) -> None:
    before = _git(root, env, "rev-parse", "HEAD").stdout.strip()
    commit = subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "Must be refused by hook"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert commit.returncode != 0, commit.stdout + commit.stderr
    assert HOOK_MESSAGE in commit.stderr, commit.stdout + commit.stderr
    assert _git(root, env, "rev-parse", "HEAD").stdout.strip() == before


def _make_hook_repository(root: Path, linked: Path) -> dict[str, str]:
    # Keep inherited Git settings and user/system configuration outside the fixture.
    fixture_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    fixture_env["GIT_CONFIG_GLOBAL"] = os.devnull
    fixture_env["GIT_CONFIG_NOSYSTEM"] = "1"
    fixture_env["HOME"] = str(root.parent)
    root.mkdir()
    _git(root, fixture_env, "init", "--initial-branch=main")
    _git(root, fixture_env, "config", "--local", "user.name", "Hook Test")
    _git(root, fixture_env, "config", "--local", "user.email", "hook-test@example.invalid")
    hooks = root / ".githooks"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_text(f"#!/bin/sh\necho '{HOOK_MESSAGE}' >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    scripts = root / "scripts"
    scripts.mkdir()
    # The dispatcher can point at the baseline script for the negative control.
    script_source = Path(os.environ.get("SETUP_HOOKS_SCRIPT", str(SOURCE_ROOT / "scripts/setup-hooks.sh")))
    shutil.copy2(script_source, scripts / "setup-hooks.sh")
    _git(root, fixture_env, "add", ".githooks/pre-commit", "scripts/setup-hooks.sh")
    _git(root, fixture_env, "commit", "-m", "Seed hook fixture")
    _git(root, fixture_env, "worktree", "add", "-b", "linked", str(linked))
    return fixture_env


def test_setup_from_linked_worktree_survives_removal(tmp_path: Path) -> None:
    root = tmp_path / "main checkout"
    linked = tmp_path / "linked checkout"
    env = _make_hook_repository(root, linked)
    _setup(linked, linked, env)
    stored_path = _git(root, env, "config", "--get", "core.hooksPath").stdout.strip()
    worktrees = [
        Path(line.removeprefix("worktree ")).resolve()
        for line in _git(root, env, "worktree", "list", "--porcelain").stdout.splitlines()
        if line.startswith("worktree ")
    ]
    assert len(worktrees) == 2
    for checkout in worktrees:
        resolved_hooks = (checkout / stored_path).resolve()
        for other_linked in worktrees[1:]:
            if other_linked != checkout:
                assert not resolved_hooks.is_relative_to(other_linked), f"{checkout} uses hooks in {other_linked}"
    _git(root, env, "worktree", "remove", "--force", str(linked))
    assert not linked.exists()
    hooks = (root / _git(root, env, "rev-parse", "--git-path", "hooks").stdout.strip()).resolve()
    assert hooks.is_dir()
    assert (hooks / "pre-commit").is_file()
    assert (hooks / "pre-commit").stat().st_mode & 0o111
    _assert_hook_blocks_commit(root, env)


@pytest.mark.parametrize("subdirectory", [".", "scripts"])
def test_setup_from_main_checkout(tmp_path: Path, subdirectory: str) -> None:
    root = tmp_path / "main checkout"
    linked = tmp_path / "linked checkout"
    env = _make_hook_repository(root, linked)
    _git(root, env, "config", "--local", "core.hooksPath", str(linked / ".githooks"))
    _setup(root, root / subdirectory, env)
    assert _git(root, env, "config", "--get", "core.hooksPath").stdout.strip() == ".githooks"
    assert _git(linked, env, "config", "--get", "core.hooksPath").stdout.strip() == ".githooks"
    _assert_hook_blocks_commit(root, env)


def _push_env(tmp_path: Path) -> dict[str, str]:
    """Keep inherited Git settings out, and find only the tools in the fixture's own bin directory."""
    return {
        **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        "PATH": str(tmp_path / "bin"),
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def _make_push_clone(tmp_path: Path, env: dict[str, str]) -> Path:
    """Make a clone with the real hook and one pushed commit; its PATH has git and bash but no praetorctl."""
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("git", "bash", "cat"):
        found = shutil.which(name)
        assert found, name
        (tools / name).symlink_to(found)
    clone = tmp_path / "clone"
    _git(tmp_path, env, "init", "--quiet", "--bare", "--initial-branch=main", "remote.git")
    _git(tmp_path, env, "init", "--quiet", "--initial-branch=main", "clone")
    _git(clone, env, "config", "user.name", "Hook Test")
    _git(clone, env, "config", "user.email", "hook-test@example.invalid")
    _git(clone, env, "remote", "add", "origin", "../remote.git")
    _git(clone, env, "commit", "--quiet", "--allow-empty", "-m", "Seed")
    _git(clone, env, "push", "--quiet", "origin", "main")
    _git(clone, env, "remote", "set-head", "origin", "main")
    hooks = clone / ".githooks"
    hooks.mkdir()
    # copy2 keeps the mode: git ignores a hook that is not executable.
    shutil.copy2(SOURCE_ROOT / ".githooks/pre-push", hooks / "pre-push")
    _git(clone, env, "config", "core.hooksPath", ".githooks")
    _git(clone, env, "checkout", "--quiet", "-b", "topic")
    return clone


def _commit(clone: Path, env: dict[str, str], source: str) -> str:
    """Commit source as the topic branch's change and return the commit id."""
    (clone / "module.py").write_text(source, encoding="utf-8")
    _git(clone, env, "add", "module.py")
    _git(clone, env, "commit", "--quiet", "-m", "Change module")
    return _git(clone, env, "rev-parse", "HEAD").stdout.strip()


def _remote_heads(clone: Path, env: dict[str, str]) -> list[str]:
    """List the branches on the remote; "topic" is among them once its push went through."""
    lines = _git(clone, env, "ls-remote", "--heads", "origin").stdout.splitlines()
    return [line.split("\t")[1].removeprefix("refs/heads/") for line in lines]


def _push(clone: Path, env: dict[str, str], *refs: str) -> subprocess.CompletedProcess[str]:
    """Push refs, or the topic branch, and return the finished process, whatever its exit code."""
    return subprocess.run(
        ["git", "push", "origin", *(refs or ("topic",))],
        cwd=clone,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


@pytest.mark.parametrize("status", [0, 1])
def test_the_check_decides_the_push(tmp_path: Path, status: int) -> None:
    """The hook hands the pushed refs to praetorctl, and a failing check stops the push."""
    env = _push_env(tmp_path)
    clone = _make_push_clone(tmp_path, env)
    stub = tmp_path / "bin/praetorctl"
    stub.write_text(f'#!/bin/bash\n{{ echo "$@"; cat; }} >"$HOME/call"\nexit {status}\n', encoding="utf-8")
    stub.chmod(0o755)
    head = _commit(clone, env, UNDOCUMENTED)
    result = _push(clone, env)
    arguments, refs = (tmp_path / "call").read_text(encoding="utf-8").splitlines()
    assert arguments == "docstrings check --pre-push"
    assert refs == f"refs/heads/topic {head} refs/heads/topic {'0' * 40}"
    assert result.returncode == status, result.stderr
    assert _remote_heads(clone, env) == (["main"] if status else ["main", "topic"])


def _add_upstream(clone: Path, env: dict[str, str]) -> None:
    """Commit an undocumented function on the topic branch and make it the tip of upstream's main."""
    _git(clone, env, "remote", "add", "upstream", "../upstream.git")
    _git(clone, env, "update-ref", "refs/remotes/upstream/main", _commit(clone, env, UNDOCUMENTED))


def _record_checked_refs(tmp_path: Path) -> Path:
    """Install a praetorctl that refuses every push, and return the file it writes the ref lines to."""
    stub = tmp_path / "bin/praetorctl"
    stub.write_text('#!/bin/bash\ncat >"$HOME/checked"\nexit 1\n', encoding="utf-8")
    stub.chmod(0o755)
    return tmp_path / "checked"


@pytest.mark.parametrize(
    ("case", "skips"),
    [
        ("upstream merge", 1),
        ("rewritten upstream merge", 1),
        ("no upstream commit", 0),
        ("already on main", 0),
        ("already pushed", 0),
        ("already pushed, then main merged", 1),
        ("no upstream remote", 0),
        ("upstream never fetched", 0),
    ],
)
def test_only_new_upstream_commits_skip_the_check(tmp_path: Path, case: str, skips: int) -> None:
    """A branch skips the check only when it brings in upstream commits that the check would count."""
    env = _push_env(tmp_path)
    clone = _make_push_clone(tmp_path, env)
    checked = _record_checked_refs(tmp_path)
    _add_upstream(clone, env)
    if case == "no upstream commit":
        _git(clone, env, "reset", "--quiet", "--hard", "origin/main")
    if case == "already on main":
        _git(clone, env, "push", "--quiet", "--no-verify", "origin", "topic:main")
    if case in ("already pushed", "already pushed, then main merged", "rewritten upstream merge"):
        _commit(clone, env, DOCUMENTED)
        _git(clone, env, "push", "--quiet", "--no-verify", "origin", "topic")
    if case == "rewritten upstream merge":
        _git(clone, env, "reset", "--quiet", "--hard", "upstream/main")
    if case == "already pushed, then main merged":
        # The check starts from origin/main again, which does not have the upstream commits.
        _git(clone, env, "checkout", "--quiet", "-b", "landed", "origin/main")
        _git(clone, env, "commit", "--quiet", "--allow-empty", "-m", "Main moves on")
        _git(clone, env, "push", "--quiet", "--no-verify", "origin", "landed:main")
        _git(clone, env, "checkout", "--quiet", "topic")
        _git(clone, env, "merge", "--quiet", "--no-edit", "landed")
    if case == "upstream never fetched":
        _git(clone, env, "update-ref", "-d", "refs/remotes/upstream/main")
    if case == "no upstream remote":
        # Removing the remote with git would also delete its tracking branch.
        _git(clone, env, "config", "--remove-section", "remote.upstream")
    head = _commit(clone, env, DOCUMENTED + "\n")
    result = _push(clone, env, "+topic")
    assert result.returncode == 1 - skips, result.stderr
    assert result.stderr.count("NOT checked for refs/heads/topic: it brings in upstream commits") == skips
    assert checked.exists() != skips
    assert (_git(clone, env, "ls-remote", "origin", "topic").stdout.split("\t")[0] == head) == skips


# The real tool runs where it is installed, once without and once with an undocumented function of the branch.
@pytest.mark.parametrize("tool", ["stub", *(["real", "real, own function"] if shutil.which("praetorctl") else [])])
def test_merging_main_into_a_pushed_branch_does_not_count_what_main_has(tmp_path: Path, tool: str) -> None:
    """Upstream functions that landed on main neither skip the check nor count against the branch."""
    env = _push_env(tmp_path)
    clone = _make_push_clone(tmp_path, env)
    _git(clone, env, "commit", "--quiet", "--allow-empty", "-m", "Own change")
    _git(clone, env, "push", "--quiet", "--no-verify", "origin", "topic")
    _git(clone, env, "checkout", "--quiet", "-b", "landed", "origin/main")
    _add_upstream(clone, env)
    _git(clone, env, "push", "--quiet", "--no-verify", "origin", "landed:main")
    _git(clone, env, "checkout", "--quiet", "topic")
    _git(clone, env, "merge", "--quiet", "--no-edit", "landed")
    own_function = tool == "real, own function"
    if own_function:
        (clone / "own.py").write_text("def _own() -> int:\n    return 1\n", encoding="utf-8")
        _git(clone, env, "add", "own.py")
        _git(clone, env, "commit", "--quiet", "-m", "Add own function")
    head = _git(clone, env, "rev-parse", "HEAD").stdout.strip()
    if tool == "stub":
        checked = _record_checked_refs(tmp_path)
        _push(clone, env)
        assert checked.read_text(encoding="utf-8") == f"refs/heads/topic {head} refs/heads/topic {'0' * 40}\n"
        return
    found = shutil.which("praetorctl")
    assert found
    (tmp_path / "bin/praetorctl").symlink_to(found)
    result = _push(clone, env)
    output = result.stdout + result.stderr
    assert result.returncode == own_function, output
    assert ("_own" in output) == own_function
    assert "_helper" not in output
    assert "NOT checked" not in result.stderr


def test_an_upstream_merge_beside_another_branch_leaves_that_one_checked(tmp_path: Path) -> None:
    """Each pushed branch is judged by its own commits."""
    env = _push_env(tmp_path)
    clone = _make_push_clone(tmp_path, env)
    checked = _record_checked_refs(tmp_path)
    _add_upstream(clone, env)
    _git(clone, env, "checkout", "--quiet", "-b", "other", "origin/main")
    head = _commit(clone, env, DOCUMENTED)
    result = _push(clone, env, "topic", "other")
    assert "NOT checked for refs/heads/topic" in result.stderr
    assert checked.read_text(encoding="utf-8") == f"refs/heads/other {head} refs/heads/other {'0' * 40}\n"
    assert _remote_heads(clone, env) == ["main"]


def test_an_outdated_main_stops_an_upstream_merge_and_stays_as_it_is(tmp_path: Path) -> None:
    """The commits may have landed already; moving origin/main unseen would defeat --force-with-lease."""
    env = _push_env(tmp_path)
    clone = _make_push_clone(tmp_path, env)
    checked = _record_checked_refs(tmp_path)
    _add_upstream(clone, env)
    seed = _git(clone, env, "rev-parse", "origin/main").stdout
    _git(clone, env, "push", "--quiet", "--no-verify", "origin", "topic:main")
    _git(clone, env, "update-ref", "refs/remotes/origin/main", seed.strip())
    _commit(clone, env, DOCUMENTED)
    result = _push(clone, env)
    assert "origin/main is out of date: run 'git fetch origin', then push again" in result.stderr
    assert _remote_heads(clone, env) == ["main"]
    assert _git(clone, env, "rev-parse", "origin/main").stdout == seed
    assert not checked.exists()
    _git(clone, env, "fetch", "--quiet", "origin")
    assert "NOT checked" not in _push(clone, env).stderr
    assert checked.exists()


def test_an_unreadable_main_is_named(tmp_path: Path) -> None:
    """When main on origin cannot be read, the hook says that its next line may rest on an old copy."""
    env = _push_env(tmp_path)
    clone = _make_push_clone(tmp_path, env)
    checked = _record_checked_refs(tmp_path)
    _add_upstream(clone, env)
    # Pushes still reach the remote; reads go to a path that does not exist.
    _git(clone, env, "config", "remote.origin.pushurl", "../remote.git")
    _git(clone, env, "config", "remote.origin.url", "../missing.git")
    result = _push(clone, env)
    assert result.returncode == 0, result.stderr
    assert "cannot read main on origin" in result.stderr
    assert "NOT checked for refs/heads/topic" in result.stderr
    assert not checked.exists()


def test_a_tag_is_not_checked(tmp_path: Path) -> None:
    """A tag push goes through with a notice, and a branch in the same push is still checked."""
    env = _push_env(tmp_path)
    clone = _make_push_clone(tmp_path, env)
    checked = _record_checked_refs(tmp_path)
    head = _commit(clone, env, UNDOCUMENTED)
    _git(clone, env, "tag", "v1")
    result = _push(clone, env, "v1")
    assert result.returncode == 0, result.stderr
    assert "NOT checked for refs/tags/v1: it is a tag" in result.stderr
    assert not checked.exists()
    _git(clone, env, "tag", "v2")
    assert _push(clone, env, "v2", "topic").returncode == 1
    assert checked.read_text(encoding="utf-8") == f"refs/heads/topic {head} refs/heads/topic {'0' * 40}\n"


@pytest.mark.parametrize("branch", ["new", "already pushed"])
def test_a_clone_without_main_is_named_and_not_checked(tmp_path: Path, branch: str) -> None:
    """Without origin/main nothing is checked, whether or not the branch is on the remote already."""
    env = _push_env(tmp_path)
    clone = _make_push_clone(tmp_path, env)
    checked = _record_checked_refs(tmp_path)
    _add_upstream(clone, env)
    if branch == "already pushed":
        _git(clone, env, "push", "--quiet", "--no-verify", "origin", "topic")
    _commit(clone, env, DOCUMENTED)
    _git(clone, env, "remote", "set-head", "origin", "--delete")
    _git(clone, env, "update-ref", "-d", "refs/remotes/origin/main")
    result = _push(clone, env)
    assert result.returncode == 0, result.stderr
    assert "NOT checked: this clone has no origin/main" in result.stderr
    assert "fatal" not in result.stderr
    assert not checked.exists()


def test_a_source_with_spaces_is_checked(tmp_path: Path) -> None:
    """git passes the source as typed; the check gets it as one field."""
    env = _push_env(tmp_path)
    clone = _make_push_clone(tmp_path, env)
    checked = _record_checked_refs(tmp_path)
    head = _commit(clone, env, UNDOCUMENTED)
    assert _push(clone, env, ":/Change module:refs/heads/topic").returncode == 1
    fields = checked.read_text(encoding="utf-8").rstrip("\n").split(" ")
    assert fields[1:] == [head, "refs/heads/topic", "0" * 40]


def test_a_missing_tool_is_named_and_does_not_block(tmp_path: Path) -> None:
    """Contributors without praetorctl can push, and the hook says that nothing was checked."""
    env = _push_env(tmp_path)
    clone = _make_push_clone(tmp_path, env)
    _commit(clone, env, UNDOCUMENTED)
    result = _push(clone, env)
    assert result.returncode == 0, result.stderr
    assert "docstring coverage NOT checked: praetorctl is not installed" in result.stderr
    assert _remote_heads(clone, env) == ["main", "topic"]


# Without praetorctl the list is empty, and pytest reports the test as skipped.
@pytest.mark.parametrize(
    ("source", "status"), [(UNDOCUMENTED, 1), (DOCUMENTED, 0)] if shutil.which("praetorctl") else []
)
def test_the_real_check_refuses_an_undocumented_private_function(tmp_path: Path, source: str, status: int) -> None:
    """With the real tool, an undocumented private helper stops the push and its name is reported."""
    env = _push_env(tmp_path)
    clone = _make_push_clone(tmp_path, env)
    found = shutil.which("praetorctl")
    assert found
    (tmp_path / "bin/praetorctl").symlink_to(found)
    _commit(clone, env, source)
    result = _push(clone, env)
    output = result.stdout + result.stderr
    assert result.returncode == status, output
    assert _remote_heads(clone, env) == (["main"] if status else ["main", "topic"])
    assert output.count("_helper") >= status
