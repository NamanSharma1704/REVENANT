"""Epic often gives 2 or 3 games at once (and hides some as "Mystery Game")."""

from datetime import datetime, timezone

from gamebot.config import load_settings
from gamebot.discord_ui.cogs.epic import _pages
from gamebot.discord_ui.notifier import build_messages
from gamebot.integrations.epic import parse_free_games
from gamebot.models import to_jsonable
from gamebot.services.epic_service import EpicService

NOW = datetime(2026, 12, 18, 17, 0, tzinfo=timezone.utc)
SETTINGS = load_settings(env_file=None, require_token=False)


def _game(offer_id, title, start, end, price=49900, slug=None):
    return {
        "title": title,
        "id": offer_id,
        "namespace": "ns",
        "offerType": "BASE_GAME",
        "keyImages": [{"type": "OfferImageWide", "url": f"https://cdn/{offer_id}.jpg"}],
        "offerMappings": [{"pageSlug": slug, "pageType": "productHome"}] if slug else [],
        "price": {"totalPrice": {"discountPrice": 0, "originalPrice": price, "currencyCode": "INR"}},
        "promotions": {
            "promotionalOffers": [{"promotionalOffers": [{
                "startDate": start, "endDate": end,
                "discountSetting": {"discountType": "PERCENTAGE", "discountPercentage": 0},
            }]}],
            "upcomingPromotionalOffers": [],
        },
    }


def _payload(*elements):
    return {"data": {"Catalog": {"searchStore": {"elements": list(elements)}}}}


THREE_AT_ONCE = _payload(
    _game("a", "Big Game", "2026-12-18T16:00:00.000Z", "2026-12-25T16:00:00.000Z", slug="big-game"),
    _game("b", "Mystery Game", "2026-12-18T16:00:00.000Z", "2026-12-25T16:00:00.000Z", price=0),
    _game("c", "Mystery Game", "2026-12-18T16:00:00.000Z", "2026-12-25T16:00:00.000Z", price=0),
    _game("d", "Other Day Game", "2026-12-17T16:00:00.000Z", "2026-12-24T16:00:00.000Z", slug="other-day"),
)


class FakeEpic:
    async def fetch_free_games(self, now=None):
        return parse_free_games(THREE_AT_ONCE, now or NOW)


def test_all_simultaneous_giveaways_are_found():
    games = parse_free_games(THREE_AT_ONCE, NOW)
    assert sorted(g.title for g in games) == ["Big Game", "Mystery Game", "Mystery Game", "Other Day Game"]
    assert all(g.status == "current" for g in games)
    assert not any(g.is_free_to_play for g in games)  # Mystery Games are giveaways, not free-to-play


async def test_same_day_games_share_one_post_with_a_counted_heading(repo, settings):
    await EpicService(FakeEpic(), repo, settings).sync(NOW)
    pending = await repo.pending_notifications()
    groups = {}
    for row in pending:
        groups.setdefault(row["group_key"], []).append(row["payload"])
    assert sorted(len(v) for v in groups.values()) == [1, 3]  # Dec 18 trio together, Dec 17 game alone

    trio = next(v for v in groups.values() if len(v) == 3)
    [message] = build_messages("epic_current", trio, SETTINGS)
    assert message.content == "## 🎁 Epic Games · 3 free games now"
    assert len(message.embeds) == 3
    # Both Mystery Games fall back to the free-games page; their links must still differ,
    # or Discord would merge the cards and hide one.
    assert len({e.url for e in message.embeds}) == 3

    [single] = build_messages("epic_current", next(v for v in groups.values() if len(v) == 1), SETTINGS)
    assert single.content == "## 🎁 Epic Games · Free now"


def test_epic_command_shows_all_games_together():
    games = parse_free_games(THREE_AT_ONCE, NOW)
    pages = _pages(games)
    assert [len(p) for p in pages] == [4]  # all four on one page, no clicking through
    assert len({e.url for e in pages[0]}) == 4
