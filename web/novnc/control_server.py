"""noVNC control server for temporary login and persistent account browsers.

The API remains the only writer of account JSON files. The noVNC container
reads saved cookie sessions from the shared accounts directory and stores
Chromium user-data profiles in a separate persistent directory. Browser
threads own their Playwright objects for their entire lifetime.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import queue
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, HTTPException, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from autotok import settings
from autotok.accounts import AccountStore, SESSION_COOKIE, validate_account_name
from autotok.auth import open_login_session
from autotok.browsers.local import STEALTH_ARGS
from autotok.errors import AutotokError

log = logging.getLogger("novnc.control")
app = FastAPI(title="noVNC control server")

_POLL_TIMEOUT_SECONDS = 600
_ACTIVE = ("starting", "active", "completing")
_PROFILE_ACTIVE = ("starting", "active", "stopping")


class _BrowserState:
    """The current temporary login attempt. At most one login at a time."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.session_id: Optional[str] = None
        self.status: str = "idle"
        self.error: Optional[str] = None
        self.cancel = threading.Event()

    def update(self, sid: str, status_: str, error: Optional[str] = None) -> None:
        with self.lock:
            if self.session_id == sid:
                self.status = status_
                self.error = error


_state = _BrowserState()


@dataclass
class _ProfileState:
    username: str
    session_id: str
    status: str
    stop: threading.Event
    error: Optional[str] = None
    thread: Optional[threading.Thread] = None
    delete_data: bool = False
    commands: queue.Queue = field(default_factory=queue.Queue)
    fyp: dict = field(default_factory=dict)


_profiles_lock = threading.RLock()
_profiles: dict[str, _ProfileState] = {}


class StartRequest(BaseModel):
    session_id: str
    username: str
    callback_url: str
    proxy: Optional[str] = None


class ProfileOpenRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    session_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    callback_url: str = Field(min_length=1, max_length=2048)
    callback_token: str = Field(min_length=32, max_length=256)


class ProfileCommandRequest(BaseModel):
    action: str = Field(min_length=1, max_length=32)
    payload: dict = Field(default_factory=dict)
    timeout: float = Field(default=15.0, ge=1.0, le=240.0)


