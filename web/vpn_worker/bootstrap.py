"""Bring up a full-tunnel WireGuard interface and enforce an egress kill switch.

This runs as PID 1's preflight before Xvfb/Chromium starts. The container has
its own network namespace; firewall policy is installed before browser startup.
"""
from __future__ import annotations
import ipaddress, json, os, re, socket, subprocess, sys, time, urllib.request
from pathlib import Path

CONFIG = Path(os.environ.get("AUTOTOK_VPN_CONFIG_PATH", "/vpn/wg.conf"))
STATE = Path("/run/autotok/vpn-status.json")

def run(*args: str, check: bool = True) -> str:
    p = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and p.returncode:
        raise RuntimeError(f"command failed ({args[0]}): {p.stderr.strip()[:500]}")
    return p.stdout.strip()

def parse_config(text: str) -> dict:
    import base64, binascii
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
            seen.add(section); continue
        if not section or "=" not in line: raise ValueError("invalid WireGuard setting")
        key, value = (x.strip() for x in line.split("=", 1)); key = key.lower()
        if key not in allowed[section] or key in values[section]: raise ValueError("unsupported or duplicate WireGuard setting")
        values[section][key] = value
    i, p = values["interface"], values["peer"]
    if seen != {"interface", "peer"}: raise ValueError("one Interface and one Peer section are required")
    for key in ("privatekey", "address"):
        if not i.get(key): raise ValueError(f"missing Interface {key}")
    for key in ("publickey", "endpoint", "allowedips"):
        if not p.get(key): raise ValueError(f"missing Peer {key}")
    for source, key in ((i, "privatekey"), (p, "publickey"), (p, "presharedkey")):
        if key in source:
            try: decoded = base64.b64decode(source[key], validate=True)
            except (binascii.Error, ValueError): raise ValueError("invalid WireGuard key") from None
            if len(decoded) != 32: raise ValueError("invalid WireGuard key")
    endpoint = p["endpoint"]
    if endpoint.startswith("["):
        host, port = endpoint[1:].split("]:", 1)
    else:
        host, port = endpoint.rsplit(":", 1)
    ep = ipaddress.ip_address(host); port_n = int(port)
    if ep.version != 4: raise ValueError("IPv4 Proton WireGuard endpoint required")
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
    # Render a clean wg-quick file from a strict allowlist. Never execute
    # PostUp/PreDown or any other shell-bearing directives from imported files.
    address_parts = [str(v4[0])] + ([str(v6[0])] if v6 else [])
    rendered = ["[Interface]", f"PrivateKey = {i['privatekey']}",
                f"Address = {', '.join(address_parts)}", "Table = off"]
    if i.get("mtu"): rendered.append(f"MTU = {int(i['mtu'])}")
    if i.get("listenport"): rendered.append(f"ListenPort = {int(i['listenport'])}")
    rendered += ["", "[Peer]", f"PublicKey = {p['publickey']}"]
    if p.get("presharedkey"): rendered.append(f"PresharedKey = {p['presharedkey']}")
    rendered += [f"AllowedIPs = {p['allowedips']}", f"Endpoint = {endpoint}"]
    if p.get("persistentkeepalive"): rendered.append(f"PersistentKeepalive = {int(p['persistentkeepalive'])}")
    return {"endpoint_ip": str(ep), "endpoint_port": port_n, "endpoint_family": ep.version,
            "dns": str(dns), "ipv4_address": str(v4[0]), "ipv6_address": str(v6[0]) if v6 else None,
            "wg_config": "\n".join(rendered) + "\n"}

