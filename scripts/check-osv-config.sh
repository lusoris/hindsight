#!/usr/bin/env bash
# Feed check-osv-config.py the osv-scanner.toml files git knows about.
#
#   check-osv-config.sh            check every tracked exception file
#                                  (CHECK_OSV_API=1: also against OSV)
#   check-osv-config.sh --files FILE...
#                                  check specific configs, even across worktrees
#   check-osv-config.sh BASE [HEAD]
#                                  fail on gated paths HEAD (default: the
#                                  checkout) changed since its merge base with
#                                  BASE, unless OSV_EXCEPTION_APPROVED=1 (the
#                                  osv-exception-approval workflow runs the
#                                  same check from the base branch in CI)
set -euo pipefail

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
    # failed diff into a failed check instead of an empty, passing list.
    cd "$(git rev-parse --show-toplevel)"
    git diff --no-renames --name-only "$1...${2:-HEAD}" | "$python" "$checker" --changed
    exit
fi

# Remove only Git's line terminator. The directory itself may end in a newline.
resolve_git_path() {
    "$python" -c 'from pathlib import Path; import os, sys
path = os.fsdecode(sys.stdin.buffer.read().removesuffix(b"\n"))
print(Path(path).resolve(), end="\0")'
}

# Print the NUL-terminated names in the first file that the second does not list.
drop_names() {
    "$python" -c 'from pathlib import Path; import sys
names, dropped = (Path(arg).read_bytes().split(b"\0") for arg in sys.argv[1:])
sys.stdout.buffer.write(b"".join(name + b"\0" for name in names if name and name not in dropped))' "$1" "$2"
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

root=
selected_root=
select_index() {
    local git_dir index
    if [[ $selected_root == "$1" ]]; then
        return
    fi
    selected_root=$1
    unset GIT_INDEX_FILE
    git -C "$1" rev-parse --absolute-git-dir | resolve_git_path > "$tmp/git-dir"
    IFS= read -r -d '' git_dir < "$tmp/git-dir"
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

if [[ $# -eq 0 ]]; then
    root=$hook_root
    if [[ -z $root ]]; then
        git rev-parse --show-toplevel | resolve_git_path > "$tmp/root"
        IFS= read -r -d '' root < "$tmp/root"
    fi
    cd "$root"
    select_index "$root"
    git ls-files -z -- osv-scanner.toml '**/osv-scanner.toml' > "$tmp/configs"
    while IFS= read -r -d '' file; do
        set -- "$@" "$file"
    done < "$tmp/configs"
else
    shift
fi

# Use the same nearest-.git rule for discovery and validation. Finish each
# listing before invoking the checker so a Git failure cannot pass partial data.
"$python" "$checker" --roots -- "$@" > "$tmp/roots"
args=("$checker")
while IFS= read -r -d '' worktree; do
    if [[ -n $root && $worktree != "$root" ]]; then
        echo "check-osv-config: discovered config resolves to $worktree outside the repository being checked ($root)" >&2
        exit 1
    fi
    select_index "$worktree"
    listing=$tmp/index-${#args[@]}
    # ls-files also names files marked with "git add -N", which the next commit
    # will not contain. diff-files reports exactly those as added, so drop them.
    if ! git -C "$worktree" ls-files -z > "$tmp/index-names" ||
        ! git -C "$worktree" diff-files --diff-filter=A --name-only -z > "$tmp/intent-to-add" ||
        ! drop_names "$tmp/index-names" "$tmp/intent-to-add" > "$listing"; then
        echo "check-osv-config: cannot list tracked Evidence: paths in $worktree" >&2
        exit 1
    fi
    args+=(--tracked "$worktree" "$listing")
done < "$tmp/roots"

# CI checks advisory triggers too. Bash before 4.4 aborts on an empty
# "${flags[@]}" under set -u, so expand the optional flag only when set.
flags=()
if [[ "${CHECK_OSV_API:-0}" == 1 ]]; then
    flags=(--osv-api)
fi
"$python" "${args[@]}" ${flags[@]+"${flags[@]}"} -- "$@"