_STAGING_FYP_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>AutoTok FYP staging</title>
<style>body{margin:0;font-family:sans-serif;background:#111;color:#eee}.fyp-video{height:180px;margin:8px;border-radius:8px;display:flex;align-items:center;justify-content:center;background:linear-gradient(135deg,#1f2937,#374151)}#hud{position:fixed;top:8px;left:8px;background:#000a;padding:8px;border-radius:6px}</style>
</head><body><div id="hud">scrolls=<span id="scrolls">0</span> videos=<span id="videos">0</span> y=<span id="y">0</span></div>
""" + "".join(
    f'<div class="fyp-video" data-fyp-video>staging video {i}</div>' for i in range(1, 201)
) + """<script>
window.__fyp = {scroll_count: 0, videos_encountered: 0, scroll_y: 0};
function hud(){document.getElementById('scrolls').textContent=window.__fyp.scroll_count;document.getElementById('videos').textContent=window.__fyp.videos_encountered;document.getElementById('y').textContent=Math.round(window.__fyp.scroll_y);}
setInterval(hud, 250);
</script></body></html>"""


def _launch_and_watch(sid: str, callback_url: str, proxy: Optional[str], cancel: threading.Event) -> None:
    """Worker thread: open Chromium, wait for login, POST cookies + UA to API."""
    _state.update(sid, "active")
    try:
        cookies, user_agent = open_login_session(
            proxy=proxy, timeout=_POLL_TIMEOUT_SECONDS, should_stop=cancel.is_set
        )
    except AutotokError as e:
        if not cancel.is_set():
            log.warning("login %s failed: %s", sid, e)
        _state.update(sid, "failed", str(e))
        return
    except Exception as e:
        log.exception("login %s crashed", sid)
        _state.update(sid, "failed", f"browser error: {e}")
        return

    _state.update(sid, "completing")
    try:
        with httpx.Client(timeout=30.0) as client:
            client.post(
                callback_url,
                json={"cookies": cookies, "user_agent": user_agent, "proxy": proxy},
                headers={"X-Requested-With": "autotok"},
            ).raise_for_status()
        _state.update(sid, "completed")
    except httpx.HTTPError as e:
        log.exception("callback POST failed")
        _state.update(sid, "failed", f"callback failed: {e}")


def _profile_root() -> Path:
    root = settings.home() / "browser_profiles"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def _clear_stale_profile_locks(profile_dir: Path) -> None:
    """Remove Chromium singleton locks left by a dead container/process.

    The noVNC owner is the only process allowed to use these profile dirs, so a
    lock present when we are about to launch is stale by definition.
    """
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        try:
            (profile_dir / name).unlink(missing_ok=True)
        except OSError:
            pass


def _account_cookies(account) -> list[dict]:
    """Return Playwright-compatible TikTok cookies from a saved account."""
    result: list[dict] = []
    allowed_same_site = {"Strict", "Lax", "None"}
    for raw in account.cookies:
        if not isinstance(raw, dict) or not raw.get("name") or raw.get("value") is None:
            continue
        domain = str(raw.get("domain") or ".tiktok.com")
        normalized_domain = domain.lower().lstrip(".")
        instagram = normalized_domain == "instagram.com" or normalized_domain.endswith(".instagram.com")
        if not instagram and normalized_domain != "tiktok.com" and not normalized_domain.endswith(".tiktok.com"):
            continue
        if isinstance(raw.get("hostOnly"), bool):
            # Cookies written by the ZIP importer carry explicit host-only
            # semantics: reproduce the exact cookie (no leading dot = host-only).
            exact_domain = normalized_domain if raw["hostOnly"] else "." + normalized_domain
        else:
            # Legacy account files: host-only exports (tiktok.com / www.tiktok.com)
            # must still cover the www host TikTok uses, so normalize to the parent.
            exact_domain = ".instagram.com" if instagram else ".tiktok.com"
        cookie = {
            "name": str(raw["name"]),
            "value": str(raw["value"]),
            "domain": exact_domain,
            "path": str(raw.get("path") or "/"),
        }
        if raw.get("session") is True:
            pass  # session cookie: no expiry
        elif raw.get("expires") is not None:
            try:
                expires = int(float(raw["expires"]))
                if expires > 0:
                    cookie["expires"] = expires
            except (TypeError, ValueError, OverflowError):
                pass
        for key in ("httpOnly", "secure"):
            if key in raw:
                cookie[key] = bool(raw[key])
        same_site = raw.get("sameSite")
        if same_site in allowed_same_site:
            cookie["sameSite"] = same_site
        result.append(cookie)
    return result


def _site_domain(domain: str) -> str:
    d = str(domain or "").lower().lstrip(".")
    if d == "tiktok.com" or d.endswith(".tiktok.com"):
        return "tiktok"
    if d == "instagram.com" or d.endswith(".instagram.com"):
        return "instagram"
    return ""


def _tiktok_cookies(cookies: list[dict]) -> list[dict]:
    """Cookies of the profile's own site (TikTok, or Instagram for Instagram profiles)."""
    return [
        cookie for cookie in cookies
        if isinstance(cookie, dict)
        and _site_domain(str(cookie.get("domain", "")))
        and cookie.get("name") and cookie.get("value") is not None
    ]


def _home_url(cookies: list[dict]) -> str:
    """Instagram profiles (only an instagram.com sessionid) open instagram.com; all others TikTok."""
    sites = {_site_domain(str(c.get("domain", ""))) for c in cookies
             if isinstance(c, dict) and c.get("name") == "sessionid" and c.get("value")}
    return "https://www.instagram.com/" if sites == {"instagram"} else "https://www.tiktok.com/"


def _cookie_fingerprint(cookies: list[dict]) -> str:
    """Stable fingerprint for the complete TikTok cookie jar, not only sessionid."""
    normalized = _tiktok_cookies(cookies)
    normalized.sort(key=lambda c: (str(c.get("domain", "")), str(c.get("path", "/")), str(c.get("name", ""))))
    payload = json.dumps(normalized, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _sync_profile_cookies(callback_url: str, callback_token: str, cookies: list[dict], user_agent: str) -> bool:
    # Logged-out profiles are valid: persist the full TikTok cookie jar even
    # before sessionid exists, so later login changes are synchronized too.
    payload = _tiktok_cookies(cookies)
    try:
        with httpx.Client(timeout=15.0) as client:
            response = client.post(
                callback_url,
                json={"cookies": payload, "user_agent": user_agent},
                headers={"X-Requested-With": "autotok", "X-AutoTok-Profile-Token": callback_token},
            )
            response.raise_for_status()
        return True
    except Exception as exc:
        log.warning("could not sync browser cookies for %s: %s", callback_url.split("/api/accounts/")[-1].split("/")[0], exc)
        return False


def _apply_profile_command(state: _ProfileState, context, page, action: str, payload: dict) -> dict:
    """Execute one serialized browser command inside the owning profile worker."""
    fyp = state.fyp
    fyp.setdefault("scroll_count", 0)
    fyp.setdefault("videos_encountered", 0)
    fyp.setdefault("fyp_paused", False)
    fyp.setdefault("fyp_stop", False)
    fyp.setdefault("last_error", None)
    if page is not None:
        fyp["page_url"] = page.url

    if action == "status":
        return {
            "ok": True,
            "profile_status": state.status,
            "page_url": page.url if page is not None else None,
            "page_closed": context is None or not context.pages,
            **fyp,
        }
    if page is None or context is None:
        raise RuntimeError("browser page is not available")

    if action == "navigate":
        url = str((payload or {}).get("url") or "")
        if not url.startswith(("http://", "https://")):
            raise ValueError("only http(s) navigation is allowed")
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        fyp["page_url"] = page.url
        fyp["last_error"] = None
        return {"ok": True, "url": page.url}

    if action == "scroll":
        if fyp.get("fyp_paused") or fyp.get("fyp_stop"):
            return {"ok": True, "paused": True, **fyp}
        try:
            page_title = page.title() or ""
            page_snippet = page.evaluate("() => (document.body ? document.body.innerText : '').slice(0, 200)") or ""
        except Exception:
            page_title = page_snippet = ""
        if "502 Bad Gateway" in page_title or "502 Bad Gateway" in page_snippet:
            try:
                page.reload(wait_until="domcontentloaded", timeout=30000)
            except Exception:
                pass
            return {"ok": True, "reloading": True, **fyp}
        amount = int((payload or {}).get("amount") or 800)
        is_tiktok = "tiktok.com" in (page.url or "").lower()
        if is_tiktok:
            try:
                page.mouse.move(960, 540)
                page.mouse.wheel(0, min(amount, 500))
            except Exception:
                pass
        result = page.evaluate(
            """([amount, doScroll]) => {
                if (doScroll) window.scrollBy(0, amount);
                const y = window.scrollY || document.documentElement.scrollTop || 0;
                let scrollable = y;
                document.querySelectorAll('body *').forEach((el) => {
                    if (el.scrollHeight > el.clientHeight + 20 && el.clientHeight > 200) {
                        scrollable = Math.max(scrollable, el.scrollTop || 0);
                    }
                });
                const viewportBottom = scrollable + window.innerHeight;
                const items = Array.from(document.querySelectorAll('.fyp-video, video, [data-fyp-video]'));
                const encountered = items.filter((el) => {
                    const r = el.getBoundingClientRect();
                    const top = r.top + scrollable;
                    return top + r.height <= viewportBottom + 1;
                }).length;
                window.__fyp = window.__fyp || {scroll_count: 0, videos_encountered: 0, scroll_y: 0};
                window.__fyp.scroll_count += 1;
                window.__fyp.scroll_y = Math.max(y, scrollable);
                window.__fyp.videos_encountered = Math.max(window.__fyp.videos_encountered || 0, encountered);
                const feedItems = Array.from(document.querySelectorAll('video, [data-e2e*="video"], [data-e2e*="recommend"]'))
                    .filter((el) => !el.closest('.fyp-video, [data-fyp-video]'));
                window.__fyp.feed_seen = window.__fyp.feed_seen || [];
                feedItems.forEach((el, i) => {
                    const key = el.currentSrc || el.src || el.getAttribute('data-e2e') || el.id || (el.innerText || '').slice(0, 120) || ('feed-' + i);
                    if (key && !window.__fyp.feed_seen.includes(key)) window.__fyp.feed_seen.push(key);
                });
                const feedSeen = window.__fyp.feed_seen.length;
                window.__fyp.videos_encountered = Math.max(window.__fyp.videos_encountered || 0, encountered, feedSeen);
                return {scroll_count: window.__fyp.scroll_count, scroll_y: window.__fyp.scroll_y, videos_encountered: window.__fyp.videos_encountered, feed_seen: feedSeen, media_count: feedItems.length, input: doScroll ? 'window' : 'wheel'};
            }""",
            [amount, not is_tiktok],
        )
        fyp.update(result or {})
        fyp["last_error"] = None
        return {"ok": True, **fyp}

    _video_legacy = {"save_and_copy": "save+copy", "like_and_copy": "like+copy", "save_like_copy": "like+save+copy"}
    _video_steps = set(_video_legacy.get(str(action), str(action)).split("+"))
    if action in _video_legacy or (_video_steps and _video_steps <= {"like", "save", "copy"}):
        # Operate only on the exact video opened by this task. TikTok's UI is
        # dynamic, so every step is checked and failures are surfaced rather
        # than guessing or clicking a nearby control.
        from urllib.parse import urlparse
        import re

        want_save = "save" in _video_steps
        want_like = "like" in _video_steps
        want_copy = "copy" in _video_steps
        save_result = "skipped"
        save_evidence = ""
        like_result = "skipped"

        video_url = str((payload or {}).get("video_url") or "").strip()
        parsed = urlparse(video_url)
        allowed_hosts = {"www.tiktok.com", "tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"}
        input_host = (parsed.hostname or "").lower()
        if (parsed.scheme != "https" or input_host not in allowed_hosts
                or parsed.username or parsed.password or parsed.port not in (None, 443)):
            raise ValueError("task URL must be a secure TikTok video URL")
        canonical_input = bool(re.search(r"/@[^/]+/video/\d+/?$", parsed.path or ""))
        short_input = input_host in {"vm.tiktok.com", "vt.tiktok.com"} and (parsed.path or "") not in {"", "/"}
        short_path_input = input_host in {"www.tiktok.com", "tiktok.com", "m.tiktok.com"} and bool(re.match(r"^/t/[^/]+/?$", parsed.path or ""))
        if not (canonical_input or short_input or short_path_input):
            raise ValueError("task URL must point to a TikTok video or TikTok short video link")
        page.goto(video_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3500)
        if re.search(r"/login(?:/|$)", urlparse(page.url).path, re.I):
            raise RuntimeError("This account's TikTok session has expired or is logged out; re-authenticate the account and retry")

        def video_id(url: str) -> str | None:
            match = re.search(r"/video/(\d+)", url or "")
            return match.group(1) if match else None

        original_id = video_id(video_url)
        resolved_id = video_id(page.url)
        if original_id and resolved_id and original_id != resolved_id:
            raise RuntimeError("TikTok redirected to a different video; nothing was saved")
        if not resolved_id:
            # Short links must resolve to a canonical /video/<id> page.
            raise RuntimeError("TikTok link did not resolve to an identifiable video page")
        final_host = (urlparse(page.url).hostname or "").lower()
        if final_host not in allowed_hosts:
            raise RuntimeError("TikTok navigation left the trusted TikTok domain")

        # Grant clipboard access only for this TikTok origin; the copy still
        # happens by clicking TikTok's own Share > Copy link controls.
        origin = f"{urlparse(page.url).scheme}://{urlparse(page.url).netloc}"
        try:
            context.grant_permissions(["clipboard-read", "clipboard-write"], origin=origin)
        except Exception:
            pass

        def first_visible(*locators):
            """Return the first visible candidate; never click a hidden duplicate."""
            for locator in locators:
                try:
                    for index in range(locator.count()):
                        candidate = locator.nth(index)
                        if candidate.is_visible():
                            return candidate
                except Exception:
                    continue
            return None

        def save_observed(stage: str) -> str:
            """What the page actually showed around the action rail, attached to save failures."""
            import os
            try:
                info = page.evaluate("""() => {
                    const rail = [...document.querySelectorAll('[data-e2e$="-icon"], [data-e2e$="-count"], button[aria-label], [role="button"][aria-label]')]
                      .filter(el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
                      .slice(0, 25)
                      .map(el => [el.tagName.toLowerCase(), el.getAttribute('data-e2e') || '', (el.getAttribute('aria-label') || '').slice(0, 40),
                                  el.getAttribute('aria-pressed') || '', (el.innerText || '').trim().slice(0, 12)].join('|'));
                    return {url: location.href, title: document.title.slice(0, 80), rail};
                }""") or {}
            except Exception as exc:
                info = {"error": type(exc).__name__}
            shot = ""
            try:
                diag = Path(os.getenv("AUTOTOK_HOME", "/tmp")) / "diagnostics"
                diag.mkdir(parents=True, exist_ok=True)
                target_png = diag / f"save-{video_id(page.url) or 'unknown'}-{stage}.png"
                page.screenshot(path=str(target_png), full_page=False)
                shot = str(target_png)
            except Exception:
                pass
            log.warning("save %s: url=%s title=%s controls=%s screenshot=%s",
                        stage, info.get("url"), info.get("title"), info.get("rail"), shot or "none")
            return (f" | observed at {stage}: url={info.get('url')} title={info.get('title')!r} "
                    f"controls=[{'; '.join(info.get('rail') or []) or 'none visible'}] screenshot={shot or 'not captured'}")[:900]

        bookmark = None
        if want_save:
            def bookmark_candidates():
                return (
                    page.locator('[data-e2e="favorite-icon"]'),
                    page.locator('[data-e2e="bookmark-icon"]'),
                    page.locator('[data-e2e="favorites-icon"]'),
                    page.locator('[data-e2e="collect-icon"]'),
                    page.locator('[data-e2e="browse-save-icon"]'),
                    # Video detail pages label the Favorites button "undefined" (pairs with undefined-count).
                    page.locator('[data-e2e="undefined-icon"]'),
                    page.locator('button[aria-label*="avorite" i]'),
                    page.get_by_role("button", name=re.compile(r"(add to favorites|remove from favorites|favorite)", re.I)),
                )

            try:
                page.mouse.move(640, 360)
            except Exception:
                pass
            # TikTok can lazy-render the action rail after the first paint/hover.
            for _ in range(10):
                bookmark = first_visible(*bookmark_candidates())
                if bookmark is not None:
                    break
                try:
                    page.mouse.wheel(0, 300)
                except Exception:
                    pass
                page.wait_for_timeout(800)
            if bookmark is None:
                raise RuntimeError("TikTok Favorites control was not found; confirm the account is logged in and the video is available"
                                   + save_observed("find-button"))

        def bookmark_state(locator) -> str:
            try:
                data = locator.evaluate("""el => {
                    const p = el.closest('button,[role=button]') || el;
                    const svg = el.querySelector('svg') || p.querySelector('svg') || (el.tagName === 'svg' ? el : null);
                    const paint = svg ? [svg, ...svg.querySelectorAll('path,use,g')].map(n => {
                        const s = getComputedStyle(n);
                        return [n.getAttribute('fill'), s.fill, s.color].join(' ');
                    }).join(' ').toLowerCase() : '';
                    return {
                      pressed: p.getAttribute('aria-pressed') ?? el.getAttribute('aria-pressed'),
                      label: [p.getAttribute('aria-label'), p.getAttribute('title'),
                              el.getAttribute('aria-label'), el.getAttribute('title'),
                              p.innerText, el.innerText].filter(Boolean).join(' ').toLowerCase(),
                      paint
                    };
                }""")
                if data.get("pressed") == "true":
                    return "saved"
                if data.get("pressed") == "false":
                    return "not_saved"
                label = data.get("label", "")
                if any(term in label for term in ("remove from favorites", "remove from favorite", "saved to favorites", "added to favorites")):
                    return "saved"
                if any(term in label for term in ("add to favorites", "add to favorite", "save to favorites")):
                    return "not_saved"
                # TikTok's current rail has neither aria-pressed nor a state label:
                # a saved video's Favorites icon is painted yellow (#FACE15).
                paint = data.get("paint", "")
                if paint:
                    return "saved" if ("#face15" in paint or "rgb(250, 206, 21)" in paint) else "not_saved"
            except Exception:
                pass
            return "unknown"

        def favorite_count() -> int | None:
            """Exact Favorites count next to the icon; None when abbreviated (1.2K) or absent."""
            for sel in ('[data-e2e="favorite-count"]', '[data-e2e="undefined-count"]', '[data-e2e="collect-count"]'):
                try:
                    loc = page.locator(sel)
                    for index in range(loc.count()):
                        if loc.nth(index).is_visible():
                            text = (loc.nth(index).inner_text(timeout=500) or "").strip().replace(",", "")
                            return int(text) if text.isdigit() else None
                except Exception:
                    continue
            return None

        def visible_alert_texts() -> set[str]:
            found: set[str] = set()
            for locator in (page.locator('[role="alert"]'), page.locator('[data-e2e*="toast"]')):
                try:
                    for index in range(locator.count()):
                        candidate = locator.nth(index)
                        if candidate.is_visible():
                            text = (candidate.inner_text(timeout=500) or "").strip().lower()
                            if text:
                                found.add(text)
                except Exception:
                    continue
            return found

        if want_save:
            state_before = bookmark_state(bookmark)
            log.info("save: Favorites control found, state before click=%s", state_before)
            if state_before == "unknown":
                # Guessing here can toggle an already-saved video OFF. Fail closed.
                raise RuntimeError("TikTok did not expose a readable Favorites state; no click was made to avoid unsaving the video"
                                   + save_observed("read-state"))
            if state_before == "not_saved":
                alerts_before_save = visible_alert_texts()
                count_before = favorite_count()
                target = bookmark.locator("xpath=ancestor-or-self::*[self::button or @role='button'][1]")
                if target.count() == 0:
                    target = bookmark
                target.click(timeout=15000)
                try:
                    page.wait_for_function("""() => {
                        const nodes = [...document.querySelectorAll('[data-e2e="favorite-icon"], [data-e2e="bookmark-icon"], [data-e2e="collect-icon"], button[aria-label], [role="button"][aria-label]')];
                        return nodes.some(el => {
                          const p = el.closest('button,[role=button]') || el;
                          const label = [p.getAttribute('aria-label'), p.getAttribute('title'), el.getAttribute('aria-label')].filter(Boolean).join(' ').toLowerCase();
                          return p.getAttribute('aria-pressed') === 'true' || label.includes('remove from favorites') || label.includes('saved to favorites');
                        });
                    }""", timeout=12000)
                except Exception:
                    pass
                state_after = bookmark_state(bookmark)
                fresh_save_alerts = visible_alert_texts() - alerts_before_save
                save_confirmed_by_toast = any(
                    any(term in text for term in ("added to favorites", "added to favorite", "saved to favorites"))
                    for text in fresh_save_alerts
                )
                count_after = favorite_count()
                count_up = count_before is not None and count_after == count_before + 1
                if state_after != "saved" and not save_confirmed_by_toast and not count_up:
                    raise RuntimeError(
                        "TikTok did not confirm the Favorites save (icon state "
                        f"{state_after}, count {count_before}->{count_after}, toast {'seen' if fresh_save_alerts else 'none'}); "
                        "task marked failed and will not assume success" + save_observed("verify"))
                save_evidence = ", ".join(x for x in (
                    "icon shows saved" if state_after == "saved" else "",
                    "TikTok confirmation toast" if save_confirmed_by_toast else "",
                    f"Favorites count {count_before}->{count_after}" if count_up else "",
                ) if x)
                save_result = "saved"
                log.info("save: confirmed by %s", save_evidence)
            else:
                save_evidence = "icon already showed saved"
                log.info("save: icon already showed saved; no click made")
                save_result = "already_saved"

        like = None
        if want_like:
            def like_candidates():
                return (
                    page.locator('[data-e2e="like-icon"]'),
                    page.locator('[data-e2e="like-button"]'),
                    page.locator('[data-e2e="like-count"]'),
                    page.get_by_role("button", name=re.compile(r"(unlike|like)", re.I)),
                )

            try:
                page.mouse.move(640, 360)
            except Exception:
                pass
            for _ in range(10):
                like = first_visible(*like_candidates())
                if like is not None:
                    break
                try:
                    page.mouse.wheel(0, 300)
                except Exception:
                    pass
                page.wait_for_timeout(800)
            if like is None:
                raise RuntimeError("TikTok Like control was not found; confirm the account is logged in and the video is available")

            def like_state():
                target = like.locator("xpath=ancestor-or-self::*[self::button or @role='button'][1]")
                node = target.first if target.count() else like
                try:
                    pressed = (node.get_attribute("aria-pressed") or "").strip().lower()
                    if pressed == "true":
                        return "liked"
                    if pressed == "false":
                        return "not_liked"
                except Exception:
                    pass
                try:
                    label = " ".join(str(node.get_attribute(k) or "") for k in ("aria-label", "title")).lower()
                    if re.search(r"\bunlike\b|\bliked\b", label):
                        return "liked"
                    if re.search(r"\blike\b", label):
                        return "not_liked"
                except Exception:
                    pass
                return "unknown"

            state_before = like_state()
            if state_before == "unknown":
                # A mis-click could remove an existing like. Fail closed.
                raise RuntimeError("TikTok did not expose a readable Like state; no click was made to avoid unliking the video")
            if state_before == "not_liked":
                alerts_before_like = visible_alert_texts()
                target = like.locator("xpath=ancestor-or-self::*[self::button or @role='button'][1]")
                if target.count() == 0:
                    target = like
                target.click(timeout=15000)
                try:
                    page.wait_for_function("""() => {
                        const nodes = [...document.querySelectorAll('[data-e2e="like-icon"], [data-e2e="like-button"], button[aria-label], [role="button"][aria-label]')];
                        return nodes.some(el => {
                          const p = el.closest('button,[role=button]') || el;
                          const label = [p.getAttribute('aria-label'), p.getAttribute('title'), el.getAttribute('aria-label')].filter(Boolean).join(' ').toLowerCase();
                          return p.getAttribute('aria-pressed') === 'true' || label.includes('unlike') || label.includes('liked');
                        });
                    }""", timeout=12000)
                except Exception:
                    pass
                state_after = like_state()
                fresh_like_alerts = visible_alert_texts() - alerts_before_like
                like_confirmed_by_toast = any(
                    re.search(r"\bliked\b", text) and not re.search(r"\bunliked\b", text)
                    for text in fresh_like_alerts
                )
                if state_after != "liked" and not like_confirmed_by_toast:
                    raise RuntimeError("TikTok did not confirm the Like; task marked failed and will not assume success")
                like_result = "liked"
            else:
                like_result = "already_liked"

        if not want_copy:
            fyp["page_url"] = page.url
            fyp["last_error"] = None
            return {"ok": True, "save_result": save_result, "save_evidence": save_evidence, "like_result": like_result,
                    "video_url": page.url, "copied_url": None, "verified_video_id": resolved_id}

        # Open TikTok's own Share menu and click its visible Copy link action.
        share = first_visible(
            page.locator('[data-e2e="share-icon"]'),
            page.locator('[data-e2e="browse-share-icon"]'),
            page.locator('[data-e2e="share-button"]'),
            page.get_by_role("button", name=re.compile(r"^(share|share video)$", re.I)),
        )
        if share is None:
            raise RuntimeError("TikTok Share button was not found")
        share_target = share.locator("xpath=ancestor-or-self::*[self::button or @role='button'][1]")
        if share_target.count() == 0:
            share_target = share
        share_target.click(timeout=15000)

        def copy_candidates():
            return (
                page.locator('[data-e2e="share-copy"]'),
                page.locator('[data-e2e="share-copy-link"]'),
                page.locator('[data-e2e="copy-link"]'),
                page.locator('[data-e2e*="copy-link"]'),
                page.get_by_text("Copy link", exact=True),
                page.get_by_role("button", name=re.compile(r"^copy link$", re.I)),
            )

        copy_link = None
        for _ in range(10):
            copy_link = first_visible(*copy_candidates())
            if copy_link is not None:
                break
            page.wait_for_timeout(800)
        if copy_link is None:
            raise RuntimeError("TikTok Share panel opened, but its visible Copy link option was not found")
        clipboard_before = ""
        try:
            clipboard_before = str(page.evaluate("() => navigator.clipboard.readText()") or "").strip()
        except Exception:
            pass
        alerts_before_copy = visible_alert_texts()
        copy_link.click(timeout=15000)

        copied_url = ""
        copied_confirmation = False
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            try:
                copied_url = str(page.evaluate("() => navigator.clipboard.readText()") or "").strip()
            except Exception:
                copied_url = ""
            try:
                fresh_copy_alerts = visible_alert_texts() - alerts_before_copy
                copied_confirmation = any(re.search(r"copied", text, re.I) for text in fresh_copy_alerts)
                if not copied_confirmation:
                    copied_text = page.get_by_text(re.compile(r"^copied!?$", re.I))
                    for index in range(copied_text.count()):
                        candidate = copied_text.nth(index)
                        if candidate.is_visible():
                            text = (candidate.inner_text(timeout=500) or "").strip().lower()
                            if text and text not in alerts_before_copy:
                                copied_confirmation = True
                                break
            except Exception:
                pass
            if copied_url and (copied_url != clipboard_before or copied_confirmation):
                break
            page.wait_for_timeout(250)
        if not copied_url:
            raise RuntimeError("TikTok Copy link was clicked, but the browser clipboard could not be read")
        if copied_url == clipboard_before and not copied_confirmation:
            raise RuntimeError("Clipboard did not change and TikTok showed no copy confirmation; refusing to trust a possibly stale link")
        copied_parsed = urlparse(copied_url)
        if (copied_parsed.scheme != "https" or (copied_parsed.hostname or "").lower() not in allowed_hosts
                or copied_parsed.username or copied_parsed.password or copied_parsed.port not in (None, 443)):
            raise RuntimeError("TikTok copied an unexpected or insecure value instead of a TikTok share URL")

        # TikTok often copies a short /t/<token> URL without the numeric video ID.
        # Resolve that exact copied URL in a temporary tab and compare the final ID.
        copied_id = video_id(copied_url)
        if copied_id is None:
            verify_page = context.new_page()
            try:
                verify_page.goto(copied_url, wait_until="domcontentloaded", timeout=45000)
                verify_page.wait_for_timeout(1500)
                copied_id = video_id(verify_page.url)
            except Exception as exc:
                raise RuntimeError(f"TikTok share URL could not be resolved for verification: {exc}") from exc
            finally:
                try:
                    verify_page.close()
                except Exception:
                    pass
        if copied_id != resolved_id:
            raise RuntimeError("Copied Share URL does not resolve to the exact video opened; result rejected")

        fyp["page_url"] = page.url
        fyp["last_error"] = None
        return {"ok": True, "save_result": save_result, "save_evidence": save_evidence, "like_result": like_result,
                "video_url": page.url, "copied_url": copied_url, "verified_video_id": resolved_id}

    if action == "probe_video_actions":
        data = page.evaluate("""() => {
          const nodes = Array.from(document.querySelectorAll('button,[role="button"],[data-e2e],[aria-label],[title]'));
          const e2e = {};
          document.querySelectorAll('[data-e2e]').forEach(el => {
            const v = el.getAttribute('data-e2e');
            if (v) e2e[v] = (e2e[v] || 0) + 1;
          });
          const out = [];
          for (const el of nodes) {
            const r = el.getBoundingClientRect();
            const style = getComputedStyle(el);
            const attrs = ['data-e2e','aria-label','title','role'].map(k => el.getAttribute(k)).filter(Boolean).join(' ');
            const text = (el.innerText || el.textContent || '').trim().slice(0, 80);
            out.push({
              tag: el.tagName.toLowerCase(), e2e: el.getAttribute('data-e2e'),
              aria: el.getAttribute('aria-label'), title: el.getAttribute('title'),
              role: el.getAttribute('role'), pressed: el.getAttribute('aria-pressed'),
              attrs, text,
              visible: r.width > 0 && r.height > 0 && style.visibility !== 'hidden' && style.display !== 'none',
              rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
            });
            if (out.length >= 400) break;
          }
          return {
            url: location.href, title: document.title, viewport: [window.innerWidth, window.innerHeight],
            data_e2e_count: Object.keys(e2e).length, data_e2e: e2e,
            interactive_count: nodes.length, count: out.length, items: out,
          };
        }""")
        fyp["last_error"] = None
        return {"ok": True, **(data or {}), **fyp}

    if action == "read_text":
        text = page.evaluate("() => (document.body ? document.body.innerText : '').slice(0, 4000)")
        fyp["last_error"] = None
        return {"ok": True, "url": page.url, "title": page.title(), "text": text, **fyp}

    if action in {"pause", "resume", "stop", "close"}:
        if action == "pause":
            fyp["fyp_paused"] = True
        elif action == "resume":
            fyp["fyp_paused"] = False
            fyp["fyp_stop"] = False
        else:
            fyp["fyp_paused"] = True
            fyp["fyp_stop"] = True
        fyp["last_error"] = None
        return {"ok": True, **fyp}

    if action == "verify_login":
        return _verify_login(context, page, payload or {})

    raise ValueError(f"unsupported profile command: {action}")


_ACCOUNT_INFO_JS = """async () => {
  try {
    const r = await fetch('/passport/web/account/info/?aid=1459&app_name=tiktok_web', {credentials: 'include'});
    let j = null; try { j = await r.json(); } catch (e) { return {http_status: r.status, parse_error: true}; }
    const d = (j && j.data) || {};
    const uid = d.user_id_str || (d.user_id ? String(d.user_id) : null);
    return {http_status: r.status, message: (j && j.message) || null, user_id: uid,
            username: d.username || d.unique_id || null, error_code: d.error_code || null,
            error_name: d.name || d.description || null};
  } catch (e) { return {fetch_error: String(e).slice(0, 200)}; }
}"""


def _verify_instagram_login(context, page, payload: dict) -> dict:
    """Instagram version of verify_login: same result shape, instagram.com only, no secrets returned."""
    expected_hash = str(payload.get("expected_session_hash") or "")
    jar = context.cookies(["https://www.instagram.com/"])
    session_cookie = next((c for c in jar if c.get("name") == "sessionid" and c.get("value")), None)
    uid = next((str(c.get("value")) for c in jar if c.get("name") == "ds_user_id" and c.get("value")), "")
    result: dict = {"cookie_present": session_cookie is not None, "tiktok_cookie_count": len(jar),
                    "session_matches_import": None, "platform": "instagram"}
    if session_cookie is None:
        return result
    actual = hashlib.sha256(str(session_cookie["value"]).encode("utf-8")).hexdigest()
    result["live_session_hash"] = actual
    if expected_hash:
        result["session_matches_import"] = hmac.compare_digest(actual, expected_hash)
    try:
        page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=45_000)
        page.wait_for_timeout(3000)
    except Exception as exc:
        result["navigation_error"] = str(exc)[:200]
        return result
    result["page_url"] = page.url
    try:
        result["challenge_detected"] = "/challenge" in page.url or "/checkpoint" in page.url
        result["login_button_visible"] = "/accounts/login" in page.url or page.locator("input[name='username']").first.is_visible()
    except Exception:
        result["challenge_detected"] = False
        result["login_button_visible"] = None
    if result.get("login_button_visible"):
        result["account_info"] = {"message": "error", "error_code": "logged_out"}
    else:
        result["account_info"] = {"http_status": 200, "user_id": uid or None, "username": None}
    return result


def _verify_login(context, page, payload: dict) -> dict:
    """Check this profile's own browser context for a real TikTok login.

    Never returns cookie values: only whether the session cookie is present,
    whether its hash matches the imported session, and what TikTok reports.
    """
    if str(payload.get("platform") or "tiktok") == "instagram":
        return _verify_instagram_login(context, page, payload)
    expected_hash = str(payload.get("expected_session_hash") or "")
    jar = context.cookies(["https://www.tiktok.com/"])
    session_cookie = next((c for c in jar if c.get("name") == SESSION_COOKIE and c.get("value")), None)
    result: dict = {
        "cookie_present": session_cookie is not None,
        "tiktok_cookie_count": len(jar),
        "session_matches_import": None,
    }
    if session_cookie is not None:
        actual = hashlib.sha256(str(session_cookie["value"]).encode("utf-8")).hexdigest()
        # Only the hash (same as the API's session_fingerprint) leaves the browser,
        # so the API can adopt a login the user made here themselves.
        result["live_session_hash"] = actual
        if expected_hash:
            result["session_matches_import"] = hmac.compare_digest(actual, expected_hash)
    if session_cookie is None:
        return result
    try:
        page.goto("https://www.tiktok.com/", wait_until="domcontentloaded", timeout=45_000)
        page.wait_for_timeout(3000)
    except Exception as exc:
        result["navigation_error"] = str(exc)[:200]
        return result
    result["page_url"] = page.url
    try:
        result["challenge_detected"] = bool(
            "verify" in page.url or "captcha" in page.url
            or page.locator("#captcha-verify-container, .captcha_verify_container, "
                            "iframe[src*='captcha'], [class*='captcha-verify']").count() > 0
        )
        result["login_button_visible"] = page.locator("[data-e2e='top-login-button']").first.is_visible()
    except Exception:
        result["challenge_detected"] = False
        result["login_button_visible"] = None
    result["account_info"] = page.evaluate(_ACCOUNT_INFO_JS)
    return result


def _profile_worker(
    username: str, sid: str, callback_url: str, callback_token: str, stop: threading.Event
) -> None:
    """Open a headed, persistent Chromium context and keep it alive until closed."""
    context = None
    failed: Optional[str] = None
    try:
        from playwright.sync_api import sync_playwright

        store = AccountStore()
        try:
            account = store.load(username)
        except Exception:
            # The API normally creates this file first; this defensive path also
            # supports profiles created directly through the noVNC service.
            from autotok.accounts import Account as SavedAccount
            if store.exists(username):
                raise
            account = SavedAccount(name=username, cookies=[])
            store.save_new(account)

        profile_dir = _profile_root() / username
        profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        _clear_stale_profile_locks(profile_dir)
        marker = profile_dir / ".autotok-account-seed.json"

        kwargs: dict = {
            "headless": False,
            "args": STEALTH_ARGS + ["--start-maximized"],
            "ignore_default_args": ["--enable-automation"],
        }
        executable = settings.browser_executable()
        channel = settings.browser_channel()
        if executable:
            kwargs["executable_path"] = executable
        elif channel:
            kwargs["channel"] = channel
        if account.user_agent:
            kwargs["user_agent"] = account.user_agent
        proxy = account.get_proxy()
        if proxy:
            kwargs["proxy"] = proxy.for_playwright()
            kwargs["args"].append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")

        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(str(profile_dir), **kwargs)
            saved_cookies = _account_cookies(account)
            current_cookies = context.cookies()
            has_browser_session = any(
                c.get("name") == SESSION_COOKIE and c.get("value")
                for c in current_cookies
            )
            marker_value = None
            try:
                marker_value = json.loads(marker.read_text(encoding="utf-8")).get("seed_fingerprint")
            except (OSError, ValueError, AttributeError):
                pass

            # Seed a new/empty browser profile from the account's existing
            # session. If the account is re-logged-in through AutoTok later,
            # refresh matching cookie values without wiping other site data.
            fingerprint_payload = json.dumps(
                {"updated_at": account.updated_at, "cookies": account.cookies},
                sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")
            seed_fingerprint = hashlib.sha256(fingerprint_payload).hexdigest()
            cookies_seeded = False
            if saved_cookies and (not has_browser_session or marker_value != seed_fingerprint):
                context.add_cookies(saved_cookies)
                cookies_seeded = True
            try:
                marker.write_text(
                    json.dumps({"seed_fingerprint": seed_fingerprint}), encoding="utf-8"
                )
                marker.chmod(0o600)
            except OSError:
                log.warning("could not write browser seed marker for %s", username)

            pages = context.pages
            page = pages[0] if pages else context.new_page()
            if not page.url or page.url == "about:blank":
                try:
                    page.goto(_home_url(context.cookies()), wait_until="domcontentloaded", timeout=60_000)
                except Exception as exc:
                    # Keep the real browser open even if TikTok or the proxy is
                    # temporarily unreachable; the user can inspect/fix it.
                    log.warning("TikTok navigation failed for %s: %s", username, exc)
            elif cookies_seeded and "tiktok.com" in page.url:
                # A restored tab can already show TikTok logged out. Reload it
                # once after seeding cookies so the saved session is applied.
                try:
                    page.reload(wait_until="domcontentloaded", timeout=60_000)
                except Exception as exc:
                    log.warning("TikTok reload after cookie seed failed for %s: %s", username, exc)

            user_agent = account.user_agent or page.evaluate("() => navigator.userAgent")
            last_synced_fingerprint = _cookie_fingerprint(saved_cookies)
            browser_cookies = _tiktok_cookies(context.cookies())
            if _cookie_fingerprint(browser_cookies) != last_synced_fingerprint:
                if _sync_profile_cookies(callback_url, callback_token, browser_cookies, user_agent):
                    last_synced_fingerprint = _cookie_fingerprint(browser_cookies)

            _set_profile_state(username, sid, "active")
            profile_state = _profiles.get(username)
            if profile_state is not None:
                profile_state.fyp.update(
                    {
                        "scroll_count": 0,
                        "videos_encountered": 0,
                        "fyp_paused": False,
                        "fyp_stop": False,
                        "page_url": page.url if page is not None else None,
                        "last_error": None,
                    }
                )
            last_sync_check = time.monotonic()
            while not stop.is_set():
                cmd = None
                if profile_state is not None:
                    try:
                        cmd = profile_state.commands.get(timeout=1.0)
                    except queue.Empty:
                        pass
                if cmd is not None and profile_state is not None:
                    active_page = context.pages[0] if context.pages else page
                    try:
                        result = _apply_profile_command(
                            profile_state, context, active_page, str(cmd.get("action") or ""), cmd.get("payload") or {}
                        )
                        cmd["respond"].put({"ok": True, "result": result})
                    except Exception as exc:
                        profile_state.fyp["last_error"] = str(exc)
                        cmd["respond"].put({"ok": False, "error": str(exc)})
                    continue
                try:
                    # Accessing pages detects a browser closed by the user. If
                    # only the last tab was closed, reopen TikTok in the same
                    # persistent context so the profile remains available.
                    if not context.pages:
                        replacement_page = context.new_page()
                        try:
                            replacement_page.goto(
                                "https://www.tiktok.com/", wait_until="domcontentloaded", timeout=30_000
                            )
                        except Exception:
                            pass
                    if time.monotonic() - last_sync_check >= 10.0:
                        last_sync_check = time.monotonic()
                        browser_cookies = _tiktok_cookies(context.cookies())
                        browser_fingerprint = _cookie_fingerprint(browser_cookies)
                        if browser_fingerprint != last_synced_fingerprint:
                            if _sync_profile_cookies(callback_url, callback_token, browser_cookies, user_agent):
                                last_synced_fingerprint = browser_fingerprint
                except Exception:
                    break
            # Capture a final cookie snapshot before an explicit close.
            try:
                browser_cookies = _tiktok_cookies(context.cookies())
                browser_fingerprint = _cookie_fingerprint(browser_cookies)
                if browser_fingerprint != last_synced_fingerprint:
                    if _sync_profile_cookies(callback_url, callback_token, browser_cookies, user_agent):
                        last_synced_fingerprint = browser_fingerprint
            except Exception:
                pass
    except Exception as exc:
        failed = str(exc)
        log.exception("persistent browser failed for account %s", username)
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        with _profiles_lock:
            current = _profiles.get(username)
            remove_profile_data = bool(current and current.session_id == sid and current.delete_data)
        if remove_profile_data:
            shutil.rmtree(_profile_root() / username, ignore_errors=True)
        _set_profile_state(username, sid, "failed" if failed else "closed", failed)


def _set_profile_state(username: str, sid: str, status_: str, error: Optional[str] = None) -> None:
    with _profiles_lock:
        current = _profiles.get(username)
        if current and current.session_id == sid:
            current.status = status_
            current.error = error


def _profile_read(state: _ProfileState) -> dict:
    return {
        "username": state.username,
        "session_id": state.session_id,
        "status": state.status,
        "error": state.error,
        "fyp": dict(state.fyp),
    }


@app.post("/browser/start", status_code=status.HTTP_202_ACCEPTED)
def browser_start(req: StartRequest):
    with _state.lock:
        if _state.status in _ACTIVE:
            raise HTTPException(status_code=409, detail=f"another login in progress (session {_state.session_id})")
        _state.cancel.set()
        _state.cancel = threading.Event()
        _state.session_id = req.session_id
        _state.status = "starting"
        _state.error = None
        threading.Thread(
            target=_launch_and_watch,
            args=(req.session_id, req.callback_url, req.proxy, _state.cancel),
            daemon=True,
        ).start()
    return {"session_id": req.session_id, "status": "starting"}


@app.get("/browser/status/{session_id}")
def browser_status(session_id: str):
    with _state.lock:
        if _state.session_id != session_id:
            raise HTTPException(status_code=404, detail="unknown session")
        return {"session_id": session_id, "status": _state.status, "error": _state.error}


@app.delete("/browser/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def browser_stop(session_id: str):
    with _state.lock:
        if _state.session_id != session_id:
            return
        _state.cancel.set()
        _state.session_id = None
        _state.status = "idle"
        _state.error = None


@app.post("/browser/profile/open", status_code=status.HTTP_202_ACCEPTED)
def browser_profile_open(req: ProfileOpenRequest):
    try:
        username = validate_account_name(req.username)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    # Persistent browser profiles may intentionally start with an empty cookie jar.
    # Initialize the durable account file before starting the browser worker.
    store = AccountStore()
    try:
        account = store.load(username)
    except Exception as exc:
        from autotok.accounts import Account as SavedAccount
        if store.exists(username):
            raise HTTPException(status_code=400, detail=f"could not load saved account '{username}': {exc}") from None
        try:
            account = SavedAccount(name=username, cookies=[])
            store.save_new(account)
        except Exception as create_exc:
            raise HTTPException(status_code=500, detail=f"could not initialize browser profile '{username}': {create_exc}") from None

    with _profiles_lock:
        current = _profiles.get(username)
        if current and current.status in ("starting", "active"):
            return {**_profile_read(current), "reused": True}
        if current and current.status == "stopping":
            raise HTTPException(status_code=409, detail=f"browser profile for '{username}' is still closing")
        sid = req.session_id
        state = _ProfileState(username=username, session_id=sid, status="starting", stop=threading.Event())
        thread = threading.Thread(
            target=_profile_worker,
            args=(username, sid, req.callback_url, req.callback_token, state.stop),
            daemon=True,
        )
        state.thread = thread
        _profiles[username] = state
        thread.start()
        return {**_profile_read(state), "reused": False}


@app.get("/browser/profiles")
def browser_profiles():
    with _profiles_lock:
        return {"profiles": [_profile_read(p) for p in _profiles.values()]}


@app.delete("/browser/profile/{username}", status_code=status.HTTP_202_ACCEPTED)
def browser_profile_close(username: str, delete_data: bool = False):
    try:
        username = validate_account_name(username)
    except Exception:
        raise HTTPException(status_code=400, detail="invalid account name") from None
    with _profiles_lock:
        state = _profiles.get(username)
        if not state:
            if delete_data:
                shutil.rmtree(_profile_root() / username, ignore_errors=True)
            return {"username": username, "status": "closed"}
        if delete_data:
            state.delete_data = True
        if state.status in _PROFILE_ACTIVE:
            state.status = "stopping"
            state.stop.set()
        elif delete_data:
            shutil.rmtree(_profile_root() / username, ignore_errors=True)
        return _profile_read(state)


@app.post("/browser/profile/{username}/command")
def browser_profile_command(username: str, req: ProfileCommandRequest):
    try:
        username = validate_account_name(username)
    except Exception:
        raise HTTPException(status_code=400, detail="invalid account name") from None
    with _profiles_lock:
        state = _profiles.get(username)
        if not state or state.status != "active":
            raise HTTPException(status_code=409, detail=f"browser profile for '{username}' is not active")
        respond: queue.Queue = queue.Queue(maxsize=1)
        state.commands.put({"action": req.action, "payload": req.payload, "respond": respond})
    try:
        outcome = respond.get(timeout=req.timeout)
    except queue.Empty:
        raise HTTPException(status_code=504, detail="browser command timed out") from None
    result = outcome.get("result") or {}
    if not outcome.get("ok", True):
        raise HTTPException(status_code=400, detail=outcome.get("error") or "browser command failed")
    return result


@app.get("/staging/fyp", response_class=HTMLResponse)
def staging_fyp():
    return HTMLResponse(_STAGING_FYP_HTML)


@app.get("/vpn/status")
def vpn_status():
    state_path = Path("/run/autotok/vpn-status.json")
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="VPN status is not available")
    except Exception as exc:
        raise HTTPException(status_code=503, detail="VPN status is unreadable") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=503, detail="VPN status is invalid")
    return data


@app.get("/health")
def health():
    with _state.lock:
        login_status = _state.status
    with _profiles_lock:
        active_profiles = sum(p.status in _PROFILE_ACTIVE for p in _profiles.values())
    return {"status": "ok", "browser_status": login_status, "active_profiles": active_profiles}
