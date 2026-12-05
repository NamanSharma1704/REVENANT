"""Music queue, audio matching, the Now Playing card and the playback loop (with a fake voice connection)."""

import asyncio
import shlex
import time
from types import SimpleNamespace

import discord
import pytest

from gamebot.http import SourceError
from gamebot.music import audio
from gamebot.music import player as player_mod
from gamebot.music.models import Collection, Resolved, Stream, Track
from gamebot.music.player import MusicManager
from gamebot.music.queue import MusicQueue
from gamebot.music.ytdl import BotCheckError
from gamebot.music.views import MUSIC_COLOR
from gamebot.music.views import (
    ControlButton,
    added_embed,
    finished_card,
    fmt_duration,
    player_card,
    progress_bar,
    queue_pages,
)


def card_parts(view):
    """Texts, media URLs and buttons inside a player card (a Components V2 layout)."""
    texts, media, buttons = [], [], []

    def walk(item):
        if isinstance(item, discord.ui.TextDisplay):
            texts.append(item.content)
        elif isinstance(item, discord.ui.MediaGallery):
            media.extend(i.media.url for i in item.items)
        elif isinstance(item, ControlButton):
            buttons.append(item.item)
        for child in getattr(item, "children", []):
            walk(child)

    for item in view.children:
        walk(item)
    return "\n".join(texts), media, buttons


def _tracks(*names, duration=200.0):
    return [Track(title=n, artist="Artist", duration=duration) for n in names]


# ------------------------------------------------------------------ queue

def test_queue_plays_in_order_and_loops():
    q = MusicQueue()
    assert q.add(_tracks("a", "b", "c")) == (3, 1)
    assert q.advance().title == "a" and q.peek().title == "b"
    q.loop = "track"
    assert q.peek().title == "a" and q.advance().title == "a"  # same song again
    assert q.advance(skipped=True).title == "b"  # skipping leaves a looped song
    q.loop = "queue"
    assert q.advance().title == "c" and [t.title for t in q.upcoming] == ["b"]  # b went to the back
    assert q.advance().title == "b"


def test_queue_ends_and_limits():
    q = MusicQueue(limit=3)
    assert q.add(_tracks("a", "b", "c", "d")) == (3, 1)
    assert q.remove(2).title == "b" and q.remove(9) is None
    q.advance(), q.advance()
    assert q.advance() is None and q.current is None
    assert [q.cycle_loop() for _ in range(3)] == ["track", "queue", "off"]


def test_queue_gives_each_track_a_unique_id():
    q = MusicQueue()
    q.add(_tracks("a", "a"))
    assert len({t.uid for t in q.upcoming}) == 2


# ------------------------------------------------------------------ matching

def test_original_recording_beats_live_and_slowed_versions():
    track = Track(title="Kesariya", artist="Arijit Singh", duration=268)
    candidates = [
        {"title": "Kesariya (Slowed + Reverb) | Arijit Singh", "uploader": "Lofi", "duration": 330},
        {"title": "Kesariya Live in Concert", "uploader": "Arijit Singh", "duration": 410},
        {"title": "Kesariya - Brahmastra | Arijit Singh", "uploader": "Sony Music India", "duration": 269},
    ]
    best = max(candidates, key=lambda e: audio.score_candidate(track, e))
    assert best["duration"] == 269


def test_live_version_is_fine_when_asked_for():
    track = Track(title="Numb (Live)", artist="Linkin Park", duration=200)
    live = {"title": "Linkin Park - Numb (Live)", "uploader": "Linkin Park", "duration": 201}
    studio = {"title": "Linkin Park - Numb", "uploader": "Linkin Park", "duration": 187}
    assert audio.score_candidate(track, live) > audio.score_candidate(track, studio)


def test_official_audio_wins_when_only_the_title_can_decide():
    """Tidal songs have no length. The film name in the request must not favour an upload that copies it."""
    track = Track(title='Kesariya (From "Brahmastra")', artist="Arijit Singh")
    official = {"title": "Kesariya - Arijit Singh (Official Audio)", "uploader": "Sony Music India"}
    copycat = {"title": "Kesariya From Brahmastra | Full Song | Arijit Singh", "uploader": "Filmi Songs"}
    assert audio.score_candidate(track, official) > audio.score_candidate(track, copycat)


def test_the_requested_version_still_beats_the_plain_one_at_equal_length():
    track = Track(title="Numb (Live)", artist="Linkin Park", duration=200)
    live = {"title": "Linkin Park - Numb (Live)", "uploader": "Linkin Park", "duration": 200}
    studio = {"title": "Linkin Park - Numb", "uploader": "Linkin Park", "duration": 200}
    assert audio.score_candidate(track, live) > audio.score_candidate(track, studio)


def test_non_latin_titles_still_match():
    assert audio.words("केसरिया (Kesariya)") == "केसरिया kesariya"
    track = Track(title="केसरिया", artist="अरिजीत सिंह", duration=268)
    hit = {"title": "केसरिया | अरिजीत सिंह", "uploader": "T-Series", "duration": 268}
    miss = {"title": "Tum Hi Ho", "uploader": "T-Series", "duration": 262}
    assert audio.score_candidate(track, hit) > audio.score_candidate(track, miss)


def test_stream_keeps_youtube_wait_and_opus_passthrough():
    info = {"url": "https://rr1.googlevideo.com/x", "acodec": "opus", "ext": "webm", "available_at": 1800000000,
            "http_headers": {"User-Agent": "Mozilla/5.0 (X11)"}, "duration": 213}
    stream = audio.stream_from_info(info, "YouTube")
    assert stream.is_opus and stream.available_at == 1800000000
    opts = audio.ffmpeg_options(stream)
    assert opts["codec"] == "copy"
    args = shlex.split(opts["before_options"])  # how discord.py splits it
    assert args[args.index("-headers") + 1] == "User-Agent: Mozilla/5.0 (X11)\r\n"
    mp3 = audio.stream_from_info({"url": "https://x/y.mp3", "acodec": "mp3", "ext": "mp3"}, "SoundCloud")
    assert not mp3.is_opus and audio.ffmpeg_options(mp3)["codec"] is None


async def test_wait_until_ready_waits_for_youtube(monkeypatch):
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(audio.asyncio, "sleep", fake_sleep)
    await audio.wait_until_ready(Stream(url="u", available_at=time.time() + 5))
    await audio.wait_until_ready(Stream(url="u", available_at=time.time() - 5))
    await audio.wait_until_ready(Stream(url="u"))
    assert len(slept) == 1 and 4.5 < slept[0] <= 5.5


# ------------------------------------------------------------------ the card

def test_time_and_progress_bar():
    assert fmt_duration(65) == "1:05" and fmt_duration(3725) == "1:02:05" and fmt_duration(None) == "?:??"
    bar = progress_bar(60, 240, width=8)
    assert bar.startswith("`1:00`") and bar.endswith("`4:00`") and "━━●" in bar
    assert "LIVE" in progress_bar(30, None)


def _song_from_playlist():
    playlist = Collection(name="Today's Top Hits", source="Spotify", url="https://open.spotify.com/playlist/x",
                          artwork="https://i.scdn.co/playlist.jpg", total=50)
    return Track(title="Song", artist="Singer", duration=200, artwork="https://i.scdn.co/song.jpg",
                 url="https://open.spotify.com/track/1", source="Spotify", collection=playlist, position=3,
                 requester_id=42, played_via="YouTube")


def test_player_card_is_one_landscape_box():
    track = _song_from_playlist()
    view = player_card(track, elapsed=50, paused=False, loop="queue", up_next=Track(title="Next"),
                       queue_count=4, queue_seconds=800, banner=True)
    [box] = view.children
    assert isinstance(box, discord.ui.Container) and box.accent_colour.value == MUSIC_COLOR.value
    text, media, buttons = card_parts(view)
    assert media == ["attachment://nowplaying.jpg"]  # the banner carries title, artist, artwork and playlist cover
    assert "Song" not in text.split("Up next")[0]  # so the title isn't repeated as text
    assert "`0:50`" in text and "`3:20`" in text and "Up next **Next**" in text
    assert "4 songs" in text and "Looping the queue" in text and "<@42>" in text
    assert "[Open in Spotify](https://open.spotify.com/track/1)" in text
    assert [b.custom_id for b in buttons] == ["music:shuffle", "music:pause", "music:skip", "music:loop", "music:stop", "music:queue"]


