"""Retry, backoff and error classification against a local aiohttp test server."""

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from gamebot.http import HttpClient, HttpStatusError, SourceUnavailable


@pytest.fixture
async def server():
    state = {"calls": 0, "user_agents": []}

    async def flaky(request):
        state["calls"] += 1
        state["user_agents"].append(request.headers.get("User-Agent"))
        if state["calls"] == 1:
            return web.Response(status=429, headers={"Retry-After": "0"})
        if state["calls"] == 2:
            return web.Response(status=503)
        return web.json_response({"ok": True})

    async def always_500(request):
        state["calls"] += 1
        return web.Response(status=500)

    async def not_found(request):
        state["calls"] += 1
        return web.Response(status=404, text="nope")

    app = web.Application()
    app.router.add_get("/flaky", flaky)
    app.router.add_get("/down", always_500)
    app.router.add_get("/missing", not_found)
    srv = TestServer(app)
    await srv.start_server()
    yield srv, state
    await srv.close()


def _client(**kwargs):
    return HttpClient("TestAgent/1.0", base_delay=0.01, max_delay=0.05, default_min_interval=0, **kwargs)


async def test_retries_429_and_5xx_then_succeeds(server):
    srv, state = server
    async with _client(max_retries=3) as http:
        assert await http.get_json(str(srv.make_url("/flaky"))) == {"ok": True}
    assert state["calls"] == 3
    assert set(state["user_agents"]) == {"TestAgent/1.0"}


async def test_gives_up_after_max_retries(server):
    srv, state = server
    async with _client(max_retries=2) as http:
        with pytest.raises(SourceUnavailable):
            await http.get_json(str(srv.make_url("/down")))
    assert state["calls"] == 3


async def test_client_errors_are_not_retried(server):
    srv, state = server
    async with _client(max_retries=3) as http:
        with pytest.raises(HttpStatusError) as info:
            await http.get_json(str(srv.make_url("/missing")))
    assert info.value.status == 404
    assert state["calls"] == 1


async def test_error_messages_do_not_leak_query_strings(server):
    srv, _ = server
    async with _client(max_retries=0) as http:
        with pytest.raises(SourceUnavailable) as info:
            await http.get_json(str(srv.make_url("/down")) + "?key=SECRET")
    assert "SECRET" not in str(info.value)
