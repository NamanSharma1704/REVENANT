"""Embed builders. Pure functions from models to ``discord.Embed``.

Each source has one identity, so posts can be told apart at a glance in a
busy channel, by three cues:

    Epic freebies   gold stripe   "🎁 EPIC GAMES · FREE NOW"     big banner image
    Steam deals     blue stripe   "🏷️ STEAM DEAL"                compact card, small thumbnail
    Xbox Game Pass  green stripe  "🎮 XBOX GAME PASS · ..."      header, then one card per game
                                                                  with a small cover thumbnail

The colours are distinct from each other and readable in light and dark mode;
they are inspired by, not copied from, each store's branding.

Rules applied everywhere:

* Prices are formatted from their own currency code. INR is only ever shown
  for verified Indian store prices.
* Every embed links its original source.
* Real timestamps (Epic) use Discord's <t:..> markup so each user sees their
  local time. Date-only values (Game Pass) are shown as plain dates, because
  converting a bare date through a timezone can shift it by a day.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import discord

from gamebot.models import Deal, EpicFreeGame, GamePassEntry, PriceQuote
from gamebot.textutil import normalize_title, truncate

EPIC_COLOR = discord.Color.from_rgb(245, 184, 61)  # gold
DEALS_COLOR = discord.Color.from_rgb(59, 142, 234)  # blue
GAMEPASS_COLOR = discord.Color.from_rgb(60, 176, 67)  # green, for every Game Pass post
INFO_COLOR = discord.Color.blurple()
WARN_COLOR = discord.Color.from_rgb(200, 60, 60)

EPIC_LABEL = "🎁 EPIC GAMES"
DEAL_ICON = "🏷️"
GAMEPASS_LABEL = "🎮 XBOX GAME PASS"

OFFER_TYPES = {"BASE_GAME": None, "ADD_ON": "Add-on", "BUNDLE": "Bundle", "DLC": "DLC", "EDITION": "Edition"}


def _ts(value: datetime, style: str = "F") -> str:
    return f"<t:{int(value.timestamp())}:{style}>"


def fmt_date(value: date | str | None) -> str:
    if value is None:
        return "Date not announced"
    if isinstance(value, str):
        value = date.fromisoformat(value)
    return f"{value.day} {value:%b %Y}"


def short_tier(tier: str) -> str:
    return tier.replace("Game Pass ", "") if tier.startswith("Game Pass ") else tier


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


# ------------------------------------------------------------------ Epic

def epic_embed(game: EpicFreeGame, show_source: bool = True) -> discord.Embed:
    """show_source=False for automatic posts, where a big heading above the card names the source."""
    current = game.status == "current"
    if game.original_price is not None:
        price = f"~~{game.original_price.format()}~~ → **FREE** (100% off)"
    elif game.is_free_to_play:
        price = "**Free-to-play** (no regular price listed)"
    else:
        price = "**FREE**"
    if current:
        when = f"Free until {_ts(game.end, 'f')} ({_ts(game.end, 'R')})"
    else:
        when = f"Free from {_ts(game.start, 'f')} ({_ts(game.start, 'R')}) until {_ts(game.end, 'D')}"
    lines = [price, when, f"**[Claim it on the Epic Games Store]({game.store_url})**"]
    if game.description:
        lines += ["", truncate(game.description, 300)]

    url = game.store_url
    if "/p/" not in url and "/bundles/" not in url:
        # No product page (e.g. "Mystery Game"): several such cards would share the free-games
        # page URL, and Discord merges embeds of one message that share a URL.
        url = f"{url.split('#')[0]}#{game.offer_id}"
    embed = discord.Embed(title=truncate(game.title, 256), url=url, description="\n".join(lines), color=EPIC_COLOR)
    if show_source:
        embed.set_author(name=f"{EPIC_LABEL} · {'FREE NOW' if current else 'FREE NEXT'}")
    kind = OFFER_TYPES.get(game.offer_type, game.offer_type.replace("_", " ").title())
    if kind:
        embed.add_field(name="Type", value=kind, inline=True)
    if game.image_url:
        embed.set_image(url=game.image_url)
    seller = f" · {game.seller}" if game.seller else ""
    embed.set_footer(text=f"Epic Games Store · India{seller}")
    return embed


# ------------------------------------------------------------------ Deals

def _shows_as_reference(deal: Deal) -> bool:
    """A non-Indian price may be shown as a labelled reference only in its own foreign currency.

    An "INR" figure that is not verified is a conversion made by the source, so
    no amount is shown for it at all.
    """
    return not deal.is_verified_inr and deal.price.currency != "INR" and deal.regular.currency != "INR"


def _deal_price_text(deal: Deal, show_usd_reference: bool) -> str:
    """A deal's price line, honest about the currency."""
    if deal.is_verified_inr:
        return f"**{deal.price.format()}** ~~{deal.regular.format()}~~ · **-{deal.cut}%**"
    if deal.price.currency == "INR":
        return (
            f"**-{deal.cut}%** · Price (INR) unavailable: this store does not sell in INR. "
            "The rupee figure from the price source is a currency conversion, so it is not shown."
        )
    text = f"**-{deal.cut}%** · Price (INR) unavailable: no Indian store price was reported by the source."
    if show_usd_reference and _shows_as_reference(deal):
        text += (
            f"\nReference only, {deal.price.currency} (not converted): "
            f"**{deal.price.format()}** ~~{deal.regular.format()}~~"
        )
    return text


