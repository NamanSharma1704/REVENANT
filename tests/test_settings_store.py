"""Server settings stored in Discord webhooks, so /setup survives a wiped database."""

from datetime import datetime, timezone
from types import SimpleNamespace

import discord

from gamebot.discord_ui.bot import GameBot
from gamebot.discord_ui.settings_store import DiscordSettingsStore, decode, encode

NOW = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
BOT_ID = 42
ALL_FEEDS = {"epic", "deals", "gp_added", "gp_leaving", "gp_upcoming"}


class FakeHook:
    def __init__(self, guild, channel_id, name, user_id=BOT_ID):
        self.guild, self.channel_id, self.name = guild, channel_id, name
        self.user = SimpleNamespace(id=user_id)

    async def edit(self, *, name, reason=None):
        self.guild.calls.append(("edit", self.channel_id, name))
        self.name = name

    async def delete(self, *, reason=None):
        self.guild.calls.append(("delete", self.channel_id))
        self.guild.hooks.remove(self)


class FakeChannel:
    def __init__(self, guild, channel_id):
        self.guild, self.id = guild, channel_id

    async def create_webhook(self, *, name, reason=None):
        self.guild.calls.append(("create", self.id, name))
        hook = FakeHook(self.guild, self.id, name)
        self.guild.hooks.append(hook)
        return hook


class FakeGuild:
    def __init__(self, guild_id=5, channel_ids=(111, 222), manage_webhooks=True):
        self.id, self.name = guild_id, f"server {guild_id}"
        self.me = SimpleNamespace(guild_permissions=SimpleNamespace(manage_webhooks=manage_webhooks))
        self.channels = {cid: FakeChannel(self, cid) for cid in channel_ids}
        self.hooks: list[FakeHook] = []
        self.calls: list[tuple] = []

    async def webhooks(self):
        return list(self.hooks)

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)


def _store():
    return DiscordSettingsStore(SimpleNamespace(user=SimpleNamespace(id=BOT_ID)))


def _config(**channels):
    row = {f"{feed}_channel_id": None for feed in ALL_FEEDS}
    row.update({f"{feed}_channel_id": cid for feed, cid in channels.items()})
    row["leaving_reminders"] = 1
    return row


# ------------------------------------------------------------------ name format

def test_name_round_trip():
    name = encode(ALL_FEEDS, reminders=False)
    assert name == "REVENANT feeds: epic deals added leaving upcoming no-reminders"
    assert len(name) <= 80  # Discord's webhook name limit
    assert decode(name) == (ALL_FEEDS, False)
    assert decode("Some other webhook") is None
    assert decode(None) is None


# ------------------------------------------------------------------ save / load

async def test_save_creates_one_webhook_per_channel_and_load_reads_it_back():
    guild, store = FakeGuild(), _store()
    config = _config(epic=111, deals=111, gp_added=222, gp_leaving=222, gp_upcoming=222)
    assert await store.save(guild, config) is True
    assert sorted(h.channel_id for h in guild.hooks) == [111, 222]
    loaded = await store.load(guild)
    assert loaded == {
        "channels": {"epic": 111, "deals": 111, "gp_added": 222, "gp_leaving": 222, "gp_upcoming": 222},
        "reminders": True,
    }


async def test_save_moves_renames_and_removes_webhooks():
    guild, store = FakeGuild(), _store()
    await store.save(guild, _config(epic=111, deals=222))
    guild.calls.clear()
    await store.save(guild, _config(epic=111, deals=111))  # deals moves to 111, 222 is no longer used
    assert ("delete", 222) in guild.calls
    assert ("edit", 111, "REVENANT feeds: epic deals") in guild.calls
    assert [h.channel_id for h in guild.hooks] == [111]
    guild.calls.clear()
    await store.save(guild, _config(epic=111, deals=111))  # nothing changed
    assert guild.calls == []
    await store.save(guild, _config())  # everything disabled
    assert guild.hooks == [] and await store.load(guild) is None


