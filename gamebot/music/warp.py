"""Cloudflare WARP tunnel for the bot's YouTube traffic only.

YouTube answers a hosting provider's data-center address with "confirm you're
not a bot", but accepted Cloudflare WARP's IPv6 exits when tested on 30 Nov
2026 (its IPv4 exits were bot-checked). So, when the wgcf and wireproxy tools
are installed (the Docker image has them), the bot:

1. registers an anonymous WARP device once with wgcf (no email or login),
2. writes an IPv6-only WireGuard profile, so lookups and audio always leave
   from the same accepted address (YouTube binds each audio link to the
   address that asked for it),
3. runs wireproxy as a private HTTP proxy on 127.0.0.1 and restarts it if
   it stops.

Only yt-dlp's YouTube requests and FFmpeg's YouTube audio use the proxy
(see ytdl.py and audio.py). Discord, the game feeds and Spotify/Apple lookups
stay direct. Device keys are never logged or shown. YOUTUBE_WARP=off turns
the tunnel off; without the tools (local development) it is simply skipped.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import socket
import time
from pathlib import Path
from typing import Any

import aiohttp

log = logging.getLogger(__name__)

PROXY_PORT = 25345
TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
WARP_ENDPOINT = ("engage.cloudflareclient.com", 2408)
START_TIMEOUT_SECONDS = 30
RESTART_DELAYS = (5, 15, 60, 300)
WAIT_FOR_START_SECONDS = 25

_LONG_TOKEN = re.compile(r"[A-Za-z0-9+/=_-]{28,}")
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")


def _looks_like_key(text: str) -> bool:
    # Keys are base64 (mixed case, "+", "="); file paths in error messages are lowercase and stay readable.
    return ("+" in text or "=" in text) or (any(c.isupper() for c in text) and any(c.islower() for c in text))


def hide_secrets(text: str) -> str:
    """Error text without anything that looks like a key, token or device id."""
    text = _UUID.sub("<hidden>", text)
    return _LONG_TOKEN.sub(lambda m: "<hidden>" if _looks_like_key(m.group()) else m.group(), text)[:300]


def ipv6_only(profile: str, endpoint: str | None = None) -> str:
    """Rewrite a wgcf WireGuard profile so that only IPv6 travels through the tunnel.

    The tunnel itself may run over IPv4 (`endpoint`, an "ip:port" to use instead
    of the host name, since many servers have no IPv6 of their own).
    """
    lines = []
    has_v6 = False
    for line in profile.splitlines():
        key, sep, value = line.partition("=")
        name = key.strip().lower()
        if sep and name == "address":
            v6 = [a.strip() for a in value.split(",") if ":" in a]
            has_v6 = has_v6 or bool(v6)
            line = "Address = " + ", ".join(v6)
        elif sep and name == "dns":
            v6 = [a.strip() for a in value.split(",") if ":" in a] or ["2606:4700:4700::1111"]
            line = "DNS = " + ", ".join(v6)
        elif sep and name == "allowedips":
            line = "AllowedIPs = ::/0"
        elif sep and name == "endpoint" and endpoint:
            line = f"Endpoint = {endpoint}"
        lines.append(line)
    if not has_v6:
        raise ValueError("the WARP profile has no IPv6 address")
    return "\n".join(lines) + "\n"


_GO_LOG_TIME = re.compile(r"^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d\s+")


def tool_error(output: str) -> str:
    """The human-readable error from wgcf's output, which ends with a Go stack trace and "Error types" lines."""
    lines = [_GO_LOG_TIME.sub("", line).strip() for line in output.splitlines()]
    lines = [line for line in lines if line]
    for line in lines:
        lowered = line.lower()
        if lowered.startswith("error types") or line.startswith(("(", "|", "-", "github.com/", "runtime.")):
            continue
        if "error" in lowered or "failed" in lowered or "denied" in lowered or "no such file" in lowered:
            return hide_secrets(line)
    return hide_secrets(lines[-1]) if lines else "no output"


def parse_trace(text: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def _endpoint_ipv4() -> str | None:
    """WARP's endpoint as an IPv4 address, for servers without IPv6 connectivity."""
    host, port = WARP_ENDPOINT
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)
    except OSError:
        return None
    return f"{infos[0][4][0]}:{port}" if infos else None


