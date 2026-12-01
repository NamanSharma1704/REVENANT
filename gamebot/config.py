"""Configuration loaded from environment variables (and an optional .env file).

All secrets come from the environment. Nothing here is hardcoded except
sensible, documented defaults.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


def _str(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _int(name: str, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    raw = _str(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} must be <= {maximum}, got {value}")
    return value


def _bool(name: str, default: bool) -> bool:
    raw = _str(name)
    if raw is None:
        return default
    if raw.lower() in {"1", "true", "yes", "on"}:
        return True
    if raw.lower() in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be true/false, got {raw!r}")


def _int_list(name: str, default: tuple[int, ...]) -> tuple[int, ...]:
    raw = _str(name)
    if raw is None:
        return default
    if raw.lower() == "all":
        return ()
    try:
        return tuple(int(part) for part in raw.replace(" ", "").split(",") if part)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a comma separated list of integers, got {raw!r}") from exc


@dataclass(frozen=True)
class Settings:
    discord_token: str | None
    dev_guild_id: int | None
    itad_api_key: str | None
    database_path: Path
    log_level: str
    timezone: ZoneInfo
    http_user_agent: str

    # Region. The bot is built around Indian pricing, so these are fixed
    # rather than configurable: changing them would break the INR guarantees.
    country: str = "IN"
    currency: str = "INR"

    # Scheduler intervals (minutes)
    epic_interval_minutes: int = 30
    deals_interval_minutes: int = 90
    xbox_interval_minutes: int = 20

    # Epic
    epic_include_free_to_play: bool = False

    # Deals
    deals_min_discount: int = 50
    deals_max_posts_per_run: int = 10
    deals_shops: tuple[int, ...] = (61, 16, 48)  # Steam, Epic Games Store, Microsoft Store
    deals_sort: str | None = "rank"  # most popular games first
    deals_include_dlc: bool = False
    deals_reannounce_days: int = 30
    deals_post_without_inr: bool = False
    show_usd_reference: bool = True

    # Game Pass
    gamepass_notify_max_age_hours: int = 72
    music_idle_minutes: int = 5  # leave the voice channel after this long with nothing playing

    # Hosting. Needed for hosts like Render's free tier (see README).
    port: int | None = None  # serve /healthz on this port when set (Render sets PORT)
    keep_alive_url: str | None = None  # ping <url>/healthz every 10 minutes so the host does not sleep
    ephemeral_storage: bool = False  # the database is wiped on restart: re-record silently, never repost
    # Channels per feed from the environment (feed name -> channel ids, one per
    # server). Re-applied at every start, so they survive a wiped database.
    env_channels: dict[str, tuple[int, ...]] = field(default_factory=dict)
    env_leaving_reminders: bool | None = None

    @property
    def itad_enabled(self) -> bool:
        return bool(self.itad_api_key)


# Environment variable for each feed's channel (feed names match the /setup choices).
CHANNEL_ENV_VARS = {
    "epic": "EPIC_CHANNEL_ID",
    "deals": "DEALS_CHANNEL_ID",
    "gp_added": "GP_ADDED_CHANNEL_ID",
    "gp_leaving": "GP_LEAVING_CHANNEL_ID",
    "gp_upcoming": "GP_UPCOMING_CHANNEL_ID",
}


# Channels that receive every feed (one per server), e.g. "111,222".
ALL_FEEDS_ENV_VAR = "ALL_FEEDS_CHANNEL_IDS"


def _channel_ids(name: str) -> tuple[int, ...]:
    """Parse "111, 222" into (111, 222). Empty and 0 entries mean "not set"."""
    raw = _str(name)
    if raw is None:
        return ()
    ids = []
    for part in raw.replace(";", ",").replace(" ", ",").split(","):
        if not part:
            continue
        if not part.isdigit():
            raise ConfigError(f"{name} must be Discord channel IDs separated by commas, got {part!r}")
        if int(part):
            ids.append(int(part))
    return tuple(ids)


def _env_channels() -> dict[str, tuple[int, ...]]:
    everything = _channel_ids(ALL_FEEDS_ENV_VAR)
    channels = {}
    for feed, name in CHANNEL_ENV_VARS.items():
        ids = tuple(dict.fromkeys(everything + _channel_ids(name)))  # merged, duplicates removed
        if ids:
            channels[feed] = ids
    return channels


def _port() -> int | None:
    port = _int("PORT", 0, minimum=0, maximum=65535)
    if port:
        return port
    # Render always expects a web service on a port (default 10000). If PORT was
    # blanked, e.g. by importing an .env file with "PORT=", still listen there.
    if (_str("RENDER") or "").lower() == "true":
        return 10000
    return None


def _keep_alive_url() -> str | None:
    if not _bool("KEEP_ALIVE", False):
        return None
    # Render sets RENDER_EXTERNAL_URL (e.g. https://myapp.onrender.com) on web services.
    url = _str("KEEP_ALIVE_URL") or _str("RENDER_EXTERNAL_URL")
    if not url:
        # Not on Render (e.g. the same .env on a PC, which never sleeps): nothing to ping, so stay off.
        logging.getLogger(__name__).warning(
            "KEEP_ALIVE is true but neither KEEP_ALIVE_URL nor RENDER_EXTERNAL_URL is set; keep-alive is off"
        )
        return None
    return url.rstrip("/")


def load_settings(env_file: str | os.PathLike[str] | None = ".env", require_token: bool = True) -> Settings:
    """Read settings from the environment.

    ``require_token`` is False for offline tooling (dry runs, health checks)
    that never connect to Discord.
    """
    if env_file:
        load_dotenv(env_file, override=False)

    token = _str("DISCORD_TOKEN")
    if require_token and not token:
        raise ConfigError("DISCORD_TOKEN is not set. Copy .env.example to .env and fill it in.")

    dev_guild = _str("DEV_GUILD_ID")
    tz_name = _str("TIMEZONE", "Asia/Kolkata")
    try:
        tz = ZoneInfo(tz_name)
    except Exception as exc:  # zoneinfo raises several types
        raise ConfigError(f"TIMEZONE {tz_name!r} is not a valid IANA timezone") from exc

    return Settings(
        discord_token=token,
        dev_guild_id=int(dev_guild) if dev_guild else None,
        itad_api_key=_str("ITAD_API_KEY"),
        database_path=Path(_str("DATABASE_PATH", "data/gamebot.sqlite3")),
        log_level=(_str("LOG_LEVEL", "INFO") or "INFO").upper(),
        timezone=tz,
        http_user_agent=_str("HTTP_USER_AGENT", "GameTrackerDiscordBot/1.0 (+self-hosted)"),
        # Lower bounds protect the upstream APIs from accidental hammering.
        epic_interval_minutes=_int("EPIC_INTERVAL_MINUTES", 30, minimum=10, maximum=1440),
        deals_interval_minutes=_int("DEALS_INTERVAL_MINUTES", 90, minimum=30, maximum=1440),
        xbox_interval_minutes=_int("XBOX_INTERVAL_MINUTES", 20, minimum=10, maximum=1440),
        epic_include_free_to_play=_bool("EPIC_INCLUDE_FREE_TO_PLAY", False),
        deals_min_discount=_int("DEALS_MIN_DISCOUNT", 50, minimum=0, maximum=100),
        deals_max_posts_per_run=_int("DEALS_MAX_POSTS_PER_RUN", 10, minimum=0, maximum=50),
        deals_shops=_int_list("DEALS_SHOPS", (61, 16, 48)),
        deals_sort=None if (_str("DEALS_SORT", "rank") or "").lower() in {"none", "default"} else _str("DEALS_SORT", "rank"),
        deals_include_dlc=_bool("DEALS_INCLUDE_DLC", False),
        deals_reannounce_days=_int("DEALS_REANNOUNCE_DAYS", 30, minimum=1),
        deals_post_without_inr=_bool("DEALS_POST_WITHOUT_INR", False),
        show_usd_reference=_bool("SHOW_USD_REFERENCE", True),
        gamepass_notify_max_age_hours=_int("GAMEPASS_NOTIFY_MAX_AGE_HOURS", 72, minimum=1),
        music_idle_minutes=_int("MUSIC_IDLE_MINUTES", 5, minimum=1, maximum=120),
        port=_port(),
        keep_alive_url=_keep_alive_url(),
        ephemeral_storage=_bool("EPHEMERAL_STORAGE", False),
        env_channels=_env_channels(),
        env_leaving_reminders=_bool("LEAVING_REMINDERS", True) if _str("LEAVING_REMINDERS") else None,
    )
