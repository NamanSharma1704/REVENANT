"""Find playable audio for a track and describe how FFmpeg should stream it.

Audio only ever comes from YouTube, or from the link the user pasted (a
SoundCloud link plays from SoundCloud). Nothing is swapped in from other
services. Spotify, Apple Music, Deezer and Tidal songs carry no audio of their
own, so the same recording is looked up on YouTube: first in YouTube Music's
song catalogue (official recordings), then in a normal search, comparing
title words and length so live, cover, remix or slowed versions are only
picked when the original title asks for them.

YouTube requests and audio go through the WARP tunnel when it runs (see
warp.py). Before a song plays, its audio link is tried once: YouTube
sometimes hands out links that refuse playback for one app type, so other
YouTube apps (iOS, TV, mobile web) are tried in turn. If YouTube refuses the
server outright, it is left alone for a few minutes and the player says so.

A request that stalls or drops (a network hiccup, not a refusal) is asked once
more after checking the tunnel, which is restarted if traffic no longer gets
through it. A second stall ends the lookup with a clear message: every other
app or search would wait just as long.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import re
import shlex
import shutil
import time
import unicodedata
from typing import Any
from urllib.parse import quote_plus

import aiohttp

from gamebot.http import SourceError
from gamebot.music.diag import note
from gamebot.music.models import Stream, Track
from gamebot.music.warp import FAMILIES, current_exit, recheck_tunnel, switch_exit, tunnel_expected, youtube_proxy
from gamebot.music.ytdl import (
    TUNNEL_NOT_READY,
    BotCheckError,
    StalledError,
    TunnelNotReady,
    is_stall,
    is_youtube,
    ytdl_extract,
)

log = logging.getLogger(__name__)

__all__ = ["find_stream", "ffmpeg_options", "ffmpeg_path", "is_youtube", "wait_until_ready", "check_playback",
           "youtube_lookup", "NoAnswer"]

# YouTube apps yt-dlp poses as, tried in order until one gives a link YouTube lets us play.
# visionos first: it gives the best Opus stream (format 251, passed to Discord untouched) without
# YouTube's JavaScript challenge, so it is also the cheapest. None means yt-dlp's default apps
# (tv_samsung + visionos, Opus too). The rest only offer AAC, which has to be re-encoded to Opus.
# Checked on 30 Nov 2026 (yt-dlp 2026.11.23): each gives audio FFmpeg can play. ios_producer has
# audio-only streams; tv_simply and mweb give 360p video whose sound is used. "tv" failed outright,
# android_vr links were refused (403) and web_embedded/web_safari only offered heavy 1080p streams.
APP_ORDER: tuple[tuple[str, ...] | None, ...] = (("visionos",), None, ("ios_producer",), ("tv_simply",), ("mweb",))
# FFmpeg reads the song at most this much faster than real time, after a head start. Without a limit
# it decodes (and when needed re-encodes) several seconds at once when a song starts, which on
# Render's 0.15 CPU froze the audio for about 0.7 s every time. Spread out, the same work fits.
# The output must then be handed over in 20 ms Ogg pages (OGG_PAGE_MICROSECONDS), not FFmpeg's
# default 1 s pages: with 1 s pages and a 1.2x / 1 s pacing the next page was often not ready in
# time (measured with a 20 ms reader: 108 late packets in 12 s, worst 805 ms; with 20 ms pages: none).
READ_RATE = 1.5
READ_HEAD_START_SECONDS = 3
OGG_PAGE_MICROSECONDS = 20_000
# The pipe from FFmpeg to discord.py is the audio's only buffer. Linux gives it 64 KiB, 3 to 4 s of
# YouTube Opus, and FFmpeg's pacing keeps it about full, so a network hiccup longer than that was heard.
# 256 KiB holds 13 to 16 s. (A bigger head start couldn't help: it would only overflow the small pipe.)
PIPE_BYTES = 256 * 1024
# libopus effort (0 to 10, FFmpeg's default 10) for songs that must be re-encoded from AAC: 5 takes
# noticeably less CPU for a difference that is hard to hear at 128 kbps. Opus songs are copied untouched.
REENCODE_EFFORT = 5
# Audio held in the pipe before a song starts playing. FFmpeg prepares its head start (3 s) in a burst,
# and while the audio thread was already sending, that burst cost each song's first 2 s a few 60 to 100 ms
# gaps (7 on a re-encoded song on 5 Dec). Waiting for 2 s of it lets the burst finish before the first
# packet; the song starts about a second later and smoothly. Sized for 128 kbps (16 KB/s), the lowest.
PREROLL_SECONDS = 2.0
PREROLL_BYTES_PER_SECOND = 16_000
PREROLL_MAX_SECONDS = 4.0
# When YouTube refuses the server outright, leave it alone for a while instead of deepening the block.
YOUTUBE_COOLDOWN_SECONDS = 5 * 60
# A YouTube Music result this much longer or shorter than the original is probably another version.
LENGTH_TOLERANCE_SECONDS = 20

# Versions that are usually not what someone asking for a song wants.
UNWANTED = ("live", "cover", "remix", "karaoke", "8d", "slowed", "reverb", "sped up", "nightcore",
            "instrumental", "reaction", "1 hour", "10 hours", "loop", "lofi", "mashup", "tutorial")
PREVIEW_SECONDS = 31


@dataclasses.dataclass
class YouTubeAccess:
    """How YouTube is treating this server (shown in /healthz)."""

    blocked_until: float = 0.0  # time.monotonic()
    served_by: dict[str, int] = dataclasses.field(default_factory=dict)  # app type -> songs it served
    re_encoded: int = 0  # songs that came as AAC and had to be re-encoded to Opus
    blocks: int = 0  # times YouTube refused the server outright
    last_error: str | None = None

    @property
    def rescued(self) -> int:
        """Songs served by an AAC-only app because the Opus apps were refused."""
        return sum(n for app, n in self.served_by.items() if app not in ("visionos", "default"))

    @property
    def blocked(self) -> bool:
        return time.monotonic() < self.blocked_until

    def block(self, error: Exception) -> None:
        self.blocked_until = time.monotonic() + YOUTUBE_COOLDOWN_SECONDS
        self.blocks += 1
        self.last_error = str(error)[:300]
        log.warning("YouTube refused this server; leaving it alone for %d minutes", YOUTUBE_COOLDOWN_SECONDS // 60)

    def health(self) -> dict[str, Any]:
        return {
            "paused_for_seconds": max(0, round(self.blocked_until - time.monotonic())),
            "served_by": dict(self.served_by),
            "re_encoded": self.re_encoded,
            "times_refused": self.blocks,
        }


YOUTUBE = YouTubeAccess()
REFUSED = "YouTube is refusing this server right now"


def ffmpeg_path() -> str:
    """FFMPEG_PATH, then ffmpeg on PATH (the Docker image), then the imageio-ffmpeg dev binary."""
    configured = os.environ.get("FFMPEG_PATH")
    if configured:
        return configured
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # development convenience only

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:  # not installed
        raise SourceError("ffmpeg is not installed, so audio cannot be played") from exc


def words(text: str | None) -> str:
    """Lowercase words of any script (Hindi, Japanese, ...), punctuation removed."""
    text = unicodedata.normalize("NFKC", text or "").casefold().replace("&", " and ")
    # Keep letters, combining marks (Devanagari vowel signs) and digits; everything else separates words.
    return " ".join("".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in text).split())


def _has_unwanted(title: str, original: str) -> bool:
    return any(f" {w} " in f" {title} " and f" {w} " not in f" {original} " for w in UNWANTED)


# Where a song's main title ends: 'Kesariya (From "Brahmastra")', "Get Lucky (feat. ...)", "Song - Remastered".
_EXTRA = re.compile(r"\s[(\[]|\s-\s|\sfeat\.?\s|\sft\.?\s|\swith\s", re.IGNORECASE)
# Uploads that are the studio recording itself: "Official Audio" and YouTube's auto-made "Artist - Topic" channels.
STUDIO_BONUS = 2.0


def score_candidate(track: Track, entry: dict[str, Any]) -> float:
    """How likely a search result is the same recording as ``track`` (higher is better).

    Title words are counted against the song's main title, so an upload that names the film or the
    featured artists differently isn't marked down; the rest of the title adds a little, which still
    prefers the live upload when "Numb (Live)" is asked for. Matters most when the song's length is
    unknown (Tidal links), where the title decides.
    """
    title = words(entry.get("title"))
    title_words = set(title.split())
    uploader = words(entry.get("uploader") or entry.get("channel"))
    want = words(track.title)
    main = set(words(_EXTRA.split(track.title, maxsplit=1)[0]).split()) or set(want.split())
    extra = set(want.split()) - main
    score = 3.0 * len(main & title_words) / len(main) if main else 0.0
    if extra:
        score += len(extra & title_words) / len(extra)
    if track.artist:
        artist_words = set(words(track.artist.split(",")[0]).split())
        if artist_words and artist_words <= set((title + " " + uploader).split()):
            score += 2
    duration = entry.get("duration")
    if track.duration and duration:
        diff = abs(float(duration) - track.duration)
        score += 4 if diff <= 3 else 2 if diff <= 10 else -3 if diff > 30 else 0
    for word in UNWANTED:  # against the full title: a "Numb (Live)" request wants the live upload
        if f" {word} " in f" {title} " and f" {word} " not in f" {want} ":
            score -= 3
    if "official audio" in title or uploader.endswith(" topic"):
        score += STUDIO_BONUS
    return score


def title_matches(track: Track, title: str | None) -> bool:
    """A YouTube Music song title names the same song ("Kesariya" matches 'Kesariya (From "Brahmastra")')."""
    main = set(words(_EXTRA.split(track.title, maxsplit=1)[0]).split())
    got = words(title)
    if not main or not got:
        return False
    overlap = len(main & set(got.split())) / len(main)
    return overlap >= 0.75 and not _has_unwanted(got, words(track.title))


def stream_from_info(info: dict[str, Any], via: str) -> Stream:
    url = info.get("url")
    if not url:
        audio = [f for f in info.get("requested_formats") or [] if f.get("acodec") not in (None, "none")]
        url = audio[0]["url"] if audio else None
    if not url:
        raise SourceError("No audio stream was found")
    acodec = (info.get("acodec") or "").lower()
    ext = (info.get("ext") or "").lower()
    return Stream(
        url=url,
        headers=dict(info.get("http_headers") or {}),
        is_opus=acodec == "opus" and ext in ("webm", "opus", "ogg"),
        via=via,
        page_url=info.get("webpage_url"),
        title=info.get("title"),
        duration=float(info["duration"]) if info.get("duration") else None,
        artwork=info.get("thumbnail"),
        available_at=float(info["available_at"]) if info.get("available_at") else None,
    )


async def wait_until_ready(stream: Stream) -> None:
    """Sleep until YouTube accepts the stream link (usually about 5 seconds after it was issued)."""
    if stream.available_at:
        delay = stream.available_at - time.time()
        if delay > 0:
            await asyncio.sleep(min(delay + 0.3, 15))


async def link_works(stream: Stream) -> bool:
    """Ask for the first kilobyte the way FFmpeg will. False only when YouTube refuses the link."""
    headers = {**stream.headers, "Range": "bytes=0-1023"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.get(stream.url, headers=headers, proxy=stream.proxy) as resp:
                return resp.status not in (401, 403, 410)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return True  # a network hiccup is not a refusal; FFmpeg retries on its own


def _service(info: dict[str, Any], fallback: str) -> str:
    key = (info.get("extractor_key") or "").lower()
    return "SoundCloud" if "soundcloud" in key else "YouTube" if "youtube" in key else fallback


def _is_soundcloud_preview(info: dict[str, Any]) -> bool:
    if "soundcloud" not in (info.get("extractor_key") or "").lower():
        return False
    duration = info.get("duration") or 0
    return "/preview/" in (info.get("url") or "") or (0 < duration <= PREVIEW_SECONDS)


def _is_refusal(exc: Exception) -> bool:
    """YouTube answering 403 (Forbidden) or 429 (Too Many Requests) to a lookup."""
    text = str(exc)
    return "403" in text or "Forbidden" in text or "429" in text


def _is_transient(exc: Exception) -> bool:
    """A stall, a dropped connection or a YouTube server error: the network, not the song or the app."""
    return isinstance(exc, StalledError) or is_stall(str(exc))


class NoAnswer(SourceError):
    """YouTube stalled again after the tunnel was checked: give up on this lookup instead of trying every
    other app and search, which would each wait just as long."""


NO_ANSWER = "YouTube didn't answer in time"


async def _after_stall(what: str, exc: Exception) -> None:
    note("stalled", f"{what}: {exc}")
    await recheck_tunnel(f"{what} stalled")


class _ServerRefused(Exception):
    """Every YouTube app got "confirm you're not a bot" through the current address."""

    def __init__(self, error: BotCheckError) -> None:
        super().__init__(str(error))
        self.error = error


async def youtube_audio(url: str) -> Stream:
    """Audio for one YouTube video, through WARP when it runs, trying other YouTube apps when refused.

    If YouTube refuses the tunnel's exit outright, the tunnel moves to its other
    exit (IPv6 or IPv4) and the song is tried once more there.
    """
    if YOUTUBE.blocked:
        raise BotCheckError(REFUSED)
    for _ in FAMILIES:
        exit_used = current_exit()
        proxy = await youtube_proxy()
        if proxy is None and tunnel_expected():
            raise TunnelNotReady(TUNNEL_NOT_READY)  # never direct: YouTube refuses the server's own address
        try:
            return await _youtube_audio_via(url, proxy)
        except _ServerRefused as refused:
            if await switch_exit(exit_used, "song request"):
                continue
            YOUTUBE.block(refused.error)
            raise BotCheckError(REFUSED) from refused.error
    raise BotCheckError(REFUSED)


async def _youtube_audio_via(url: str, proxy: str | None) -> Stream:
    bot_error: BotCheckError | None = None
    refused_links = 0
    stalled = False
    for clients in APP_ORDER:
        app = "+".join(clients) if clients else "default"
        info = None
        for _attempt in range(2):
            try:
                info = await ytdl_extract(url, audio=True, clients=clients, proxy=proxy)
            except BotCheckError as exc:
                bot_error = bot_error or exc
            except SourceError as exc:
                if _is_transient(exc):
                    if stalled:  # once per song: a second stall is the network, and every app would wait for it
                        raise NoAnswer(NO_ANSWER) from exc  # the details are in the "stalled" note
                    stalled = True
                    await _after_stall(app, exc)
                    continue  # the same app once more
                if clients is None and not _is_refusal(exc):
                    raise  # removed, private, region-locked...: other apps won't change that
                if _is_refusal(exc):
                    note("lookup retried", f"{app}: {exc}")
                # e.g. "made for kids" videos (visionos can't play them), or a 403: the next app
            break
        if info is None:
            continue
        stream = stream_from_info(info, "YouTube")
        stream.proxy = proxy
        stream.client = app
        await wait_until_ready(stream)
        if await link_works(stream):
            YOUTUBE.served_by[app] = YOUTUBE.served_by.get(app, 0) + 1
            if not stream.is_opus:
                YOUTUBE.re_encoded += 1
                log.info("YouTube only gave AAC (via %s); re-encoding to Opus", app)
            return stream
        refused_links += 1
        log.info("YouTube refused the audio link given to %s", app)
    if bot_error is not None and not refused_links:
        raise _ServerRefused(bot_error)
    raise SourceError("YouTube refused to stream this song")


async def youtube_lookup(query_url: str, *, retry_stall: bool = True, **kwargs: Any) -> dict[str, Any]:
    """A YouTube search, or a video or playlist page, read without its audio (flat).

    A bot check moves the tunnel to its other exit (and pauses YouTube when every exit refuses). A 403
    or a stall is asked once more; before that, a stall has the tunnel checked (and restarted if dead).
    `retry_stall=False` gives up after the check instead, for callers with another search to fall back on.
    """
    if YOUTUBE.blocked:
        raise BotCheckError(REFUSED)
    retried = False
    for _ in range(len(FAMILIES) + 2):
        exit_used = current_exit()
        try:
            return await ytdl_extract(query_url, flat=True, **kwargs)
        except TunnelNotReady:
            raise  # nothing was refused: no exit switch, no pause
        except BotCheckError as exc:  # before SourceError: a BotCheckError is also a SourceError
            if await switch_exit(exit_used, "search"):
                continue
            YOUTUBE.block(exc)
            raise BotCheckError(REFUSED) from exc
        except SourceError as exc:
            if _is_transient(exc):
                await _after_stall("search", exc)
                if retried or not retry_stall:
                    raise NoAnswer(NO_ANSWER) from exc  # the details are in the "stalled" note
            elif _is_refusal(exc) and not retried:
                note("lookup retried", f"search: {exc}")
                await asyncio.sleep(2)  # a refused search usually works on a second try
            else:
                raise
            retried = True
    raise BotCheckError(REFUSED)


async def youtube_music_pick(track: Track) -> str | None:
    """The song's page in YouTube Music's catalogue of official recordings, if a title matches."""
    url = f"https://music.youtube.com/search?q={quote_plus(track.search_query)}#songs"
    try:
        # A stall here goes straight to the normal search (www.youtube.com) instead of asking again.
        found = await youtube_lookup(url, retry_stall=False, limit=5)
    except BotCheckError:
        raise
    except SourceError as exc:
        log.info("YouTube Music search failed for %r: %s", track.label, exc)
        return None
    for entry in found.get("entries") or []:
        if entry and entry.get("url") and title_matches(track, entry.get("title")):
            return entry["url"]
    return None


async def youtube_search_pick(track: Track) -> str | None:
    """The best normal YouTube search result for the song, by title words and length."""
    found = await youtube_lookup(f"ytsearch5:{track.search_query}")
    candidates = [e for e in found.get("entries") or [] if e and (e.get("url") or e.get("webpage_url"))]
    if not candidates:
        return None
    best = max(candidates, key=lambda e: score_candidate(track, e))
    return best.get("webpage_url") or best["url"]


def _length_fits(track: Track, duration: float | None) -> bool:
    return not track.duration or not duration or abs(duration - track.duration) <= LENGTH_TOLERANCE_SECONDS


async def find_stream(track: Track) -> Stream:
    """Resolve a track to a fresh stream URL (call shortly before playing; URLs expire)."""
    if track.playable_url:
        if is_youtube(track.playable_url):
            return await youtube_audio(track.playable_url)
        info = await ytdl_extract(track.playable_url, audio=True)
        if _is_soundcloud_preview(info):
            raise SourceError("SoundCloud only offers a 30-second preview of this track")
        return stream_from_info(info, _service(info, track.source))

    # Spotify, Apple Music, Deezer and Tidal songs: the original recording on YouTube.
    url = await youtube_music_pick(track)
    if url:
        try:
            stream = await youtube_audio(url)
        except (BotCheckError, NoAnswer):
            raise  # the server or the network, not this version: a normal search would fail the same way
        except SourceError as exc:  # e.g. this song version is unavailable from here: try the normal uploads
            log.info("YouTube Music's match for %r can't be played (%s); searching YouTube", track.label, exc)
        else:
            if _length_fits(track, stream.duration):
                return stream
            log.info("YouTube Music's match for %r has a different length; searching YouTube", track.label)
    url = await youtube_search_pick(track)
    if url is None:
        raise SourceError("couldn't find this song on YouTube")
    return await youtube_audio(url)


def ffmpeg_options(stream: Stream, *, start: float = 0.0) -> dict[str, Any]:
    """Arguments for discord.FFmpegOpusAudio. Opus is copied, not re-encoded, to save CPU.

    `start` seconds: begin partway into the song (to continue one whose audio was cut off).
    """
    before = "-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
    if start > 0:
        before += f" -ss {start:.2f}"  # an input option: FFmpeg jumps there in the download
    before += f" -readrate {READ_RATE} -readrate_initial_burst {READ_HEAD_START_SECONDS}"
    if stream.proxy:
        before += " -http_proxy " + shlex.quote(stream.proxy)  # the link only works from the tunnel's address
    if stream.headers:
        header_block = "".join(f"{k}: {v}\r\n" for k, v in stream.headers.items())
        before += " -headers " + shlex.quote(header_block)
    # -loglevel error: with pacing FFmpeg notes "Resumed reading ... after a lag" about every 0.7 s
    # (it is simply ahead of playback, waiting); at discord.py's default level that floods the logs.
    options = f"-vn -page_duration {OGG_PAGE_MICROSECONDS} -loglevel error"
    if not stream.is_opus:
        # Output options come after discord.py's own "-c:a libopus", so this reaches the encoder. FFmpeg's
        # AAC decoder and libopus are single-threaded already, so -threads would change nothing.
        options += f" -compression_level {REENCODE_EFFORT}"
    return {
        "before_options": before,
        "options": options,
        "codec": "copy" if stream.is_opus else None,
        "bitrate": 128,
    }


def buffered_bytes(source: Any) -> int | None:
    """How much audio waits in a discord.FFmpegOpusAudio's pipe (Linux and macOS; None elsewhere)."""
    stdout = getattr(source, "_stdout", None)
    try:
        import array
        import fcntl
        import termios

        count = array.array("i", [0])
        fcntl.ioctl(stdout.fileno(), termios.FIONREAD, count, True)
    except (ImportError, AttributeError, OSError, ValueError):
        return None
    return int(count[0])


