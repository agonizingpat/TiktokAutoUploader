"""HTTP client talking to the noVNC control server (port 7900, internal).

Kept here (not inline in the router) so tests can patch the whole module and
skip spinning up a real browser container. Callers get a structured dict back
either way.
"""
from __future__ import annotations

import os

import httpx


class BrowserOwnerError(RuntimeError):
    pass


_CONTROL_BASE = os.getenv("NOVNC_CONTROL_URL", "http://novnc:7900")
_VNC_EXTERNAL_BASE = os.getenv("NOVNC_PUBLIC_URL", "/novnc/vnc.html")
_TIMEOUT = 10.0


def build_vnc_url(session_id: str) -> str:
    """URL the frontend embeds in an iframe. The webapp's nginx proxies
    /novnc/* to the noVNC websocket on the control container."""
    return f"{_VNC_EXTERNAL_BASE}?autoconnect=1&resize=scale&path=websockify&session={session_id}"


def start_browser(session_id: str, username: str, callback_url: str, proxy: str | None = None) -> dict:
    """Ask the control server to spin up a Chromium session at tiktok.com/login.

    ``proxy`` (full URL) is applied to that browser, so the account logs in
    from the same IP it will upload from."""
    with httpx.Client(timeout=_TIMEOUT) as client:
        r = client.post(
            f"{_CONTROL_BASE}/browser/start",
            json={"session_id": session_id, "username": username,
                  "callback_url": callback_url, "proxy": proxy},
        )
        r.raise_for_status()
        return r.json()


def browser_status(session_id: str) -> dict:
    """Poll the control server. Returns {status, error?}; status is "missing"
    when the control server no longer knows the session (e.g. it restarted)."""
    with httpx.Client(timeout=_TIMEOUT) as client:
        r = client.get(f"{_CONTROL_BASE}/browser/status/{session_id}")
        if r.status_code == 404:
            return {"status": "missing", "error": "the virtual browser session was lost"}
        r.raise_for_status()
        return r.json()


def stop_browser(session_id: str) -> None:
    """Best-effort cleanup; don't raise on 404."""
    try:
        with httpx.Client(timeout=_TIMEOUT) as client:
            client.delete(f"{_CONTROL_BASE}/browser/{session_id}")
    except httpx.HTTPError:
        pass


def open_profile(username: str, *, session_id: str, callback_url: str, callback_token: str) -> dict:
    """Open a persistent Chromium profile seeded from the saved account session."""
    with httpx.Client(timeout=_TIMEOUT) as client:
        r = client.post(
            f"{_CONTROL_BASE}/browser/profile/open",
            json={"username": username, "session_id": session_id,
                  "callback_url": callback_url, "callback_token": callback_token},
        )
        r.raise_for_status()
        return r.json()


def profile_browsers() -> dict:
    """Return the persistent account browsers currently known to noVNC."""
    with httpx.Client(timeout=_TIMEOUT) as client:
        r = client.get(f"{_CONTROL_BASE}/browser/profiles")
        r.raise_for_status()
        return r.json()


def close_profile(username: str, *, delete_data: bool = False, timeout: float = _TIMEOUT) -> dict:
    """Ask noVNC to close one persistent account browser."""
    with httpx.Client(timeout=timeout) as client:
        r = client.delete(
            f"{_CONTROL_BASE}/browser/profile/{username}", params={"delete_data": str(delete_data).lower()}
        )
        r.raise_for_status()
        return r.json()


def profile_status(username: str, timeout: float = _TIMEOUT) -> dict | None:
    """Return the owner's current status for one persistent profile, if known."""
    try:
        profiles = profile_browsers()
    except Exception:
        return None
    for profile in profiles.get("profiles", []):
        if profile.get("username") == username:
            return profile
    return None


def profile_command(username: str, action: str, payload: dict | None = None, timeout: float = 15.0) -> dict:
    """Send a serialized command to an already-owned persistent profile."""
    try:
        with httpx.Client(timeout=timeout + 10.0) as client:
            r = client.post(
                f"{_CONTROL_BASE}/browser/profile/{username}/command",
                json={"action": action, "payload": payload or {}, "timeout": timeout},
            )
            r.raise_for_status()
            return r.json()
    except httpx.HTTPStatusError as e:
        detail = "browser command failed"
        try:
            detail = e.response.json().get("detail", detail)
        except Exception:
            pass
        raise BrowserOwnerError(str(detail)) from e
    except Exception as e:
        raise BrowserOwnerError(f"browser command failed: {e}") from e
