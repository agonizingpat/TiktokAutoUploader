"""Narrow Docker API broker for AutoTok VPN workers.

This intentionally does NOT expose the generic Docker socket API. It permits
only inspection of the AutoTok manager/worker containers and Compose networks,
creation of a fixed unprivileged worker shape with four allowlisted data mounts,
worker start/stop/removal, and connection to the private vpn_control network.
"""
from __future__ import annotations
import asyncio, json, os, re
from pathlib import PurePosixPath
from urllib.parse import urlsplit, unquote

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import Response, JSONResponse

app = FastAPI(title="AutoTok restricted Docker worker broker", docs_url=None, redoc_url=None)
SOCKET = "/var/run/docker.sock"
DATA_ROOT = os.environ.get("AUTOTOK_HOST_DATA_ROOT", "").rstrip("/")
MAX_WORKERS = max(1, min(10, int(os.environ.get("AUTOTOK_MAX_VPN_TUNNELS", "10"))))
CREATE_LOCK = asyncio.Lock()
MANAGER_NAME = os.environ.get("AUTOTOK_MANAGER_CONTAINER_NAME", "autotok-vpn-manager")
WORKER_IMAGE = os.environ.get("AUTOTOK_VPN_WORKER_IMAGE", "tiktok-vpn-worker:latest")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
HEX32 = re.compile(r"^[a-f0-9]{32}$")
ALLOWED_CAPS = {"NET_ADMIN", "SETUID", "SETGID", "SETPCAP"}


def _versionless(path: str) -> str:
    return re.sub(r"^/v[0-9]+\.[0-9]+", "", path, count=1)

async def _raw(method: str, path: str, query: str = "", body: bytes = b"") -> httpx.Response:
    transport = httpx.AsyncHTTPTransport(uds=SOCKET)
    async with httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=30) as client:
        url = path + (f"?{query}" if query else "")
        return await client.request(method, url, content=body,
                                    headers={"Content-Type": "application/json"} if body else {})

async def _json(method: str, path: str, query: str = "", body: dict | None = None):
    raw = await _raw(method, path, query, json.dumps(body).encode() if body is not None else b"")
    if raw.status_code >= 400:
        raise ValueError(f"Docker API returned {raw.status_code}")
    return raw.json() if raw.content else None

async def _network(network_id: str) -> dict:
    return await _json("GET", f"/networks/{network_id}")

async def _manager_inspect() -> dict:
    return await _json("GET", f"/containers/{MANAGER_NAME}/json")

async def _manager_network_info() -> tuple[str, str, str]:
    manager = await _manager_inspect()
    networks = (manager.get("NetworkSettings") or {}).get("Networks") or {}
    default_name = control_name = None
    for network_name in networks:
        network_data = await _network(network_name)
        kind = (network_data.get("Labels") or {}).get("com.docker.compose.network")
        if kind == "default": default_name = network_name
        if kind == "vpn_control": control_name = network_name
    manager_ip = networks.get(control_name, {}).get("IPAddress") if control_name else None
    if not default_name or not control_name or not manager_ip:
        raise ValueError("manager must be attached to AutoTok default and vpn_control networks")
    return default_name, control_name, manager_ip

async def _container_inspect(container_id: str) -> dict:
    return await _json("GET", f"/containers/{container_id}/json")

async def _is_worker(container_id: str) -> dict:
    raw = await _raw("GET", f"/containers/{container_id}/json")
    if raw.status_code == 404:
        raise FileNotFoundError(container_id)
    if raw.status_code >= 400:
        raise ValueError(f"Docker inspect returned {raw.status_code}")
    data = raw.json()
    labels = ((data.get("Config") or {}).get("Labels") or {})
    if labels.get("autotok.managed") != "true" or (data.get("Config") or {}).get("Image") != WORKER_IMAGE:
        raise ValueError("container is not an AutoTok VPN worker")
    _validate_worker_inspect(data)
    default_name, _control_name, manager_ip = await _manager_network_info()
    host = data.get("HostConfig") or {}
    if host.get("NetworkMode") != default_name or labels.get("autotok.manager_ip") != manager_ip:
        raise ValueError("worker network or manager binding is invalid")
    return data

