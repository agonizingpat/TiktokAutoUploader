# Built by docker compose (see docker-compose.yml). `base` is the image built
# from web/base.Dockerfile. Without compose (from the repository root):
#   docker build -t tiktok-base -f web/base.Dockerfile .
#   docker build --build-context base=docker-image://tiktok-base -f web/api/Dockerfile -t tiktok-api .
FROM base

WORKDIR /app

COPY autotok /app/autotok

COPY web/api /app/api

# Headless Proton WireGuard config generator used by vpn_pool auto-provisioning.
COPY tools/protonvpn-wg-confgen /usr/local/bin/protonvpn-wg-confgen
RUN chmod 755 /usr/local/bin/protonvpn-wg-confgen

EXPOSE 8000

# Reload disabled in prod; enable via --reload when developing.
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
