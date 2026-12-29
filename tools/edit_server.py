"""Localhost-only file editor backend for browser-based editing (Zite).

Serves a minimal file tree + editor UI and a small REST API over the repo
checkout, so edits land on the real files that api-dev (uvicorn --reload) and
web-dev (Vite HMR) are already watching.

Safety model (deliberately minimal but not wide open):
  * binds 127.0.0.1 only — never reachable off this machine;
  * all paths are resolved under REPO_ROOT and may not escape it;
  * sensitive paths are hard-denied: .git, .env*, data/, backups/, node_modules,
    and the *.before-*/*.backup review artifacts;
  * writes are atomic (temp file + rename) and size-capped;
  * no delete/rename/move endpoints — editors only read and write.

Optional shared-secret gate: set AUTOTOK_EDIT_TOKEN and every /api call must
send it as `Authorization: Bearer <token>` or `?token=`. Unset = localhost
only, no token (fine for a single-user Debian box).
"""
from __future__ import annotations

import os
import secrets
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

REPO_ROOT = Path(os.getenv("AUTOTOK_REPO", "/repo")).resolve()
MAX_FILE_BYTES = int(os.getenv("AUTOTOK_EDIT_MAX_BYTES", str(2 * 1024 * 1024)))
TOKEN = os.getenv("AUTOTOK_EDIT_TOKEN", "")
TOKEN_FILE = os.getenv("AUTOTOK_EDIT_TOKEN_FILE", "")
if not TOKEN and TOKEN_FILE:
    try:
        TOKEN = Path(TOKEN_FILE).read_text().strip()
    except OSError:
        TOKEN = ""

# Never listable/editable, even though they live under REPO_ROOT.
DENIED_PARTS = {".git", "node_modules", "data", "backups", "__pycache__", ".pytest_cache"}
DENIED_NAMES = {".env"}
DENIED_SUFFIXES = (".before-array-import", ".before-json-import", ".before-safe-import",
                   ".before-import-feedback", ".before-paste-json", ".backup",
                   ".before-autotok-fix", ".backup-20261223-223623")
TEXT_SUFFIXES = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".json", ".yml", ".yaml",
    ".md", ".txt", ".css", ".html", ".toml", ".cfg", ".ini", ".sh", ".conf",
    ".dockerfile", ".gitignore", ".env.example",
}
SKIP_DIRS = DENIED_PARTS | {"dist", ".venv", "venv", "autotok_fyp_v5"}

app = FastAPI(title="autotok local editor", docs_url=None, redoc_url=None)


def _resolve(rel: str) -> Path:
    """Resolve a repo-relative path, refusing escapes and denied locations."""
    rel = (rel or "").lstrip("/")
    candidate = (REPO_ROOT / rel).resolve()
    try:
        candidate.relative_to(REPO_ROOT)
    except ValueError:
        raise HTTPException(403, "path outside repository")
    parts = set(candidate.relative_to(REPO_ROOT).parts)
    name = candidate.name
    if parts & DENIED_PARTS or name in DENIED_NAMES or name.startswith(".env"):
        raise HTTPException(403, "path is not editable")
    if any(name.endswith(s) for s in DENIED_SUFFIXES):
        raise HTTPException(403, "backup/review artifact is not editable")
    return candidate


def _auth(request: Request) -> None:
    if not TOKEN:
        return
    auth = request.headers.get("authorization", "")
    token = auth[7:] if auth.lower().startswith("bearer ") else request.query_params.get("token", "")
    if not secrets.compare_digest(token, TOKEN):
        raise HTTPException(401, "bad or missing token")


