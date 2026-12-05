"""YouTube-only audio: originals first, the link check, other YouTube apps, the tunnel, and never a stand-in."""

import pytest

from gamebot.http import SourceError
from gamebot.music import audio, ytdl
from gamebot.music.models import Stream, Track
from gamebot.music.ytdl import BotCheckError, is_bot_check

PROXY = "http://127.0.0.1:25345"
BOT_WALL = "[youtube] abcdefghijk: Sign in to confirm you're not a bot. Use --cookies"


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    """Returns the tunnel checks that stalled requests asked for."""
    monkeypatch.setattr(audio, "YOUTUBE", audio.YouTubeAccess())
    checks = []

    async def tunnel():
        return PROXY

    async def recheck(reason):
        checks.append(reason)
        return True

    monkeypatch.setattr(audio, "youtube_proxy", tunnel)
    monkeypatch.setattr(audio, "recheck_tunnel", recheck)
    return checks


class FakeYouTube:
    """Answers like yt-dlp. `refused_apps` get the bot wall; `dead_links` apps get links that 403."""

    def __init__(self, music=(), search=(), lengths=None, refused_apps=(), search_refused=False):
        self.music, self.search, self.lengths = list(music), list(search), lengths or {}
        self.refused_apps, self.search_refused = set(refused_apps), search_refused
        self.calls = []

    async def __call__(self, url, *, flat=False, limit=None, audio=False, clients=None, proxy=ytdl.AUTO):
        app = "+".join(clients) if clients else "default"
        self.calls.append((url, app, proxy))
        if url.startswith("https://music.youtube.com/search"):
            if self.search_refused:
                raise BotCheckError(BOT_WALL)
            return {"entries": self.music}
        if url.startswith("ytsearch"):
            if self.search_refused:
                raise BotCheckError(BOT_WALL)
            return {"entries": self.search}
        if "soundcloud.com" in url:
            preview = "preview" in url
            return {"url": "https://cf-media.sndcdn.com/" + ("preview/a.mp3" if preview else "a.mp3"),
                    "acodec": "mp3", "ext": "mp3", "duration": 30 if preview else 200, "extractor_key": "Soundcloud"}
        if "unavailable" in url:
            raise SourceError("[youtube] x: Video unavailable")
        if app in self.refused_apps:
            raise BotCheckError(BOT_WALL)
        opus = app in ("visionos", "default")
        return {"url": f"https://rr1.googlevideo.com/{app}", "acodec": "opus" if opus else "mp4a.40.2",
                "ext": "webm" if opus else "m4a", "duration": self.lengths.get(url, 189),
                "extractor_key": "Youtube", "title": "Song"}


@pytest.fixture
def links(monkeypatch):
    """Apps whose audio links YouTube refuses (403)."""
    dead = set()

    async def fake_link_works(stream: Stream) -> bool:
        return stream.url.rsplit("/", 1)[-1] not in dead

    monkeypatch.setattr(audio, "link_works", fake_link_works)
    return dead


def _memories():
    return Track(title="Memories", artist="Maroon 5", duration=189, source="Spotify")


def _use(monkeypatch, fake):
    monkeypatch.setattr(audio, "ytdl_extract", fake)
    return fake


# ------------------------------------------------------------------ finding the original

async def test_original_comes_from_youtube_music_through_the_tunnel(monkeypatch, links):
    fake = _use(monkeypatch, FakeYouTube(music=[
        {"title": "Memories", "url": "https://music.youtube.com/watch?v=orig"},
        {"title": "Sugar", "url": "https://music.youtube.com/watch?v=sugar"},
    ]))
    stream = await audio.find_stream(_memories())
    assert stream.via == "YouTube" and stream.proxy == PROXY
    assert ("https://music.youtube.com/watch?v=orig", "visionos", PROXY) in fake.calls
    assert not any(url.startswith("ytsearch") for url, _, _ in fake.calls)


async def test_remix_titles_are_not_taken_from_youtube_music(monkeypatch, links):
    fake = _use(monkeypatch, FakeYouTube(
        music=[{"title": "Memories (Remix)", "url": "https://music.youtube.com/watch?v=remix"}],
        search=[{"url": "https://www.youtube.com/watch?v=cover", "title": "Memories cover", "duration": 200},
                {"url": "https://www.youtube.com/watch?v=video", "title": "Maroon 5 - Memories (Official Video)", "duration": 195}],
    ))
    await audio.find_stream(_memories())
    watched = [url for url, _, _ in fake.calls if "watch" in url]
    assert watched == ["https://www.youtube.com/watch?v=video"]


