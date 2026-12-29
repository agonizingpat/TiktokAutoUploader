"""Human labels for profiles: the TikTok/Instagram username, unique per platform."""
from __future__ import annotations

from sqlmodel import Session, select

from api.models import Account
from api.services import activity as activity_log


def unique_display_name(session: Session, platform: str, wanted: str | None,
                        exclude_id: int | None = None) -> str | None:
    """Return `wanted`, or `wanted-2`, `wanted-3`… if another profile on the same platform uses it."""
    wanted = (wanted or "").strip()[:120]
    if not wanted:
        return None
    taken = {
        (a.display_name or "").lower()
        for a in session.exec(select(Account).where(Account.platform == (platform or "tiktok"))).all()
        if a.id != exclude_id
    }
    name, n = wanted, 2
    while name.lower() in taken:
        name = f"{wanted}-{n}"
        n += 1
    if name != wanted:
        activity_log.record(source="system", level="warning",
                            message=f"username '{wanted}' is already used by another {platform} profile; shown as '{name}'")
    return name