@app.middleware("http")
async def _guard(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        try:
            _auth(request)
        except HTTPException as e:
            return JSONResponse({"detail": e.detail}, status_code=e.status_code)
    return await call_next(request)


@app.get("/api/tree")
def tree(path: str = "") -> dict:
    """List one directory level (name, kind, size, mtime)."""
    target = _resolve(path) if path else REPO_ROOT
    if not target.is_dir():
        raise HTTPException(404, "not a directory")
    entries = []
    try:
        children = sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    except OSError as e:
        raise HTTPException(500, f"cannot read directory: {e}")
    for c in children:
        rel = c.relative_to(REPO_ROOT).as_posix()
        try:
            _resolve(rel)  # enforce denylist per child
        except HTTPException:
            continue
        if c.is_dir() and c.name in SKIP_DIRS:
            continue
        try:
            st = c.stat()
        except OSError:
            continue
        entries.append({
            "name": c.name, "path": rel, "dir": c.is_dir(),
            "size": st.st_size, "mtime": int(st.st_mtime),
            "editable": c.is_file() and (c.suffix.lower() in TEXT_SUFFIXES or c.name in {"Dockerfile", ".gitignore", ".dockerignore"}),
        })
    return {"path": path, "entries": entries}


@app.get("/api/file")
def read_file(path: str) -> dict:
    target = _resolve(path)
    if not target.is_file():
        raise HTTPException(404, "not a file")
    if target.stat().st_size > MAX_FILE_BYTES:
        raise HTTPException(413, "file too large to edit")
    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise HTTPException(415, "binary file")
    return {"path": path, "content": text, "mtime": int(target.stat().st_mtime)}


@app.put("/api/file")
async def write_file(path: str, request: Request) -> dict:
    target = _resolve(path)
    if target.is_dir():
        raise HTTPException(400, "path is a directory")
    body = await request.body()
    if len(body) > MAX_FILE_BYTES:
        raise HTTPException(413, "content too large")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(415, "content must be UTF-8 text")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + f".tmp-{os.getpid()}-{int(time.time()*1000)}")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o644)  # containers run non-root; keep files world-readable
    os.replace(tmp, target)  # atomic on the same filesystem
    return {"ok": True, "path": path, "bytes": len(body)}


INDEX_HTML = """<!doctype html><meta charset=utf-8><title>autotok editor</title>
<style>
body{font:14px/1.4 system-ui;margin:0;display:flex;height:100vh}
#tree{width:280px;overflow:auto;border-right:1px solid #ddd;padding:8px}
#tree div{padding:2px 4px;cursor:pointer;white-space:nowrap}
#tree div:hover{background:#eee}#tree .d{color:#888}
#main{flex:1;display:flex;flex-direction:column}
#bar{padding:6px 10px;border-bottom:1px solid #ddd;display:flex;gap:8px;align-items:center}
#bar input{flex:1;font:13px monospace}
#ed{flex:1;width:100%;border:0;resize:none;font:13px/1.5 ui-monospace,monospace;padding:10px;box-sizing:border-box}
#msg{font-size:12px;color:#666}
button{padding:4px 12px}
</style>
<div id=tree></div>
<div id=main><div id=bar><b id=path>.</b><input id=newpath placeholder="new file path, e.g. web/api/foo.py"><button onclick=saveNew()>Create</button><button onclick=save()>Save</button><span id=msg></span></div><textarea id=ed spellcheck=false></textarea></div>
<script>
let cur=null;
const $=id=>document.getElementById(id);
async function api(p,o){const r=await fetch('/api'+p,o);if(!r.ok)throw new Error(await r.text());return r.json()}
async function ls(p){const d=await api('/tree?path='+encodeURIComponent(p||''));$('tree').innerHTML='';
 for(const e of d.entries){const div=document.createElement('div');
  div.textContent=(e.dir?'📁 ':'📄 ')+e.name;div.className=e.dir?'d':'';
  div.onclick=()=>e.dir?ls(e.path):open(e.path);$('tree').appendChild(div)}}
async function open(p){try{const f=await api('/file?path='+encodeURIComponent(p));cur=p;$('path').textContent=p;$('ed').value=f.content;$('msg').textContent=''}catch(e){$('msg').textContent=e.message}}
async function save(){if(!cur)return;await api('/file?path='+encodeURIComponent(cur),{method:'PUT',body:$('ed').value});$('msg').textContent='saved '+new Date().toLocaleTimeString()}
async function saveNew(){const p=$('newpath').value.trim();if(!p)return;await api('/file?path='+encodeURIComponent(p),{method:'PUT',body:''});$('newpath').value='';ls(cur?cur.split('/').slice(0,-1).join('/'):'');open(p)}
ls('');
</script>"""


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return INDEX_HTML


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "root": str(REPO_ROOT)}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("PORT", "8090")))
