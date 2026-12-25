"""VPN provider wiring for FYP sessions.

The default remains fail-closed. Set AUTOTOK_VPN_MANAGER_URL and
AUTOTOK_VPN_MANAGER_TOKEN to use the existing Proton VPN manager's internal
profile inventory. The manager is the authority for WireGuard worker state;
this adapter never starts tunnels and never falls back to a direct route.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

import httpx
from sqlmodel import Session, select

import api.db as _api_db
from api.models import Account

from .vpn import UnconfiguredVPNProvider, VPNStatus


class VPNManagerProvider:
    def __init__(self, base_url: str | None = None, token: str | None = None):
        self.base_url = (base_url or os.getenv("AUTOTOK_VPN_MANAGER_URL") or os.getenv("VPN_MANAGER_URL", "")).rstrip("/")
        self.token = token or os.getenv("AUTOTOK_VPN_MANAGER_TOKEN", "")

    def inspect(self, account_id: int) -> VPNStatus:
        now = datetime.now(timezone.utc)
        if not self.base_url or not self.token:
            return UnconfiguredVPNProvider().inspect(account_id)
        try:
            with Session(_api_db.engine) as db:
                account = db.get(Account, account_id)
                config_id = getattr(account, "vpn_config_id", None) if account else None
            if not config_id:
                return VPNStatus(now, False, False, None, None, False, False, False, False)
            response = httpx.get(
                f"{self.base_url}/internal/profiles",
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=3.0,
            )
            response.raise_for_status()
            profiles = response.json().get("profiles", [])
        except Exception:
            return VPNStatus(now, False, False, None, None, False, False, False, False)
        profile = next((p for p in profiles if p.get("account_id") == account_id), None)
        if not profile or profile.get("vpn_config_id") != config_id:
            return VPNStatus(now, bool(config_id), False, None, None, False, False, False, False)
        status = str(profile.get("vpn_status") or "").lower()
        connected = status in {"connected", "active", "up"}
        kill_switch = str(profile.get("vpn_kill_switch") or profile.get("kill_switch") or "").lower() in {
            "active", "on", "enabled", "true"
        }
        ipv6_mode = str(profile.get("vpn_ipv6_mode") or "").lower()
        # The Proton worker only reports "tunneled" or "blocked"; both are safe
        # because the namespace has no physical-interface IPv6 exception.
        ipv6_protected = ipv6_mode in {"tunneled", "blocked"}
        exit_ip = profile.get("vpn_ip") or profile.get("exit_ip")
        # DNS is pinned inside the WireGuard worker bootstrap; the manager's
        # profile payload does not re-expose it, so it is only claimed when the
        # tunnel itself is verified connected.
        dns_protected = connected
        return VPNStatus(
            checked_at=now,
            assigned=True,
            connected=connected,
            exit_ip=exit_ip,
            worker_id=f"autotok-vpn-{account_id}",
            kill_switch=kill_switch,
            ipv6_protected=ipv6_protected,
            dns_protected=dns_protected,
            isolation_verified=connected and bool(exit_ip) and kill_switch and ipv6_protected,
        )


def get_vpn_provider() -> VPNManagerProvider | UnconfiguredVPNProvider:
    provider = VPNManagerProvider()
    if provider.base_url and provider.token:
        return provider
    return UnconfiguredVPNProvider()
