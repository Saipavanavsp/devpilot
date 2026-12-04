# The DevPilot server and worker. Agents' commands never run in this image; they run in sandbox
# containers that the worker starts through the Docker API.
FROM node:24-slim AS frontend
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim AS app
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY devpilot/ devpilot/
COPY --from=frontend /build/devpilot/web/static/app devpilot/web/static/app
RUN pip install --no-cache-dir . \
    && useradd --create-home --uid 10001 devpilot \
    && mkdir -p /data && chown devpilot /data
USER devpilot
WORKDIR /data
ENV PYTHONUNBUFFERED=1 DEVPILOT_LOG_JSON=true
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/ready', timeout=4)"]
ENTRYPOINT ["devpilot"]
CMD ["web", "--host", "0.0.0.0", "--no-worker"]
