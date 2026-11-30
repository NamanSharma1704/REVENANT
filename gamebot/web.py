"""Minimal HTTP server for hosts that require one (e.g. Render web services).

GET /         -> short plain-text banner
GET /healthz  -> JSON status; 200 once connected to Discord, 503 before that

It exposes only health information: never tokens, keys or channel IDs.
Render restarts an instance whose health check fails for 60 seconds, which
doubles as self-healing if the bot ever loses Discord for good.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

log = logging.getLogger(__name__)

StatusProvider = Callable[[], Awaitable[tuple[bool, dict[str, Any]]]]


class HealthServer:
    def __init__(self, status: StatusProvider, port: int, host: str = "0.0.0.0") -> None:
        self._status = status
        self.port = port
        self.host = host
        self._runner: web.AppRunner | None = None

    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self._index)
        app.router.add_get("/healthz", self._health)
        return app

    async def start(self) -> None:
        self._runner = web.AppRunner(self.build_app(), access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, self.host, self.port).start()
        log.info("Health server listening on %s:%d", self.host, self.port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _index(self, request: web.Request) -> web.Response:
        return web.Response(text="REVENANT Discord bot is running. Health: /healthz\n")

    async def _health(self, request: web.Request) -> web.Response:
        try:
            ok, payload = await self._status()
        except Exception:  # a broken status check must not crash the server
            log.exception("Health status check failed")
            ok, payload = False, {"status": "error"}
        return web.json_response(payload, status=200 if ok else 503)
