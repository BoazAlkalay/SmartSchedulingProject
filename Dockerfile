# SmartScheduler on Fly.io. See cloud/start.py for what runs inside.

# 1. Build the web app
FROM node:22-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# 2. The server itself
FROM python:3.13-slim
# tzdata: config.py refuses to start without the Eastern time zone
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY --from=docker.io/tailscale/tailscale:stable /usr/local/bin/tailscaled /usr/local/bin/tailscale /usr/local/bin/

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
COPY cloud/ ./cloud/
COPY --from=web /web/dist ./web/dist

ENV PYTHONUNBUFFERED=1
CMD ["python", "/app/cloud/start.py"]
