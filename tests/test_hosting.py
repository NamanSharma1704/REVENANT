"""Free-tier hosting support: config, /healthz, restart seeding, channels from the environment."""

from datetime import date, datetime, timezone
from types import SimpleNamespace

import discord
import pytest
from aiohttp.test_utils import TestClient, TestServer

from gamebot.config import ConfigError, load_settings
from gamebot.discord_ui.bot import GameBot
from gamebot.discord_ui.notifier import Notifier, RestartSeeder
from gamebot.models import GamePassEntry
from gamebot.web import HealthServer

NOW = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)


# ------------------------------------------------------------------ config

def _load(monkeypatch, **env):
    for key in ("PORT", "RENDER", "KEEP_ALIVE", "KEEP_ALIVE_URL", "RENDER_EXTERNAL_URL", "EPHEMERAL_STORAGE",
                "EPIC_CHANNEL_ID", "DEALS_CHANNEL_ID", "GP_ADDED_CHANNEL_ID", "GP_LEAVING_CHANNEL_ID",
                "GP_UPCOMING_CHANNEL_ID", "LEAVING_REMINDERS", "ALL_FEEDS_CHANNEL_IDS"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return load_settings(env_file=None, require_token=False)


def test_hosting_settings_from_environment(monkeypatch):
    s = _load(monkeypatch, PORT="10000", KEEP_ALIVE="true", RENDER_EXTERNAL_URL="https://revenant.onrender.com/",
              EPHEMERAL_STORAGE="true", EPIC_CHANNEL_ID="111", DEALS_CHANNEL_ID="0", GP_LEAVING_CHANNEL_ID="333",
              LEAVING_REMINDERS="false")
    assert s.port == 10000
    assert s.keep_alive_url == "https://revenant.onrender.com"
    assert s.ephemeral_storage is True
    assert s.env_channels == {"epic": (111,), "gp_leaving": (333,)}  # 0 and unset mean "not configured"
    assert s.env_leaving_reminders is False


def test_several_servers_and_all_feeds_channels(monkeypatch):
    s = _load(monkeypatch, ALL_FEEDS_CHANNEL_IDS="111, 222", DEALS_CHANNEL_ID="333,111", EPIC_CHANNEL_ID="0")
    assert s.env_channels["epic"] == (111, 222)
    assert s.env_channels["deals"] == (111, 222, 333)  # merged with ALL_FEEDS, duplicate 111 dropped
    assert set(s.env_channels) == {"epic", "deals", "gp_added", "gp_leaving", "gp_upcoming"}


def test_bad_channel_list_is_a_config_error(monkeypatch):
    with pytest.raises(ConfigError):
        _load(monkeypatch, ALL_FEEDS_CHANNEL_IDS="111,#announcements")


def test_hosting_defaults_change_nothing(monkeypatch):
    s = _load(monkeypatch)
    assert (s.port, s.keep_alive_url, s.ephemeral_storage, s.env_channels, s.env_leaving_reminders) == (None, None, False, {}, None)


def test_blank_port_on_render_still_serves_health(monkeypatch):
    # e.g. an imported .env file containing "PORT=" on Render
    assert _load(monkeypatch, RENDER="true", PORT="").port == 10000
    assert _load(monkeypatch, PORT="").port is None  # not on Render: no server


def test_example_env_file_is_safe_to_import_into_render(monkeypatch, tmp_path):
    """Importing .env.example's settings must not switch off the free-plan behaviour."""
    from dotenv import dotenv_values

    values = dotenv_values(".env.example")
    for key in ("PORT", "KEEP_ALIVE", "KEEP_ALIVE_URL", "EPHEMERAL_STORAGE", "RENDER"):
        assert key not in values, f"{key} must stay commented out in .env.example"


def test_keep_alive_without_a_url_is_off(monkeypatch):
    # The same .env works on a PC: Render always provides RENDER_EXTERNAL_URL, a PC has nothing to ping.
    assert _load(monkeypatch, KEEP_ALIVE="true").keep_alive_url is None


# ------------------------------------------------------------------ /healthz

async def test_health_endpoint_reports_status_without_secrets():
    state = {"ok": False}

    async def status():
        return state["ok"], {"status": "ok" if state["ok"] else "starting", "servers": 1}

    async with TestClient(TestServer(HealthServer(status, port=0).build_app())) as client:
        resp = await client.get("/healthz")
        assert resp.status == 503 and (await resp.json())["status"] == "starting"
        state["ok"] = True
        resp = await client.get("/healthz")
        assert resp.status == 200 and (await resp.json()) == {"status": "ok", "servers": 1}
        assert (await client.get("/")).status == 200


async def test_health_endpoint_survives_a_broken_status_check():
    async def broken():
        raise RuntimeError("db gone")

    async with TestClient(TestServer(HealthServer(broken, port=0).build_app())) as client:
        resp = await client.get("/healthz")
        assert resp.status == 503 and (await resp.json()) == {"status": "error"}


# ------------------------------------------------------------------ restart seeding

class _Channel(discord.abc.Messageable):
    def __init__(self):
        self.sent = []

    async def _get_channel(self):  # pragma: no cover
        return self

    async def send(self, *, embeds, allowed_mentions=None, **kwargs):
        self.sent.append(embeds)
        return SimpleNamespace(id=1)


async def _queue(repo, kind, key):
    entry = GamePassEntry("upcoming", key, date(2026, 12, 9), "December 9", ("PC",))
    payload = {"entry": entry, "article": None}
    await repo.enqueue(kind, key, payload, NOW, group_key=f"{key}|g")


async def test_seeder_records_first_sync_silently_then_posts_normally(repo, settings):
    await repo.set_guild_channel(1, "gp_upcoming", 10, NOW)
    channel = _Channel()
    notifier = Notifier(SimpleNamespace(get_channel=lambda cid: channel), repo, settings)
    seeder = RestartSeeder(repo, notifier, active=True)

    await _queue(repo, "gp_upcoming", "old news")  # found by the first sync after the wipe
    await notifier.dispatch_pending(NOW)
    assert channel.sent == []  # held while seeding

    assert await seeder.after_sync("xbox", succeeded=True, now=NOW) is True
    assert await repo.pending_notifications() == []  # recorded, never posted

    await _queue(repo, "gp_upcoming", "genuinely new")
    assert await seeder.after_sync("xbox", succeeded=True, now=NOW) is False  # seeding is over
    await notifier.dispatch_pending(NOW)
    assert len(channel.sent) == 1


async def test_seeder_keeps_holding_until_a_sync_succeeds(repo, settings):
    notifier = Notifier(SimpleNamespace(get_channel=lambda cid: None), repo, settings)
    seeder = RestartSeeder(repo, notifier, active=True)
    assert await seeder.after_sync("deals", succeeded=False) is True
    assert "deal" in notifier.held_kinds
    await seeder.after_sync("deals", succeeded=True)
    assert "deal" not in notifier.held_kinds and "epic_current" in notifier.held_kinds


async def test_inactive_seeder_does_nothing(repo, settings):
    notifier = Notifier(SimpleNamespace(), repo, settings)
    seeder = RestartSeeder(repo, notifier, active=False)
    assert not seeder.active and notifier.held_kinds == set()
    assert await seeder.after_sync("epic", succeeded=True) is False


# ------------------------------------------------------------------ channels from environment variables

class _GuildChannel(_Channel):
    def __init__(self, guild_id, allowed=True):
        super().__init__()
        self.name = "updates"
        self.guild = SimpleNamespace(id=guild_id, name=f"server {guild_id}", me=object())
        self._allowed = allowed

    def permissions_for(self, member):
        return SimpleNamespace(view_channel=True, send_messages=self._allowed, embed_links=True)


async def test_env_channels_are_applied_to_the_database(repo, make_settings):
    settings = make_settings(env_channels={"epic": (111,), "gp_leaving": (333,), "deals": (999,)}, env_leaving_reminders=False)
    channels = {111: _GuildChannel(5), 333: _GuildChannel(5, allowed=False)}

    async def fetch_channel(channel_id):
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Channel")

    fake_bot = SimpleNamespace(settings=settings, repo=repo, get_channel=channels.get, fetch_channel=fetch_channel)
    fake_bot._resolve_env_channel = lambda cid: GameBot._resolve_env_channel(fake_bot, cid)  # type: ignore[arg-type]
    await GameBot._apply_env_channels(fake_bot)  # type: ignore[arg-type]

    config = await repo.get_guild(5)
    assert config["epic_channel_id"] == 111 and config["gp_leaving_channel_id"] == 333
    assert config["deals_channel_id"] is None  # unknown channel is skipped, not stored
    assert config["leaving_reminders"] == 0


async def test_env_channels_cover_several_servers(repo, make_settings):
    # One channel per server for every feed, plus a server the bot has not joined yet.
    ids = (111, 222, 777)
    settings = make_settings(env_channels={feed: ids for feed in ("epic", "deals", "gp_added", "gp_leaving", "gp_upcoming")})
    channels = {111: _GuildChannel(5), 222: _GuildChannel(6)}

    async def fetch_channel(channel_id):
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")

    fake_bot = SimpleNamespace(settings=settings, repo=repo, get_channel=channels.get, fetch_channel=fetch_channel)
    fake_bot._resolve_env_channel = lambda cid: GameBot._resolve_env_channel(fake_bot, cid)  # type: ignore[arg-type]
    await GameBot._apply_env_channels(fake_bot)  # type: ignore[arg-type]

    first, second = await repo.get_guild(5), await repo.get_guild(6)
    assert first["epic_channel_id"] == 111 and first["gp_upcoming_channel_id"] == 111
    assert second["epic_channel_id"] == 222 and second["deals_channel_id"] == 222
    assert sorted(await repo.guild_targets("deals")) == [(5, 111), (6, 222)]