def test_player_card_without_banner_writes_the_title():
    track = _song_from_playlist()
    text, media, _ = card_parts(player_card(track, elapsed=0, paused=False, loop="off", up_next=None,
                                            queue_count=0, queue_seconds=0, loading=True))
    assert media == [] and "### [Song](https://open.spotify.com/track/1)" in text
    assert "by **Singer** · Spotify · audio from YouTube" in text and "Today's Top Hits · 3 of 50" in text
    assert "Starting" in text and "Nothing up next" in text


def test_titles_the_fonts_cannot_draw_go_in_the_text():
    track = Track(title="\u5922\u3067\u3082", artist="Artist", duration=100, url="https://youtu.be/x")
    text, media, _ = card_parts(player_card(track, elapsed=0, paused=False, loop="off", up_next=None,
                                            queue_count=0, queue_seconds=0, banner=True))
    assert media and "### [\u5922\u3067\u3082](https://youtu.be/x)" in text


def test_paused_card_and_finished_card():
    track = _song_from_playlist()
    text, _, buttons = card_parts(player_card(track, elapsed=10, paused=True, loop="track", up_next=None,
                                              queue_count=0, queue_seconds=0, banner=True))
    pause = next(b for b in buttons if b.custom_id == "music:pause")
    loop = next(b for b in buttons if b.custom_id == "music:loop")
    assert "Paused" in text and str(pause.emoji) == "\u25b6" and loop.label == "Song"
    finished, media, buttons = card_parts(finished_card("Queue finished."))
    assert "Queue finished." in finished and media == [] and buttons == []


async def test_player_buttons_work_after_a_restart():
    import re

    button = ControlButton("skip")
    match = re.fullmatch(ControlButton.__discord_ui_compiled_template__, "music:skip")
    rebuilt = await ControlButton.from_custom_id(None, button.item, match)
    assert rebuilt.key == "skip" and rebuilt.item.custom_id == "music:skip"
    assert re.fullmatch(ControlButton.__discord_ui_compiled_template__, "music:nonsense") is None


def test_banner_draws_landscape_jpeg():
    from io import BytesIO

    from PIL import Image

    from gamebot.music.card import CardText, render_card

    art = BytesIO()
    Image.new("RGB", (600, 600), (200, 40, 90)).save(art, "JPEG")
    jpeg = render_card(art.getvalue(), CardText("17", "ansh", "Apple Music", "NeoBEATS \u00b7 21 of 300"), art.getvalue())
    image = Image.open(BytesIO(jpeg))
    assert image.format == "JPEG" and image.size == (1200, 400) and len(jpeg) < 300_000
    assert Image.open(BytesIO(render_card(None, CardText("x", None, "YouTube")))).size == (1200, 400)  # no artwork


def test_added_card_shows_playlist_cover_big():
    playlist = Collection(name="Mix", source="YouTube", artwork="https://i.ytimg.com/cover.jpg", total=120)
    resolved = Resolved(tracks=_tracks("a", "b", "c", duration=100), collection=playlist, note="Only the first 100 tracks were added.")
    embed = added_embed(resolved, 3, 1, starts_now=True)
    assert embed.image.url == playlist.artwork and "**3** songs" in embed.description and "playing now" in embed.description
    single = added_embed(Resolved(tracks=[Track(title="x", artwork="https://a.jpg")]), 1, 4, starts_now=False)
    assert single.thumbnail.url == "https://a.jpg" and "#4" in single.author.name


def test_queue_pages_list_ten_per_page():
    q = MusicQueue()
    q.add(_tracks(*[f"song {i}" for i in range(25)]))
    q.advance()
    pages = queue_pages(q, elapsed=20)
    assert len(pages) == 3 and "Now playing" in pages[0][0].description
    assert pages[0][0].description.count("\n`") == 10 and "page 3 of 3" in pages[2][0].footer.text
    assert queue_pages(MusicQueue(), 0) == []


# ------------------------------------------------------------------ playback loop with a fake voice connection

class FakeMessage:
    def __init__(self, channel, kwargs):
        self.channel, self.kwargs, self.id, self.deleted, self.edits = channel, kwargs, len(channel.sent) + 1, False, []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        return self

    async def delete(self):
        self.deleted = True


class FakeChannel:
    id = 10
    mention = "#music"

    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kwargs):
        message = FakeMessage(self, {"content": content, **kwargs})
        self.sent.append(message)
        return message


class FakeVoice:
    def __init__(self, play_seconds=0.05):
        self.played, self.playing, self.paused_, self.play_seconds = [], False, False, play_seconds
        self.channel = SimpleNamespace(id=5, voice_states={}, mention="#voice")
        self.disconnected = False

    def is_connected(self):
        return not self.disconnected

    def is_playing(self):
        return self.playing

    def is_paused(self):
        return self.paused_

    def play(self, source, after):
        self.played.append(source.url)
        self.playing = True
        self._after = after
        self._timer = asyncio.get_running_loop().call_later(self.play_seconds, self.stop)

    def stop(self):
        if self.playing:
            self.playing = False
            self._timer.cancel()
            self._after(None)

    def pause(self):
        self.paused_ = True

    def resume(self):
        self.paused_ = False

    async def disconnect(self, force=False):
        self.disconnected = True


@pytest.fixture
def fake_audio(monkeypatch):
    found = []

    async def fake_find(track):
        found.append(track.title)
        if track.title == "broken":
            raise SourceError("no match")
        if track.title == "refused":
            raise BotCheckError("YouTube is refusing this server right now")
        return Stream(url=f"stream:{track.title}", via="YouTube", duration=track.duration)

    monkeypatch.setattr(player_mod, "find_stream", fake_find)
    monkeypatch.setattr(player_mod, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(player_mod.discord, "FFmpegOpusAudio", lambda url, **kw: SimpleNamespace(url=url, cleanup=lambda: None))
    return found


def _player(voice):
    guild = SimpleNamespace(id=1, voice_client=None, me=SimpleNamespace(id=99), get_member=lambda uid: None)
    manager = MusicManager(bot=SimpleNamespace(), http=SimpleNamespace())
    player = manager.get_or_create(guild)
    player.voice, player.channel = voice, FakeChannel()
    return manager, player


async def _until(condition, timeout=3.0):
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.01)


async def test_songs_play_in_order_with_one_card_each(fake_audio):
    voice = FakeVoice()
    manager, player = _player(voice)
    player.queue.add(_tracks("one", "two", duration=5))
    player.ensure_running()
    await _until(lambda: len(voice.played) == 2 and player.queue.current is None)
    assert voice.played == ["stream:one", "stream:two"]
    cards = player.channel.sent
    assert len(cards) == 2 and cards[0].deleted and not cards[1].deleted
    await _until(lambda: any("Queue finished" in card_parts(e["view"])[0] for e in cards[1].edits if e.get("view")))
    await manager.stop(1, "bye")
    assert voice.disconnected and manager.get(1) is None


async def test_unplayable_song_is_skipped_once_with_a_notice(fake_audio):
    voice = FakeVoice()
    manager, player = _player(voice)
    player.queue.add(_tracks("broken", "fine", duration=5))
    player.queue.loop = "track"  # a broken song must not loop forever
    player.ensure_running()
    await _until(lambda: "stream:fine" in voice.played)
    assert fake_audio.count("broken") == 1
    assert any("Skipped **broken" in (m.kwargs["content"] or "") for m in player.channel.sent)
    await manager.stop(1, None)


async def test_youtube_refusing_the_server_stops_instead_of_skipping_everything(fake_audio):
    voice = FakeVoice()
    manager, player = _player(voice)
    player.queue.add(_tracks("refused", "next", "third", duration=5))
    player.ensure_running()
    await _until(lambda: manager.get(1) is None)
    assert fake_audio == ["refused"] and voice.played == []  # the rest of the queue was not tried one by one
    card = player.channel.sent[0]
    assert "refusing this server" in card_parts(card.edits[-1]["view"])[0]
    assert voice.disconnected


