#!/usr/bin/env bash
set -Eeuo pipefail
mkdir -p /run/autotok /tmp/home
python /app/vpn_worker/bootstrap.py
python /app/vpn_worker/watchdog.py &
WATCHDOG_PID=$!
UID_TO_USE="${AUTOTOK_WORKER_UID:-10001}"
GID_TO_USE="${AUTOTOK_WORKER_GID:-10001}"
install -d -m 1777 /tmp/home
setpriv --reuid="$UID_TO_USE" --regid="$GID_TO_USE" --clear-groups \
  --bounding-set=-net_admin,-setuid,-setgid,-setpcap --inh-caps=-all --ambient-caps=-all \
  --no-new-privs /app/novnc/entrypoint.sh &
NOVNC_PID=$!
cleanup() {
  kill "$NOVNC_PID" "$WATCHDOG_PID" 2>/dev/null || true
  wait "$NOVNC_PID" 2>/dev/null || true
  wait "$WATCHDOG_PID" 2>/dev/null || true
}
trap cleanup TERM INT EXIT
wait "$NOVNC_PID"
STATUS=$?
kill "$WATCHDOG_PID" 2>/dev/null || true
wait "$WATCHDOG_PID" 2>/dev/null || true
trap - TERM INT EXIT
exit "$STATUS"
