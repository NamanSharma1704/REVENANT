"""Find playable audio for a track and describe how FFmpeg should stream it.

Tracks from Spotify, Apple Music, Deezer or Tidal carry no audio. Their song
is looked up on YouTube and the best match is chosen by comparing durations
and title words, so "live", "cover", "slowed" and similar versions are only
picked when the original title asks for them. If YouTube refuses (it often
blocks cloud servers with a "confirm you're not a bot" page), SoundCloud is
tried, skipping its 30-second previews of label-only tracks.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import shutil
import time
import unicodedata
from typing import Any

from gamebot.http import SourceError
from gamebot.music.models import Stream, Track
from gamebot.music.ytdl import ytdl_extract

log = logging.getLogger(__name__)

# Versions that are usually not what someone asking for a song wants.
UNWANTED = ("live", "cover", "remix", "karaoke", "8d", "slowed", "reverb", "sped up", "nightcore",
            "instrumental", "reaction", "1 hour", "10 hours", "loop", "lofi", "mashup", "tutorial")
PREVIEW_SECONDS = 31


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


def score_candidate(track: Track, entry: dict[str, Any]) -> float:
    """How likely a search result is the same recording as ``track`` (higher is better)."""
    title = words(entry.get("title"))
    uploader = words(entry.get("uploader") or entry.get("channel"))
    want = words(track.title)
    want_words = set(want.split())
    score = 3.0 * len(want_words & set(title.split())) / max(1, len(want_words))
    if track.artist:
        artist_words = set(words(track.artist.split(",")[0]).split())
        if artist_words and artist_words <= set((title + " " + uploader).split()):
            score += 2
    duration = entry.get("duration")
    if track.duration and duration:
        diff = abs(float(duration) - track.duration)
        score += 4 if diff <= 3 else 2 if diff <= 10 else -3 if diff > 30 else 0
    for word in UNWANTED:
        if f" {word} " in f" {title} " and f" {word} " not in f" {want} ":
            score -= 3
    if "official audio" in title or uploader.endswith(" topic"):
        score += 1.5
    return score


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


def _service(info: dict[str, Any], fallback: str) -> str:
    key = (info.get("extractor_key") or "").lower()
    return "SoundCloud" if "soundcloud" in key else "YouTube" if "youtube" in key else fallback


def _is_preview(info: dict[str, Any]) -> bool:
    duration = info.get("duration") or 0
    return "/preview/" in (info.get("url") or "") or (0 < duration <= PREVIEW_SECONDS)


async def _best_from_search(track: Track, prefix: str) -> dict[str, Any] | None:
    found = await ytdl_extract(f"{prefix}5:{track.search_query}", flat=True)
    candidates = [e for e in found.get("entries") or [] if e and (e.get("url") or e.get("webpage_url"))]
    if prefix == "scsearch":
        candidates = [e for e in candidates if not (0 < (e.get("duration") or 0) <= PREVIEW_SECONDS)]
    candidates.sort(key=lambda e: score_candidate(track, e), reverse=True)
    return candidates[0] if candidates else None


async def find_stream(track: Track) -> Stream:
    """Resolve a track to a fresh stream URL (call shortly before playing; URLs expire)."""
    if track.playable_url:
        info = await ytdl_extract(track.playable_url, audio=True)
        return stream_from_info(info, _service(info, track.source))

    errors: list[str] = []
    for prefix, service in (("ytsearch", "YouTube"), ("scsearch", "SoundCloud")):
        try:
            best = await _best_from_search(track, prefix)
            if best is None:
                errors.append(f"{service}: no match")
                continue
            info = await ytdl_extract(best.get("webpage_url") or best["url"], audio=True)
            if service == "SoundCloud" and _is_preview(info):
                errors.append("SoundCloud: only a 30-second preview")
                continue
            stream = stream_from_info(info, service)
            stream.note = "; ".join(errors)[:300] or None
            return stream
        except SourceError as exc:
            log.info("%s lookup failed for %r: %s", service, track.label, exc)
            errors.append(f"{service}: {exc}")
    raise SourceError("couldn't find playable audio (" + "; ".join(errors)[:300] + ")")


def ffmpeg_options(stream: Stream) -> dict[str, Any]:
    """Arguments for discord.FFmpegOpusAudio. Opus is copied, not re-encoded, to save CPU."""
    before = "-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
    if stream.headers:
        header_block = "".join(f"{k}: {v}\r\n" for k, v in stream.headers.items())
        before += " -headers " + shlex.quote(header_block)
    return {
        "before_options": before,
        "options": "-vn",
        "codec": "copy" if stream.is_opus else None,
        "bitrate": 128,
    }


SELF_TEST_TRACK = ("Never Gonna Give You Up", "Rick Astley", 213.0)


async def check_playback() -> dict[str, Any]:
    """Find a well-known song and let FFmpeg read one second of it.

    Run once after start: it shows on /healthz whether YouTube answers this
    server's address and FFmpeg works, and it warms the challenge cache so the
    first /play starts faster.
    """
    title, artist, duration = SELF_TEST_TRACK
    started = time.monotonic()
    result: dict[str, Any] = {"ok": False, "audio_from": None, "youtube": None, "seconds": None}
    try:
        stream = await find_stream(Track(title=title, artist=artist, duration=duration))
    except SourceError as exc:
        result["youtube"] = f"failed: {exc}"[:300]
        return result
    result["audio_from"] = stream.via
    result["youtube"] = "ok" if stream.via == "YouTube" else f"failed: {stream.note}"[:300]
    await wait_until_ready(stream)
    headers = ["-headers", "".join(f"{k}: {v}\r\n" for k, v in stream.headers.items())] if stream.headers else []
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_path(), "-nostdin", "-v", "error", *headers, "-i", stream.url, "-t", "1", "-f", "null", "-",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=60)
    except (OSError, SourceError, asyncio.TimeoutError) as exc:
        result["ffmpeg"] = f"failed: {type(exc).__name__}: {exc}"[:300]
        return result
    if proc.returncode != 0:
        result["ffmpeg"] = "failed: " + err.decode("utf-8", "replace").strip().splitlines()[-1][:250]
        return result
    result.update(ok=True, ffmpeg="ok", seconds=round(time.monotonic() - started, 1))
    return result
