"""Cloudflare WARP tunnel for the bot's YouTube traffic only.

YouTube answers a hosting provider's data-center address with "confirm you're
not a bot". Cloudflare WARP exits are shared with many ordinary users, and
YouTube accepts some of them: on 30 Nov 2026 it accepted WARP's IPv6 exit and
refused its IPv4 exit through Cloudflare's Manchester location, while through
Singapore it refused the IPv6 exit. Through Frankfurt, where the bot now runs,
it refused IPv6 on 2 Dec and at the first request after the restarts on 4 and
5 Dec, and accepted IPv4 every time. Which exit works depends on the location, so the tunnel carries one
address family at a time (IPv4 first, or WARP_EXIT=ipv6) and switches to the
other when YouTube refuses the current one. A refused exit is skipped for 30
minutes. Starting on a refused exit is costly: the first song after a restart
waited about two minutes on 5 Dec while the tunnel moved to the other exit.

When the wgcf and wireproxy tools are installed (the Docker image has them),
the bot:

1. registers an anonymous WARP device once with wgcf (no email or login),
2. writes a single-family WireGuard profile, so lookups and audio always leave
   from the same address (YouTube binds each audio link to the address that
   asked for it),
3. runs wireproxy as a private HTTP proxy on 127.0.0.1 and restarts it if it
   stops, or if a stalled YouTube request shows that traffic no longer gets
   through it (see WarpTunnel.recheck).

Only yt-dlp's YouTube requests and FFmpeg's YouTube audio use the proxy (see
ytdl.py and audio.py). Discord, the game feeds and Spotify/Apple lookups stay
direct. Device keys are never logged or shown. YOUTUBE_WARP=off turns the
tunnel off; without the tools (local development) it is simply skipped.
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
START_TIMEOUT_SECONDS = 45  # the first start on a small cloud CPU can take a while
RESTART_DELAYS = (5, 15, 60, 300)
# wgcf and wireproxy are Go programs. One OS thread for their Go code keeps the garbage collector from
# bursting across all cores, which uses up the 0.15 CPU allowance at once and stalls the audio.
GO_ENV = {"GOMAXPROCS": "1"}
# How long a YouTube request waits for the tunnel while it is (re)starting. On Render a first start
# often times out and the automatic retry 5 seconds later works, so this covers one retry.
WAIT_FOR_START_SECONDS = START_TIMEOUT_SECONDS * 2 + 15
FAMILIES = ("ipv6", "ipv4")
DEFAULT_FAMILY = "ipv4"  # the exit tried first (see the module docstring); WARP_EXIT overrides it
LABELS = {"ipv6": "IPv6", "ipv4": "IPv4"}
# After YouTube refuses an exit, don't switch back to it for this long.
SKIP_REFUSED_EXIT_SECONDS = 30 * 60
# WireGuard sends nothing while idle, and behind the host's NAT an idle tunnel can stop carrying traffic: after
# 14 quiet hours on 5 Dec the first song's lookup stalled, the tunnel had to be found dead and restarted, and
# the song took 30.7 s to start. A keepalive every 25 s (WireGuard's usual value behind NAT) keeps it open.
KEEPALIVE_SECONDS = 25
# When a YouTube request stalls, the tunnel is checked (Cloudflare's trace page through it) at most this
# often, and restarted only if the check fails: wireproxy can keep running after traffic stops getting through.
RECHECK_INTERVAL_SECONDS = 60
RECHECK_TIMEOUT_SECONDS = 8

_LONG_TOKEN = re.compile(r"[A-Za-z0-9+/=_-]{28,}")
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")


def _looks_like_key(text: str) -> bool:
    # Keys are base64 (mixed case, "+", "="); file paths in error messages are lowercase and stay readable.
    return ("+" in text or "=" in text) or (any(c.isupper() for c in text) and any(c.islower() for c in text))


def hide_secrets(text: str) -> str:
    """Error text without anything that looks like a key, token or device id."""
    text = _UUID.sub("<hidden>", text)
    return _LONG_TOKEN.sub(lambda m: "<hidden>" if _looks_like_key(m.group()) else m.group(), text)[:300]


def single_family(profile: str, family: str, endpoint: str | None = None) -> str:
    """Rewrite a wgcf WireGuard profile so only one address family ("ipv6" or "ipv4") uses the tunnel.

    The tunnel itself may run over IPv4 (`endpoint`, an "ip:port" to use instead
    of the host name, since many servers have no IPv6 of their own).
    """
    v6 = family == "ipv6"

    def keep(address: str) -> bool:
        return (":" in address) == v6

    lines = []
    has_address = False
    peer_at: int | None = None
    has_keepalive = False
    for line in profile.splitlines():
        key, sep, value = line.partition("=")
        name = key.strip().lower()
        if line.strip().lower() == "[peer]":
            peer_at = len(lines)
        if sep and name == "persistentkeepalive":
            has_keepalive = True
        if sep and name == "address":
            kept = [a.strip() for a in value.split(",") if keep(a.strip())]
            has_address = has_address or bool(kept)
            line = "Address = " + ", ".join(kept)
        elif sep and name == "dns":
            kept = [a.strip() for a in value.split(",") if keep(a.strip())]
            line = "DNS = " + ", ".join(kept or (["2606:4700:4700::1111"] if v6 else ["1.1.1.1"]))
        elif sep and name == "allowedips":
            line = "AllowedIPs = " + ("::/0" if v6 else "0.0.0.0/0")
        elif sep and name == "endpoint" and endpoint:
            line = f"Endpoint = {endpoint}"
        lines.append(line)
    if not has_address:
        raise ValueError(f"the WARP profile has no {LABELS[family]} address")
    if peer_at is not None and not has_keepalive:
        lines.insert(peer_at + 1, f"PersistentKeepalive = {KEEPALIVE_SECONDS}")
    return "\n".join(lines) + "\n"


def ipv6_only(profile: str, endpoint: str | None = None) -> str:
    return single_family(profile, "ipv6", endpoint)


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

    def __init__(self, state_dir: Path, port: int = PROXY_PORT, family: str | None = None) -> None:
        # Absolute, because wgcf runs inside this folder: a relative --config path (DATABASE_PATH is
        # often "data/...") would otherwise point at a folder inside itself that doesn't exist.
        self.state_dir = Path(state_dir).absolute()
        self.port = port
        first = (family or os.environ.get("WARP_EXIT", DEFAULT_FAMILY)).strip().lower()
        self.family = first if first in FAMILIES else DEFAULT_FAMILY
        self.refused_at: dict[str, float] = {}  # family -> time.monotonic() YouTube refused it
        self.proxy: str | None = None
        self.state = "not started"
        self.error: str | None = None
        self.colo: str | None = None
        self.restarts = 0
        self.switches = 0
        self.rechecks = 0  # stalled YouTube requests that made us check the tunnel
        self.repairs = 0  # checks that found it dead, so it was restarted
        self._last_recheck: float | None = None
        self.up_since: float | None = None
        self._running = asyncio.Event()  # set while the proxy works
        self._switch_lock = asyncio.Lock()
        self._restart_requested = False
        self._task: asyncio.Task | None = None
        self._proc: asyncio.subprocess.Process | None = None

    @property
    def pid(self) -> int | None:
        """wireproxy's process id while it runs (for its memory in /healthz)."""
        proc = self._proc
        return proc.pid if proc is not None and proc.returncode is None else None

    @staticmethod
    def tools() -> tuple[str, str] | None:
        wgcf, wireproxy = shutil.which("wgcf"), shutil.which("wireproxy")
        return (wgcf, wireproxy) if wgcf and wireproxy else None

    def start(self) -> None:
        if os.environ.get("YOUTUBE_WARP", "auto").strip().lower() in ("off", "false", "0", "no"):
            self.state = "off (YOUTUBE_WARP=off)"
            return
        tools = self.tools()
        if tools is None:
            self.state = "not installed"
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
        """The proxy URL. While the tunnel is (re)starting, wait for it: going direct is refused anyway."""
        if self._task is not None and not self._task.done() and self.proxy is None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._running.wait(), timeout)
        return self.proxy

    def other_family(self, now: float | None = None) -> str | None:
        """The exit to try after the current one, unless YouTube refused it recently."""
        now = time.monotonic() if now is None else now
        for family in FAMILIES:
            refused = self.refused_at.get(family)
            if family != self.family and (refused is None or now - refused > SKIP_REFUSED_EXIT_SECONDS):
                return family
        return None

    async def switch_family(self, from_family: str, reason: str) -> bool:
        """YouTube refused `from_family`: move the tunnel to the other exit. True if it now runs there."""
        async with self._switch_lock:
            if self.family != from_family:
                return await self.wait_settled() is not None  # someone already switched
            self.refused_at[from_family] = time.monotonic()
            target = self.other_family()
            if target is None or self._task is None:
                return False
            log.warning("YouTube refused WARP's %s exit (%s); switching to %s", LABELS[from_family], reason, LABELS[target])
            self.family = target
            self.switches += 1
            self._restart_requested = True
            self.state, self.proxy = "starting", None
            self._running.clear()
            if self._proc is not None and self._proc.returncode is None:
                self._proc.terminate()
        return await self.wait_settled() is not None

    async def recheck(self, reason: str) -> bool:
        """A YouTube request through the tunnel stalled. True if the tunnel carries traffic, now or after a restart.

        Cloudflare's trace page, fetched through the proxy, tells a dead tunnel from a slow YouTube. Only a
        dead tunnel is restarted (on the same exit). Checked at most once a minute; requests that stall at
        the same time share one check.
        """
        if self._task is None or self._task.done():
            return False
        async with self._switch_lock:
            if self.proxy is not None:  # (when None, it is already restarting: just wait for it below)
                now = time.monotonic()
                if self._last_recheck is not None and now - self._last_recheck < RECHECK_INTERVAL_SECONDS:
                    return True
                self._last_recheck = now
                self.rechecks += 1
                if await self._carries_traffic():
                    return True
                log.warning("WARP tunnel stopped carrying traffic (%s); restarting it", reason)
                self.repairs += 1
                self._restart_requested = True
                self.state, self.proxy = "restarting", None
                self._running.clear()
                if self._proc is not None and self._proc.returncode is None:
                    self._proc.terminate()
        return await self.wait_settled() is not None

    async def _carries_traffic(self) -> bool:
        proxy = self.proxy
        if proxy is None:
            return False
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=RECHECK_TIMEOUT_SECONDS)) as session:
                async with session.get(TRACE_URL, proxy=proxy) as resp:
                    trace = parse_trace(await resp.text())
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return False
        return trace.get("warp") in ("on", "plus")

    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        return {
            "state": self.state,
            "exit": LABELS[self.family] if self.proxy else None,
            "cloudflare_location": self.colo,
            "up_for_seconds": round(now - self.up_since) if self.up_since and self.proxy else None,
            "youtube_refused": {
                LABELS[f]: f"{round((now - t) / 60)} min ago" for f, t in self.refused_at.items()
            },
            "switches": self.switches,
            "restarts": self.restarts,
            "stall_checks": self.rechecks,
            "stall_repairs": self.repairs,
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
                    env={**os.environ, **GO_ENV},
                )
                await self._wait_until_working()
                self.state, self.error, self.up_since = "running", None, time.monotonic()
                self.proxy = f"http://127.0.0.1:{self.port}"
                failures = 0
                log.info("WARP tunnel up (%s exit, Cloudflare %s); YouTube traffic goes through it",
                         LABELS[self.family], self.colo)
                self._running.set()
                code = await self._proc.wait()
                if self._restart_requested:
                    self._restart_requested = False
                    continue  # switching exits: start again at once on the new family
                log.warning("WARP tunnel stopped (exit code %s); restarting", code)
                self.state = "restarting"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._restart_requested = False
                self.state, self.error = "failed", hide_secrets(f"{type(exc).__name__}: {exc}")
                log.warning("WARP tunnel could not start: %s", self.error)
            finally:
                self.proxy = None
                self._running.clear()
                await self._kill()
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
        tunnel = self.state_dir / f"warp-{self.family}.conf"
        tunnel.write_text(single_family(profile.read_text(encoding="utf-8"), self.family, _endpoint_ipv4()), encoding="utf-8")
        config = self.state_dir / "wireproxy.conf"
        config.write_text(f"WGConfig = {tunnel}\n\n[http]\nBindAddress = 127.0.0.1:{self.port}\n", encoding="utf-8")
        for path in (account, profile, tunnel, config):
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
        return config

    async def _tool(self, *args: str, timeout: float = 60) -> None:
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=str(self.state_dir), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, **GO_ENV},
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError(f"wgcf {args[1]} timed out") from None
        if proc.returncode != 0:
            raise RuntimeError(f"wgcf {args[1]} failed: {tool_error((out or b'').decode('utf-8', 'replace'))}")

    async def _wait_until_working(self) -> None:
        """Cloudflare's trace page, fetched through the proxy, must report WARP and an exit of the chosen family."""
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        last = "no answer"
        proxy = f"http://127.0.0.1:{self.port}"
        want_v6 = self.family == "ipv6"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            while time.monotonic() < deadline:
                if self._proc is not None and self._proc.returncode is not None:
                    raise RuntimeError(f"wireproxy exited with code {self._proc.returncode}")
                try:
                    async with session.get(TRACE_URL, proxy=proxy) as resp:
                        trace = parse_trace(await resp.text())
                    exit_ip = trace.get("ip", "")
                    if trace.get("warp") in ("on", "plus") and exit_ip and (":" in exit_ip) == want_v6:
                        self.colo = trace.get("colo")
                        return
                    last = f"warp={trace.get('warp')}, exit family {'IPv6' if ':' in exit_ip else 'IPv4'}"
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


