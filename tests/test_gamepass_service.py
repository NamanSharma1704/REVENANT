"""Game Pass ingestion: freshness, dedup, promotion of upcoming games and departure reminders."""

from datetime import date, datetime, timedelta, timezone

from gamebot.models import GamePassArticle, GamePassEntry
from gamebot.services.gamepass_service import GamePassService


def _article(guid, published, entries):
    return GamePassArticle(
        guid=guid, url=f"https://news.xbox.com/{guid}", title=f"Coming to Xbox Game Pass: {guid}",
        published=published, categories=("Xbox Game Pass",), summary=None, image_url=None,
        entries=tuple(entries), is_catalog_update=True,
    )


def _entry(category, title, day, tiers=("Game Pass Ultimate",)):
    return GamePassEntry(category=category, title=title, date=day, date_text=None, platforms=("PC",), tiers=tiers)


class FakeXbox:
    def __init__(self, articles):
        self.articles = articles

    async def fetch_articles(self):
        return list(self.articles)


def _at(day: date, hour_utc: int = 6) -> datetime:
    return datetime(day.year, day.month, day.day, hour_utc, tzinfo=timezone.utc)


async def _pending(repo, kind=None):
    rows = await repo.pending_notifications()
    return [r for r in rows if kind is None or r["kind"] == kind]


async def test_fresh_article_is_announced_and_grouped(repo, settings):
    pub = _at(date(2026, 12, 1))
    article = _article("w1", pub, [
        _entry("added", "Game A", date(2026, 12, 1)),
        _entry("upcoming", "Game B", date(2026, 12, 9)),
        _entry("upcoming", "Game C", date(2026, 12, 10)),
        _entry("leaving", "Game D", date(2026, 12, 15)),
    ])
    svc = GamePassService(FakeXbox([article]), repo, settings)
    result = await svc.sync(pub + timedelta(hours=1))
    assert result.new == 4
    upcoming = await _pending(repo, "gp_upcoming")
    assert {r["group_key"] for r in upcoming} == {"w1|gp_upcoming"}  # one message for both games
    # Running again finds nothing new.
    assert (await svc.sync(pub + timedelta(hours=2))).new == 0


async def test_stale_article_on_cold_start_is_stored_silently(repo, settings):
    pub = _at(date(2026, 11, 17))
    article = _article("old", pub, [_entry("added", "Old Game", date(2026, 11, 17)), _entry("upcoming", "Future", date(2026, 12, 9))])
    svc = GamePassService(FakeXbox([article]), repo, settings)
    assert (await svc.sync(_at(date(2026, 11, 30)))).new == 0
    assert [r["title"] for r in await svc.upcoming(_at(date(2026, 11, 30)))] == ["Future"]


async def test_upcoming_game_is_promoted_on_its_date(repo, settings):
    pub = _at(date(2026, 12, 1))
    svc = GamePassService(FakeXbox([_article("w1", pub, [_entry("upcoming", "Hela", date(2026, 12, 3))])]), repo, settings)
    await svc.sync(pub)
    assert (await svc.sync(_at(date(2026, 12, 2)))).new == 0
    assert (await svc.sync(_at(date(2026, 12, 3)))).new == 1
    [added] = await _pending(repo, "gp_added")
    assert added["payload"]["promoted"] is True
    assert added["payload"]["entry"]["title"] == "Hela"
    assert (await svc.sync(_at(date(2026, 12, 3), 12))).new == 0


async def test_game_listed_again_in_later_post_is_not_reannounced(repo, settings):
    first = _article("w1", _at(date(2026, 12, 1)), [_entry("upcoming", "Hela: of Mice & Magic", date(2026, 12, 10))])
    second = _article("w2", _at(date(2026, 12, 8)), [_entry("upcoming", "Hela - of Mice and Magic", date(2026, 12, 10))])
    xbox = FakeXbox([first])
    svc = GamePassService(xbox, repo, settings)
    await svc.sync(_at(date(2026, 12, 1), 8))
    xbox.articles = [first, second]
    await svc.sync(_at(date(2026, 12, 8), 8))
    titles = [r["payload"]["entry"]["title"] for r in await _pending(repo, "gp_upcoming")]
    assert titles == ["Hela: of Mice & Magic"]


