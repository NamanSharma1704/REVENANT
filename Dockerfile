# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATABASE_PATH=/data/gamebot.sqlite3 \
    GAMEBOT_RUN_AS=bot

WORKDIR /app

# FFmpeg streams music audio to Discord; curl fetches the WARP tools below; libfribidi lets
# Pillow shape Hindi (Devanagari) text on the Now Playing banner.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates libfribidi0 \
    && rm -rf /var/lib/apt/lists/*

# Cloudflare WARP tools for YouTube traffic (see gamebot/music/warp.py): wgcf registers an
# anonymous device, wireproxy runs the tunnel as a local proxy. Pinned releases, and the
# build stops if a download doesn't match its published SHA-256 checksum.
ARG WGCF_VERSION=2.3.1
ARG WGCF_SHA256=4fb7a136aa470ece11d17949c7db07b040ec9c604742dc8680bcf1889f85d0c8
ARG WIREPROXY_VERSION=1.1.3
ARG WIREPROXY_SHA256=e88c1d090740373fc606c1bafd81d9a5eadc642cce5667616e20e9d7a444f51c
RUN curl -fsSL -o /usr/local/bin/wgcf \
        "https://github.com/ViRb3/wgcf/releases/download/v${WGCF_VERSION}/wgcf_${WGCF_VERSION}_linux_amd64" \
    && echo "${WGCF_SHA256}  /usr/local/bin/wgcf" | sha256sum -c - \
    && curl -fsSL -o /tmp/wireproxy.tar.gz \
        "https://github.com/windtf/wireproxy/releases/download/v${WIREPROXY_VERSION}/wireproxy_linux_amd64.tar.gz" \
    && echo "${WIREPROXY_SHA256}  /tmp/wireproxy.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/wireproxy.tar.gz -C /usr/local/bin wireproxy \
    && rm /tmp/wireproxy.tar.gz \
    && chmod 755 /usr/local/bin/wgcf /usr/local/bin/wireproxy

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY gamebot ./gamebot

# The container starts as root only so it can take ownership of the mounted
# /data volume (Compose bind mounts and Render disks may be root-owned). The
# bot then permanently switches to this unprivileged user before running
# (see gamebot/container.py).
RUN useradd --create-home --uid 10001 bot && mkdir -p /data && chown bot:bot /data
VOLUME ["/data"]
# Only used when PORT is set (e.g. Render web services, where PORT defaults to 10000).
EXPOSE 10000

HEALTHCHECK --interval=2m --timeout=10s --start-period=2m --retries=3 \
    CMD ["python", "-m", "gamebot", "--healthcheck"]

CMD ["python", "-m", "gamebot"]
