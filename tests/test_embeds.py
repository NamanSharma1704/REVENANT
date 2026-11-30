from datetime import date, datetime, timezone

from gamebot.discord_ui import embeds as E
from gamebot.integrations.epic import parse_free_games
from gamebot.models import Deal, GamePassEntry, Money, PriceQuote
from tests.conftest import fixture_json

from gamebot.config import load_settings

_SETTINGS = load_settings(env_file=None, require_token=False)


def _all_text(embed) -> str:
    parts = [embed.title or "", embed.description or "", embed.footer.text or ""]
    for field in embed.fields:
        parts += [field.name, field.value]
    return "\n".join(parts)


def _deal(cur, source="itad", verified=None, price=999, regular=3999):
    return Deal(
        source=source, game_id="g", title="Game", shop_id="61", shop_name="Steam",
        price=Money(price, cur), regular=Money(regular, cur), cut=75, url="https://deal",
        regional_verified=(cur == "INR") if verified is None else verified,
    )


def test_inr_deal_shows_rupees():
    text = _all_text(E.deal_embed(_deal("INR")))
    assert "₹9.99" in text and "₹39.99" in text


def test_usd_deal_never_shows_rupees_and_says_unavailable():
    text = _all_text(E.deal_embed(_deal("USD", source="cheapshark")))
    assert "₹" not in text
    assert "unavailable" in text.lower()
    assert "US$9.99" in text and "not converted" in text


def test_converted_inr_shows_no_amount_at_all():
    text = _all_text(E.deal_embed(_deal("INR", verified=False, price=92308, regular=369508)))
    assert "₹" not in text and "923" not in text
    assert "currency conversion" in text


def test_usd_reference_can_be_hidden():
    text = _all_text(E.deal_embed(_deal("USD", source="cheapshark"), show_usd_reference=False))
    assert "US$" not in text and "unavailable" in text.lower()


def test_quote_without_inr_explains_what_was_checked():
    quote = PriceQuote(
        title="Disco", game_id=None, image_url=None, status="unavailable",
        usd_reference=_deal("USD", source="cheapshark"), sources_checked=["IsThereAnyDeal", "CheapShark"],
    )
    text = _all_text(E.quote_embed(quote))
    assert "IsThereAnyDeal and CheapShark returned no verified Indian store price" in text
    assert "₹" not in text


def test_epic_embed_has_price_discount_dates_and_link():
    now = datetime(2026, 11, 30, 14, tzinfo=timezone.utc)
    game = next(g for g in parse_free_games(fixture_json("epic_free_games.json"), now) if g.title == "Bread and Fred")
    embed = E.epic_embed(game)
    text = _all_text(embed)
    assert "~~₹539.00~~ → **FREE** (100% off)" in text
    assert embed.author.name == "🎁 EPIC GAMES · FREE NOW"
    assert embed.color == E.EPIC_COLOR
    assert "<t:" in text and embed.url == game.store_url
    assert embed.image.url == game.image_url


def test_gamepass_embeds_chunk_large_lists_within_limits():
    entries = [
        GamePassEntry("leaving", f"Game {i} " + "x" * 80, date(2026, 11, 30), "November 30", ("Cloud", "Console", "PC"))
        for i in range(30)
    ]
    embeds = E.gamepass_embeds("leaving", entries, {"title": "Wave", "url": "https://news.xbox.com/x"})
    assert len(embeds) == 31  # header + one card per game
    header, cards = embeds[0], embeds[1:]
    assert header.url == "https://news.xbox.com/x"
    assert header.author.name == "🎮 XBOX GAME PASS · LEAVING SOON"
    assert header.title == "30 games leaving Game Pass"
    assert embeds[-1].footer.text.startswith("Xbox Wire")
    assert len({c.url for c in cards} | {header.url}) == 31  # no shared URLs, so Discord never merges cards

    from gamebot.discord_ui.notifier import build_messages

    payloads = [{"entry": e.__dict__ | {"date": "2026-11-30"}, "article": {"title": "Wave", "url": "https://news.xbox.com/x"}} for e in entries]
    messages = build_messages("gp_leaving", payloads, _SETTINGS)
    assert [len(m.embeds) for m in messages] == [10, 10, 10, 1]
    assert all(sum(len(e) for e in m.embeds) + len(m.content or "") <= 6000 for m in messages)
    assert messages[0].content == "## 🎮 Xbox Game Pass · Leaving soon"
    assert all(m.content is None for m in messages[1:])  # heading only once


