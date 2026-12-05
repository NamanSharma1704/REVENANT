"""Music link parsing, using trimmed real responses captured on 30 Nov 2026."""

import json

import pytest

from gamebot.http import SourceError
from gamebot.music import sources
from gamebot.music.sources import (
    MusicResolver,
    UnsupportedLink,
    parse_apple_playlist,
    parse_deezer,
    parse_itunes_lookup,
    parse_spotify_embed,
    parse_ytdl,
)
from tests.conftest import FIXTURES

MUSIC = FIXTURES / "music"


def _text(name):
    return (MUSIC / name).read_text(encoding="utf-8")


# ------------------------------------------------------------------ Spotify

def test_spotify_playlist_has_tracks_and_cover():
    tracks, collection = parse_spotify_embed(_text("spotify_embed_playlist.html"), "playlist")
    assert collection.name == "Today’s Top Hits" and collection.artwork.startswith("https://")
    assert len(tracks) == 3 and all(t.source == "Spotify" and t.artist for t in tracks)
    assert tracks[0].url.startswith("https://open.spotify.com/track/")
    assert tracks[0].playable_url is None  # Spotify audio can't be streamed; matched on YouTube later


def test_spotify_album_tracks_use_the_album_cover():
    tracks, collection = parse_spotify_embed(_text("spotify_embed_album.html"), "album")
    assert collection.name == "Random Access Memories"
    assert all(t.artwork == collection.artwork for t in tracks)


def test_spotify_single_track():
    [track], collection = parse_spotify_embed(_text("spotify_embed_track.html"), "track")
    assert collection is None
    assert track.title.startswith("Get Lucky") and "Daft Punk" in track.artist
    assert 360 < track.duration < 375 and track.artwork


# ------------------------------------------------------------------ Apple Music

def test_itunes_album_lookup_gives_600px_art():
    tracks, collection = parse_itunes_lookup(json.loads(_text("itunes_album.json")))
    assert collection.name == "Random Access Memories" and collection.artwork.endswith("600x600bb.jpg")
    assert len(tracks) == 3 and all(t.artwork.endswith("600x600bb.jpg") for t in tracks)
    assert tracks[0].artist == "Daft Punk" and tracks[0].duration > 200


def test_apple_playlist_page():
    tracks, collection = parse_apple_playlist(_text("apple_playlist.html"))
    assert collection.name == "Today's Hits"
    assert collection.artwork and "{w}" not in collection.artwork
    assert len(tracks) == 3 and all(t.artist and t.duration and "{w}" not in t.artwork for t in tracks)


# ------------------------------------------------------------------ Deezer

def test_deezer_playlist_and_track():
    tracks, collection = parse_deezer("playlist", json.loads(_text("deezer_playlist.json")))
    assert collection.name == "Top Worldwide" and collection.artwork and collection.total == 100
    assert len(tracks) == 3 and all(t.artwork and t.artist for t in tracks)
    [track], none = parse_deezer("track", json.loads(_text("deezer_track.json")))
    assert none is None and track.title == "Harder, Better, Faster, Stronger" and track.artist == "Daft Punk"


def test_deezer_error_is_reported():
    with pytest.raises(sources.SourceError):
        parse_deezer("track", {"error": {"message": "no data"}})


# ------------------------------------------------------------------ yt-dlp results

def test_ytdl_single_video_is_playable():
    info = {"extractor_key": "Youtube", "title": "Song", "uploader": "Artist", "duration": 200,
            "webpage_url": "https://www.youtube.com/watch?v=abc", "thumbnail": "https://i.ytimg.com/a.jpg"}
    [track], collection = parse_ytdl(info)
    assert collection is None and track.playable_url == info["webpage_url"] and track.source == "YouTube"


def test_ytdl_playlist_keeps_its_cover_and_search_does_not():
    entries = [{"ie_key": "Youtube", "url": "https://www.youtube.com/watch?v=1", "title": "One", "duration": 100,
                "thumbnails": [{"url": "https://i.ytimg.com/1.jpg"}]}]
    playlist = {"_type": "playlist", "extractor_key": "YoutubeTab", "title": "Mix", "entries": entries,
                "thumbnails": [{"url": "https://i.ytimg.com/cover.jpg"}], "webpage_url": "https://www.youtube.com/playlist?list=x"}
    tracks, collection = parse_ytdl(playlist)
    assert collection.name == "Mix" and collection.artwork == "https://i.ytimg.com/cover.jpg" and len(tracks) == 1
    search = {"_type": "playlist", "extractor_key": "YoutubeSearch", "entries": entries}
    tracks, collection = parse_ytdl(search)
    assert collection is None and len(tracks) == 1


