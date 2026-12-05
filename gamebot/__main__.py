"""Entry point.

    python -m gamebot               Run the bot
    python -m gamebot --dry-run     Run every sync once against the live APIs, print what
                                    would be posted, never connect to Discord
    python -m gamebot --healthcheck Exit 0 if the running bot wrote a heartbeat recently
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import tempfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gamebot.config import ConfigError, Settings, load_settings
from gamebot.container import drop_privileges, keep_to_cores


def _run_bot(settings: Settings) -> int:
    cores = keep_to_cores()  # first, before any thread or child process exists: they inherit it

    import discord

    from gamebot.discord_ui.bot import GameBot

    discord.utils.setup_logging(level=getattr(logging, settings.log_level, logging.INFO), root=True)
    if cores is not None:
        logging.getLogger("gamebot").info("Running on CPU cores %s", cores)
    bot = GameBot(settings)
    try:
        bot.run(settings.discord_token or "", log_handler=None)
    except discord.LoginFailure:
        logging.getLogger("gamebot").error("Discord rejected the token. Check DISCORD_TOKEN.")
        return 1
    return 0


async def _dry_run(settings: Settings, sources: list[str], db_path: str | None) -> int:
    """Exercise integrations + services + embed rendering end to end, without Discord."""
    from gamebot.db import Database, Repository
    from gamebot.discord_ui.bot import build_http, build_services
    from gamebot.discord_ui.notifier import build_messages
    from gamebot.http import SourceError

    tmp = None
    if db_path is None:
        tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(tmp.name) / "dry-run.sqlite3")
    db = Database(db_path)
    await db.connect()
    repo = Repository(db)
    web = build_http(settings)
    epic, deals, gamepass = build_services(settings, web, repo)
    jobs = {"epic": epic.sync, "deals": deals.sync, "xbox": gamepass.sync}
    exit_code = 0
    try:
        for name in sources:
            print(f"\n=== {name} ===")
            try:
                result = await jobs[name]()
                print(f"OK: {result.summary()}")
            except SourceError as exc:
                exit_code = 1
                print(f"FAILED: {exc}")

        pending = await repo.pending_notifications()
        print(f"\n=== {len(pending)} notification(s) would be posted ===")
        groups: dict[tuple[str, str], list[dict]] = {}
        for row in pending:
            groups.setdefault((row["kind"], row["group_key"] or str(row["id"])), []).append(row)
        for (kind, _), rows in groups.items():
            messages = build_messages(kind, [r["payload"] for r in rows], settings)
            for out in messages:
                if out.content:
                    print(f"\n{out.content}")
                for embed in out.embeds:
                    detail = (embed.description or "").replace("\n", " ")
                    print(f"  [{kind}] {embed.title} | {detail[:200]}")
                if sum(len(e) for e in out.embeds) + len(out.content or "") > 6000:
                    raise AssertionError(f"Message exceeds Discord's 6000 character limit ({kind})")
        kinds = Counter(r["kind"] for r in pending)
        print("\nBy kind:", dict(kinds) or "none")
    finally:
        await web.close()
        await db.close()
        if tmp:
            tmp.cleanup()
    return exit_code


def _healthcheck(settings: Settings, max_age_minutes: int = 5) -> int:
    heartbeat = settings.database_path.parent / "heartbeat"
    try:
        stamp = datetime.fromisoformat(heartbeat.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        print("unhealthy: no heartbeat")
        return 1
    age = datetime.now(timezone.utc) - stamp
    if age > timedelta(minutes=max_age_minutes):
        print(f"unhealthy: heartbeat is {age} old")
        return 1
    print("healthy")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gamebot", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="sync once against live APIs and print, no Discord")
    parser.add_argument("--source", action="append", choices=["epic", "deals", "xbox"], help="limit --dry-run to a source")
    parser.add_argument("--db", help="database file for --dry-run (default: temporary)")
    parser.add_argument("--healthcheck", action="store_true", help="check the running bot's heartbeat")
    args = parser.parse_args(argv)

    try:
        settings = load_settings(require_token=not (args.dry_run or args.healthcheck))
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if args.healthcheck:
        return _healthcheck(settings)
    # In Docker: take ownership of the mounted data directory, then stop being root.
    drop_privileges(settings.database_path.parent)
    if args.dry_run:
        logging.basicConfig(level=getattr(logging, settings.log_level, logging.INFO), format="%(levelname)s %(name)s: %(message)s")
        return asyncio.run(_dry_run(settings, args.source or ["epic", "deals", "xbox"], args.db))
    return _run_bot(settings)


if __name__ == "__main__":
    sys.exit(main())
