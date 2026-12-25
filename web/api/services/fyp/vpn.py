"""Fail-closed VPN verification contract for browser-bound FYP sessions."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol


@dataclass(frozen=True)
class VPNStatus:
    checked_at: datetime
    assigned: bool
    connected: bool
    exit_ip: str | None
    worker_id: str | None
    kill_switch: bool
    ipv6_protected: bool
    dns_protected: bool
    isolation_verified: bool

    @property
    def ready(self) -> bool:
        age = datetime.now(timezone.utc) - self.checked_at
        return (
            self.assigned
            and self.connected
            and bool(self.exit_ip)
            and self.kill_switch
            and self.ipv6_protected
            and self.dns_protected
            and self.isolation_verified
            and timedelta(0) <= age <= timedelta(seconds=60)
        )


class VPNProvider(Protocol):
    def inspect(self, account_id: int) -> VPNStatus: ...


class UnconfiguredVPNProvider:
    def inspect(self, account_id: int) -> VPNStatus:
        return VPNStatus(
            checked_at=datetime.now(timezone.utc), assigned=False, connected=False,
            exit_ip=None, worker_id=None, kill_switch=False, ipv6_protected=False,
            dns_protected=False, isolation_verified=False,
        )


class VPNVerificationError(RuntimeError):
    pass


def require_vpn_ready(provider: VPNProvider, account_id: int) -> VPNStatus:
    status = provider.inspect(account_id)
    if not status.ready:
        raise VPNVerificationError("browser VPN is not verified; network operations remain blocked")
    return status
