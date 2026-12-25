# Per-account browser worker. The WireGuard interface and firewall live in
# this container's own network namespace; no host network namespace is shared.
FROM base
ENV DEBIAN_FRONTEND=noninteractive DISPLAY=:99 SCREEN_GEOMETRY=1920x1080x24 HOME=/tmp/home AUTOTOK_WORKER_UID=10001 AUTOTOK_WORKER_GID=10001
RUN apt-get update && apt-get install -y --no-install-recommends \
      xvfb x11vnc fluxbox novnc websockify wireguard-tools iproute2 iptables util-linux \
      ca-certificates curl iputils-ping \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY web/novnc/__init__.py /app/novnc/__init__.py
COPY web/novnc/control_server.py /app/novnc/control_server.py
COPY web/novnc/entrypoint.sh /app/novnc/entrypoint.sh
COPY web/vpn_worker/bootstrap.py /app/vpn_worker/bootstrap.py
COPY web/vpn_worker/watchdog.py /app/vpn_worker/watchdog.py
COPY web/vpn_worker/entrypoint.sh /app/vpn_worker/entrypoint.sh
RUN mkdir -p /run/autotok /data/autotok/accounts /data/autotok/browser_profiles /vpn /tmp/home && \
    ln -sf /usr/share/novnc/vnc.html /usr/share/novnc/index.html && \
    chmod 0755 /app/novnc/entrypoint.sh /app/vpn_worker/entrypoint.sh
EXPOSE 6080 7900
ENTRYPOINT ["/app/vpn_worker/entrypoint.sh"]
