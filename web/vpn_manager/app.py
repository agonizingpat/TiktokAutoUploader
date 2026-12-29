"""Internal orchestrator for isolated per-account Proton WireGuard workers.

Only the AutoTok API and webapp reverse proxy can reach this service. It uses
an allowlisted Docker socket proxy, creates a fixed worker image (never an
arbitrary image), and mounts only the selected account's cookie file/profile
plus its assigned WireGuard config into that worker.
"""
from __future__ import annotations
import asyncio, ipaddress, json, os, re, time, shutil
from pathlib import Path

import docker
import httpx
import websockets
from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from pydantic import BaseModel, Field

app = FastAPI(title="AutoTok isolated VPN manager", docs_url=None, redoc_url=None)
TOKEN = os.environ.get("AUTOTOK_VPN_MANAGER_TOKEN", "")
DOCKER_HOST = os.environ.get("DOCKER_HOST", "tcp://docker-api-proxy:2375")
WORKER_IMAGE = os.environ.get("AUTOTOK_VPN_WORKER_IMAGE", "tiktok-vpn-worker:latest")
MAX_WORKERS = max(1, min(10, int(os.environ.get("AUTOTOK_MAX_VPN_TUNNELS", "10"))))
DATA_ROOT = Path("/data")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
ID_RE = re.compile(r"^[a-f0-9]{32}$")

def _auth(authorization: str | None) -> None:
    if not TOKEN or authorization != f"Bearer {TOKEN}":
        raise HTTPException(401, "unauthorized")

def _docker():
    try:
        c = docker.DockerClient(base_url=DOCKER_HOST, timeout=20)
        c.ping()
        return c
    except Exception as exc:
        raise HTTPException(503, f"Docker manager unavailable: {type(exc).__name__}") from None

def _container_name(account_id: int) -> str:
    if account_id <= 0:
        raise HTTPException(400, "invalid account id")
    return f"autotok-vpn-{account_id}"

def _manager_networks(client):
    me = client.containers.get(os.environ.get("AUTOTOK_VPN_MANAGER_CONTAINER", "autotok-vpn-manager"))
    nets = me.attrs.get("NetworkSettings", {}).get("Networks", {})
    default_name = control_name = None
    for name in nets:
        net = client.networks.get(name)
        labels = (net.attrs or {}).get("Labels") or {}
        kind = labels.get("com.docker.compose.network")
        if kind == "default": default_name = name
        if kind == "vpn_control": control_name = name
    if not default_name or not control_name:
        raise RuntimeError("AutoTok default/vpn_control Docker networks were not found")
    control = client.networks.get(control_name)
    manager_ip = (nets.get(control_name) or {}).get("IPAddress")
    if not manager_ip:
        raise RuntimeError("VPN manager has no IPv4 address on the control network")
    return default_name, control_name, str(ipaddress.ip_address(manager_ip))

def _worker_control_ip(container, control_net: str) -> str:
    container.reload()
    networks = ((container.attrs.get("NetworkSettings") or {}).get("Networks") or {})
    address = (networks.get(control_net) or {}).get("IPAddress")
    if not address:
        raise RuntimeError("VPN worker is not attached to the private control network")
    return str(ipaddress.IPv4Address(address))


def _host_source(client, destination: str) -> Path:
    me = client.containers.get(os.environ.get("AUTOTOK_VPN_MANAGER_CONTAINER", "autotok-vpn-manager"))
    for mount in me.attrs.get("Mounts", []):
        dest = mount.get("Destination", "").rstrip("/")
        if destination == dest or destination.startswith(dest + "/"):
            source = Path(mount["Source"])
            return source / destination[len(dest):].lstrip("/")
    raise RuntimeError(f"manager has no host bind mount covering {destination}")

def _remove_stage_entry(path: Path) -> None:
    """Remove a staged file OR a stray directory Docker created for a missing bind source."""
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    except Exception:
        pass


def _cleanup_stage(client, account_id: int) -> None:
    try:
        stage = Path(f"/data/autotok/vpn_worker_mounts/{account_id}/account.json")
        _remove_stage_entry(stage)
        _remove_stage_entry(stage.parent / "resolv.conf")
        _remove_stage_entry(stage.parent / "wg.conf")
        stage.parent.rmdir()
    except Exception:
        pass

