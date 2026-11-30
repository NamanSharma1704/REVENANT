from collections import Counter
from datetime import date

import pytest

from gamebot.integrations.xbox import (
    is_game_pass_related,
    parse_announcement_date,
    parse_feed,
    parse_tiers,
    parse_wave_article,
)
from tests.conftest import fixture_text


def _entries(name, published):
    return parse_wave_article(fixture_text(name), published)


def _by_title(entries):
    return {e.title: e for e in entries}


def test_november_wave_2_sections():
    entries = _entries("xbox_wave_2026_11_17.html", date(2026, 11, 17))
    counts = Counter(e.category for e in entries)
    assert counts == {"added": 1, "upcoming": 9, "leaving": 8}
    games = _by_title(entries)

    paw = games["Paw Patrol: Dino World"]
    assert paw.category == "added" and paw.date == date(2026, 11, 17)
    assert paw.tiers == ("Game Pass Ultimate", "Game Pass Premium", "PC Game Pass")

    outlast = games["The Outlast Trials"]
    assert outlast.category == "upcoming" and outlast.date == date(2026, 12, 1)
    assert outlast.platforms == ("Cloud", "XBOX Series X|S", "PC")

    roadside = games["Roadside Research"]
    assert roadside.notes == ("Game Preview",)

    leaving = [e for e in entries if e.category == "leaving"]
    assert {e.date for e in leaving} == {date(2026, 11, 30)}
    assert all(e.tiers == () for e in leaving)  # tiers are not stated for departures


def test_in_game_benefits_are_ignored():
    titles = {e.title for e in _entries("xbox_wave_2026_11_17.html", date(2026, 11, 17))}
    assert not any("World of Tanks" in t for t in titles)


def test_essential_section_takes_date_from_intro_and_tier_from_heading():
    games = _by_title(_entries("xbox_wave_2026_11_03.html", date(2026, 11, 3)))
    banjo = games["Banjo Kazooie"]
    assert banjo.category == "upcoming"
    assert banjo.date == date(2026, 11, 15)
    assert banjo.tiers == ("Game Pass Essential",)


def test_in_case_you_missed_it_counts_as_added_and_game_updates_are_ignored():
    games = _by_title(_entries("xbox_wave_2026_11_03.html", date(2026, 11, 3)))
    assert games["Gravhounds"].category == "added"
    assert "League of Legends" not in games  # "Game Updates" section


def test_malformed_markup_still_parses():
    # Source HTML: <li><em>GoldenEye 007 (</em>Cloud and Console)</li>
    games = _by_title(_entries("xbox_wave_2026_11_03.html", date(2026, 11, 3)))
    goldeneye = games["GoldenEye 007"]
    assert goldeneye.category == "leaving"
    assert goldeneye.platforms == ("Cloud", "Console")


def test_two_leaving_sections_keep_their_own_dates():
    entries = _entries("xbox_wave_2026_10_20.html", date(2026, 10, 20))
    leaving = {e.title: e.date for e in entries if e.category == "leaving"}
    assert leaving["Deep Rock Galactic"] == date(2026, 10, 31)
    assert leaving["Football Manager 26"] == date(2026, 11, 10)


def test_coming_soon_dated_before_the_post_is_already_added():
    games = _by_title(_entries("xbox_wave_2026_07_07.html", date(2026, 7, 7)))
    assert games["Winds of Arcana: Ruination"].category == "added"


@pytest.mark.parametrize(
    ("text", "reference", "expected"),
    [
        ("November 18", date(2026, 11, 17), date(2026, 11, 18)),
        ("January 6", date(2026, 12, 16), date(2027, 1, 6)),  # year rollover
        ("Dec. 1", date(2026, 11, 17), date(2026, 12, 1)),
        ("Available Now", date(2026, 11, 3), date(2026, 11, 3)),
        ("February 30", date(2026, 11, 3), None),
        ("Later this year", date(2026, 11, 3), None),
    ],
)
def test_date_parsing(text, reference, expected):
    assert parse_announcement_date(text, reference) == expected


def test_tier_parsing():
    text = "Now with Game Pass Premium; joining Game Pass Ultimate and PC Game Pass"
    assert parse_tiers(text) == ("Game Pass Ultimate", "Game Pass Premium", "PC Game Pass")


def test_feed_relevance_and_catalog_detection():
    articles = parse_feed(fixture_text("xbox_gamepass_feed.xml"))
    catalog = [a for a in articles if a.is_catalog_update]
    assert len(catalog) == 3
    assert all(a.title.startswith("Coming to XBOX Game Pass") for a in catalog)
    free_play = [a for a in articles if a.title.startswith("Free Play Days")]
    assert free_play and all(not a.entries for a in free_play)
    assert all(a.url.startswith("https://news.xbox.com/") for a in articles)


def test_general_news_is_not_game_pass_news():
    assert not is_game_pass_related("Nioh 3 Is Coming to XBOX in 2027", ("Great Games",))
    assert is_game_pass_related("Free Play Days - Foo", ("Free Play Days", "Xbox Game Pass"))
    assert is_game_pass_related("Coming to Xbox Game Pass: Foo", ())
