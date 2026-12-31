#!/usr/bin/env bash
# Everything that must pass before a release tag: the backend/shell checks,
# pytest, and (unless --no-ui is passed) the Playwright UI checks, in order.
# Every check runs (so one report shows all failures); the script exits non-zero
# if any of them failed.
#
# Nothing here calls Vertex or the Gemini API, touches backend/data or
# ~/.config/imagen, or stops a process it did not start. Ports: 47901-47999.
#
# Usage: desktop/scripts/release_check.sh [--no-ui]
set -uo pipefail

RUN_UI=1
while [ "$#" -gt 0 ]; do
  case "$1" in
    --no-ui) RUN_UI=0 ;;
    -h|--help)
      echo "Usage: desktop/scripts/release_check.sh [--no-ui]"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      echo "Usage: desktop/scripts/release_check.sh [--no-ui]" >&2
      exit 2
      ;;
  esac
  shift
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
S="$ROOT/desktop/scripts"
LOG_DIR="${RELEASE_CHECK_LOG_DIR:-$ROOT/e2e/.release-check}"
mkdir -p "$LOG_DIR"

port_free() { ! lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1; }

# The shell and Python checks run from backend/.venv.
if ! (cd "$ROOT/backend" && uv sync --frozen --group dev --group cloud); then
  echo "FAIL: uv sync" >&2
  printf '\nRELEASE CHECK FAIL\n'
  exit 1
fi

# check_roles, check_remote, check_server_auth (and others) serve frontend/dist.
if ! (cd "$ROOT/frontend" && { [ -d node_modules ] || npm ci --no-audit --no-fund; } && npm run build); then
  echo "FAIL: frontend build" >&2
  printf '\nRELEASE CHECK FAIL\n'
  exit 1
fi

CHECKS=(
  check_frontend
  check_roles
  check_providers
  check_remote
  check_server_auth
  check_generate_stream
  check_series
  check_imported
  check_timeline
  check_retry_abort
  smoke_backend
  pytest
)
if [ "$RUN_UI" -eq 1 ]; then
  CHECKS+=(check_ui)
fi

RESULTS=()
FAILED=0
START=$(date +%s)

run_one() {
  case "$1" in
    pytest)
      (cd "$ROOT/backend" && uv run --frozen --group dev --group cloud pytest)
      ;;
    check_series|check_imported|check_timeline|check_retry_abort)
      "$ROOT/backend/.venv/bin/python" "$S/$1.py"
      ;;
    *)
      bash "$S/$1.sh"
      ;;
  esac
}

for name in "${CHECKS[@]}"; do
  printf '\n######## %s\n' "$name"
  t0=$(date +%s)
  if [ "$name" = smoke_backend ]; then
    busy=""
    for port in 47911 47912 47913; do port_free "$port" || busy="$busy $port"; done
    if [ -n "$busy" ]; then
      echo "FAIL: smoke_backend needs ports 47911/47912/47913; in use:$busy" >&2
      RESULTS+=("FAIL  $name (ports in use:$busy)")
      FAILED=1
      continue
    fi
  fi
  # Tee so CI/terminal shows the output live and keeps a per-check log.
  run_one "$name" 2>&1 | tee "$LOG_DIR/$name.log"
  status=${PIPESTATUS[0]}
  dt=$(( $(date +%s) - t0 ))
  if [ "$status" -eq 0 ]; then
    RESULTS+=("PASS  $name (${dt}s)")
  else
    RESULTS+=("FAIL  $name (${dt}s, exit $status)")
    FAILED=1
  fi
done

ELAPSED=$(( $(date +%s) - START ))
COMMIT="$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)"
if [ -n "$(git -C "$ROOT" status --porcelain 2>/dev/null)" ]; then
  COMMIT="$COMMIT DIRTY"
fi

printf '\n######## summary (%dm%02ds)\n' $((ELAPSED / 60)) $((ELAPSED % 60))
printf '%s\n' "${RESULTS[@]}"
printf 'Logs: %s\n' "$LOG_DIR"
printf 'Commit: %s\n' "$COMMIT"
if [ "$FAILED" -ne 0 ]; then
  printf '\nRELEASE CHECK FAIL\n'
  exit 1
fi
printf '\nRELEASE CHECK PASS\n'