async def test_wrong_length_falls_back_to_a_normal_search(monkeypatch, links):
    fake = _use(monkeypatch, FakeYouTube(
        music=[{"title": "Memories", "url": "https://music.youtube.com/watch?v=extended"}],
        search=[{"url": "https://www.youtube.com/watch?v=right", "title": "Maroon 5 - Memories", "duration": 189}],
        lengths={"https://music.youtube.com/watch?v=extended": 300},
    ))
    stream = await audio.find_stream(_memories())
    assert stream.via == "YouTube"
    assert [url for url, _, _ in fake.calls if "watch" in url][-1] == "https://www.youtube.com/watch?v=right"


def test_title_matching():
    def match(want, got):
        return audio.title_matches(Track(title=want), got)

    assert match("Kesariya", 'Kesariya (From "Brahmastra")')
    assert match("Get Lucky (feat. Pharrell Williams & Nile Rodgers)", "Get Lucky (feat. Pharrell Williams and Nile Rodgers)")
    assert not match("Memories", "Memories (Remix)")
    assert not match("Treat You Better", "In My Blood")
    assert match("Numb (Live)", "Numb (Live)")


# ------------------------------------------------------------------ refusals

async def test_visionos_serves_opus_first(monkeypatch, links):
    fake = _use(monkeypatch, FakeYouTube())
    stream = await audio.find_stream(Track(title="x", playable_url="https://www.youtube.com/watch?v=t"))
    assert stream.is_opus and stream.url.endswith("/visionos")  # passed to Discord untouched
    assert [app for url, app, _ in fake.calls] == ["visionos"]
    assert audio.YOUTUBE.served_by == {"visionos": 1} and audio.YOUTUBE.re_encoded == 0


async def test_a_refused_audio_link_is_retried_as_another_app(monkeypatch, links):
    links.update({"visionos", "default"})  # e.g. "Treat You Better": the Opus apps' links 403
    fake = _use(monkeypatch, FakeYouTube())
    stream = await audio.find_stream(Track(title="x", playable_url="https://www.youtube.com/watch?v=t"))
    assert stream.url.endswith("/ios_producer") and not stream.is_opus
    assert [app for url, app, _ in fake.calls] == ["visionos", "default", "ios_producer"]
    assert audio.YOUTUBE.rescued == 1 and audio.YOUTUBE.re_encoded == 1
    assert audio.YOUTUBE.health()["served_by"] == {"ios_producer": 1}


async def test_full_refusal_stops_and_leaves_youtube_alone(monkeypatch, links):
    fake = _use(monkeypatch, FakeYouTube(refused_apps={"visionos", "default", "ios_producer", "tv_simply", "mweb"}))
    track = Track(title="x", playable_url="https://www.youtube.com/watch?v=t")
    with pytest.raises(BotCheckError, match="refusing this server"):
        await audio.find_stream(track)
    assert audio.YOUTUBE.blocked and audio.YOUTUBE.blocks == 1
    fake.calls.clear()
    with pytest.raises(BotCheckError):
        await audio.find_stream(track)
    assert fake.calls == []  # not asked again during the pause


async def test_refused_search_pauses_youtube(monkeypatch, links):
    _use(monkeypatch, FakeYouTube(search_refused=True))
    with pytest.raises(BotCheckError):
        await audio.find_stream(_memories())
    assert audio.YOUTUBE.blocked


async def test_no_other_service_is_ever_used(monkeypatch, links):
    fake = _use(monkeypatch, FakeYouTube(search_refused=True))
    with pytest.raises(BotCheckError):
        await audio.find_stream(_memories())
    assert not any("scsearch" in url or "soundcloud" in url for url, _, _ in fake.calls)


async def test_unavailable_videos_are_not_retried(monkeypatch, links):
    fake = _use(monkeypatch, FakeYouTube())
    with pytest.raises(SourceError, match="unavailable"):
        await audio.find_stream(Track(title="x", playable_url="https://www.youtube.com/watch?v=unavailable"))
    assert [app for _, app, _ in fake.calls] == ["visionos", "default"]  # the default apps decide


