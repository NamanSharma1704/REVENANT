"""Xbox Wire (news.xbox.com) Game Pass integration.

Discovery is RSS based:

* https://news.xbox.com/en-us/tag/xbox-game-pass/feed/  (Game Pass tag, kept current)
* https://news.xbox.com/en-us/feed/                     (main feed, catches untagged posts)

The /xbox-game-pass/ *category* feed was found to be stale (no posts since
September 2026), so the tag feed is used instead.

Relevance rules (no general Xbox news is treated as Game Pass news):

* An article is Game Pass related when its title mentions "Game Pass" or
  Xbox itself tagged it with the "Xbox Game Pass" category.
* Individual games are only extracted from articles whose *title* says
  "Game Pass" (the "Coming to Xbox Game Pass" wave posts), and only from
  sections with a recognised heading:

    Available Today / In Case You Missed It          -> added
    Coming Soon / Coming (Soon) to Game Pass <Tier>  -> upcoming
    Leaving <date>                                   -> leaving

  Everything else ("Game Updates", "In-Game Benefits", free play weekends,
  and so on) is ignored.

Article markup observed across waves (July to November 2026):

    <h2>Coming Soon</h2>
    <p><strong><em>Title</em> (Cloud, Xbox Series X|S, and PC) - November 18</strong><br>
       Game Pass Ultimate, PC Game Pass</p>
    <h2>Leaving November 30</h2>
    <ul><li><em>Title</em> (Cloud, Console, and PC)</li></ul>
"""

from __future__ import annotations

import asyncio
import calendar
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import feedparser
from bs4 import BeautifulSoup, NavigableString, Tag

from gamebot.http import HttpClient, SourceError
from gamebot.models import GamePassArticle, GamePassEntry
from gamebot.textutil import clean_text, normalize_title

log = logging.getLogger(__name__)

FEEDS = (
    "https://news.xbox.com/en-us/tag/xbox-game-pass/feed/",
    "https://news.xbox.com/en-us/feed/",
)

_TIERS = (
    ("Game Pass Ultimate", re.compile(r"\bGame Pass Ultimate\b", re.I)),
    ("Game Pass Premium", re.compile(r"\bGame Pass Premium\b", re.I)),
    ("Game Pass Essential", re.compile(r"\bGame Pass Essential\b", re.I)),
    ("Game Pass Standard", re.compile(r"\bGame Pass Standard\b", re.I)),
    ("Game Pass Core", re.compile(r"\bGame Pass Core\b", re.I)),
    ("PC Game Pass", re.compile(r"\bPC Game Pass\b", re.I)),
    ("EA Play", re.compile(r"\bEA Play\b", re.I)),
)
_PLATFORM_RE = re.compile(r"\b(cloud|console|pc|xbox|handheld|series\s*x|android|ios|windows)\b", re.I)
_DASH_SPLIT = re.compile(r"\s+[\u2013\u2014\-]\s+")
_NOW_RE = re.compile(r"\b(available\s+(now|today)|out\s+now|out\s+today)\b", re.I)
_IMG_RE = re.compile(r"""<img[^>]+src=["']([^"']+)["']""", re.I)

_MONTHS: dict[str, int] = {}
for _i in range(1, 13):
    _MONTHS[calendar.month_name[_i].lower()] = _i
    _MONTHS[calendar.month_abbr[_i].lower()] = _i
_MONTHS["sept"] = 9
_DATE_RE = re.compile(
    r"\b(" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b",
    re.I,
)


# ------------------------------------------------------------------ text helpers

def parse_announcement_date(text: str, reference: date) -> date | None:
    """Parse 'November 18' style dates. The year is inferred from the article date."""
    if _NOW_RE.search(text):
        return reference
    match = _DATE_RE.search(text)
    if not match:
        return None
    month = _MONTHS[match.group(1).lower()]
    day = int(match.group(2))
    try:
        if match.group(3):
            return date(int(match.group(3)), month, day)
        candidate = date(reference.year, month, day)
        # A December post announcing "January 6" means next January.
        if candidate < reference - timedelta(days=90):
            candidate = date(reference.year + 1, month, day)
        return candidate
    except ValueError:
        return None


def parse_tiers(text: str) -> tuple[str, ...]:
    return tuple(name for name, pattern in _TIERS if pattern.search(text))


def _split_platforms(group: str) -> list[str]:
    parts = re.split(r",|\band\b|&", group)
    return [p.strip() for p in parts if p.strip()]


# ------------------------------------------------------------------ section parsing

@dataclass
class _Section:
    category: str  # added | upcoming | leaving
    date: date | None = None
    date_text: str | None = None
    tier_override: tuple[str, ...] = ()