class WarpTunnel:
    """Starts and watches the WARP proxy. `proxy` is set only while it works."""

    def __init__(self, state_dir: Path, port: int = PROXY_PORT) -> None:
        # Absolute, because wgcf runs inside this folder: a relative --config path (DATABASE_PATH is
        # often "data/...") would otherwise point at a folder inside itself that doesn't exist.
        self.state_dir = Path(state_dir).absolute()
        self.port = port
        self.proxy: str | None = None
        self.state = "not started"
        self.error: str | None = None
        self.colo: str | None = None
        self.restarts = 0
        self.up_since: float | None = None
        self._settled = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._proc: asyncio.subprocess.Process | None = None

    @staticmethod
    def tools() -> tuple[str, str] | None:
        wgcf, wireproxy = shutil.which("wgcf"), shutil.which("wireproxy")
        return (wgcf, wireproxy) if wgcf and wireproxy else None

    def start(self) -> None:
        if os.environ.get("YOUTUBE_WARP", "auto").strip().lower() in ("off", "false", "0", "no"):
            self.state = "off (YOUTUBE_WARP=off)"
            self._settled.set()
            return
        tools = self.tools()
        if tools is None:
            self.state = "not installed"
            self._settled.set()
            return
        self.state = "starting"
        self._task = asyncio.create_task(self._run(*tools), name="warp-tunnel")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        await self._kill()
        self.proxy = None

    async def wait_settled(self, timeout: float = WAIT_FOR_START_SECONDS) -> str | None:
        """The proxy URL, waiting a little while the tunnel is still starting."""
        if self.state == "starting":
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._settled.wait(), timeout)
        return self.proxy

    def status(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "exit": "IPv6" if self.proxy else None,
            "cloudflare_location": self.colo,
            "up_for_seconds": round(time.monotonic() - self.up_since) if self.up_since and self.proxy else None,
            "restarts": self.restarts,
            "error": self.error,
        }

    # ------------------------------------------------------------ internals

    async def _run(self, wgcf: str, wireproxy: str) -> None:
        failures = 0
        while True:
            try:
                config = await self._prepare(wgcf)
                self._proc = await asyncio.create_subprocess_exec(
                    wireproxy, "-c", str(config),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                await self._wait_until_working()
                self.state, self.error, self.up_since = "running", None, time.monotonic()
                self.proxy = f"http://127.0.0.1:{self.port}"
                failures = 0
                log.info("WARP tunnel up (IPv6 exit, Cloudflare %s); YouTube traffic goes through it", self.colo)
                self._settled.set()
                code = await self._proc.wait()
                log.warning("WARP tunnel stopped (exit code %s); restarting", code)
                self.state = "restarting"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.state, self.error = "failed", hide_secrets(f"{type(exc).__name__}: {exc}")
                log.warning("WARP tunnel could not start: %s", self.error)
            finally:
                self.proxy = None
                await self._kill()
            self._settled.set()  # let waiting requests go ahead directly
            delay = RESTART_DELAYS[min(failures, len(RESTART_DELAYS) - 1)]
            failures += 1
            self.restarts += 1
            await asyncio.sleep(delay)

    async def _prepare(self, wgcf: str) -> Path:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self.state_dir, 0o700)
        account = self.state_dir / "wgcf-account.toml"
        profile = self.state_dir / "wgcf-profile.conf"
        if not account.exists():
            # Creates an anonymous WARP device and accepts Cloudflare's terms for it (approved by the owner).
            await self._tool(wgcf, "register", "--accept-tos", "--config", str(account))
            log.info("Registered an anonymous WARP device")
        if not profile.exists():
            await self._tool(wgcf, "generate", "--config", str(account), "--profile", str(profile))
        tunnel = self.state_dir / "warp-ipv6.conf"
        tunnel.write_text(ipv6_only(profile.read_text(encoding="utf-8"), _endpoint_ipv4()), encoding="utf-8")
        config = self.state_dir / "wireproxy.conf"
        config.write_text(f"WGConfig = {tunnel}\n\n[http]\nBindAddress = 127.0.0.1:{self.port}\n", encoding="utf-8")
        for path in (account, profile, tunnel, config):
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
        return config

    async def _tool(self, *args: str, timeout: float = 60) -> None:
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=str(self.state_dir), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError(f"wgcf {args[1]} timed out") from None
        if proc.returncode != 0:
            raise RuntimeError(f"wgcf {args[1]} failed: {tool_error((out or b'').decode('utf-8', 'replace'))}")

    async def _wait_until_working(self) -> None:
        """Cloudflare's trace page, fetched through the proxy, must report WARP and an IPv6 exit."""
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        last = "no answer"
        proxy = f"http://127.0.0.1:{self.port}"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            while time.monotonic() < deadline:
                if self._proc is not None and self._proc.returncode is not None:
                    raise RuntimeError(f"wireproxy exited with code {self._proc.returncode}")
                try:
                    async with session.get(TRACE_URL, proxy=proxy) as resp:
                        trace = parse_trace(await resp.text())
                    if trace.get("warp") in ("on", "plus") and ":" in trace.get("ip", ""):
                        self.colo = trace.get("colo")
                        return
                    last = f"warp={trace.get('warp')}, IPv6 exit={':' in trace.get('ip', '')}"
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    last = type(exc).__name__
                await asyncio.sleep(1)
        raise RuntimeError(f"the tunnel did not start working ({last})")

    async def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                proc.kill()


TUNNEL: WarpTunnel | None = None


def start_tunnel(state_dir: Path) -> WarpTunnel:
    global TUNNEL
    if TUNNEL is None:
        TUNNEL = WarpTunnel(state_dir)
        TUNNEL.start()
    return TUNNEL


async def stop_tunnel() -> None:
    global TUNNEL
    if TUNNEL is not None:
        await TUNNEL.stop()
        TUNNEL = None


async def youtube_proxy() -> str | None:
    """The proxy YouTube requests should use (None: go direct)."""
    return await TUNNEL.wait_settled() if TUNNEL is not None else None


def tunnel_status() -> dict[str, Any]:
    return TUNNEL.status() if TUNNEL is not None else {"state": "not started"}