async def test_pasted_soundcloud_links_play_but_previews_are_refused(monkeypatch, links):
    _use(monkeypatch, FakeYouTube())
    stream = await audio.find_stream(Track(title="x", playable_url="https://soundcloud.com/a/song", source="SoundCloud"))
    assert stream.via == "SoundCloud" and stream.proxy is None
    with pytest.raises(SourceError, match="30-second preview"):
        await audio.find_stream(Track(title="x", playable_url="https://soundcloud.com/a/preview", source="SoundCloud"))


def test_bot_wall_and_rate_limit_are_recognised():
    assert is_bot_check("ERROR: [youtube] x: Sign in to confirm you're not a bot.")
    assert is_bot_check("This content isn't available, try again later. The current session has been rate-limited by YouTube")
    assert not is_bot_check("Video unavailable")


# ------------------------------------------------------------------ the tunnel

async def test_only_youtube_requests_use_the_tunnel(monkeypatch):
    seen = {}

    async def tunnel():
        return PROXY

    def fake_extract(url, opts):
        seen[url] = opts.get("proxy")
        return {}

    monkeypatch.setattr(ytdl, "youtube_proxy", tunnel)
    monkeypatch.setattr(ytdl, "_extract", fake_extract)
    for url in ("https://www.youtube.com/watch?v=x", "https://music.youtube.com/search?q=x#songs", "ytsearch5:x",
                "https://youtu.be/x", "https://soundcloud.com/a/b", "https://bandcamp.com/x"):
        await ytdl.ytdl_extract(url)
    assert seen["https://www.youtube.com/watch?v=x"] == PROXY and seen["ytsearch5:x"] == PROXY
    assert seen["https://music.youtube.com/search?q=x#songs"] == PROXY and seen["https://youtu.be/x"] == PROXY
    assert seen["https://soundcloud.com/a/b"] is None and seen["https://bandcamp.com/x"] is None
    await ytdl.ytdl_extract("https://www.youtube.com/watch?v=direct", proxy=None)
    assert seen["https://www.youtube.com/watch?v=direct"] is None


def test_ffmpeg_streams_youtube_audio_through_the_same_proxy():
    import shlex

    opts = audio.ffmpeg_options(Stream(url="https://rr1.googlevideo.com/a", proxy=PROXY, is_opus=True))
    args = shlex.split(opts["before_options"])
    assert args[args.index("-http_proxy") + 1] == PROXY
    assert "-http_proxy" not in audio.ffmpeg_options(Stream(url="https://cf-media.sndcdn.com/a.mp3"))["before_options"]


def test_ffmpeg_reads_at_a_steady_pace():
    import shlex

    opts = audio.ffmpeg_options(Stream(url="https://rr1.googlevideo.com/a"))
    args = shlex.split(opts["before_options"])  # input options: discord.py puts them before -i
    assert args[args.index("-readrate") + 1] == "1.5" and args[args.index("-readrate_initial_burst") + 1] == "3"
    out = shlex.split(opts["options"])  # output options: small Ogg pages so a paced reader never waits a full second
    assert out[out.index("-page_duration") + 1] == "20000" and "-vn" in out


def test_youtube_hosts():
    assert audio.is_youtube("https://www.youtube.com/watch?v=x") and audio.is_youtube("https://youtu.be/x")
    assert audio.is_youtube("https://music.youtube.com/watch?v=x")
    assert not audio.is_youtube("https://soundcloud.com/a") and not audio.is_youtube("https://notyoutube.com/x")


# ------------------------------------------------------------------ switching WARP exits

def _exits(monkeypatch, start="ipv6", refused=("ipv6",)):
    """A fake tunnel: YouTube refuses the exits in `refused`; switching moves to the next exit once."""
    state = {"exit": start, "switches": []}

    async def fake_switch(from_family, reason):
        state["switches"].append((from_family, reason))
        if from_family == state["exit"] and len(state["switches"]) == 1:
            state["exit"] = "ipv4" if from_family == "ipv6" else "ipv6"
            return True
        return False

    monkeypatch.setattr(audio, "current_exit", lambda: state["exit"])
    monkeypatch.setattr(audio, "switch_exit", fake_switch)
    return state


class ExitAwareYouTube(FakeYouTube):
    def __init__(self, state, refused_exits, **kw):
        super().__init__(**kw)
        self.state, self.refused_exits = state, set(refused_exits)

    async def __call__(self, url, **kw):
        if "watch" in url and self.state["exit"] in self.refused_exits:
            self.calls.append((url, self.state["exit"], kw.get("proxy")))
            raise BotCheckError(BOT_WALL)
        return await super().__call__(url, **kw)