def _expected_binds(account_id: int, username: str, config_id: str) -> set[str]:
    root = DATA_ROOT
    return {
        f"{root}/vpn_worker_mounts/{account_id}/wg.conf:/vpn/wg.conf:ro",
        f"{root}/vpn_worker_mounts/{account_id}/account.json:/data/autotok/accounts/{username}.json:ro",
        f"{root}/vpn_worker_mounts/{account_id}/resolv.conf:/etc/resolv.conf:ro",
        f"{root}/browser_profiles/{username}:/data/autotok/browser_profiles/{username}:rw",
    }

def _validate_worker_inspect(data: dict) -> None:
    config = data.get("Config") or {}; host = data.get("HostConfig") or {}
    labels = config.get("Labels") or {}
    try:
        account_id = int(labels.get("autotok.account_id", "0"))
        username = labels.get("autotok.username", "")
        config_id = labels.get("autotok.vpn_config_id", "")
    except Exception: raise ValueError("invalid worker labels") from None
    if account_id <= 0 or not USERNAME_RE.fullmatch(username) or username in (".", "..") or not HEX32.fullmatch(config_id):
        raise ValueError("invalid worker identity labels")
    if config.get("Image") != WORKER_IMAGE or labels.get("autotok.managed") != "true":
        raise ValueError("unexpected worker image or labels")
    if set(host.get("CapAdd") or []) != ALLOWED_CAPS or set(host.get("CapDrop") or []) != {"ALL"}:
        raise ValueError("worker capability set is not allowlisted")
    if host.get("Privileged") or not host.get("ReadonlyRootfs"):
        raise ValueError("worker must be non-privileged with a read-only root filesystem")
    if set(host.get("SecurityOpt") or []) != {"no-new-privileges:true"}:
        raise ValueError("worker no-new-privileges option is required")
    devices = host.get("Devices") or []
    if devices:
        raise ValueError("VPN worker must not receive arbitrary host devices")
    if set(host.get("Binds") or []) != _expected_binds(account_id, username, config_id):
        raise ValueError("worker bind mounts are not allowlisted")
    if host.get("PortBindings") or host.get("Mounts") or host.get("VolumesFrom"):
        raise ValueError("worker cannot publish ports or add mounts")
    expected_tmpfs = {
        "/tmp": "rw,noexec,nosuid,size=256m,mode=1777",
        "/run": "rw,nosuid,size=64m,mode=755",
        "/var/tmp": "rw,noexec,nosuid,size=64m,mode=1777",
    }
    if host.get("Tmpfs") != expected_tmpfs or int(host.get("ShmSize") or 0) != 536870912 or host.get("Init") is not True:
        raise ValueError("worker writable temporary filesystems or init settings are invalid")
    if host.get("AutoRemove") or (config.get("User") or ""):
        raise ValueError("worker auto-remove or user override is forbidden")
    for namespace_key in ("PidMode", "IpcMode", "UTSMode", "UsernsMode", "CgroupnsMode"):
        if host.get(namespace_key) == "host":
            raise ValueError("host namespaces are forbidden")
    if host.get("Dns") or host.get("DnsSearch") or host.get("ExtraHosts"):
        raise ValueError("worker must use the pinned Proton resolver and manager relay")
    if (host.get("DeviceRequests") or host.get("Sysctls") or host.get("DeviceCgroupRules")
            or host.get("Ulimits") or host.get("GroupAdd") or host.get("StorageOpt")
            or host.get("CgroupParent") or host.get("Runtime") not in (None, "", "runc")):
        raise ValueError("additional device, kernel, or runtime settings are forbidden")
    restart_policy = host.get("RestartPolicy", {})
    rp_name = restart_policy.get("Name")
    rp_retries = int(restart_policy.get("MaximumRetryCount") or 0)
    if rp_name == "on-failure":
        if rp_retries < 1 or rp_retries > 2:
            raise ValueError("worker restart policy is invalid")
    elif rp_name != "unless-stopped":
        raise ValueError("worker restart policy is invalid")
    if host.get("NetworkMode") in ("host", "none", "container") or not host.get("NetworkMode"):
        raise ValueError("worker must use the AutoTok default bridge network")
    env = {}
    for item in config.get("Env") or []:
        if "=" in item:
            k, v = item.split("=", 1); env[k] = v
    expected_env = {
        "AUTOTOK_HOME": "/data/autotok",
        "AUTOTOK_VPN_CONFIG_PATH": "/vpn/wg.conf",
        "AUTOTOK_WORKER_USERNAME": username,
        "AUTOTOK_WORKER_UID": "10001",
        "AUTOTOK_WORKER_GID": "10001",
    }
    if any(env.get(k) != v for k, v in expected_env.items()):
        raise ValueError("worker environment is not allowlisted")
    manager_ip = labels.get("autotok.manager_ip", "")
    if not re.fullmatch(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}", manager_ip) or env.get("AUTOTOK_VPN_MANAGER_IP") != manager_ip:
        raise ValueError("worker manager address is invalid")


