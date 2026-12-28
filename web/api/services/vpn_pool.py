"""Automatic assignment of Proton WireGuard configs to accounts.

Every Account creation path calls :func:`auto_assign` so a new profile gets a
unique VPN identity. When the stored pool has no free config, a fresh config is
generated on demand with ``protonvpn-wg-confgen`` (baked into the api image)
as long as Proton credentials are mounted at ``/run/autotok-agent/proton.env``.

Persistent (365-day) certificates are tried first; if the Proton account's
device slots are full, a 7-day session certificate is generated instead.
Configs default to USA exits (AUTOTOK_VPN_COUNTRIES, default "US").

Nothing here is silent: every attempt and every failure reason (missing
proton.env, confgen absent, Proton API error, device limit, empty pool) is
written to the activity feed. Messages never contain credentials or keys.

Disable auto-assign with ``AUTOTOK_VPN_AUTO_ASSIGN=0`` and on-demand
generation with ``AUTOTOK_VPN_AUTOPROVISION=0``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from sqlmodel import Session, select

from api.models import Account
from api.services import activity as activity_log

CONFGEN_BIN = "/usr/local/bin/protonvpn-wg-confgen"
CREDS_FILE = Path("/run/autotok-agent/proton.env")


def _log(level: str, message: str, account: str | None = None) -> None:
    """Record one VPN pool decision in the activity feed. Never raises."""
    activity_log.record(source="system", level=level, account=account, message=f"VPN pool: {message}")


def auto_assign_enabled() -> bool:
    return os.getenv("AUTOTOK_VPN_AUTO_ASSIGN", "1").strip().lower() not in ("0", "false", "no", "off")


def auto_provision_enabled() -> bool:
    return os.getenv("AUTOTOK_VPN_AUTOPROVISION", "1").strip().lower() not in ("0", "false", "no", "off")


def vpn_countries() -> str:
    return os.getenv("AUTOTOK_VPN_COUNTRIES", "US").strip() or "US"


def _pool_config_ids() -> list[str]:
    """Config IDs (32-hex .conf stems) currently stored in the VPN pool."""
    from api.routers.vpn import _ID_RE, _config_dir

    directory = _config_dir()
    if not directory.is_dir():
        return []
    return sorted(p.stem for p in directory.glob("*.conf") if _ID_RE.fullmatch(p.stem))


def free_config_ids(session: Session) -> list[str]:
    """Pool configs not assigned to any account, in stable filename order."""
    assigned = {
        row for row in session.exec(select(Account.vpn_config_id)).all() if row
    }
    return [cid for cid in _pool_config_ids() if cid not in assigned]


def pick_free_config_id(session: Session) -> str | None:
    free = free_config_ids(session)
    return free[0] if free else None


def _read_credentials() -> tuple[str, str] | None:
    """Parse PROTON_USERNAME/PROTON_PASSWORD from the mounted credentials file."""
    try:
        values: dict[str, str] = {}
        for raw in CREDS_FILE.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            values[key.strip()] = value
        username = values.get("PROTON_USERNAME", "")
        password = values.get("PROTON_PASSWORD", "")
        return (username, password) if username and password else None
    except OSError:
        return None


def classify_confgen_error(text: str) -> str:
    """Turn confgen output into a short, secret-free reason. Pure; unit tested."""
    t = (text or "").lower()
    if "device" in t and any(w in t for w in ("limit", "maximum", "too many", "slot")):
        return "Proton device limit reached"
    if any(w in t for w in ("401", "unauthor", "invalid credential", "wrong password",
                            "incorrect login", "2fa", "two-factor", "authentication failed")):
        return "Proton rejected the credentials"
    if any(w in t for w in ("429", "rate limit", "too many requests")):
        return "Proton API rate limit"
    if any(w in t for w in ("timed out", "timeout", "connection", "resolve", "network unreachable")):
        return "could not reach the Proton API"
    return "Proton API error"


def _clean(text: str) -> str:
    text = re.sub(r"(?i)\b(password|passwd|token|secret|private ?key)\b\s*[:=]\s*\S+", r"\1=****", text or "")
    return " ".join(text.split())[:220]


def _discard(out: Path) -> None:
    shutil.rmtree(out.parent, ignore_errors=True)


def _generate_conf(args: list[str], password: str) -> tuple[Path | None, str]:
    """Run confgen once. Returns (config path, "") or (None, reason)."""
    out = Path(tempfile.mkdtemp(prefix="autotok-vpn-")) / "generated.conf"
    try:
        proc = subprocess.run(
            [CONFGEN_BIN, "--password-stdin", *args, "--output", str(out)],
            input=password, text=True, capture_output=True, timeout=180,
        )
    except subprocess.TimeoutExpired:
        _discard(out)
        return None, "protonvpn-wg-confgen timed out after 180s (could not reach the Proton API)"
    except (OSError, subprocess.SubprocessError) as exc:
        _discard(out)
        return None, f"protonvpn-wg-confgen could not run ({type(exc).__name__})"
    if proc.returncode == 0 and out.is_file() and out.stat().st_size > 0:
        return out, ""
    _discard(out)
    detail = _clean(f"{proc.stderr or ''} {proc.stdout or ''}")
    reason = classify_confgen_error(detail)
    return None, f"{reason} (exit {proc.returncode})" + (f": {detail}" if detail else "")


def _store_config(content: str, display_name: str) -> str | None:
    """Validate and persist a generated config exactly like an uploaded one."""
    from api.routers.vpn import _config_dir, _parse_wireguard

    try:
        _parse_wireguard(content)
    except ValueError:
        return None
    config_id = uuid.uuid4().hex
    directory = _config_dir()
    conf_path = directory / f"{config_id}.conf"
    meta_path = directory / f"{config_id}.json"
    fd = os.open(conf_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content.rstrip() + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        meta_path.write_text(json.dumps({"name": display_name}), encoding="utf-8")
        meta_path.chmod(0o600)
    except Exception:
        conf_path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        raise
    return config_id


def provision_problem() -> str | None:
    """Why a new Proton config can't be generated right now, or None if it can."""
    if not auto_provision_enabled():
        return "auto-provisioning is turned off (AUTOTOK_VPN_AUTOPROVISION=0)"
    if not Path(CONFGEN_BIN).is_file():
        return "protonvpn-wg-confgen is not in the api image - rebuild the api image (docker compose build api)"
    if not CREDS_FILE.is_file():
        return f"Proton credentials file {CREDS_FILE} is missing - check the AUTOTOK_AGENT_DIR mount"
    if _read_credentials() is None:
        return f"{CREDS_FILE} has no PROTON_USERNAME/PROTON_PASSWORD"
    return None


