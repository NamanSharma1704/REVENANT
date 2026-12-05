"""Playback for each server: voice connection, queue loop, the Now Playing card, idle exit.

One GuildPlayer per server, owned by the MusicManager on the bot. The next song's
audio is looked up while the current one plays, so songs follow each other
without a gap (YouTube links also need a few seconds before they work).
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import io
import logging
import os
import time
from typing import TYPE_CHECKING, Any

import discord

from gamebot.discord_ui.pagination import send_pages
from gamebot.http import HttpClient, SourceError
from gamebot.music.audio import (
    YOUTUBE,
    check_playback,
    ffmpeg_options,
    ffmpeg_path,
    NoAnswer,
    find_stream,
    wait_until_ready,
    widen_pipe,
)
from gamebot.music.models import Resolved, Stream, Track
from gamebot.music.queue import MusicQueue
from gamebot.music.sources import MusicResolver, spotify_track_artwork
from gamebot.music.warp import (
    current_exit,
    recheck_tunnel,
    start_tunnel,
    stop_tunnel,
    tunnel_expected,
    tunnel_pid,
    tunnel_status,
)
from gamebot.music.worker import ExtractWorker, get_worker, set_worker, supported as worker_supported
from gamebot.music.ytdl import BACKGROUND, RUNS, BotCheckError, TunnelNotReady, deno_path
from gamebot.music.card import CARD_FILENAME, make_banner, shaping_available
from gamebot.music.diag import TailBuffer, note, recent, recent_songs, scrub, song, watch_gc
from gamebot.music.views import (
    LOADING_FINDING,
    LOADING_RETRY,
    LOADING_STARTING,
    LOADING_TUNNEL,
    banner_text,
    finished_card,
    player_card,
    queue_pages,
)
from gamebot.music.voice import (
    SendTiming,
    TrackedVoiceClient,
    VoiceLog,
    cpu_stats,
    memory_stats,
    process_cpu_ms,
    process_memory_mb,
    voice_diagnostics,
    without_ids,
)

if TYPE_CHECKING:
    from discord.ext import commands

log = logging.getLogger(__name__)

PANEL_REFRESH_SECONDS = 15  # progress bar update interval
# Preparing the songs ahead starts this far into a song (in the rationed helper), and covers this many: the
# next one first, then the one after it. At 15 s and one song, a skip in a song's first 30 s or so landed
# on a song that still had to be looked up, 5 to 17 s on Render's CPU (17.7 s on 5 Dec).
PREFETCH_AFTER_SECONDS = 5
PREFETCH_AHEAD = 2
STREAM_MAX_AGE_SECONDS = 20 * 60  # refetch a prepared link older than this
FAILED_START_SECONDS = 3  # a song that "ends" this quickly failed to open
MAX_FAILURES_IN_A_ROW = 5
# Audio that stops this long before the song's end was cut off (not finished): continue it.
RESUME_MARGIN_SECONDS = 10
MAX_RESUMES = 3  # per song, so a stream that keeps dying can't loop forever
# A Spotify playlist song's own cover is looked up alongside its audio, and never waited on longer than this.
ARTWORK_WAIT_SECONDS = 5
# discord.py reconnects a dropped voice connection by itself; a song found meanwhile waits this long for it.
VOICE_RECONNECT_SECONDS = 20
# While a song is looked up, how often the card checks whether it is waiting for the WARP tunnel.
LOADING_CHECK_SECONDS = 5
# When YouTube doesn't answer twice in a row (a hiccup, often in a restart's busy first minutes), the song
# is tried once more after this pause instead of being skipped: on 5 Dec the first song after a restart
# was skipped that way while the next one, a minute later, played.
NO_ANSWER_RETRY_SECONDS = 5
# Right after joining, Discord's voice encryption (DAVE) may still be setting up; listeners' apps drop
# frames sent before it is ready, cutting a song's first moments. Wait this long for it at most.
ENCRYPTION_WAIT_SECONDS = 1.5
# The helper process (Python with yt-dlp loaded) is started this long after a restart, while nothing plays
# yet. Loading it is the heaviest thing it does: started by the first /play instead, it overlapped that
# first song on 5 Dec, which stuttered (166 gaps over 60 ms) while the next song, helper loaded, had 3.
HELPER_WARM_AFTER_SECONDS = 60
# It is stopped after this long without any player, but only when memory is tight (over this share of
# the limit): otherwise every listening session would start with that heavy load beside its first song.
HELPER_IDLE_SECONDS = 10 * 60
HELPER_PARK_ABOVE = 0.7
# When the restart's busy minutes are over: its long-lived objects are then frozen out of the garbage
# collector's way (see MusicManager.start_gc_settle).
GC_SETTLE_SECONDS = 120
HELPER_CHECK_SECONDS = 60
ALONE_SECONDS = 120
NOTICE_SECONDS = 30
NO_MENTIONS = discord.AllowedMentions.none()


def _ignore_result(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()  # mark retrieved; failures are handled where the result is used


class GuildPlayer:
    def __init__(self, manager: MusicManager, guild: discord.Guild) -> None:
        self.manager = manager
        self.guild = guild
        self.queue = MusicQueue()
        self.voice: discord.VoiceClient | None = None
        self.channel: discord.abc.Messageable | None = None  # where the Now Playing card goes
        self.panel: discord.Message | None = None
        self._banner_on_panel = False  # whether the posted card carries the song's banner image
        self.loading = False
        self.loading_text = LOADING_STARTING  # what the card says while loading
        self.closed = False
        self.stream: Stream | None = None  # what is playing now
        self._ffmpeg: Any = None  # FFmpeg's process while it plays (for its memory in /healthz)
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._done = asyncio.Event()
        self._skip = False
        self._failures = 0
        self._stop_reason: str | None = None
        self._started = 0.0
        self._paused_at: float | None = None
        self._paused_total = 0.0
        self._prefetch: dict[int, asyncio.Task] = {}
        self._banner_tasks: set[asyncio.Task] = set()
        self._loader: asyncio.Task | None = None
        self._ticker: asyncio.Task | None = None
        self._alone_timer: asyncio.Task | None = None

    # ------------------------------------------------------------ state

    @property
    def paused(self) -> bool:
        return bool(self.voice and self.voice.is_paused())

    @property
    def elapsed(self) -> float:
        if not self._started:
            return 0.0
        now = self._paused_at or time.monotonic()
        return max(0.0, now - self._started - self._paused_total)

    @property
    def voice_channel(self) -> Any:
        return self.voice.channel if self.voice and self.voice.is_connected() else None

    def listening(self, user: discord.abc.User) -> bool:
        """Whether this user is in the bot's voice channel (needed to control playback)."""
        state = getattr(user, "voice", None)
        channel = self.voice_channel
        return bool(channel and state and state.channel and state.channel.id == channel.id)

    def render(self, *, banner: bool | None = None, controls: bool = True) -> discord.ui.LayoutView:
        """The player card for the current song. `banner`: whether the message carries the banner image."""
        track = self.queue.current
        assert track is not None
        return player_card(
            track,
            elapsed=self.elapsed,
            paused=self.paused,
            loop=self.queue.loop,
            up_next=self.queue.peek(),
            queue_count=len(self.queue.upcoming),
            queue_seconds=self.queue.seconds_left(),
            loading=self.loading,
            loading_text=self.loading_text,
            banner=self._banner_on_panel if banner is None else banner,
            controls=controls,
        )

    # ------------------------------------------------------------ voice

    async def connect(self, channel: discord.VoiceChannel) -> None:
        voice = self.guild.voice_client
        if isinstance(voice, discord.VoiceClient) and voice.is_connected():
            if voice.channel.id != channel.id:
                await voice.move_to(channel)
        else:
            if voice is not None:
                await voice.disconnect(force=True)
            voice = await channel.connect(self_deaf=True, timeout=20, reconnect=True, cls=TrackedVoiceClient)
        self.voice = voice  # type: ignore[assignment]
        self.check_alone()

    def diagnostics(self) -> dict[str, Any]:
        """Playback and voice state for /healthz (no song names or ids)."""
        info = voice_diagnostics(self.voice, self.guild)
        info.update(
            loading=self.loading,
            has_song=self.queue.current is not None,
            elapsed_seconds=round(self.elapsed),
            audio_from=self.stream.via if self.stream else None,
            audio_app=self.stream.client if self.stream else None,
            audio_note=without_ids(self.stream.note) if self.stream else None,
            opus_passthrough=self.stream.is_opus if self.stream else None,
            queued=len(self.queue.upcoming),
            card_posted=self.panel is not None,
        )
        return info

    def check_alone(self) -> None:
        """Leave a couple of minutes after the last listener leaves; stay if someone comes back."""
        channel = self.voice_channel
        if channel is None or self.closed:
            return
        me = self.guild.me.id if self.guild.me else None
        listeners = [
            uid for uid in channel.voice_states
            if uid != me and not getattr(self.guild.get_member(uid), "bot", False)
        ]
        if listeners:
            if self._alone_timer and not self._alone_timer.done():
                self._alone_timer.cancel()
            self._alone_timer = None
        elif self._alone_timer is None or self._alone_timer.done():
            self._alone_timer = asyncio.create_task(self._leave_when_alone())

    async def _leave_when_alone(self) -> None:
        await asyncio.sleep(ALONE_SECONDS)
        await self.manager.stop(self.guild.id, "Left the voice channel because everyone else left.")

    # ------------------------------------------------------------ controls

    def ensure_running(self) -> None:
        self._wake.set()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name=f"music-{self.guild.id}")

    def toggle_pause(self) -> bool:
        """Pause or resume. Returns True when now paused."""
        return self.resume() if self.paused else self.pause()

    def pause(self) -> bool:
        if self.voice and self.voice.is_playing():
            self.voice.pause()
            self._paused_at = time.monotonic()
        return self.paused

    def resume(self) -> bool:
        if self.voice and self.voice.is_paused():
            self.voice.resume()
            if self._paused_at:
                self._paused_total += time.monotonic() - self._paused_at
            self._paused_at = None
        return self.paused

    def skip(self) -> None:
        self._skip = True
        if self._loader and not self._loader.done():
            self._loader.cancel()
        elif self.voice and (self.voice.is_playing() or self.voice.is_paused()):
            self.voice.stop()  # the after-callback moves on to the next song

    async def close(self, message: str | None) -> None:
        if self.closed:
            return
        self.closed = True
        current = asyncio.current_task()  # e.g. the "everyone left" timer that is closing us: never cancel it
        for task in (self._task, self._loader, self._ticker, self._alone_timer, *self._prefetch.values(),
                     *self._banner_tasks):
            if task and task is not current and not task.done():
                task.cancel()
        self._prefetch.clear()
        self.queue.clear()
        voice = self.voice or self.guild.voice_client
        if voice is not None:
            try:
                if isinstance(voice, discord.VoiceClient):
                    voice.stop()
                await voice.disconnect(force=True)
            except Exception:  # already gone
                log.debug("Voice disconnect failed in guild %s", self.guild.id, exc_info=True)
        await self._show_finished(message)

    # ------------------------------------------------------------ playback loop

    async def _run(self) -> None:
        reason = "Stopped."
        try:
            while not self.closed:
                self._wake.clear()
                track = self.queue.advance(skipped=self._skip)
                self._skip = False
                if track is None:
                    await self._show_finished("Queue finished. Add more with `/play`.")
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=self.manager.idle_seconds)
                    except asyncio.TimeoutError:
                        minutes = round(self.manager.idle_seconds / 60)
                        reason = f"Left the voice channel after {minutes} minutes with nothing playing."
                        break
                    continue
                await self._play(track)
                if self._failures >= MAX_FAILURES_IN_A_ROW:
                    reason = self._stop_reason or "Stopped after several songs in a row could not be played."
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("Music player crashed in guild %s", self.guild.id)
            note("player crashed", f"{type(exc).__name__}: {exc}")
            reason = "The player hit an error and stopped."
        if not self.closed:
            asyncio.create_task(self.manager.stop(self.guild.id, reason))

    async def _play(self, track: Track, *, retry: bool = True, start_at: float = 0.0, resumes: int = 0) -> None:
        """Play a song. `start_at` continues a song whose audio cut out partway (with a fresh link)."""
        self._done.clear()
        began = time.monotonic()
        self.loading = True
        # Already prepared (prefetched): only the link's short wait is left. Otherwise it is looked up first.
        self.loading_text = LOADING_STARTING if retry and self._prepared(track) else LOADING_FINDING
        # The lookup starts first and the card is updated alongside it: a song prepared in advance starts
        # playing without waiting for Discord's answer to the card (a request or two, about half a second).
        self._loader = asyncio.create_task(self._stream_for(track, fresh=not retry))
        # retry: the song's card appears at once, marked as loading; else (a retry or a resume) it says so.
        card = asyncio.create_task(self._post_panel() if retry else self._update_panel(), name=f"music-card-{self.guild.id}")
        card.add_done_callback(_ignore_result)
        try:
            await self._play_loaded(track, card, began=began, retry=retry, start_at=start_at, resumes=resumes)
        finally:
            await self._settle_card(card)  # never two cards in flight: the next song's waits for this one

    @staticmethod
    async def _settle_card(card: asyncio.Task) -> None:
        if not card.done():
            await asyncio.wait({card})

    async def _play_loaded(
        self, track: Track, card: asyncio.Task, *, began: float, retry: bool, start_at: float, resumes: int
    ) -> None:
        """The rest of _play: wait for the audio lookup, then play it."""
        try:
            while not self._loader.done():
                await asyncio.wait({self._loader}, timeout=LOADING_CHECK_SECONDS)
                if not self._loader.done():
                    await self._explain_wait()
        finally:
            self.loading = False
        loader, self._loader = self._loader, None
        waited = round(time.monotonic() - began, 1)  # long waits here are what "stuck on Starting" looks like
        if loader.cancelled() or self.closed:
            if not self.closed:
                song("skipped while loading", waited_s=waited)
            return
        if loader.exception() is not None:
            await self._settle_card(card)
            exc = loader.exception()
            if isinstance(exc, NoAnswer) and retry:
                song("youtube slow, trying again", waited_s=waited)
                if await self._pause_before_retry():
                    await self._play(track, retry=False, start_at=start_at, resumes=resumes)
                return
            song("lookup failed", waited_s=waited)
            await self._failed(track, exc)
            return
        stream: Stream = loader.result()
        if not await self._voice_back():
            if not self.closed:
                # Every later song would be dropped the same way: stop and say so instead.
                self._failures = MAX_FAILURES_IN_A_ROW
                self._stop_reason = "Stopped: the voice connection was lost. Start the music again with `/play`."
                note("voice lost", f"not back after {VOICE_RECONNECT_SECONDS}s")
            return

        self.stream = stream
        track.played_via = stream.via
        track.duration = track.duration or stream.duration
        track.artwork = track.artwork or stream.artwork
        # FFmpeg's own error text, e.g. "Server returned 403 Forbidden", in a file FFmpeg writes itself
        # (anything else made discord.py spin a thread at full speed after FFmpeg exits: see TailBuffer).
        ffmpeg_errors = TailBuffer()
        try:
            source = discord.FFmpegOpusAudio(
                stream.url, executable=ffmpeg_path(), stderr=ffmpeg_errors, **ffmpeg_options(stream, start=start_at)
            )
        except (discord.ClientException, SourceError, OSError) as exc:
            song("ffmpeg did not start", waited_s=waited)
            await self._failed(track, exc)
            return
        process = getattr(source, "_process", None)  # discord.py drops it on cleanup; its exit code tells why audio ended
        widen_pipe(source)  # more audio waiting in the pipe when the network hiccups

        loop = asyncio.get_running_loop()
        playback_error: list[str] = []

        ffmpeg_cpu: list[int | None] = []

        def after(error: Exception | None) -> None:
            # discord.py calls this before it stops FFmpeg, so FFmpeg's CPU time can still be read.
            ffmpeg_cpu.append(process_cpu_ms(getattr(process, "pid", None)))
            if error:
                playback_error.append(str(error))
                log.warning("Playback error in guild %s: %s", self.guild.id, error)
            loop.call_soon_threadsafe(self._done.set)

        if self.voice.is_playing() or self.voice.is_paused():
            self.voice.stop()
        try:
            await self._encryption_ready()
        except asyncio.CancelledError:  # stopped meanwhile
            source.cleanup()
            raise
        if self._skip or self.closed:  # skipped while voice encryption was getting ready
            source.cleanup()
            if not self.closed:
                song("skipped while loading", waited_s=waited)
            return
        before = self._counters()
        self._ffmpeg = process
        self._started, self._paused_total, self._paused_at = time.monotonic() - start_at, 0.0, None
        try:
            self.voice.play(source, after=after)
        except discord.ClientException as exc:  # disconnected in the meantime
            source.cleanup()
            self._ffmpeg = None
            song("could not play", waited_s=waited)
            await self._failed(track, exc)
            return
        await self._settle_card(card)  # the audio is already going; now the card catches up
        await self._update_panel()
        self._ticker = asyncio.create_task(self._tick())
        try:
            await self._done.wait()
        finally:
            self._ticker.cancel()
            self._ticker = None
            position = self.elapsed  # seconds into the song
            self._started = 0.0
            self._ffmpeg = None

        reason = ffmpeg_errors.last_line() or (playback_error[0][:200] if playback_error else "")
        ffmpeg_errors.close()
        total = stream.duration or track.duration
        report = {
            "waited_s": waited,
            "played_s": round(position - start_at),
            "length_s": round(total) if total else None,
            "from_s": round(start_at) if start_at else None,
            "app": stream.client,
            "opus": stream.is_opus,
            "ffmpeg_exit": getattr(process, "returncode", None),
            "error": scrub(reason) or None,
            **self._since(before, ffmpeg_ms=ffmpeg_cpu[0] if ffmpeg_cpu else None),
        }
        if self._skip or self.closed:
            if not self.closed:
                song("skipped", **report)
            self._failures = 0
            return
        if position - start_at < FAILED_START_SECONDS and (total or 60) > 10:
            song("did not start", **report)
            if retry:
                log.info("Audio for %r stopped at once (%s); retrying with a fresh link", track.label, reason or "no error text")
                await self._play(track, retry=False, start_at=start_at, resumes=resumes)
            else:
                await self._failed(track, SourceError(f"the audio stream could not be opened ({reason or 'no error text'})"))
            return
        if total and position < total - RESUME_MARGIN_SECONDS:
            # The audio stopped well before the song's end: YouTube cut the stream (often a 403 when
            # FFmpeg reconnects through the shared WARP address). Continue from here with a fresh link.
            note("stream cut", f"{reason or 'the stream ended early'} at {int(position)}s of {int(total)}s")
            if resumes < MAX_RESUMES:
                song("cut short, resuming", **report)
                log.info("Audio for %r cut out at %ds (%s); resuming with a fresh link", track.label, position, reason)
                await self._play(track, retry=False, start_at=position, resumes=resumes + 1)
                return
            song("cut short", **report)
        else:
            song("finished", **report)
        self._failures = 0

    def _counters(self) -> dict[str, Any]:
        """Running totals at the start of a song; _since() turns them into what happened while it played."""
        return {
            "at": time.monotonic(),
            "unencrypted": getattr(self.voice, "frames_without_e2ee", None),
            "cpu": cpu_stats(),
            "bot_runs": RUNS["bot"],
            "processes": self._process_cpu(),
        }

    @staticmethod
    def _process_cpu() -> dict[str, int | None]:
        worker = get_worker()
        return {
            "bot": process_cpu_ms(os.getpid()),
            "helper": process_cpu_ms(worker.pid, children=True) if worker else None,
            "wireproxy": process_cpu_ms(tunnel_pid()),
        }

    def _since(self, before: dict[str, Any], *, ffmpeg_ms: int | None = None) -> dict[str, Any]:
        """For the song's /healthz entry: how evenly its audio went out, what listeners' apps had to drop,
        how hard the container's CPU was squeezed, and how many yt-dlp lookups ran inside the bot meanwhile
        (a /play during the song). Together they show whether a lookup in the bot makes the audio stutter.
        """
        report: dict[str, Any] = {"bot_lookups": RUNS["bot"] - before["bot_runs"]}
        timing = getattr(self.voice, "timing", None)
        if isinstance(timing, SendTiming):
            report.update(gaps_over_60ms=timing.big_gaps, gaps_over_200ms=timing.huge_gaps,
                          max_gap_ms=round(timing.max_gap_ms), stalls_absorbed=timing.stalls,
                          first_audio_ms=timing.first_ms)
        unencrypted = getattr(self.voice, "frames_without_e2ee", None)
        if isinstance(unencrypted, int) and isinstance(before["unencrypted"], int):
            report["unencrypted_frames"] = unencrypted - before["unencrypted"]
        cpu_before, cpu_after = before["cpu"], cpu_stats()
        if cpu_before and cpu_after:
            report["throttled_periods"] = cpu_after["throttled_periods"] - cpu_before["throttled_periods"]
            seconds = time.monotonic() - before["at"]
            if cpu_before.get("used_ms") is not None and cpu_after.get("used_ms") is not None and seconds > 0:
                # The whole container's CPU while the song played, in % of one core (the free plan allows 15).
                used = cpu_after["used_ms"] - cpu_before["used_ms"]
                report["cpu_percent"] = round(used / (seconds * 10), 1)
                report["cpu_ms"] = self._cpu_by_process(before["processes"], used, ffmpeg_ms)
        return report

    def _cpu_by_process(self, before: dict[str, int | None], total: int, ffmpeg_ms: int | None) -> dict[str, int]:
        """Who used the CPU during the song, in ms: the bot, the helper (with its JavaScript runtime),
        wireproxy, FFmpeg, and "other" for the rest (finished processes such as a lookup's runtime)."""
        after = self._process_cpu()
        out: dict[str, int] = {}
        for name, start in before.items():
            end = after.get(name)
            if start is not None and end is not None and end >= start:  # a restarted process starts over
                out[name] = end - start
        if ffmpeg_ms is not None:
            out["ffmpeg"] = ffmpeg_ms
        out["other"] = max(0, total - sum(out.values()))
        return out

    async def _pause_before_retry(self) -> bool:
        """YouTube didn't answer: say so on the card and give it a moment. False if skipped or stopped meanwhile."""
        self.loading, self.loading_text = True, LOADING_RETRY
        await self._update_panel()
        deadline = time.monotonic() + NO_ANSWER_RETRY_SECONDS
        try:
            while time.monotonic() < deadline:
                if self._skip or self.closed:
                    return False
                await asyncio.sleep(0.25)
        finally:
            self.loading = False
        return not (self._skip or self.closed)

    async def _encryption_ready(self) -> None:
        """Give Discord's voice encryption a moment to finish setting up before the first frame goes out."""
        conn = getattr(self.voice, "_connection", None)
        deadline = time.monotonic() + ENCRYPTION_WAIT_SECONDS
        while getattr(conn, "dave_protocol_version", 0) and not getattr(conn, "can_encrypt", True):
            if self.closed or time.monotonic() >= deadline:
                return  # play anyway: the counters in /healthz show what listeners lost
            await asyncio.sleep(0.05)

    async def _voice_back(self) -> bool:
        """Whether the voice connection is up, giving discord.py a moment to reconnect a dropped one.

        Before, a song whose audio was found while the connection was down was dropped without a word, and
        so was each following song until the connection came back.
        """
        deadline = time.monotonic() + VOICE_RECONNECT_SECONDS
        while self.voice is not None and not self.voice.is_connected():
            if self.closed or time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.5)
        return self.voice is not None and not self.closed

    async def _failed(self, track: Track, exc: BaseException | None) -> None:
        if isinstance(exc, TunnelNotReady):
            # Every song would wait for the tunnel the same way. YouTube refused nothing, so say what it is.
            self._failures = MAX_FAILURES_IN_A_ROW
            self._stop_reason = f"Stopped: {exc}"
            self.manager.last_problem = f"{time.strftime('%Y-%m-%d %H:%M:%S')} UTC: {exc}"[:300]
            note("tunnel not ready", str(exc))
            return
        if isinstance(exc, BotCheckError):
            # Every other song would fail the same way, so stop instead of skipping through the queue.
            self._failures = MAX_FAILURES_IN_A_ROW
            self._stop_reason = (
                "Stopped: YouTube is refusing this server right now, so no song can play. "
                "Try `/play` again in a few minutes."
            )
            self.manager.last_problem = f"{time.strftime('%Y-%m-%d %H:%M:%S')} UTC: {exc}"[:300]
            note("youtube refused", str(exc))
            log.warning("YouTube refused the server in guild %s: %s", self.guild.id, exc)
            return
        self._failures += 1
        self._skip = True  # never loop a song that cannot play
        self.manager.last_problem = f"{time.strftime('%Y-%m-%d %H:%M:%S')} UTC: {exc}"[:300]
        note("skipped", str(exc))
        log.info("Skipping %r in guild %s: %s", track.label, self.guild.id, exc)
        await self._notice(f"⚠️ Skipped **{discord.utils.escape_markdown(track.label)}**: {exc}")

    async def _tick(self) -> None:
        """Prepare the songs ahead once this one is under way, and refresh the progress bar."""
        await asyncio.sleep(PREFETCH_AFTER_SECONDS)
        self._start_prefetch()
        while True:
            await asyncio.sleep(PANEL_REFRESH_SECONDS)
            self._start_prefetch()  # the queue may have changed (added, removed, shuffled)
            if not self.paused:
                await self._update_panel()

    # ------------------------------------------------------------ finding audio

    async def _ensure_artwork(self, track: Track) -> None:
        """A Spotify playlist song's own cover (the playlist lists none), from Spotify's oEmbed.

        Never waited on for long: the shared HTTP client retries a slow or rate-limited Spotify for
        minutes, and this used to run before the song's card and audio lookup, holding up both.
        """
        if not track.artwork and track.source == "Spotify" and track.url:
            with contextlib.suppress(asyncio.TimeoutError):
                cover = await asyncio.wait_for(spotify_track_artwork(self.manager.http, track.url), ARTWORK_WAIT_SECONDS)
                if cover:  # replaces the YouTube thumbnail used until it came
                    track.artwork = cover

    async def _fetch(self, track: Track) -> tuple[Stream, float]:
        # The cover is looked up alongside the audio; only the banner needs it, so a song that is being
        # waited for doesn't wait for it (it used to, up to 5 s when Spotify was slow).
        artwork = asyncio.create_task(self._ensure_artwork(track))
        artwork.add_done_callback(_ignore_result)
        try:
            stream = await find_stream(track)
        except BaseException:
            artwork.cancel()
            raise
        track.played_via = stream.via
        track.artwork = track.artwork or stream.artwork  # until Spotify's cover arrives
        if BACKGROUND.get():
            await asyncio.wait({artwork})
            await self._prepare_banner(track)  # preparing the next song: the banner is part of the job
        else:
            self._banner_later(track, artwork)  # a song is waiting for this: it starts now, the banner follows
        return stream, time.monotonic()

    def _banner_later(self, track: Track, artwork: asyncio.Task | None = None) -> None:
        """Draw the banner after the song has started, in the rationed helper, and add it to the card.

        Drawn before the song (downloading the artwork, then Pillow), it held every song that wasn't
        prepared in advance back by a second or two; drawn in the bot beside the audio, it would stutter.
        """

        async def draw() -> None:
            BACKGROUND.set(True)  # this task only
            if artwork is not None:
                await asyncio.wait({artwork})  # Spotify's cover, when it is one of its playlist songs
            await self._prepare_banner(track)
            if track.banner is not None and self.queue.current is track and not self.closed:
                await self._update_panel()

        task = asyncio.create_task(draw(), name=f"music-banner-{self.guild.id}")
        task.add_done_callback(_ignore_result)
        self._banner_tasks.add(task)
        task.add_done_callback(self._banner_tasks.discard)

    async def _prepare_banner(self, track: Track) -> None:
        """Draw the song's banner once (in the rationed helper when this is the next song)."""
        if track.banner is not None:
            return
        collection_art = track.collection.artwork if track.collection else None
        try:
            track.banner = await make_banner(track.artwork, collection_art, banner_text(track))
        except Exception as exc:  # the card works without a banner: title and artist as text
            log.info("No banner for %r: %s", track.label, exc)

    async def _background_fetch(self, track: Track) -> tuple[Stream, float]:
        # This task's yt-dlp calls go to the rationed helper process, so the song that is
        # playing keeps its CPU (on Render's 0.15 core, doing this in the bot made it stutter).
        BACKGROUND.set(True)
        return await self._fetch(track)

    def _start_prefetch(self) -> None:
        """Prepare the songs ahead in the helper, one at a time and nearest first: the helper does one lookup
        at a time anyway, and the next song matters most. Each finished one starts the one after it."""
        if self.closed:
            return
        ahead = self.queue.peek_ahead(PREFETCH_AHEAD)
        keep = {track.uid for track in ahead}
        for uid in [u for u in self._prefetch if u not in keep]:
            self._prefetch.pop(uid).cancel()
        for track in ahead:
            task = self._prefetch.get(track.uid)
            if task is None:
                task = asyncio.create_task(self._background_fetch(track))
                task.add_done_callback(_ignore_result)
                task.add_done_callback(lambda _done: self._start_prefetch())
                self._prefetch[track.uid] = task
                return
            if not task.done():
                return

    async def _stream_for(self, track: Track, *, fresh: bool = False) -> Stream:
        task = self._prefetch.pop(track.uid, None)
        stream = None
        if task is not None and not fresh and not task.cancelled():
            try:
                stream, fetched_at = await task
                if time.monotonic() - fetched_at > STREAM_MAX_AGE_SECONDS:
                    stream = None
            except SourceError:
                stream = None  # try once more below
        elif task is not None:
            task.cancel()
        if stream is None:
            stream, _ = await self._fetch(track)
        if self.loading_text == LOADING_FINDING and stream.available_at and stream.available_at - time.time() > 1:
            self.loading_text = LOADING_STARTING  # found; YouTube's link needs a few more seconds
            await self._update_panel()
        await wait_until_ready(stream)
        return stream

    async def _explain_wait(self) -> None:
        """A lookup taking a while: if it is waiting for the WARP tunnel, say so on the card."""
        waiting = tunnel_expected() and current_exit() is None
        text = LOADING_TUNNEL if waiting else (LOADING_FINDING if self.loading_text == LOADING_TUNNEL else None)
        if text and text != self.loading_text:
            self.loading_text = text
            await self._update_panel()

    def _prepared(self, track: Track) -> bool:
        task = self._prefetch.get(track.uid)
        return task is not None and task.done() and not task.cancelled() and task.exception() is None

    # ------------------------------------------------------------ the card

    async def _post_panel(self) -> None:
        """Show the card for a new song without notifying anyone.

        A fresh card for every song notified the channel each time. Now the card is edited in place
        while it is still the newest message in its channel (an edit notifies nobody). When people have
        written since, it moves back to the bottom as a silent message (no push or desktop notification)
        and the old one is removed.
        """
        if self.channel is None or self.queue.current is None:
            return
        track = self.queue.current
        files = [discord.File(io.BytesIO(track.banner), filename=CARD_FILENAME)] if track.banner else []
        view = self.render(banner=bool(files))
        old = self.panel
        if old is not None and await self._card_is_newest(old):
            try:
                await old.edit(view=view, attachments=files, allowed_mentions=NO_MENTIONS)
                self._banner_on_panel = bool(files)
                return
            except discord.HTTPException as exc:  # deleted meanwhile, for example: post a new one
                log.debug("Music card edit failed, posting a new one: %s", exc)
                files = [discord.File(io.BytesIO(track.banner), filename=CARD_FILENAME)] if track.banner else []
        self.panel = None
        if old is not None:
            with contextlib.suppress(discord.HTTPException):
                await old.delete()
        try:
            self.panel = await self.channel.send(view=view, files=files, allowed_mentions=NO_MENTIONS, silent=True)
            self._banner_on_panel = bool(files)
        except discord.HTTPException as exc:
            log.warning("Cannot post the music card in guild %s: %s", self.guild.id, exc)

    async def _card_is_newest(self, card: discord.Message) -> bool:
        """Whether nothing was written in the channel after the card.

        One small request per song: the bot doesn't receive message events, which would cost CPU the
        audio needs. Without the right to read history it keeps editing the card where it is.
        """
        history = getattr(self.channel, "history", None)
        if history is None:
            return False
        try:
            async for newest in history(limit=1):
                return newest.id == card.id
        except discord.HTTPException:
            return True
        return False

    async def _update_panel(self) -> None:
        if self.panel is None or self.queue.current is None:
            return
        track = self.queue.current
        try:
            if track.banner and not self._banner_on_panel:  # the banner became ready: add it
                banner = discord.File(io.BytesIO(track.banner), filename=CARD_FILENAME)
                await self.panel.edit(view=self.render(banner=True), attachments=[banner],
                                      allowed_mentions=NO_MENTIONS)
                self._banner_on_panel = True
            else:
                await self.panel.edit(view=self.render(), allowed_mentions=NO_MENTIONS)
        except discord.NotFound:
            self.panel = None
        except discord.HTTPException as exc:
            log.debug("Music card update failed: %s", exc)

    async def refresh_panel(self) -> None:
        await self._update_panel()

    async def _show_finished(self, message: str | None) -> None:
        if self.panel is None:
            return
        try:
            if message:
                await self.panel.edit(view=finished_card(message), attachments=[])
                self._banner_on_panel = False
            else:
                await self.panel.delete()
        except discord.HTTPException:
            pass
        if self.closed or not message:
            self.panel = None

    async def _notice(self, text: str) -> None:
        if self.channel is None:
            return
        try:
            await self.channel.send(text[:1900], delete_after=NOTICE_SECONDS, allowed_mentions=NO_MENTIONS, silent=True)
        except discord.HTTPException:
            pass


