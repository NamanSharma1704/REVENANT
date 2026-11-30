# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATABASE_PATH=/data/gamebot.sqlite3 \
    GAMEBOT_RUN_AS=bot

WORKDIR /app

# FFmpeg streams music audio to Discord.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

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