async def test_skip_and_pause_controls(fake_audio):
    voice = FakeVoice(play_seconds=30)
    manager, player = _player(voice)
    player.queue.add(_tracks("long", "next", duration=300))
    player.ensure_running()
    await _until(lambda: voice.played == ["stream:long"])
    assert player.toggle_pause() is True and player.paused
    await asyncio.sleep(0.05)
    frozen = player.elapsed
    await asyncio.sleep(0.05)
    assert player.elapsed == frozen  # the clock stops while paused
    assert player.toggle_pause() is False
    player.skip()
    await _until(lambda: voice.played == ["stream:long", "stream:next"])
    await manager.stop(1, None)


async def test_buttons_need_listeners_in_the_voice_channel(fake_audio):
    voice = FakeVoice(play_seconds=30)
    manager, player = _player(voice)
    player.queue.add(_tracks("song", duration=300))
    player.ensure_running()
    await _until(lambda: voice.played)

    sent = []
    response = SimpleNamespace(
        send_message=lambda content=None, **k: _record(sent, {"content": content, **k}), is_done=lambda: False,
        defer=lambda **k: _record(sent, {"defer": True}), edit_message=lambda **k: _record(sent, {"edit": True}),
    )
    outsider = SimpleNamespace(voice=None, display_name="x", id=3)
    inter = SimpleNamespace(guild_id=1, user=outsider, response=response, message=None)
    await manager.handle_button(inter, "pause")
    assert sent[-1]["ephemeral"] is True and "Join #voice" in sent[-1]["content"]
    assert not player.paused

    listener = SimpleNamespace(voice=SimpleNamespace(channel=voice.channel), display_name="y", id=4)
    inter = SimpleNamespace(guild_id=1, user=listener, response=response, message=SimpleNamespace(id=player.panel.id))
    await manager.handle_button(inter, "pause")
    assert player.paused and sent[-1] == {"edit": True}
    await manager.stop(1, None)


async def test_leaves_when_everyone_else_leaves(fake_audio, monkeypatch):
    monkeypatch.setattr(player_mod, "ALONE_SECONDS", 0.05)
    voice = FakeVoice(play_seconds=30)
    manager, player = _player(voice)
    voice.channel.voice_states = {4: object()}  # one listener
    player.queue.add(_tracks("song", duration=300))
    player.ensure_running()
    await _until(lambda: voice.played)
    player.check_alone()
    await asyncio.sleep(0.1)
    assert not voice.disconnected  # someone is still listening

    voice.channel.voice_states = {}  # they left
    player.check_alone()
    await _until(lambda: voice.disconnected and manager.get(1) is None)
    final = player.panel or player.channel.sent[0]
    assert "everyone else left" in card_parts(final.edits[-1]["view"])[0]


async def test_health_reports_voice_state_without_song_names(fake_audio):
    voice = FakeVoice(play_seconds=30)
    manager, player = _player(voice)
    player.queue.add(_tracks("secret song title", duration=300))
    player.ensure_running()
    await _until(lambda: voice.played)
    health = manager.health()
    [session] = health["sessions"]
    assert session["connected"] and session["playing"] and session["has_song"] and session["audio_from"] == "YouTube"
    assert "secret song title" not in str(health)
    await manager.stop(1, None)


def test_tracked_voice_client_counts_packets_and_unencrypted_frames():
    from gamebot.music.voice import TrackedVoiceClient

    client = TrackedVoiceClient.__new__(TrackedVoiceClient)  # no real connection needed
    client.packets_sent = client.packets_failed = client.frames_without_e2ee = 0
    client.last_send_error = None
    sent = []

    class State:
        dave_protocol_version, can_encrypt, dave_session = 1, False, None

        def send_packet(self, packet):
            if packet == b"fail":
                raise OSError("Network is unreachable")
            sent.append(packet)

    state = State()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(discord.VoiceClient, "create_connection_state", lambda self: state)
        wrapped = TrackedVoiceClient.create_connection_state(client)
    wrapped.send_packet(b"ok")
    with pytest.raises(OSError):
        wrapped.send_packet(b"fail")
    assert client.packets_sent == 1 and client.packets_failed == 1 and "unreachable" in client.last_send_error

    client._connection = state
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(discord.VoiceClient, "_get_voice_packet", lambda self, data: data)
        client._get_voice_packet(b"frame")
    assert client.frames_without_e2ee == 1


async def _record(store, kwargs):
    store.append(kwargs)


def test_voice_encryption_library_matches_discord_py():
    """davey 0.2 needs transition calls discord.py 2.7.1 never makes: the bot then plays silence.

    If this fails after an upgrade, check that the new discord.py calls
    DaveSession.prepare_transition/execute_transition before allowing davey 0.2.
    """
    from importlib.metadata import version

    assert version("discord.py") == "2.7.1"
    assert version("davey").startswith("0.1."), "davey 0.2+ breaks voice with discord.py 2.7.1 (see requirements.txt)"


def test_send_timing_counts_stalls_but_not_pauses(monkeypatch):
    from gamebot.music import voice as voice_mod

    clock = iter([0.0, 0.0, 0.02, 0.04, 0.30, 0.32, 5.0])  # reset, then packets; a 260 ms stall at 0.3 s
    monkeypatch.setattr(voice_mod.time, "perf_counter", lambda: next(clock))
    timing = voice_mod.SendTiming()
    for _ in range(5):
        timing.tick()
    timing.last = None  # paused here
    timing.tick()
    summary = timing.summary()
    assert summary["frames"] == 6 and summary["gaps_over_60ms"] == 1 and summary["gaps_over_200ms"] == 1
    assert summary["max_gap_ms"] == 260 and summary["recent_gaps_at_second"] == [[0.3, 260]]


def test_cpu_stats_are_optional():
    from gamebot.music.voice import cpu_stats

    stats = cpu_stats()  # None on Windows/macOS; numbers inside a Linux container
    assert stats is None or "throttled_periods" in stats


MB = 1024 * 1024


def test_container_memory_from_cgroup_v2(tmp_path):
    from gamebot.music.voice import memory_stats

    (tmp_path / "memory.current").write_text(f"{300 * MB}\n")
    (tmp_path / "memory.max").write_text(f"{512 * MB}\n")
    (tmp_path / "memory.peak").write_text(f"{410 * MB}\n")
    (tmp_path / "memory.stat").write_text(f"anon {250 * MB}\nfile {40 * MB}\nkernel 123\n")
    (tmp_path / "memory.events").write_text("low 0\nhigh 0\nmax 4\noom 1\noom_kill 1\n")
    assert memory_stats(tmp_path) == {"limit_mb": 512, "used_mb": 300, "peak_mb": 410, "anon_mb": 250,
                                      "file_mb": 40, "oom_kills": 1}
    (tmp_path / "memory.max").write_text("max\n")
    assert memory_stats(tmp_path)["limit_mb"] is None


def test_container_memory_from_cgroup_v1(tmp_path):
    from gamebot.music.voice import memory_stats

    v1 = tmp_path / "memory"
    v1.mkdir()
    (v1 / "memory.usage_in_bytes").write_text(f"{200 * MB}\n")
    (v1 / "memory.limit_in_bytes").write_text(f"{512 * MB}\n")
    (v1 / "memory.max_usage_in_bytes").write_text(f"{350 * MB}\n")
    (v1 / "memory.stat").write_text(f"cache {30 * MB}\nrss {150 * MB}\ntotal_cache {30 * MB}\ntotal_rss {160 * MB}\n")
    assert memory_stats(tmp_path) == {"limit_mb": 512, "used_mb": 200, "peak_mb": 350, "anon_mb": 160, "file_mb": 30}
    assert memory_stats(tmp_path / "nothing-here") is None  # Windows, macOS: no cgroups


def test_process_memory(tmp_path):
    from gamebot.music.voice import process_memory_mb

    (tmp_path / "42").mkdir()
    (tmp_path / "42" / "status").write_text("Name:\twireproxy\nVmPeak:\t  40000 kB\nVmRSS:\t   21504 kB\n")
    assert process_memory_mb(42, tmp_path) == 21
    assert process_memory_mb(43, tmp_path) is None and process_memory_mb(None, tmp_path) is None


