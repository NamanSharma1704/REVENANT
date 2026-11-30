"""Outbox delivery with fake Discord channels (no network)."""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import discord

from gamebot.discord_ui.notifier import Notifier
from gamebot.models import EpicFreeGame, GamePassEntry, to_jsonable

NOW = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)


class FakeChannel(discord.abc.Messageable):
    def __init__(self, fail_with: Exception | None = None):
        self.sent: list[list[discord.Embed]] = []
        self.fail_with = fail_with
        self._next_id = 1000

    async def _get_channel(self):  # pragma: no cover - required by Messageable
        return self

    async def send(self, *, embeds, allowed_mentions=None, **kwargs):
        assert allowed_mentions is not None and allowed_mentions.everyone is False
        if self.fail_with:
            raise self.fail_with
        self.sent.append(embeds)
        self._next_id += 1
        return SimpleNamespace(id=self._next_id)


class FakeClient:
    def __init__(self, channels):
        self.channels = channels

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id):
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Channel")


def _http_error(cls, status):
    return cls(SimpleNamespace(status=status, reason="x"), "error")


async def _queue_gamepass(repo, titles, group="w1|gp_upcoming"):
    for i, title in enumerate(titles):
        entry = GamePassEntry("upcoming", title, date(2026, 12, 9), "December 9", ("PC",), ("Game Pass Ultimate",))
        payload = {"entry": entry, "article": {"title": "Wave", "url": "https://news.xbox.com/x"}}
        await repo.enqueue("gp_upcoming", f"entry:{i}", payload, NOW, group_key=group)


async def test_group_is_sent_as_one_message_and_not_resent(repo, settings):
    await repo.set_guild_channel(1, "gp_upcoming", 10, NOW)
    channel = FakeChannel()
    notifier = Notifier(FakeClient({10: channel}), repo, settings)
    await _queue_gamepass(repo, ["A", "B", "C"])
    assert await notifier.dispatch_pending(NOW) == 1
    assert len(channel.sent) == 1 and len(channel.sent[0]) == 4  # header + one card per game
    assert await repo.pending_notifications() == []
    assert await notifier.dispatch_pending(NOW) == 0


async def test_resume_skips_guilds_that_already_received_it(repo, settings):
    await repo.set_guild_channel(1, "gp_upcoming", 10, NOW)
    await repo.set_guild_channel(2, "gp_upcoming", 20, NOW)
    first, second = FakeChannel(), FakeChannel(fail_with=_http_error(discord.HTTPException, 503))
    notifier = Notifier(FakeClient({10: first, 20: second}), repo, settings)
    await _queue_gamepass(repo, ["A"])
    await notifier.dispatch_pending(NOW)
    assert len(first.sent) == 1 and second.sent == []
    assert len(await repo.pending_notifications()) == 1  # transient failure keeps it queued

    second.fail_with = None
    await notifier.dispatch_pending(NOW)
    assert len(first.sent) == 1  # guild 1 is not posted twice
    assert len(second.sent) == 1
    assert await repo.pending_notifications() == []


async def test_missing_permissions_are_permanent(repo, settings):
    await repo.set_guild_channel(1, "gp_upcoming", 10, NOW)
    await repo.set_guild_channel(2, "gp_upcoming", 99, NOW)  # deleted channel -> NotFound
    channel = FakeChannel(fail_with=_http_error(discord.Forbidden, 403))
    notifier = Notifier(FakeClient({10: channel}), repo, settings)
    await _queue_gamepass(repo, ["A"])
    await notifier.dispatch_pending(NOW)
    assert await repo.pending_notifications() == []  # not retried forever
    rows = await repo.db.fetchall("SELECT guild_id, status FROM notification_deliveries ORDER BY guild_id")
    assert [(r["guild_id"], r["status"]) for r in rows] == [(1, "failed"), (2, "failed")]