def classify_heading(text: str, reference: date) -> _Section | None:
    cleaned = clean_text(text)
    t = cleaned.lower().strip(" :!")
    if t.startswith("leaving"):
        rest = cleaned[len("leaving"):].strip(" :")
        return _Section("leaving", parse_announcement_date(rest, reference), rest or None)
    if t.startswith(("coming soon to game pass", "coming to game pass", "coming soon to pc game pass")):
        return _Section("upcoming", tier_override=parse_tiers(cleaned))
    if t.startswith("coming soon"):
        return _Section("upcoming")
    if t in {"available today", "available now", "out today", "out now", "new today"}:
        return _Section("added", reference, "Available today")
    if t == "in case you missed it":
        return _Section("added", reference, "Available now")
    return None  # Game Updates, In-Game Benefits and anything unknown are ignored


def _significant_children(tag: Tag) -> list:
    return [c for c in tag.children if not (isinstance(c, NavigableString) and not c.strip())]


def _split_header(full: str, title: str) -> tuple[str, list[str], list[str]]:
    """Return (date_text, platforms, notes) from the part of a header after the title."""
    remainder = full[len(title):] if full.startswith(title) else full.replace(title, "", 1)
    date_text = ""
    parts = _DASH_SPLIT.split(" " + remainder + " ")
    if len(parts) > 1:
        date_text = parts[-1].strip()
        remainder = " ".join(parts[:-1])
    platforms: list[str] = []
    notes: list[str] = []
    for group in re.findall(r"\(([^()]*)\)", remainder):
        if _PLATFORM_RE.search(group):
            platforms.extend(_split_platforms(group))
        elif group.strip():
            notes.append(group.strip())
    # Malformed markup such as "<em>Title (</em>Cloud and Console)" leaves an
    # unbalanced group; recover platforms from it as well.
    if not platforms and _PLATFORM_RE.search(remainder):
        unbalanced = remainder.replace("(", " ").replace(")", " ")
        platforms = _split_platforms(clean_text(unbalanced))
    return date_text, platforms, notes


def _title_from(node: Tag) -> str | None:
    em = node.find(["em", "i"])
    if em is None:
        return None
    title = clean_text(em.get_text()).rstrip("( ").strip()
    return title or None


def _entry_from_paragraph(p: Tag, section: _Section, reference: date) -> GamePassEntry | None:
    children = _significant_children(p)
    if not children or not isinstance(children[0], Tag) or children[0].name not in ("strong", "b"):
        return None
    header_nodes = []
    idx = 0
    while idx < len(children) and isinstance(children[idx], Tag) and children[idx].name in ("strong", "b"):
        header_nodes.append(children[idx])
        idx += 1
    header = clean_text(" ".join(n.get_text() for n in header_nodes))
    title = None
    for node in header_nodes:
        title = _title_from(node)
        if title:
            break
    if title is None:
        # Bold text without an italic title is only an entry if it lists platforms.
        if not re.search(r"\([^()]*\)", header) or not _PLATFORM_RE.search(header):
            return None
        title = clean_text(header.split("(")[0])
    if not title:
        return None
    tail = clean_text(" ".join(c.get_text() if isinstance(c, Tag) else str(c) for c in children[idx:]))
    date_text, platforms, notes = _split_header(header, title)
    if not platforms and not date_text and not parse_tiers(tail):
        return None  # probably prose that happens to start with bold text
    return _make_entry(section, title, date_text, platforms, notes, parse_tiers(tail), reference)


def _entry_from_list_item(li: Tag, section: _Section, reference: date) -> GamePassEntry | None:
    full = clean_text(li.get_text())
    title = _title_from(li) or clean_text(full.split("(")[0])
    if not title:
        return None
    date_text, platforms, notes = _split_header(full, title)
    return _make_entry(section, title, date_text, platforms, notes, parse_tiers(full), reference)


def _make_entry(
    section: _Section,
    title: str,
    date_text: str,
    platforms: list[str],
    notes: list[str],
    tiers: tuple[str, ...],
    reference: date,
) -> GamePassEntry:
    category = section.category
    entry_date = section.date
    shown_date = section.date_text
    if date_text and category != "leaving":
        parsed = parse_announcement_date(date_text, reference)
        if parsed:
            entry_date, shown_date = parsed, date_text
    if category == "upcoming" and entry_date is not None and entry_date <= reference:
        category = "added"  # "Coming Soon ... Available Now" is already in the library
    return GamePassEntry(
        category=category,  # type: ignore[arg-type]
        title=title,
        date=entry_date,
        date_text=shown_date,
        platforms=tuple(dict.fromkeys(platforms)),
        tiers=tiers or section.tier_override,
        notes=tuple(notes),
    )


