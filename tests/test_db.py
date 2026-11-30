from datetime import datetime, timedelta, timezone

import pytest

from gamebot.db import Database, Repository
from gamebot.db.database import MIGRATIONS_DIR

NOW = datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc)


async def test_migrations_apply_once(tmp_path):
    path = tmp_path / "bot.sqlite3"
    db = Database(path)
    latest = len(list(MIGRATIONS_DIR.glob("*.sql")))
    await db.connect()
    assert await db.schema_version() == latest
    await db.close()
    db = Database(path)
    await db.connect()  # second connect must not re-run migrations
    assert await db.schema_version() == latest
    await db.close()


async def test_notification_dedup(repo: Repository):
    assert await repo.enqueue("deal", "k1", {"a": 1}, NOW)
    assert not await repo.enqueue("deal", "k1", {"a": 2}, NOW)
    assert await repo.enqueue("epic_current", "k1", {"a": 3}, NOW)  # different kind
    assert len(await repo.pending_notifications()) == 2


async def test_transaction_rolls_back_on_error(repo: Repository):
    with pytest.raises(RuntimeError):
        async with repo.db.transaction():
            await repo.enqueue("deal", "rollback", {}, NOW)
            raise RuntimeError("boom")
    assert await repo.pending_notifications() == []


async def test_nested_transactions_join_the_outer_one(repo: Repository):
    async with repo.db.transaction():
        await repo.enqueue("deal", "a", {}, NOW)
        async with repo.db.transaction():
            await repo.enqueue("deal", "b", {}, NOW)
    assert len(await repo.pending_notifications()) == 2


async def test_job_lock_is_exclusive_until_expiry(repo: Repository):
    assert await repo.acquire_lock("epic", "owner-a", 600, NOW)
    assert not await repo.acquire_lock("epic", "owner-b", 600, NOW + timedelta(minutes=5))
    assert await repo.acquire_lock("epic", "owner-b", 600, NOW + timedelta(minutes=11))  # lease expired
    await repo.release_lock("epic", "owner-b")
    assert await repo.acquire_lock("epic", "owner-a", 600, NOW + timedelta(minutes=12))


async def test_guild_settings_and_targets(repo: Repository):
    await repo.set_guild_channel(1, "epic", 100, NOW)
    await repo.set_guild_channel(2, "gp_leaving", 200, NOW)
    await repo.set_guild_reminders(2, False, NOW)
    await repo.set_guild_channel(3, "gp_leaving", 300, NOW)
    assert await repo.guild_targets("epic") == [(1, 100)]
    assert sorted(await repo.guild_targets("gp_leaving")) == [(2, 200), (3, 300)]
    assert await repo.guild_targets("gp_leaving", reminders_only=True) == [(3, 300)]
    with pytest.raises(KeyError):
        await repo.set_guild_channel(1, "epic_channel_id; DROP TABLE deals", 1, NOW)


async def test_sync_status_tracks_failures(repo: Repository):
    await repo.record_sync("epic", ok=False, started=NOW, duration_ms=5, error="boom")
    await repo.record_sync("epic", ok=False, started=NOW, duration_ms=5, error="boom again")
    row = (await repo.sync_statuses())["epic"]
    assert row["consecutive_failures"] == 2 and row["last_success_at"] is None
    await repo.record_sync("epic", ok=True, started=NOW, duration_ms=5, result="ok")
    row = (await repo.sync_statuses())["epic"]
    assert row["consecutive_failures"] == 0 and row["last_success_at"] and row["last_error"] is None