async def test_refused_exit_switches_to_the_other_and_plays(monkeypatch, links):
    state = _exits(monkeypatch)
    _use(monkeypatch, ExitAwareYouTube(state, {"ipv6"}))
    stream = await audio.find_stream(Track(title="x", playable_url="https://www.youtube.com/watch?v=t"))
    assert stream.via == "YouTube" and state["exit"] == "ipv4"
    assert state["switches"] == [("ipv6", "song request")] and not audio.YOUTUBE.blocked


async def test_both_exits_refused_stops_with_the_message(monkeypatch, links):
    state = _exits(monkeypatch)
    _use(monkeypatch, ExitAwareYouTube(state, {"ipv6", "ipv4"}))
    with pytest.raises(BotCheckError, match="refusing this server"):
        await audio.find_stream(Track(title="x", playable_url="https://www.youtube.com/watch?v=t"))
    assert [f for f, _ in state["switches"]] == ["ipv6", "ipv4"] and audio.YOUTUBE.blocked


async def test_refused_search_also_switches_exits(monkeypatch, links):
    state = _exits(monkeypatch)
    refused_search = {"ipv6"}

    class SearchRefusing(FakeYouTube):
        async def __call__(self, url, **kw):
            if url.startswith("https://music.youtube.com/search") and state["exit"] in refused_search:
                raise BotCheckError(BOT_WALL)
            return await super().__call__(url, **kw)

    _use(monkeypatch, SearchRefusing(music=[{"title": "Memories", "url": "https://music.youtube.com/watch?v=orig"}]))
    stream = await audio.find_stream(_memories())
    assert stream.via == "YouTube" and state["switches"] == [("ipv6", "search")]


async def test_unavailable_youtube_music_version_falls_back_to_a_normal_search(monkeypatch, links):
    class MusicVersionUnavailable(FakeYouTube):
        async def __call__(self, url, **kw):
            if url == "https://music.youtube.com/watch?v=orig":
                self.calls.append((url, "default", kw.get("proxy")))
                raise SourceError("[youtube] orig: Video unavailable. This video is not available")
            return await super().__call__(url, **kw)

    fake = _use(monkeypatch, MusicVersionUnavailable(
        music=[{"title": "Memories", "url": "https://music.youtube.com/watch?v=orig"}],
        search=[{"url": "https://www.youtube.com/watch?v=video", "title": "Maroon 5 - Memories (Official Video)", "duration": 190}],
    ))
    stream = await audio.find_stream(_memories())
    assert stream.via == "YouTube"
    assert [url for url, _, _ in fake.calls if "watch" in url][-1] == "https://www.youtube.com/watch?v=video"


async def test_a_403_during_lookup_tries_the_next_app(monkeypatch, links):
    class ForbiddenDefault(FakeYouTube):
        async def __call__(self, url, **kw):
            clients = kw.get("clients")
            if "watch" in url and clients in (("visionos",), None):
                self.calls.append((url, "+".join(clients) if clients else "default", kw.get("proxy")))
                raise SourceError("[youtube] x: Unable to download API page: HTTP Error 403: Forbidden")
            return await super().__call__(url, **kw)

    fake = _use(monkeypatch, ForbiddenDefault())
    stream = await audio.find_stream(Track(title="x", playable_url="https://www.youtube.com/watch?v=t"))
    assert stream.url.endswith("/ios_producer")
    assert [app for _, app, _ in fake.calls] == ["visionos", "default", "ios_producer"]


# ------------------------------------------------------------------ stalls (network hiccups, not refusals)

STALL = 'query "Maroon 5 Memories" page 1: Unable to download API page: Read timed out. (read timeout=8)'


class StallingYouTube(FakeYouTube):
    """Stalls the first `stalls` requests whose URL starts with `prefix`."""

    def __init__(self, prefix, stalls=1, **kw):
        super().__init__(**kw)
        self.prefix, self.stalls = prefix, stalls

    async def __call__(self, url, **kw):
        if url.startswith(self.prefix) and self.stalls:
            self.stalls -= 1
            clients = kw.get("clients")
            self.calls.append((url, "+".join(clients) if clients else "default", kw.get("proxy")))
            raise SourceError(STALL)
        return await super().__call__(url, **kw)


