from datetime import datetime, timezone

import pytest

from gamebot.http import SourceError
from gamebot.integrations.epic import FREE_GAMES_PAGE, parse_free_games
from tests.conftest import fixture_json

NOW = datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc)


@pytest.fixture
def payload():
    return fixture_json("epic_free_games.json")


def test_current_and_upcoming_giveaways_from_live_fixture(payload):
    games = parse_free_games(payload, NOW)
    current = {g.title for g in games if g.status == "current"}
    upcoming = {g.title for g in games if g.status == "upcoming"}
    assert "Bread and Fred" in current
    assert upcoming == {"Strange Antiquities"}


def test_ordinary_sales_are_not_treated_as_free(payload):
    titles = {g.title for g in parse_free_games(payload, NOW)}
    # These are 20% to 70% sales or upcoming sales in the same promotions block.
    for sale in ("Eternal Threads", "TerraScape", "Luftrausers", "Ghostrunner 2", "Monument Valley"):
        assert sale not in titles


def test_price_and_link_details(payload):
    game = next(g for g in parse_free_games(payload, NOW) if g.title == "Bread and Fred")
    assert game.original_price is not None and game.original_price.format() == "₹539.00"
    assert game.original_price.currency == "INR"
    assert game.store_url == "https://store.epicgames.com/en-US/p/bread-and-fred-1db362"
    assert game.end == datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)
    assert game.image_url and game.image_url.startswith("https://")


def test_free_to_play_titles_are_flagged(payload):
    f2p = [g for g in parse_free_games(payload, NOW) if g.is_free_to_play]
    assert [g.title for g in f2p] == ["Firestone \u2013 Idle Clicker Online RPG"]
    assert f2p[0].original_price is None


def _element(**overrides):
    base = {
        "title": "Mystery Game",
        "id": "abc",
        "namespace": "ns",
        "offerType": "BASE_GAME",
        "keyImages": [],
        "price": {"totalPrice": {"discountPrice": 0, "originalPrice": 0, "currencyCode": "INR", "currencyInfo": {"decimals": 2}}},
        "promotions": {
            "promotionalOffers": [],
            "upcomingPromotionalOffers": [
                {"promotionalOffers": [{"startDate": "2026-12-24T16:00:00.000Z", "endDate": "2026-12-25T16:00:00.000Z",
                                         "discountSetting": {"discountType": "PERCENTAGE", "discountPercentage": 0}}]}
            ],
        },
    }
    base.update(overrides)
    return {"data": {"Catalog": {"searchStore": {"elements": [base]}}}}


def test_mystery_game_without_slug_links_to_free_games_page():
    games = parse_free_games(_element(), NOW)
    assert len(games) == 1
    assert games[0].store_url == FREE_GAMES_PAGE
    assert not games[0].is_free_to_play  # unknown price is not "free-to-play"


def test_missing_promotions_and_bad_shapes():
    assert parse_free_games(_element(promotions=None), NOW) == []
    with pytest.raises(SourceError):
        parse_free_games({"data": None}, NOW)


def _offer(start, end, pct=0):
    return {"promotionalOffers": [{"startDate": start, "endDate": end,
                                    "discountSetting": {"discountType": "PERCENTAGE", "discountPercentage": pct}}]}


def test_status_comes_from_dates_not_from_which_list():
    # Epic's CDN can still list a started promotion under "upcoming"; the dates win.
    payload = _element(
        title="Started Game",
        price={"totalPrice": {"discountPrice": 0, "originalPrice": 49900, "currencyCode": "INR"}},
        promotions={"promotionalOffers": [], "upcomingPromotionalOffers": [_offer("2026-11-29T16:00:00.000Z", "2026-12-06T16:00:00.000Z")]},
    )
    [game] = parse_free_games(payload, NOW)
    assert game.status == "current"


def test_current_offer_requires_live_price_of_zero():
    payload = _element(
        title="Not Applied Yet",
        price={"totalPrice": {"discountPrice": 49900, "originalPrice": 49900, "currencyCode": "INR"}},
        promotions={"promotionalOffers": [_offer("2026-11-29T16:00:00.000Z", "2026-12-06T16:00:00.000Z")], "upcomingPromotionalOffers": []},
    )
    assert parse_free_games(payload, NOW) == []