def provision_config(account: str | None = None) -> str | None:
    """Generate and store one fresh Proton config. Returns its config ID; logs every step."""
    problem = provision_problem()
    if problem:
        _log("error", f"cannot create a new Proton config: {problem}", account)
        return None
    creds = _read_credentials()
    if creds is None:
        _log("error", f"cannot create a new Proton config: {CREDS_FILE} became unreadable", account)
        return None
    username, password = creds

    countries = vpn_countries()
    base = [
        "--username", username,
        "--countries", countries,
        "--ipv6",  # leak protection requires full-tunnel v4+v6 AllowedIPs
        "--device-name", f"autotok-auto-{int(time.time())}",
    ]
    if os.getenv("AUTOTOK_VPN_FREE_ONLY", "0").strip().lower() in ("1", "true", "yes"):
        base.append("--free-only")

    from api.routers.vpn import VPN_CONFIG_LOCK

    _log("info", f"creating a new Proton WireGuard config (countries={countries})", account)
    errors: list[str] = []
    with VPN_CONFIG_LOCK:
        # Persistent 365-day certs first; fall back to 7-day session certs when
        # the Proton device slots are exhausted.
        for label, extra in (("persistent", ["--duration", "365d"]), ("session", ["--no-save"])):
            out, err = _generate_conf([*base, *extra], password)
            if out is None:
                errors.append(f"{label}: {err}")
                _log("warning", f"{label} certificate attempt failed: {err}", account)
                continue
            try:
                config_id = _store_config(out.read_text(encoding="utf-8"), f"autotok-{label}-{int(time.time())}.conf")
                if config_id is None:
                    errors.append(f"{label}: generated config failed WireGuard validation")
                    _log("warning", f"{label} config failed WireGuard validation", account)
            except OSError as exc:
                config_id = None
                errors.append(f"{label}: could not store the config ({type(exc).__name__})")
                _log("warning", f"{label} config could not be stored ({type(exc).__name__})", account)
            finally:
                _discard(out)
            if config_id:
                _log("success", f"created Proton config {config_id[:8]} ({label} certificate, {countries})", account)
                return config_id
    _log("error", "no Proton config could be created: " + "; ".join(errors), account)
    return None


def auto_assign(acct: Account, session: Session, *, trigger: str = "account created") -> bool:
    """Give ``acct`` a free pool config when it has none. Returns True if assigned."""
    name = getattr(acct, "username", None)
    if acct.vpn_config_id:
        _log("info", f"{trigger}: already has config {acct.vpn_config_id[:8]}, kept", name)
        return False
    if not auto_assign_enabled():
        _log("warning", f"{trigger}: auto-assign is off (AUTOTOK_VPN_AUTO_ASSIGN=0); profile has no VPN identity", name)
        return False
    try:
        free = free_config_ids(session)
    except Exception as exc:
        _log("error", f"{trigger}: could not read the VPN pool ({type(exc).__name__})", name)
        free = []
    if free:
        config_id = free[0]
        _log("info", f"{trigger}: assigned free pool config {config_id[:8]} ({len(free) - 1} free left)", name)
    else:
        _log("warning", f"{trigger}: VPN pool is empty (0 free configs); creating a new one", name)
        config_id = provision_config(name)
    if not config_id:
        _log("error", f"{trigger}: no Proton VPN config assigned - this profile would use the machine's own IP", name)
        return False
    acct.vpn_config_id = config_id
    return True


def backfill_missing(session: Session) -> dict:
    """Assign configs to existing accounts that have none (created while this was broken)."""
    rows = [a for a in session.exec(select(Account).order_by(Account.username)).all() if not a.vpn_config_id]
    _log("info", f"backfill started: {len(rows)} existing account(s) without a VPN config")
    assigned: list[str] = []
    failed: list[str] = []
    for acct in rows:
        if auto_assign(acct, session, trigger="backfill"):
            session.add(acct)
            session.commit()
            assigned.append(acct.username)
        else:
            failed.append(acct.username)
    _log("success" if not failed else "warning",
         f"backfill finished: {len(assigned)} assigned, {len(failed)} still without a config")
    return {"checked": len(rows), "assigned": assigned, "failed": failed}
