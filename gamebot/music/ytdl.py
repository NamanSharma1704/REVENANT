"""yt-dlp wrapper.

yt-dlp is synchronous and CPU heavy, so every call runs in a worker thread and
never blocks Discord. YouTube needs a JavaScript runtime to solve its
challenges; yt-dlp supports Deno 2.3+ (installed from PyPI, see requirements)
or Node 22+.

Requests to YouTube go through the WARP tunnel when it runs (see warp.py);
every other site is reached directly.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yt_dlp

from gamebot.http import SourceError
from gamebot.music.warp import tunnel_expected, youtube_proxy
from gamebot.music.worker import WorkerError, get_worker

log = logging.getLogger(__name__)

# Set inside a task (e.g. preparing the next song) whose yt-dlp calls should use the rationed helper
# process from worker.py instead of running in the bot. Each asyncio task has its own value.
BACKGROUND: contextvars.ContextVar[bool] = contextvars.ContextVar("ytdl_background", default=False)

# Opus can be passed through to Discord without re-encoding, which matters on tiny CPUs.
AUDIO_FORMAT = "bestaudio[acodec=opus]/bestaudio/best"
# Solved YouTube challenges are cached here, so only the first song after a restart pays for the JS work.
CACHE_DIR = os.environ.get("YTDL_CACHE_DIR") or str(Path(tempfile.gettempdir()) / "revenant-ytdl")
# A tiny cloud CPU should not run many extractions at once while audio is being sent.
MAX_PARALLEL = 2
# How long a request may go without receiving anything. YouTube (through the tunnel) answers within a
# second or two, so one that stays silent this long has stalled. It fails fast and without yt-dlp's own
# retry: audio.py tries once more itself, after checking that the tunnel still carries traffic. With
# 15 s and yt-dlp's retry, one stall used to hold a song on "Starting..." for 30 s per request.
YOUTUBE_SOCKET_TIMEOUT = 8
SOCKET_TIMEOUT = 15
_slots: asyncio.Semaphore | None = None
# yt-dlp runs since start, by where they ran: "bot" (a thread in the bot, competing with the audio thread
# for the CPU and Python's lock) or "helper" (the rationed process). Each song in /healthz counts the bot's
# runs while it played: /play lookups made during a song land there.
RUNS = {"bot": 0, "helper": 0}


AUTO = "auto"  # proxy argument: the WARP tunnel for YouTube, direct for everything else


def is_youtube(url: str) -> bool:
    host = urlsplit(url).netloc.lower().split(":")[0]
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def is_youtube_request(url: str) -> bool:
    return url.startswith(("ytsearch", "ytmsearch")) or is_youtube(url)


class BotCheckError(SourceError):
    """YouTube asked to "confirm you're not a bot" (common from cloud server addresses)."""


class TunnelNotReady(BotCheckError):
    """The WARP tunnel is (re)starting and didn't come up in time. Like a bot check it stops the player
    (every song would fail the same way), but YouTube itself refused nothing: no pause, no exit switch."""


TUNNEL_NOT_READY = "The YouTube tunnel is restarting. Try `/play` again in a minute."


async def youtube_proxy_or_stop() -> str | None:
    """The proxy for a YouTube request; raises TunnelNotReady instead of going direct while it is down."""
    proxy = await youtube_proxy()
    if proxy is None and tunnel_expected():
        raise TunnelNotReady(TUNNEL_NOT_READY)
    return proxy


class StalledError(SourceError):
    """The request stalled or its connection dropped: the network, not the video."""


# How yt-dlp words a stall, a dropped connection or a server error.
_STALL_WORDS = ("timed out", "timeout", "connection reset", "connection aborted", "connection refused",
                "remote end closed", "remotedisconnected", "broken pipe", "unable to connect to proxy",
                "tunnel connection failed", "temporary failure in name resolution",
                "http error 500", "http error 502", "http error 503", "http error 504")


def is_stall(text: str) -> bool:
    text = text.lower()
    return any(word in text for word in _STALL_WORDS)


def deno_path() -> str | None:
    found = shutil.which("deno")
    if found:
        return found
    candidate = Path(sys.executable).parent / ("deno.exe" if sys.platform == "win32" else "deno")
    return str(candidate) if candidate.exists() else None


def _options(
    *, flat: bool, limit: int | None, audio: bool, clients: tuple[str, ...] | None = None, proxy: str | None = None,
    youtube: bool = False,
) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noprogress": True,
        "socket_timeout": YOUTUBE_SOCKET_TIMEOUT if youtube else SOCKET_TIMEOUT,
        "retries": 2,
        "extractor_retries": 0 if youtube else 1,
        "cachedir": CACHE_DIR,
    }
    deno = deno_path()
    if deno:
        opts["js_runtimes"] = {"deno": {"path": deno}}
    if flat:
        opts["extract_flat"] = "in_playlist"
    if limit:
        opts["playlistend"] = limit
    if audio:
        opts["format"] = AUDIO_FORMAT
        opts["noplaylist"] = True
    if clients:
        # Which YouTube apps yt-dlp poses as (default: its own choice).
        opts["extractor_args"] = {"youtube": {"player_client": list(clients)}}
    if proxy:
        opts["proxy"] = proxy
    return opts


def _extract(url: str, opts: dict[str, Any]) -> dict[str, Any]:
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        return ydl.sanitize_info(info) if info else {}


def _clean(message: str) -> str:
    message = message.replace("ERROR: ", "").strip()
    return message.split("\n", 1)[0][:300]


def is_bot_check(text: str) -> bool:
    """YouTube refusing this server: the "not a bot" wall, or its temporary rate limit."""
    text = text.lower()
    return ("confirm you" in text and "bot" in text) or "rate-limited by youtube" in text


async def ytdl_extract(
    url: str,
    *,
    flat: bool = False,
    limit: int | None = None,
    audio: bool = False,
    clients: tuple[str, ...] | None = None,
    proxy: str | None = AUTO,
) -> dict[str, Any]:
    """Run yt-dlp off the event loop. Raises SourceError (BotCheckError for YouTube's bot wall)."""
    global _slots
    if _slots is None:
        _slots = asyncio.Semaphore(MAX_PARALLEL)
    youtube = is_youtube_request(url)
    if proxy == AUTO:
        proxy = await youtube_proxy_or_stop() if youtube else None
    opts = _options(flat=flat, limit=limit, audio=audio, clients=clients, proxy=proxy, youtube=youtube)
    helper = get_worker() if BACKGROUND.get() else None
    try:
        if helper is not None:
            # Background work (the next song) runs in the rationed helper so playing audio isn't starved.
            RUNS["helper"] += 1
            return await helper.extract(url, opts)
        async with _slots:
            RUNS["bot"] += 1
            return await asyncio.to_thread(_extract, url, opts)
    except (WorkerError, yt_dlp.utils.DownloadError) as exc:
        text = str(exc)  # checked whole: _clean() keeps only the first 300 characters
        if is_bot_check(text):
            raise BotCheckError(_clean(text)) from exc
        if is_stall(text):
            raise StalledError(_clean(text)) from exc
        raise SourceError(_clean(text)) from exc
    except Exception as exc:  # yt-dlp raises many internal types; never let one escape raw
        raise SourceError(f"{type(exc).__name__}: {_clean(str(exc))}") from exc
