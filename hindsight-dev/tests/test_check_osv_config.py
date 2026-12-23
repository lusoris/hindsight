"""Tests for OSV evidence paths and advisory triggers in scripts/check-osv-config.py.

An exception ends when its trigger fires, so the trigger must name the first release that fixes
the advisory. Review of an exception once caught a trigger naming filelock 4.2.1 for an advisory
fixed in 4.0.9: the entry would have outlived a usable fix. These tests stub the OSV API.
"""

from __future__ import annotations

import importlib.util
import os
import ssl
import subprocess
import sys
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import Mock, call

import pytest

CHECKER_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check-osv-config.py"
REPO_ROOT = CHECKER_PATH.parents[1]


def _load_check_module() -> ModuleType:
    """Load the checker by its reviewed path without running the CLI."""
    spec = importlib.util.spec_from_file_location("check_osv_config", CHECKER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_osv_config"] = mod
    spec.loader.exec_module(mod)
    return mod


check_mod = _load_check_module()


def _record(*fixed_per_range: list[str], package: str = "filelock") -> dict[str, Any]:
    """An OSV record with one ECOSYSTEM range per list of fixed versions."""
    return {
        "affected": [
            {
                "package": {"name": package},
                "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, *({"fixed": v} for v in fixed)]}],
            }
            for fixed in fixed_per_range
        ]
    }


def _exceptions(tmp_path: Path, *entries: tuple[str, str]) -> Path:
    body = "".join(
        f'[[IgnoredVulns]]\nid = "{vid}"\nignoreUntil = 2027-01-01\nreason = "category D, entered 2026-12-18: {reason}"\n\n'
        for vid, reason in entries
    )
    path = tmp_path / "osv-scanner.toml"
    path.write_text(body)
    (tmp_path / "uv.lock").write_text("")
    return path


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run outside the fixture repository, with the config below its root."""
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", root], check=True)
    (root / "nested").mkdir()
    (root / "source.py").touch()
    (root / "nested" / "data.py").touch()
    subprocess.run(["git", "-C", root, "add", "source.py", "nested/data.py"], check=True)
    return root


def _run_files(*paths: Path) -> subprocess.CompletedProcess[str]:
    """Exercise Git discovery and evidence validation together, always offline."""
    env = {k: v for k, v in os.environ.items() if k != "CHECK_OSV_API"}
    return subprocess.run(
        ["bash", REPO_ROOT / "scripts/check-osv-config.sh", "--files", *paths],
        env=env,
        capture_output=True,
        text=True,
    )


def test_evidence_without_a_repository_fails(repo: Path) -> None:
    """A config outside Git cannot borrow the caller's index."""
    path = _exceptions(repo.parent, ("GHSA-a", "Evidence: source.py. Trigger: a fix."))
    run = _run_files(path)
    assert run.returncode == 1
    assert f"{path}: no .git at or above it" in run.stderr


def test_evidence_cannot_borrow_another_roots_tracked_file(repo: Path) -> None:
    """A second root has the same file on disk but no matching index entry."""
    other = repo.parent / "other repo"
    subprocess.run(["git", "init", "-q", other], check=True)
    subprocess.run(["git", "-C", other, "read-tree", "--empty"], check=True)
    (other / "source.py").touch()
    entry = ("GHSA-a", "Evidence: source.py. Trigger: a fix.")
    first = _exceptions(repo, entry)
    second = _exceptions(other, entry)
    run = _run_files(first, second)
    assert run.returncode == 1
    assert str(first) not in run.stderr and str(second) in run.stderr
    assert "'source.py' must be a tracked file" in run.stderr


def test_missing_index_listing_fails(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a snapshot the checker cannot infer tracked status from disk."""
    path = _exceptions(repo, ("GHSA-a", "Evidence: source.py. Trigger: a fix."))
    monkeypatch.setattr("sys.argv", [str(CHECKER_PATH), str(path)])
    assert check_mod.main() == 1
    assert "no index listing" in capsys.readouterr().err


def test_truncated_index_listing_fails(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An incomplete NUL record must never establish that evidence is tracked."""
    path = _exceptions(repo, ("GHSA-a", "Evidence: source.py. Trigger: a fix."))
    listing = repo / "listing"
    listing.write_bytes(b"100644 blob e69de29bb2d1d6434b8b29ae775ad8c2e48c5391\tsource.py")
    monkeypatch.setattr("sys.argv", [str(CHECKER_PATH), "--tree", str(repo), str(listing), os.devnull, str(path)])
    assert check_mod.main() == 1
    assert "cannot list tracked" in capsys.readouterr().err


def _check_file(path: Path) -> list[str]:
    """Require the wrapper's exit status to agree with the reported errors."""
    run = _run_files(path)
    errors = run.stderr.splitlines()
    assert run.returncode == (1 if errors else 0), run.stderr
    return errors


def test_minimatch_claim_without_evidence_fails(repo: Path) -> None:
    """A rationale alone cannot take the place of tracked evidence."""
    path = _exceptions(
        repo / "nested",
        (
            "GHSA-g3hv-75wg-m249",
            "patterns come from trusted local config and build tooling, not request input. Trigger: a fix.",
        ),
    )
    errors = _check_file(path)
    assert len(errors) == 1
    assert errors[0].startswith(f"{path}: IgnoredVulns #1:") and "Evidence:" in errors[0]


def test_each_evidence_path_must_exist(repo: Path) -> None:
    """Check every referenced path and identify the entry containing the missing file."""
    path = _exceptions(
        repo / "nested",
        ("GHSA-a", "Evidence: source.py. Trigger: a fix."),
        ("GHSA-b", "Evidence: source.py line 12; missing.py test_example. Trigger: a fix."),
    )
    errors = _check_file(path)
    assert len(errors) == 1
    assert errors[0].startswith(f"{path}: IgnoredVulns #2:") and "missing.py" in errors[0]


@pytest.mark.parametrize(
    "reason",
    [
        "Evidence: . Trigger: a fix.",
        "Evidence: source.py; . Trigger: a fix.",
        "Evidence: source.py. Evidence: nested. Trigger: a fix.",
        "Evidence: source.py. Trigger: a fix. Evidence: nested/data.py.",
        "Evidence: source.py without a trigger.",
        "Local use only.Evidence: source.py. Trigger: a fix.",
        "Trigger: a fix. Evidence: source.py. Trigger: another fix.",
        "Evidence: source.py Trigger: filelock 4.0.9. Trigger: a review.",
        "Evidence: source.py. Trigger: a review. Trigger: filelock 4.0.9.",
    ],
)
def test_malformed_evidence_fails(repo: Path, reason: str) -> None:
    """Reject missing, repeated, unseparated and out-of-order evidence clauses."""
    path = _exceptions(repo / "nested", ("GHSA-a", reason))
    errors = _check_file(path)
    assert len(errors) == 1 and "Evidence:" in errors[0]


@pytest.mark.parametrize(
    "reason",
    [
        "Evidence: source.py explanation;missing.py. Trigger: a fix.",
        "Evidence: source.py;source.py. Trigger: a fix.",
    ],
)
def test_every_semicolon_separates_an_evidence_item(repo: Path, reason: str) -> None:
    """A semicolon without its space cannot hide a second path from the check."""
    path = _exceptions(repo / "nested", ("GHSA-a", reason))
    errors = _check_file(path)
    assert len(errors) == 1 and "separate items with '; '" in errors[0]


def test_an_explanation_after_each_evidence_path_passes(repo: Path) -> None:
    """Items joined by '; ' keep their explanations after the path."""
    path = _exceptions(repo / "nested", ("GHSA-a", "Evidence: source.py checked; source.py again. Trigger: a fix."))
    assert _check_file(path) == []


@pytest.mark.parametrize("reason", ["Evidence: source.py. Trigger:", "Evidence: source.py. Trigger:   "])
def test_an_empty_trigger_fails(repo: Path, reason: str) -> None:
    """A Trigger: clause with nothing after it names no condition that ends the exception."""
    path = _exceptions(repo / "nested", ("GHSA-a", reason))
    errors = _check_file(path)
    assert len(errors) == 1 and "Trigger: clause is empty" in errors[0]


@pytest.mark.parametrize("name", ["absolute", "../outside", "link"])
def test_evidence_stays_in_the_repository(repo: Path, name: str) -> None:
    """Reject absolute paths, parent traversal and symlinks escaping the worktree."""
    outside = repo.parent / "outside"
    outside.touch()
    (repo / "link").symlink_to(outside)
    subprocess.run(["git", "-C", repo, "add", "link"], check=True)
    if name == "absolute":
        name = str(repo / "source.py")
    path = _exceptions(repo / "nested", ("GHSA-a", f"Evidence: {name}. Trigger: a fix."))
    errors = _check_file(path)
    assert len(errors) == 1 and name in errors[0]


@pytest.mark.parametrize("name", [".", "./.", ".git", ".git/HEAD", "untracked.py", "node_modules", "node_modules/x"])
def test_evidence_requires_a_tracked_path(repo: Path, name: str) -> None:
    """The root, Git metadata and untracked paths cannot justify an exception."""
    (repo / "untracked.py").touch()
    (repo / ".gitignore").write_text("node_modules/\n")
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "x").touch()
    path = _exceptions(repo / "nested", ("GHSA-a", f"Evidence: {name}. Trigger: a fix."))
    errors = _check_file(path)
    assert len(errors) == 1 and repr(name) in errors[0]


@pytest.mark.parametrize("name", ["planned/new.py", "planned"])
def test_evidence_added_with_intent_only_fails(repo: Path, name: str) -> None:
    """git add -N lists a file that the next commit will not contain; staging it makes it count."""
    (repo / "planned").mkdir()
    (repo / "planned" / "new.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", repo, "add", "-N", "planned/new.py"], check=True)
    path = _exceptions(repo / "nested", ("GHSA-a", f"Evidence: {name}. Trigger: a fix."))
    run = _run_files(path)
    assert run.returncode == 1 and f"{name!r} must be a tracked file" in run.stderr
    subprocess.run(["git", "-C", repo, "add", "planned/new.py"], check=True)
    run = _run_files(path)
    assert run.returncode == 0, run.stderr