async def test_a_stalled_youtube_music_search_goes_straight_to_the_normal_search(monkeypatch, links, fresh_state):
    fake = _use(monkeypatch, StallingYouTube(
        "https://music.youtube.com/search",
        search=[{"url": "https://www.youtube.com/watch?v=right", "title": "Maroon 5 - Memories (Official Audio)", "duration": 189}],
    ))
    stream = await audio.find_stream(_memories())
    assert stream.via == "YouTube" and fresh_state == ["search stalled"]  # the tunnel was checked
    music_searches = [u for u, _, _ in fake.calls if u.startswith("https://music.youtube.com/search")]
    assert len(music_searches) == 1  # not asked again: www.youtube.com is the second try
    assert [u for u, _, _ in fake.calls if "watch" in u] == ["https://www.youtube.com/watch?v=right"]


async def test_a_stalled_normal_search_is_tried_once_more(monkeypatch, fresh_state):
    fake = _use(monkeypatch, StallingYouTube("ytsearch", search=[{"url": "https://www.youtube.com/watch?v=k"}]))
    found = await audio.youtube_lookup("ytsearch1:Kesariya Arijit Singh")
    assert found["entries"] and len(fake.calls) == 2 and fresh_state == ["search stalled"]


async def test_a_refused_search_is_tried_once_more_without_a_tunnel_check(monkeypatch, fresh_state):
    tries = []

    async def forbidden_once(url, **kw):
        tries.append(url)
        if len(tries) == 1:
            raise SourceError("Unable to download API page: HTTP Error 403: Forbidden")
        return {"entries": []}

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(audio, "ytdl_extract", forbidden_once)
    monkeypatch.setattr(audio.asyncio, "sleep", no_wait)
    await audio.youtube_lookup("ytsearch1:x")
    assert len(tries) == 2 and fresh_state == []


async def test_a_stalled_audio_lookup_is_asked_again_as_the_same_app(monkeypatch, links, fresh_state):
    fake = _use(monkeypatch, StallingYouTube("https://www.youtube.com/watch"))
    stream = await audio.find_stream(Track(title="x", playable_url="https://www.youtube.com/watch?v=t"))
    assert stream.is_opus and stream.client == "visionos"
    assert [app for _, app, _ in fake.calls] == ["visionos", "visionos"] and fresh_state == ["visionos stalled"]


async def test_youtube_that_keeps_stalling_gives_up_quickly(monkeypatch, links, fresh_state):
    fake = _use(monkeypatch, StallingYouTube(
        "https://music.youtube.com/watch", stalls=99,
        music=[{"title": "Memories", "url": "https://music.youtube.com/watch?v=orig"}],
        search=[{"url": "https://www.youtube.com/watch?v=video", "title": "Maroon 5 - Memories", "duration": 189}],
    ))
    with pytest.raises(audio.NoAnswer, match="didn't answer in time"):
        await audio.find_stream(_memories())
    # Two tries as the first app, then it stops: no other apps and no second search wait on the same stall.
    assert [app for u, app, _ in fake.calls if "watch" in u] == ["visionos", "visionos"]
    assert not any(u.startswith("ytsearch") for u, _, _ in fake.calls)


def test_stalls_are_told_apart_from_refusals_and_missing_videos():
    for text in (STALL, "Connection reset by peer", "Unable to download API page: HTTP Error 503: Service Unavailable",
                 "Unable to connect to proxy"):
        assert audio._is_transient(SourceError(text)), text
    for text in ("[youtube] x: Video unavailable", "HTTP Error 403: Forbidden", "Sign in to confirm you're not a bot"):
        assert not audio._is_transient(SourceError(text)), text


async def test_youtube_requests_fail_fast_when_they_stall(monkeypatch):
    seen = {}

    async def tunnel():
        return PROXY

    def fake_extract(url, opts):
        seen[url] = (opts["socket_timeout"], opts["extractor_retries"])
        return {}

    monkeypatch.setattr(ytdl, "youtube_proxy", tunnel)
    monkeypatch.setattr(ytdl, "_extract", fake_extract)
    await ytdl.ytdl_extract("https://www.youtube.com/watch?v=x")
    await ytdl.ytdl_extract("ytsearch1:x", flat=True)
    await ytdl.ytdl_extract("https://soundcloud.com/a/b")
    assert seen["https://www.youtube.com/watch?v=x"] == seen["ytsearch1:x"] == (ytdl.YOUTUBE_SOCKET_TIMEOUT, 0)
    assert seen["https://soundcloud.com/a/b"] == (ytdl.SOCKET_TIMEOUT, 1)
    assert ytdl.YOUTUBE_SOCKET_TIMEOUT < ytdl.SOCKET_TIMEOUT