async def test_health_shows_memory_and_where_lookups_ran(fake_audio):
    voice = FakeVoice()
    manager, player = _player(voice)
    health = manager.health()
    assert set(health["memory"]) == {"container", "processes_mb"}
    assert set(health["memory"]["processes_mb"]) == {"bot", "helper", "wireproxy", "ffmpeg"}
    assert set(health["lookups"]) == {"in_bot", "in_helper"}
    await manager.stop(1, None)


async def test_song_entry_shows_cpu_and_lookups_in_the_bot_while_it_played(fake_audio, monkeypatch):
    """What the stutter test reads: a /play lookup in the bot during a song, and the CPU squeeze it caused."""
    import itertools

    from gamebot.music import diag
    from gamebot.music.ytdl import RUNS

    readings = itertools.count()

    def fake_cpu():
        n = next(readings)  # first read at the song's start, second at its end
        return {"cpu_limit": 0.15, "periods": 100 + n * 50, "throttled_periods": 7 + n * 3,
                "throttled_ms": n * 40, "used_ms": 1000 + n * 30}

    monkeypatch.setattr(player_mod, "cpu_stats", fake_cpu)
    diag.SONGS.clear()
    voice = FakeVoice(play_seconds=0.3)
    manager, player = _player(voice)
    player.queue.add(_tracks("one", duration=5))
    player.ensure_running()
    await _until(lambda: voice.played)
    RUNS["bot"] += 1  # someone used /play with a song name while this one played
    await _until(lambda: diag.recent_songs())
    entry = diag.recent_songs()[-1]
    assert entry["outcome"] == "finished" and entry["bot_lookups"] == 1 and entry["throttled_periods"] == 3
    assert 0 < entry["cpu_percent"] < 100
    await manager.stop(1, None)


async def test_a_song_cut_off_midway_continues_where_it_stopped(fake_audio, monkeypatch):
    """YouTube sometimes refuses a stream partway (FFmpeg exits early): the song resumes with a fresh link."""
    from gamebot.music import diag

    started_at = []

    def fake_ffmpeg(url, **kw):
        before = kw.get("before_options", "")
        started_at.append(float(before.split("-ss ")[1].split()[0]) if "-ss " in before else 0.0)
        kw["stderr"].write(b"[https @ 0x1] HTTP error 403 Forbidden\nError opening input: Server returned 403 Forbidden\n")
        return SimpleNamespace(url=url, cleanup=lambda: None)

    monkeypatch.setattr(player_mod.discord, "FFmpegOpusAudio", fake_ffmpeg)
    monkeypatch.setattr(player_mod, "FAILED_START_SECONDS", 0.01)
    diag.PROBLEMS.clear()
    voice = FakeVoice(play_seconds=0.2)  # every stream "dies" after 0.2 s of a 300 s song
    manager, player = _player(voice)
    player.queue.add(_tracks("long song", "next", duration=300))
    player.ensure_running()
    await _until(lambda: "stream:next" in voice.played)
    long_song = [u for u in voice.played if u == "stream:long song"]
    assert len(long_song) == 1 + player_mod.MAX_RESUMES  # the first try plus 3 resumes, then it moves on
    assert started_at[0] == 0.0 and all(s > 0 for s in started_at[1:4])  # resumed partway, not from the start
    assert started_at[1] < started_at[2] < started_at[3]
    cuts = [p for p in diag.recent() if p["kind"] == "stream cut"]
    assert cuts and "403 Forbidden" in cuts[0]["what"]
    await manager.stop(1, None)


def test_ffmpeg_can_start_partway():
    from gamebot.music.audio import ffmpeg_options

    assert "-ss 42.50" in ffmpeg_options(Stream(url="u"), start=42.5)["before_options"]
    assert "-ss" not in ffmpeg_options(Stream(url="u"))["before_options"]


def test_ffmpeg_error_tail_keeps_the_last_line():
    from gamebot.music.diag import TailBuffer

    tail = TailBuffer(size=60)
    tail.write(b"x" * 100 + b"\n")
    tail.write(b"[https] Server returned 403 Forbidden (access denied)\n")
    assert tail.last_line() == "[https] Server returned 403 Forbidden (access denied)"
    assert TailBuffer().last_line() == ""


def test_problem_history_hides_video_ids_and_links():
    from gamebot.music import diag

    diag.PROBLEMS.clear()
    for n in range(25):
        diag.note("skipped", f"[youtube] abcdefghijk: Video {n} unavailable, see https://example.com/x")
    history = diag.recent()
    assert len(history) == 20 and history[-1]["what"].startswith("[youtube] Video 24")
    assert "abcdefghijk" not in str(history) and "https://" not in str(history)
    # yt-dlp quotes the search text in its errors: the song name must not reach the public page.
    diag.note("stalled", 'search: query "Udit Narayan Kaho Naa Pyar Hai" page 1: Read timed out')
    assert "Udit" not in str(diag.recent()) and "Read timed out" in diag.recent()[-1]["what"]


async def test_song_history_says_how_songs_ended_without_naming_them(fake_audio):
    from gamebot.music import diag

    diag.SONGS.clear()
    voice = FakeVoice()
    manager, player = _player(voice)
    player.queue.add(_tracks("Secret Song", "broken", "Other Song", duration=5))
    player.ensure_running()
    await _until(lambda: len(diag.recent_songs()) == 3)
    outcomes = [s["outcome"] for s in diag.recent_songs()]
    assert outcomes == ["finished", "lookup failed", "finished"]
    assert all("waited_s" in s for s in diag.recent_songs())
    assert "Song" not in str(diag.recent_songs()) and "broken" not in str(diag.recent_songs())
    assert manager.health()["recent_songs"] == diag.recent_songs()
    await manager.stop(1, None)


async def test_spotify_cover_lookup_never_holds_up_the_audio(fake_audio, monkeypatch):
    """Spotify's oEmbed can be slow (the shared HTTP client retries for minutes); the song must not wait for it."""

    class SlowSpotify:
        async def get_json(self, url, **kwargs):
            await asyncio.sleep(30)

    monkeypatch.setattr(player_mod, "ARTWORK_WAIT_SECONDS", 0.05)
    voice = FakeVoice()
    manager, player = _player(voice)
    manager.http = SlowSpotify()
    track = Track(title="spotify song", duration=5, source="Spotify", url="https://open.spotify.com/track/abc")
    player.queue.add([track])
    started = time.monotonic()
    player.ensure_running()
    await _until(lambda: voice.played == ["stream:spotify song"], timeout=2)
    assert time.monotonic() - started < 1.5
    await manager.stop(1, None)


async def test_a_song_waits_for_a_dropped_voice_connection_to_come_back(fake_audio):
    voice = FakeVoice()
    voice.disconnected = True  # discord.py is reconnecting
    manager, player = _player(voice)
    player.queue.add(_tracks("one", duration=5))
    player.ensure_running()
    await asyncio.sleep(0.2)
    assert voice.played == []  # not dropped: waiting
    voice.disconnected = False
    await _until(lambda: voice.played == ["stream:one"])
    await manager.stop(1, None)


async def test_voice_that_never_comes_back_stops_the_player_with_a_message(fake_audio, monkeypatch):
    from gamebot.music import diag

    monkeypatch.setattr(player_mod, "VOICE_RECONNECT_SECONDS", 0.1)
    voice = FakeVoice()
    voice.disconnected = True
    manager, player = _player(voice)
    player.queue.add(_tracks("one", "two", "three", duration=5))
    player.ensure_running()
    card = None

    def told():
        nonlocal card
        card = player.channel.sent[-1] if player.channel.sent else None
        return card is not None and any(
            "voice connection was lost" in card_parts(e["view"])[0] for e in card.edits if e.get("view")
        )

    await _until(told)
    assert player.closed and voice.played == [] and fake_audio == ["one"]  # one lookup, not the whole queue
    assert diag.recent()[-1]["kind"] == "voice lost"


