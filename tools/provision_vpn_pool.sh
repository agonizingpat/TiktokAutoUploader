#!/usr/bin/env bash
# Provision Proton WireGuard configs into the AutoTok VPN pool.
#
# Each generated config becomes one entry in data/autotok/vpn_configs and is
# auto-assigned to the next profile created (see api/services/vpn_pool.py).
#
# Credentials: create ~/.config/autotok-agent/proton.env (mode 600):
#   PROTON_USERNAME=you@example.com
#   PROTON_PASSWORD=your-proton-password
# The password is only needed until protonvpn-wg-confgen caches its session;
# afterwards the file can be emptied or removed.
#
# Usage:
#   tools/provision_vpn_pool.sh [COUNT] [MODE]
#     COUNT  how many configs to create (default 10)
#     MODE   session (default, --no-save, 7-day certs, not listed on account)
#            persistent (365-day certs, counts against Proton device slots)
#
# Env overrides:
#   AUTOTOK_VPN_COUNTRIES  comma-separated exit countries (default US)
#   AUTOTOK_VPN_FREE_ONLY  set to 1 for a free Proton plan (free-tier servers only)
#   AUTOTOK_API            API base for imports (default http://127.0.0.1:8001)
#   CONFGEN                path to protonvpn-wg-confgen binary
set -euo pipefail

COUNT="${1:-10}"
MODE="${2:-session}"
COUNTRIES="${AUTOTOK_VPN_COUNTRIES:-US}"
API="${AUTOTOK_API:-http://127.0.0.1:8001}"
CONFGEN="${CONFGEN:-$HOME/.local/bin/protonvpn-wg-confgen}"
CREDS="$HOME/.config/autotok-agent/proton.env"
WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

[ -x "$CONFGEN" ] || { echo "protonvpn-wg-confgen not found at $CONFGEN" >&2; exit 1; }

PROTON_USERNAME="${PROTON_USERNAME:-}"
PROTON_PASSWORD="${PROTON_PASSWORD:-}"
if [ -f "$CREDS" ]; then
  # shellcheck disable=SC1090
  . "$CREDS"
fi
if [ -z "${PROTON_USERNAME:-}" ]; then
  echo "Set PROTON_USERNAME/PROTON_PASSWORD in $CREDS or the environment." >&2
  exit 1
fi

IFS=',' read -ra CC_LIST <<< "$COUNTRIES"
EXTRA_ARGS=(--ipv6)  # worker leak protection requires full-tunnel v4+v6 AllowedIPs
if [ "$MODE" = "persistent" ]; then
  EXTRA_ARGS+=(--duration 365d)
else
  EXTRA_ARGS+=(--no-save)
fi
if [ "${AUTOTOK_VPN_FREE_ONLY:-0}" = "1" ]; then
  EXTRA_ARGS+=(--free-only)
fi

ok=0; failed=0
for i in $(seq 1 "$COUNT"); do
  cc="${CC_LIST[$(( (i - 1) % ${#CC_LIST[@]} ))]}"
  out="$WORKDIR/pool-$i.conf"
  echo "=== [$i/$COUNT] generating config via $cc ($MODE) ==="
  set +e
  if [ -n "${PROTON_PASSWORD:-}" ]; then
    printf '%s' "$PROTON_PASSWORD" | "$CONFGEN" --username "$PROTON_USERNAME" --password-stdin \
      --countries "$cc" --output "$out" --device-name "autotok-pool-$i" "${EXTRA_ARGS[@]}"
  else
    "$CONFGEN" --username "$PROTON_USERNAME" \
      --countries "$cc" --output "$out" --device-name "autotok-pool-$i" "${EXTRA_ARGS[@]}"
  fi
  rc=$?
  set -e
  if [ $rc -ne 0 ] || [ ! -s "$out" ]; then
    echo "  generation failed (rc=$rc)" >&2
    failed=$((failed + 1))
    # Proton rate-limits certificate creation; back off before retrying later.
    sleep 30
    continue
  fi
  # Sanity check the shape our API validator requires before importing.
  if ! grep -q '^AllowedIPs = 0.0.0.0/0, ::/0' "$out" || ! grep -q '^Address = 10\.' "$out"; then
    echo "  generated config has an unexpected format; not importing" >&2
    failed=$((failed + 1))
    continue
  fi
  resp=$(curl -fsS --max-time 20 -X POST "$API/api/vpn/configs" \
    -H "X-Requested-With: autotok" \
    -F "file=@$out;filename=proton-$MODE-$i.conf" || true)
  if [ -z "$resp" ]; then
    echo "  import failed" >&2
    failed=$((failed + 1))
  else
    echo "  imported: $resp"
    ok=$((ok + 1))
  fi
  # Be polite to Proton's certificate rate limit.
  sleep 5
done

echo "Done: $ok imported, $failed failed."
echo "New profiles now auto-receive a free config (api/services/vpn_pool.py)."
