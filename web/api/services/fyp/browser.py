"""Browser-owner client used by the FYP session worker.

All browser work is delegated to the existing profile owner: the regular noVNC
control server for direct accounts, or the per-account Proton VPN worker for
VPN-assigned accounts. This module never launches Chromium itself.
"""
from __future__ import annotations

import os
import secrets
from urllib.parse import urlparse

from api.services import novnc_client, vpn_manager_client

STAGING_PATH = "/staging/fyp"


def is_staging_target(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.path.rstrip("/").endswith(STAGING_PATH) and host in {"127.0.0.1", "localhost", "::1"}


def validate_target(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("FYP target must be an http(s) URL")
    return url


def _uses_vpn(account) -> bool:
    return bool(getattr(account, "vpn_config_id", None))


def profile_status(account) -> dict | None:
    if isinstance(account, str):
        return novnc_client.profile_status(account)
    if _uses_vpn(account):
        return vpn_manager_client.profile_status(account.id, getattr(account, "username", None))
    return novnc_client.profile_status(account.username)


def command(account, action: str, payload: dict | None = None, timeout: float = 15.0) -> dict:
    if isinstance(account, str):
        return novnc_client.profile_command(account, action, payload=payload, timeout=timeout)
    if _uses_vpn(account):
        try:
            return vpn_manager_client.profile_command(
                account.id, account.username, action, payload=payload, timeout=timeout
            )
        except Exception as exc:
            raise novnc_client.BrowserOwnerError(str(exc)) from exc
    return novnc_client.profile_command(account.username, action, payload=payload, timeout=timeout)


def ensure_profile_open(account, session_id: str | None = None) -> dict:
    """Ask the existing browser owner to open/reuse the persistent profile."""
    session_id = session_id or secrets.token_hex(16)
    if _uses_vpn(account):
        return vpn_manager_client.open_profile(
            account.id,
            username=account.username,
            session_id=session_id,
            callback_token=_profile_callback_token(account.username, session_id),
            vpn_config_id=account.vpn_config_id,
        )
    api_base = os.getenv("API_PUBLIC_URL", "http://api:8000").rstrip("/")
    callback_url = f"{api_base}/api/accounts/{account.id}/browser-profile/sync?session_id={session_id}"
    callback_token = _profile_callback_token(account.username, session_id)
    return novnc_client.open_profile(
        username=account.username,
        session_id=session_id,
        callback_url=callback_url,
        callback_token=callback_token,
    )


def _profile_callback_token(username: str, session_id: str) -> str:
    from api.routers.login import profile_callback_token

    return profile_callback_token(username, session_id)