async def preroll(source: Any, seconds: float = PREROLL_SECONDS, limit: float = PREROLL_MAX_SECONDS) -> float | None:
    """Wait until FFmpeg has `seconds` of audio ready (or has stopped, or `limit` passed).

    Returns how long it waited, or None where the pipe can't be measured (then it doesn't wait).
    """
    want = int(seconds * PREROLL_BYTES_PER_SECOND)
    started = time.monotonic()
    process = getattr(source, "_process", None)
    while True:
        have = buffered_bytes(source)
        if have is None:
            return None
        waited = time.monotonic() - started
        if have >= want or waited >= limit or (process is not None and process.poll() is not None):
            return round(waited, 2)
        await asyncio.sleep(0.05)


def widen_pipe(source: Any) -> bool:
    """Give a discord.FFmpegOpusAudio's output pipe PIPE_BYTES (Linux). False where that isn't possible."""
    stdout = getattr(source, "_stdout", None)
    try:
        import fcntl

        fcntl.fcntl(stdout.fileno(), getattr(fcntl, "F_SETPIPE_SZ", 1031), PIPE_BYTES)
    except (ImportError, AttributeError, OSError, ValueError):
        return False  # Windows and macOS (local runs), or the system's pipe limit is lower
    return True


SELF_TEST_TRACK = ("Never Gonna Give You Up", "Rick Astley", 213.0)