def deal_embed(deal: Deal, show_usd_reference: bool = True, compact: bool = True, show_source: bool = True) -> discord.Embed:
    """A deal card: price first, store in the header, small thumbnail (big image if compact=False)."""
    details = []
    if deal.is_verified_inr and deal.is_store_low:
        details.append(f"Lowest price ever on {deal.shop_name}")
    if deal.expiry:
        details.append(f"Ends {_ts(deal.expiry, 'R')}")
    description = _deal_price_text(deal, show_usd_reference)
    if details:
        description += "\n" + " · ".join(details)

    embed = discord.Embed(title=truncate(deal.title, 256), url=deal.url, description=description, color=DEALS_COLOR)
    if show_source:
        embed.set_author(name=f"{DEAL_ICON} {deal.shop_name.upper()} DEAL")
    if deal.image_url:
        if compact:
            embed.set_thumbnail(url=deal.image_url)
        else:
            embed.set_image(url=deal.image_url)
    if deal.source == "itad":
        footer = "Prices from IsThereAnyDeal · India (INR)"
    else:
        footer = "Prices from CheapShark · US store, USD only"
    embed.set_footer(text=footer)
    return embed


def quote_embed(quote: PriceQuote, show_usd_reference: bool = True) -> discord.Embed:
    best = quote.best
    url = best.url if best else (quote.usd_reference.url if quote.usd_reference else None)
    embed = discord.Embed(title=truncate(quote.title, 256), url=url, color=DEALS_COLOR if best else WARN_COLOR)
    embed.set_author(name=f"{DEAL_ICON} PRICE CHECK · INDIA")
    if best:
        price = f"**{best.price.format()}**"
        if best.cut > 0:
            price += f" ~~{best.regular.format()}~~ (-{best.cut}%)"
        embed.add_field(name="Best Indian price", value=f"{price}\nat [{best.shop_name}]({best.url})", inline=False)
        others = [f"{d.shop_name}: {d.price.format()}" + (f" (-{d.cut}%)" if d.cut else "") for d in quote.inr_offers[1:4]]
        if others:
            embed.add_field(name="Other stores (INR)", value="\n".join(others), inline=False)
        if best.is_store_low:
            embed.add_field(name="Price history", value=f"Lowest ever on {best.shop_name}", inline=True)
    else:
        sources = " and ".join(quote.sources_checked) or "the configured sources"
        embed.add_field(
            name="Price (INR)",
            value=f"Unavailable: {sources} returned no verified Indian store price for this game.",
            inline=False,
        )
        ref = quote.usd_reference
        if ref and show_usd_reference and _shows_as_reference(ref):
            text = f"**{ref.price.format()}**"
            if ref.cut > 0:
                text += f" ~~{ref.regular.format()}~~ (-{ref.cut}%)"
            embed.add_field(
                name=f"US store reference ({ref.price.currency}, not converted)",
                value=f"{text} at [{ref.shop_name}]({ref.url})",
                inline=False,
            )
    if quote.image_url:
        embed.set_thumbnail(url=quote.image_url)
    embed.set_footer(text="Checked: " + (", ".join(quote.sources_checked) or "none"))
    return embed