async def test_departure_reminders_seven_and_two_days_before(repo, settings):
    pub = _at(date(2026, 12, 1))
    leave = date(2026, 12, 15)
    svc = GamePassService(FakeXbox([_article("w1", pub, [_entry("leaving", "Game D", leave), _entry("leaving", "Game E", leave)])]), repo, settings)
    await svc.sync(pub)
    assert await _pending(repo, "gp_leaving_reminder") == []

    await svc.sync(_at(leave - timedelta(days=7)))
    reminders = await _pending(repo, "gp_leaving_reminder")
    assert len(reminders) == 1 and reminders[0]["payload"]["days_left"] == 7
    assert len(reminders[0]["payload"]["entries"]) == 2  # grouped per date

    await svc.sync(_at(leave - timedelta(days=5)))
    assert len(await _pending(repo, "gp_leaving_reminder")) == 1  # nothing between 7d and 2d

    await svc.sync(_at(leave - timedelta(days=2)))
    reminders = await _pending(repo, "gp_leaving_reminder")
    assert [r["payload"]["days_left"] for r in reminders] == [7, 2]

    await svc.sync(_at(leave))
    assert len(await _pending(repo, "gp_leaving_reminder")) == 2


async def test_late_announcement_does_not_send_redundant_reminder(repo, settings):
    pub = _at(date(2026, 12, 10))
    svc = GamePassService(FakeXbox([_article("w1", pub, [_entry("leaving", "Game D", date(2026, 12, 15))])]), repo, settings)
    await svc.sync(pub)  # 5 days left: the announcement itself is the 7-day notice
    assert len(await _pending(repo, "gp_leaving")) == 1
    assert await _pending(repo, "gp_leaving_reminder") == []
    await svc.sync(_at(date(2026, 12, 13)))  # 2 days left
    assert [r["payload"]["days_left"] for r in await _pending(repo, "gp_leaving_reminder")] == [2]


async def test_reminder_day_uses_configured_timezone(repo, make_settings):
    from zoneinfo import ZoneInfo

    settings = make_settings(timezone=ZoneInfo("Asia/Kolkata"))
    pub = _at(date(2026, 12, 1))
    svc = GamePassService(FakeXbox([_article("w1", pub, [_entry("leaving", "Game D", date(2026, 12, 15))])]), repo, settings)
    await svc.sync(pub)
    # 2026-12-07 19:00 UTC is already 2026-12-08 00:30 in India: 7 days before departure.
    await svc.sync(datetime(2026, 12, 7, 19, 0, tzinfo=timezone.utc))
    assert len(await _pending(repo, "gp_leaving_reminder")) == 1


async def test_edited_post_is_rescanned_for_new_games(repo, settings):
    pub = _at(date(2026, 12, 1))
    xbox = FakeXbox([_article("w1", pub, [_entry("upcoming", "Game B", date(2026, 12, 9))])])
    svc = GamePassService(xbox, repo, settings)
    await svc.sync(pub)
    xbox.articles = [_article("w1", pub, [_entry("upcoming", "Game B", date(2026, 12, 9)), _entry("upcoming", "Shadow Drop", date(2026, 12, 9))])]
    assert (await svc.sync(pub + timedelta(hours=3))).new == 1


async def test_moved_release_date_moves_the_promotion(repo, settings):
    pub = _at(date(2026, 12, 1))
    xbox = FakeXbox([_article("w1", pub, [_entry("upcoming", "Hela", date(2026, 12, 3))])])
    svc = GamePassService(xbox, repo, settings)
    await svc.sync(pub)
    xbox.articles = [_article("w1", pub, [_entry("upcoming", "Hela", date(2026, 12, 5))])]
    await svc.sync(_at(date(2026, 12, 2)))
    assert (await svc.sync(_at(date(2026, 12, 3)))).new == 0
    assert (await svc.sync(_at(date(2026, 12, 5)))).new == 1
