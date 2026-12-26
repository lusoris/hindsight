#!/usr/bin/env bash
# Self-test of check-published-requirements.sh against a stub uv; needs no network.
set -euo pipefail

check="$(cd "$(dirname "$0")" && pwd)/check-published-requirements.sh"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/bin" "$work/demo-1.0.dist-info"

# The stub logs its call and answers with $STUB_<resolution>; exit code $STUB_RC.
cat >"$work/bin/uv" <<'STUB'
#!/usr/bin/env bash
read -r requirement
echo "$* | $requirement | files=$(find . -mindepth 1 | wc -l) | exclude=${UV_EXCLUDE:-} override=${UV_OVERRIDE:-}" >>"$STUB_LOG"
case "$*" in
  *"--resolution lowest"*) printf '%b' "$STUB_LOWEST" ;;
  *) printf '%b' "$STUB_HIGHEST" ;;
esac
exit "${STUB_RC:-0}"
STUB
chmod +x "$work/bin/uv"
export PATH="$work/bin:$PATH" STUB_LOG="$work/calls"
export UV_EXCLUDE=orjson UV_OVERRIDE=overrides.txt

printf 'Metadata-Version: 2.4\nName: demo\nProvides-Extra: alpha\nProvides-Extra: beta\n\nName: not-a-header\n' \
  >"$work/demo-1.0.dist-info/METADATA"
wheel="$work/demo-1.0-py3-none-any.whl"
(cd "$work" && python3 -m zipfile -c "$wheel" demo-1.0.dist-info)

clean='demo @ file:///demo.whl\nhttpx==0.28.1\n    # via demo\norjson-extras==1.0\n    # via demo\n'
dirty="${clean}orjson==3.13.0 ; sys_platform == 'win32'\n    # via httpx\nidna==3.10\n    # via httpx\n"

failures=0
# expect <name> <exit code> <text in the output, may be empty> <command...>
expect() {
  local name="$1" want="$2" text="$3" rc=0 output
  shift 3
  output="$("$@" 2>&1)" || rc=$?
  if [ "$rc" -eq "$want" ] && grep -qF -- "$text" <<<"$output"; then
    echo "ok   $name"
  else
    echo "FAIL $name: exit $rc, wanted $want with '$text'; output: $output"
    failures=1
  fi
}

export STUB_HIGHEST="$clean" STUB_LOWEST="$clean"
expect "clean wheel passes" 0 "" bash "$check" "$wheel" --forbid orjson --python 3.11 --python 3.12
expect "bare and two extras, two Pythons, two resolutions" 0 "12" grep -c "" "$STUB_LOG"
expect "every call is universal, unconfigured and starts empty" 0 "12" \
  grep -cE -- "--no-config .*--universal .*\| files=0 \| exclude= override=$" "$STUB_LOG"
expect "extras are requested" 0 "4" grep -cF "| demo[beta] @ file://" "$STUB_LOG"
expect "the lowest pass uses wheels only" 0 "6" grep -cE -- "--resolution lowest --only-binary :all:" "$STUB_LOG"

export STUB_LOWEST="$dirty"
expect "found at the lowest versions only" 1 "forbidden orjson in demo python=3.11 resolution=lowest" \
  bash "$check" "$wheel" --forbid orjson --python 3.11
expect "names what asks for the package" 1 "# via httpx" bash "$check" "$wheel" --forbid orjson --python 3.11
expect "forbidden names are normalized" 1 "forbidden orjson-extras" \
  bash "$check" "$wheel" --forbid OrJSON_Extras --python 3.11

export STUB_HIGHEST="$dirty" STUB_LOWEST="$clean"
expect "found at the newest versions only" 1 "forbidden orjson in demo python=3.11 resolution=highest" \
  bash "$check" "$wheel" --forbid orjson --python 3.11
export STUB_HIGHEST="$clean"

gated() { printf '%s' "${clean}orjson==3.13.0 ; $1\n    # via httpx\n"; }
export STUB_HIGHEST="$clean"
while IFS='|' read -r want python marker; do
  STUB_LOWEST="$(gated "$marker")"
  text="forbidden orjson"
  [ "$want" = 1 ] || text=""
  expect "Python $python with '$marker'" "$want" "$text" bash "$check" "$wheel" --forbid orjson --python "$python"
done <<'CASES'
0|3.11|python_full_version >= '3.14'
0|3.9|python_version >= '3.10'
0|3.11|sys_platform == 'linux' and python_full_version >= '3.14'
1|3.14|python_full_version >= '3.14'
1|3.11|python_full_version >= '3.11.4'
1|3.11|python_full_version < '3.14'
1|3.11|python_full_version >= '3.14' or sys_platform == 'win32'
1|3.11|sys_platform == 'linux' or extra == 'x' and python_full_version >= '3.14'
1|3.11|(python_full_version >= '3.14' and sys_platform == 'win32') or extra == 'x'
CASES

export STUB_LOWEST=""
expect "empty resolution is an error" 2 "resolved nothing" bash "$check" "$wheel" --forbid orjson --python 3.11
export STUB_LOWEST="$clean" STUB_RC=1
expect "uv failure is an error" 2 "uv pip compile failed" bash "$check" "$wheel" --forbid orjson --python 3.11
export STUB_RC=0
expect "missing wheel is an error" 2 "wheel file not found" bash "$check" "$work/none.whl" --forbid orjson --python 3.11
echo "not a zip" >"$work/broken.whl"
expect "broken wheel is an error" 2 "cannot read METADATA" bash "$check" "$work/broken.whl" --forbid orjson --python 3.11
expect "nothing forbidden is an error" 2 "no --forbid" bash "$check" "$wheel" --python 3.11
expect "no Python version is an error" 2 "no --python" bash "$check" "$wheel" --forbid orjson

exit "$failures"
