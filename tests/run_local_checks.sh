#!/usr/bin/env bash
# Local checks for MADR. No VIC, no basin data.
#
#   bash tests/run_local_checks.sh                    # steps 1-2: no model call, nothing billed
#   bash tests/run_local_checks.sh --real claude      # + step 3 through the claude CLI (~20 calls)
#   bash tests/run_local_checks.sh --real claude --claude-login
#   bash tests/run_local_checks.sh --real codex --codex-model <id>
#   bash tests/run_local_checks.sh --real both --report /path/to/new_dir
#
# Step 1  offline unit tests: simulated hydrology, fake claude/codex commands
# Step 2  capture audit: what the installed CLI really sends, isolated vs. un-isolated
#         (requests go to a local endpoint on 127.0.0.1; no model is called)
# Step 3  real smoke run (only with --real): 2 stations, 6 rounds, simulated hydrology,
#         real model replies through the isolated CLI
#
# --real claude uses profile claude_cli: empty configuration directory, token from
# CLAUDE_CODE_OAUTH_TOKEN (create it once with `claude setup-token`). Add --claude-login to
# use your saved login instead (profile claude_cli_login); Claude Code then adds your
# account e-mail to every request.
#
# Everything is written to one report directory. Exit status 0 means every step that ran passed.
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
REAL=""
REPORT=""
CODEX_MODEL=""
CLAUDE_MODEL=""
CLAUDE_PROFILE="claude_cli"

while [ $# -gt 0 ]; do
  case "$1" in
    --real) REAL="${2:-}"; shift 2 ;;
    --report) REPORT="${2:-}"; shift 2 ;;
    --codex-model) CODEX_MODEL="${2:-}"; shift 2 ;;
    --claude-model) CLAUDE_MODEL="${2:-}"; shift 2 ;;
    --claude-login) CLAUDE_PROFILE="claude_cli_login"; shift ;;
    -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
case "$REAL" in ""|claude|codex|both) ;; *) echo "--real takes claude, codex or both" >&2; exit 2 ;; esac

[ -n "$REPORT" ] || REPORT="$REPO/../local_check_$(date +%Y%m%d_%H%M%S)"
if [ -e "$REPORT" ]; then echo "report directory already exists: $REPORT" >&2; exit 2; fi
mkdir -p "$REPORT"
REPORT="$(cd "$REPORT" && pwd)"
SUMMARY="$REPORT/summary.txt"
: > "$SUMMARY"
FAILED=0

note() { echo "$*" | tee -a "$SUMMARY"; }
result() {  # result <step name> <exit code> <log file>
  if [ "$2" -eq 0 ]; then note "PASS  $1"; else note "FAIL  $1  (exit $2, see $3)"; FAILED=1; fi
}

# ---- Python environment -------------------------------------------------------------
PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  for candidate in python3.12 python3.13 python3.11 python3; do
    if command -v "$candidate" >/dev/null 2>&1 &&
       "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      PY="$candidate"; break
    fi
  done
fi
if [ -z "$PY" ]; then
  note "FAIL  no Python >= 3.11 found (the code was tested with 3.12). Set PYTHON=/path/to/python."
  exit 1
fi
VENV="$REPO/.venv"
if [ ! -x "$VENV/bin/python" ]; then
  note "creating $VENV with $($PY --version 2>&1)"
  "$PY" -m venv "$VENV" >"$REPORT/venv.log" 2>&1 || { note "FAIL  could not create the virtual environment (see $REPORT/venv.log)"; exit 1; }
fi
VPY="$VENV/bin/python"
if ! "$VPY" -c 'import langgraph, numpy, langgraph.checkpoint.sqlite' 2>/dev/null; then
  note "installing langgraph, langgraph-checkpoint-sqlite, numpy into $VENV"
  "$VPY" -m pip install -q langgraph==1.2.11 langgraph-checkpoint-sqlite==3.1.1 numpy==2.3.5 \
    >"$REPORT/pip.log" 2>&1 || { note "FAIL  pip install failed (see $REPORT/pip.log)"; exit 1; }
