#!/usr/bin/env bash
# Restore only while AutoTok services are stopped; Python creates a safety backup.
set -Eeuo pipefail
CALLER_DIR="$PWD"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ $# -lt 1 ]]; then echo "Usage: $0 BACKUP.zip [--restore-env]" >&2; exit 2; fi
ARCHIVE="$1"; shift
if [[ "$ARCHIVE" != /* ]]; then ARCHIVE="$CALLER_DIR/$ARCHIVE"; fi
cd "$ROOT"
command -v docker >/dev/null 2>&1 || { echo "Docker is required." >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "Python 3 is required." >&2; exit 1; }
DOCKER=(docker)
if ! docker info >/dev/null 2>&1; then
  command -v sudo >/dev/null 2>&1 || { echo "Docker requires sudo, but sudo is unavailable." >&2; exit 1; }
  sudo -v
  DOCKER=(sudo docker)
fi
dc() { "${DOCKER[@]}" compose "$@"; }
run_restore() {
  if [[ $EUID -eq 0 ]]; then PYTHONDONTWRITEBYTECODE=1 python3 "$@"; else sudo env PYTHONDONTWRITEBYTECODE=1 python3 "$@"; fi
}
inspect_running() { "${DOCKER[@]}" inspect -f '{{.State.Running}}' "$1" 2>/dev/null || echo false; }

SERVICES=(webapp novnc scheduler api)
RUNNING_SERVICES=()
for service in "${SERVICES[@]}"; do
  cids=$(dc ps -q "$service")
  for cid in $cids; do
    if [[ "$(inspect_running "$cid")" == "true" ]]; then
      RUNNING_SERVICES+=("$service")
      break
    fi
  done
done
STOP_ATTEMPTED=0

http_ok() {
  python3 - "$1" <<'PY'
import sys
import urllib.request
try:
    with urllib.request.urlopen(sys.argv[1], timeout=3) as response:
        sys.exit(0 if response.status < 500 else 1)
except Exception:
    sys.exit(1)
PY
}

wait_for_http() {
  local url="$1" attempts="${2:-30}"
  for ((i = 0; i < attempts; i++)); do
    if http_ok "$url"; then return 0; fi
    sleep 2
  done
  return 1
}

wait_for_service_health() {
  local service="$1" cid=""
  case "$service" in
    api)
      wait_for_http "${AUTOTOK_API_HEALTH_URL:-http://127.0.0.1:8000/health}" 30 || return 1
      wait_for_http "${AUTOTOK_API_ACCOUNTS_URL:-http://127.0.0.1:8000/api/accounts}" 30 || return 1
      ;;
    webapp)
      wait_for_http "${AUTOTOK_WEBAPP_HEALTH_URL:-http://127.0.0.1:3000/}" 30 || return 1
      ;;
    novnc)
      cid=$(dc ps -q novnc | head -n1)
      [[ -n "$cid" ]] || return 1
      for ((i = 0; i < 30; i++)); do
        if "${DOCKER[@]}" exec "$cid" python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:7900/health", timeout=3).read()' >/dev/null 2>&1; then return 0; fi
        sleep 2
      done
      return 1
      ;;
    scheduler)
      return 0
      ;;
    *)
      return 0
      ;;
  esac
}

cleanup() {
  local original_rc=$?
  local restart_rc=0
  trap - EXIT
  set +e
  if [[ "$STOP_ATTEMPTED" == "1" ]]; then
    if [[ ${#RUNNING_SERVICES[@]} -eq 0 ]]; then
      echo "No AutoTok Compose services were running before the operation; leaving them stopped."
    else
      echo "Restarting previously running AutoTok services..."
      dc up -d --no-deps "${RUNNING_SERVICES[@]}"
      restart_rc=$?
    fi
    if [[ $restart_rc -eq 0 ]]; then
      for service in "${RUNNING_SERVICES[@]}"; do
        cid=$(dc ps -q "$service" 2>/dev/null | head -n1)
        if [[ -z "$cid" ]] || [[ "$(inspect_running "$cid")" != "true" ]]; then
          echo "ERROR: service $service did not return to running state." >&2
          restart_rc=1
        elif ! wait_for_service_health "$service"; then
          echo "ERROR: service $service did not pass its health check." >&2
          restart_rc=1
        fi
      done
    fi
    if [[ $restart_rc -ne 0 ]]; then
      echo "ERROR: AutoTok restart failed or a service is unhealthy. Check: docker compose ps -a" >&2
      [[ $original_rc -ne 0 ]] || original_rc=1
    elif [[ ${#RUNNING_SERVICES[@]} -gt 0 ]]; then
      echo "AutoTok Compose services that were running before the operation are running and healthy."
    fi
  fi
  exit "$original_rc"
}
trap cleanup EXIT

echo "Verifying restore archive before stopping services..."
run_restore tools/autotok_backup.py verify "$ARCHIVE"
STOP_ATTEMPTED=1
echo "Stopping AutoTok services before restore..."
if [[ ${#RUNNING_SERVICES[@]} -gt 0 ]]; then
  dc stop --timeout 60 "${RUNNING_SERVICES[@]}"
else
  echo "No AutoTok Compose services were running; continuing with file-level checks only."
fi
for service in "${SERVICES[@]}"; do
  cids=$(dc ps -aq "$service")
  for cid in $cids; do
    if [[ "$(inspect_running "$cid")" == "true" ]]; then
      echo "ERROR: service $service is still running; refusing restore." >&2
      exit 1
    fi
  done
done
run_restore tools/autotok_backup.py restore "$ARCHIVE" \
  --data-dir "${AUTOTOK_DATA_DIR:-$ROOT/data}" \
  --project-dir "$ROOT" \
  --backup-dir "$ROOT/backups" "$@"
