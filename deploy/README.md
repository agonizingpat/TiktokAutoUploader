# AutoTok automatic deployment

Every 3 minutes this checks `fork/main`. When there's a new commit whose GitHub
**CI** workflow passed, it backs up AutoTok, updates the code, rebuilds,
restarts and checks health. If anything fails, it rolls back to the previous commit.

Nothing here is installed or running until you follow the steps below.

## What it never does

- Run `git clean`, `docker compose down`, `-v`, `docker system prune`, or delete files.
- Touch `.env` or `data/` (database, sessions, browser profiles, VPN configs, videos).
  Both are git-ignored, so git updates and rollbacks leave them alone.
- Overwrite local edits: it stops if tracked files have uncommitted changes,
  the branch isn't `main`, or history has diverged.
- Need GitHub write access. It reads CI results from GitHub's public API.

## Files

| File | Purpose |
|---|---|
| `deploy.sh` | The deployer. Installed as `/usr/local/sbin/autotok-deploy` |
| `autotok-deploy.service` | systemd unit that runs one deployment check as root |
| `autotok-deploy.timer` | Runs the service 3 minutes after the previous check finished |

## Requirements

Debian with Docker Compose v2, `git`, `curl`, `python3`, and `util-linux` (`flock`, `runuser`).

```bash
sudo apt-get install -y git curl python3 util-linux
```

The repo at `/home/user/TiktokAutoUploader`, owned by `user`, on branch `main`, with
a remote named `fork` pointing at `agonizingpat/TiktokAutoUploader`:

```bash
cd /home/user/TiktokAutoUploader
git remote -v                      # should list: fork  ...agonizingpat/TiktokAutoUploader...
git branch --show-current          # main
git status                         # no modified tracked files
```

Use a read-only remote URL. The HTTPS URL needs no credentials because the repo is public:

```bash
git remote set-url fork https://github.com/agonizingpat/TiktokAutoUploader.git
```

(Or use SSH with a GitHub **deploy key** left as read-only, with "Allow write access" unchecked.)

## Install

```bash
cd /home/user/TiktokAutoUploader
git fetch fork main && git merge --ff-only fork/main   # get the deploy/ folder

sudo install -m 0755 deploy/deploy.sh /usr/local/sbin/autotok-deploy
sudo install -m 0644 deploy/autotok-deploy.service /etc/systemd/system/
sudo install -m 0644 deploy/autotok-deploy.timer   /etc/systemd/system/
sudo systemctl daemon-reload
```

Optional settings. The defaults already match this server, so only create this file to change them:

```bash
sudo tee /etc/default/autotok-deploy >/dev/null <<'CONF'
AUTOTOK_REPO_DIR=/home/user/TiktokAutoUploader
AUTOTOK_REPO_USER=user
AUTOTOK_REMOTE=fork
AUTOTOK_BRANCH=main
AUTOTOK_REQUIRED_WORKFLOWS=CI
AUTOTOK_BACKUP_DIR=/var/backups/autotok-deploy
CONF
```

Optional: GitHub allows 60 unauthenticated API calls an hour, which is enough for these checks. For a higher
limit, create a **fine-grained token** with access to only this repo and only
*Actions: Read-only*, then:

```bash
sudo install -d -m 700 /etc/autotok-deploy
sudo sh -c 'umask 077; cat > /etc/autotok-deploy/github-token'   # paste token, Enter, Ctrl-D
```

## Test once by hand, then turn it on

```bash
sudo systemctl start autotok-deploy.service     # one check; deploys only if there's a new CI-passed commit
sudo journalctl -u autotok-deploy -n 50 --no-pager
sudo systemctl enable --now autotok-deploy.timer
systemctl list-timers autotok-deploy.timer
```

## Day to day

```bash
sudo tail -f /var/log/autotok-deploy.log          # deployments, commit IDs, errors
sudo journalctl -u autotok-deploy -f              # every check, including "up to date"
sudo systemctl stop autotok-deploy.timer          # pause automatic deployments
sudo systemctl start autotok-deploy.timer         # resume
```

- **Backups:** one zip per deployment in `/var/backups/autotok-deploy/`, readable only by root.
  These are never deleted automatically, so remove old ones yourself when disk gets full.
- **Downtime:** api, scheduler, novnc and webapp stop briefly during each backup, so the
  SQLite database and browser profiles are copied consistently. Then they're rebuilt and restarted.
- **A failed commit** is skipped until a newer commit lands on `main`. The state is in `/var/lib/autotok-deploy/`.
- **Rollback** restores the previous code only. Data is not rolled back automatically, so
  restore from the backup zip with `tools/restore_autotok.sh` if a change damaged data.
- **Updating the deployer itself:** changes to `deploy/` in git don't take effect until you
  re-run the `sudo install ...` lines above. That's deliberate.

## Uninstall

```bash
sudo systemctl disable --now autotok-deploy.timer
sudo rm /etc/systemd/system/autotok-deploy.{service,timer} /usr/local/sbin/autotok-deploy
sudo systemctl daemon-reload
```
