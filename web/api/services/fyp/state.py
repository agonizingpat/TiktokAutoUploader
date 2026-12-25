"""FYP session state helpers shared by the API and worker."""
from __future__ import annotations

from api.models import FYPSession

TERMINAL_STATUSES = {"completed", "stopped", "failed", "blocked"}
ACTIVE_STATUSES = {
    "queued", "validating", "checking_vpn", "starting_browser", "opening_fyp",
    "scrolling", "paused", "recovering", "stopping",
}
ALLOWED_TRANSITIONS = {
    "queued": {"validating", "failed", "blocked", "stopping", "stopped"},
    "validating": {"checking_vpn", "starting_browser", "blocked", "failed", "stopping", "stopped"},
    "checking_vpn": {"starting_browser", "blocked", "failed", "stopping", "stopped"},
    "starting_browser": {"opening_fyp", "recovering", "failed", "blocked", "stopping", "stopped"},
    "opening_fyp": {"scrolling", "recovering", "failed", "blocked", "stopping", "stopped"},
    "scrolling": {"paused", "stopping", "recovering", "failed", "blocked", "completed", "stopped"},
    "paused": {"scrolling", "stopping", "recovering", "failed", "blocked", "completed", "stopped"},
    "recovering": {"opening_fyp", "scrolling", "paused", "failed", "blocked", "stopping", "stopped"},
    "stopping": {"stopped", "failed"},
    "completed": set(), "stopped": set(), "failed": set(), "blocked": set(),
}


def transition(session: FYPSession, target: str) -> FYPSession:
    if target == session.status:
        return session
    if target not in ALLOWED_TRANSITIONS.get(session.status, set()):
        raise ValueError(f"invalid FYP session transition: {session.status} -> {target}")
    session.status = target
    return session