async def test_a_stall_is_recognised_even_when_the_error_is_long(monkeypatch):
    """yt-dlp's message is cut to 300 characters for display; a long song name must not hide "timed out"."""
    import yt_dlp

    def stalls(url, opts):
        raise yt_dlp.utils.DownloadError(
            'ERROR: [youtube:search] query "' + "very long song name " * 20 + '" page 1: '
            "Unable to download API page: Read timed out. (read timeout=8)"
        )

    async def tunnel():
        return PROXY

    monkeypatch.setattr(ytdl, "youtube_proxy", tunnel)
    monkeypatch.setattr(ytdl, "_extract", stalls)
    with pytest.raises(ytdl.StalledError) as caught:
        await ytdl.ytdl_extract("ytsearch1:x", flat=True)
    assert len(str(caught.value)) <= 300 and audio._is_transient(caught.value)


async def test_lookups_are_counted_by_where_they_ran(monkeypatch):
    async def tunnel():
        return PROXY

    class Helper:
        async def extract(self, url, opts):
            return {}

    monkeypatch.setattr(ytdl, "youtube_proxy", tunnel)
    monkeypatch.setattr(ytdl, "_extract", lambda url, opts: {})
    monkeypatch.setattr(ytdl, "get_worker", lambda: Helper())
    monkeypatch.setattr(ytdl, "RUNS", {"bot": 0, "helper": 0})
    await ytdl.ytdl_extract("ytsearch1:x", flat=True)  # e.g. /play: in the bot

    async def prefetch():
        ytdl.BACKGROUND.set(True)  # like the player's next-song task
        await ytdl.ytdl_extract("https://www.youtube.com/watch?v=next", audio=True)

    import asyncio

    await asyncio.create_task(prefetch())
    assert ytdl.RUNS == {"bot": 1, "helper": 1}


# ------------------------------------------------------------------ the tunnel restarting (Plan 1.2)

async def test_no_direct_youtube_requests_while_the_tunnel_restarts(monkeypatch, links):
    async def no_proxy():
        return None

    fake = _use(monkeypatch, FakeYouTube(search=[{"url": "https://www.youtube.com/watch?v=k"}]))
    monkeypatch.setattr(audio, "youtube_proxy", no_proxy)
    monkeypatch.setattr(audio, "tunnel_expected", lambda: True)
    with pytest.raises(ytdl.TunnelNotReady, match="tunnel is restarting"):
        await audio.find_stream(Track(title="x", playable_url="https://www.youtube.com/watch?v=t"))
    assert fake.calls == [] and not audio.YOUTUBE.blocked  # nothing sent, YouTube not paused


async def test_a_search_while_the_tunnel_restarts_neither_switches_nor_pauses(monkeypatch):
    switched = []

    async def not_ready(url, **kw):
        raise ytdl.TunnelNotReady(ytdl.TUNNEL_NOT_READY)

    async def fake_switch(from_family, reason):
        switched.append(from_family)
        return True

    monkeypatch.setattr(audio, "ytdl_extract", not_ready)
    monkeypatch.setattr(audio, "switch_exit", fake_switch)
    with pytest.raises(ytdl.TunnelNotReady):
        await audio.youtube_lookup("ytsearch1:x")
    assert switched == [] and not audio.YOUTUBE.blocked


async def test_ytdl_refuses_to_send_youtube_direct_while_the_tunnel_restarts(monkeypatch):
    async def no_proxy():
        return None

    ran = []
    monkeypatch.setattr(ytdl, "youtube_proxy", no_proxy)
    monkeypatch.setattr(ytdl, "tunnel_expected", lambda: True)
    monkeypatch.setattr(ytdl, "_extract", lambda url, opts: ran.append(url) or {})
    with pytest.raises(ytdl.TunnelNotReady):
        await ytdl.ytdl_extract("ytsearch1:x", flat=True)
    await ytdl.ytdl_extract("https://soundcloud.com/a/b")  # other sites never used the tunnel
    assert ran == ["https://soundcloud.com/a/b"]


async def test_without_a_tunnel_youtube_goes_direct(monkeypatch):
    """Local development has no WARP tools: that is not "restarting"."""
    from gamebot.music import warp

    monkeypatch.setattr(warp, "TUNNEL", None)
    assert warp.tunnel_expected() is False
