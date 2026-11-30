from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gamebot.config import load_settings  # noqa: E402
from gamebot.db import Database, Repository  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def fixture_json(name: str):
    return json.loads(fixture_text(name))


@pytest.fixture
def settings(monkeypatch):
    for key in ("DISCORD_TOKEN", "ITAD_API_KEY", "DEALS_SHOPS", "DEALS_MIN_DISCOUNT", "TIMEZONE"):
        monkeypatch.delenv(key, raising=False)
    return load_settings(env_file=None, require_token=False)


@pytest.fixture
def make_settings(settings):
    def _make(**overrides):
        return replace(settings, **overrides)

    return _make


@pytest.fixture
async def repo():
    db = Database(":memory:")
    await db.connect()
    yield Repository(db)
    await db.close()
