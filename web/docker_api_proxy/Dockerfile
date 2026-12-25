FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN pip install --no-cache-dir fastapi==0.115.6 uvicorn[standard]==0.34.0 httpx==0.28.1
COPY web/docker_api_proxy /app/docker_api_proxy
EXPOSE 2375
CMD ["uvicorn", "docker_api_proxy.app:app", "--host", "0.0.0.0", "--port", "2375", "--workers", "1"]