def parse_wave_article(html: str, published: date) -> list[GamePassEntry]:
    """Extract added/upcoming/leaving games from a 'Coming to Xbox Game Pass' post."""
    soup = BeautifulSoup(html, "html.parser")
    section: _Section | None = None
    entries: list[GamePassEntry] = []
    for el in soup.find_all(["h2", "h3", "h4", "p", "li"]):
        if el.name in ("h2", "h3", "h4"):
            found = classify_heading(el.get_text(), published)
            if found is not None or el.name == "h2":
                section = found
            continue
        if section is None:
            continue
        if el.name == "p":
            if el.find_parent("li") is not None:
                continue
            entry = _entry_from_paragraph(el, section, published)
            if entry:
                entries.append(entry)
            elif section.date is None and section.category == "upcoming":
                # e.g. "coming soon to the Game Pass Essential library on November 15:"
                text = clean_text(el.get_text())
                intro_date = parse_announcement_date(text, published)
                if intro_date and not _NOW_RE.search(text):
                    section.date = intro_date
                    match = _DATE_RE.search(text)
                    section.date_text = match.group(0) if match else None
        elif el.name == "li":
            entry = _entry_from_list_item(el, section, published)
            if entry:
                entries.append(entry)

    # The same title can appear twice in one post (e.g. listed and recapped).
    unique: dict[tuple[str, str], GamePassEntry] = {}
    for entry in entries:
        unique.setdefault((entry.category, normalize_title(entry.title)), entry)
    return list(unique.values())


# ------------------------------------------------------------------ feed parsing

def is_game_pass_related(title: str, categories: tuple[str, ...]) -> bool:
    return "game pass" in title.lower() or any(c.strip().lower() == "xbox game pass" for c in categories)


def is_catalog_post(title: str) -> bool:
    lowered = title.lower()
    return "game pass" in lowered and "free play days" not in lowered


def parse_feed(xml_text: str) -> list[GamePassArticle]:
    """Parse an RSS document into Game Pass related articles (others are dropped)."""
    parsed = feedparser.parse(xml_text)
    if parsed.bozo and not parsed.entries:
        raise SourceError(f"Could not parse Xbox RSS feed: {parsed.get('bozo_exception')!r}")
    articles = []
    for item in parsed.entries:
        title = clean_text(item.get("title", ""))
        categories = tuple(clean_text(t.get("term", "")) for t in item.get("tags", []) if t.get("term"))
        if not title or not is_game_pass_related(title, categories):
            continue
        stamp = item.get("published_parsed") or item.get("updated_parsed")
        link = item.get("link")
        if not stamp or not link:
            continue
        published = datetime(*stamp[:6], tzinfo=timezone.utc)
        content = item["content"][0].get("value", "") if item.get("content") else item.get("summary", "")
        summary = clean_text(re.sub(r"<[^>]+>", " ", item.get("summary", "")))
        summary = re.sub(r"\s*The post .* appeared first on .*$", "", summary)
        entries: tuple[GamePassEntry, ...] = ()
        if is_catalog_post(title):
            entries = tuple(parse_wave_article(content, published.date()))
        image = _IMG_RE.search(content)
        articles.append(
            GamePassArticle(
                guid=item.get("id") or link,
                url=link,
                title=title,
                published=published,
                categories=categories,
                summary=summary[:400] or None,
                image_url=image.group(1) if image else None,
                entries=entries,
                is_catalog_update=bool(entries),
            )
        )
    return articles


class XboxClient:
    def __init__(self, http: HttpClient, feeds: tuple[str, ...] = FEEDS) -> None:
        self._http = http
        self._feeds = feeds

    async def fetch_articles(self) -> list[GamePassArticle]:
        """Fetch all feeds and de-duplicate by GUID. Fails only if every feed fails."""
        articles: dict[str, GamePassArticle] = {}
        errors: list[Exception] = []
        for url in self._feeds:
            try:
                text = await self._http.get_text(url)
                # Parsing is CPU bound; keep it off the event loop.
                for article in await asyncio.to_thread(parse_feed, text):
                    articles.setdefault(article.guid, article)
            except SourceError as exc:
                log.warning("Xbox feed %s failed: %s", url, exc)
                errors.append(exc)
        if errors and len(errors) == len(self._feeds):
            raise SourceError(f"All Xbox feeds failed: {errors[0]}")
        return sorted(articles.values(), key=lambda a: a.published, reverse=True)