# ------------------------------------------------------------------ Game Pass

def _entry_line(entry: GamePassEntry, category: str) -> str:
    if category == "leaving":
        when = f"Leaves **{fmt_date(entry.date)}**"
    elif category == "upcoming":
        when = f"Expected **{fmt_date(entry.date)}**" if entry.date else (entry.date_text or "Date not announced")
    else:
        when = f"Available **{fmt_date(entry.date)}**" if entry.date else "Available now"
    first = [when]
    if entry.tiers:
        first.append(" · ".join(short_tier(t) for t in entry.tiers))
    lines = [" | ".join(first)]
    extra = list(entry.platforms) + list(entry.notes)
    if extra:
        lines.append(", ".join(extra))
    return truncate("\n".join(lines), 1024)


# category -> (header label, default title for n games)
_GP_STYLE = {
    "added": ("NOW AVAILABLE", lambda n: f"{_plural(n, 'game')} now on Game Pass"),
    "upcoming": ("COMING SOON", lambda n: f"{_plural(n, 'game')} coming to Game Pass"),
    "leaving": ("LEAVING SOON", lambda n: f"{_plural(n, 'game')} leaving Game Pass"),
}


def _card_url(base: str | None, title: str) -> str | None:
    """A per-game link. Discord merges embeds of one message that share a URL, which
    would hide all but the first card, so each card gets its own fragment."""
    if not base:
        return None
    slug = normalize_title(title).replace(" ", "-") or "game"
    return f"{base.split('#')[0]}#{slug}"


def game_card(entry: GamePassEntry, category: str, article_url: str | None, artwork_url: str | None) -> discord.Embed:
    """One game: name (linking to the announcement), dates and tiers, small cover thumbnail."""
    card = discord.Embed(
        title=truncate(entry.title, 256),
        url=_card_url(article_url, entry.title),
        description=_entry_line(entry, category),
        color=GAMEPASS_COLOR,
    )
    if artwork_url:
        card.set_thumbnail(url=artwork_url)
    return card


def gamepass_embeds(
    category: str,
    entries: list[GamePassEntry],
    article: dict[str, Any] | None,
    *,
    title: str | None = None,
    description: str | None = None,
    artwork: dict[str, str] | None = None,
    show_source: bool = True,
) -> list[discord.Embed]:
    """A header card, then one card per game with its cover art (``artwork``: normalised title -> url).

    The notifier splits the result into messages of at most 10 embeds.
    """
    label, default_title = _GP_STYLE[category]
    article_url = (article or {}).get("url")
    header = discord.Embed(
        title=truncate(title or default_title(len(entries)), 256),
        url=article_url or None,
        description=description or "Confirmed by the official Xbox Wire announcement.",
        color=GAMEPASS_COLOR,
    )
    if show_source:
        header.set_author(name=f"{GAMEPASS_LABEL} · {label}")
    artwork = artwork or {}
    cards = [game_card(e, category, article_url, artwork.get(normalize_title(e.title))) for e in entries]
    embeds = [header, *cards]
    if article:
        embeds[-1].set_footer(text=truncate(f"Xbox Wire · {article.get('title')}", 2048))
    return embeds


