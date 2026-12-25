FROM python:3.11-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY web/vpn_manager/requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt
COPY web/vpn_manager /app/vpn_manager
EXPOSE 7901
CMD ["uvicorn", "vpn_manager.app:app", "--host", "0.0.0.0", "--port", "7901"]