async def test_reminders_respect_guild_toggle(repo, settings):
    await repo.set_guild_channel(1, "gp_leaving", 10, NOW)
    await repo.set_guild_channel(2, "gp_leaving", 20, NOW)
    await repo.set_guild_reminders(2, False, NOW)
    on, off = FakeChannel(), FakeChannel()
    notifier = Notifier(FakeClient({10: on, 20: off}), repo, settings)
    entry = GamePassEntry("leaving", "Game D", date(2026, 12, 15), "December 15", ("PC",))
    payload = {"leave_date": "2026-12-15", "days_left": 7, "entries": [entry], "article": None}
    await repo.enqueue("gp_leaving_reminder", "2026-12-15:7d", payload, NOW)
    await notifier.dispatch_pending(NOW)
    assert len(on.sent) == 1 and off.sent == []


async def test_waits_for_a_channel_then_delivers(repo, settings):
    channel = FakeChannel()
    notifier = Notifier(FakeClient({10: channel}), repo, settings)
    await _queue_gamepass(repo, ["A"])
    await notifier.dispatch_pending(NOW + timedelta(hours=1))  # nobody has set up the feed yet
    assert len(await repo.pending_notifications()) == 1
    await repo.set_guild_channel(1, "gp_upcoming", 10, NOW)
    await notifier.dispatch_pending(NOW + timedelta(hours=2))
    assert len(channel.sent) == 1 and await repo.pending_notifications() == []


async def test_unclaimed_items_expire_after_a_day(repo, settings):
    notifier = Notifier(FakeClient({}), repo, settings)
    await _queue_gamepass(repo, ["A"])
    await notifier.dispatch_pending(NOW + timedelta(hours=25))
    assert await repo.pending_notifications() == []


async def test_stale_items_are_dropped_not_posted(repo, settings):
    await repo.set_guild_channel(1, "epic", 10, NOW)
    await repo.set_guild_channel(1, "gp_leaving", 20, NOW)
    epic_channel, leaving_channel = FakeChannel(), FakeChannel()
    notifier = Notifier(FakeClient({10: epic_channel, 20: leaving_channel}), repo, settings)
    ended = EpicFreeGame(
        offer_id="o", namespace="n", title="Ended", description=None, status="current",
        start=NOW - timedelta(days=7), end=NOW - timedelta(hours=1), store_url="https://x", image_url=None,
        original_price=None, offer_type="BASE_GAME", seller=None,
    )
    await repo.enqueue("epic_current", ended.promo_key, to_jsonable(ended), NOW)
    entry = GamePassEntry("leaving", "Gone", date(2026, 11, 30), "November 30", ("PC",))
    payload = {"leave_date": "2026-11-30", "days_left": 0, "entries": [entry], "article": None}
    await repo.enqueue("gp_leaving_reminder", "2026-11-30:2d", payload, NOW)
    await notifier.dispatch_pending(NOW)  # Dec 1: the giveaway ended and the game already left
    assert epic_channel.sent == [] and leaving_channel.sent == []
    assert await repo.pending_notifications() == []


async def test_reminder_wording_uses_the_delivery_day(repo, settings):
    await repo.set_guild_channel(1, "gp_leaving", 20, NOW)
    channel = FakeChannel()
    notifier = Notifier(FakeClient({20: channel}), repo, settings)
    entry = GamePassEntry("leaving", "Game D", date(2026, 12, 15), "December 15", ("PC",))
    payload = {"leave_date": "2026-12-15", "days_left": 7, "entries": [entry], "article": None}
    await repo.enqueue("gp_leaving_reminder", "2026-12-15:7d", payload, NOW)
    await notifier.dispatch_pending(datetime(2026, 12, 13, 6, tzinfo=timezone.utc))  # queued at 7 days, posted 2 days out
    assert channel.sent[0][0].title == "⏰ Last chance: leaving in 2 days"



class FakeWebhookSender:
    def __init__(self, fail_after=None):
        self.sent = []
        self.fail_after = fail_after

    async def send(self, *, embeds, allowed_mentions, wait, content=None, **identity):
        assert allowed_mentions.everyone is False and wait is True
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Webhook")
        self.sent.append((embeds, identity))
        return SimpleNamespace(id=5000 + len(self.sent))


class FakeWebhookStore:
    def __init__(self, hook):
        self.hook = hook
        self.forgotten = []

    async def find_webhook(self, guild_id, channel_id):
        return self.hook

    def forget_webhook(self, channel_id):
        self.forgotten.append(channel_id)
        self.hook = None