@pytest.mark.parametrize("name", ["planned/new.py", "planned"])
@pytest.mark.parametrize("state", ["assume-unchanged", "skip-worktree", "deleted"])
def test_intent_only_evidence_fails_whatever_its_other_state(repo: Path, name: str, state: str) -> None:
    """Index flags and a missing file hide a git add -N entry from a diff, but not from the commit."""
    (repo / "planned").mkdir()
    (repo / "planned" / "new.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", repo, "add", "-N", "planned/new.py"], check=True)
    if state == "deleted":
        (repo / "planned" / "new.py").unlink()
    else:
        subprocess.run(["git", "-C", repo, "update-index", f"--{state}", "planned/new.py"], check=True)
    errors = _check_file(_exceptions(repo / "nested", ("GHSA-a", f"Evidence: {name}. Trigger: a fix.")))
    assert len(errors) == 1 and f"{name!r} must be a tracked file" in errors[0]


@pytest.mark.parametrize("staged,on_disk", [("../outside", "source.py"), ("source.py", "../outside")])
def test_evidence_symlink_follows_its_staged_target(repo: Path, staged: str, on_disk: str) -> None:
    """The commit holds the staged link, so changing the link on disk neither helps nor harms."""
    (repo.parent / "outside").touch()
    link = repo / "link"
    link.symlink_to(staged)
    subprocess.run(["git", "-C", repo, "add", "link"], check=True)
    link.unlink()
    link.symlink_to(on_disk)
    errors = _check_file(_exceptions(repo / "nested", ("GHSA-a", "Evidence: link. Trigger: a fix.")))
    if staged == "source.py":
        assert errors == []
    else:
        assert len(errors) == 1 and "'link' does not resolve to a file or directory in the repository" in errors[0]


@pytest.mark.parametrize(
    "target,valid",
    [
        ("nested/../source.py", True),
        ("./nested/", True),
        ("hop", True),
        ("link", False),
        ("missing/../source.py", False),
        ("source.py/../source.py", False),
        ("source.py/", False),
        ("../repo/source.py", False),
        ("/source.py", False),
    ],
)
def test_staged_symlinks_resolve_as_in_a_checkout(repo: Path, target: str, valid: bool) -> None:
    """Loops, exits and lookups below a file or a missing directory fail, as they do on disk."""
    (repo / "link").symlink_to(target)
    (repo / "hop").symlink_to("nested/data.py")
    subprocess.run(["git", "-C", repo, "add", "link", "hop"], check=True)
    # "../repo" only resolves while the checkout keeps that name, and an absolute target depends on
    # the host; everything else must match the disk.
    if not target.startswith(("../", "/")):
        assert (repo / "link").exists() == valid
    errors = _check_file(_exceptions(repo / "nested", ("GHSA-a", "Evidence: link. Trigger: a fix.")))
    assert (errors == []) == valid, errors


def test_a_staged_symlink_with_an_empty_target_is_refused(repo: Path) -> None:
    """Git can hold such a link, but no checkout can create it."""
    (repo / "empty").write_text("")
    blob = subprocess.run(["git", "-C", repo, "hash-object", "-w", "empty"], capture_output=True, text=True, check=True)
    entry = f"120000,{blob.stdout.strip()},nested/link"
    subprocess.run(["git", "-C", repo, "update-index", "--add", "--cacheinfo", entry], check=True)
    errors = _check_file(_exceptions(repo / "nested", ("GHSA-a", "Evidence: nested/link. Trigger: a fix.")))
    assert len(errors) == 1 and "'nested/link' does not resolve" in errors[0]


def test_staged_evidence_missing_on_disk_counts(repo: Path) -> None:
    """A clean checkout of the commit has the file, so its absence here is no reason to refuse."""
    (repo / "source.py").unlink()
    assert _check_file(_exceptions(repo / "nested", ("GHSA-a", "Evidence: source.py. Trigger: a fix."))) == []


def test_changed_and_empty_staged_evidence_still_counts(repo: Path) -> None:
    """Only intent-to-add entries are dropped, not staged files that differ on disk or are empty."""
    (repo / "source.py").write_text("changed = True\n")
    path = _exceptions(repo / "nested", ("GHSA-a", "Evidence: source.py; nested/data.py. Trigger: a fix."))
    run = _run_files(path)
    assert run.returncode == 0, run.stderr


@pytest.mark.parametrize("target", ["source.py", "nested"])
def test_tracked_symlink_to_tracked_evidence_passes(repo: Path, target: str) -> None:
    """Tracked links may point to tracked files or directories containing tracked files."""
    (repo / "link").symlink_to(target)
    subprocess.run(["git", "-C", repo, "add", "link"], check=True)
    path = _exceptions(repo / "nested", ("GHSA-a", "Evidence: link. Trigger: a fix."))
    assert _check_file(path) == []


@pytest.mark.parametrize("target", ["ignored/data.py", "ignored"])
def test_tracked_symlink_to_ignored_evidence_fails(repo: Path, target: str) -> None:
    """Tracking the link alone cannot make its ignored target valid."""
    (repo / ".gitignore").write_text("ignored/\n")
    (repo / "ignored").mkdir()
    (repo / "ignored" / "data.py").touch()
    (repo / "link").symlink_to(target)
    subprocess.run(["git", "-C", repo, "add", "link"], check=True)
    path = _exceptions(repo / "nested", ("GHSA-a", "Evidence: link. Trigger: a fix."))
    errors = _check_file(path)
    assert len(errors) == 1 and f"'link' resolves to untracked target '{target}'" in errors[0]


