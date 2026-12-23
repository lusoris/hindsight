#!/usr/bin/env bash
# Feed check-osv-config.py the osv-scanner.toml files git knows about.
#
#   check-osv-config.sh            check every exception file as staged, so the
#                                  result is that of a clean checkout of the
#                                  next commit (CHECK_OSV_API=1: also against
#                                  OSV)
#   check-osv-config.sh --files FILE...
#                                  check specific configs as they are on disk,
#                                  even across worktrees; the files they name as
#                                  evidence must still be staged
#   check-osv-config.sh BASE [HEAD]
#                                  fail on gated paths HEAD (default: the
#                                  checkout) changed since its merge base with
#                                  BASE, unless OSV_EXCEPTION_APPROVED=1 (the
#                                  osv-exception-approval workflow runs the
#                                  same check from the base branch in CI)
set -euo pipefail

# A local "git replace" changes what Git shows here, not what a commit holds.
export GIT_NO_REPLACE_OBJECTS=1

scripts=$(cd "$(dirname "$0")" && pwd -P)
checker=$scripts/check-osv-config.py

# The checker needs Python 3.11+ (tomllib). Prefer the uv environment that
# scripts/hooks/lint.sh syncs; CI runners carry a new enough python3.
python=python3
if [[ -x "$scripts/../.venv/bin/python" ]]; then
    python=$scripts/../.venv/bin/python
fi

