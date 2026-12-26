# AutoTok automatic deployment

Every 3 minutes the server checks `fork/main` on GitHub
(`agonizingpat/TiktokAutoUploader`). When there's a newer commit and the GitHub
**CI** workflow has passed for that exact commit, it:

1. backs up AutoTok with `tools/backup_autotok.sh` (stops if the backup fails),
2. fast-forwards `/home/user/TiktokAutoUploader` to that commit,
3. runs `docker compose build` and `docker compose up -d`,
4. checks the API, database read, dashboard, dashboard→API proxy, noVNC and
   every long-running service, then waits 30 s to catch crash loops,
5. if anything fails: resets the code to the previous commit, rebuilds,
   restarts and checks health again.

It never runs `git clean`, `git stash`, `docker compose down`, volume removal
or prune, and never touches `.env`, `data/` (database, sessions, browser
profiles, VPN configs, videos), `backups/` or other untracked files. Rollback
restores **code only**, never data.

It stops without deploying when: tracked files have local edits, the branch
isn't `main`, local `main` has diverged from `fork/main`, the `fork` remote
doesn't point at `agonizingpat/TiktokAutoUploader`, CI is pending, missing,
failed, cancelled or can't be read, or an untracked file is in the way of a new
tracked file. Untracked files (like your backups) are never deleted or overwritten.

No GitHub credentials are stored: CI status comes from GitHub's public API.

---

## Step 0 (once, on GitHub): turn on Actions for the fork

GitHub doesn't run workflows in a forked repository until you allow it, and
the deployer only deploys commits whose CI passed.

1. Open https://github.com/agonizingpat/TiktokAutoUploader/actions
2. Click **"I understand my workflows, go ahead and enable them"**.

Only pushes to `main` start **CI**; the other workflows (PyPI, npm, Go
releases) only run when you publish a GitHub release.

Commits pushed **before** this step never get a CI run, so after enabling,
one new commit on `main` is needed (ask Zite for any change). Then check that
the commit shows a green CI check in the Actions tab before step 4.

---

## Installation (on the Debian server)

Copy and paste one block at a time. Nothing deploys until step 4.

### 1. Check the repository

```bash
cd /home/user/TiktokAutoUploader
sudo apt-get install -y git curl python3 util-linux
docker compose version            # must print v2.x
git remote get-url fork           # must contain agonizingpat/TiktokAutoUploader
git branch --show-current         # must print: main
git status --short --untracked-files=no   # must print nothing
git fetch fork refs/heads/main:refs/remotes/fork/main
git merge-base --is-ancestor HEAD fork/main && echo "OK: can fast-forward"
git log --oneline HEAD..fork/main # the commits the first deployment will apply
```

If `fork` uses an SSH URL with a key that can push, switch it to read-only HTTPS
(the repo is public, so no credentials are needed):

```bash
git remote set-url fork https://github.com/agonizingpat/TiktokAutoUploader.git
```

If `git status` lists modified files, or the ancestor check doesn't print OK,
stop and sort that out first (see **Recovery**). The deployer refuses to run in
that state on purpose.

### 2. Install the deployer files

This copies the files straight out of `fork/main` **without** changing your
checked-out code, so the first manual run below really deploys.

```bash
cd /home/user/TiktokAutoUploader
git show fork/main:deploy/deploy.sh              | sudo tee /usr/local/sbin/autotok-deploy >/dev/null
git show fork/main:deploy/autotok-deploy.service | sudo tee /etc/systemd/system/autotok-deploy.service >/dev/null
git show fork/main:deploy/autotok-deploy.timer   | sudo tee /etc/systemd/system/autotok-deploy.timer >/dev/null
sudo chmod 0755 /usr/local/sbin/autotok-deploy
sudo chmod 0644 /etc/systemd/system/autotok-deploy.service /etc/systemd/system/autotok-deploy.timer
sudo bash -n /usr/local/sbin/autotok-deploy && echo "script syntax OK"
sudo systemd-analyze verify /etc/systemd/system/autotok-deploy.service /etc/systemd/system/autotok-deploy.timer
sudo systemctl daemon-reload
git status --short --untracked-files=no   # still nothing: your code is unchanged
```

The defaults already match this server (project `/home/user/TiktokAutoUploader`,
user `user`, remote `fork`, branch `main`). No settings file is needed.

### 3. Optional settings

Only if you need to change something, create `/etc/default/autotok-deploy`, e.g.:

```bash
sudo tee /etc/default/autotok-deploy >/dev/null <<'CONF'
# AUTOTOK_HEALTH_TIMEOUT_SECONDS=240
# AUTOTOK_BACKUP_DIR=/var/backups/autotok-deploy
# Accept backups that are verified but "not recovery-ready" (backup exit code 2):
# AUTOTOK_ALLOW_BACKUP_NOT_READY=1
CONF
```

### 4. First deployment test (manual)

Make sure the newest commit on `main` has a green CI check (Step 0), then:

