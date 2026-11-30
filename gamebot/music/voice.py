"""Voice connection with counters, so silent playback can be diagnosed from /healthz.

discord.py drops audio quietly in two places: a UDP send that fails is only
logged at debug level, and while Discord's end-to-end encryption (DAVE) is not
ready, frames go out unencrypted and listeners' apps discard them. These
counters and a short log of voice events make both visible without host logs.
Nothing here contains keys, tokens or song names.
"""

from __future__ import annotations

import collections
import logging
import math
import re
import time
from typing import Any

import discord

VOICE_LOGGERS = ("discord.voice_state", "discord.voice_client", "discord.player", "discord.gateway")
LOG_SIZE = 30


class TrackedVoiceClient(discord.VoiceClient):
    """discord.VoiceClient that counts what it sends."""

    def __init__(self, client: discord.Client, channel: discord.abc.Connectable) -> None:
        super().__init__(client, channel)
        self.packets_sent = 0
        self.packets_failed = 0
        self.frames_without_e2ee = 0
        self.last_send_error: str | None = None

    def create_connection_state(self):  # type: ignore[override]
        state = super().create_connection_state()
        original = state.send_packet

        def send_packet(packet: bytes) -> None:
            try:
                original(packet)
            except OSError as exc:
                self.packets_failed += 1
                self.last_send_error = f"{type(exc).__name__}: {exc}"[:200]
                raise
            self.packets_sent += 1

        state.send_packet = send_packet  # type: ignore[method-assign]
        return state

    def _get_voice_packet(self, data: bytes):  # type: ignore[override]
        conn = self._connection
        if conn.dave_protocol_version and not conn.can_encrypt:
            self.frames_without_e2ee += 1  # listeners drop these while encryption is required
        return super()._get_voice_packet(data)


def voice_diagnostics(voice: Any, guild: discord.Guild) -> dict[str, Any]:
    if voice is None:
        return {"connected": False}
    conn = getattr(voice, "_connection", None)
    dave = getattr(conn, "dave_session", None)
    audio = getattr(voice, "_player", None)
    me = getattr(guild, "me", None)
    state = getattr(me, "voice", None)
    channel = getattr(voice, "channel", None)
    try:
        perms = channel.permissions_for(me) if channel is not None and me is not None else None
    except Exception:  # partial objects while reconnecting
        perms = None
    latency = getattr(voice, "latency", float("inf"))
    info: dict[str, Any] = {
        "connected": voice.is_connected(),
        "playing": voice.is_playing(),
        "paused": voice.is_paused(),
        "frames_played": getattr(audio, "loops", None),
        "packets_sent": getattr(voice, "packets_sent", None),
        "packets_failed": getattr(voice, "packets_failed", None),
        "last_send_error": getattr(voice, "last_send_error", None),
        "frames_without_e2ee": getattr(voice, "frames_without_e2ee", None),
        "transport_mode": getattr(voice, "mode", None) if isinstance(getattr(voice, "mode", None), str) else None,
        "latency_ms": round(latency * 1000) if math.isfinite(latency) else None,
        "dave_version": getattr(conn, "dave_protocol_version", None),
        "dave_status": str(dave.status).rsplit(".", 1)[-1] if dave is not None else None,
        "dave_ready": bool(getattr(conn, "can_encrypt", False)),
        "dave_pending_transitions": len(getattr(conn, "dave_pending_transitions", {}) or {}),
        "bot_server_muted": getattr(state, "mute", None),
        "bot_suppressed": getattr(state, "suppress", None),
        "can_speak": getattr(perms, "speak", None),
        "can_use_voice_activity": getattr(perms, "use_voice_activation", None),
    }
    if dave is not None and getattr(dave, "ready", False):
        try:
            stats = dave.get_encryption_stats()
            info["e2ee_encrypted"] = stats.successes
            info["e2ee_failed"] = stats.failures
            info["e2ee_missing_keys"] = stats.missing_keys
        except Exception:  # stats are optional
            pass
    return info


def without_ids(text: str | None) -> str | None:
    """An error message with video ids and links removed (so /healthz never reveals what was played)."""
    if not text:
        return text
    text = re.sub(r"https?://\S+", "<link>", text)
    return re.sub(r"\[(\w+)\] [\w-]{6,}: ", r"[\1] ", text)[:300]


class VoiceLog(logging.Handler):
    """Keeps the last few voice-related log lines (INFO and above) for /healthz."""

    _installed: VoiceLog | None = None

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.lines: collections.deque[str] = collections.deque(maxlen=LOG_SIZE)

    @classmethod
    def install(cls) -> VoiceLog:
        if cls._installed is None:
            cls._installed = cls()
            for name in VOICE_LOGGERS:
                logging.getLogger(name).addHandler(cls._installed)
        return cls._installed

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == "discord.gateway" and "voice" not in record.getMessage().lower():
            return  # the main gateway's lines (session ids) are not voice related
        try:
            text = record.getMessage()
        except Exception:
            return
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            text += f" | {type(exc).__name__}: {exc}"
        stamp = time.strftime("%H:%M:%S", time.gmtime(record.created))
        self.lines.append(f"{stamp} {record.levelname} {record.name.split('.')[-1]}: {text}"[:300])
