# Connecting Zite to the Debian AutoTok file API — DEPLOYED

**Status: working end-to-end (verified 2026-12-26).**

- Zite workspace: **AutoTok Debian Bridge**
  (`app.zite.com/workspace/autotok-debian-bridge-27adfce0775ccb0f`)
- Zite app: **Debian Files** — https://ud6k124wau.zite.so (internal, org-only)
- It browses/reads/writes the REAL repo `/home/user/TiktokAutoUploader`
  through `editor-dev` → cloudflared tunnel. Saves hot-reload the dev app
  at http://127.0.0.1:5173 (Vite HMR) and restart `api-dev` (:8001,
  uvicorn --reload). Verified: a subtitle edit saved via the Zite UI
  appeared in the running app within ~1s.

The sections below describe the API contract and were used to build it.

---

# Connecting Zite's own AI to the Debian AutoTok file API

Zite's builder AI can edit the **real AutoTok source files on the Debian
machine** through a small HTTPS file API. This document is the exact prompt
to paste into the Zite chat, plus the contract the API implements.

## 1. Prerequisites (check first)

- The deployed app `https://krdqw7xzs5.zite.so` currently returns
  `403 This app is unavailable` (Cloudflare edge). In the Zite dashboard,
  open the **AutoTok(1)** project and **republish/redeploy** the app so the
  public URL works again. The builder chat works even while the deployed
  URL is down, but publishing is required for the app's server functions
  to run.

## 2. Connection details

```
Base URL : https://ever-coordinates-whatever-hitting.trycloudflare.com
Auth     : Authorization: Bearer <EDIT_TOKEN>
```

`<EDIT_TOKEN>` is on the Debian machine at
`~/.config/autotok-agent/edit_token` — run `cat ~/.config/autotok-agent/edit_token`
there and paste the value into Zite. **The token will be stored inside the
Zite app** (server-side only — never expose it to client-side code). Rotate
it any time by replacing that file and restarting `editor-dev`.

> The tunnel URL is ephemeral. If the `autotok-edit-tunnel` container on
> Debian restarts, the URL changes — get the new one with
> `sudo docker logs autotok-edit-tunnel | grep trycloudflare`.

## 3. API contract

All endpoints are repo-relative to `/home/user/TiktokAutoUploader`.
Denied (always 403): `.env*`, `data/`, `backups/`, `.git/`, `node_modules/`,
binary files, review artifacts. No delete, no rename, no shell.

| Call | Result |
|---|---|
| `GET /api/tree?path=<dir>` | `{path, entries:[{name,path,dir,size,mtime,editable}]}` |
| `GET /api/file?path=<file>` | `{path, content, mtime}` |
| `PUT /api/file?path=<file>` | body = raw UTF-8 content → `{ok,path,bytes}` |
| `POST /api/file` `{"path","content"}` | same, for creating files |

Example:

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "https://ever-coordinates-whatever-hitting.trycloudflare.com/api/tree?path=web/frontend/src"
```

## 4. Prompt to paste into Zite AI

```
Add a "Debian Files" page to this app that lets me browse and edit the real
AutoTok source code on my Debian machine through a remote file API.

Backend (server functions only — the token must never reach the browser):

1. Create src/lib/debian.server.ts with a helper `debianFetch(path, init)`
   that calls the external API below with the bearer token read from a
   server-side setting/secret, and returns parsed JSON or throws a clean
   ZiteError on non-2xx.

2. Server functions:
   - repoTree(path)  → GET /api/tree?path=
   - repoRead(path)  → GET /api/file?path=
   - repoWrite(path, content) → PUT /api/file?path=  (raw body = content)

3. API details:
   - Base URL: https://ever-coordinates-whatever-hitting.trycloudflare.com
   - Header: Authorization: Bearer <EDIT_TOKEN>
   - GET /api/tree?path=<dir> returns {path, entries:[{name,path,dir,size,mtime,editable}]}
   - GET /api/file?path=<file> returns {path, content, mtime}
   - PUT /api/file?path=<file> accepts the raw file text as the request body
     and returns {ok, path, bytes}
   - Paths are relative to the repo root (e.g. "web/frontend/src/pages/Thought.tsx").
   - Some paths return 403 (secrets, data/, backups/) — show that error to me.

Frontend:

4. Add route /files under the app layout with a two-pane editor: lazy file
   tree on the left (click a .ts/.tsx/.py/.json/.md file to open), a code
   textarea on the right, and a Save button that calls repoWrite. Show a
   status line (saved / error / path denied). Match the existing design
   system and sidebar — add a "Repo Files" nav item with a folder icon.

5. After building, publish the app and confirm the page loads.
```

## 5. Verify the live change

Once Zite saves a file through the page:

- **Frontend files** (`web/frontend/src/**`): hot-reload instantly — open
  http://127.0.0.1:5173 and the change is already visible.
- **Backend files** (`web/api/**`, `autotok/**`): the dev API restarts in
  ~1s (`api-dev` runs uvicorn `--reload`).
- **Production** (http://127.0.0.1:3000) is NOT affected — it only updates
  on the normal git → CI → deploy pipeline.

Quick check on Debian after a Zite save:

```bash
sudo docker logs tiktokautouploader-web-dev-1 --since 1m | grep hmr
sudo docker logs tiktokautouploader-api-dev-1 --since 1m | tail -5
```

## 6. Alternative path (already configured)

The desktop agent (`~/autotok-agent`, v2.3.0) also implements a `repo_file`
task type (ops: list/stat/read/write/mkdir/search) over the existing
outbound-only Zite agent protocol — no inbound port needed. If you would
rather have the Files page queue agent tasks than call the tunnel directly,
ask Zite AI to add a `repo_file` task type + server functions instead; the
agent already speaks it. This path survives tunnel URL changes.