async def test_play_lookups_run_in_the_helper_while_music_plays(fake_audio):
    """Plan 1.1: a /play during a song mustn't run yt-dlp in the bot beside the audio thread."""
    from gamebot.music.ytdl import BACKGROUND

    seen = []

    class Resolver:
        async def resolve(self, query):
            seen.append(BACKGROUND.get())
            return Resolved([])

    voice = FakeVoice(play_seconds=5)
    manager, player = _player(voice)
    manager.resolver = Resolver()
    await manager.resolve("nothing playing yet")
    player.queue.add(_tracks("one", duration=300))
    player.ensure_running()
    await _until(lambda: voice.playing)
    await manager.resolve("during the song")
    assert seen == [False, True] and BACKGROUND.get() is False  # only that lookup's task was marked
    await manager.stop(1, None)


async def test_a_restarting_tunnel_stops_the_player_with_its_own_message(fake_audio, monkeypatch):
    """Plan 1.2: not "YouTube is refusing this server", and not a skip through the whole queue."""
    from gamebot.music import diag
    from gamebot.music.ytdl import TUNNEL_NOT_READY, TunnelNotReady

    async def tunnel_down(track):
        fake_audio.append(track.title)
        raise TunnelNotReady(TUNNEL_NOT_READY)

    monkeypatch.setattr(player_mod, "find_stream", tunnel_down)
    voice = FakeVoice()
    manager, player = _player(voice)
    player.queue.add(_tracks("one", "two", duration=5))
    player.ensure_running()
    card = None

    def told():
        nonlocal card
        card = player.channel.sent[-1] if player.channel.sent else None
        return card is not None and any("tunnel is restarting" in card_parts(e["view"])[0] for e in card.edits if e.get("view"))

    await _until(told)
    assert fake_audio == ["one"] and diag.recent()[-1]["kind"] == "tunnel not ready"


# ------------------------------------------------------------------ Plan phase 2

def test_only_re_encoded_songs_get_the_lighter_encoder_setting():
    from gamebot.music.audio import ffmpeg_options

    aac = shlex.split(ffmpeg_options(Stream(url="u", is_opus=False))["options"])
    opus = shlex.split(ffmpeg_options(Stream(url="u", is_opus=True))["options"])
    assert aac[aac.index("-compression_level") + 1] == "5" and "-compression_level" not in opus


def test_ffmpeg_pipe_is_widened_where_linux_allows_it():
    import os
    import sys

    from gamebot.music.audio import PIPE_BYTES, widen_pipe

    assert widen_pipe(SimpleNamespace()) is False  # no pipe at all
    read_end, write_end = os.pipe()
    try:
        with os.fdopen(read_end, "rb") as stdout:
            widened = widen_pipe(SimpleNamespace(_stdout=stdout))
            if sys.platform.startswith("linux"):
                import fcntl

                assert widened and fcntl.fcntl(stdout.fileno(), getattr(fcntl, "F_GETPIPE_SZ", 1032)) >= PIPE_BYTES
            else:
                assert widened is False  # Windows and macOS: left as it is
    finally:
        os.close(write_end)


async def test_first_frame_waits_briefly_for_voice_encryption(fake_audio):
    voice = FakeVoice()
    voice._connection = SimpleNamespace(dave_protocol_version=1, can_encrypt=False)
    manager, player = _player(voice)
    player.queue.add(_tracks("one", duration=5))
    player.ensure_running()
    await asyncio.sleep(0.3)
    assert voice.played == []  # encryption still setting up
    voice._connection.can_encrypt = True
    await _until(lambda: voice.played == ["stream:one"], timeout=1)
    await manager.stop(1, None)


async def test_encryption_that_never_gets_ready_does_not_block_the_song(fake_audio, monkeypatch):
    monkeypatch.setattr(player_mod, "ENCRYPTION_WAIT_SECONDS", 0.1)
    voice = FakeVoice()
    voice._connection = SimpleNamespace(dave_protocol_version=1, can_encrypt=False)
    manager, player = _player(voice)
    player.queue.add(_tracks("one", duration=5))
    player.ensure_running()
    await _until(lambda: voice.played == ["stream:one"], timeout=1)
    await manager.stop(1, None)


class FakeHelper:
    def __init__(self, idle=True):
        self.parked, self.pinged, self._idle, self.pid = 0, 0, idle, 1234

    @property
    def idle(self):
        return self._idle and self.pid is not None

    async def park(self):
        self.parked += 1
        self.pid = None
        return True

    async def ping(self):
        self.pinged += 1
        self.pid = 5678
        return True

    def health(self):
        return {"running": self.pid is not None}


async def test_the_helper_is_parked_only_when_memory_is_tight_and_no_server_has_music(fake_audio, monkeypatch):
    from gamebot.music import worker as worker_mod

    memory = {"limit_mb": 512, "anon_mb": 214}  # 5 Dec, while re-encoding: plenty left
    helper = FakeHelper()
    monkeypatch.setattr(worker_mod, "_WORKER", helper)
    monkeypatch.setattr(player_mod, "HELPER_CHECK_SECONDS", 0.02)
    monkeypatch.setattr(player_mod, "HELPER_IDLE_SECONDS", 0.05)
    monkeypatch.setattr(player_mod, "memory_stats", lambda: dict(memory))
    voice = FakeVoice()
    manager, player = _player(voice)  # a server with a player: keep the helper
    watch = asyncio.create_task(manager._park_idle_helper())
    try:
        await asyncio.sleep(0.2)
        assert helper.parked == 0
        await manager.stop(1, None)
        await asyncio.sleep(0.2)
        assert helper.parked == 0  # no music, but memory is fine: stay loaded for the next session
        memory["anon_mb"] = 400  # tight
        await _until(lambda: helper.parked == 1, timeout=1)
        guild = SimpleNamespace(id=2, voice_client=None, me=SimpleNamespace(id=99), get_member=lambda uid: None)
        manager.get_or_create(guild)  # someone used /play: wake it while the song is looked up
        await _until(lambda: helper.pinged == 1, timeout=1)
        await manager.stop(2, None)
    finally:
        watch.cancel()


# ------------------------------------------------------------------ Plan phase 3: what the card says while loading

def test_loading_card_can_say_what_it_is_doing():
    from gamebot.music.views import LOADING_FINDING

    track = _tracks("one")[0]
    kwargs = dict(elapsed=0, paused=False, loop="off", up_next=None, queue_count=0, queue_seconds=0, loading=True)
    assert "Finding the audio" in card_parts(player_card(track, loading_text=LOADING_FINDING, **kwargs))[0]
    assert "Starting" in card_parts(player_card(track, **kwargs))[0]


async def test_card_says_finding_then_starting_while_a_song_is_looked_up(fake_audio, monkeypatch):
    async def found_but_not_ready(track):
        await asyncio.sleep(0.2)  # looking it up: the card is posted meanwhile
        return Stream(url=f"stream:{track.title}", duration=track.duration, available_at=time.time() + 3)

    async def no_wait(stream):
        return None

    monkeypatch.setattr(player_mod, "find_stream", found_but_not_ready)
    monkeypatch.setattr(player_mod, "wait_until_ready", no_wait)
    voice = FakeVoice()
    manager, player = _player(voice)
    player.queue.add(_tracks("one", duration=5))
    player.ensure_running()
    await _until(lambda: voice.played)
    card = player.channel.sent[0]
    assert "Finding the audio" in card_parts(card.kwargs["view"])[0]
    assert "Starting" in card_parts(card.edits[0]["view"])[0]  # found; waiting for YouTube's link
    await manager.stop(1, None)


async def test_a_prepared_song_goes_straight_to_starting(fake_audio):
    voice = FakeVoice()
    manager, player = _player(voice)
    track = _tracks("ready", duration=5)[0]
    player.queue.add([track])

    async def prepared():
        return Stream(url="stream:ready", duration=5), time.monotonic()

    task = asyncio.create_task(prepared())
    await task
    player._prefetch[track.uid] = task
    player.ensure_running()
    await _until(lambda: voice.played == ["stream:ready"])
    assert "Starting" in card_parts(player.channel.sent[0].kwargs["view"])[0]
    assert fake_audio == []  # not looked up again
    await manager.stop(1, None)


# ------------------------------------------------------------------ the first minutes after a restart

