#!/usr/bin/env bash
# Feed check-osv-config.py the osv-scanner.toml files git knows about.
#
#   check-osv-config.sh            check every tracked exception file
#                                  (CHECK_OSV_API=1: also against OSV)
#   check-osv-config.sh BASE [HEAD]
#                                  fail on gated paths HEAD (default: the
#                                  checkout) changed since its merge base with
#                                  BASE, unless OSV_EXCEPTION_APPROVED=1 (the
#                                  osv-exception-approval workflow runs the
#                                  same check from the base branch in CI)
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

# The checker needs Python 3.11+ (tomllib). Prefer the uv environment that
# scripts/hooks/lint.sh syncs; CI runners carry a new enough python3.
python=python3
if [[ -x .venv/bin/python ]]; then
    python=.venv/bin/python
fi

if [[ $# -eq 0 ]]; then
    # Without -r, xargs runs the check once even with no input, and the check
    # fails when it is given no file.
    # CHECK_OSV_API=1 (set in CI) also checks each trigger against OSV's
    # fixed versions; that needs the network, so local hooks leave it off.
    flags=()
    if [[ "${CHECK_OSV_API:-0}" == 1 ]]; then
        flags=(--osv-api)
    fi
    # ${flags[@]+...} rather than "${flags[@]}": bash before 4.4 (macOS ships
    # 3.2) aborts on an empty array expanded under set -u.
    git ls-files -z -- osv-scanner.toml '**/osv-scanner.toml' | xargs -0 "$python" scripts/check-osv-config.py ${flags[@]+"${flags[@]}"}
else
    # --no-renames lists a renamed file under both names. pipefail turns a
    # failed diff into a failed check instead of an empty, passing list.
    git diff --no-renames --name-only "$1...${2:-HEAD}" | "$python" scripts/check-osv-config.py --changed
fi
