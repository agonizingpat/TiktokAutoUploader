#!/usr/bin/env bash
# AutoTok automatic deployer: GitHub fork/main -> this Debian host (Docker Compose).
#
# Installed as /usr/local/sbin/autotok-deploy and run by autotok-deploy.service
# (as root) every 3 minutes via autotok-deploy.timer. Optional settings in
# /etc/default/autotok-deploy override the defaults below.
#
# What one run does:
#   1. Take a lock (one run at a time) and fetch <remote>/<branch> as the repo owner.
#   2. Stop safely if: nothing new; wrong remote URL; wrong branch; tracked files
#      modified locally; local branch not an ancestor of the remote (diverged).
#   3. Require the GitHub Actions workflow(s) in REQUIRED_WORKFLOWS to have
#      succeeded for that exact commit on that branch. Pending, missing,
#      failed, cancelled or unreadable status => do not deploy.
#   4. Back up with tools/backup_autotok.sh (stops/restarts api, scheduler,
#      novnc, webapp). Any backup failure => stop before touching code.
#   5. Fast-forward the working tree, docker compose build, docker compose up -d.
#   6. Verify health over HTTP and inside containers, plus a stability window.
#   7. On failure: git reset to the previous commit, rebuild, restart, re-verify.
#
# Never runs git clean, git stash, docker compose down, volume removal or prune,
# and never writes to .env, data/, backups/ or other untracked files. git
# merge/reset only rewrite tracked files; .env and data/ are git-ignored.
#
# Everything is inside main() so bash parses the whole file before running.

