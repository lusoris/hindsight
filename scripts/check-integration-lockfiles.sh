#!/usr/bin/env bash
#
# Ensures every `hindsight-integrations/*/package-lock.json` resolves its
# dependencies from a public npm registry — not from a monorepo workspace
# symlink, a `file:` URL, or a relative path.
#
# One link is accepted, by name: the stand-in for @opencode/util in
# coding-agents/compat/opencode-util. Git must hold exactly its listed files, so
# `npm ci` finds them in every checkout, the release runner included, and only
# development may use it. Every other link fails.
#
# Why this matters: integrations are published by `.github/workflows/
# release-integration.yml`, which runs `npm ci && npm run build` inside the
# integration directory. If the lockfile points at a workspace path whose
# `dist/` is gitignored and not pre-built in the release runner, tsc fails
# with `Cannot find module '@vectorize-io/...'`.
#
# This bit us once on integrations/openclaw/v0.6.0 — the lockfile had
# @vectorize-io/hindsight-client resolved to ../../hindsight-clients/typescript
# because `npm install` was originally run from the monorepo root, where npm
# silently preferred the workspace even though openclaw isn't itself listed
# in the root `workspaces` array. The test CI job masked it (it pre-builds
# workspace deps), but the release workflow doesn't.
#
# How to fix a flagged lockfile: from inside the integration directory,
#   rm -rf node_modules package-lock.json
#   npm install
# Never run `npm install` from the monorepo root for these integrations.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$ROOT_DIR"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

FAIL=0

shopt -s nullglob
lockfiles=(hindsight-integrations/*/package-lock.json)
shopt -u nullglob

if [[ ${#lockfiles[@]} -eq 0 ]]; then
  echo -e "${YELLOW}[check-integration-lockfiles]${NC} no integration lockfiles found (nothing to check)"
  exit 0
fi

for lockfile in "${lockfiles[@]}"; do
  integration="$(basename "$(dirname "$lockfile")")"

  violations="$(python3 - "$lockfile" <<'PY'
import json, posixpath, subprocess, sys

path = sys.argv[1]

# Lockfile, entry and target of each link that may stay, and the files of its
# package. A new one needs a review: no user may need the package, because a
# published package does not carry the folder.
ACCEPTED_LINKS = {
    (
        "hindsight-integrations/coding-agents/package-lock.json",
        "node_modules/@opencode/util",
        "compat/opencode-util",
    ): {"index.js", "package.json"},
}


def committed_files(folder):
    """Mode of each file that git holds below `folder`, by its path in there."""
    command = ["git", "--literal-pathspecs", "ls-files", "--stage", "-z", "--", folder]
    listing = subprocess.run(command, capture_output=True, check=True, text=True).stdout
    entries = (entry.split("\t", 1) for entry in listing.split("\0") if entry)
    return {posixpath.relpath(file, folder): meta.split()[0] for meta, file in entries}


def is_accepted(name, target):
    """Whether a link is a listed one that a checkout can serve and only development uses."""
    files = ACCEPTED_LINKS.get((path, name, target))
    # npm marks a package `dev` when no runtime dependency leads to it.
    if files is None or data["packages"].get(target, {}).get("dev") is not True:
        return False
    # A checkout holds what git holds. Mode 100644 is a regular file; a symlink
    # (120000) could lead to a file that git does not hold.
    return committed_files(posixpath.join(posixpath.dirname(path), target)) == dict.fromkeys(files, "100644")


with open(path) as f:
    data = json.load(f)

bad = []
for name, info in data.get("packages", {}).items():
    # Only check actual node_modules entries, those below a linked package
    # (compat/x/node_modules/y) included. The root entry is "", and a linked
    # package's own entry is its path, which may hold a folder whose name only
    # ends in node_modules.
    if "node_modules" not in name.split("/")[:-1]:
        continue

    # Ignore optional deps that didn't install (they have no resolved URL
    # and no link path — they're legitimately absent for the current
    # platform).
    if info.get("optional") and "resolved" not in info and "link" not in info:
        continue

    resolved = info.get("resolved", "")
    link = info.get("link")

    if link is True:
        # Workspace symlink, no registry URL. This is the bug that broke
        # the openclaw 0.6.0 release — npm had resolved a registry-ranged
        # dep to a workspace symlink because `npm install` was run from
        # the monorepo root.
        if not is_accepted(name, resolved):
            bad.append(f"{name}: (link=true — workspace symlink)")
    elif not resolved:
        # Empty resolved on a non-link entry shouldn't happen, but flag
        # it anyway rather than silently accepting it.
        bad.append(f"{name}: (no `resolved` URL)")
    elif resolved.startswith("file:"):
        bad.append(f"{name}: {resolved}")
    elif resolved.startswith(("../", "./")):
        bad.append(f"{name}: {resolved}")

if bad:
    print("\n".join(bad))
PY
)"

  if [[ -n "$violations" ]]; then
    echo -e "${RED}[check-integration-lockfiles]${NC} $lockfile resolves dependencies outside the npm registry:"
    echo "$violations" | sed 's/^/    /'
    FAIL=1
  fi
done

if [[ $FAIL -eq 1 ]]; then
  cat >&2 <<'EOF'

How to fix a flagged lockfile: from inside the integration directory,
    rm -rf node_modules package-lock.json
    npm install

Do not run `npm install` from the monorepo root for these integrations
— it silently resolves `@vectorize-io/...` names to the workspace copy
even when the package.json declares a registry version range.
EOF
  exit 1
fi

echo -e "${GREEN}[check-integration-lockfiles]${NC} ✓ ${#lockfiles[@]} integration lockfile(s) resolve cleanly from the npm registry"