def _worker_failure_reason(container) -> str:
    """Last meaningful line the worker printed. bootstrap.py never prints keys or config."""
    try:
        lines = container.logs(tail=80).decode("utf-8", "replace").splitlines()
    except Exception:
        return ""
    for line in reversed(lines):
        s = line.strip()
        if "startup failed" in s or "handshake" in s.lower():
            return s[:300]
    for line in reversed(lines):
        s = line.strip()
        if "failed" in s.lower() or "error" in s.lower():
            return s[:300]
    return ""


# Worst-case healthy startup: 90s WireGuard/exit-IP probe + 15s DNS readiness + Chromium.
STARTUP_GRACE_SECONDS = 120


def _container_age(container, now: float | None = None) -> float | None:
    """Seconds since the worker container started, or None if Docker did not say."""
    from datetime import datetime, timezone
    started = str(((container.attrs or {}).get("State") or {}).get("StartedAt") or "")
    try:
        ts = datetime.strptime(started[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None
    return (now if now is not None else time.time()) - ts


def _config_info(config_path: Path) -> dict:
    import base64, binascii
    text = config_path.read_text(encoding="utf-8")
    section = None; values = {"interface": {}, "peer": {}}; seen = set()
    allowed = {
        "interface": {"privatekey", "address", "dns", "mtu", "listenport", "checkalive", "checkaliveinterval"},
        "peer": {"publickey", "presharedkey", "endpoint", "allowedips", "persistentkeepalive"},
    }
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].split(";", 1)[0].strip()
        if not line: continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].lower()
            if section not in values or section in seen: raise ValueError("unsupported or duplicate WireGuard section")
            seen.add(section)
            continue
        if not section or "=" not in line: raise ValueError("invalid WireGuard setting")
        k, v = (x.strip() for x in line.split("=", 1)); k = k.lower()
        if k not in allowed[section] or k in values[section]: raise ValueError("unsupported or duplicate WireGuard setting")
        values[section][k] = v
    if seen != {"interface", "peer"}: raise ValueError("one Interface and one Peer section are required")
    i, p = values["interface"], values["peer"]
    for key in ("privatekey", "address"):
        if not i.get(key): raise ValueError(f"missing Interface {key}")
    for key in ("publickey", "endpoint", "allowedips"):
        if not p.get(key): raise ValueError(f"missing Peer {key}")
    for key in ("privatekey", "publickey", "presharedkey"):
        if key in (i if key == "privatekey" else p):
            try: decoded = base64.b64decode((i if key == "privatekey" else p)[key], validate=True)
            except (binascii.Error, ValueError): raise ValueError("invalid WireGuard key") from None
            if len(decoded) != 32: raise ValueError("invalid WireGuard key")
    endpoint = p["endpoint"]
    if endpoint.startswith("["):
        host, port = endpoint[1:].split("]:", 1)
    else:
        host, port = endpoint.rsplit(":", 1)
    ep = ipaddress.ip_address(host); port_n = int(port)
    if ep.version != 4: raise ValueError("this worker runtime requires an IPv4 Proton WireGuard endpoint")
    if not 1 <= port_n <= 65535: raise ValueError("invalid WireGuard endpoint port")
    addresses = [ipaddress.ip_interface(x.strip()) for x in i["address"].split(",")]
    v4 = [x for x in addresses if x.version == 4 and x.network.prefixlen == 32 and x.ip.packed[0] == 10 and x.ip.packed[2:] == b"\x00\x02"]
    v6 = [x for x in addresses if x.version == 6 and x.network.prefixlen == 128]
    dns_values = [x.strip() for x in i.get("dns", "").split(",") if x.strip()]
    if len(v4) != 1 or len(v6) > 1: raise ValueError("Proton multi-tunnel addresses and one DNS resolver are required")
    dns4 = []
    for value in dns_values:
        try: candidate = ipaddress.ip_address(value)
        except ValueError: continue
        if candidate.version == 4 and candidate.packed[:2] == v4[0].ip.packed[:2] and candidate.packed[2:] == b"\x00\x01":
            dns4.append(candidate)
    if len(dns4) != 1: raise ValueError("Proton DNS address does not match the multi-tunnel interface address")
    dns = dns4[0]
    allowed_ips = {ipaddress.ip_network(x.strip(), strict=False) for x in p["allowedips"].split(",")}
    if ipaddress.ip_network("0.0.0.0/0") not in allowed_ips or ipaddress.ip_network("::/0") not in allowed_ips:
        raise ValueError("full-tunnel IPv4/IPv6 AllowedIPs required")
    if i.get("mtu") and not 576 <= int(i["mtu"]) <= 9000: raise ValueError("invalid MTU")
    return {"endpoint_ip": str(ep), "endpoint_port": port_n, "endpoint_family": ep.version,
            "dns": str(dns), "config": values}