async def test_posts_through_the_channel_webhook_when_available(repo, settings):
    await repo.set_guild_channel(1, "gp_upcoming", 10, NOW)
    channel, hook = FakeChannel(fail_with=_http_error(discord.Forbidden, 403)), FakeWebhookSender()
    client = FakeClient({10: channel})
    client.user = SimpleNamespace(display_name="REVENANT", display_avatar=SimpleNamespace(url="https://cdn/avatar.png"))
    notifier = Notifier(client, repo, settings, webhooks=FakeWebhookStore(hook))
    await _queue_gamepass(repo, ["A"])
    await notifier.dispatch_pending(NOW)
    assert len(hook.sent) == 1 and channel.sent == []  # read-only channel: the bot itself could not send
    assert hook.sent[0][1] == {"username": "REVENANT", "avatar_url": "https://cdn/avatar.png"}
    rows = await repo.db.fetchall("SELECT status FROM notification_deliveries")
    assert [r["status"] for r in rows] == ["sent"]


async def test_deleted_webhook_falls_back_without_reposting(repo, settings):
    await repo.set_guild_channel(1, "gp_upcoming", 10, NOW)
    channel, hook = FakeChannel(), FakeWebhookSender(fail_after=1)
    store = FakeWebhookStore(hook)
    notifier = Notifier(FakeClient({10: channel}), repo, settings, webhooks=store)

    from gamebot.discord_ui.notifier import Outgoing

    messages = [Outgoing([discord.Embed(title=t)]) for t in ("one", "two", "three")]
    last_id, count = await notifier._send(1, 10, messages)
    assert [m[0][0].title for m in hook.sent] == ["one"]
    assert [m[0].title for m in channel.sent] == ["two", "three"]  # only what the webhook had not posted
    assert count == 3 and store.forgotten == [10]



async def test_game_pass_post_waits_for_cover_art_then_includes_it(repo, settings):
    await repo.set_guild_channel(1, "gp_upcoming", 10, NOW)
    entry = GamePassEntry("upcoming", "Hela", date(2026, 12, 9), "December 9", ("PC",))
    await repo.insert_entry(entry, "hela", None, NOW)  # lookup not done yet
    channel = FakeChannel()
    notifier = Notifier(FakeClient({10: channel}), repo, settings)
    await repo.enqueue("gp_upcoming", "entry:1", {"entry": entry, "article": None}, NOW, group_key="w|gp_upcoming")

    await notifier.dispatch_pending(NOW + timedelta(minutes=1))
    assert channel.sent == []  # waiting for the cover

    await repo.set_artwork("hela", "https://img/hela.jpg")
    await notifier.dispatch_pending(NOW + timedelta(minutes=2))
    header, card = channel.sent[0]
    assert card.title == "Hela" and card.thumbnail.url == "https://img/hela.jpg"


async def test_game_pass_post_goes_out_without_art_after_the_wait(repo, settings):
    await repo.set_guild_channel(1, "gp_upcoming", 10, NOW)
    entry = GamePassEntry("upcoming", "Hela", date(2026, 12, 9), "December 9", ("PC",))
    await repo.insert_entry(entry, "hela", None, NOW)  # lookup never finishes
    channel = FakeChannel()
    notifier = Notifier(FakeClient({10: channel}), repo, settings)
    await repo.enqueue("gp_upcoming", "entry:1", {"entry": entry, "article": None}, NOW, group_key="w|gp_upcoming")
    await notifier.dispatch_pending(NOW + timedelta(minutes=11))
    assert len(channel.sent) == 1 and channel.sent[0][1].thumbnail.url is None



async def test_posts_carry_their_heading(repo, settings):
    await repo.set_guild_channel(1, "gp_upcoming", 10, NOW)
    channel = FakeChannel()
    sent_content = []
    original = channel.send

    async def send(*, embeds, allowed_mentions=None, content=None, **kwargs):
        sent_content.append(content)
        return await original(embeds=embeds, allowed_mentions=allowed_mentions)

    channel.send = send
    notifier = Notifier(FakeClient({10: channel}), repo, settings)
    await _queue_gamepass(repo, ["A", "B"])
    await notifier.dispatch_pending(NOW)
    assert sent_content == ["## 🎮 Xbox Game Pass · Coming soon"]