```bash
sudo systemctl start autotok-deploy.service
sudo journalctl -u autotok-deploy -n 100 --no-pager
sudo tail -n 100 /var/log/autotok-deploy.log
cd /home/user/TiktokAutoUploader && git log --oneline -1   # should now equal fork/main
```

`systemctl start` waits until the run finishes (several minutes if Docker
images rebuild). A good run ends with `=== Deployed <commit> successfully.`
Then open http://127.0.0.1:3000/ and check Accounts, Videos and Schedules.

If it says `CI still running` or `No CI run found`, wait for the green check on
GitHub and run the same command again. If it fails, see **Recovery**.

### 5. Turn on automatic deployment

```bash
sudo systemctl enable --now autotok-deploy.timer
systemctl list-timers autotok-deploy.timer
```

From now on, every commit pushed to `main` is deployed about 3 minutes after its
CI passes. No pull request, approval or manual action is needed.

---

## Everyday commands

```bash
sudo tail -f /var/log/autotok-deploy.log        # deployments: times, commits, results, errors
sudo journalctl -u autotok-deploy -f            # every check, including "Up to date"
systemctl list-timers autotok-deploy.timer      # next check
sudo systemctl stop autotok-deploy.timer        # PAUSE automatic deployment
sudo systemctl start autotok-deploy.timer       # RESUME
sudo systemctl start autotok-deploy.service     # check/deploy right now
```

- **Backups**: one zip per deployment in `/var/backups/autotok-deploy/` (root
  only; it includes `.env` and sessions, so treat it like a password file).
  Never deleted automatically, so remove old ones yourself when disk fills up.
- **Downtime**: api, scheduler, novnc and webapp stop briefly for each backup.
- **Failed commit**: rolled back and skipped until a newer commit arrives.
- **CI failed or cancelled**: not deployed. If you re-run CI on GitHub and it
  passes, the next check deploys it.
- **Updating the deployer**: edits to `deploy/` in git don't change the
  installed copy. Re-run step 2 to update it (that's deliberate).

---

## Recovery

**Deployment failed and rolled back.** The log says why. The previous code is
running again. To retry the same commit after fixing the cause on the server
(for example disk space):

```bash
sudo rm /var/lib/autotok-deploy/last_failed      # deployer state only, not AutoTok data
sudo systemctl start autotok-deploy.service
```

**Log says CRITICAL (rollback not healthy).** Pause, then inspect:

```bash
sudo systemctl stop autotok-deploy.timer
cd /home/user/TiktokAutoUploader
sudo docker compose ps -a
sudo docker compose logs --tail=100 api scheduler novnc webapp
git log --oneline -3
```

To rebuild the code that's checked out now: `sudo docker compose build && sudo docker compose up -d`.
To return to a specific known-good commit (code only; `.env` and `data/` stay):

```bash
cat /var/lib/autotok-deploy/last_good            # last commit that deployed OK
git reset --hard <commit>                        # run as user, not root
sudo docker compose build && sudo docker compose up -d
```

`git merge-base --is-ancestor HEAD fork/main` must still pass afterwards for
automatic deployment to resume.

**Data was damaged by a change** (the rollback never restores data):

```bash
sudo systemctl stop autotok-deploy.timer
cd /home/user/TiktokAutoUploader
sudo ls -lt /var/backups/autotok-deploy/
sudo bash tools/restore_autotok.sh /var/backups/autotok-deploy/<file>.zip   # keeps current .env
```

**"Tracked files have local changes".** Someone edited files on the server.
Look with `git status` and `git diff`. Commit those changes to GitHub through
Zite instead, then restore the file on the server with `git checkout -- <file>`
(run as user). The deployer never discards them for you.

**"Diverged".** Local `main` has commits that aren't on `fork/main`. Check
with `git log --oneline fork/main..HEAD`. Push those commits to
`agonizingpat/TiktokAutoUploader` (or drop them deliberately) so local `main`
is behind `fork/main` again.

**"Fast-forward refused".** An untracked file has the same path as a file the
new commit adds. Move that file elsewhere yourself, then start the service again.

**"Backup failed (exit 2)".** The archive was created and verified, but the
backup tool says it isn't fully recovery-ready (details are in the deploy log,
e.g. browser profiles without a callback secret). Fix the cause, or accept it
with `AUTOTOK_ALLOW_BACKUP_NOT_READY=1` in `/etc/default/autotok-deploy`.

---

## Uninstall

```bash
sudo systemctl disable --now autotok-deploy.timer
sudo rm -f /etc/systemd/system/autotok-deploy.service /etc/systemd/system/autotok-deploy.timer /usr/local/sbin/autotok-deploy
sudo systemctl daemon-reload
```

This leaves the code, data, `.env`, backups (`/var/backups/autotok-deploy`),
log (`/var/log/autotok-deploy.log`) and state (`/var/lib/autotok-deploy`) in place.