def test_untracked_symlink_to_tracked_evidence_fails(repo: Path) -> None:
    """A valid target cannot make an untracked link valid."""
    (repo / "link").symlink_to("source.py")
    path = _exceptions(repo / "nested", ("GHSA-a", "Evidence: link. Trigger: a fix."))
    errors = _check_file(path)
    assert len(errors) == 1 and "'link' must be a tracked" in errors[0]


def test_evidence_through_a_symlinked_directory_names_the_real_path(repo: Path) -> None:
    """Direct authors to the indexed path when a directory alias hides it."""
    (repo / "nested" / "real.py").touch()
    (repo / "link").symlink_to("nested")
    subprocess.run(["git", "-C", repo, "add", "link", "nested/real.py"], check=True)
    path = _exceptions(repo / "nested", ("GHSA-a", "Evidence: link/real.py. Trigger: a fix."))
    errors = _check_file(path)
    assert len(errors) == 1 and "symlinked directory; name the real path 'nested/real.py'" in errors[0]


def test_evidence_uses_the_configs_git_root(repo: Path) -> None:
    """Absolute and relative config arguments share the same evidence base."""
    path = _exceptions(repo / "nested", ("GHSA-a", "Evidence: source.py line 12; nested. Trigger: a fix."))
    assert _check_file(path) == []
    assert _check_file(path.relative_to(Path.cwd())) == []


def test_evidence_reads_the_index_once_per_root(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Trace real Git invocations across two files sharing one worktree."""
    entry = ("GHSA-a", "Evidence: source.py; nested; nested/data.py. Trigger: a fix.")
    paths = [_exceptions(repo, entry), _exceptions(repo / "nested", entry)]
    monkeypatch.setenv("GIT_TRACE", "1")
    run = _run_files(*paths)
    assert run.returncode == 0, run.stderr
    assert run.stderr.count("git ls-tree -r -z") == 1


def test_evidence_fails_if_git_cannot_read_the_index(repo: Path) -> None:
    """A broken fixture index must fail before any partial listing is consumed."""
    path = _exceptions(repo / "nested", ("GHSA-a", "Evidence: source.py. Trigger: a fix."))
    (repo / ".git" / "index").write_bytes(b"broken")
    run = _run_files(path)
    assert run.returncode == 1 and "cannot list tracked" in run.stderr


def test_evidence_resolves_inside_a_git_hook(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve evidence against the config root even when hook variables disagree."""
    _exceptions(repo / "nested", ("GHSA-a", "Evidence: source.py. Trigger: a fix."))
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo / "nested"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo / "alternate-index"))
    monkeypatch.chdir(repo / "nested")
    run = _run_files(Path("osv-scanner.toml"))
    assert run.returncode == 0, run.stderr
    assert "using its default index" in run.stderr


def _committed_worktree(repo: Path, *, linked: bool) -> Path:
    """Create a base commit and optionally check it out in a linked worktree."""
    subprocess.run(
        ["git", "-C", repo, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base"],
        check=True,
    )
    if not linked:
        return repo
    worktree = repo.parent / "linked"
    subprocess.run(["git", "-C", repo, "worktree", "add", "-q", "--detach", worktree], check=True)
    return worktree


def _hook_git_dir() -> Path:
    """Read the current worktree's Git directory, dropping only Git's final newline."""
    result = subprocess.run(["git", "rev-parse", "--git-dir"], text=True, capture_output=True, check=True)
    return Path(result.stdout[:-1])


@pytest.mark.parametrize(
    "linked,index_name", [(False, "next-index-1.lock"), (True, "next-index-1.lock"), (False, "index with newline\n")]
)
def test_evidence_uses_the_hook_index_for_a_partial_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch, linked: bool, index_name: str
) -> None:
    """Use the partial commit index in ordinary and linked worktrees."""
    repo = _committed_worktree(repo, linked=linked)
    monkeypatch.chdir(repo)
    (repo / "staged.py").touch()
    subprocess.run(["git", "add", "staged.py"], check=True)
    path = _exceptions(repo / "nested", ("GHSA-a", "Evidence: source.py; staged.py. Trigger: a fix."))
    # The default index includes staged.py, but the partial commit excludes it.
    assert _check_file(path) == []

    index = _hook_git_dir() / index_name
    monkeypatch.setenv("GIT_INDEX_FILE", str(index))
    subprocess.run(["git", "read-tree", "HEAD"], check=True)
    assert index.is_file()
    errors = _check_file(path)
    assert len(errors) == 1 and "'staged.py' must be a tracked file" in errors[0]


@pytest.mark.parametrize("evidence", ["alternate.py", "source.py"])
def test_evidence_uses_the_invoking_worktrees_alternate_index(
    repo: Path, monkeypatch: pytest.MonkeyPatch, evidence: str
) -> None:
    """Only evidence staged in the caller's alternate index counts, even with a newline in the root."""
    repo = repo.replace(repo.parent / "worktree\n")
    monkeypatch.chdir(repo / "nested")
    (repo / "alternate.py").touch()
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo.parent / "alternate-index"))
    subprocess.run(["git", "add", "../alternate.py"], check=True)
    path = _exceptions(repo / "nested", ("GHSA-a", f"Evidence: {evidence}. Trigger: a fix."))
    run = _run_files(path)
    if evidence == "alternate.py":
        assert run.returncode == 0, run.stderr
    else:
        assert run.returncode == 1, run.stdout
        assert "'source.py' must be a tracked file" in run.stderr
    assert "using its default index" not in run.stderr