def firewall(info: dict) -> bool:
    manager_ip = ipaddress.IPv4Address(os.environ["AUTOTOK_VPN_MANAGER_IP"])
    # The policy routing exception is installed before the tunnel so only the
    # private manager control/callback relay can bypass wg0.
    run("ip", "-4", "rule", "add", "to", f"{manager_ip}/32", "lookup", "main", "priority", "100")
    ipv6_enabled = True
    try:
        ipv6_enabled = Path("/proc/sys/net/ipv6/conf/all/disable_ipv6").read_text().strip() != "1"
    except Exception:
        ipv6_enabled = True

    tunnel_ipv6 = bool(info.get("ipv6_address"))
    # If IPv6 is disabled in this network namespace or the Proton config has no
    # IPv6 interface address, omit only the interface address; IPv6 egress still
    # has no physical-interface exception and remains default-DROP.
    filtered = info["wg_config"]
    if tunnel_ipv6 and not ipv6_enabled and info.get("ipv6_address"):
        filtered = filtered.replace(f"Address = {info['ipv4_address']}, {info['ipv6_address']}",
                                    f"Address = {info['ipv4_address']}")
    Path("/run/wg0.conf").write_text(filtered, encoding="utf-8")
    os.chmod("/run/wg0.conf", 0o600)
    # Create wg0 without routes or DNS. No browser or network client is running
    # yet; Table=off guarantees this step cannot send application traffic.
    run("wg-quick", "up", "/run/wg0.conf")

    # Install default-deny policy before adding any tunnel/default routes.
    # Table=off prevents wg-quick from inserting its own OUTPUT reject rule,
    # which would conflict with the narrowly scoped manager callback exception.
    for cmd in (("iptables", "-F"), ("iptables", "-P", "INPUT", "DROP"),
                ("iptables", "-P", "OUTPUT", "DROP"), ("iptables", "-P", "FORWARD", "DROP"),
                ("iptables", "-A", "INPUT", "-i", "lo", "-j", "ACCEPT"),
                ("iptables", "-A", "OUTPUT", "-o", "lo", "-j", "ACCEPT"),
                ("iptables", "-A", "INPUT", "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"),
                ("iptables", "-A", "OUTPUT", "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"),
                ("iptables", "-A", "OUTPUT", "-o", "wg0", "-j", "ACCEPT"),
                ("iptables", "-A", "OUTPUT", "-d", info["endpoint_ip"], "-p", "udp", "--dport", str(info["endpoint_port"]), "-j", "ACCEPT"),
                ("iptables", "-A", "OUTPUT", "-d", str(manager_ip), "-p", "tcp", "--dport", "7901", "-j", "ACCEPT"),
                ("iptables", "-A", "INPUT", "-s", f"{manager_ip}/32", "-p", "tcp", "-m", "multiport", "--dports", "6080,7900", "-j", "ACCEPT")):
        run(*cmd)

    if ipv6_enabled:
        # IPv6 has no physical-interface exception. If the tunnel has no IPv6
        # route, the default DROP policy blocks it completely.
        run("ip6tables", "-F")
        for cmd in (("ip6tables", "-P", "INPUT", "DROP"), ("ip6tables", "-P", "OUTPUT", "DROP"),
                    ("ip6tables", "-P", "FORWARD", "DROP"), ("ip6tables", "-A", "INPUT", "-i", "lo", "-j", "ACCEPT"),
                    ("ip6tables", "-A", "OUTPUT", "-o", "lo", "-j", "ACCEPT"),
                    ("ip6tables", "-A", "INPUT", "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"),
                    ("ip6tables", "-A", "OUTPUT", "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"),
                    ("ip6tables", "-A", "OUTPUT", "-o", "wg0", "-j", "ACCEPT")):
            run(*cmd)

    # Table=off leaves routing under our control. Set the WireGuard socket mark
    # so its outer UDP packets use the ordinary bridge route while unmarked
    # browser traffic uses table 51820 (wg0). The manager /32 rule above wins.
    run("wg", "set", "wg0", "fwmark", "51820")
    run("ip", "-4", "route", "add", "default", "dev", "wg0", "table", "51820")
    # Force the Proton DNS resolver through wg0 even if its RFC1918 address
    # overlaps a Docker bridge subnet with a more-specific main-table route.
    run("ip", "-4", "rule", "add", "to", f"{info['dns']}/32", "lookup", "51820", "priority", "90")
    run("ip", "-4", "rule", "add", "table", "main", "suppress_prefixlength", "0", "priority", "32764")
    run("ip", "-4", "rule", "add", "not", "fwmark", "51820", "table", "51820", "priority", "32765")

    ipv6_route_ready = False
    if ipv6_enabled and tunnel_ipv6:
        try:
            run("ip", "-6", "route", "add", "default", "dev", "wg0", "table", "51820")
            run("ip", "-6", "rule", "add", "table", "main", "suppress_prefixlength", "0", "priority", "32764")
            run("ip", "-6", "rule", "add", "not", "fwmark", "51820", "table", "51820", "priority", "32765")
            ipv6_route_ready = True
        except Exception:
            # Keep IPv6 OUTPUT default-DROP; a missing IPv6 tunnel route is safe.
            try: run("ip", "-6", "route", "del", "default", "dev", "wg0", "table", "51820", check=False)
            except Exception: pass
            try: run("ip", "-6", "rule", "del", "table", "main", "suppress_prefixlength", "0", "priority", "32764", check=False)
            except Exception: pass
            try: run("ip", "-6", "rule", "del", "not", "fwmark", "51820", "table", "51820", "priority", "32765", check=False)
            except Exception: pass
    return ipv6_route_ready

