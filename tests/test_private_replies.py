"""Every slash command answer is private ("Only you can see this")."""

import re
from pathlib import Path
from types import SimpleNamespace

import discord

from gamebot.discord_ui.pagination import send_pages

COGS = Path(__file__).resolve().parent.parent / "gamebot" / "discord_ui" / "cogs"


class FakeResponse:
    def __init__(self, done=False):
        self.calls, self._done = [], done

    def is_done(self):
        return self._done

    async def send_message(self, **kwargs):
        self.calls.append(kwargs)


class FakeFollowup:
    def __init__(self):
        self.calls = []

    async def send(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(id=1)


def _interaction(deferred=False):
    async def original_response():
        return SimpleNamespace(id=2)

    return SimpleNamespace(
        response=FakeResponse(done=deferred), followup=FakeFollowup(), user=SimpleNamespace(id=7),
        original_response=original_response,
    )


def _pages(n):
    return [[discord.Embed(title=f"page {i}")] for i in range(n)]


async def test_single_page_reply_is_private():
    inter = _interaction()
    await send_pages(inter, _pages(1), empty_message="none")
    assert inter.response.calls[0]["ephemeral"] is True


async def test_paginated_and_deferred_replies_are_private():
    inter = _interaction()
    await send_pages(inter, _pages(3), empty_message="none")
    assert inter.response.calls[0]["ephemeral"] is True and "view" in inter.response.calls[0]

    deferred = _interaction(deferred=True)
    await send_pages(deferred, _pages(3), empty_message="none", content="header")
    assert deferred.followup.calls[0]["ephemeral"] is True


async def test_empty_result_message_is_private():
    inter = _interaction()
    await send_pages(inter, [], empty_message="Nothing here")
    assert inter.response.calls[0]["ephemeral"] is True


def test_no_command_can_reply_publicly():
    """Guard: every defer is private and nothing asks for a public reply."""
    for path in COGS.glob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert "ephemeral=False" not in source, path.name
        for call in re.findall(r"\.defer\(([^)]*)\)", source):
            assert "ephemeral=True" in call, f"{path.name}: defer({call}) would make the reply public"
        for call in re.findall(r"send_message\((.*?)\)\n", source, flags=re.S):
            assert "ephemeral=True" in call, f"{path.name}: send_message without ephemeral=True"