async def _is_managed_worker_for_delete(container_id: str) -> dict:
    """Allow deletion-only cleanup of stale workers, including old manager IPs."""
    raw = await _raw("GET", f"/containers/{container_id}/json")
    if raw.status_code == 404:
        raise FileNotFoundError(container_id)
    if raw.status_code >= 400:
        raise ValueError(f"Docker inspect returned {raw.status_code}")
    data = raw.json()
    config = data.get("Config") or {}
    labels = config.get("Labels") or {}
    try:
        account_id = int(labels.get("autotok.account_id", "0"))
    except Exception:
        account_id = 0
    username = labels.get("autotok.username", "")
    config_id = labels.get("autotok.vpn_config_id", "")
    if (labels.get("autotok.managed") != "true" or config.get("Image") != WORKER_IMAGE
            or account_id <= 0 or not USERNAME_RE.fullmatch(username)
            or username in (".", "..") or not HEX32.fullmatch(config_id)):
        raise ValueError("container is not a labelled AutoTok VPN worker")
    return data

async def _validate_create(body: dict, query: str) -> None:
    if not DATA_ROOT or not DATA_ROOT.startswith("/"):
        raise ValueError("AUTOTOK_HOST_DATA_ROOT is not configured")
    args = dict(x.split("=", 1) for x in query.split("&") if "=" in x)
    name = args.get("name", "")
    labels = body.get("Labels") or {}
    try: account_id = int(labels.get("autotok.account_id", "0"))
    except Exception: account_id = 0
    username = labels.get("autotok.username", "")
    config_id = labels.get("autotok.vpn_config_id", "")
    if (name != f"autotok-vpn-{account_id}" or account_id <= 0
            or not USERNAME_RE.fullmatch(username) or username in (".", "..")
            or not HEX32.fullmatch(config_id) or labels.get("autotok.managed") != "true"):
        raise ValueError("worker name or identity labels are invalid")
    if body.get("Image") != WORKER_IMAGE or body.get("Cmd") not in (None, [], ()) or body.get("Entrypoint") not in (None, [], ()):
        raise ValueError("only the fixed worker image and entrypoint are allowed")
    if body.get("NetworkingConfig") not in (None, {}) or body.get("Volumes") not in (None, {}):
        raise ValueError("additional network attachments or anonymous volumes are forbidden")
    if body.get("User") not in (None, ""):
        raise ValueError("worker user override is forbidden")
    host = body.get("HostConfig") or {}
    default_name, control_name, manager_ip = await _manager_network_info()
    if host.get("NetworkMode") != default_name:
        raise ValueError("worker must join the AutoTok default bridge network")
    # Validate all security-critical fields before the Docker daemon sees a create request.
    fake = {"Config": {"Image": body.get("Image"), "Labels": labels, "Env": body.get("Env") or []}, "HostConfig": host}
    _validate_worker_inspect(fake)
    allowed_labels = {"autotok.managed", "autotok.account_id", "autotok.username", "autotok.vpn_config_id", "autotok.manager_ip"}
    if set(labels) != allowed_labels:
        raise ValueError("unexpected worker labels")
    env_keys = {x.split("=", 1)[0] for x in body.get("Env") or [] if "=" in x}
    if env_keys != {"AUTOTOK_HOME", "AUTOTOK_VPN_CONFIG_PATH", "AUTOTOK_WORKER_USERNAME", "AUTOTOK_VPN_MANAGER_IP", "AUTOTOK_WORKER_UID", "AUTOTOK_WORKER_GID"}:
        raise ValueError("unexpected worker environment variables")
    if labels.get("autotok.manager_ip") != dict(x.split("=", 1) for x in body.get("Env") or [] if "=" in x).get("AUTOTOK_VPN_MANAGER_IP"):
        raise ValueError("worker manager IP label mismatch")
    # The manager's address must be the one actually assigned on vpn_control.
    if labels.get("autotok.manager_ip") != manager_ip:
        raise ValueError("worker is not bound to the current manager control IP")

