"""Shared async HTTP client with retries, exponential backoff and per-host throttling.

Every integration goes through this client so retry and rate limit behaviour
is identical everywhere and testable in one place.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import aiohttp

log = logging.getLogger(__name__)

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


class SourceError(Exception):
    """An upstream source could not provide a usable response."""


class HttpStatusError(SourceError):
    def __init__(self, status: int, url: str, body: str = "") -> None:
        self.status = status
        self.url = url
        self.body = body
        super().__init__(f"HTTP {status} from {url}: {body[:200]}")


class SourceUnavailable(SourceError):
    """All retries were exhausted (network failure, timeouts or 5xx/429)."""


class _RetryableResponse(Exception):
    def __init__(self, status: int, retry_after: float | None) -> None:
        self.status = status
        self.retry_after = retry_after


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
        return max(0.0, when.timestamp() - time.time())
    except (TypeError, ValueError):
        return None


class HttpClient:
    """Thin wrapper around one ``aiohttp.ClientSession``.

    * Retries network errors, timeouts, 429 and 5xx with exponential backoff
      plus jitter, honouring ``Retry-After`` when the server sends it.
    * Enforces a minimum interval between requests to the same host so the
      bot stays well inside each API's rate limit.
    * Never logs query strings or headers, so API keys cannot leak into logs.
    """

    def __init__(
        self,
        user_agent: str,
        *,
        timeout: float = 25.0,
        max_retries: int = 4,
        base_delay: float = 1.5,
        max_delay: float = 60.0,
        host_min_interval: dict[str, float] | None = None,
        default_min_interval: float = 1.0,
    ) -> None:
        self._user_agent = user_agent
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self.max_retries = max_retries
        self.base_delay = base_delay
        self.max_delay = max_delay
        self._host_min_interval = host_min_interval or {}
        self._default_min_interval = default_min_interval
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._host_last: dict[str, float] = {}
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> HttpClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=self._timeout,
                headers={"User-Agent": self._user_agent, "Accept-Encoding": "gzip, deflate"},
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _throttle(self, host: str) -> None:
        interval = self._host_min_interval.get(host, self._default_min_interval)
        if interval <= 0:
            return
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            wait = self._host_last.get(host, 0.0) + interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._host_last[host] = time.monotonic()

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(self.max_delay, retry_after) + random.uniform(0, 0.5)
        return min(self.max_delay, self.base_delay * (2**attempt)) + random.uniform(0, self.base_delay)

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        expect: str = "json",
    ) -> Any:
        host = urlsplit(url).netloc
        safe_url = url.split("?", 1)[0]  # never log query strings (may contain keys)
        last_error: Exception | None = None

        for attempt in range(self.max_retries + 1):
            await self._throttle(host)
            try:
                async with self._get_session().request(
                    method, url, params=params, json=json, headers=headers
                ) as resp:
                    if resp.status in RETRYABLE_STATUS:
                        raise _RetryableResponse(resp.status, _parse_retry_after(resp.headers.get("Retry-After")))
                    if resp.status >= 400:
                        body = await resp.text(errors="replace")
                        raise HttpStatusError(resp.status, safe_url, body)
                    if expect == "text":
                        return await resp.text(errors="replace")
                    if expect == "bytes":
                        return await resp.read()
                    return await resp.json(content_type=None)
            except HttpStatusError:
                raise  # 4xx other than 408/425/429: retrying will not help
            except _RetryableResponse as exc:
                last_error = exc
                delay = self._backoff(attempt, exc.retry_after)
                reason = f"HTTP {exc.status}"
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                # ValueError covers malformed JSON bodies from flaky proxies.
                last_error = exc
                delay = self._backoff(attempt, None)
                reason = type(exc).__name__

            if attempt >= self.max_retries:
                break
            log.warning(
                "%s %s failed (%s), retry %d/%d in %.1fs",
                method, safe_url, reason, attempt + 1, self.max_retries, delay,
            )
            await asyncio.sleep(delay)

        raise SourceUnavailable(f"{method} {safe_url} failed after {self.max_retries + 1} attempts: {last_error!r}")

    async def final_url(self, url: str) -> str:
        """Follow redirects (short links such as spotify.link) and return where they end up."""
        host = urlsplit(url).netloc
        await self._throttle(host)
        try:
            async with self._get_session().get(url, allow_redirects=True) as resp:
                return str(resp.url)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise SourceUnavailable(f"Could not open {url.split('?', 1)[0]}: {exc!r}") from exc

    async def get_json(self, url: str, **kwargs: Any) -> Any:
        return await self.request("GET", url, expect="json", **kwargs)

    async def post_json(self, url: str, **kwargs: Any) -> Any:
        return await self.request("POST", url, expect="json", **kwargs)

    async def get_text(self, url: str, **kwargs: Any) -> str:
        return await self.request("GET", url, expect="text", **kwargs)
