# SmartScheduler on Fly.io. See cloud/start.py for what runs inside.

# 1. Build the web app
FROM node:22-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# 2. Obsidian's own Sync tool, so the vault also stays up to date in Obsidian
FROM node:22-slim AS obsidian
WORKDIR /opt/obsidian
RUN npm init -y > /dev/null && npm install --omit=dev obsidian-headless@0.0.14

# 3. The server itself
FROM python:3.13-slim
# tzdata: config.py refuses to start without the Eastern time zone
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata libstdc++6 git openssh-client \
    && rm -rf /var/lib/apt/lists/*
COPY --from=docker.io/tailscale/tailscale:stable /usr/local/bin/tailscaled /usr/local/bin/tailscale /usr/local/bin/
COPY --from=obsidian /usr/local/bin/node /usr/local/bin/node
COPY --from=obsidian /opt/obsidian /opt/obsidian
# Stop the build here if the tool can't run, not later on the server
RUN node /opt/obsidian/node_modules/obsidian-headless/cli.js --version

# The widget's connector: its own user and its own packages (see connector.py)
RUN useradd --system --no-create-home --shell /usr/sbin/nologin connector
COPY cloud/connector-requirements.txt /opt/connector-requirements.txt
RUN python -m venv /opt/connector \
    && /opt/connector/bin/pip install --no-cache-dir -r /opt/connector-requirements.txt

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
COPY cloud/ ./cloud/
COPY --from=web /web/dist ./web/dist

ENV PYTHONUNBUFFERED=1
CMD ["python", "/app/cloud/start.py"]