class MusicManager:
    """All music players of the bot, one per server."""

    def __init__(self, bot: commands.Bot, http: HttpClient, *, idle_minutes: float = 5) -> None:
        self.bot = bot
        self.http = http
        self.resolver = MusicResolver(http)
        self.players: dict[int, GuildPlayer] = {}
        self.idle_seconds = max(30.0, idle_minutes * 60)
        self.voice_log = VoiceLog.install()
        self.self_test: dict[str, Any] = {"ok": None, "status": "waiting"}
        self.last_problem: str | None = None
        self._self_test_task: asyncio.Task | None = None
        self._helper_watch: asyncio.Task | None = None
        self._helper_warm: asyncio.Task | None = None
        self._gc_task: asyncio.Task | None = None
        self.gc_pauses = watch_gc()

    def start_worker(self, warm_after: float = HELPER_WARM_AFTER_SECONDS) -> None:
        """Set up the helper for background yt-dlp work (Linux/macOS; on Windows it stays in the bot).

        Its process starts `warm_after` seconds later, once the restart's first rush (connecting,
        the tunnel, the feed syncs) is over and before anyone is likely to listen; a /play before
        then starts it at once (_wake_helper).
        """
        if not worker_supported() or get_worker() is not None:
            return
        set_worker(ExtractWorker(self._audio_playing))

        async def warm_up() -> None:
            await asyncio.sleep(warm_after)
            self._wake_helper()

        self._helper_warm = asyncio.create_task(warm_up(), name="extract-worker-warm-up")
        self._helper_watch = asyncio.create_task(self._park_idle_helper(), name="extract-worker-idle")

    @staticmethod
    def _memory_tight() -> bool:
        container = memory_stats()
        if not container or not container.get("limit_mb"):
            return False  # unknown (local runs): keep it
        return container["anon_mb"] >= HELPER_PARK_ABOVE * container["limit_mb"]

    async def _park_idle_helper(self) -> None:
        idle_since: float | None = None
        while True:
            await asyncio.sleep(HELPER_CHECK_SECONDS)
            worker = get_worker()
            if worker is None or self.players or not worker.idle or not self._memory_tight():
                idle_since = None
                continue
            idle_since = idle_since or time.monotonic()
            if time.monotonic() - idle_since >= HELPER_IDLE_SECONDS and await worker.park():
                log.info("No music for %d minutes: parked the yt-dlp helper process", HELPER_IDLE_SECONDS // 60)
                idle_since = None

    def _wake_helper(self) -> None:
        """Start the helper's process now if it isn't running (after boot, or a /play while parked or not yet up)."""
        worker = get_worker()
        if worker is not None and worker.pid is None:

            async def wake() -> None:
                with contextlib.suppress(Exception):
                    await worker.ping()

            asyncio.create_task(wake(), name="extract-worker-wake")

    def _audio_playing(self) -> bool:
        return any(p.voice is not None and p.voice.is_playing() for p in list(self.players.values()))

    async def resolve(self, query: str) -> Resolved:
        """Turn what someone typed into /play into tracks.

        While music plays, its yt-dlp lookups (a song name, a YouTube link) run in the rationed helper
        like the next song's, not in the bot beside the audio thread. The reply then takes a few seconds
        longer; the audio keeps its CPU. With nothing playing they run in the bot at full speed.
        """
        if not self._audio_playing():
            return await self.resolver.resolve(query)

        async def rationed() -> Resolved:
            BACKGROUND.set(True)  # this task only
            return await self.resolver.resolve(query)

        return await asyncio.create_task(rationed())

    def start_warp(self, state_dir) -> None:
        """Start the WARP tunnel for YouTube in the background (skipped when the tools are missing)."""
        start_tunnel(state_dir)

    def start_gc_settle(self, delay: float = GC_SETTLE_SECONDS) -> None:
        """Once the restart has settled, freeze what it created so later garbage collections stay short.

        What is alive by then (modules, discord.py's caches, yt-dlp) lives as long as the bot, yet every
        full collection walks through all of it again, holding up every thread, the audio one included.
        A song in the first minutes after the 5 Dec restart stalled for 2.7 s; long collections are one
        likely cause (`gc` in /healthz shows how long they take). gc.freeze() moves those objects out of
        the collector's way. A collection runs first, only while no music plays, so garbage isn't kept.
        """

        async def run() -> None:
            await asyncio.sleep(delay)
            if not self._audio_playing():
                gc.collect()
            gc.freeze()
            log.info("Froze %d long-lived objects out of the garbage collector's way", gc.get_freeze_count())

        self._gc_task = asyncio.create_task(run(), name="gc-settle")

    def start_self_test(self, delay: float = 90) -> None:
        async def run() -> None:
            await asyncio.sleep(delay)  # let Discord connect and the first syncs run
            if self.players:
                # Music is already in use: its songs show whether YouTube works, and a test lookup now
                # would only compete with them for the CPU (on 5 Dec it held a first song up).
                self.self_test = {"ok": None, "status": "skipped: music was already in use"}
                return
            self.self_test = {"ok": None, "status": "running"}
            self.self_test = await check_playback()
            log.info("Music self-test: %s", self.self_test)

        self._self_test_task = asyncio.create_task(run(), name="music-self-test")

    def health(self) -> dict[str, Any]:
        """Non-secret music status for /healthz."""
        try:
            has_ffmpeg = bool(ffmpeg_path())
        except SourceError:
            has_ffmpeg = False
        return {
            "players": len(self.players),
            "ffmpeg": has_ffmpeg,
            "js_runtime": deno_path() is not None,
            "self_test": self.self_test,
            "last_problem": self.last_problem,
            "warp": tunnel_status(),
            "youtube": {**YOUTUBE.health(), "last_refusal": without_ids(YOUTUBE.last_error)},
            "sessions": [player.diagnostics() for player in self.players.values()],
            "voice_log": list(self.voice_log.lines),
            "recent_problems": recent(),
            "recent_songs": recent_songs(),
            "cpu": cpu_stats(),
            "memory": self.memory(),
            "gc": self.gc_pauses.health(),
            "lookups": {"in_bot": RUNS["bot"], "in_helper": RUNS["helper"]},
            "helper": get_worker().health() if get_worker() else {"running": False},
            "card": {"hindi_text_shaping": shaping_available()},
        }

    def memory(self) -> dict[str, Any]:
        """The container's memory against the 512 MB limit, and what each of its processes holds (Linux)."""
        worker = get_worker()
        ffmpeg = [process_memory_mb(getattr(p._ffmpeg, "pid", None)) for p in list(self.players.values())]
        return {
            "container": memory_stats(),
            "processes_mb": {
                "bot": process_memory_mb(os.getpid()),
                "helper": process_memory_mb(worker.pid) if worker else None,
                "wireproxy": process_memory_mb(tunnel_pid()),
                "ffmpeg": sum(mb for mb in ffmpeg if mb) or None,
            },
        }

    def get(self, guild_id: int | None) -> GuildPlayer | None:
        player = self.players.get(guild_id) if guild_id else None
        return player if player and not player.closed else None

    def get_or_create(self, guild: discord.Guild) -> GuildPlayer:
        player = self.get(guild.id)
        if player is None:
            player = self.players[guild.id] = GuildPlayer(self, guild)
            self._wake_helper()
            self._check_tunnel()
        return player

    def _check_tunnel(self) -> None:
        """A listening session starts: make sure the tunnel carries traffic while the playlist is read.

        After a quiet spell the tunnel can be dead (14 hours on 5 Dec), and the first song's lookup then
        stalled before that was noticed: 30.7 s to start. Checked now, alongside reading the link, a dead
        tunnel is already restarting when the lookup needs it. (At most one check a minute, see recheck.)
        """
        if tunnel_expected():
            task = asyncio.create_task(recheck_tunnel("a listening session started"), name="warp-check")
            task.add_done_callback(_ignore_result)

    async def stop(self, guild_id: int, message: str | None) -> bool:
        player = self.players.pop(guild_id, None)
        if player is None:
            return False
        await player.close(message)
        return True

    async def close_all(self, message: str) -> None:
        for task in (self._self_test_task, self._helper_watch, self._helper_warm, self._gc_task):
            if task and not task.done():
                task.cancel()
        for guild_id in list(self.players):
            await self.stop(guild_id, message)
        await stop_tunnel()
        worker = get_worker()
        if worker is not None:
            await worker.stop()
            set_worker(None)

    async def handle_button(self, interaction: discord.Interaction, key: str) -> None:
        """Clicks on the Now Playing card. Only listeners in the bot's voice channel may change playback."""
        player = self.get(interaction.guild_id)
        if player is None or player.queue.current is None:
            await interaction.response.send_message("Nothing is playing right now. Start something with `/play`.", ephemeral=True)
            return
        if key == "queue":
            await send_pages(interaction, queue_pages(player.queue, player.elapsed), empty_message="The queue is empty.")
            return
        if not player.listening(interaction.user):
            channel = player.voice_channel
            where = channel.mention if channel else "the voice channel"
            await interaction.response.send_message(f"Join {where} to control the music.", ephemeral=True)
            return

        if key == "stop":
            await interaction.response.defer()
            await self.stop(player.guild.id, f"Stopped by {interaction.user.display_name}.")
            return
        if key == "skip":
            await interaction.response.defer()
            player.skip()
            return
        if key == "pause":
            player.toggle_pause()
        elif key == "loop":
            player.queue.cycle_loop()
        elif key == "shuffle":
            player.queue.shuffle()

        on_card = interaction.message is not None and player.panel is not None and interaction.message.id == player.panel.id
        if on_card:
            await interaction.response.edit_message(view=player.render())
        else:
            await interaction.response.defer()
            await player.refresh_panel()
