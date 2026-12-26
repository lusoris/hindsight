#!/usr/bin/env bash
# Check that a built wheel's published requirements resolve no forbidden package.
#
# usage: check-published-requirements.sh <wheel> --forbid <package> [--forbid <package>]...
#            --python <version> [--python <version>]...
#
# Resolves the wheel bare and once per declared extra, for each Python version, from an empty
# directory without uv configuration: lockfiles, overrides and exclusions of this repository
# must not hide what a published install pulls in.
#
# Every target is resolved to the newest and to the lowest versions the requirements allow. The
# newest alone would pass a package whose minimum versions still pull in a forbidden dependency,
# which an install into an existing environment can keep. The lowest pass uses wheels only,
# because uv would otherwise build very old source archives just to read their metadata.
#
# Exit codes: 0 no forbidden package, 1 forbidden package found, 2 the check could not run.
#
# This was a Python script that started uv as a child process. Bandit (B404, B603) and Opengrep
# flag that call, and running uv is all the check does, so it is a shell script.
set -euo pipefail

fail() {
  echo "check-published-requirements: error: $*" >&2
  exit 2
}

wheel=""
forbidden=()
pythons=()
while [ $# -gt 0 ]; do
  case "$1" in
    --forbid | --python)
      [ -n "${2:-}" ] || fail "$1 needs a value"
      # uv prints normalized names (PEP 503).
      if [ "$1" = --forbid ]; then
        forbidden+=("$(printf '%s' "$2" | tr '[:upper:]' '[:lower:]' | sed -E 's/[-_.]+/-/g')")
      else
        pythons+=("$2")
      fi
      shift 2
      ;;
    -*) fail "unknown option $1" ;;
    *)
      [ -z "$wheel" ] || fail "more than one wheel given: $wheel and $1"
      wheel="$1"
      shift
      ;;
  esac
done
[ -f "$wheel" ] || fail "wheel file not found: ${wheel:-none given}"
[ ${#forbidden[@]} -gt 0 ] || fail "no --forbid package given"
[ ${#pythons[@]} -gt 0 ] || fail "no --python version given"
command -v uv >/dev/null || fail "uv not found on PATH"

wheel="$(realpath "$wheel")"
metadata="$(unzip -p "$wheel" '*.dist-info/METADATA')" || fail "cannot read METADATA from $wheel"
metadata="${metadata//$'\r'/}"
name="$(sed -n 's/^Name: *//p;/^$/q' <<<"$metadata")"
[ -n "$name" ] || fail "METADATA of $wheel has no Name"
mapfile -t extras < <(sed -n 's/^Provides-Extra: *//p;/^$/q' <<<"$metadata")

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir "$work/empty"
cd "$work/empty"

# These make uv apply overrides, exclusions, constraints, a project or other version limits even
# with --no-config.
unset UV_BUILD_CONSTRAINT UV_CONFIG_FILE UV_CONSTRAINT UV_EXCLUDE UV_EXCLUDE_NEWER UV_OVERRIDE UV_PRERELEASE \
  UV_PROJECT UV_WORKING_DIR

found=0
for python in "${pythons[@]}"; do
  for extra in "" "${extras[@]}"; do
    for resolution in highest lowest; do
      target="$name${extra:+[$extra]}"
      label="$target python=$python resolution=$resolution"
      only_binary=()
      [ "$resolution" = highest ] || only_binary=(--only-binary :all:)
      # --universal: uv otherwise resolves for the machine it runs on, and CI only runs Linux.
      if ! uv pip compile --no-config --no-header --universal --python-version "$python" \
        --resolution "$resolution" "${only_binary[@]}" - \
        <<<"$target @ file://$wheel" >"$work/out" 2>"$work/err"; then
        cat "$work/err" >&2
        fail "uv pip compile failed for $label"
      fi
      grep -q '^[A-Za-z0-9]' "$work/out" || fail "uv pip compile resolved nothing for $label"
      for package in "${forbidden[@]}"; do
        # The requirement line and the indented "# via" lines that name what asks for it.
        # A universal resolution also lists what only newer Pythons install, for example
        # "; python_full_version >= '3.14'" for 3.11. Only such a lower bound excludes a line, and
        # only without an "or": any other marker still counts as installed.
        hit="$(awk -v package="$package" -v python="$python" '
          function newer_only(line, terms, count, i, bound, wanted) {
            if (!sub(/^[^;]* ; /, "", line) || line ~ / or /) return 0
            split(python, wanted, ".")
            count = split(line, terms, / and /)
            for (i = 1; i <= count; i++) {
              if (terms[i] !~ /^python_(full_)?version >= \047[0-9.]+\047$/) continue
              gsub(/^[^\047]*\047|\047$/, "", terms[i])
              split(terms[i], bound, ".")
              if (bound[1] + 0 > wanted[1] + 0) return 1
              if (bound[1] + 0 == wanted[1] + 0 && bound[2] + 0 > wanted[2] + 0) return 1
            }
            return 0
          }
          /^[A-Za-z0-9]/ {
            split($0, parts, /[^A-Za-z0-9._-]/)
            show = (parts[1] == package && !newer_only($0))
          }
          show' "$work/out")"
        if [ -n "$hit" ]; then
          printf 'check-published-requirements: forbidden %s in %s\n%s\n' "$package" "$label" "$hit" >&2
          found=1
        fi
      done
    done
  done
done
exit "$found"