def gamepass_notification(
    kind: str, payloads: list[dict[str, Any]], artwork: dict[str, str] | None = None, show_source: bool = True
) -> list[discord.Embed]:
    """Combine queued Game Pass notifications of one group into embeds."""
    from gamebot.models import entry_from_dict

    category = {"gp_added": "added", "gp_upcoming": "upcoming", "gp_leaving": "leaving"}[kind]
    entries = [entry_from_dict(p["entry"]) for p in payloads]
    article = next((p.get("article") for p in payloads if p.get("article")), None)
    promoted = any(p.get("promoted") for p in payloads)
    title = description = None
    if promoted:
        title = f"{_plural(len(entries), 'game')} available from today"
        description = "Released on Game Pass today, per the official dates in the Xbox Wire announcement."
    elif category == "leaving":
        description = "Officially announced as leaving the Game Pass library. Play them while you can."
    return gamepass_embeds(
        category, entries, article, title=title, description=description, artwork=artwork, show_source=show_source
    )


def leaving_reminder_embeds(
    payload: dict[str, Any], today: date | None = None, artwork: dict[str, str] | None = None, show_source: bool = True
) -> list[discord.Embed]:
    """Departure reminder. Pass ``today`` so the wording matches the day it is actually posted."""
    from gamebot.models import entry_from_dict

    if today is not None:
        days = (date.fromisoformat(payload["leave_date"]) - today).days
    else:
        days = int(payload["days_left"])
    when = "today" if days <= 0 else "tomorrow" if days == 1 else f"in {days} days"
    entries = [entry_from_dict(e) for e in payload["entries"]]
    return gamepass_embeds(
        "leaving",
        entries,
        payload.get("article"),
        title=f"⏰ Last chance: leaving {when}",
        description=f"These games leave the Game Pass library on **{fmt_date(payload['leave_date'])}**.",
        artwork=artwork,
        show_source=show_source,
    )


def article_embed(row: dict[str, Any]) -> discord.Embed:
    embed = discord.Embed(title=truncate(row["title"], 256), url=row["url"], color=GAMEPASS_COLOR)
    embed.set_author(name=f"{GAMEPASS_LABEL} · NEWS")
    published = datetime.fromisoformat(row["published_at"])
    embed.description = truncate(row.get("summary"), 400) or None
    embed.add_field(name="Published", value=_ts(published, "D"), inline=True)
    if row.get("is_catalog_update"):
        counts = f"{row.get('n_added') or 0} added · {row.get('n_upcoming') or 0} upcoming · {row.get('n_leaving') or 0} leaving"
        embed.add_field(name="Catalog changes", value=counts, inline=True)
    if row.get("image_url"):
        embed.set_thumbnail(url=row["image_url"])
    embed.set_footer(text="Xbox Wire")
    return embed


def entry_rows_to_pages(category: str, rows: list[dict[str, Any]], per_page: int = 5) -> list[list[discord.Embed]]:
    """Paginate stored Game Pass entries for slash commands: one card per game with its cover."""
    from gamebot.services.gamepass_service import entry_from_row

    pages = []
    for start in range(0, len(rows), per_page):
        page = [
            game_card(entry_from_row(row), category, row.get("article_url"), row.get("artwork_url"))
            for row in rows[start : start + per_page]
        ]
        page[-1].set_footer(text="Source: Xbox Wire announcements · Titles link to the announcement")
        pages.append(page)
    return pages


# ------------------------------------------------------------------ misc

def error_embed(message: str) -> discord.Embed:
    return discord.Embed(description=message, color=WARN_COLOR)


def info_embed(title: str, message: str) -> discord.Embed:
    return discord.Embed(title=title, description=message, color=INFO_COLOR)
