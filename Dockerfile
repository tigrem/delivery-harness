# syntax=docker/dockerfile:1
# Build for the sandbox architecture:
#   docker build --platform linux/amd64 -t delivery-harness .
# Run (the sandbox sets PORT; HARNESS_HOST is 0.0.0.0 so the port is reachable):
#   docker run --rm -p 8765:8765 -e PORT=8765 delivery-harness
FROM --platform=linux/amd64 python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HARNESS_HOST=0.0.0.0 \
    HARNESS_PORT=8765

WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY halden_harness ./halden_harness

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /app/data /app/artifacts \
    && chown -R app:app /app/data /app/artifacts

USER app

EXPOSE 8765

# GET /health returns 200 {"ok": true, contract_version: "1", ...}.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', os.environ.get('HARNESS_PORT', '8765')) + '/health', timeout=3).read(1)"]

# Serves the Factory front door over HTTP on $PORT (TLS is terminated by the platform).
ENTRYPOINT ["python", "-m", "halden_harness", "--transport", "https"]