# ------------------------------------------------------------------ routing

class FakeHttp:
    def __init__(self, text=None, json_data=None):
        self.text, self.json_data, self.calls = text, json_data, []

    async def get_text(self, url, **kwargs):
        self.calls.append(url)
        return self.text

    async def get_json(self, url, **kwargs):
        self.calls.append((url, kwargs.get("params")))
        return self.json_data

    async def final_url(self, url):
        return "https://open.spotify.com/track/69kOkLUCkxIZYexIgSG8rq"


async def test_amazon_links_are_refused_clearly():
    with pytest.raises(UnsupportedLink, match="song name"):
        await MusicResolver(FakeHttp()).resolve("https://music.amazon.in/albums/B00CQ0MQMO")


async def test_spotify_intl_and_short_links_route_to_spotify():
    http = FakeHttp(text=_text("spotify_embed_track.html"))
    res = await MusicResolver(http).resolve("https://open.spotify.com/intl-de/track/69kOkLUCkxIZYexIgSG8rq?si=x")
    assert res.tracks[0].source == "Spotify" and http.calls == ["https://open.spotify.com/embed/track/69kOkLUCkxIZYexIgSG8rq"]
    res = await MusicResolver(http).resolve("check this https://spotify.link/abc123")
    assert res.tracks[0].source == "Spotify"


async def test_apple_song_link_uses_the_track_id():
    http = FakeHttp(json_data=json.loads(_text("itunes_album.json")))
    track_id = json.loads(_text("itunes_album.json"))["results"][2]["trackId"]
    res = await MusicResolver(http).resolve(f"https://music.apple.com/in/album/random-access-memories/617154241?i={track_id}")
    assert len(res.tracks) == 1 and str(track_id) in res.tracks[0].url
    assert http.calls[0][1]["id"] == str(track_id) and http.calls[0][1]["country"] == "in"


async def test_playlist_tracks_remember_their_collection():
    http = FakeHttp(json_data=json.loads(_text("deezer_playlist.json")))
    res = await MusicResolver(http).resolve("https://www.deezer.com/en/playlist/3155776842")
    assert res.collection.name == "Top Worldwide"
    assert [t.position for t in res.tracks] == [1, 2, 3] and all(t.collection is res.collection for t in res.tracks)


KESARIYA = {"_type": "playlist", "extractor_key": "YoutubeSearch",
            "entries": [{"ie_key": "Youtube", "url": "https://www.youtube.com/watch?v=k", "title": "Kesariya"}]}


@pytest.fixture
def youtube(monkeypatch):
    """/play's YouTube lookups go through audio.youtube_lookup, like the player's. Returns the URLs asked for."""
    from gamebot.music import audio

    seen = []
    monkeypatch.setattr(audio, "YOUTUBE", audio.YouTubeAccess())

    async def recheck(reason):
        return True

    monkeypatch.setattr(audio, "recheck_tunnel", recheck)
    return seen


async def test_text_is_searched_on_youtube(monkeypatch, youtube):
    from gamebot.music import audio

    async def fake_extract(url, **kwargs):
        youtube.append(url)
        return KESARIYA

    monkeypatch.setattr(audio, "ytdl_extract", fake_extract)
    res = await MusicResolver(FakeHttp()).resolve("Kesariya Arijit Singh")
    assert youtube == ["ytsearch1:Kesariya Arijit Singh"] and res.tracks[0].title == "Kesariya"


async def test_a_stalled_play_search_is_tried_once_more(monkeypatch, youtube):
    """A network hiccup used to fail /play outright; now it is asked again, like the player's searches."""
    from gamebot.music import audio

    async def stalls_once(url, **kwargs):
        youtube.append(url)
        if len(youtube) == 1:
            raise SourceError("Unable to download API page: Read timed out. (read timeout=8)")
        return KESARIYA

    monkeypatch.setattr(audio, "ytdl_extract", stalls_once)
    res = await MusicResolver(FakeHttp()).resolve("Kesariya Arijit Singh")
    assert len(youtube) == 2 and res.tracks[0].title == "Kesariya"
