#!/usr/bin/env bash
# Apply this source package to an existing AutoTok Docker project.
# Usage: ./tools/apply_upgrade.sh [TARGET_PROJECT_DIR] [BACKUP_DIR]
set -Eeuo pipefail

PACKAGE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET="${1:-$HOME/TiktokAutoUploader}"
BACKUP_DIR="${2:-$HOME/AutoTok-upgrade-backups}"
TARGET="$(cd "$TARGET" && pwd)"
mkdir -p "$BACKUP_DIR"
BACKUP_DIR="$(cd "$BACKUP_DIR" && pwd)"

fail() { echo "ERROR: $*" >&2; exit 1; }
[[ "$TARGET" != "$PACKAGE_ROOT" ]] || fail "Refusing to apply the package over its own extracted directory."
for required in docker-compose.yml data; do
  [[ -e "$TARGET/$required" ]] || fail "Target does not look like an existing AutoTok project: missing $required"
done
command -v docker >/dev/null 2>&1 || fail "Docker is required."
command -v rsync >/dev/null 2>&1 || fail "rsync is required."
command -v python3 >/dev/null 2>&1 || fail "Python 3 is required."

DOCKER=(docker)
if ! docker info >/dev/null 2>&1; then
  command -v sudo >/dev/null 2>&1 || fail "Docker requires elevated permission, but sudo is unavailable."
  sudo -v
  DOCKER=(sudo docker)
fi
dc() { "${DOCKER[@]}" compose "$@"; }
run_backup() {
  if [[ $EUID -eq 0 ]]; then python3 "$@"; else sudo python3 "$@"; fi
}
fix_owner() {
  local path="$1" uid="${SUDO_UID:-$(id -u)}" gid="${SUDO_GID:-$(id -g)}"
  if [[ $EUID -eq 0 && -n "${SUDO_UID:-}" ]]; then chown "$uid:$gid" "$path"; fi
}

STAMP="$(date +%Y%m%d-%H%M%S)"
SOURCE_BACKUP="$BACKUP_DIR/AutoTok-source-before-$STAMP.tar.gz"
DATA_BACKUP="$BACKUP_DIR/AutoTok-data-before-$STAMP.zip"

# Preserve both the source tree and all runtime state before touching anything.
echo "1/5 Creating source backup..."
if tar -czf "$SOURCE_BACKUP" -C "$TARGET" \
  --exclude='./data' --exclude='./.git' --exclude='./.env' \
  --exclude='*/node_modules' --exclude='*/.venv' --exclude='*/venv' \
  --exclude='./backups' .; then :; else rm -f "$SOURCE_BACKUP"; fail "Could not create source backup."; fi
chmod 600 "$SOURCE_BACKUP"
fix_owner "$SOURCE_BACKUP"

cd "$TARGET"
restart_services() { dc up -d || true; }
trap restart_services EXIT

echo "2/5 Stopping AutoTok services..."
dc stop webapp novnc scheduler api

echo "3/5 Creating and verifying full runtime + source backup..."
run_backup "$PACKAGE_ROOT/tools/autotok_backup.py" create \
  --data-dir "$TARGET/data" --project-dir "$TARGET" --output "$DATA_BACKUP"
fix_owner "$DATA_BACKUP"

echo "4/5 Applying upgraded source (data/ and .env remain untouched)..."
if [[ $EUID -eq 0 ]]; then
  rsync -a --exclude='/data' --exclude='/.env' "$PACKAGE_ROOT/" "$TARGET/"
else
  rsync -a --exclude='/data' --exclude='/.env' "$PACKAGE_ROOT/" "$TARGET/"
fi
rm -f "$TARGET/web/api/routers/multilogin.py" \
      "$TARGET/web/api/services/multilogin.py" \
      "$TARGET/web/frontend/src/pages/Multilogin.tsx" \
      "$TARGET/tools/multilogin_agent.py" \
      "$TARGET/tools/add_multilogin_connection.py"
rm -f "$TARGET"/tools/multilogin_agent.py.before-*

echo "5/5 Rebuilding and starting services..."
dc build --with-dependencies api scheduler novnc webapp
dc up -d
trap - EXIT

echo "Upgrade applied. Source backup: $SOURCE_BACKUP"
echo "Full runtime/source backup: $DATA_BACKUP"
echo "Verify Accounts > Open Profile, confirm saved sessions, then perform a small test upload."