fi
{
  echo "date:    $(date)"
  echo "system:  $(uname -srm)"
  echo "python:  $("$VPY" --version 2>&1)"
  echo "repo:    $REPO ($(cd "$REPO" && git log --oneline -1 2>/dev/null || echo 'no git'))"
  echo "claude:  $(command -v claude >/dev/null 2>&1 && claude --version 2>&1 | head -1 || echo 'not installed')"
  echo "codex:   $(command -v codex >/dev/null 2>&1 && codex --version 2>/dev/null | tail -1 || echo 'not installed')"
} | tee -a "$SUMMARY"
note ""

# ---- Step 1: offline unit tests ------------------------------------------------------
note "[1/3] offline unit tests"
( cd "$REPO" && "$VPY" -B -m unittest discover -s tests -v ) >"$REPORT/1_unit_tests.log" 2>&1
code=$?
result "offline unit tests ($(grep -E '^Ran [0-9]+ tests' "$REPORT/1_unit_tests.log" | tail -1))" "$code" "$REPORT/1_unit_tests.log"

# ---- Step 2: capture audit -----------------------------------------------------------
note "[2/3] capture audit of the installed CLIs (no model call)"
AUDITED=0
for pair in "claude_cli:claude" "codex_cli:codex"; do
  provider="${pair%%:*}"; binary="${pair##*:}"
  if ! command -v "$binary" >/dev/null 2>&1; then note "SKIP  $binary is not installed"; continue; fi
  AUDITED=1
  extra=""
  [ "$provider" = codex_cli ] && [ -n "$CODEX_MODEL" ] && extra="--codex-model $CODEX_MODEL"
  [ "$provider" = claude_cli ] && [ -n "$CLAUDE_MODEL" ] && extra="--claude-model $CLAUDE_MODEL"
  # shellcheck disable=SC2086
  ( cd "$REPO/MADR" && "$VPY" -B tools/cli_harness_audit.py --provider "$provider" --legacy \
      --legacy-cwd "$REPO" --out "$REPORT/2_audit_$binary" $extra ) >"$REPORT/2_audit_$binary.log" 2>&1
  code=$?
  result "capture audit: $binary shows only the documented residual" $code "$REPORT/2_audit_$binary.log"
  grep -E '^=== |request size|UNEXPECTED|adapter error' "$REPORT/2_audit_$binary.log" | sed 's/^/      /' | tee -a "$SUMMARY"
done
[ "$AUDITED" -eq 1 ] || note "SKIP  neither claude nor codex is installed; the CLI transport was not exercised"

# ---- Step 3: real smoke run ----------------------------------------------------------
smoke() {  # smoke <binary> <profile> <model or empty>
  local binary="$1" profile="$2" model="$3" log="$REPORT/3_smoke_$1.log" extra=""
  if ! command -v "$binary" >/dev/null 2>&1; then note "FAIL  --real $binary requested but $binary is not installed"; FAILED=1; return; fi
  [ -n "$model" ] && extra="--model $model"
  # shellcheck disable=SC2086
  ( cd "$REPO/MADR" && "$VPY" -B tools/local_test.py --out "$REPORT/3_smoke_$binary" --profile "$profile" $extra ) >"$log" 2>&1
  local code=$?
  result "real smoke run through $binary" "$code" "$log"
  sed -n '/== local test summary ==/,$p' "$log" | sed 's/^/      /' | tee -a "$SUMMARY"
}
if [ -n "$REAL" ]; then
  note "[3/3] real smoke run (model calls through the logged-in CLI)"
  case "$REAL" in claude|both)
    if [ "$CLAUDE_PROFILE" = claude_cli ] && [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
      note "FAIL  real smoke run through claude: CLAUDE_CODE_OAUTH_TOKEN is not set."
      note "      Run \`claude setup-token\` once in a terminal, export the token, and start this script again;"
      note "      or add --claude-login to use the saved login (adds the account e-mail to every request)."
      FAILED=1
    else
      smoke claude "$CLAUDE_PROFILE" "$CLAUDE_MODEL"
    fi ;;
  esac
  case "$REAL" in codex|both) smoke codex codex_cli "$CODEX_MODEL" ;; esac
else
  note "[3/3] real smoke run skipped (add --real claude | codex | both)"
fi

note ""
if [ "$FAILED" -eq 0 ]; then note "RESULT: PASS"; else note "RESULT: FAIL"; fi
note "report: $REPORT"
exit "$FAILED"
