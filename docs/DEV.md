# Development setup (live-reload, production untouched)

Production keeps running exactly as deployed by `deploy/deploy.sh`. The dev
stack lives entirely in `docker-compose.dev.yml` + `web/frontend/vite.config.dev.ts`
— both new files — behind the `dev` compose profile, so nothing here is loaded
or started by `docker compose build` / `up -d`.

## Start

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml --profile dev up -d
```

- **UI with hot reload:** http://127.0.0.1:5173 (Vite + React Fast Refresh)
- **API with auto-reload:** http://127.0.0.1:8001 (`uvicorn --reload`)

Editing `web/frontend/src/**` hot-reloads the browser instantly. Editing
`web/api/**` or `autotok/**` restarts the api-dev process in ~1s.

## Stop (production keeps running)

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml --profile dev stop api-dev scheduler-dev web-dev
```

## What runs where

| Service      | Source of truth            | Reload mechanism                     |
|--------------|----------------------------|--------------------------------------|
| web-dev      | `./web/frontend` bind-mount| Vite HMR (instant)                   |
| api-dev      | `./web/api`, `./autotok`   | uvicorn `--reload` (~1s)             |
| scheduler-dev| `./web/scheduler`, `./web/api`, `./autotok` | manual `restart` (no reload flag) |

The dev services reuse the production `tiktok-api` / `tiktok-scheduler`
images for dependencies; the bind mounts shadow the baked-in code.

## Safety notes

- Dev and prod share `./data` (SQLite WAL + account files). Concurrent access
  is safe; the scheduler's atomic job claims mean a job can't run twice even
  with both schedulers polling.
- `api-dev` runs with `AUTOTOK_FYP_WORKER=0`: the production api's FYP worker
  keeps processing sessions from the shared DB, so FYP works in dev without a
  second worker racing it.
- Vite dev proxies `/api`, `/novnc`, `/websockify`, `/_vnc_auth` and
  `/vpn-browser` to the compose network like production nginx does. One
  difference: nginx's `auth_request` VNC gate is not replicated in dev, so the
  noVNC websocket is reachable on :5173 while a login/profile browser is
  active. Dev-only, localhost-bound — acceptable for development.
- The dev web server binds `127.0.0.1:5173`; the dev API binds
  `127.0.0.1:8001`. Nothing is exposed beyond localhost.

## Browser-based editing (Zite) — proposed secure design

Goal: let a browser IDE edit the real files in this repo and see changes live,
without GitHub and without exposing a shell or unrestricted filesystem.

Recommended: a dedicated **`edit-dev` service** in this same overlay file,
bound to `127.0.0.1` only, that exposes a small scoped HTTP API:

- **Allowlist, not open FS:** read/write restricted to source roots
  (`web/`, `autotok/`, `tests/`, `docs/`) and file extensions
  (`.py .ts .tsx .js .jsx .json .yml .yaml .md .css .html .toml .cfg`).
- **No shell, no delete, no rename outside the allowlist**; writes are atomic
  (temp file + rename) and size-capped (e.g. 1 MB).
- **Auth:** bearer token from `.env` (`AUTOTOK_EDIT_TOKEN`), compared in
  constant time; the service refuses to start without it. Never committed.
- **Audit log:** every write appends to `data/edit-audit.log` (path, size,
  timestamp, token fingerprint — not the token).
- **Read-only by default for sensitive paths:** `.env*`, `data/`, `backups/`,
  `*.before-*` are hard-denied regardless of allowlist.
- Optionally pair with a static file-browser UI or point Zite's remote/file
  provider at `http://127.0.0.1:PORT`. Because web-dev already serves the app
  with HMR, edits through this API appear live in the browser automatically.

This keeps Zite as a thin client: it can only touch allowlisted source files
over HTTPS-local HTTP, cannot execute commands, and cannot reach secrets,
databases, or backups. If a fuller IDE is wanted later, `code-server` in a
container with the terminal disabled and the same token auth is a reasonable
step up — but the scoped API above is the smallest safe surface.

## Remote file-edit API (for Zite / external tools)

`editor-dev` also serves a small REST API for editing the real repo files.
It is bound to `127.0.0.1:8090` and requires a bearer token.

- `GET  /api/tree?path=<dir>` — list directory entries
- `GET  /api/file?path=<file>` — `{path, content, mtime}` (text files only)
- `PUT  /api/file?path=<file>` — body = raw file content; atomic write
- `POST /api/file` with `{"path": ..., "content": ...}` also works for create
- Optional `GET /` serves a minimal browser editor UI.

Auth: `Authorization: Bearer <token>` (or `?token=`). The token is generated
once at `~/.config/autotok-agent/edit_token` (mode 600) and mounted into the
container as a Docker secret — it is NOT in `.env` or this repo. Rotate by
replacing that file and `docker compose ... up -d editor-dev`.

Denylist (always 403): `.env*`, `data/`, `backups/`, `.git/`, `node_modules/`,
review/backup artifacts, binary extensions. No delete/rename/shell.

### Public tunnel (cloudflared quick tunnel)

A `cloudflared` container (`autotok-edit-tunnel`) exposes `127.0.0.1:8090`
at a random `https://*.trycloudflare.com` URL — see
`docker logs autotok-edit-tunnel` for the current URL. The URL changes if
the container is recreated; for a stable hostname create a named Cloudflare
tunnel in your Cloudflare account and point it at `http://127.0.0.1:8090`.

Example:

```bash
BASE="https://<tunnel>.trycloudflare.com"
TOKEN=$(cat ~/.config/autotok-agent/edit_token)
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/tree?path=web/frontend/src"
curl -X PUT -H "Authorization: Bearer $TOKEN" --data-binary @file.ts \
  "$BASE/api/file?path=web/frontend/src/pages/Thought.tsx"
```

Frontend writes hot-reload via Vite; backend writes restart `api-dev`
(uvicorn `--reload`) within ~1s.