if [[ $# -gt 0 && $1 != --files ]]; then
    # --no-renames lists a renamed file under both names. pipefail turns a
    # failed diff into a failed check instead of an empty, passing list. -z keeps
    # git from quoting unusual names, which the gate's pattern would not match.
    cd "$(git rev-parse --show-toplevel)"
    git diff --no-renames --name-only -z "$1...${2:-HEAD}" | "$python" "$checker" --changed
    exit
fi

# Remove only Git's line terminator. The directory itself may end in a newline.
resolve_git_path() {
    "$python" -c 'from pathlib import Path; import os, sys
path = os.fsdecode(sys.stdin.buffer.read().removesuffix(b"\n"))
print(Path(path).resolve(), end="\0")'
}

# Capture the invoking Git directory and index before changing directories or
# clearing the hook environment. Either path may follow symlinks.
tmp=$(mktemp -d)
# Keep cleanup anchored if TMPDIR was relative and discovery changes directory.
tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "$tmp"' EXIT
hook_index=
hook_git_dir=
hook_root=
paired_git_dir=
if [[ -n ${GIT_INDEX_FILE:-} ]]; then
    # An explicit GIT_DIR still identifies the owner outside GIT_WORK_TREE.
    if [[ -n ${GIT_DIR:-} || $(git rev-parse --is-inside-work-tree 2>/dev/null) == true ]]; then
        git rev-parse --absolute-git-dir | resolve_git_path > "$tmp/hook-git-dir"
        IFS= read -r -d '' hook_git_dir < "$tmp/hook-git-dir"
        # Git resolves a relative index from the root inside the worktree,
        # and from the caller's directory outside it.
        git rev-parse --path-format=absolute --git-path index | resolve_git_path > "$tmp/hook-index"
    else
        printf '%s\n' "$GIT_INDEX_FILE" | resolve_git_path > "$tmp/hook-index"
    fi
    IFS= read -r -d '' hook_index < "$tmp/hook-index"
fi
# With only GIT_DIR set, --show-toplevel names the current directory.
# Capture an explicit worktree once for discovery and index ownership.
if [[ -n ${GIT_WORK_TREE:-} && ( $# -eq 0 || -n $hook_git_dir ) ]]; then
    git rev-parse --show-toplevel | resolve_git_path > "$tmp/hook-root"
    IFS= read -r -d '' hook_root < "$tmp/hook-root"
    # A caller that names both may pair a worktree with a Git directory that
    # its files do not lead to, so discovery must not look for another one.
    if [[ $# -eq 0 && -n ${GIT_DIR:-} ]]; then
        git rev-parse --absolute-git-dir | resolve_git_path > "$tmp/paired-git-dir"
        IFS= read -r -d '' paired_git_dir < "$tmp/paired-git-dir"
    fi
fi
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE

# The nearest Git directory owns the index. A linked worktree's Git directory
# is itself nested inside the main worktree's, so stop at the first match.
index_git_dir=
candidate=$hook_index
while [[ -n $candidate && $candidate != / ]]; do
    candidate=${candidate%/*}
    candidate=${candidate:-/}
    if git rev-parse --resolve-git-dir "$candidate" >/dev/null 2>&1; then
        index_git_dir=$candidate
        break
    fi
done

if [[ -n $hook_index && -z $index_git_dir && -z $hook_git_dir ]]; then
    echo "check-osv-config: cannot determine the owner of GIT_INDEX_FILE $hook_index" >&2
    exit 1
fi

# Set git_dir and index for a worktree.
select_index() {
    unset GIT_INDEX_FILE
    git_dir=$paired_git_dir
    if [[ -z $git_dir ]]; then
        git -C "$1" rev-parse --absolute-git-dir | resolve_git_path > "$tmp/git-dir"
        IFS= read -r -d '' git_dir < "$tmp/git-dir"
    fi
    if [[ -n $hook_index ]]; then
        # An index outside every Git directory belongs to the Git directory that
        # GIT_DIR names or, without GIT_DIR, to that of the current directory.
        # Its paths start at GIT_WORK_TREE, so a different root cannot use it.
        if [[ ${index_git_dir:-$hook_git_dir} == "$git_dir" &&
            ( -n $index_git_dir || ${hook_root:-$1} == "$1" ) ]]; then
            export GIT_INDEX_FILE=$hook_index
        else
            echo "check-osv-config: GIT_INDEX_FILE $hook_index is not in the git directory of $1;" \
                "using its default index" >&2
        fi
    fi
    # Git treats a missing index as an empty listing, even after fallback.
    index=${GIT_INDEX_FILE:-$git_dir/index}
    if [[ ! -f $index ]]; then
        echo "check-osv-config: missing index file $index" >&2
        exit 1
    fi
}

# Write out what the next commit of a worktree would contain. git builds that
# tree itself, so files announced with "git add -N" are missing from it whatever
# their other index flags say, and nothing on disk can stand in for staged
# content. A copy of the index keeps the original unlocked and unchanged, and a
# temporary object store that only reads from the repository's own one takes the
# new tree, so a read-only repository can be checked too. With a split index git
# would still put a new shared part next to the original one, so that is off here.
# What stays is the refreshed timestamp of that original, as after any git read.
args=("$checker")
objects=$tmp/objects
mkdir -p "$objects/info"
add_tree() {
    local tree store listing=$tmp/tree-${#args[@]} blobs=$tmp/blobs-${#args[@]}
    select_index "$1"
    git --git-dir="$git_dir" rev-parse --path-format=absolute --git-path objects |
        resolve_git_path > "$tmp/store"
    IFS= read -r -d '' store < "$tmp/store"
    # Git reads a quoted line with C escapes, so any directory name fits.
    store=${store//\\/\\\\}
    store=${store//\"/\\\"}
    printf '"%s"\n' "${store//$'\n'/\\n}" > "$objects/info/alternates"
    if ! cp -- "$index" "$tmp/index" ||
        ! tree=$(GIT_INDEX_FILE=$tmp/index GIT_OBJECT_DIRECTORY=$objects \
            git --git-dir="$git_dir" -c core.splitIndex=false write-tree) ||
        ! GIT_OBJECT_DIRECTORY=$objects git --git-dir="$git_dir" ls-tree -r -z --full-tree "$tree" > "$listing" ||
        ! "$python" "$checker" --needed-blobs "$listing" > "$tmp/ids" ||
        ! git --git-dir="$git_dir" cat-file --batch < "$tmp/ids" > "$blobs"; then
        echo "check-osv-config: cannot list tracked Evidence: paths in $1" >&2
        exit 1
    fi
    args+=(--tree "$1" "$listing" "$blobs")
}

if [[ $# -eq 0 ]]; then
    if [[ -z $hook_root ]]; then
        git rev-parse --show-toplevel | resolve_git_path > "$tmp/root"
        IFS= read -r -d '' hook_root < "$tmp/root"
    fi
    add_tree "$hook_root"
    args+=(--staged)
else
    shift
    # Use the same nearest-.git rule for discovery and validation. Finish each
    # listing before invoking the checker so a Git failure cannot pass partial data.
    "$python" "$checker" --roots -- "$@" > "$tmp/roots"
    while IFS= read -r -d '' worktree; do
        add_tree "$worktree"
    done < "$tmp/roots"
fi

# CI checks advisory triggers too. Bash before 4.4 aborts on an empty
# "${flags[@]}" under set -u, so expand the optional flag only when set.
flags=()
if [[ "${CHECK_OSV_API:-0}" == 1 ]]; then
    flags=(--osv-api)
fi
"$python" "${args[@]}" ${flags[@]+"${flags[@]}"} -- "$@"