async def _validate_control_network(network_id: str) -> dict:
    network = await _network(network_id)
    labels = network.get("Labels") or {}
    if labels.get("com.docker.compose.network") != "vpn_control" or not network.get("Internal"):
        raise ValueError("only the internal AutoTok vpn_control network is allowed")
    return network

@app.get("/health")
async def health():
    try:
        r = await _raw("GET", "/_ping")
        if r.status_code != 200: return JSONResponse({"status": "unhealthy"}, status_code=503)
        if not DATA_ROOT: return JSONResponse({"status": "unhealthy", "error": "host data root missing"}, status_code=503)
        return {"status": "ok", "docker": "reachable", "mode": "restricted-worker-api"}
    except Exception:
        return JSONResponse({"status": "unhealthy"}, status_code=503)

async def _dispatch(method: str, path: str, query: str, body: bytes):
    clean = unquote(_versionless(path))
    if clean in ("/_ping", "/version") and method == "GET":
        return await _raw(method, path, query, body)
    if clean == "/containers/json" and method == "GET":
        response = await _raw(method, path, query, body)
        if response.status_code == 200:
            try:
                items = response.json()
                items = [x for x in items if ((x.get("Labels") or {}).get("autotok.managed") == "true") and x.get("Image") == WORKER_IMAGE]
                return JSONResponse(items, status_code=200)
            except Exception: return JSONResponse({"message": "invalid Docker container list"}, status_code=502)
        return response
    m = re.fullmatch(r"/containers/([^/]+)/json", clean)
    if m and method == "GET":
        name = m.group(1)
        if name != MANAGER_NAME:
            try: await _is_worker(name)
            except FileNotFoundError: return await _raw(method, path, query, body)
            except Exception: return JSONResponse({"message": "container is not an allowed AutoTok worker"}, status_code=403)
        return await _raw(method, path, query, body)
    m = re.fullmatch(r"/networks/([^/]+)", clean)
    if m and method == "GET":
        try: await _validate_control_network(m.group(1))
        except Exception:
            # The manager also inspects its default network to learn its name.
            try:
                network = await _network(m.group(1))
                if (network.get("Labels") or {}).get("com.docker.compose.network") != "default":
                    raise ValueError("not an AutoTok Compose network")
            except Exception: return JSONResponse({"message": "network is not allowed"}, status_code=403)
        return await _raw(method, path, query, body)
    if re.fullmatch(r"/images/" + re.escape(WORKER_IMAGE) + r"/json", clean) and method == "GET":
        return await _raw(method, path, query, body)
    if clean == "/containers/create" and method == "POST":
        try: await _validate_create(json.loads(body or b"{}"), query)
        except Exception as exc: return JSONResponse({"message": f"worker create rejected: {str(exc)[:180]}"}, status_code=403)
        # Serialize creation so concurrent API requests cannot exceed the plan cap.
        async with CREATE_LOCK:
            listed = await _raw("GET", "/containers/json", "all=1")
            if listed.status_code != 200:
                return JSONResponse({"message": "could not verify existing worker count"}, status_code=502)
            try:
                workers = [x for x in listed.json() if ((x.get("Labels") or {}).get("autotok.managed") == "true") and x.get("Image") == WORKER_IMAGE]
                if len(workers) >= MAX_WORKERS:
                    return JSONResponse({"message": f"AutoTok worker limit ({MAX_WORKERS}) reached"}, status_code=429)
            except Exception: return JSONResponse({"message": "could not validate worker limit"}, status_code=502)
            return await _raw(method, path, query, body)
    m = re.fullmatch(r"/networks/([^/]+)/connect", clean)
    if m and method == "POST":
        try:
            await _validate_control_network(m.group(1))
            payload = json.loads(body or b"{}")
            container_id = payload.get("Container", "")
            worker = await _is_worker(container_id)
            name = (worker.get("Name") or "").lstrip("/")
            endpoint = payload.get("EndpointConfig") or {}
            aliases = endpoint.get("Aliases") or []
            if aliases != [name] or set(endpoint) != {"Aliases"}:
                raise ValueError("unexpected network endpoint options")
            if set(payload) != {"Container", "EndpointConfig"}: raise ValueError("unexpected network connect options")
        except FileNotFoundError: return JSONResponse({"message": "worker container not found"}, status_code=404)
        except Exception as exc: return JSONResponse({"message": f"network connect rejected: {str(exc)[:160]}"}, status_code=403)
        return await _raw(method, path, query, body)
    m = re.fullmatch(r"/containers/([^/]+)/(start|stop)", clean)
    if m and method == "POST":
        try: await _is_worker(m.group(1))
        except FileNotFoundError: return JSONResponse({"message": "worker container not found"}, status_code=404)
        except Exception: return JSONResponse({"message": "only AutoTok workers may be started/stopped"}, status_code=403)
        return await _raw(method, path, query, body)
    m = re.fullmatch(r"/containers/([^/]+)", clean)
    if m and method == "DELETE":
        try: await _is_managed_worker_for_delete(m.group(1))
        except FileNotFoundError: return JSONResponse({"message": "worker container not found"}, status_code=404)
        except Exception: return JSONResponse({"message": "only labelled AutoTok VPN workers may be removed"}, status_code=403)
        delete_args = dict(x.split("=", 1) for x in query.split("&") if "=" in x)
        if delete_args.get("v", "0") in ("1", "true", "True"):
            return JSONResponse({"message": "removal of anonymous volumes is not allowed"}, status_code=403)
        return await _raw(method, path, query, body)
    return JSONResponse({"message": "Docker API operation is not allowed by the AutoTok worker broker"}, status_code=403)

@app.api_route("/", methods=["GET", "POST", "DELETE"])
async def root(request: Request):
    body = await request.body()
    response = await _dispatch(request.method, "/", request.scope.get("query_string", b"").decode(), body)
    if isinstance(response, JSONResponse):
        return response
    return Response(content=response.content, status_code=response.status_code, headers={k:v for k,v in response.headers.items() if k.lower() in {"content-type"}})

@app.api_route("/{path:path}", methods=["GET", "POST", "DELETE"])
async def docker_api(path: str, request: Request):
    body = await request.body()
    response = await _dispatch(request.method, "/" + path, request.scope.get("query_string", b"").decode(), body)
    if isinstance(response, JSONResponse):
        return response
    return Response(content=response.content, status_code=response.status_code, headers={k:v for k,v in response.headers.items() if k.lower() in {"content-type"}})