def wait_for_dns(host: str = "www.tiktok.com", url: str = "https://www.tiktok.com/robots.txt",
                 budget: float = 15.0, sleep=time.sleep, resolve=socket.getaddrinfo, fetch=None) -> tuple[bool, str]:
    """Wait until the tunnel resolver answers and HTTPS works, before Chromium starts.

    Right after the handshake Proton's resolver can briefly fail, which made the
    browser open on ERR_NAME_NOT_RESOLVED. Retries with backoff for ~budget seconds.
    """
    if fetch is None:
        def fetch(u):
            with urllib.request.urlopen(urllib.request.Request(u, method="HEAD"), timeout=5) as r:
                return r.status
    deadline = time.monotonic() + budget
    delay, last = 0.5, ""
    while True:
        try:
            resolve(host, 443)
            fetch(url)
            return True, ""
        except Exception as exc:
            last = f"{type(exc).__name__}: {str(exc)[:120]}"
        if time.monotonic() + delay > deadline:
            return False, last
        sleep(delay)
        delay = min(delay * 2, 4.0)


def main() -> int:
    info = parse_config(CONFIG.read_text(encoding="utf-8"))
    ipv6_route_ready = firewall(info)
    deadline = time.time() + 90
    handshake = 0
    ipv4 = None
    last_probe_error = None
    # The first packet triggers WireGuard's initial handshake; do not wait for
    # a handshake before sending traffic or a fresh tunnel would time out.
    while time.time() < deadline:
        try:
            with urllib.request.urlopen("https://api.ipify.org", timeout=12) as r:
                candidate = r.read(128).decode().strip()
            ipaddress.IPv4Address(candidate)
            out = run("wg", "show", "wg0", "latest-handshakes")
            vals = [int(x.split()[1]) for x in out.splitlines() if len(x.split()) == 2]
            handshake = max(vals or [0])
            if handshake > 0 and time.time() - handshake < 180:
                ipv4 = candidate
                break
        except Exception as exc:
            last_probe_error = str(exc)
        time.sleep(3)
    if not handshake or not ipv4:
        raise RuntimeError(f"WireGuard handshake/IPv4 verification failed; browser was not started ({last_probe_error or 'timeout'})")
    ipv6 = None; ipv6_mode = "blocked"
    if ipv6_route_ready:
        try:
            with urllib.request.urlopen("https://api64.ipify.org", timeout=10) as r:
                candidate = r.read(128).decode().strip()
            ipaddress.IPv6Address(candidate)
            ipv6, ipv6_mode = candidate, "tunneled"
        except Exception:
            # The only IPv6 route is still wg0; the OUTPUT firewall has no
            # physical-interface exception, so a failed probe cannot leak.
            pass
    dns_ready, dns_error = wait_for_dns()
    if not dns_ready:
        # Not fatal (the kill switch still holds); the reason is recorded for the UI.
        print(f"VPN worker DNS not ready after 15s: {dns_error}", file=sys.stderr)
    state = {"status": "connected", "ipv4": ipv4, "ipv6": ipv6, "dns_ready": dns_ready,
             "ipv6_mode": ipv6_mode, "endpoint": f"{info['endpoint_ip']}:{info['endpoint_port']}",
             "dns": info["dns"], "handshake_epoch": handshake,
             "kill_switch": "active", "namespace_isolation": "container-network-namespace"}
    STATE.write_text(json.dumps(state), encoding="utf-8"); os.chmod(STATE, 0o644)
    return 0

if __name__ == "__main__":
    try: raise SystemExit(main())
    except Exception as exc:
        # Never print config contents or keys. Fail before Chromium starts.
        print(f"VPN worker startup failed: {exc}", file=sys.stderr)
        raise SystemExit(70)
