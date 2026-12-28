"""Internal client for per-account isolated WireGuard browser workers."""
from __future__ import annotations
import os
import httpx

_BASE = os.getenv("VPN_MANAGER_URL", "http://vpn-manager:7901").rstrip("/")
_TOKEN = os.getenv("AUTOTOK_VPN_MANAGER_TOKEN", "")
_TIMEOUT = 100.0

def _headers() -> dict[str, str]:
    if not _TOKEN:
        raise RuntimeError("AUTOTOK_VPN_MANAGER_TOKEN is not configured")
    return {"Authorization": f"Bearer {_TOKEN}"}

def open_profile(account_id: int, username: str, *, session_id: str,
                 callback_token: str, vpn_config_id: str) -> dict:
    with httpx.Client(timeout=_TIMEOUT) as client:
        r = client.post(f"{_BASE}/internal/profile/open", headers=_headers(), json={
            "account_id": account_id, "username": username, "session_id": session_id,
            "callback_token": callback_token, "vpn_config_id": vpn_config_id,
        })
        if r.status_code >= 400:
            detail = f"VPN manager returned HTTP {r.status_code}"
            try:
                detail = r.json().get("detail", detail)
            except Exception:
                pass
            raise RuntimeError(f"VPN worker could not start: {detail}")
        return r.json()

def profile_browsers() -> dict:
    with httpx.Client(timeout=20) as client:
        r = client.get(f"{_BASE}/internal/profiles", headers=_headers())
        r.raise_for_status()
        data = r.json()
    try:  # keep exit IPs and real worker errors on the account + activity feed
        from api.services import vpn_state
        vpn_state.record(data.get("profiles", []) if isinstance(data, dict) else [])
    except Exception:
        pass
    return data

def profile_status(account_id: int, username: str | None = None) -> dict | None:
    try:
        profiles = profile_browsers().get("profiles", [])
    except Exception:
        return None
    for profile in profiles:
        if profile.get("account_id") == account_id and (not username or profile.get("username") == username):
            return profile
    return None


def profile_command(account_id: int, username: str, action: str,
                    payload: dict | None = None, timeout: float = 15.0) -> dict:
    with httpx.Client(timeout=timeout + 10) as client:
        r = client.post(
            f"{_BASE}/internal/profile/{account_id}/command",
            headers=_headers(), params={"username": username},
            json={"action": action, "payload": payload or {}, "timeout": timeout},
        )
        if r.status_code >= 400:
            detail = "browser command failed"
            try:
                detail = r.json().get("detail", detail)
            except Exception:
                pass
            raise RuntimeError(str(detail))
        return r.json()

def close_profile(account_id: int, username: str = "", *, delete_data: bool = False) -> dict:
    with httpx.Client(timeout=30) as client:
        r = client.post(f"{_BASE}/internal/profile/{account_id}/close", headers=_headers(),
                        params={"username": username, "delete_data": str(delete_data).lower()})
        r.raise_for_status()
        return r.json()

def build_vnc_url(account_id: int, session_id: str) -> str:
    # noVNC appends "/" + path to the host, so path must include the full
    # vpn-browser prefix or it would connect to the shared /websockify desktop.
    ws_path = f"vpn-browser/{account_id}/{session_id}/websockify"
    return (f"/vpn-browser/{account_id}/{session_id}/vnc.html"
            f"?autoconnect=1&resize=scale&path={ws_path}&session={session_id}")
