"""Root-only tunnel watchdog. Chromium/control server run as an unprivileged UID.

The firewall is installed before this starts and remains in the worker network
namespace if the WireGuard peer becomes unreachable. On a failed probe, the
watchdog marks the worker failed and asks noVNC to close the browser profile.
"""
from __future__ import annotations
import json, os, subprocess, time, urllib.request, ipaddress
from pathlib import Path

STATE = Path("/run/autotok/vpn-status.json")
USERNAME = os.environ.get("AUTOTOK_WORKER_USERNAME", "")

def read_state():
    return json.loads(STATE.read_text(encoding="utf-8"))

def write_state(state):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, STATE)

def probe(url):
    with urllib.request.urlopen(url, timeout=15) as response:
        return response.read(128).decode().strip()

def fail(state, reason):
    state["status"] = "failed"
    state["error"] = reason
    state["kill_switch"] = "active"
    state["last_checked_epoch"] = int(time.time())
    if USERNAME:
        try:
            request = urllib.request.Request(
                f"http://127.0.0.1:7900/browser/profile/{USERNAME}", method="DELETE"
            )
            urllib.request.urlopen(request, timeout=5).read()
            # DELETE is asynchronous; wait for the persistent browser thread to
            # finish its final cookie callback before the manager removes worker.
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen("http://127.0.0.1:7900/browser/profiles", timeout=3) as response:
                        profiles = json.loads(response.read().decode()).get("profiles", [])
                    profile = next((p for p in profiles if p.get("username") == USERNAME), None)
                    if profile is None or profile.get("status") in ("closed", "failed"):
                        break
                except Exception:
                    break
                time.sleep(0.5)
        except Exception:
            pass
    # Publish failed only after the browser-close/cookie-sync callback has had
    # a chance to complete; the firewall is already fail-closed during this.
    write_state(state)

def main():
    # Let the control server start before the first watchdog request.
    time.sleep(45)
    probe_failures = 0
    while True:
        try:
            state = read_state()
            if state.get("status") == "failed":
                time.sleep(30)
                continue
            latest = subprocess.run(["wg", "show", "wg0", "latest-handshakes"],
                                    check=True, text=True, capture_output=True).stdout
            values = [int(line.split()[1]) for line in latest.splitlines() if len(line.split()) == 2]
            handshake = max(values or [0])
            if not handshake or time.time() - handshake > 180:
                # Trigger a fresh packet before declaring the peer dead.
                try: probe("https://api.ipify.org")
                except Exception: pass
                latest = subprocess.run(["wg", "show", "wg0", "latest-handshakes"],
                                        check=True, text=True, capture_output=True).stdout
                values = [int(line.split()[1]) for line in latest.splitlines() if len(line.split()) == 2]
                handshake = max(values or [0])
                if not handshake or time.time() - handshake > 180:
                    fail(state, "WireGuard peer health check failed; browser stopped and egress remains blocked")
                    time.sleep(30); continue
            try:
                current_ip = probe("https://api.ipify.org")
                ipaddress.IPv4Address(current_ip)
            except Exception as exc:
                probe_failures += 1
                state["last_checked_epoch"] = int(time.time())
                state["last_probe_error"] = f"{type(exc).__name__}: {exc}"[:200]
                write_state(state)
                if probe_failures >= 3:
                    fail(state, f"VPN egress probe failed {probe_failures} consecutive times ({type(exc).__name__}); browser stopped and egress remains blocked")
                    time.sleep(30)
                time.sleep(60); continue
            probe_failures = 0
            state.pop("last_probe_error", None)
            if current_ip != state.get("ipv4"):
                fail(state, "VPN exit IPv4 changed unexpectedly; browser stopped to prevent account IP rotation")
                time.sleep(30); continue
            state["last_checked_epoch"] = int(time.time())
            state["handshake_epoch"] = handshake
            # IPv6 is either verified through wg0 or remains blocked by the
            # IPv6 OUTPUT default-DROP policy; a failed IPv6 probe is not a leak.
            if state.get("ipv6_mode") == "tunneled":
                try:
                    v6 = probe("https://api64.ipify.org")
                    ipaddress.IPv6Address(v6)
                    if v6 != state.get("ipv6"):
                        state["ipv6"] = v6
                except Exception:
                    state["ipv6"] = None
                    state["ipv6_mode"] = "blocked"
            write_state(state)
        except Exception as exc:
            try: fail(read_state(), f"VPN watchdog check failed ({type(exc).__name__}); egress remains blocked")
            except Exception: pass
        time.sleep(60)

if __name__ == "__main__":
    main()
