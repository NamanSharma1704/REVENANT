"""Cover art for Game Pass lists: lookup order, exact matching, storage and display."""

from datetime import date, datetime, timezone

from gamebot.discord_ui.embeds import entry_rows_to_pages
from gamebot.http import SourceUnavailable
from gamebot.integrations.artwork import THUMB_SIZE, ArtworkClient
from gamebot.models import GamePassEntry
from gamebot.services.gamepass_service import GamePassService

NOW = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)


def _ms(*products):
    return {"Results": [{"ProductFamilyName": "Games", "Products": list(products)}]}


class FakeHttp:
    def __init__(self, response=None, fail=False):
        self.response, self.fail = response, fail

    async def get_json(self, url, params=None, headers=None):
        if self.fail:
            raise SourceUnavailable("microsoft down")
        return self.response


class FakeITAD:
    def __init__(self, results=(), configured=True, fail=False):
        self.results, self.configured, self.fail = list(results), configured, fail

    async def search(self, title, results=5):
        if self.fail:
            raise SourceUnavailable("itad down")
        return self.results


# ------------------------------------------------------------------ lookup

async def test_microsoft_match_wins_and_is_resized():
    http = FakeHttp(_ms({"Title": "Banjo-Kazooie", "Icon": "//store-images.s-microsoft.com/image/apps.1"}))
    url, complete = await ArtworkClient(http, FakeITAD()).find("Banjo Kazooie")
    assert url == "https://store-images.s-microsoft.com/image/apps.1" + THUMB_SIZE and complete


async def test_only_exact_titles_are_accepted_then_itad_fills_in():
    http = FakeHttp(_ms({"Title": "Dragon Ball FighterZ", "Icon": "//x/1"}))  # wrong game
    itad = FakeITAD([{"title": "DRAGON BALL XENOVERSE 2", "assets": {"boxart": "https://itad/boxart.jpg"}}])
    url, complete = await ArtworkClient(http, itad).find("Dragon Ball Xenoverse 2")
    assert url == "https://itad/boxart.jpg" and complete


async def test_no_match_anywhere_is_complete_but_empty():
    url, complete = await ArtworkClient(FakeHttp(_ms()), FakeITAD([])).find("Paw Patrol: Dino World")
    assert (url, complete) == (None, True)


async def test_failed_source_is_retried_later():
    url, complete = await ArtworkClient(FakeHttp(fail=True), FakeITAD(configured=False)).find("Halo")
    assert (url, complete) == (None, False)


# ------------------------------------------------------------------ storage

class FakeArtwork:
    def __init__(self, urls, incomplete=()):
        self.urls, self.incomplete, self.asked = urls, set(incomplete), []

    async def find(self, title):
        self.asked.append(title)
        return self.urls.get(title), title not in self.incomplete


def _entry(category, title, day):
    return GamePassEntry(category, title, day, None, ("PC",), ("Game Pass Ultimate",))


async def test_fill_artwork_stores_once_per_game_and_retries_failures(repo, settings):
    for category, title, day in [
        ("upcoming", "Hela: of Mice & Magic", date(2026, 12, 1)),
        ("added", "Hela: of Mice & Magic", date(2026, 12, 1)),  # same game, promoted
        ("added", "Paw Patrol: Dino World", date(2026, 11, 17)),
        ("added", "Halo", date(2026, 11, 20)),
    ]:
        await repo.insert_entry(_entry(category, title, day), title.lower(), None, NOW)

    art = FakeArtwork({"Hela: of Mice & Magic": "https://img/hela.jpg"}, incomplete={"Halo"})
    svc = GamePassService(client=None, repo=repo, settings=settings, artwork=art)  # type: ignore[arg-type]
    assert await svc.fill_artwork() == 1
    assert sorted(art.asked) == ["Halo", "Hela: of Mice & Magic", "Paw Patrol: Dino World"]  # Hela asked once

    rows = {r["title"]: r for r in await repo.list_entries("added", date_from=date(2026, 11, 1))}
    assert rows["Hela: of Mice & Magic"]["artwork_url"] == "https://img/hela.jpg"
    assert rows["Paw Patrol: Dino World"]["artwork_url"] is None

    art.asked.clear()
    await svc.fill_artwork()
    assert art.asked == ["Halo"]  # only the lookup that failed is tried again


# ------------------------------------------------------------------ display

def test_cards_have_thumbnails_and_fit_discord_limits():
    rows = [
        {
            "category": "added", "title": f"Game {i}", "event_date": "2026-11-20", "date_text": None,
            "platforms": '["PC"]', "tiers": '["Game Pass Ultimate"]', "notes": "[]",
            "article_url": "https://news.xbox.com/x", "artwork_url": f"https://img/{i}.jpg" if i % 2 == 0 else None,
        }
        for i in range(12)
    ]
    pages = entry_rows_to_pages("added", rows)
    assert [len(p) for p in pages] == [5, 5, 2]
    first = pages[0]
    assert first[0].thumbnail.url == "https://img/0.jpg" and first[1].thumbnail.url is None
    assert first[0].url.startswith("https://news.xbox.com/x#") and first[-1].footer.text.startswith("Source: Xbox Wire")
    assert len({card.url for card in first}) == len(first)  # Discord merges embeds sharing a URL
    assert all(len(p) <= 10 and sum(len(e) for e in p) <= 6000 for p in pages)
