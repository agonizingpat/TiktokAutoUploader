#!/usr/bin/env bash
# AutoTok automatic deployer: fork/main -> this Debian host, via Docker Compose.
#
# Installed copy: /usr/local/sbin/autotok-deploy (run by autotok-deploy.service).
# Settings: /etc/default/autotok-deploy (optional; defaults below).
#
# Safety rules this script follows:
#   - Never runs git clean, docker compose down, -v, prune, or rm on project data.
#   - Never touches .env or data/ (both are git-ignored; git reset/merge leave them alone).
#   - Only fast-forwards; stops on local edits, diverged history or a wrong branch.
#   - Deploys only commits whose required GitHub Actions workflows succeeded.
#   - Backs up with tools/backup_autotok.sh before changing any code.
#   - Rolls back to the previous commit if build, start or health checks fail.
#   - Needs no GitHub write credentials (public API read, optional read-only token).
#
# The whole script lives in main() so bash parses it fully before running:
# a git update that changes this file mid-run cannot corrupt the running copy.

main() {
  set -Eeuo pipefail
  umask 077

  # ---- Settings ---------------------------------------------------------------
  REPO_DIR="${AUTOTOK_REPO_DIR:-/home/user/TiktokAutoUploader}"
  REPO_USER="${AUTOTOK_REPO_USER:-user}"
  REMOTE="${AUTOTOK_REMOTE:-fork}"
  BRANCH="${AUTOTOK_BRANCH:-main}"
  GITHUB_REPO="${AUTOTOK_GITHUB_REPO:-agonizingpat/TiktokAutoUploader}"
  REQUIRED_WORKFLOWS="${AUTOTOK_REQUIRED_WORKFLOWS:-CI}"   # comma-separated workflow names
  GITHUB_TOKEN_FILE="${AUTOTOK_GITHUB_TOKEN_FILE:-/etc/autotok-deploy/github-token}"  # optional, read-only
  BACKUP_DIR="${AUTOTOK_BACKUP_DIR:-/var/backups/autotok-deploy}"
  STATE_DIR="${AUTOTOK_STATE_DIR:-/var/lib/autotok-deploy}"
  LOG_FILE="${AUTOTOK_LOG_FILE:-/var/log/autotok-deploy.log}"
  LOCK_FILE="${AUTOTOK_LOCK_FILE:-/run/lock/autotok-deploy.lock}"
  API_HEALTH_URL="${AUTOTOK_API_HEALTH_URL:-http://127.0.0.1:8000/health}"
  API_ACCOUNTS_URL="${AUTOTOK_API_ACCOUNTS_URL:-http://127.0.0.1:8000/api/accounts}"
  WEBAPP_URL="${AUTOTOK_WEBAPP_HEALTH_URL:-http://127.0.0.1:3000/}"
  HEALTH_TIMEOUT="${AUTOTOK_HEALTH_TIMEOUT_SECONDS:-180}"

  mkdir -p "$STATE_DIR" "$BACKUP_DIR" "$(dirname "$LOG_FILE")"
  chmod 700 "$STATE_DIR" "$BACKUP_DIR"

  # ---- Lock: one deployment at a time ----------------------------------------
  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    log "Another deployment is running; skipping this run."
    exit 0
  fi

  for cmd in git docker curl python3 flock runuser; do
    command -v "$cmd" >/dev/null 2>&1 || fail "Required command missing: $cmd"
  done
  [[ $EUID -eq 0 ]] || fail "Must run as root (systemd service), so the backup can read root-owned browser files."
  [[ -f "$REPO_DIR/docker-compose.yml" ]] || fail "No docker-compose.yml in $REPO_DIR"
  [[ -x "$REPO_DIR/tools/backup_autotok.sh" || -f "$REPO_DIR/tools/backup_autotok.sh" ]] || fail "Backup script missing"

  REPO_HOME="$(getent passwd "$REPO_USER" | cut -d: -f6)"
  [[ -n "$REPO_HOME" ]] || fail "User $REPO_USER not found"

  # ---- What is there to deploy? ----------------------------------------------
  git_u fetch --quiet "$REMOTE" "$BRANCH" || fail "git fetch $REMOTE $BRANCH failed"
  CURRENT="$(git_u rev-parse HEAD)"
  TARGET="$(git_u rev-parse "$REMOTE/$BRANCH")"

  if [[ "$CURRENT" == "$TARGET" ]]; then
    echo "Up to date at ${CURRENT:0:12}."   # journal only; keeps the log file short
    exit 0
  fi
  if [[ -f "$STATE_DIR/last_failed" && "$(cat "$STATE_DIR/last_failed")" == "$TARGET" ]]; then
    echo "Commit ${TARGET:0:12} failed before; waiting for a newer commit."
    exit 0
  fi

  local branch
  branch="$(git_u rev-parse --abbrev-ref HEAD)"
  [[ "$branch" == "$BRANCH" ]] || fail "Checked-out branch is '$branch', expected '$BRANCH'. Not deploying."
  if [[ -n "$(git_u status --porcelain --untracked-files=no)" ]]; then
    fail "Local uncommitted changes to tracked files in $REPO_DIR. Not deploying. Run 'git status' there."
  fi
  git_u merge-base --is-ancestor "$CURRENT" "$TARGET" \
    || fail "Local $BRANCH (${CURRENT:0:12}) is not an ancestor of $REMOTE/$BRANCH (${TARGET:0:12}); history diverged. Not deploying."

  # ---- CI gate ------------------------------------------------------------------
  local ci
  ci="$(ci_status "$TARGET")" || fail "Could not read GitHub CI status for ${TARGET:0:12}"
  case "$ci" in
    success) log "CI passed for ${TARGET:0:12}." ;;
    pending) echo "CI not finished for ${TARGET:0:12}; will check again next run."; exit 0 ;;
    failure*)
      echo "$TARGET" > "$STATE_DIR/last_failed"
      fail "CI did not pass for ${TARGET:0:12} ($ci). Not deploying." ;;
    *) fail "Unexpected CI status: $ci" ;;
  esac

  log "=== Deploying ${CURRENT:0:12} -> ${TARGET:0:12}: $(git_u log -1 --format=%s "$TARGET")"

  # ---- Backup (before any code changes) --------------------------------------
  local backup="$BACKUP_DIR/AutoTok-before-${TARGET:0:12}-$(date +%Y%m%d-%H%M%S).zip"
  log "Backing up to $backup (services stop briefly)..."
  set +e
  (cd "$REPO_DIR" && bash tools/backup_autotok.sh --output "$backup") >>"$LOG_FILE" 2>&1
  local brc=$?
  set -e
  if [[ $brc -ne 0 && $brc -ne 2 ]]; then
    fail "Backup failed (exit $brc). Nothing was changed."
  fi
  [[ $brc -eq 2 ]] && log "Backup finished with warnings (exit 2); see log above."
  chmod 600 "$backup" 2>/dev/null || true

  # ---- Update code, rebuild, start, check ------------------------------------
  if ! git_u merge --ff-only --quiet "$TARGET"; then
    fail "Fast-forward to ${TARGET:0:12} failed (an untracked file may be in the way). Nothing was changed."
  fi

  if build_and_start && healthy; then
    echo "$TARGET" > "$STATE_DIR/last_good"
    rm -f "$STATE_DIR/last_failed"
    log "=== Deployed ${TARGET:0:12} successfully."
    exit 0
  fi

  # ---- Roll back -----------------------------------------------------------------
  log "ERROR: deployment of ${TARGET:0:12} failed. Rolling back to ${CURRENT:0:12}."
  echo "$TARGET" > "$STATE_DIR/last_failed"
  # Safe: reset only rewrites tracked files; .env and data/ are git-ignored and untouched.
  git_u reset --quiet --hard "$CURRENT"
  if build_and_start && healthy; then
    log "Rolled back to ${CURRENT:0:12}; services healthy. Data backup: $backup"
  else
    log "CRITICAL: rollback to ${CURRENT:0:12} is not healthy. Check 'docker compose ps -a' in $REPO_DIR. Data backup: $backup"
  fi
  exit 1
}

log() { printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S %Z')" "$*" | tee -a "$LOG_FILE"; }
fail() { log "ERROR: $*"; exit 1; }

git_u() {
  runuser -u "$REPO_USER" -- env HOME="$REPO_HOME" git -C "$REPO_DIR" "$@"
}

dc() { (cd "$REPO_DIR" && docker compose "$@"); }

# Prints success | pending | failure:<details>
ci_status() {
  local sha="$1" auth=()
  if [[ -r "$GITHUB_TOKEN_FILE" ]]; then
    auth=(-H "Authorization: Bearer $(tr -d '[:space:]' < "$GITHUB_TOKEN_FILE")")
  fi
  local json
  json="$(curl -fsS --max-time 30 "${auth[@]}" \
    -H 'Accept: application/vnd.github+json' -H 'X-GitHub-Api-Version: 2022-11-28' \
    -H 'User-Agent: autotok-deploy' \
    "https://api.github.com/repos/$GITHUB_REPO/actions/runs?head_sha=$sha&event=push&per_page=100")" || return 1
  REQUIRED="$REQUIRED_WORKFLOWS" python3 -c '
import json, os, sys
runs = json.load(sys.stdin).get("workflow_runs", [])
required = [w.strip() for w in os.environ["REQUIRED"].split(",") if w.strip()]
bad, pending = [], False
for name in required:
    mine = [r for r in runs if r.get("name") == name]
    if not mine:
        pending = True; continue
    latest = max(mine, key=lambda r: r.get("id", 0))
    if latest.get("status") != "completed":
        pending = True
    elif latest.get("conclusion") != "success":
        bad.append(name + "=" + str(latest.get("conclusion")))
print("failure:" + ",".join(bad) if bad else ("pending" if pending else "success"))
' <<<"$json"
}

build_and_start() {
  log "Building images (unchanged layers are reused)..."
  # Plain build covers every service; tiktok-base is built first through
  # additional_contexts, so api/scheduler/novnc/vpn-worker pick up autotok/ changes.
  if ! dc build >>"$LOG_FILE" 2>&1; then log "ERROR: docker compose build failed."; return 1; fi
  log "Starting services (only changed ones are recreated)..."
  if ! dc up -d >>"$LOG_FILE" 2>&1; then log "ERROR: docker compose up failed."; return 1; fi
}

wait_url() {
  local url="$1" deadline=$((SECONDS + HEALTH_TIMEOUT))
  while (( SECONDS < deadline )); do
    curl -fsS --max-time 5 -o /dev/null "$url" && return 0
    sleep 3
  done
  log "ERROR: health check failed: $url"
  return 1
}

healthy() {
  log "Checking health..."
  wait_url "$API_HEALTH_URL" || return 1
  wait_url "$API_ACCOUNTS_URL" || return 1
  wait_url "$WEBAPP_URL" || return 1
  local svc cid deadline
  for svc in api scheduler novnc webapp vpn-manager docker-api-proxy; do
    cid="$(dc ps -q "$svc" | head -n1)"
    if [[ -z "$cid" || "$(docker inspect -f '{{.State.Running}}' "$cid" 2>/dev/null)" != "true" ]]; then
      log "ERROR: service $svc is not running."; return 1
    fi
  done
  cid="$(dc ps -q novnc | head -n1)"
  deadline=$((SECONDS + HEALTH_TIMEOUT))
  until docker exec "$cid" python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:7900/health", timeout=3).read()' >/dev/null 2>&1; do
    (( SECONDS < deadline )) || { log "ERROR: novnc health check failed."; return 1; }
    sleep 3
  done
  log "All health checks passed."
}

main "$@"
exit $?