async def test_card_says_when_the_song_waits_for_the_youtube_connection(fake_audio, monkeypatch):
    """On 5 Dec a first song sat on "Finding the audio..." for two minutes while the tunnel switched exits."""
    tunnel = {"up": False}

    async def slow_find(track):
        await _until(lambda: tunnel["up"], timeout=2)
        return Stream(url=f"stream:{track.title}", duration=track.duration)

    monkeypatch.setattr(player_mod, "find_stream", slow_find)
    monkeypatch.setattr(player_mod, "LOADING_CHECK_SECONDS", 0.05)
    monkeypatch.setattr(player_mod, "tunnel_expected", lambda: True)
    monkeypatch.setattr(player_mod, "current_exit", lambda: "ipv4" if tunnel["up"] else None)
    voice = FakeVoice()
    manager, player = _player(voice)
    player.queue.add(_tracks("one", duration=5))
    player.ensure_running()
    await _until(lambda: player.channel.sent and player.channel.sent[0].edits)
    card = player.channel.sent[0]
    assert "waiting for the YouTube connection" in card_parts(card.edits[0]["view"])[0]
    tunnel["up"] = True
    await _until(lambda: voice.played == ["stream:one"])
    await manager.stop(1, None)


async def test_self_test_steps_aside_when_music_is_already_in_use(fake_audio, monkeypatch):
    ran = []

    async def fake_check():
        ran.append(True)
        return {"ok": True}

    monkeypatch.setattr(player_mod, "check_playback", fake_check)
    voice = FakeVoice()
    manager, player = _player(voice)  # someone used /play right after the restart
    manager.start_self_test(delay=0)
    await _until(lambda: manager.self_test.get("status", "").startswith("skipped"))
    assert ran == []
    await manager.stop(1, None)
    manager.start_self_test(delay=0)  # nobody listening: it runs
    await _until(lambda: manager.self_test.get("ok") is True)
    assert ran == [True]


def _helper_manager(monkeypatch):
    from gamebot.music import worker as worker_mod

    helper = FakeHelper()
    helper.pid = None  # created, not started
    monkeypatch.setattr(worker_mod, "_WORKER", None)
    monkeypatch.setattr(player_mod, "worker_supported", lambda: True)
    monkeypatch.setattr(player_mod, "ExtractWorker", lambda audio_playing: helper)
    return MusicManager(bot=SimpleNamespace(), http=SimpleNamespace()), helper


async def test_helper_loads_a_minute_after_boot_while_nothing_plays(fake_audio, monkeypatch):
    """Loading yt-dlp beside a playing song made it stutter on 5 Dec; after the boot rush, nobody listens yet."""
    manager, helper = _helper_manager(monkeypatch)
    manager.start_worker(warm_after=0.1)
    try:
        await asyncio.sleep(0.02)
        assert helper.pinged == 0  # not in the restart's first rush
        await _until(lambda: helper.pinged == 1, timeout=1)
    finally:
        manager._helper_watch.cancel()


async def test_a_play_before_then_starts_the_helper_at_once(fake_audio, monkeypatch):
    manager, helper = _helper_manager(monkeypatch)
    manager.start_worker()  # the usual minute
    try:
        guild = SimpleNamespace(id=3, voice_client=None, me=SimpleNamespace(id=99), get_member=lambda uid: None)
        manager.get_or_create(guild)
        await _until(lambda: helper.pinged == 1, timeout=1)
        await manager.stop(3, None)
    finally:
        manager._helper_watch.cancel()
        manager._helper_warm.cancel()


# ------------------------------------------------------------------ no rushing after a stall

def _run_player_clock(monkeypatch, *, hook: bool, stall_at=50, stall=2.0, packets=250):
    """discord.py's AudioPlayer timing, packet by packet, with the process frozen once for `stall` seconds.

    Returns the sleeps between packets and the voice client. The two lines after "discord.py" are
    the player's own (checked against its source in the next test)."""
    from gamebot.music import voice as voice_mod

    clock = {"now": 100.0}
    monkeypatch.setattr(voice_mod.time, "perf_counter", lambda: clock["now"])
    client = voice_mod.TrackedVoiceClient.__new__(voice_mod.TrackedVoiceClient)
    client.timing = voice_mod.SendTiming()
    player = SimpleNamespace(_start=clock["now"], loops=0, DELAY=0.02)
    client._player = player
    sleeps = []
    for k in range(packets):
        if k == stall_at:
            clock["now"] += stall  # a CPU squeeze or a long garbage collection
        if hook:
            client._no_catch_up()  # what send_audio_packet does before sending
        player.loops += 1  # discord.py: after play_audio(data)
        next_time = player._start + player.DELAY * player.loops
        delay = max(0, player.DELAY + (next_time - clock["now"]))
        sleeps.append(delay)
        clock["now"] += delay
    return sleeps, client


def test_after_a_stall_the_audio_goes_on_at_normal_pace(monkeypatch):
    """On 5 Dec the music went fast after a 2.7 s stall: discord.py sent the missed packets back to back."""
    rushed, _ = _run_player_clock(monkeypatch, hook=False)
    assert sum(1 for s in rushed[51:] if s == 0) >= 90  # without the fix: about 100 packets with no wait at all
    steady, client = _run_player_clock(monkeypatch, hook=True)
    assert all(abs(s - 0.02) < 1e-6 for s in steady[52:])  # with it: one packet every 20 ms right after the stall
    summary = client.timing.summary()
    assert summary["stalls_absorbed"] == 1 and 1900 < summary["stalled_ms"] < 2100


def test_small_delays_are_still_caught_up(monkeypatch):
    sleeps, client = _run_player_clock(monkeypatch, hook=True, stall=0.02)  # 1 packet late: below the limit
    assert client.timing.summary()["stalls_absorbed"] == 0 and sleeps[50] < 1e-9  # caught up at once


def test_discord_py_still_paces_audio_the_way_the_fix_expects():
    """If a discord.py upgrade changes its audio clock, TrackedVoiceClient._no_catch_up must be checked."""
    import inspect

    from discord.player import AudioPlayer

    source = inspect.getsource(AudioPlayer._do_run)
    assert "next_time = self._start + self.DELAY * self.loops" in source
    assert "delay = max(0, self.DELAY + (next_time - time.perf_counter()))" in source
    assert source.index("play_audio(data") < source.index("self.loops += 1")


# ------------------------------------------------------------------ garbage collection pauses

def test_slow_garbage_collections_are_counted(monkeypatch):
    from gamebot.music import diag

    clock = iter([10.0, 10.002, 20.0, 22.7])
    monkeypatch.setattr(diag.time, "perf_counter", lambda: next(clock))
    pauses = diag.GcPauses()
    pauses("start", {"generation": 0})
    pauses("stop", {"generation": 0})  # 2 ms: normal
    pauses("start", {"generation": 2})
    pauses("stop", {"generation": 2})  # 2.7 s: the kind of stall listeners hear
    health = pauses.health()
    assert health["collections"] == {"gen0": 1, "gen1": 0, "gen2": 1}
    assert health["max_ms"]["gen2"] == 2700 and [p["ms"] for p in health["slow_over_100ms"]] == [2700]


async def test_long_lived_objects_are_frozen_once_the_restart_settles(fake_audio, monkeypatch):
    calls = []
    fake_gc = SimpleNamespace(collect=lambda: calls.append("collect"), freeze=lambda: calls.append("freeze"),
                              get_freeze_count=lambda: 123)
    monkeypatch.setattr(player_mod, "gc", fake_gc)
    manager = MusicManager(bot=SimpleNamespace(), http=SimpleNamespace())
    manager.start_gc_settle(delay=0)
    await _until(lambda: "freeze" in calls)
    assert calls == ["collect", "freeze"]  # nothing playing: garbage collected first, then frozen
    assert "gc" in manager.health() and "frozen_objects" in manager.health()["gc"]


# ------------------------------------------------------------------ no notification for every song

class ChannelWithHistory(FakeChannel):
    """A channel whose newest message can be read, like Discord's (one request per song)."""

    def __init__(self, can_read_history=True):
        super().__init__()
        self.newest_id, self.can_read_history, self._ids = None, can_read_history, iter(range(1000, 2000))

    async def send(self, content=None, **kwargs):
        message = await super().send(content, **kwargs)
        message.id = next(self._ids)
        self.newest_id = message.id
        return message

    def someone_writes(self):
        self.newest_id = next(self._ids)

    async def history(self, limit):
        if not self.can_read_history:
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")
        if self.newest_id is not None:
            yield SimpleNamespace(id=self.newest_id)