class StartBody(BaseModel):
    account_id: int = Field(gt=0)
    username: str = Field(min_length=1, max_length=128)
    session_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    callback_token: str = Field(min_length=32, max_length=256)
    vpn_config_id: str = Field(pattern=r"^[a-f0-9]{32}$")

@app.get("/health")
def health():
    if not TOKEN:
        raise HTTPException(503, "AUTOTOK_VPN_MANAGER_TOKEN is not configured")
    _docker()
    return {"status": "ok", "manager": "isolated-wireguard", "docker": "reachable"}

@app.post("/internal/profile/open")
def open_profile(body: StartBody, authorization: str | None = Header(default=None)):
    _auth(authorization)
    if not USERNAME_RE.fullmatch(body.username) or body.username in (".", ".."): raise HTTPException(400, "invalid account username")
    client = _docker(); name = _container_name(body.account_id)
    running_workers = client.containers.list(filters={"label": "autotok.managed=true"})
    if len([c for c in running_workers if c.name != name]) >= MAX_WORKERS:
        raise HTTPException(429, f"Configured Proton worker limit reached ({MAX_WORKERS}).")
    config_rel = f"/data/autotok/vpn_configs/{body.vpn_config_id}.conf"
    account_rel = f"/data/autotok/accounts/{body.username}.json"
    profile_rel = f"/data/autotok/browser_profiles/{body.username}"
    stage_rel = f"/data/autotok/vpn_worker_mounts/{body.account_id}/account.json"
    # The manager sees the same data through its /data mounts. Host paths are
    # needed only for the restricted Docker broker's bind-mount validation.
    config_file = Path(config_rel)
    account_file = Path(account_rel)
    profile_dir = Path(profile_rel)
    stage_file = Path(stage_rel)
    resolver_file = stage_file.parent / "resolv.conf"
    config_host = _host_source(client, config_rel)
    stage_host = _host_source(client, stage_rel)
    resolver_host = stage_host.parent / "resolv.conf"
    profile_host = _host_source(client, profile_rel)
    if (not config_file.is_file() or not account_file.is_file() or account_file.is_symlink()
            or config_file.is_symlink() or profile_dir.is_symlink()):
        raise HTTPException(404, "VPN configuration or saved account session is missing or unsafe")
    try: info = _config_info(config_file)
    except Exception as exc: raise HTTPException(400, f"Invalid saved Proton configuration: {exc}") from None
    profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    stage_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if stage_file.is_symlink() or stage_file.parent.is_symlink():
        raise HTTPException(400, "unsafe worker staging path")
    # Docker creates missing bind sources as directories; clear strays so writes below succeed.
    for stray in (stage_file, resolver_file, stage_file.parent / "wg.conf"):
        if stray.is_dir() and not stray.is_symlink():
            shutil.rmtree(stray)
    # Browser processes run without NET_ADMIN. Give them a private read-only
    # snapshot of their account JSON and own only their persistent profile.
    try:
        account_snapshot = json.loads(account_file.read_text(encoding="utf-8"))
        if not isinstance(account_snapshot, dict) or account_snapshot.get("name") != body.username or not isinstance(account_snapshot.get("cookies", []), list):
            raise ValueError("account session file has an unexpected structure")
        # The assigned Proton tunnel is the browser's egress route. Remove only
        # the proxy from this private browser snapshot; the source account JSON
        # and its proxy remain unchanged for the existing publishing pipeline.
        account_snapshot["proxy"] = None
        stage_file.write_text(json.dumps(account_snapshot, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        raise HTTPException(400, f"Could not prepare isolated browser session: {type(exc).__name__}") from None
    os.chmod(stage_file, 0o400); os.chown(stage_file, 10001, 10001)
    # Do not use Docker's embedded 127.0.0.11 resolver: it can forward DNS
    # outside the worker namespace. Pin a single Proton resolver directly.
    resolver_file.write_text(f"nameserver {info['dns']}\noptions timeout:2 attempts:1\n", encoding="ascii")
    os.chmod(resolver_file, 0o444); os.chown(resolver_file, 10001, 10001)
    # The worker's bootstrap runs as root WITHOUT CAP_DAC_OVERRIDE, so it cannot
    # read the 0600 pool config directly. Stage a root-owned copy next to the
    # account snapshot; the 0700 staging dir keeps it unreachable to the browser uid.
    wg_file = stage_file.parent / "wg.conf"
    if wg_file.is_symlink():
        raise HTTPException(400, "unsafe worker staging path")
    wg_file.write_text(config_file.read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(wg_file, 0o400)
    for root, dirs, files in os.walk(profile_dir, followlinks=False):
        os.chown(root, 10001, 10001, follow_symlinks=False)
        os.chmod(root, 0o700)
        for entry in files:
            item = Path(root) / entry
            if item.is_symlink(): continue
            os.chown(item, 10001, 10001, follow_symlinks=False)
        for entry in dirs:
            item = Path(root) / entry
            if item.is_symlink(): continue
            os.chown(item, 10001, 10001, follow_symlinks=False)
    try:
        default_net, control_net, manager_ip = _manager_networks(client)
        container = None
        try: container = client.containers.get(name)
        except docker.errors.NotFound: pass
        if container is not None:
            labels = container.labels or {}
            same = (labels.get("autotok.account_id") == str(body.account_id)
                    and labels.get("autotok.username") == body.username
                    and labels.get("autotok.vpn_config_id") == body.vpn_config_id
                    and labels.get("autotok.manager_ip") == manager_ip)
            if not same:
                # Assignment changes are only accepted by the API when no
                # browser is active; double-check before replacing the worker.
                try:
                    old_ip = _worker_control_ip(container, control_net)
                    old_profiles = httpx.get(f"http://{old_ip}:7900/browser/profiles", timeout=3).json().get("profiles", [])
                    if any(p.get("status") in ("starting", "active", "stopping") for p in old_profiles):
                        raise HTTPException(409, "Close the existing browser before changing VPN assignment")
                except HTTPException: raise
                except Exception: pass
                container.remove(force=True); container = None
        if container is not None and container.status != "running":
            # Exited/restarting workers cannot be trusted to have a live tunnel.
            # Remove them and recreate from the saved config before any browser starts.
            try: container.remove(force=True)
            except Exception: pass
            container = None
        if container is not None and container.status == "running":
            try:
                current_ip = _worker_control_ip(container, control_net)
                current_vpn = httpx.get(f"http://{current_ip}:7900/vpn/status", timeout=3).json()
                if current_vpn.get("status") == "failed":
                    container.stop(timeout=5)
                    container.remove()
                    container = None
            except Exception:
                # A starting worker may not have exposed its status endpoint yet;
                # the readiness loop below handles that state without opening Chromium.
                pass
        if container is None:
            try:
                mounts = {
                    str(stage_host.parent / "wg.conf"): {"bind": "/vpn/wg.conf", "mode": "ro"},
                    str(stage_host): {"bind": account_rel, "mode": "ro"},
                    str(resolver_host): {"bind": "/etc/resolv.conf", "mode": "ro"},
                    str(profile_host): {"bind": profile_rel, "mode": "rw"},
                }
                host_config = client.api.create_host_config(
                    binds=mounts, network_mode=default_net,
                    cap_drop=["ALL"], cap_add=["NET_ADMIN", "SETUID", "SETGID", "SETPCAP"],
                    security_opt=["no-new-privileges:true"], read_only=True,
                    tmpfs={"/tmp": "rw,noexec,nosuid,size=256m,mode=1777", "/run": "rw,nosuid,size=64m,mode=755",
                           "/var/tmp": "rw,noexec,nosuid,size=64m,mode=1777"},
                    shm_size="512m", init=True, restart_policy={"Name": "on-failure", "MaximumRetryCount": 2},
                )
                created = client.api.create_container(
                    WORKER_IMAGE, name=name,
                    environment={
                        "AUTOTOK_HOME": "/data/autotok",
                        "AUTOTOK_VPN_CONFIG_PATH": "/vpn/wg.conf",
                        "AUTOTOK_WORKER_USERNAME": body.username,
                        "AUTOTOK_VPN_MANAGER_IP": manager_ip,
                        "AUTOTOK_WORKER_UID": "10001",
                        "AUTOTOK_WORKER_GID": "10001",
                    },
                    host_config=host_config,
                    labels={"autotok.managed": "true", "autotok.account_id": str(body.account_id),
                            "autotok.username": body.username, "autotok.vpn_config_id": body.vpn_config_id,
                            "autotok.manager_ip": manager_ip},
                )
                container = client.containers.get(created["Id"])
                container.start()
                client.networks.get(control_net).connect(container, aliases=[name])
            except Exception as exc:
                if container is not None:
                    try: container.stop(timeout=5)
                    except Exception: pass
                    try: container.remove(force=True)
                    except Exception: pass
                _cleanup_stage(client, body.account_id)
                raise HTTPException(502, f"Could not create isolated VPN worker: {type(exc).__name__}") from None
        else:
            if container.status != "running": container.start()
        worker_ip = _worker_control_ip(container, control_net)
        worker = f"http://{worker_ip}:7900"
        # Do not start Chromium until the worker has established WireGuard,
        # passed its kill-switch setup and exposed its health endpoint.
        deadline = time.monotonic() + 90
        last_error = None
        while time.monotonic() < deadline:
            try:
                h = httpx.get(f"{worker}/vpn/status", timeout=3)
                if h.status_code == 200 and h.json().get("status") == "connected": break
                if h.status_code == 200 and h.json().get("status") == "failed":
                    last_error = h.json().get("error", "VPN watchdog reported failure")
                    break
                last_error = h.text[:200]
            except Exception as exc:
                last_error = str(exc)
                # A worker whose bootstrap exited (bounded restarts) will never answer:
                # stop waiting and report its own reason instead of a 90s timeout.
                try:
                    container.reload()
                    if container.status in ("exited", "dead") or int(container.attrs.get("RestartCount", 0) or 0) >= 2:
                        deadline = 0
                except Exception:
                    pass
            time.sleep(2)
        else:
            reason = _worker_failure_reason(container)
            try:
                container.stop(timeout=5)
                container.remove()
            except Exception: pass
            _cleanup_stage(client, body.account_id)
            raise HTTPException(503, f"VPN worker did not become ready; browser was not started ({reason or last_error or 'timeout'})")
        if last_error and h.status_code == 200 and h.json().get("status") == "failed":
            try:
                container.stop(timeout=5)
                container.remove()
            except Exception: pass
            _cleanup_stage(client, body.account_id)
            raise HTTPException(503, f"VPN worker failed its health check: {last_error}")
        try:
            status_response = httpx.get(f"{worker}/vpn/status", timeout=5)
            status_response.raise_for_status()
            status = status_response.json()
        except Exception as exc:
            try: container.stop(timeout=5)
            except Exception: pass
            try: container.remove(force=True)
            except Exception: pass
            _cleanup_stage(client, body.account_id)
            raise HTTPException(503, f"VPN worker status could not be verified: {type(exc).__name__}") from None
        for other in client.containers.list(filters={"label": "autotok.managed=true"}):
            if other.name == name or other.status != "running": continue
            try:
                other_ip = _worker_control_ip(other, control_net)
                ov = httpx.get(f"http://{other_ip}:7900/vpn/status", timeout=3).json()
                if (status.get("status") == "connected" and ov.get("status") == "connected"
                        and status.get("ipv4") and status.get("ipv4") == ov.get("ipv4")):
                    container.stop(timeout=5)
                    container.remove()
                    _cleanup_stage(client, body.account_id)
                    raise HTTPException(409, "This Proton configuration uses the same active IPv4 exit as another account. Choose a different Proton server configuration.")
            except HTTPException: raise
            except Exception: pass
        callback = f"http://{manager_ip}:7901/callback/{body.account_id}/browser-profile/sync?session_id={body.session_id}"
        try:
            r = httpx.post(f"{worker}/browser/profile/open", json={
                "username": body.username, "session_id": body.session_id,
                "callback_url": callback, "callback_token": body.callback_token,
            }, timeout=20)
            r.raise_for_status(); result = r.json()
        except Exception as exc:
            try: container.stop(timeout=5)
            except Exception: pass
            try: container.remove(force=True)
            except Exception: pass
            _cleanup_stage(client, body.account_id)
            raise HTTPException(502, f"Browser failed to start inside VPN worker: {type(exc).__name__}") from None
        result.update({"vpn_status": "connected", "vpn_ip": status.get("ipv4"),
                       "vpn_ipv6": status.get("ipv6"), "vpn_ipv6_mode": status.get("ipv6_mode"),
                       "vpn_kill_switch": status.get("kill_switch"),
                       "vpn_isolation": "dedicated-container-network-namespace"})
        return result
    except HTTPException: raise
    except Exception as exc:
        raise HTTPException(502, f"Could not start isolated VPN browser: {type(exc).__name__}: {str(exc)[:300]}") from None

@app.post("/callback/{account_id}/browser-profile/sync")
async def relay_profile_cookie_callback(account_id: int, session_id: str, request: Request):
    """Relay the worker's signed cookie snapshot to the API over the compose network.

    Workers cannot address the API directly. The manager accepts this callback
    only from the exact worker container IP assigned to the account, then the
    API independently verifies the HMAC session token.
    """
    if account_id <= 0 or not re.fullmatch(r"[a-f0-9]{32}", session_id):
        raise HTTPException(400, "invalid callback identity")
    profile_token = request.headers.get("X-AutoTok-Profile-Token", "")
    if len(profile_token) < 32 or request.headers.get("X-Requested-With") != "autotok":
        raise HTTPException(403, "missing signed browser callback headers")
    if int(request.headers.get("content-length", "0") or 0) > 2 * 1024 * 1024:
        raise HTTPException(413, "browser cookie snapshot is too large")
    client = _docker()
    name = _container_name(account_id)
    try:
        worker = client.containers.get(name)
        worker.reload()
        labels = worker.labels or {}
        if worker.status != "running" or labels.get("autotok.account_id") != str(account_id):
            raise HTTPException(403, "account worker is not active")
        _default_net, control_net, _manager_ip = _manager_networks(client)
        worker_ip = ((worker.attrs.get("NetworkSettings") or {}).get("Networks") or {}).get(control_net, {}).get("IPAddress")
        if not worker_ip or request.client is None or request.client.host != worker_ip:
            raise HTTPException(403, "callback did not originate from the assigned worker")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(403, "assigned worker could not be verified") from None
    body = await request.body()
    if len(body) > 2 * 1024 * 1024:
        raise HTTPException(413, "browser cookie snapshot is too large")
    try:
        async with httpx.AsyncClient(timeout=20) as api_client:
            upstream = await api_client.post(
                f"http://api:8000/api/accounts/{account_id}/browser-profile/sync",
                params={"session_id": session_id}, content=body,
                headers={"X-Requested-With": "autotok", "X-AutoTok-Profile-Token": profile_token,
                         "Content-Type": request.headers.get("content-type", "application/json")},
            )
        return Response(content=upstream.content, status_code=upstream.status_code,
                        media_type=upstream.headers.get("content-type", "application/json"))
    except Exception as exc:
        raise HTTPException(502, f"Account cookie callback relay failed: {type(exc).__name__}") from None


@app.get("/internal/profiles")
def profiles(authorization: str | None = Header(default=None)):
    _auth(authorization); client = _docker(); result = []
    _default_net, control_net, _manager_ip = _manager_networks(client)
    containers = client.containers.list(all=True, filters={"label": "autotok.managed=true"})
    for container in containers:
        labels = container.labels or {}; account_id = int(labels.get("autotok.account_id", "0") or 0)
        item = {"username": labels.get("autotok.username"), "account_id": account_id,
                "vpn_config_id": labels.get("autotok.vpn_config_id"), "status": "failed", "error": None,
                "vpn_status": "stopped" if container.status != "running" else "connecting",
                "session_id": None, "vpn_ip": None, "vpn_ipv6": None}
        if container.status in ("exited", "dead", "restarting"):
            # Keep the worker's own reason (it never prints keys or config contents).
            reason = _worker_failure_reason(container)
            try: container.remove(force=True)
            except Exception: pass
            _cleanup_stage(client, account_id)
            item["error"] = ("VPN worker exited or entered a restart loop; worker removed, browser profile preserved"
                             + (f" - reason: {reason}" if reason else ""))
        elif container.status == "running":
            try:
                worker_ip = _worker_control_ip(container, control_net)
                p = httpx.get(f"http://{worker_ip}:7900/browser/profiles", timeout=4).json().get("profiles", [])
                if p: item.update(p[0])
                v = httpx.get(f"http://{worker_ip}:7900/vpn/status", timeout=4).json()
                item.update({"vpn_status": v.get("status"), "vpn_ip": v.get("ipv4"),
                             "vpn_ipv6": v.get("ipv6"), "vpn_ipv6_mode": v.get("ipv6_mode"),
                             "vpn_kill_switch": v.get("kill_switch")})
                if v.get("status") == "failed":
                    item.update({"status": "failed", "session_id": None,
                                 "error": v.get("error") or "VPN watchdog failed; browser closed"})
                    try: container.stop(timeout=5)
                    except Exception: pass
                    try: container.remove(force=True)
                    except Exception: pass
                    _cleanup_stage(client, account_id)
            except Exception as exc:
                age = _container_age(container)
                if age is not None and age < STARTUP_GRACE_SECONDS:
                    # Still bootstrapping (handshake → firewall → exit-IP/DNS probe → Chromium):
                    # its control port is not up yet, which is normal, not an error.
                    item.update({"status": "starting", "vpn_status": "connecting", "error": None})
                else:
                    reason = _worker_failure_reason(container)
                    item["error"] = (f"worker unavailable: {type(exc).__name__}"
                                     + (f" - reason: {reason}" if reason else ""))
        result.append(item)
    return {"profiles": result}


class ProfileCommandBody(BaseModel):
    action: str
    payload: dict = {}
    timeout: float = 15.0


@app.post("/internal/profile/{account_id}/command")
def profile_command(account_id: int, body: ProfileCommandBody, username: str = "",
                    authorization: str | None = Header(default=None)):
    _auth(authorization); client = _docker(); name = _container_name(account_id)
    _default_net, control_net, _manager_ip = _manager_networks(client)
    try: container = client.containers.get(name)
    except docker.errors.NotFound: raise HTTPException(404, "VPN worker not found")
    container.reload()
    if container.status != "running": raise HTTPException(409, "VPN worker is not running")
    username = username or (container.labels or {}).get("autotok.username", "")
    if not username or not USERNAME_RE.fullmatch(username): raise HTTPException(400, "valid username is required")
    worker_ip = _worker_control_ip(container, control_net)
    if not worker_ip: raise HTTPException(503, "VPN worker control address unavailable")
    try:
        r = httpx.post(
            f"http://{worker_ip}:7900/browser/profile/{username}/command",
            json={"action": body.action, "payload": body.payload, "timeout": body.timeout},
            timeout=body.timeout + 10,
        )
        try: data = r.json()
        except Exception: data = {"detail": r.text}
        if r.status_code >= 400:
            raise HTTPException(r.status_code, data.get("detail", f"worker command failed HTTP {r.status_code}"))
        return data
    except HTTPException: raise
    except Exception as exc: raise HTTPException(502, f"VPN browser command failed: {type(exc).__name__}") from None


@app.post("/internal/profile/{account_id}/close")
def close_profile(account_id: int, username: str = "", delete_data: bool = False,
                  authorization: str | None = Header(default=None)):
    _auth(authorization); client = _docker(); name = _container_name(account_id)
    _default_net, control_net, _manager_ip = _manager_networks(client)
    try: container = client.containers.get(name)
    except docker.errors.NotFound: container = None
    try:
        if container is not None:
            username = (container.labels or {}).get("autotok.username", username)
            container.reload()
            if container.status == "running":
                try:
                    worker_ip = _worker_control_ip(container, control_net)
                    httpx.delete(f"http://{worker_ip}:7900/browser/profile/{username}", timeout=10)
                    # The worker returns 202 while its browser thread performs
                    # the final cookie sync and closes the persistent context.
                    # Wait for that thread before stopping its container.
                    deadline = time.monotonic() + 25
                    while time.monotonic() < deadline:
                        profiles = httpx.get(f"http://{worker_ip}:7900/browser/profiles", timeout=3).json().get("profiles", [])
                        profile = next((p for p in profiles if p.get("username") == username), None)
                        if profile is None or profile.get("status") in ("closed", "failed"):
                            break
                        time.sleep(0.5)
                except Exception:
                    pass
                container.stop(timeout=10)
            container.remove()
        # Staged cookie snapshots are disposable copies; the API account JSON
        # remains authoritative and is never deleted by this manager.
        _cleanup_stage(client, account_id)
        if delete_data and username:
            if not USERNAME_RE.fullmatch(username) or username in (".", ".."): raise HTTPException(400, "invalid account username")
            profile = Path(f"/data/autotok/browser_profiles/{username}")
            if profile.is_symlink(): raise HTTPException(400, "refusing to delete a symlinked browser profile")
            if profile.is_dir(): shutil.rmtree(profile)
        return {"status": "closed", "worker_removed": bool(container), "profile_data_deleted": bool(delete_data)}
    except HTTPException: raise
    except Exception as exc: raise HTTPException(502, f"Could not stop VPN worker: {type(exc).__name__}") from None

@app.api_route("/proxy/{account_id}/{path:path}", methods=["GET", "HEAD", "OPTIONS"])
async def proxy_http(account_id: int, path: str, request: Request):
    if account_id <= 0 or ".." in Path(path).parts: raise HTTPException(400, "invalid proxy path")
    name = _container_name(account_id)
    headers = {k: v for k, v in request.headers.items() if k.lower() not in {"host", "connection", "upgrade", "content-length"}}
    try:
        docker_client = _docker(); _default_net, control_net, _manager_ip = _manager_networks(docker_client)
        container = docker_client.containers.get(name)
        worker_ip = _worker_control_ip(container, control_net)
        async with httpx.AsyncClient(timeout=60, follow_redirects=False) as client:
            upstream = await client.request(request.method, f"http://{worker_ip}:6080/{path}", params=request.query_params,
                                            headers=headers, content=await request.body())
        response_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in {"transfer-encoding", "connection", "content-encoding"}}
        return Response(upstream.content, status_code=upstream.status_code, headers=response_headers)
    except Exception as exc: raise HTTPException(502, f"VPN browser proxy unavailable: {type(exc).__name__}") from None

@app.websocket("/proxy/{account_id}/{path:path}")
async def proxy_websocket(websocket: WebSocket, account_id: int, path: str):
    if account_id <= 0 or ".." in Path(path).parts:
        await websocket.close(code=1008); return
    name = _container_name(account_id)
    await websocket.accept()
    try:
        docker_client = _docker(); _default_net, control_net, _manager_ip = _manager_networks(docker_client)
        container = docker_client.containers.get(name)
        worker_ip = _worker_control_ip(container, control_net)
        uri = f"ws://{worker_ip}:6080/{path}" + (f"?{websocket.url.query}" if websocket.url.query else "")
        async with websockets.connect(uri, max_size=None, ping_interval=20, ping_timeout=20) as upstream:
            async def client_to_worker():
                while True:
                    msg = await websocket.receive()
                    if msg.get("type") == "websocket.disconnect": return
                    if msg.get("text") is not None: await upstream.send(msg["text"])
                    elif msg.get("bytes") is not None: await upstream.send(msg["bytes"])
            async def worker_to_client():
                async for msg in upstream:
                    if isinstance(msg, bytes): await websocket.send_bytes(msg)
                    else: await websocket.send_text(msg)
            tasks = [asyncio.create_task(client_to_worker()), asyncio.create_task(worker_to_client())]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending: task.cancel()
    except (WebSocketDisconnect, websockets.exceptions.ConnectionClosed): pass
    except Exception:
        try: await websocket.close(code=1011)
        except Exception: pass


@app.on_event("startup")
def cleanup_orphan_worker_staging():
    try:
        client = _docker()
        _default_net, _control_net, manager_ip = _manager_networks(client)
        workers = client.containers.list(all=True, filters={"label": "autotok.managed=true"})
        for worker in workers:
            if (worker.labels or {}).get("autotok.manager_ip") != manager_ip:
                try: worker.remove(force=True)
                except Exception: pass
        live = {str((c.labels or {}).get("autotok.account_id")) for c in client.containers.list(all=True, filters={"label": "autotok.managed=true"})}
        root = Path("/data/autotok/vpn_worker_mounts")
        if root.is_dir() and not root.is_symlink():
            for child in root.iterdir():
                if child.is_dir() and not child.is_symlink() and child.name not in live:
                    shutil.rmtree(child)
    except Exception:
        pass
