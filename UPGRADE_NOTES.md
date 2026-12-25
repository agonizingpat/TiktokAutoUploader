# AutoTok source upgrade package

This package upgrades the supplied AutoTok source tree in place. It does not contain or replace
runtime account data. Keep the existing `data/` directory and `.env` file when applying it.

## Included changes

### Persistent visible account browsers

- Adds **Open Profile** and **Close Profile** actions to the Accounts page.
- Opens headed Chromium inside the existing noVNC desktop, so it is visible in a separate browser tab.
- Creates one persistent Chromium user-data directory per account under
  `data/autotok/browser_profiles/<username>`.
- Seeds a new browser profile from the account's existing TikTok cookies and saved user agent.
- Applies the account's saved proxy to the visible browser.
- Keeps the browser open after normal task completion; it closes only when the user explicitly closes
  the profile, deletes the account, closes the browser itself, or stops/restarts the noVNC container.
- Detects changes to the complete TikTok cookie jar (not only `sessionid`) and syncs the updated
  cookies back to the API using an HMAC-signed callback bound to the active browser session ID.
  Stale callbacks are rejected, and the account JSON remains writable only by the API.
- The noVNC container receives the account directory read-only and the browser-profile directory
  read/write. Browser profile data survives container restarts.

### Publishing and account preservation

- Keeps the existing cookie-based publishing implementation. Publishing jobs do not start a GUI
  browser and do not depend on the persistent browser being open.
- Keeps existing account JSON files and account rows.
- Adds database migrations for persistent-browser session ownership and retirement of the old
  external-profile integration. Old linked-profile rows are retained as cookie accounts marked as
  needing session validation/re-login; the migration does not delete account rows or account files.
- Removes the external-profile UI, API routes, service, host-agent scripts and Compose environment
  variables from the active source tree.

### Backup and restore

- Adds `tools/autotok_backup.py` with `create`, `verify` and `restore` commands.
- Adds `tools/backup_autotok.sh` and `tools/restore_autotok.sh`; these stop application containers
  before copying/replacing runtime data and restart them on exit.
- The backup contains the operational data directory, including SQLite, account JSON sessions,
  videos, legacy runtime files and persistent Chromium profiles, plus the complete project source
  and configuration. `.git`, dependency folders, caches, build output, temporary files and prior
  backup archives are omitted. `.env` is included when present unless `--exclude-env` is supplied.
- Every archived file is recorded in a manifest with size, mode and SHA-256 checksum. The archive is
  verified before being finalized and again before restore.
- Restore creates a pre-restore safety ZIP before replacing the data directory, restores backed-up
  project source files as an overlay without deleting unrelated local files, and leaves the current
  `.env` untouched unless `--restore-env` is explicitly supplied.
- Checksum verification streams archive members in 1 MiB chunks instead of loading large videos or
  browser-profile files fully into memory.

### Additional fixes

- Rejects private scheduled uploads at the API boundary, matching the existing frontend rule.
- Makes video-library upload naming collision-safe for simultaneous uploads and publishes completed
  video files with mode `0644` so ordinary host-side tools can read them.

## Applying the package

Extract this package to a temporary directory, then run its included apply script. It creates a source
archive and a verified runtime-data ZIP, stops the services, copies the upgraded source without
overwriting `data/` or `.env`, removes the active legacy integration files, rebuilds and restarts:

```bash
./tools/apply_upgrade.sh ~/TiktokAutoUploader
```

An optional second argument selects the backup directory. The script requires Docker Compose, rsync
and Python 3. It detects when Docker needs `sudo`, runs the backup with the permissions needed to
read protected account files, and does not overwrite the runtime `data/` directory or `.env`.

After the upgrade:

1. Open Accounts and test **Open Profile** on one account before opening many profiles. Confirm that
   TikTok is already logged in and that **Close Profile** works.
2. Check one account session and perform a small test upload. Confirm the normal cookie-based
   publishing path still works.
3. Verify a backup with `python3 tools/autotok_backup.py verify BACKUP.zip` before relying on it.

Do not delete the existing `data/` directory. The first application startup runs the database
migration automatically.

## Verification performed for this corrected package

- `python -m compileall -q autotok web tools tests`: passed.
- `bash -n tools/apply_upgrade.sh tools/backup_autotok.sh tools/restore_autotok.sh`: passed.
- `pytest -q tests/test_backup.py`: 3 passed, including full project-source backup/restore and
  preserving the current `.env` unless explicitly requested.
- `pytest -q tests/test_novnc.py`: 7 passed using a temporary import stub for the unrelated
  `requests-auth-aws-sigv4` dependency, which is not installed in this environment. This includes
  the test that changes to non-session TikTok cookies alter the sync fingerprint.
- The API test module could not be collected because `sqlmodel` is not installed, so the new
  video-file permission assertion has not been runtime-tested here.
- A separate temporary-project round-trip verified that a source file is included and restored.
- Docker image builds, frontend build/type-checking, and real Chromium/noVNC runtime tests were not
  run. Verify these on the target Docker installation before removing the old project or backups.