@pytest.mark.parametrize("root_name", ["ordinary", "worktree\n"])
def test_discovery_uses_the_invoking_worktrees_alternate_index(
    repo: Path, monkeypatch: pytest.MonkeyPatch, root_name: str
) -> None:
    """Discover a config and its evidence staged only in a relative index outside the worktree."""
    repo = repo.replace(repo.parent / root_name)
    monkeypatch.chdir(repo)
    monkeypatch.delenv("CHECK_OSV_API", raising=False)
    _exceptions(repo / "nested", ("GHSA-a", "Evidence: nested/alternate.py. Trigger: a fix."))
    (repo / "nested" / "alternate.py").touch()
    monkeypatch.setenv("GIT_INDEX_FILE", "../alternate-index")
    subprocess.run(["git", "add", "nested/osv-scanner.toml", "nested/uv.lock", "nested/alternate.py"], check=True)
    assert (repo.parent / "alternate-index").is_file()
    run = subprocess.run(["bash", REPO_ROOT / "scripts/check-osv-config.sh"], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert "1 files, 0 errors" in run.stdout
    assert "using its default index" not in run.stderr


def test_relative_hook_index_from_subdirectory(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve the relative index from the worktree root just as git ls-files does."""
    monkeypatch.chdir(repo / "nested")
    monkeypatch.setenv("GIT_INDEX_FILE", ".git/index")
    listing = subprocess.run(["git", "ls-files"], capture_output=True, text=True, check=True)
    assert listing.stdout == "data.py\n"
    path = _exceptions(Path.cwd(), ("GHSA-a", "Evidence: nested/data.py. Trigger: a fix."))
    assert _check_file(path) == []


@pytest.mark.parametrize("origin", ["other-repo", "main-to-linked", "linked-to-main"])
def test_evidence_after_changing_worktrees_with_a_foreign_index(
    repo: Path, monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    """Changing directory cannot transfer ownership of the original hook's index."""
    if origin == "other-repo":
        source = repo
        destination = repo.parent / "other"
        subprocess.run(["git", "init", "-q", destination], check=True)
        subprocess.run(["git", "-C", destination, "read-tree", "--empty"], check=True)
    else:
        linked = _committed_worktree(repo, linked=True)
        source, destination = (repo, linked) if origin == "main-to-linked" else (linked, repo)

    monkeypatch.chdir(source)
    (source / "only-here.py").touch()
    subprocess.run(["git", "add", "only-here.py"], check=True)
    monkeypatch.setenv("GIT_INDEX_FILE", str((_hook_git_dir() / "index").resolve()))
    monkeypatch.chdir(destination)
    (destination / "only-here.py").touch()
    path = _exceptions(destination, ("GHSA-a", "Evidence: only-here.py. Trigger: a fix."))
    run = _run_files(path)
    assert run.returncode == 1, run.stdout
    assert "'only-here.py' must be a tracked file" in run.stderr
    assert "using its default index" in run.stderr


@pytest.mark.parametrize("origin", ["subdirectory", "other-repo"])
def test_external_hook_index_follows_the_git_directory(
    repo: Path, monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    """GIT_DIR, not the current directory, names the owner of an index outside every Git directory."""
    linked = _committed_worktree(repo, linked=True)
    monkeypatch.chdir(linked)
    git_dir = _hook_git_dir().resolve()
    external = repo.parent / "external-index"
    subprocess.run(["git", "read-tree", "HEAD"], check=True, env={**os.environ, "GIT_INDEX_FILE": str(external)})
    target = linked
    if origin == "other-repo":
        target = repo.parent / "other"
        subprocess.run(["git", "init", "-q", target], check=True)
        subprocess.run(["git", "-C", target, "read-tree", "--empty"], check=True)
    (target / "only-here.py").touch()
    if origin == "subdirectory":
        # Staged in the default index only, so falling back to it would pass.
        subprocess.run(["git", "add", "only-here.py"], check=True)
        (target / "sub").mkdir()
        monkeypatch.chdir(target / "sub")
        evidence = "only-here.py"
    else:
        # Listed in the external index but untracked in the other repository.
        evidence = "nested/data.py"
        (target / "nested").mkdir()
        (target / evidence).touch()
        monkeypatch.chdir(target)
    path = _exceptions(target, ("GHSA-a", f"Evidence: {evidence}. Trigger: a fix."))
    monkeypatch.setenv("GIT_DIR", str(git_dir))
    monkeypatch.setenv("GIT_INDEX_FILE", str(external))
    run = _run_files(path)
    assert run.returncode == 1, run.stdout
    assert f"'{evidence}' must be a tracked file" in run.stderr
    assert ("using its default index" in run.stderr) == (origin == "other-repo")


@pytest.mark.parametrize("linked", [False, True], ids=["main", "linked"])
@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
def test_external_hook_index_from_outside_worktree(
    repo: Path, monkeypatch: pytest.MonkeyPatch, linked: bool, relative: bool
) -> None:
    """An explicit Git directory owns the external index even when the caller is outside its worktree."""
    root = _committed_worktree(repo, linked=linked)
    monkeypatch.chdir(root)
    git_dir = _hook_git_dir().resolve()
    monkeypatch.chdir(root.parent)
    external = root.parent / "external-index"
    monkeypatch.setenv("GIT_DIR", str(git_dir))
    monkeypatch.setenv("GIT_WORK_TREE", str(root))
    monkeypatch.setenv("GIT_INDEX_FILE", "external-index" if relative else str(external))
    # Git writes a relative index under the outside caller's directory. Only the default tracks source.py.
    subprocess.run(["git", "read-tree", "--empty"], check=True)
    assert external.is_file()
    path = _exceptions(root, ("GHSA-a", "Evidence: source.py. Trigger: a fix."))
    run = _run_files(path)
    assert run.returncode == 1, run.stdout
    assert "'source.py' must be a tracked file" in run.stderr
    assert "using its default index" not in run.stderr


def test_external_hook_index_without_an_owner_fails_closed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An outside caller cannot silently substitute the config's default index for an unowned index."""
    external = repo.parent / "external-index"
    monkeypatch.setenv("GIT_INDEX_FILE", str(external))
    subprocess.run(["git", "-C", repo, "read-tree", "--empty"], check=True)
    path = _exceptions(repo, ("GHSA-a", "Evidence: source.py. Trigger: a fix."))
    run = _run_files(path)
    assert run.returncode != 0, run.stdout
    assert "cannot determine" in run.stderr and str(external) in run.stderr
    assert "using its default index" not in run.stderr


def _run_discovery() -> subprocess.CompletedProcess[str]:
    """Run offline with the caller's working directory and hook variables."""
    env = {k: v for k, v in os.environ.items() if k != "CHECK_OSV_API"}
    return subprocess.run(["bash", REPO_ROOT / "scripts/check-osv-config.sh"], env=env, capture_output=True, text=True)


@pytest.mark.parametrize("staged_valid", [True, False])
def test_discovery_checks_the_staged_config(repo: Path, monkeypatch: pytest.MonkeyPatch, staged_valid: bool) -> None:
    """The commit takes the staged text, so an unstaged fix or fault does not change the result."""
    monkeypatch.chdir(repo)
    texts = {True: "Evidence: source.py. Trigger: a fix.", False: "no evidence. Trigger: a fix."}
    _exceptions(repo, ("GHSA-a", texts[staged_valid]))
    subprocess.run(["git", "add", "osv-scanner.toml", "uv.lock"], check=True)
    _exceptions(repo, ("GHSA-a", texts[not staged_valid]))
    run = _run_discovery()
    assert run.returncode == (0 if staged_valid else 1), run.stderr
    assert f"1 files, {0 if staged_valid else 1} errors" in run.stdout


def test_discovery_ignores_local_replacement_objects(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A replacement ref stays on this machine, so the refused text is what a clone would get."""
    monkeypatch.chdir(repo)
    blobs: list[str] = []
    for reason in ("Evidence: source.py. Trigger: a fix.", "no evidence. Trigger: a fix."):
        _exceptions(repo, ("GHSA-a", reason))
        subprocess.run(["git", "add", "osv-scanner.toml", "uv.lock"], check=True)
        blob = subprocess.run(["git", "rev-parse", ":osv-scanner.toml"], capture_output=True, text=True, check=True)
        blobs.extend([blob.stdout.strip()])
    subprocess.run(["git", "replace", blobs[1], blobs[0]], check=True)
    run = _run_discovery()
    assert run.returncode == 1, run.stdout
    assert "1 files, 1 errors" in run.stdout


def test_discovery_needs_a_staged_lockfile(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An untracked lockfile beside the config would be missing from the commit."""
    monkeypatch.chdir(repo)
    _exceptions(repo)
    subprocess.run(["git", "add", "osv-scanner.toml"], check=True)
    run = _run_discovery()
    assert run.returncode == 1 and "no lockfile" in run.stderr


@pytest.mark.parametrize("target,valid", [("nested/real.lock", True), ("missing.lock", False), ("nested", False)])
def test_discovery_follows_a_staged_lockfile_link(
    repo: Path, monkeypatch: pytest.MonkeyPatch, target: str, valid: bool
) -> None:
    """A link counts as a lockfile only when a checkout would find a file behind it."""
    monkeypatch.chdir(repo)
    _exceptions(repo)
    (repo / "uv.lock").unlink()
    (repo / "uv.lock").symlink_to(target)
    (repo / "nested/real.lock").touch()
    subprocess.run(["git", "add", "osv-scanner.toml", "uv.lock", "nested/real.lock"], check=True)
    # The staged tree decides, so a target missing only on disk still counts.
    (repo / "nested/real.lock").unlink()
    run = _run_discovery()
    assert run.returncode == (0 if valid else 1), run.stdout + run.stderr
    assert ("no lockfile" in run.stderr) == (not valid)


def test_discovery_refuses_a_config_link_the_label_gate_cannot_follow(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate matches file names, so exceptions under another name would escape the label."""
    monkeypatch.chdir(repo)
    monkeypatch.delenv("OSV_EXCEPTION_APPROVED", raising=False)
    _exceptions(repo).replace(repo / "exceptions.toml")
    (repo / "osv-scanner.toml").symlink_to("exceptions.toml")
    subprocess.run(["git", "add", "exceptions.toml", "osv-scanner.toml", "uv.lock"], check=True)
    assert check_mod.check_changed(["exceptions.toml"]) == 0
    assert check_mod.check_changed(["osv-scanner.toml"]) == 1
    run = _run_discovery()
    assert run.returncode == 1, run.stdout
    assert "symlink to exceptions.toml does not lead to a tracked osv-scanner.toml" in run.stderr


@pytest.mark.parametrize("directory", ["plain", "h\u00e4", 'quote"', "tab\t", "line\n"])
def test_the_label_gate_sees_a_config_in_any_directory(
    repo: Path, monkeypatch: pytest.MonkeyPatch, directory: str
) -> None:
    """Git quotes unusual names in a plain listing, and a quoted path escapes the gate's pattern."""
    monkeypatch.chdir(repo)
    monkeypatch.delenv("OSV_EXCEPTION_APPROVED", raising=False)
    _committed_worktree(repo, linked=False)
    (repo / directory).mkdir()
    _exceptions(repo / directory)
    subprocess.run(["git", "add", "."], check=True)
    _committed_worktree(repo, linked=False)
    run = subprocess.run(["bash", REPO_ROOT / "scripts/check-osv-config.sh", "HEAD~1"], capture_output=True, text=True)
    assert run.returncode == 1, run.stdout
    assert "osv-scanner.toml: changed without the osv-exception label" in run.stderr


def test_the_check_leaves_the_index_unchanged(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The index is read through a copy, also while a commit holds its lock."""
    monkeypatch.chdir(repo)
    _exceptions(repo)
    subprocess.run(["git", "add", "osv-scanner.toml", "uv.lock"], check=True)
    index = repo / ".git" / "index"
    before = index.read_bytes()
    (repo / ".git" / "index.lock").touch()
    run = _run_discovery()
    assert run.returncode == 0, run.stderr
    assert index.read_bytes() == before


@pytest.mark.parametrize("name", ["plain", '"quoted": a\\b\n'])
def test_the_check_writes_no_objects_into_the_repository(
    repo: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A read-only object store must not stop the check, so the tree it builds goes elsewhere."""
    repo = repo.replace(repo.parent / name)
    monkeypatch.chdir(repo)
    _exceptions(repo)
    subprocess.run(["git", "add", "osv-scanner.toml", "uv.lock"], check=True)
    before = subprocess.run(["git", "count-objects", "-v"], check=True, capture_output=True, text=True).stdout
    objects = repo / ".git" / "objects"
    # Root ignores the modes; the object count below still covers that case.
    directories = [repo / ".git", objects]
    for directory in directories:
        directory.chmod(0o555)
    try:
        run = _run_discovery()
    finally:
        for directory in directories:
            directory.chmod(0o755)
    assert run.returncode == 0, run.stderr
    assert "1 files, 0 errors" in run.stdout
    after = subprocess.run(["git", "count-objects", "-v"], check=True, capture_output=True, text=True).stdout
    assert after == before


def test_the_check_adds_no_shared_index(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With a split index, git writes the shared part to the Git directory even for a copied index."""
    monkeypatch.chdir(repo)
    _exceptions(repo)
    subprocess.run(["git", "config", "core.splitIndex", "true"], check=True)
    subprocess.run(["git", "config", "splitIndex.maxPercentChange", "0"], check=True)
    subprocess.run(["git", "update-index", "--split-index"], check=True)
    subprocess.run(
        ["git", "-c", "splitIndex.maxPercentChange=100", "add", "osv-scanner.toml", "uv.lock"],
        check=True,
    )
    before = subprocess.run(["ls", "-A", ".git"], check=True, capture_output=True, text=True).stdout
    assert before.count("sharedindex.") == 1
    run = _run_discovery()
    assert run.returncode == 0, run.stderr
    after = subprocess.run(["ls", "-A", ".git"], check=True, capture_output=True, text=True).stdout
    assert after == before


@pytest.mark.parametrize("alternate", [False, True], ids=["default", "alternate"])
def test_discovery_from_outside_worktree(repo: Path, monkeypatch: pytest.MonkeyPatch, alternate: bool) -> None:
    """Use the explicit worktree once, even when the hook also supplies an index."""
    repo = repo.replace(repo.parent / "worktree\n")
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    if alternate:
        monkeypatch.setenv("GIT_INDEX_FILE", str(repo.parent / "alternate-index"))
    _exceptions(repo)
    subprocess.run(["git", "add", "osv-scanner.toml", "uv.lock"], check=True)
    monkeypatch.setenv("GIT_TRACE", "1")
    run = _run_discovery()
    assert run.returncode == 0, run.stderr
    assert "1 files, 0 errors" in run.stdout
    assert run.stderr.count("git rev-parse --show-toplevel") == 1


@pytest.mark.parametrize("nearby", ["none", "other-repo"])
@pytest.mark.parametrize("alternate", [False, True], ids=["default", "alternate"])
def test_discovery_keeps_an_explicit_worktree_and_git_dir_pair(
    repo: Path, monkeypatch: pytest.MonkeyPatch, nearby: str, alternate: bool
) -> None:
    """The caller's pair decides, whether the worktree leads to no repository or to another one."""
    git_dir = (repo / ".git").replace(repo.parent / "metadata")
    if nearby == "other-repo":
        # Its index holds no exception file, so checking it by mistake would find nothing to refuse.
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(["git", "-C", repo, "add", "source.py"], check=True)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("GIT_DIR", str(git_dir))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    if alternate:
        monkeypatch.setenv("GIT_INDEX_FILE", str(repo.parent / "alternate-index"))
    for name, code in (("source.py", 0), ("missing.py", 1)):
        _exceptions(repo, ("GHSA-a", f"Evidence: {name}. Trigger: a fix."))
        subprocess.run(["git", "add", "osv-scanner.toml", "uv.lock", "source.py"], check=True)
        run = _run_discovery()
        assert run.returncode == code, run.stdout + run.stderr
        assert f"1 files, {code} errors" in run.stdout
        assert "using its default index" not in run.stderr


def test_discovery_with_only_git_dir_from_subdirectory(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GIT_DIR alone must not make the hook's subdirectory the discovery root."""
    _exceptions(repo)
    subprocess.run(["git", "-C", repo, "add", "osv-scanner.toml", "uv.lock"], check=True)
    monkeypatch.chdir(repo / "nested")
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    run = _run_discovery()
    assert run.returncode == 0, run.stderr
    assert "1 files, 0 errors" in run.stdout


@pytest.mark.parametrize("mode", ["discovery", "files", "fallback"])
def test_missing_default_index_fails_closed(repo: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """Check the selected worktree's own index, including after rejecting a foreign one."""
    root = _committed_worktree(repo, linked=mode == "fallback")
    monkeypatch.chdir(root)
    path = _exceptions(root)
    index = _hook_git_dir().resolve() / "index"
    index.replace(index.parent / "index.moved")
    if mode == "fallback":
        monkeypatch.setenv("GIT_INDEX_FILE", str(repo / ".git/index"))
    run = _run_discovery() if mode == "discovery" else _run_files(path)
    assert run.returncode == 1, run.stdout
    assert f"missing index file {index}" in run.stderr
    assert ("using its default index" in run.stderr) == (mode == "fallback")


def test_empty_default_index_is_valid(repo: Path) -> None:
    """A real index with no entries suffices for a config with no evidence."""
    subprocess.run(["git", "-C", repo, "read-tree", "--empty"], check=True)
    run = _run_files(_exceptions(repo))
    assert run.returncode == 0, run.stderr


@pytest.mark.parametrize("foreign", [False, True], ids=["same-root", "other-root"])
def test_discovered_config_symlink_stays_in_repository(
    repo: Path, monkeypatch: pytest.MonkeyPatch, foreign: bool
) -> None:
    """Only explicit file arguments can select a config in a different repository."""
    target = _committed_worktree(repo, linked=foreign)
    link = repo / "osv-scanner.toml"
    config = _exceptions(target / "nested", ("GHSA-a", "Evidence: source.py. Trigger: a fix."))
    link.symlink_to(config if foreign else config.relative_to(repo))
    (repo / "uv.lock").touch()
    monkeypatch.chdir(repo)
    subprocess.run(["git", "-C", target, "add", "nested"], check=True)
    subprocess.run(["git", "add", link, "uv.lock"], check=True)
    explicit = _run_files(link)
    assert explicit.returncode == 0, explicit.stderr
    run = _run_discovery()
    if foreign:
        assert run.returncode == 1, run.stdout
        assert str(target) in run.stderr and str(repo) in run.stderr
    else:
        assert run.returncode == 0, run.stderr
        assert "2 files, 0 errors" in run.stdout


def test_discovery_ignores_a_foreign_index(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A foreign index cannot hide a staged config from no-argument discovery."""
    # Both indexes list a valid root config, so using the wrong one would pass.
    _exceptions(repo)
    subprocess.run(["git", "-C", repo, "add", "osv-scanner.toml"], check=True)
    other = repo.parent / "other"
    subprocess.run(["git", "init", "-q", other], check=True)
    monkeypatch.chdir(other)
    _exceptions(other)
    (other / "x").mkdir()
    (other / "x/osv-scanner.toml").write_text("[broken")
    subprocess.run(["git", "add", "osv-scanner.toml", "uv.lock", "x/osv-scanner.toml"], check=True)
    monkeypatch.delenv("CHECK_OSV_API", raising=False)
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo / ".git/index"))
    run = subprocess.run(["bash", REPO_ROOT / "scripts/check-osv-config.sh"], capture_output=True, text=True)
    assert run.returncode == 1, run.stdout
    assert "x/osv-scanner.toml: does not parse" in run.stderr
    assert run.stderr.count("using its default index") == 1


def test_missing_hook_index_fails_closed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Even a config with no exceptions must not pass with a missing hook index."""
    monkeypatch.chdir(repo)
    monkeypatch.setenv("GIT_INDEX_FILE", ".git/missing-index")
    run = _run_files(_exceptions(repo))
    assert run.returncode == 1, run.stdout
    assert "missing-index" in run.stderr


def test_evidence_uses_an_index_nested_inside_its_git_directory(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An alternate index below a relocated Git directory still belongs to that root from outside it."""
    git_dir = repo / ".git"
    target = git_dir.replace(repo.parent / "metadata")
    git_dir.symlink_to(target)
    (target / "indexes").mkdir()
    monkeypatch.setenv("GIT_INDEX_FILE", str(git_dir / "indexes/partial"))
    subprocess.run(["git", "-C", repo, "read-tree", "--empty"], check=True)
    path = _exceptions(repo, ("GHSA-a", "Evidence: source.py. Trigger: a fix."))
    errors = _check_file(path)
    assert len(errors) == 1 and "'source.py' must be a tracked file" in errors[0]


@pytest.mark.parametrize("alternate", [False, True], ids=["default", "alternate"])
@pytest.mark.parametrize("hook_in_linked", [True, False], ids=["linked-to-main", "main-to-linked"])
@pytest.mark.parametrize("evidence", ["hook.py", "config.py"])
def test_evidence_ignores_another_worktrees_index(
    repo: Path, monkeypatch: pytest.MonkeyPatch, hook_in_linked: bool, evidence: str, alternate: bool
) -> None:
    """Each worktree can justify evidence only with its own index, even under a shared .git."""
    linked = _committed_worktree(repo, linked=True)
    hook, config = (linked, repo) if hook_in_linked else (repo, linked)
    (hook / "hook.py").touch()
    (config / "hook.py").touch()
    (config / "config.py").touch()
    subprocess.run(["git", "-C", config, "add", "config.py"], check=True)
    monkeypatch.chdir(hook)
    index = repo.parent / "alternate-index" if alternate else _hook_git_dir() / "index"
    monkeypatch.setenv("GIT_INDEX_FILE", str(index))
    subprocess.run(["git", "add", "hook.py"], check=True)
    own_path = _exceptions(hook / "nested", ("GHSA-a", "Evidence: hook.py. Trigger: a fix."))
    path = _exceptions(config / "nested", ("GHSA-a", f"Evidence: {evidence}. Trigger: a fix."))
    run = _run_files(own_path, path)
    assert str(own_path) not in run.stderr
    if evidence == "hook.py":
        assert run.returncode == 1, run.stdout
        assert str(path) in run.stderr
        assert "'hook.py' must be a tracked file" in run.stderr
    else:
        assert run.returncode == 0, run.stderr
    assert run.stderr.count("using its default index") == 1


def test_evidence_preserves_a_trailing_newline_in_the_git_directory(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlinked Git directory can end in a newline that belongs to the path."""
    git_dir = repo / ".git"
    target = git_dir.replace(repo.parent / "metadata\n")
    git_dir.symlink_to(target)
    monkeypatch.setenv("GIT_INDEX_FILE", str(git_dir / "next-index-1.lock"))
    subprocess.run(["git", "-C", repo, "read-tree", "--empty"], check=True)
    path = _exceptions(repo, ("GHSA-a", "Evidence: source.py. Trigger: a fix."))
    errors = _check_file(path)
    assert len(errors) == 1 and "'source.py' must be a tracked file" in errors[0]


@pytest.mark.parametrize("via_symlink", [False, True])
def test_evidence_ignores_a_foreign_index(repo: Path, monkeypatch: pytest.MonkeyPatch, via_symlink: bool) -> None:
    """Report and ignore foreign indexes, including symlinks inside the Git directory."""
    other = repo.parent / "other"
    subprocess.run(["git", "init", "-q", other], check=True)
    (other / "other.py").touch()
    subprocess.run(["git", "-C", other, "add", "other.py"], check=True)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    index = other / ".git" / "index"
    if via_symlink:
        link = repo / ".git" / "foreign-index"
        link.symlink_to(index)
        index = link
    monkeypatch.setenv("GIT_INDEX_FILE", str(index))
    path = _exceptions(repo / "nested", ("GHSA-a", "Evidence: source.py. Trigger: a fix."))
    run = _run_files(path)
    assert run.returncode == 0, run.stderr
    # The fallback to the default index is named, not silent.
    assert "is not in the git directory of" in run.stderr


def test_all_tracked_osv_configs_pass() -> None:
    """Validate all tracked config files together in one offline run."""
    files = subprocess.run(
        ["git", "ls-files", "-z", "*osv-scanner.toml"], cwd=REPO_ROOT, text=True, capture_output=True, check=True
    ).stdout
    paths = [REPO_ROOT / name for name in files.split("\0") if name]
    assert paths
    run = _run_files(*paths)
    assert run.returncode == 0, run.stderr
    assert f"{len(paths)} files, 0 errors" in run.stdout


@dataclass
class TriggerCheck:
    errors: list[str]
    unchecked: list[str]


def _check(path: Path, records: dict[str, dict | None]) -> TriggerCheck:
    """Check triggers using only the supplied advisory records."""
    unchecked: list[str] = []
    errors = check_mod.check_triggers(check_mod.Config.from_disk(path), lambda vid: records[vid], unchecked)
    return TriggerCheck(errors=errors, unchecked=unchecked)


def test_a_trigger_past_the_fix_fails(tmp_path: Path) -> None:
    """The reviewed case: fixed in 4.0.9, trigger waits for 4.2.1."""
    path = _exceptions(
        tmp_path, ("GHSA-a", "capped by litellm. Trigger: a litellm release that allows filelock>=4.2.1.")
    )
    result = _check(path, {"GHSA-a": _record(["4.0.9"])})
    assert len(result.errors) == 1 and "GHSA-a" in result.errors[0] and "4.0.9" in result.errors[0]


def test_fixed_versions_groups_release_ranges_by_package() -> None:
    """Combine repeated packages and ignore GIT commit hashes."""
    record = _record(["4.0.9"], ["3.20.4"])
    other = _record(["2.1.0"], ["deadbeef"], package="@scope/other")
    other["affected"][0]["ranges"][0]["type"] = "SEMVER"
    other["affected"][1]["ranges"][0]["type"] = "GIT"
    record["affected"].extend(other["affected"])
    assert check_mod.fixed_versions(record) == {"filelock": {"4.0.9", "3.20.4"}, "@scope/other": {"2.1.0"}}


@pytest.mark.parametrize(
    "reason",
    [
        "FILELOCK capped. Trigger: upgrade to 2.1.0.",
        "Trigger: FileLock 2.1.0.",
        "filelock capped by lock. Trigger: filelock>=2.1.0",
    ],
)
def test_another_packages_fix_does_not_count(tmp_path: Path, reason: str) -> None:
    """Prefer a package in the trigger even when the reason also names another one."""
    path = _exceptions(tmp_path, ("GHSA-a", reason))
    record = _record(["4.0.9"])
    record["affected"].extend(_record(["2.1.0"], package="lock")["affected"])
    result = _check(path, {"GHSA-a": record})
    assert len(result.errors) == 1
    assert "filelock" in result.errors[0] and "4.0.9" in result.errors[0] and "2.1.0" not in result.errors[0]


def test_version_only_trigger_uses_the_package_in_the_reason(tmp_path: Path) -> None:
    """A sentence-ending period still leaves the package name intact."""
    path = _exceptions(tmp_path, ("GHSA-a", "capped by lock. Trigger: 2.1.0"))
    record = _record(["4.0.9"])
    record["affected"].extend(_record(["2.1.0"], package="lock")["affected"])
    assert _check(path, {"GHSA-a": record}).errors == []


@pytest.mark.parametrize("package", ["@scope/foo", "@foo", "bar.foo", "bar-foo", "foo/bar", "foo.bar", "foo-bar"])
def test_package_segments_cannot_supply_a_fix(tmp_path: Path, package: str) -> None:
    """Only the complete package name can supply a fix for this trigger."""
    path = _exceptions(tmp_path, ("GHSA-a", f"Trigger: {package}>=4.0.9"))
    record = _record(["4.0.9"], package="foo")
    record["affected"].extend(_record(["2.1.0"], package=package)["affected"])
    result = _check(path, {"GHSA-a": record})
    assert len(result.errors) == 1
    assert f"{package}: 2.1.0" in result.errors[0] and "4.0.9" not in result.errors[0]


def test_plain_package_name_restricts_the_fix(tmp_path: Path) -> None:
    """A standalone foo must exclude another package's fix."""
    path = _exceptions(tmp_path, ("GHSA-a", "capped by foo. Trigger: 2.1.0"))
    record = _record(["4.0.9"], package="foo")
    record["affected"].extend(_record(["2.1.0"], package="foo.bar")["affected"])
    result = _check(path, {"GHSA-a": record})
    assert len(result.errors) == 1 and "foo: 4.0.9" in result.errors[0]


def test_no_whole_package_name_allows_any_fix(tmp_path: Path) -> None:
    """Neither an embedded name nor a regex wildcard should restrict the fallback."""
    path = _exceptions(tmp_path, ("GHSA-a", "filelocker and aXb capped. Trigger: upgrade to 2.1.0."))
    record = _record(["4.0.9"], package="lock")
    record["affected"].extend(_record(["1.0.1"], package="a.b")["affected"])
    record["affected"].extend(_record(["2.1.0"], package="other")["affected"])
    assert _check(path, {"GHSA-a": record}).errors == []


def test_a_named_package_without_a_fix_cannot_borrow_one(tmp_path: Path) -> None:
    """A scoped name still restricts the check when only another package has a fix."""
    path = _exceptions(tmp_path, ("GHSA-a", "@scope/pkg capped. Trigger: upgrade to 2.1.0."))
    record = _record([], package="@scope/pkg")
    record["affected"].extend(_record(["2.1.0"], package="other")["affected"])
    result = _check(path, {"GHSA-a": record})
    assert len(result.errors) == 1 and "@scope/pkg" in result.errors[0]


def test_unmatched_trigger_lists_each_packages_fixes(tmp_path: Path) -> None:
    """Without a package in the reason, diagnostics must identify all choices."""
    path = _exceptions(tmp_path, ("GHSA-a", "Trigger: upgrade to 9.0.0."))
    record = _record(["4.0.9"])
    record["affected"].extend(_record(["2.1.0"], package="other")["affected"])
    result = _check(path, {"GHSA-a": record})
    assert len(result.errors) == 1
    assert "filelock: 4.0.9" in result.errors[0] and "other: 2.1.0" in result.errors[0]


def test_trigger_check_documents_its_wording_limit(tmp_path: Path) -> None:
    """Mentioning the fix meets the documented floor even if the condition waits longer."""
    path = _exceptions(tmp_path, ("GHSA-a", "Trigger: skip filelock 4.0.9 and wait for 4.2.1."))
    assert _check(path, {"GHSA-a": _record(["4.0.9"])}).errors == []
    description = " ".join(check_mod.__doc__.split())
    assert "floor" in description and "does not parse" in description


@pytest.mark.parametrize(
    "trigger",
    [
        "a litellm release that allows filelock>=4.0.9.",  # sentence ends right after the version
        "upgrade to 4.0.9. Then remove the exception.",
        "filelock 4.0.9 or later, or litellm dropping it",
        "the 3.x backport (3.20.4) or 4.0.9",
        ">=4.0.9",
        "(4.0.9)",
        "glob 4.0.9",
        "4.0.9",
        "4.0.9.",
        "4.0.9,",
        "-4.0.9",
        "+4.0.9",
    ],
)
def test_a_trigger_naming_a_fixed_version_passes(tmp_path: Path, trigger: str) -> None:
    """A fixed release may end a sentence or appear alongside another release."""
    path = _exceptions(tmp_path, ("GHSA-a", f"capped. Trigger: {trigger}"))
    result = _check(path, {"GHSA-a": _record(["4.0.9"], ["3.20.4"])})
    assert result.errors == []


@pytest.mark.parametrize(
    "trigger",
    [
        "filelock>=14.0.9",
        "filelock>=4.0.90",
        "filelock>=4.0.9-rc1",
        "4.0.9.1",
        "4.0.9.post1",
        "4.0.9.rc1",
        "0.4.0.9",
        "upgrade to 1.0.0-4.0.9",
        "upgrade to 1.0.0+4.0.9",
    ],
)
def test_a_longer_version_does_not_count_as_the_fixed_one(tmp_path: Path, trigger: str) -> None:
    """Reject prefixes, suffixes and dotted extensions of the fixed release."""
    path = _exceptions(tmp_path, ("GHSA-a", f"capped. Trigger: {trigger}"))
    result = _check(path, {"GHSA-a": _record(["4.0.9"])})
    assert len(result.errors) == 1


def test_the_version_must_be_in_the_trigger_not_elsewhere_in_the_reason(tmp_path: Path) -> None:
    path = _exceptions(tmp_path, ("GHSA-a", "fixed only in 4.0.9, capped. Trigger: a litellm release."))
    result = _check(path, {"GHSA-a": _record(["4.0.9"])})
    assert len(result.errors) == 1


def test_an_advisory_without_a_fix_needs_no_version(tmp_path: Path) -> None:
    path = _exceptions(tmp_path, ("GHSA-a", "unfixed. Trigger: an orjson release that fixes it."))
    result = _check(path, {"GHSA-a": _record([])})
    assert result.errors == [] and result.unchecked == []


def test_an_id_osv_does_not_serve_is_listed_not_passed_silently(tmp_path: Path) -> None:
    path = _exceptions(tmp_path, ("GHSA-a", "unreviewed. Trigger: a release."))
    result = _check(path, {"GHSA-a": None})
    assert result.errors == [] and result.unchecked == [f"{path}: GHSA-a"]


def _osv_api_args(repo: Path, *configs: Path) -> list[str]:
    """Supply the fixture's real Git tree while stubbing OSV in this process."""
    tree = subprocess.run(["git", "-C", repo, "write-tree"], capture_output=True, text=True, check=True).stdout.strip()
    listing = repo / "listing"
    listing.write_bytes(
        subprocess.run(["git", "-C", repo, "ls-tree", "-r", "-z", tree], capture_output=True, check=True).stdout
    )
    tree_args = ["--tree", str(repo), str(listing), os.devnull]
    return [str(CHECKER_PATH), "--osv-api", *tree_args, *(str(path) for path in configs)]


def test_main_fetches_once_per_id_per_run(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reuse records and 404s across files while checking each trigger independently."""
    other = repo / "nested"
    missing = ("GHSA-b", "Evidence: source.py. Trigger: review.")
    first = _exceptions(repo, ("GHSA-a", "Evidence: source.py. Trigger: filelock 4.0.9"), missing)
    second = _exceptions(other, ("GHSA-a", "Evidence: source.py. Trigger: filelock 4.2.1"), missing)
    records = {"GHSA-a": _record(["4.0.9"]), "GHSA-b": None}
    fetch = Mock(side_effect=lambda vid: records[vid])
    monkeypatch.setattr(check_mod, "fetch_osv", fetch)
    monkeypatch.setattr("sys.argv", _osv_api_args(repo, first, second))
    for _ in range(2):
        assert check_mod.main() == 1
        output = capsys.readouterr()
        assert str(second) in output.err and str(first) not in output.err
        assert "2 files, 1 errors" in output.out
        assert output.out.count("GHSA-b: not served") == 2
    assert fetch.call_args_list == [call("GHSA-a"), call("GHSA-b")] * 2


def test_main_limits_distinct_lookups_across_files(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """At the cap a repeat is free, but the next distinct ID must fail before fetching."""
    other = repo / "nested"
    entries = [(f"GHSA-{n}", "Evidence: source.py. Trigger: review.") for n in range(201)]
    first = _exceptions(repo, *entries[:200])
    second = _exceptions(other, entries[0], entries[200])
    fetch = Mock(return_value=None)
    monkeypatch.setattr(check_mod, "fetch_osv", fetch)
    monkeypatch.setattr("sys.argv", _osv_api_args(repo, first, second))
    status = check_mod.main()
    output = capsys.readouterr()
    assert status == 1
    assert "2 files, 1 errors" in output.out
    assert "OSV lookup limit of 200" in output.err
    assert f"{second}: GHSA-0: not served" in output.out
    assert fetch.call_args_list == [call(vid) for vid, _ in entries[:200]]


@pytest.fixture
def https(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Replace the HTTPS constructor and record backoff without network access or delays."""
    constructor = Mock()
    monkeypatch.setattr(check_mod.http.client, "HTTPSConnection", constructor)
    monkeypatch.setattr(check_mod.time, "sleep", Mock())
    return constructor


def _response(status: int) -> Mock:
    """Serve a JSON record on success and no usable body on error."""
    return Mock(status=status, read=Mock(return_value=b'{"affected": []}' if status == 200 else b""))


@pytest.mark.parametrize("vid", ["", ".", "..", "GHSA-a/b", "GHSA-ä", "GHSA-a?x", "GHSA-a\n", "GHSA-%2F"])
def test_fetch_rejects_invalid_ids_before_connecting(https: Mock, vid: str) -> None:
    """Only a single advisory ID can occupy the request path segment."""
    with pytest.raises(ValueError, match="Invalid OSV ID"):
        check_mod.fetch_osv(vid)
    assert https.call_args_list == []


def test_fetch_quotes_the_id(https: Mock) -> None:
    """Send only an escaped path to the fixed OSV host."""
    connection = https.return_value
    connection.getresponse.return_value = _response(200)
    assert check_mod.fetch_osv("RHSA-2026:ab_1.2") == {"affected": []}
    assert https.call_args_list == [call("api.osv.dev", timeout=30, context=check_mod._TLS)]
    assert connection.request.call_args_list == [call("GET", "/v1/vulns/RHSA-2026%3Aab_1.2")]
    assert connection.close.call_args_list == [call()]


def test_fetch_maps_404_to_none(https: Mock) -> None:
    """An unserved advisory is not retried."""
    https.return_value.getresponse.return_value = _response(404)
    assert check_mod.fetch_osv("GHSA-a") is None
    assert check_mod.time.sleep.call_args_list == []


@pytest.mark.parametrize("first", [_response(429), _response(503), TimeoutError("timeout"), HTTPException("dropped")])
def test_fetch_retries_a_transient_failure(https: Mock, first: Mock | OSError | HTTPException) -> None:
    """Close each attempt and retry a transient status or transport failure after backoff."""
    connection = https.return_value
    connection.getresponse.side_effect = [first, _response(200)]
    assert check_mod.fetch_osv("GHSA-a") == {"affected": []}
    assert connection.request.call_args_list == [call("GET", "/v1/vulns/GHSA-a")] * 2
    assert connection.close.call_args_list == [call(), call()]
    assert check_mod.time.sleep.call_args_list == [call(2.0)]


@pytest.mark.parametrize("failure,cause", [(_response(500), "HTTP 500"), (OSError("reset"), "reset")])
def test_fetch_gives_up_after_the_last_attempt_naming_the_id(https: Mock, failure: Mock | OSError, cause: str) -> None:
    """Report the final cause with the ID and never sleep after the last attempt."""
    https.return_value.getresponse.side_effect = [failure] * 3
    with pytest.raises(RuntimeError, match=f"GHSA-a.*{cause}"):
        check_mod.fetch_osv("GHSA-a")
    assert https.call_args_list == [call("api.osv.dev", timeout=30, context=check_mod._TLS)] * 3
    assert check_mod.time.sleep.call_args_list == [call(2.0), call(4.0)]


@pytest.mark.parametrize("status", [302, 400])
def test_fetch_does_not_retry_or_follow_a_redirect(https: Mock, status: int) -> None:
    """Fail immediately for redirects and permanent client errors."""
    https.return_value.getresponse.return_value = _response(status)
    with pytest.raises(RuntimeError, match=f"HTTP {status}"):
        check_mod.fetch_osv("GHSA-a")
    assert check_mod.time.sleep.call_args_list == []


def test_the_wrapper_runs_offline_without_the_flag() -> None:
    """Local hooks run the wrapper with no CHECK_OSV_API: the flag array is empty, and the
    run must neither need the network nor abort on that empty array under set -u."""
    env = {k: v for k, v in os.environ.items() if k != "CHECK_OSV_API"}
    run = subprocess.run(
        ["bash", "scripts/check-osv-config.sh"], cwd=REPO_ROOT, env=env, capture_output=True, text=True
    )
    assert run.returncode == 0, run.stderr
    assert "OSV does not serve" not in run.stdout + run.stderr


def test_the_wrapper_expands_the_flags_safely_for_old_bash() -> None:
    """bash before 4.4 (macOS ships 3.2) aborts on "${flags[@]}" when the array is empty
    under set -u; the ${flags[@]+...} form expands to nothing instead. No bash 3.2 here to
    run it, so pin the form."""
    script = (REPO_ROOT / "scripts" / "check-osv-config.sh").read_text()
    line = next(ln for ln in script.splitlines() if ln.startswith('"$python" "${args[@]}"'))
    assert line.rstrip().endswith('${flags[@]+"${flags[@]}"} -- "$@"')


def test_fetch_verifies_certificate_and_hostname() -> None:
    """The context handed to HTTPSConnection checks the chain and the hostname."""
    assert check_mod._TLS.verify_mode == ssl.CERT_REQUIRED
    assert check_mod._TLS.check_hostname is True
