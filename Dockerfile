# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATABASE_PATH=/data/gamebot.sqlite3

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY gamebot ./gamebot

# Run as an unprivileged user; /data holds the SQLite database and heartbeat.
RUN useradd --create-home --uid 10001 bot \
    && mkdir -p /data \
    && chown bot:bot /data
USER bot
VOLUME ["/data"]

HEALTHCHECK --interval=2m --timeout=10s --start-period=2m --retries=3 \
    CMD ["python", "-m", "gamebot", "--healthcheck"]

CMD ["python", "-m", "gamebot"]
