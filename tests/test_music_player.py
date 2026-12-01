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
from gamebot.music.views import (
    MusicControls,
    added_embed,
    fmt_duration,
    now_playing_embed,
    progress_bar,
    queue_pages,
)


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


def test_now_playing_shows_song_art_large_and_playlist_art_small():
    playlist = Collection(name="Today's Top Hits", source="Spotify", url="https://open.spotify.com/playlist/x",
                          artwork="https://i.scdn.co/playlist.jpg", total=50)
    track = Track(title="Song", artist="Singer", duration=200, artwork="https://i.scdn.co/song.jpg",
                  url="https://open.spotify.com/track/1", source="Spotify", collection=playlist, position=3,
                  requester_id=42, played_via="YouTube")
    embed = now_playing_embed(track, elapsed=50, paused=False, loop="queue", up_next=Track(title="Next"),
                              queue_count=4, queue_seconds=800)
    assert embed.image.url == track.artwork and embed.thumbnail.url == playlist.artwork
    assert "NOW PLAYING" in embed.author.name and "audio from YouTube" in embed.author.name
    assert embed.footer.text == "Playlist: Today's Top Hits · song 3 of 50" and embed.footer.icon_url == playlist.artwork
    assert "Looping the queue" in embed.description and "<@42>" in str(embed.fields)
    paused = now_playing_embed(track, elapsed=50, paused=True, loop="off", up_next=None, queue_count=0, queue_seconds=0)
    assert "PAUSED" in paused.author.name and paused.fields[0].value == "Nothing queued"


def test_album_tracks_do_not_repeat_the_cover_as_thumbnail():
    album = Collection(name="RAM", source="Apple Music", kind="album", artwork="https://a/600x600bb.jpg", total=13)
    track = Track(title="Get Lucky", artwork=album.artwork, collection=album, position=8)
    embed = now_playing_embed(track, elapsed=0, paused=False, loop="off", up_next=None, queue_count=0, queue_seconds=0)
    assert embed.image.url == album.artwork and embed.thumbnail.url is None
    assert embed.footer.text.startswith("Album: RAM")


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


async def test_controls_survive_restarts_and_reflect_state():
    view = MusicControls(manager=None, paused=True, loop="track")
    assert view.is_persistent()
    ids = {item.custom_id: item for item in view.children}
    assert set(ids) == {f"music:{k}" for k in ("pause", "skip", "stop", "loop", "shuffle", "queue")}
    assert ids["music:pause"].label == "Resume" and ids["music:loop"].label == "Loop: Song"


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
    await _until(lambda: any("Queue finished" in (e.get("embed").description or "") for e in cards[1].edits if e.get("embed")))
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
    assert "refusing this server" in card.edits[-1]["embed"].description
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
    assert "everyone else left" in final.edits[-1]["embed"].description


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