async def test_next_song_edits_the_card_instead_of_posting_a_new_one(fake_audio):
    """A new message for every song notified the channel each time; an edit notifies nobody."""
    voice = FakeVoice()
    manager, player = _player(voice)
    player.channel = ChannelWithHistory()
    player.queue.add(_tracks("one", "two", duration=5))
    player.ensure_running()
    await _until(lambda: voice.played == ["stream:one", "stream:two"])
    cards = player.channel.sent
    assert len(cards) == 1 and not cards[0].deleted  # one card, edited for the second song
    assert cards[0].kwargs.get("silent") is True  # and even the first one was posted silently
    assert any("two" in card_parts(e["view"])[0] for e in cards[0].edits if e.get("view"))
    await manager.stop(1, None)


async def test_after_people_chat_the_card_moves_down_silently(fake_audio):
    voice = FakeVoice(play_seconds=0.2)
    manager, player = _player(voice)
    player.channel = ChannelWithHistory()
    player.queue.add(_tracks("one", "two", duration=5))
    player.ensure_running()
    await _until(lambda: voice.played == ["stream:one"])
    player.channel.someone_writes()  # the card is no longer at the bottom
    await _until(lambda: voice.played == ["stream:one", "stream:two"])
    first, second = player.channel.sent
    assert first.deleted and second.kwargs.get("silent") is True
    await manager.stop(1, None)


async def test_without_reading_history_the_card_is_simply_edited(fake_audio):
    voice = FakeVoice()
    manager, player = _player(voice)
    player.channel = ChannelWithHistory(can_read_history=False)
    player.queue.add(_tracks("one", "two", duration=5))
    player.ensure_running()
    await _until(lambda: voice.played == ["stream:one", "stream:two"])
    assert len(player.channel.sent) == 1
    await manager.stop(1, None)


async def test_skip_notices_are_silent(fake_audio):
    voice = FakeVoice()
    manager, player = _player(voice)
    player.queue.add(_tracks("broken", "fine", duration=5))
    player.ensure_running()
    await _until(lambda: any("Skipped" in (m.kwargs.get("content") or "") for m in player.channel.sent))
    notice = next(m for m in player.channel.sent if "Skipped" in (m.kwargs.get("content") or ""))
    assert notice.kwargs.get("silent") is True
    await manager.stop(1, None)


# ------------------------------------------------------------------ a skip before the first packet

async def test_a_skip_while_the_audio_is_readied_is_not_lost(fake_audio, monkeypatch):
    release = asyncio.Event()
    cleaned = []

    async def slow_encryption(self):
        await release.wait()

    monkeypatch.setattr(player_mod.GuildPlayer, "_encryption_ready", slow_encryption)
    monkeypatch.setattr(player_mod.discord, "FFmpegOpusAudio",
                        lambda url, **kw: SimpleNamespace(url=url, cleanup=lambda: cleaned.append(url)))
    voice = FakeVoice()
    manager, player = _player(voice)
    player.queue.add(_tracks("one", "two", duration=5))
    player.ensure_running()
    await _until(lambda: fake_audio == ["one"])
    await asyncio.sleep(0.05)
    player.skip()  # nothing is playing yet: only the flag can carry it
    release.set()
    await _until(lambda: voice.played == ["stream:two"])
    assert "stream:one" in cleaned  # its FFmpeg was stopped, not left running
    await manager.stop(1, None)


# ------------------------------------------------------------------ YouTube slow: try once more, then skip

def _no_answer_first(fake_audio, monkeypatch, failures):
    from gamebot.music.audio import NO_ANSWER

    calls = {"n": 0}

    async def slow_youtube(track):
        fake_audio.append(track.title)
        calls["n"] += 1
        if track.title == "slow" and calls["n"] <= failures:
            raise audio.NoAnswer(NO_ANSWER)
        return Stream(url=f"stream:{track.title}", duration=track.duration)

    monkeypatch.setattr(player_mod, "find_stream", slow_youtube)
    monkeypatch.setattr(player_mod, "NO_ANSWER_RETRY_SECONDS", 0.1)


async def test_a_song_youtube_was_slow_for_is_tried_once_more(fake_audio, monkeypatch):
    from gamebot.music import diag

    _no_answer_first(fake_audio, monkeypatch, failures=1)
    diag.SONGS.clear()
    voice = FakeVoice()
    manager, player = _player(voice)
    player.queue.add(_tracks("slow", duration=5))
    player.ensure_running()
    await _until(lambda: voice.played == ["stream:slow"])
    card = player.channel.sent[0]
    assert any("YouTube is slow, trying again" in card_parts(e["view"])[0] for e in card.edits if e.get("view"))
    assert [s["outcome"] for s in diag.recent_songs()][:1] == ["youtube slow, trying again"]
    assert not any("Skipped" in (m.kwargs.get("content") or "") for m in player.channel.sent)
    await manager.stop(1, None)


async def test_a_song_youtube_stays_slow_for_is_skipped_after_the_second_try(fake_audio, monkeypatch):
    _no_answer_first(fake_audio, monkeypatch, failures=2)
    voice = FakeVoice()
    manager, player = _player(voice)
    player.queue.add(_tracks("slow", "next", duration=5))
    player.ensure_running()
    await _until(lambda: voice.played == ["stream:next"])
    assert fake_audio[:2] == ["slow", "slow"]
    assert any("didn't answer in time" in (m.kwargs.get("content") or "") for m in player.channel.sent)
    await manager.stop(1, None)


async def test_skipping_during_the_pause_moves_on(fake_audio, monkeypatch):
    _no_answer_first(fake_audio, monkeypatch, failures=1)
    monkeypatch.setattr(player_mod, "NO_ANSWER_RETRY_SECONDS", 5)
    voice = FakeVoice()
    manager, player = _player(voice)
    player.queue.add(_tracks("slow", "next", duration=5))
    player.ensure_running()
    await _until(lambda: player.loading_text.endswith("trying again)"))
    player.skip()
    await _until(lambda: voice.played == ["stream:next"], timeout=2)
    assert fake_audio == ["slow", "next"]  # not tried again after the skip
    await manager.stop(1, None)


# ------------------------------------------------------------------ who used the CPU, and starting fast

def test_process_cpu_time_is_read_from_proc(tmp_path):
    import os

    from gamebot.music.voice import process_cpu_ms

    (tmp_path / "77").mkdir()
    # Field 2 is the command in brackets and may hold spaces and brackets itself.
    (tmp_path / "77" / "stat").write_text("77 (odd (name) x) S 1 77 77 0 -1 4194304 1 0 0 0 250 50 30 20 20 0 1 0\n")
    tick = 1000 // (os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100)
    if hasattr(os, "sysconf"):
        assert process_cpu_ms(77, proc=tmp_path) == 300 * tick
        assert process_cpu_ms(77, children=True, proc=tmp_path) == 350 * tick
    assert process_cpu_ms(78, proc=tmp_path) is None and process_cpu_ms(None, proc=tmp_path) is None


async def test_song_entry_says_which_process_used_the_cpu(fake_audio, monkeypatch):
    import itertools

    from gamebot.music import diag

    reads = itertools.count()
    monkeypatch.setattr(player_mod, "cpu_stats", lambda: {"throttled_periods": 0, "used_ms": 1000 + 900 * next(reads)})
    bot_cpu = iter([5000, 5300])
    monkeypatch.setattr(player_mod, "process_cpu_ms", lambda pid, children=False: next(bot_cpu, None) if pid else None)
    diag.SONGS.clear()
    voice = FakeVoice(play_seconds=0.2)
    manager, player = _player(voice)
    player.queue.add(_tracks("one", duration=5))
    player.ensure_running()
    await _until(lambda: diag.recent_songs())
    cpu = diag.recent_songs()[-1]["cpu_ms"]
    assert cpu["bot"] == 300 and cpu["other"] == 600  # 900 ms in all; the rest wasn't the bot
    await manager.stop(1, None)