def tunnel_expected() -> bool:
    """Whether YouTube traffic should go through the tunnel (it is installed, on and being run).

    When it is, a request that finds no proxy must not go direct: YouTube refuses the server's own
    address, and that refusal would pause YouTube for minutes after the tunnel is back.
    """
    return TUNNEL is not None and TUNNEL._task is not None and not TUNNEL._task.done()


def current_exit() -> str | None:
    """The exit family YouTube requests are using right now (None when going direct)."""
    return TUNNEL.family if TUNNEL is not None and TUNNEL.proxy else None


async def switch_exit(from_family: str | None, reason: str) -> bool:
    """YouTube refused requests made through `from_family`: try the other exit. True if worth retrying."""
    if TUNNEL is None or from_family is None:
        return False
    return await TUNNEL.switch_family(from_family, reason)


async def recheck_tunnel(reason: str) -> bool:
    """A YouTube request stalled: see WarpTunnel.recheck. False when there is no tunnel (requests go direct)."""
    return await TUNNEL.recheck(reason) if TUNNEL is not None else False


def tunnel_pid() -> int | None:
    return TUNNEL.pid if TUNNEL is not None else None


def tunnel_status() -> dict[str, Any]:
    return TUNNEL.status() if TUNNEL is not None else {"state": "not started"}
