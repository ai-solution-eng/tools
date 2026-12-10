#!/usr/bin/env bash
# Full local verification for this chart and its two services.
# A suite that legitimately skips (no cluster, no Keycloak) reports SKIP and the
# summary says so — a skip is not evidence.
#
# The interpreter matters: pytest is not in every python3 on a machine. Set
# PYTHON=/path/to/python3 to force one (e.g. your conda env), otherwise the first
# candidate that can import pytest wins.
# Usage: tests/run_all.sh
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

# --------------------------------------------------------------------------- #
# Interpreter resolution: a missing pytest must be ONE clear message, not five
# failed suites that look like the code is broken.
# --------------------------------------------------------------------------- #
PYTHON="${PYTHON:-}"
if [ -n "$PYTHON" ]; then
  if ! "$PYTHON" -c "import pytest" >/dev/null 2>&1; then
    echo "PYTHON=$PYTHON cannot import pytest." >&2
    echo "Either install it ($PYTHON -m pip install pytest pytest-asyncio) or point PYTHON at an env that has it." >&2
    exit 2
  fi
else
  for cand in python3.14 python3.13 python3.12 python3; do
    if command -v "$cand" >/dev/null 2>&1 && "$cand" -c "import pytest" >/dev/null 2>&1; then
      PYTHON="$cand"; break
    fi
  done
fi
if [ -z "$PYTHON" ]; then
  cat >&2 <<MSG
No python interpreter with pytest was found.

  tried: ${PYTHON:-python3.14, python3.13, python3.12, python3}

Fix one of these:
  * activate the env that has the test toolchain (conda activate <env>), or
  * PYTHON=/path/to/python3 tests/run_all.sh, or
  * <that python> -m pip install pytest pytest-asyncio

Nothing was run, so nothing here says the code is broken.
MSG
  exit 2
fi
echo "==> interpreter: $PYTHON ($("$PYTHON" -c "import sys; print(sys.version.split()[0])"))"

fail=0
skips=0
run() {
  local name="$1"; shift
  printf '\n=== %s ===\n' "$name"
  if "$@"; then printf "PASS  %s\n" "$name"; else printf "FAIL  %s\n" "$name"; fail=1; fi
}
run_skipok() {
  local name="$1"; shift
  local out code
  out="$("$@" 2>&1)"; code=$?
  printf "%s\n" "$out" | tail -6
  if [ $code -ne 0 ]; then printf "FAIL  %s\n" "$name"; fail=1
  elif printf "%s" "$out" | grep -q "^SKIP:"; then printf "SKIP  %s (needs a deployment — not evidence)\n" "$name"; skips=$((skips+1))
  else printf "PASS  %s\n" "$name"; fi
}

run "helm lint"                    helm lint helm
run "chart render contract"        "$PYTHON" -m pytest tests/test_chart_render.py -q
run "chart->service env contract"  "$PYTHON" -m pytest tests/test_service_env_contract.py -q
run "image parity with the fleet"  "$PYTHON" -m pytest tests/test_image_parity.py -q
run "identity policy parity"       "$PYTHON" -m pytest tests/test_identity_policy_parity.py -q
run "hardlinker tests"             "$PYTHON" -m pytest tests/test_hardlinker.py -q
run "verify_sts TLS bundle"        "$PYTHON" -m pytest tests/oidc/test_verify_sts.py -q
run "filer-gate unit tests"        bash -c "cd gate && PYTHONPATH=src timeout 300 \"$PYTHON\" -m pytest -q"
run "mcp server unit tests"        bash -c "cd mcp && PYTHONPATH=src timeout 300 \"$PYTHON\" -m pytest -q"
run_skipok "sts end-to-end"        "$PYTHON" tests/oidc/verify_sts.py

if [ $fail -ne 0 ]; then
  printf "\n================ FAILURES ABOVE ================\n"
elif [ $skips -ne 0 ]; then
  printf "\n================ PASS, %d SKIPPED (not green) ================\n" "$skips"
else
  printf "\n================ ALL GREEN ================\n"
fi
exit $fail