def test_leaving_reminder_wording():
    payload = {
        "leave_date": "2026-12-15",
        "days_left": 2,
        "entries": [{"category": "leaving", "title": "Game D", "date": "2026-12-15", "platforms": ["PC"], "tiers": [], "notes": []}],
        "article": {"title": "Wave", "url": "https://news.xbox.com/x"},
    }
    header, card = E.leaving_reminder_embeds(payload, artwork={"game d": "https://img/d.jpg"})
    assert header.title == "⏰ Last chance: leaving in 2 days"
    assert "15 Dec 2026" in header.description
    assert card.title == "Game D" and card.thumbnail.url == "https://img/d.jpg"


def test_date_only_values_are_plain_dates():
    assert E.fmt_date(date(2026, 12, 1)) == "1 Dec 2026"
    assert E.fmt_date(None) == "Date not announced"


def test_each_source_has_its_own_colour_and_header():
    now = datetime(2026, 11, 30, 14, tzinfo=timezone.utc)
    epic = E.epic_embed(next(g for g in parse_free_games(fixture_json("epic_free_games.json"), now) if g.status == "current"))
    deal = E.deal_embed(_deal("INR"))
    gamepass = E.gamepass_embeds("added", [GamePassEntry("added", "Hela", date(2026, 12, 1), None, ("PC",))], None)[0]
    colours = {epic.color, deal.color, gamepass.color}
    assert len(colours) == 3  # never the same stripe colour for two sources
    assert epic.author.name.startswith("🎁 EPIC GAMES")
    assert deal.author.name == "🏷️ STEAM DEAL"
    assert gamepass.author.name.startswith("🎮 XBOX GAME PASS")
    # Shape: Epic is a big banner, deals are compact cards.
    assert epic.image.url and not epic.thumbnail.url
    assert deal.thumbnail.url is None or not deal.image.url


def test_every_game_pass_post_type_shares_the_green_identity():
    entry = GamePassEntry("leaving", "Game D", date(2026, 12, 15), "December 15", ("PC",))
    payload = {"leave_date": "2026-12-15", "days_left": 2, "entries": [entry.__dict__ | {"date": "2026-12-15"}], "article": None}
    embeds = [
        *E.gamepass_embeds("added", [entry], None),
        *E.gamepass_embeds("upcoming", [entry], None),
        *E.gamepass_embeds("leaving", [entry], None),
        *E.leaving_reminder_embeds(payload),
    ]
    assert {e.color for e in embeds} == {E.GAMEPASS_COLOR}


def test_coming_soon_post_has_a_cover_per_game():
    entries = [
        GamePassEntry("upcoming", "Hela: of Mice & Magic", date(2026, 12, 1), "December 1", ("PC",), ("Game Pass Ultimate",)),
        GamePassEntry("upcoming", "Unknown Game", date(2026, 12, 2), "December 2", ("PC",)),
    ]
    art = {"hela of mice and magic": "https://img/hela.jpg"}
    header, hela, unknown = E.gamepass_embeds("upcoming", entries, {"title": "Wave", "url": "https://news.xbox.com/w"}, artwork=art)
    assert header.author.name == "🎮 XBOX GAME PASS · COMING SOON"
    assert hela.thumbnail.url == "https://img/hela.jpg"
    assert unknown.thumbnail.url is None  # no picture rather than a wrong one



def _deal_payload(title, shop="Steam"):
    from gamebot.models import to_jsonable

    deal = _deal("INR")
    return to_jsonable(Deal(**{**deal.__dict__, "title": title, "shop_name": shop}))


def test_automatic_posts_have_a_big_heading_and_no_small_card_header():
    from gamebot.discord_ui.notifier import build_messages
    from gamebot.models import to_jsonable

    now = datetime(2026, 11, 30, 14, tzinfo=timezone.utc)
    game = next(g for g in parse_free_games(fixture_json("epic_free_games.json"), now) if g.status == "current")
    [epic] = build_messages("epic_current", [to_jsonable(game)], _SETTINGS)
    assert epic.content == "## 🎁 Epic Games · Free now"
    assert epic.embeds[0].author.name is None  # the heading already says it

    [deals] = build_messages("deal", [_deal_payload("A"), _deal_payload("B")], _SETTINGS)
    assert deals.content == "## 🏷️ Steam deals" and len(deals.embeds) == 2
    assert all(e.author.name is None for e in deals.embeds)

    [mixed] = build_messages("deal", [_deal_payload("A"), _deal_payload("B", shop="Epic Game Store")], _SETTINGS)
    assert mixed.content == "## 🏷️ Game deals"
    assert {e.author.name for e in mixed.embeds} == {"🏷️ STEAM DEAL", "🏷️ EPIC GAME STORE DEAL"}

    [single] = build_messages("deal", [_deal_payload("A")], _SETTINGS)
    assert single.content == "## 🏷️ Steam deal"


def test_command_replies_keep_their_small_source_line():
    # /epic and /deals replies have no heading above them, so the card names its source.
    assert E.deal_embed(_deal("INR")).author.name == "🏷️ STEAM DEAL"
