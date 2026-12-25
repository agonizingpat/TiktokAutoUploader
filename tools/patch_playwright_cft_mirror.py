#!/usr/bin/env python3
"""Patch Playwright Chromium-for-Testing URL to the Yandex mirror using its matching TLS hostname."""
from pathlib import Path
import os
import re
import tempfile
import playwright

MIRROR = "https://mirror.yandex.ru/mirrors/storage.googleapis.com/chrome-for-testing-public"
OLD_PATH = "builds/cft/${browserVersion}/${suffix}"
NEW_PATH = "${browserVersion}/${suffix}"
ROOT = Path(playwright.__file__).resolve().parent
DRIVER = ROOT / "driver"
if not DRIVER.is_dir():
    raise SystemExit(f"Playwright driver directory not found: {DRIVER}; no file changed.")

# Python wheels bundle the Node driver below playwright/driver, but its exact
# nested layout has changed. Search all JS module extensions, not one guessed path.
files = []
for pattern in ("*.js", "*.cjs", "*.mjs"):
    files.extend(p for p in DRIVER.rglob(pattern) if p.is_file())
candidates = []
already = []
for path in sorted(set(files)):
    try:
        data = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        continue
    if OLD_PATH in data and "https://cdn.playwright.dev" in data:
        candidates.append((path, data))
    if NEW_PATH in data and MIRROR in data:
        already.append(path)
if not candidates:
    if len(already) == 1:
        print(f"CFT mirror already configured: {already[0]}")
        raise SystemExit(0)
    raise SystemExit(
        "Could not identify exactly one unpatched Playwright CFT registry module. "
        f"Unpatched matches=0; already-patched matches={len(already)}. No file changed."
    )
if len(candidates) != 1:
    raise SystemExit(f"Found {len(candidates)} possible CFT registry modules; no file changed.")
path, source = candidates[0]

# Parse the enclosing function body. Playwright's bundled driver uses a named
# cftUrl function; allow function declarations with optional async formatting.
match = re.search(r"\bfunction\s+cftUrl\s*\([^)]*\)\s*\{", source)
if not match:
    raise SystemExit(f"CFT path found but cftUrl function declaration was not recognized in {path}; no file changed.")
open_brace = source.find("{", match.start())
# Locate matching closing brace while respecting JS strings and comments.
depth = 0
quote = None
escaped = False
line_comment = False
block_comment = False
end = None
i = open_brace
while i < len(source):
    ch = source[i]
    nxt = source[i + 1] if i + 1 < len(source) else ""
    if line_comment:
        if ch == "\n": line_comment = False
    elif block_comment:
        if ch == "*" and nxt == "/": block_comment = False; i += 1
    elif quote:
        if escaped: escaped = False
        elif ch == "\\": escaped = True
        elif ch == quote: quote = None
    elif ch == "/" and nxt == "/": line_comment = True; i += 1
    elif ch == "/" and nxt == "*": block_comment = True; i += 1
    elif ch in ("'", '"', "`"): quote = ch
    elif ch == "{": depth += 1
    elif ch == "}":
        depth -= 1
        if depth == 0:
            end = i + 1
            break
    i += 1
if end is None:
    raise SystemExit("Could not parse cftUrl function boundaries; no file changed.")
body = source[open_brace:end]
if body.count(OLD_PATH) != 1 or body.count("https://cdn.playwright.dev") != 1:
    raise SystemExit("Expected exactly one CFT path and one CDN origin inside cftUrl; no file changed.")
new_body = body.replace(OLD_PATH, NEW_PATH, 1).replace("https://cdn.playwright.dev", MIRROR, 1)
if OLD_PATH in new_body or new_body.count(NEW_PATH) != 1 or new_body.count(MIRROR) != 1:
    raise SystemExit("Post-patch validation failed; no file changed.")
updated = source[:open_brace] + new_body + source[end:]
fd, tmpname = tempfile.mkstemp(prefix=path.name + ".autotok-", dir=path.parent)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(updated)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(tmpname, path.stat().st_mode)
    os.replace(tmpname, path)
finally:
    if os.path.exists(tmpname):
        os.unlink(tmpname)
print(f"Patched and verified Playwright CFT URL in: {path}")
print(f"Result: {MIRROR}/<browserVersion>/<platform archive>")
