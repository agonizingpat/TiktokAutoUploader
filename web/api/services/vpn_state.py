"""Persist what the VPN manager reports about each profile's worker.

The manager removes a crashed worker and only reports its reason once, so the
exit IP, worker status and the real error are stored on the account (shown in
the UI) and errors/new exit IPs are written to the activity feed.
"""
from __future__ import annotations

import logging

from sqlmodel import Session

import api.db as _api_db
from api.db import now_utc
from api.models import Account
from api.services import activity as activity_log

log = logging.getLogger("api.vpn_state")


def record(profiles: list[dict]) -> None:
    """Store exit IP / status / error per account from a manager profile list. Never raises."""
    try:
        with Session(_api_db.engine) as s:
            changed = False
            for p in profiles or []:
                aid = p.get("account_id")
                if not isinstance(aid, int) or aid <= 0:
                    continue
                acct = s.get(Account, aid)
                if acct is None:
                    continue
                ip = str(p.get("vpn_ip") or "")[:64]
                status = str(p.get("vpn_status") or p.get("status") or "")[:20]
                error = str(p.get("error") or "")[:500]
                if error and error != (acct.vpn_error or ""):
                    activity_log.record(source="browser", level="error", account=acct.username,
                                        message=f"VPN worker: {error}")
                if ip and status == "connected" and ip != (acct.vpn_ip or ""):
                    activity_log.record(source="browser", level="info", account=acct.username,
                                        message=f"VPN connected, exit IP {ip}")
                new_ip = ip or acct.vpn_ip
                prev = acct.vpn_checked_at
                fresh = prev is not None and (
                    now_utc().replace(tzinfo=None) - prev.replace(tzinfo=None)).total_seconds() < 60
                if (acct.vpn_status, acct.vpn_ip, acct.vpn_error) == (status, new_ip, error) and fresh:
                    continue
                acct.vpn_status = status
                acct.vpn_ip = new_ip
                acct.vpn_error = error
                acct.vpn_checked_at = now_utc()
                s.add(acct)
                changed = True
            if changed:
                s.commit()
    except Exception:
        log.debug("vpn state record failed", exc_info=True)