async def check_playback() -> dict[str, Any]:
    """Find a well-known song and let FFmpeg read one second of it.

    Run once after start: it shows on /healthz whether YouTube answers this
    server (through WARP when it runs) and FFmpeg works, and it warms the
    challenge cache so the first /play starts faster.
    """
    title, artist, duration = SELF_TEST_TRACK
    started = time.monotonic()
    result: dict[str, Any] = {"ok": False, "youtube": None, "through_warp": None, "ffmpeg": None, "seconds": None}
    try:
        stream = await find_stream(Track(title=title, artist=artist, duration=duration))
    except SourceError as exc:
        result["youtube"] = f"failed: {exc}"[:300]
        return result
    result["youtube"] = "ok"
    result["through_warp"] = bool(stream.proxy)
    result["warp_exit"] = current_exit()
    await wait_until_ready(stream)
    args = ["-nostdin", "-v", "error"]
    if stream.proxy:
        args += ["-http_proxy", stream.proxy]
    if stream.headers:
        args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in stream.headers.items())]
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_path(), *args, "-i", stream.url, "-t", "1", "-f", "null", "-",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=60)
    except (OSError, SourceError, asyncio.TimeoutError) as exc:
        result["ffmpeg"] = f"failed: {type(exc).__name__}: {exc}"[:300]
        return result
    if proc.returncode != 0:
        lines = err.decode("utf-8", "replace").strip().splitlines() or ["no output"]
        result["ffmpeg"] = "failed: " + lines[-1][:250]
        return result
    result.update(ok=True, ffmpeg="ok", seconds=round(time.monotonic() - started, 1))
    return result
