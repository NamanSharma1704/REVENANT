"""YouTube refusing the server: other YouTube apps, the cooldown, and SoundCloud for YouTube links."""

import pytest

from gamebot.music import audio
from gamebot.music.models import Track
from gamebot.music.ytdl import BotCheckError, is_bot_check

BOT_WALL = "[youtube] abcdefghijk: Sign in to confirm you're not a bot. Use --cookies"
YT_AUDIO = {"url": "https://rr1.googlevideo.com/a", "acodec": "opus", "ext": "webm", "duration": 213,
            "extractor_key": "Youtube", "title": "Song"}
SC_AUDIO = {"url": "https://cf-media.sndcdn.com/a.mp3", "acodec": "mp3", "ext": "mp3", "duration": 213,
            "extractor_key": "Soundcloud", "title": "Song"}


@pytest.fixture(autouse=True)
def fresh_youtube_state(monkeypatch):
    monkeypatch.setattr(audio, "YOUTUBE", audio.YouTubeAccess())


class FakeYtdl:
    """Answers like yt-dlp would; YouTube refuses the apps listed in `refused`."""

    def __init__(self, refused=("default", "ios_producer", "tv_simply", "mweb"), search_refused=False):
        self.refused, self.search_refused, self.calls = set(refused), search_refused, []

    async def __call__(self, url, *, flat=False, limit=None, audio=False, clients=None):
        app = "+".join(clients) if clients else "default"
        self.calls.append((url, app))
        if url.startswith("ytsearch"):
            if self.search_refused:
                raise BotCheckError(BOT_WALL)
            return {"entries": [{"url": "https://www.youtube.com/watch?v=abcdefghijk", "title": "Song", "duration": 213}]}
        if url.startswith("scsearch"):
            return {"entries": [{"url": "https://soundcloud.com/a/song", "title": "Song", "duration": 213}]}
        if "soundcloud.com" in url:
            return SC_AUDIO
        if app in self.refused:
            raise BotCheckError(BOT_WALL)
        return YT_AUDIO


def _song():
    return Track(title="Song", artist="Singer", duration=213)


def test_bot_wall_and_rate_limit_are_recognised():
    assert is_bot_check("ERROR: [youtube] x: Sign in to confirm you’re not a bot.")
    assert is_bot_check("This content isn't available, try again later. The current session has been rate-limited by YouTube")
    assert not is_bot_check("Video unavailable")


async def test_another_youtube_app_rescues_a_refused_song(monkeypatch):
    fake = FakeYtdl(refused=("default",))
    monkeypatch.setattr(audio, "ytdl_extract", fake)
    stream = await audio.find_stream(_song())
    assert stream.via == "YouTube" and audio.YOUTUBE.rescued == 1 and not audio.YOUTUBE.blocked
    assert [app for url, app in fake.calls if "watch" in url] == ["default", "ios_producer"]


async def test_full_refusal_uses_soundcloud_and_pauses_youtube(monkeypatch):
    fake = FakeYtdl()
    monkeypatch.setattr(audio, "ytdl_extract", fake)
    stream = await audio.find_stream(_song())
    assert stream.via == "SoundCloud" and "not a bot" in stream.note
    assert audio.YOUTUBE.blocked and audio.YOUTUBE.blocks == 1

    fake.calls.clear()
    stream = await audio.find_stream(_song())  # during the pause YouTube isn't asked at all
    assert stream.via == "SoundCloud" and not any(app for url, app in fake.calls if "youtube" in url or "ytsearch" in url)


async def test_refused_search_pauses_youtube_without_retrying_apps(monkeypatch):
    fake = FakeYtdl(search_refused=True)
    monkeypatch.setattr(audio, "ytdl_extract", fake)
    stream = await audio.find_stream(_song())
    assert stream.via == "SoundCloud" and audio.YOUTUBE.blocked
    assert sum(url.startswith("ytsearch") for url, _ in fake.calls) == 1


async def test_youtube_link_falls_back_to_soundcloud_by_title(monkeypatch):
    fake = FakeYtdl()
    monkeypatch.setattr(audio, "ytdl_extract", fake)
    track = Track(title="Rick Astley - Never Gonna Give You Up (Official Video) [4K]", artist="Rick Astley",
                  duration=213, playable_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    stream = await audio.find_stream(track)
    assert stream.via == "SoundCloud"
    assert ("scsearch5:Rick Astley Never Gonna Give You Up", "default") in fake.calls


async def test_non_youtube_links_are_not_retried(monkeypatch):
    fake = FakeYtdl()
    monkeypatch.setattr(audio, "ytdl_extract", fake)
    track = Track(title="x", playable_url="https://soundcloud.com/a/song", source="SoundCloud")
    stream = await audio.find_stream(track)
    assert stream.via == "SoundCloud" and len(fake.calls) == 1


def test_video_titles_become_song_searches():
    def clean(title):
        return audio.song_from_video(Track(title=title, artist="T-Series", playable_url="u")).search_query

    assert clean("Kesariya - Brahmāstra | Ranbir Kapoor | Alia Bhatt | Pritam | Arijit Singh") == \
        "Kesariya Brahmāstra Ranbir Kapoor Alia Bhatt Pritam Arijit Singh"
    assert clean("Daft Punk - Get Lucky (Official Audio) ft. Pharrell Williams") == "Daft Punk Get Lucky ft. Pharrell Williams"
    assert clean("Song \u2014 Artist (Lyrics)") == "Song Artist"


def test_youtube_hosts():
    assert audio.is_youtube("https://www.youtube.com/watch?v=x") and audio.is_youtube("https://youtu.be/x")
    assert audio.is_youtube("https://music.youtube.com/watch?v=x")
    assert not audio.is_youtube("https://soundcloud.com/a") and not audio.is_youtube("https://notyoutube.com/x")