main() {
  set -Eeuo pipefail
  umask 077

  REPO_DIR="${AUTOTOK_REPO_DIR:-/home/user/TiktokAutoUploader}"
  REPO_USER="${AUTOTOK_REPO_USER:-user}"
  REMOTE="${AUTOTOK_REMOTE:-fork}"
  BRANCH="${AUTOTOK_BRANCH:-main}"
  GITHUB_REPO="${AUTOTOK_GITHUB_REPO:-agonizingpat/TiktokAutoUploader}"
  REQUIRED_WORKFLOWS="${AUTOTOK_REQUIRED_WORKFLOWS:-CI}"
  GITHUB_TOKEN_FILE="${AUTOTOK_GITHUB_TOKEN_FILE:-/etc/autotok-deploy/github-token}"
  BACKUP_DIR="${AUTOTOK_BACKUP_DIR:-/var/backups/autotok-deploy}"
  ALLOW_BACKUP_NOT_READY="${AUTOTOK_ALLOW_BACKUP_NOT_READY:-0}"
  STATE_DIR="${AUTOTOK_STATE_DIR:-/var/lib/autotok-deploy}"
  LOG_FILE="${AUTOTOK_LOG_FILE:-/var/log/autotok-deploy.log}"
  LOCK_FILE="${AUTOTOK_LOCK_FILE:-/run/lock/autotok-deploy.lock}"
  API_URL="${AUTOTOK_API_URL:-http://127.0.0.1:8000}"
  WEBAPP_URL="${AUTOTOK_WEBAPP_URL:-http://127.0.0.1:3000}"
  HEALTH_TIMEOUT="${AUTOTOK_HEALTH_TIMEOUT_SECONDS:-240}"
  STABILITY_SECONDS="${AUTOTOK_STABILITY_SECONDS:-30}"

  mkdir -p "$STATE_DIR" "$BACKUP_DIR" "$(dirname "$LOG_FILE")"
  chmod 700 "$STATE_DIR" "$BACKUP_DIR"
  touch "$LOG_FILE"; chmod 600 "$LOG_FILE"

  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    echo "Another deployment is running; skipping."
    exit 0
  fi

  local cmd
  for cmd in git docker curl python3 flock runuser getent; do
    command -v "$cmd" >/dev/null 2>&1 || fail "Required command missing: $cmd"
  done
  [[ $EUID -eq 0 ]] || fail "Must run as root (it is run by autotok-deploy.service)."
  [[ -f "$REPO_DIR/docker-compose.yml" ]] || fail "No docker-compose.yml in $REPO_DIR"
  [[ -f "$REPO_DIR/tools/backup_autotok.sh" ]] || fail "tools/backup_autotok.sh missing in $REPO_DIR"
  REPO_HOME="$(getent passwd "$REPO_USER" | cut -d: -f6)"
  [[ -n "$REPO_HOME" ]] || fail "Linux user $REPO_USER not found"
  docker compose version >/dev/null 2>&1 || fail "'docker compose' (v2) is not available to root"

  # ---- Git checks -----------------------------------------------------------
  local url
  url="$(git_u remote get-url "$REMOTE" 2>/dev/null)" || fail "Git remote '$REMOTE' does not exist in $REPO_DIR"
  [[ "$url" == *"${GITHUB_REPO}"* || "$url" == *"${GITHUB_REPO}.git"* ]] \
    || fail "Remote '$REMOTE' points to '$url', not $GITHUB_REPO. Not deploying."
  git_u fetch --quiet "$REMOTE" "refs/heads/$BRANCH:refs/remotes/$REMOTE/$BRANCH" || fail "git fetch $REMOTE $BRANCH failed"

  CURRENT="$(git_u rev-parse HEAD)"
  TARGET="$(git_u rev-parse "refs/remotes/$REMOTE/$BRANCH")"
  if [[ "$CURRENT" == "$TARGET" ]]; then
    echo "Up to date at ${CURRENT:0:12}."
    exit 0
  fi
  if [[ "$(cat "$STATE_DIR/last_failed" 2>/dev/null || true)" == "$TARGET" ]]; then
    echo "Commit ${TARGET:0:12} failed to deploy earlier and was rolled back; waiting for a newer commit."
    exit 0
  fi

  local branch
  branch="$(git_u symbolic-ref --quiet --short HEAD 2>/dev/null || echo DETACHED)"
  [[ "$branch" == "$BRANCH" ]] || fail "Checked-out branch is '$branch', expected '$BRANCH'. Not deploying."
  if [[ -n "$(git_u status --porcelain --untracked-files=no)" ]]; then
    fail "Tracked files in $REPO_DIR have local changes (see 'git status'). Not deploying."
  fi
  git_u merge-base --is-ancestor "$CURRENT" "$TARGET" \
    || fail "Local $BRANCH ${CURRENT:0:12} is not an ancestor of $REMOTE/$BRANCH ${TARGET:0:12} (diverged). Not deploying."

  # ---- CI gate --------------------------------------------------------------
  local ci
  if ! ci="$(ci_status "$TARGET")"; then
    note_once "ci-unreadable-$TARGET" "Could not verify GitHub CI for ${TARGET:0:12} (network or API limit). Not deploying; will retry."
    exit 0
  fi
  case "$ci" in
    success) log "CI passed for ${TARGET:0:12} ($REQUIRED_WORKFLOWS)." ;;
    pending)
      note_once "ci-pending-$TARGET" "CI still running for ${TARGET:0:12}; waiting."
      exit 0 ;;
    missing)
      note_once "ci-missing-$TARGET" "No CI run found for ${TARGET:0:12}. Waiting. (Are GitHub Actions enabled on $GITHUB_REPO?)"
      exit 0 ;;
    failure:*)
      # Not marked as permanently failed: a re-run on GitHub that succeeds will be deployed.
      note_once "ci-failed-$TARGET-$ci" "CI did not pass for ${TARGET:0:12} (${ci#failure:}). Not deploying."
      exit 0 ;;
    *) fail "Unexpected CI status '$ci'. Not deploying." ;;
  esac

  log "=== Deploying ${CURRENT:0:12} -> ${TARGET:0:12}: $(git_u log -1 --format=%s "$TARGET")"

  # ---- Backup ---------------------------------------------------------------
  local backup brc
  backup="$BACKUP_DIR/AutoTok-before-${TARGET:0:12}-$(date +%Y%m%d-%H%M%S).zip"
  log "Backing up to $backup (api, scheduler, novnc and webapp stop briefly)..."
  set +e
  (cd "$REPO_DIR" && bash tools/backup_autotok.sh --output "$backup") >>"$LOG_FILE" 2>&1
  brc=$?
  set -e
  if [[ $brc -eq 2 && "$ALLOW_BACKUP_NOT_READY" == "1" ]]; then
    log "Backup created and verified but reported not recovery-ready (exit 2); allowed by AUTOTOK_ALLOW_BACKUP_NOT_READY=1."
  elif [[ $brc -ne 0 ]]; then
    fail "Backup failed (exit $brc; 2 = archive verified but not recovery-ready, see log). Code was not changed."
  fi
  [[ -s "$backup" ]] || fail "Backup file $backup is missing or empty. Code was not changed."
  chmod 600 "$backup"
  log "Backup OK."

  # ---- Deploy ---------------------------------------------------------------
  if ! git_u merge --ff-only --quiet "$TARGET" >>"$LOG_FILE" 2>&1; then
    fail "Fast-forward to ${TARGET:0:12} refused (an untracked file probably has the same path as a new tracked file; it was left untouched, see log). Code was not changed."
  fi
  if build_and_start && healthy; then
    echo "$TARGET" > "$STATE_DIR/last_good"
    rm -f "$STATE_DIR/last_failed"
    log "=== Deployed ${TARGET:0:12} successfully."
    exit 0
  fi

  # ---- Rollback -------------------------------------------------------------
  log "ERROR: deployment of ${TARGET:0:12} failed. Rolling back code to ${CURRENT:0:12} (data is not touched)."
  echo "$TARGET" > "$STATE_DIR/last_failed"
  if ! git_u reset --quiet --hard "$CURRENT" >>"$LOG_FILE" 2>&1; then
    fail "CRITICAL: git reset to ${CURRENT:0:12} failed. Fix manually (see README: Recovery). Backup: $backup"
  fi
  if build_and_start && healthy; then
    log "Rolled back to ${CURRENT:0:12}; all health checks pass. Backup from before the attempt: $backup"
  else
    log "CRITICAL: rolled back code to ${CURRENT:0:12} but services are not healthy. See README: Recovery. Backup: $backup"
  fi
  exit 1
}

log() { printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S %Z')" "$*" | tee -a "$LOG_FILE"; }
fail() { log "ERROR: $*"; exit 1; }

# Log a message to the deploy log only once per key (journal every time).
note_once() {
  local key="$1" msg="$2" f="$STATE_DIR/last_note"
  if [[ "$(cat "$f" 2>/dev/null || true)" != "$key" ]]; then
    log "$msg"; echo "$key" > "$f"
  else
    echo "$msg"
  fi
}

git_u() { runuser -u "$REPO_USER" -- env HOME="$REPO_HOME" git -C "$REPO_DIR" "$@"; }
dc() { (cd "$REPO_DIR" && docker compose "$@"); }

# Prints: success | pending | missing | failure:<details>. Returns non-zero if unreadable.
ci_status() {
  local sha="$1" auth=() json
  if [[ -r "$GITHUB_TOKEN_FILE" ]]; then
    auth=(-H "Authorization: Bearer $(tr -d '[:space:]' < "$GITHUB_TOKEN_FILE")")
  fi
  json="$(curl -fsS --max-time 30 "${auth[@]}" \
    -H 'Accept: application/vnd.github+json' -H 'X-GitHub-Api-Version: 2022-11-28' \
    -H 'User-Agent: autotok-deploy' \
    "https://api.github.com/repos/$GITHUB_REPO/actions/runs?head_sha=$sha&event=push&per_page=100")" || return 1
  CI_JSON="$json" SHA="$sha" BRANCH="$BRANCH" REQUIRED="$REQUIRED_WORKFLOWS" python3 - <<'PY'
import json, os, sys
try:
    data = json.loads(os.environ["CI_JSON"])
    runs = data["workflow_runs"]
except Exception:
    sys.exit(1)
sha, branch = os.environ["SHA"], os.environ["BRANCH"]
required = [w.strip() for w in os.environ["REQUIRED"].split(",") if w.strip()]
if not required:
    sys.exit(1)
runs = [r for r in runs if r.get("head_sha") == sha and r.get("head_branch") == branch]
bad, pending, missing = [], False, False
for name in required:
    mine = [r for r in runs if r.get("name") == name]
    if not mine:
        missing = True
        continue
    latest = max(mine, key=lambda r: (r.get("run_number", 0), r.get("run_attempt", 1), r.get("id", 0)))
    if latest.get("status") != "completed":
        pending = True
    elif latest.get("conclusion") != "success":
        bad.append(name + "=" + str(latest.get("conclusion")))
if bad:
    print("failure:" + ",".join(bad))
elif pending:
    print("pending")
elif missing:
    print("missing")
else:
    print("success")
PY
}

build_and_start() {
  log "Validating compose file..."
  dc config --quiet >>"$LOG_FILE" 2>&1 || { log "ERROR: docker compose config failed."; return 1; }
  # Builds every service that has a build section. tiktok-base is built first
  # (api/scheduler/novnc/vpn-worker-image use it via additional_contexts), so
  # changes in autotok/ or web/requirements.txt reach every dependent image.
  log "Building images (unchanged layers come from cache)..."
  dc build >>"$LOG_FILE" 2>&1 || { log "ERROR: docker compose build failed."; return 1; }
  # Recreates only containers whose image or config changed. Bind-mounted
  # ./data and .env are untouched; no 'down', no volume removal.
  log "Starting services..."
  dc up -d >>"$LOG_FILE" 2>&1 || { log "ERROR: docker compose up -d failed."; return 1; }
}

http_ok() { curl -fsS --max-time 5 -o /dev/null "$1"; }

wait_for() {  # wait_for <description> <command...>
  local what="$1" deadline=$((SECONDS + HEALTH_TIMEOUT)); shift
  until "$@" >/dev/null 2>&1; do
    if (( SECONDS >= deadline )); then log "ERROR: health check failed: $what"; return 1; fi
    sleep 3
  done
  log "  ok: $what"
}

cid_of() { dc ps -q "$1" 2>/dev/null | head -n1; }

container_state() {  # running|restarting|... plus health if defined
  docker inspect -f '{{.State.Status}}/{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}/{{.RestartCount}}' "$1" 2>/dev/null
}

svc_ready() {  # running and, if it has a Docker healthcheck, healthy
  local cid s; cid="$(cid_of "$1")"; [[ -n "$cid" ]] || return 1
  s="$(container_state "$cid")" || return 1
  [[ "$s" == running/healthy/* || "$s" == running/none/* ]]
}

in_container() {  # in_container <service> <url>
  local cid; cid="$(cid_of "$1")"; [[ -n "$cid" ]] || return 1
  docker exec "$cid" python -c "import urllib.request,sys; urllib.request.urlopen(sys.argv[1], timeout=4).read()" "$2"
}

healthy() {
  log "Checking health..."
  local svc
  for svc in api scheduler novnc webapp vpn-manager docker-api-proxy; do
    wait_for "service $svc running (and Docker-healthy where defined)" svc_ready "$svc" || return 1
  done
  wait_for "API $API_URL/health" http_ok "$API_URL/health" || return 1
  wait_for "API $API_URL/api/accounts (reads the database)" http_ok "$API_URL/api/accounts" || return 1
  wait_for "dashboard $WEBAPP_URL/" http_ok "$WEBAPP_URL/" || return 1
  wait_for "dashboard -> API proxy $WEBAPP_URL/api/accounts" http_ok "$WEBAPP_URL/api/accounts" || return 1
  wait_for "noVNC control server (novnc:7900/health)" in_container novnc "http://127.0.0.1:7900/health" || return 1
  wait_for "noVNC web client (novnc:6080/vnc.html)" in_container novnc "http://127.0.0.1:6080/vnc.html" || return 1

  # Stability window: catch containers that start and then crash-loop.
  local before after
  before="$(stability_snapshot)"
  sleep "$STABILITY_SECONDS"
  after="$(stability_snapshot)"
  if [[ "$before" != "$after" ]] || [[ "$after" == *restarting* || "$after" == *exited* || "$after" == *unhealthy* ]]; then
    log "ERROR: services not stable over ${STABILITY_SECONDS}s: before=[$before] after=[$after]"
    return 1
  fi
  http_ok "$API_URL/health" || { log "ERROR: API stopped answering after stability window."; return 1; }
  log "All health checks passed."
}

stability_snapshot() {
  local svc cid out=""
  for svc in api scheduler novnc webapp vpn-manager docker-api-proxy; do
    cid="$(cid_of "$svc")"
    out+="$svc=${cid:0:12}:$(container_state "$cid" || echo missing) "
  done
  printf '%s' "$out"
}

main "$@"
exit $?
