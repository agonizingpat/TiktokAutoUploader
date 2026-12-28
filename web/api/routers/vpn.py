"""Per-browser Proton WireGuard configuration management.

The API stores private WireGuard files with owner-only permissions. They are
mounted read-only into the noVNC browser container; the scheduler and
publishing services never read or use these configurations.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import json
import os
import re
import uuid
import threading
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from sqlmodel import Session, select

from api.db import get_session
from api.models import Account
from autotok import settings

router = APIRouter(prefix="/api/vpn", tags=["browser VPN"])
_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_MAX_CONFIG_BYTES = 64 * 1024
VPN_CONFIG_LOCK = threading.RLock()


def _config_dir() -> Path:
    path = settings.home() / "vpn_configs"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.chmod(0o700)
    except OSError:
        pass
    return path


def _parse_wireguard(text: str) -> dict:
    """Validate a complete full-tunnel WireGuard config before storing it."""
    sections: dict[str, dict[str, str]] = {}
    current: Optional[str] = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].split(";", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip().lower()
            if current not in ("interface", "peer"):
                raise ValueError("Only standard [Interface] and [Peer] sections are supported.")
            if current in sections:
                raise ValueError(f"Duplicate [{current.title()}] section.")
            sections[current] = {}
            continue
        if current is None or "=" not in line:
            raise ValueError("Invalid WireGuard configuration line.")
        key, value = (part.strip() for part in line.split("=", 1))
        key = key.lower()
        allowed_keys = (
            {"privatekey", "address", "dns", "mtu", "listenport", "checkalive", "checkaliveinterval"}
            if current == "interface"
            else {"publickey", "presharedkey", "endpoint", "allowedips", "persistentkeepalive"}
        )
        if key not in allowed_keys:
            raise ValueError(
                f"Unsupported WireGuard setting '{key}' in [{current.title()}]. "
                "Import a standard Proton WireGuard configuration."
            )
        if key in sections[current]:
            raise ValueError(f"Duplicate {key} setting in [{current.title()}].")
        sections[current][key] = value

    interface, peer = sections.get("interface", {}), sections.get("peer", {})
    if not interface or not peer:
        raise ValueError("Configuration must contain exactly one [Interface] and one [Peer] section.")
    for key in ("privatekey", "address"):
        if not interface.get(key):
            raise ValueError(f"Missing [Interface] {key.title()}.")
    for key in ("publickey", "endpoint", "allowedips"):
        if not peer.get(key):
            raise ValueError(f"Missing [Peer] {key.title()}.")

    def _key32(value: str, label: str) -> bytes:
        try:
            decoded = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError(f"Invalid WireGuard {label}: expected a base64-encoded 32-byte key.") from None
        if len(decoded) != 32:
            raise ValueError(f"Invalid WireGuard {label}: expected a base64-encoded 32-byte key.")
        return decoded

    private_key = _key32(interface["privatekey"], "private key")
    _key32(peer["publickey"], "peer public key")
    if peer.get("presharedkey"):
        _key32(peer["presharedkey"], "preshared key")

    try:
        addresses = [ipaddress.ip_interface(value.strip()) for value in interface["address"].split(",")]
        if not addresses:
            raise ValueError
        # IPv4-only Proton configs are allowed: the worker keeps IPv6 default-DROP
        # when the tunnel has no IPv6 interface address.
        # Proton's multi-tunnel interface uses 10.N.0.2/32 with matching DNS
        # 10.N.0.1. Each account runs in a separate network namespace, so this
        # private address may safely repeat across workers; each config itself
        # is assigned to only one AutoTok account.
        proton_v4 = [a for a in addresses if isinstance(a.ip, ipaddress.IPv4Address)
                     and a.ip.packed[0] == 10 and a.ip.packed[2] == 0
                     and a.ip.packed[3] == 2 and a.network.prefixlen == 32]
        dns_values = [v.strip() for v in interface.get("dns", "").split(",") if v.strip()]
        dns_v4 = []
        for value in dns_values:
            try:
                dns_v4.append(ipaddress.ip_address(value))
            except ValueError:
                continue
        proton_v6 = [a for a in addresses if isinstance(a.ip, ipaddress.IPv6Address)
                     and a.network.prefixlen == 128]
        if len(proton_v4) != 1 or len(proton_v6) > 1:
            raise ValueError("Proton multi-tunnel configs must contain exactly one IPv4 /32 address and at most one IPv6 /128 address.")
        dns4 = [d for d in dns_v4 if d.version == 4]
        if len(dns4) != 1 or not any(
            dns.packed[0] == addr.ip.packed[0]
            and dns.packed[1] == addr.ip.packed[1] and dns.packed[2] == 0 and dns.packed[3] == 1
            for addr in proton_v4 for dns in dns4
        ):
            raise ValueError("Proton multi-tunnel configs must include one matching IPv4 DNS = 10.x.0.1.")
        allowed = {ipaddress.ip_network(value.strip(), strict=False) for value in peer["allowedips"].split(",")}
        if ipaddress.ip_network("0.0.0.0/0") not in allowed or ipaddress.ip_network("::/0") not in allowed:
            raise ValueError("For leak protection, use a Proton config with AllowedIPs = 0.0.0.0/0, ::/0.")
        endpoint = peer["endpoint"].strip()
        if endpoint.startswith("["):
            raise ValueError("This isolated worker runtime requires an IPv4 Proton endpoint.")
        else:
            host, port_text = endpoint.rsplit(":", 1)
            if not host or any(ch.isspace() for ch in host) or "/" in host or "\\" in host:
                raise ValueError
            # Proton downloads provide numeric server endpoints. Requiring an
            # IPv4 literal avoids a bootstrap DNS lookup outside the tunnel.
            endpoint_ip = ipaddress.ip_address(host)
            if endpoint_ip.version != 4:
                raise ValueError("This isolated worker runtime requires an IPv4 Proton endpoint.")
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ValueError
        if interface.get("mtu"):
            mtu = int(interface["mtu"])
            if not 576 <= mtu <= 9000:
                raise ValueError
        if interface.get("listenport"):
            listen_port = int(interface["listenport"])
            if not 0 <= listen_port <= 65535:
                raise ValueError
        if interface.get("checkaliveinterval"):
            interval = int(interface["checkaliveinterval"])
            if not 1 <= interval <= 300:
                raise ValueError
        if peer.get("persistentkeepalive"):
            keepalive = int(peer["persistentkeepalive"])
            if not 0 <= keepalive <= 65535:
                raise ValueError
    except ValueError as exc:
        if str(exc).startswith(("For leak protection", "Proton multi-tunnel", "Proton full-tunnel", "Proton configs must")):
            raise
        raise ValueError("Invalid WireGuard address, AllowedIPs, or endpoint.") from None
    # Internal-only fingerprint prevents the same WireGuard identity from
    # being imported under different filenames and assigned twice.
    identity = hashlib.sha256(private_key).hexdigest()
    return {"endpoint": endpoint, "identity": identity}


def _read_config(config_id: str) -> tuple[Path, dict]:
    if not _ID_RE.fullmatch(config_id):
        raise HTTPException(status_code=400, detail="Invalid VPN configuration ID.")
    path = _config_dir() / f"{config_id}.conf"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="VPN configuration not found.")
    try:
        info = _parse_wireguard(path.read_text(encoding="utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Saved VPN configuration is invalid. Re-import the Proton .conf file.") from None
    return path, info


@router.get("/configs")
def list_configs(session: Session = Depends(get_session)):
    assigned = {
        row.vpn_config_id: row.username
        for row in session.exec(select(Account)).all()
        if row.vpn_config_id
    }
    items = []
    for path in sorted(_config_dir().glob("*.conf")):
        config_id = path.stem
        if not _ID_RE.fullmatch(config_id):
            continue
        try:
            meta = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                meta = {}
        except (OSError, ValueError):
            meta = {}
        display_name = meta.get("name")
        if not isinstance(display_name, str) or not display_name.strip():
            display_name = path.name
        try:
            info = _parse_wireguard(path.read_text(encoding="utf-8"))
            items.append({"id": config_id, "name": display_name, "endpoint": info["endpoint"],
                          "assigned_to": assigned.get(config_id)})
        except Exception:
            items.append({"id": config_id, "name": display_name, "endpoint": None,
                          "invalid": True, "assigned_to": assigned.get(config_id)})
    return {"configs": items}


@router.post("/configs", status_code=status.HTTP_201_CREATED)
async def upload_config(file: UploadFile = File(...)):
    filename = Path(file.filename or "proton.conf").name
    if not filename.lower().endswith(".conf"):
        raise HTTPException(status_code=400, detail="Choose a Proton WireGuard .conf file.")
    raw = await file.read(_MAX_CONFIG_BYTES + 1)
    if not raw or len(raw) > _MAX_CONFIG_BYTES:
        raise HTTPException(status_code=400, detail="Configuration must be between 1 byte and 64 KB.")
    try:
        content = raw.decode("utf-8")
        info = _parse_wireguard(content)
    except (UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid Proton WireGuard configuration: {exc}") from None
    with VPN_CONFIG_LOCK:
        # A Proton .conf file is a device identity. Importing the same private key
        # twice under different filenames can make the two tunnels replace or
        # interfere with each other, so reject an already-imported identity.
        for existing_path in _config_dir().glob("*.conf"):
            try:
                existing_info = _parse_wireguard(existing_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            if existing_info["identity"] == info["identity"]:
                raise HTTPException(status_code=409, detail="This WireGuard configuration is already imported. Generate a separate Proton configuration for this account.")
        config_id = uuid.uuid4().hex
        path = _config_dir() / f"{config_id}.conf"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content.rstrip() + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            path.unlink(missing_ok=True)
            raise HTTPException(status_code=500, detail="Could not securely save the VPN configuration.") from None
        meta_path = path.with_suffix(".json")
        try:
            meta_path.write_text(json.dumps({"name": filename}), encoding="utf-8")
            meta_path.chmod(0o600)
        except Exception:
            path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            raise HTTPException(status_code=500, detail="Could not save VPN configuration metadata.") from None
    return {"id": config_id, "name": filename, "endpoint": info["endpoint"]}


@router.delete("/configs/{config_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_config(config_id: str, session: Session = Depends(get_session)):
    # Invalid/corrupted imports must remain removable from the manager.
    if not _ID_RE.fullmatch(config_id):
        raise HTTPException(status_code=400, detail="Invalid VPN configuration ID.")
    with VPN_CONFIG_LOCK:
        path = _config_dir() / f"{config_id}.conf"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="VPN configuration not found.")
        assigned = session.exec(select(Account).where(Account.vpn_config_id == config_id)).first()
        if assigned:
            raise HTTPException(status_code=409, detail=f"Unassign this VPN from account '{assigned.username}' before deleting it.")
        path.unlink(missing_ok=True)
        path.with_suffix(".json").unlink(missing_ok=True)