async def test_a_song_does_not_wait_for_discord_to_post_its_card(fake_audio, monkeypatch):
    """The card used to be posted (a request or two) before the audio was looked for, then before it played."""
    order = []

    class SlowChannel(FakeChannel):
        async def send(self, content=None, **kwargs):
            order.append("card requested")
            await asyncio.sleep(0.2)  # Discord taking its time
            order.append("card posted")
            return await super().send(content, **kwargs)

    async def find(track):
        order.append("lookup started")
        return Stream(url=f"stream:{track.title}", duration=track.duration)

    real_play = FakeVoice.play

    def play(self, source, after):
        order.append("audio started")
        real_play(self, source, after)

    monkeypatch.setattr(player_mod, "find_stream", find)
    monkeypatch.setattr(FakeVoice, "play", play)
    voice = FakeVoice(play_seconds=1.0)
    manager, player = _player(voice)
    player.channel = SlowChannel()
    player.queue.add(_tracks("one", duration=5))
    player.ensure_running()
    await _until(lambda: "card posted" in order and voice.played)
    assert order.index("lookup started") < order.index("card posted")
    assert order.index("audio started") < order.index("card posted")  # playing while Discord answers
    await _until(lambda: player.channel.sent and player.channel.sent[0].edits)  # then the card shows it
    await manager.stop(1, None)


async def test_a_slow_banner_no_longer_holds_the_song_back(fake_audio, monkeypatch):
    from gamebot.music.ytdl import BACKGROUND

    drawn = []

    async def slow_banner(artwork, collection, text):
        drawn.append(BACKGROUND.get())  # where it was drawn: the rationed helper
        await asyncio.sleep(0.3)
        return b"jpeg"

    monkeypatch.setattr(player_mod, "make_banner", slow_banner)
    voice = FakeVoice(play_seconds=1.0)
    manager, player = _player(voice)
    track = _tracks("one", duration=5)[0]
    player.queue.add([track])
    started = time.monotonic()
    player.ensure_running()
    await _until(lambda: voice.played == ["stream:one"])
    assert time.monotonic() - started < 0.25  # playing before the banner was ready
    await _until(lambda: track.banner == b"jpeg")
    assert drawn == [True]
    await _until(lambda: any(e.get("attachments") for e in player.channel.sent[0].edits))  # then added
    await manager.stop(1, None)


# ------------------------------------------------------------------ the end-of-song spin (5 Dec)

def test_ffmpeg_errors_go_to_a_real_file_ffmpeg_writes_itself():
    import os

    from gamebot.music.diag import TailBuffer

    tail = TailBuffer()
    os.write(tail.fileno(), b"[https @ 0x1] HTTP error 403 Forbidden\nError opening input: Server returned 403\n")
    assert tail.last_line() == "Error opening input: Server returned 403"
    tail.close()
    assert tail.last_line() == ""


def test_discord_py_hands_the_file_to_ffmpeg_without_a_copying_thread(monkeypatch):
    """Given anything else, discord.py copies FFmpeg's stderr in a thread that never stops at end of file:
    after FFmpeg exits it spun at 98% of a core until the song ended, and every song's end stuttered."""
    from gamebot.music.diag import TailBuffer

    spawned = {}

    class FakeFFmpeg:
        pid, returncode, stdout, stdin, stderr = 4321, None, SimpleNamespace(read=lambda n: b""), None, None

        def __init__(self, args, **kwargs):
            spawned.update(kwargs)

        def poll(self):
            return None

    monkeypatch.setattr(discord.player.subprocess, "Popen", FakeFFmpeg)
    errors = TailBuffer()
    source = discord.FFmpegOpusAudio("https://example.com/a.webm", executable="ffmpeg", codec="copy", stderr=errors)
    assert source._pipe_reader_thread is None  # no thread to spin
    assert spawned["stderr"] is errors  # FFmpeg writes into the file itself
    errors.close()


# ------------------------------------------------------------------ songs ready before they are needed (5 Dec)

def test_peek_ahead_follows_the_loop_mode():
    queue = MusicQueue()
    one, two, three = _tracks("one", "two", "three")
    queue.add([one, two, three])
    queue.advance()
    assert queue.peek_ahead(2) == [two, three]
    queue.loop = "track"
    assert queue.peek_ahead(2) == [one]
    queue.loop = "queue"
    queue.remove(1)
    queue.remove(1)
    assert queue.peek_ahead(2) == [one]  # starts over


async def test_the_next_two_songs_are_prepared_nearest_first(fake_audio, monkeypatch):
    events = []

    async def find(track):
        events.append(f"{track.title} start")
        await asyncio.sleep(0.1)
        events.append(f"{track.title} end")
        return Stream(url=f"stream:{track.title}", duration=track.duration)

    monkeypatch.setattr(player_mod, "find_stream", find)
    monkeypatch.setattr(player_mod, "PREFETCH_AFTER_SECONDS", 0.05)
    voice = FakeVoice(play_seconds=5)
    manager, player = _player(voice)
    player.queue.add(_tracks("one", "two", "three", "four", duration=300))
    player.ensure_running()
    await _until(lambda: "three end" in events)
    assert events.index("two start") < events.index("two end") < events.index("three start")  # one at a time
    assert "four start" not in events  # two ahead, not more
    await manager.stop(1, None)


async def test_a_skip_lands_on_a_song_that_is_already_ready(fake_audio, monkeypatch):
    """A skip in a song's first 30 s used to land on a song still to be looked up: 17.7 s on 5 Dec."""
    monkeypatch.setattr(player_mod, "PREFETCH_AFTER_SECONDS", 0.05)
    voice = FakeVoice(play_seconds=5)
    manager, player = _player(voice)
    player.queue.add(_tracks("one", "two", "three", duration=300))
    player.ensure_running()
    await _until(lambda: fake_audio == ["one", "two", "three"])  # both ahead prepared during song one
    player.skip()
    await _until(lambda: voice.played[-1:] == ["stream:two"])
    assert fake_audio == ["one", "two", "three"]  # no new lookup for the song skipped to
    await manager.stop(1, None)


async def test_a_slow_spotify_cover_never_holds_up_the_audio_lookup(fake_audio, monkeypatch):
    """With the real 5 s cap: the song starts at once and the cover follows for the banner."""

    class SlowSpotify:
        async def get_json(self, url, **kwargs):
            await asyncio.sleep(30)

    voice = FakeVoice(play_seconds=0.5)
    manager, player = _player(voice)
    manager.http = SlowSpotify()
    track = Track(title="spotify song", duration=5, source="Spotify", url="https://open.spotify.com/track/abc")
    player.queue.add([track])
    started = time.monotonic()
    player.ensure_running()
    await _until(lambda: voice.played == ["stream:spotify song"], timeout=2)
    assert time.monotonic() - started < 1.0  # not the 5 s cover wait
    await manager.stop(1, None)


async def test_a_listening_session_starts_with_a_tunnel_check(fake_audio, monkeypatch):
    """After 14 quiet hours the tunnel was dead and the first song took 30.7 s to start."""
    checks = []

    async def recheck(reason):
        checks.append(reason)
        return True

    monkeypatch.setattr(player_mod, "tunnel_expected", lambda: True)
    monkeypatch.setattr(player_mod, "recheck_tunnel", recheck)
    manager = MusicManager(bot=SimpleNamespace(), http=SimpleNamespace())
    guild = SimpleNamespace(id=7, voice_client=None, me=SimpleNamespace(id=99), get_member=lambda uid: None)
    manager.get_or_create(guild)
    manager.get_or_create(guild)  # same session: no second check
    await _until(lambda: checks)
    await asyncio.sleep(0.05)
    assert len(checks) == 1
    await manager.stop(7, None)


def test_time_to_first_packet_is_recorded(monkeypatch):
    from gamebot.music import voice as voice_mod

    clock = iter([10.0, 10.75, 10.77])
    monkeypatch.setattr(voice_mod.time, "perf_counter", lambda: next(clock))
    timing = voice_mod.SendTiming()  # play() starts the clock at 10.0
    timing.tick()  # the first packet, 750 ms later: FFmpeg started and reached YouTube
    timing.tick()
    assert timing.summary()["first_packet_ms"] == 750