async def test_other_webhooks_are_never_touched():
    guild, store = FakeGuild(), _store()
    guild.hooks.append(FakeHook(guild, 111, "Server alerts", user_id=7))
    guild.hooks.append(FakeHook(guild, 222, "REVENANT feeds: epic", user_id=7))  # same name, other owner
    await store.save(guild, _config())
    assert len(guild.hooks) == 2
    assert await store.load(guild) is None


async def test_reminders_flag_is_stored():
    guild, store = FakeGuild(), _store()
    config = _config(gp_leaving=111)
    config["leaving_reminders"] = 0
    await store.save(guild, config)
    assert (await store.load(guild))["reminders"] is False


async def test_without_manage_webhooks_nothing_is_stored():
    guild, store = FakeGuild(manage_webhooks=False), _store()
    assert await store.save(guild, _config(epic=111)) is False
    assert guild.hooks == [] and await store.load(guild) is None


async def test_discord_errors_are_reported_not_raised():
    guild, store = FakeGuild(), _store()

    async def broken():
        raise discord.HTTPException(SimpleNamespace(status=500, reason="error"), "boom")

    guild.webhooks = broken
    assert await store.save(guild, _config(epic=111)) is False
    assert await store.load(guild) is None


# ------------------------------------------------------------------ restart round trip

async def test_setup_survives_a_wiped_database(repo):
    guild, store = FakeGuild(), _store()
    # /setup here in channel 111: database + Discord
    for feed in ALL_FEEDS:
        await repo.set_guild_channel(guild.id, feed, 111, NOW)
    await store.save(guild, await repo.get_guild(guild.id))

    # Restart on a host that wipes storage: brand-new empty database.
    from gamebot.db import Database, Repository

    fresh_db = Database(":memory:")
    await fresh_db.connect()
    fresh = Repository(fresh_db)
    fake_bot = SimpleNamespace(settings_store=store, repo=fresh, guilds=[guild])
    await GameBot._restore_settings(fake_bot)  # type: ignore[arg-type]

    restored = await fresh.get_guild(guild.id)
    assert all(restored[f"{feed}_channel_id"] == 111 for feed in ALL_FEEDS)
    assert restored["leaving_reminders"] == 1
    assert await fresh.guild_targets("deals") == [(guild.id, 111)]
    await fresh_db.close()


# ------------------------------------------------------------------ commands-only installs

async def test_setup_explains_when_only_commands_were_added(settings):
    from gamebot.discord_ui.cogs.setup import INVITE_HINT, Setup

    sent = []

    class Response:
        async def send_message(self, *, embed, ephemeral):
            sent.append((embed.description, ephemeral))

    cog = Setup.__new__(Setup)  # interaction_check needs no bot state
    no_bot = SimpleNamespace(guild=None, response=Response())
    assert await Setup.interaction_check(cog, no_bot) is False
    assert sent == [(INVITE_HINT, True)]

    with_bot = SimpleNamespace(guild=SimpleNamespace(me=object()), response=Response())
    assert await Setup.interaction_check(cog, with_bot) is True


def test_cannot_post_message_names_the_role_and_the_fix():
    from gamebot.discord_ui.cogs.setup import _cannot_post_message

    role = SimpleNamespace(name="REVENANT", is_default=lambda: False)
    me = SimpleNamespace(top_role=role, display_name="REVENANT")
    channel = SimpleNamespace(mention="#portal")
    text = _cannot_post_message(channel, me, ["Send Messages", "Embed Links"])
    assert "**Send Messages, Embed Links**" in text
    assert "add the **REVENANT** role" in text and "Nobody else" in text


def test_read_only_channels_work_through_the_webhook():
    import discord

    from gamebot.discord_ui.cogs.setup import can_post, missing_permissions

    read_only = discord.Permissions(view_channel=True, manage_webhooks=True)  # sending denied
    assert can_post(read_only) == (True, False)
    normal = discord.Permissions(view_channel=True, send_messages=True, embed_links=True, manage_webhooks=True)
    assert can_post(normal) == (True, True)
    no_webhooks = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)
    assert can_post(no_webhooks) == (False, True)
    hidden = discord.Permissions(manage_webhooks=True)  # cannot see the channel at all
    assert can_post(hidden) == (False, False)
    assert missing_permissions(hidden) == ["View Channel"]
