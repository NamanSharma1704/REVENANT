"""The WARP tunnel: single-family profile, private proxy, hidden keys, exit switching, stall repair, skipping when not installed."""

from pathlib import Path

from gamebot.music import warp

# Shaped like wgcf output; the keys are made up.
PROFILE = """[Interface]
PrivateKey = AAAAaaaaBBBBbbbbCCCCccccDDDDddddEEEEeeeeFFF=
Address = 172.16.0.2/32, 2606:4700:110:8000:1:2:3:4/128
DNS = 1.1.1.1, 1.0.0.1, 2606:4700:4700::1111, 2606:4700:4700::1001
MTU = 1280
[Peer]
PublicKey = ZZZZzzzzYYYYyyyyXXXXxxxxWWWWwwwwVVVVvvvvUUU=
AllowedIPs = 0.0.0.0/0, ::/0
Endpoint = engage.cloudflareclient.com:2408
"""


def test_profile_becomes_ipv6_only_and_keeps_its_keys():
    out = warp.ipv6_only(PROFILE, "162.159.192.1:2408")
    assert "Address = 2606:4700:110:8000:1:2:3:4/128\n" in out and "172.16.0.2" not in out
    assert "DNS = 2606:4700:4700::1111, 2606:4700:4700::1001\n" in out and "1.1.1.1" not in out
    assert "AllowedIPs = ::/0\n" in out and "0.0.0.0/0" not in out
    assert "Endpoint = 162.159.192.1:2408\n" in out  # the tunnel itself may run over IPv4
    assert "PrivateKey = AAAAaaaaBBBBbbbbCCCCccccDDDDddddEEEEeeeeFFF=" in out
    assert "PublicKey = ZZZZzzzzYYYYyyyyXXXXxxxxWWWWwwwwVVVVvvvvUUU=" in out


def test_tunnel_is_kept_alive_while_idle():
    """After 14 quiet hours the tunnel had stopped carrying traffic and the first song took 30.7 s."""
    out = warp.single_family(PROFILE, "ipv4")
    interface, peer = out.split("[Peer]", 1)
    assert "PersistentKeepalive = 25\n" in peer and "PersistentKeepalive" not in interface
    kept = warp.single_family(PROFILE.replace("[Peer]\n", "[Peer]\nPersistentKeepalive = 10\n"), "ipv4")
    assert kept.count("PersistentKeepalive") == 1 and "PersistentKeepalive = 10" in kept  # wgcf's own value wins


def test_profile_without_ipv6_is_rejected():
    import pytest

    with pytest.raises(ValueError, match="IPv6"):
        warp.ipv6_only(PROFILE.replace(", 2606:4700:110:8000:1:2:3:4/128", ""))


def test_errors_never_show_keys():
    text = warp.hide_secrets("wgcf register failed: key ZZZZzzzzYYYYyyyyXXXXxxxxWWWWwwwwVVVVvvvvUUU= rejected")
    assert "ZZZZ" not in text and "<hidden>" in text and "rejected" in text
    assert "1234abcd" not in warp.hide_secrets("token 1234abcd-12ab-34cd-56ef-1234567890ab expired")
    path = "open /app/data/warp/data/warp/wgcf-account.toml: no such file or directory"
    assert warp.hide_secrets(path) == path  # paths stay readable


def test_the_real_wgcf_error_line_is_reported():
    output = (
        "2026/12/01 10:00:00 Using config file: /data/warp/wgcf-account.toml\n"
        "2026/12/01 10:00:01 open /data/warp/data/warp/wgcf-account.toml: no such file or directory\n"
        "(1) attached stack trace\n"
        "  -- stack trace:\n"
        "  | github.com/ViRb3/wgcf/v2/cmd/register.registerAccount\n"
        "Error types: (1) *withstack.withStack (2) *fs.PathError (3) syscall.Errno\n"
    )
    assert warp.tool_error(output) == "open /data/warp/data/warp/wgcf-account.toml: no such file or directory"


def test_relative_folders_become_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert warp.WarpTunnel(Path("data/warp")).state_dir == tmp_path / "data" / "warp"


def test_trace_parsing():
    trace = warp.parse_trace("fl=1\nip=2a09:bac5::1\ncolo=SIN\nwarp=on\n")
    assert trace["warp"] == "on" and trace["colo"] == "SIN" and ":" in trace["ip"]


async def test_tunnel_is_skipped_without_the_tools(monkeypatch, tmp_path):
    monkeypatch.setattr(warp.shutil, "which", lambda name: None)
    tunnel = warp.WarpTunnel(tmp_path)
    tunnel.start()
    assert tunnel.state == "not installed" and await tunnel.wait_settled(0.1) is None


async def test_tunnel_can_be_turned_off(monkeypatch, tmp_path):
    monkeypatch.setenv("YOUTUBE_WARP", "off")
    tunnel = warp.WarpTunnel(tmp_path)
    tunnel.start()
    assert tunnel.state.startswith("off") and tunnel.proxy is None


async def test_no_tunnel_means_direct(monkeypatch):
    monkeypatch.setattr(warp, "TUNNEL", None)
    assert await warp.youtube_proxy() is None
    assert warp.tunnel_status() == {"state": "not started"}


async def test_settings_files_are_written_for_a_private_proxy(monkeypatch, tmp_path):
    tunnel = warp.WarpTunnel(tmp_path / "warp", port=25345)
    ran = []

    async def fake_tool(*args, timeout=60):
        ran.append(args[1])
        if args[1] == "register":
            Path(args[args.index("--config") + 1]).write_text("device = anonymous\n")
        else:
            Path(args[args.index("--profile") + 1]).write_text(PROFILE)

    monkeypatch.setattr(tunnel, "_tool", fake_tool)
    monkeypatch.setattr(warp, "_endpoint_ipv4", lambda: "162.159.192.1:2408")
    config = await tunnel._prepare("wgcf")
    assert ran == ["register", "generate"]
    text = config.read_text()
    assert "BindAddress = 127.0.0.1:25345" in text  # reachable only from inside the container
    tunnel_file = Path(text.split("WGConfig = ", 1)[1].splitlines()[0])
    assert "AllowedIPs = 0.0.0.0/0" in tunnel_file.read_text()  # IPv4 first by default

    ran.clear()
    await tunnel._prepare("wgcf")  # the device is reused while the files survive
    assert ran == []



def test_ipv4_profile():
    out = warp.single_family(PROFILE, "ipv4", "162.159.192.1:2408")
    assert "Address = 172.16.0.2/32\n" in out and "2606:4700:110" not in out
    assert "DNS = 1.1.1.1, 1.0.0.1\n" in out and "AllowedIPs = 0.0.0.0/0\n" in out


def test_exit_choice_skips_recently_refused_exits(tmp_path):
    tunnel = warp.WarpTunnel(tmp_path, family="ipv6")
    assert tunnel.other_family(now=1000.0) == "ipv4"
    tunnel.refused_at["ipv4"] = 1000.0
    assert tunnel.other_family(now=1000.0 + 60) is None  # refused a minute ago
    assert tunnel.other_family(now=1000.0 + warp.SKIP_REFUSED_EXIT_SECONDS + 1) == "ipv4"


def test_first_exit_can_be_chosen(monkeypatch, tmp_path):
    monkeypatch.delenv("WARP_EXIT", raising=False)
    assert warp.WarpTunnel(tmp_path).family == "ipv4"  # YouTube kept refusing IPv6 through Frankfurt
    monkeypatch.setenv("WARP_EXIT", "ipv6")
    assert warp.WarpTunnel(tmp_path).family == "ipv6"
    monkeypatch.setenv("WARP_EXIT", "nonsense")
    assert warp.WarpTunnel(tmp_path).family == "ipv4"


async def test_switching_restarts_the_tunnel_on_the_other_exit(monkeypatch, tmp_path):
    """The real run loop with fake tools: refuse IPv6, and the tunnel comes back up on IPv4."""
    import asyncio

    started = []

    class FakeProc:
        def __init__(self):
            self.returncode = None
            self._done = asyncio.Event()

        def terminate(self):
            self.returncode = 0
            self._done.set()

        def kill(self):
            self.terminate()

        async def wait(self):
            await self._done.wait()
            return self.returncode

    async def fake_exec(*args, **kwargs):
        return FakeProc()

    tunnel = warp.WarpTunnel(tmp_path, family="ipv6")

    async def fake_prepare(wgcf):
        started.append(tunnel.family)
        return tmp_path / "wireproxy.conf"

    async def fake_working():
        tunnel.colo = "SIN"

    monkeypatch.setattr(warp.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(tunnel, "_prepare", fake_prepare)
    monkeypatch.setattr(tunnel, "_wait_until_working", fake_working)
    tunnel.state = "starting"
    tunnel._task = asyncio.create_task(tunnel._run("wgcf", "wireproxy"))
    assert await tunnel.wait_settled(2) is not None and started == ["ipv6"]

    assert await tunnel.switch_family("ipv6", "test") is True
    assert started == ["ipv6", "ipv4"] and tunnel.family == "ipv4" and tunnel.proxy
    assert "IPv6" in tunnel.status()["youtube_refused"] and tunnel.status()["exit"] == "IPv4"
    assert await tunnel.switch_family("ipv4", "test") is False  # IPv6 was refused minutes ago
    await tunnel.stop()


async def test_switch_survives_a_failed_first_start(monkeypatch, tmp_path):
    """On Render the first start on a new exit can time out; the switch waits for the automatic retry."""
    import asyncio

    class FakeProc:
        def __init__(self):
            self.returncode = None
            self._done = asyncio.Event()

        def terminate(self):
            self.returncode = 0
            self._done.set()

        def kill(self):
            self.terminate()

        async def wait(self):
            await self._done.wait()
            return self.returncode

    async def fake_exec(*args, **kwargs):
        return FakeProc()

    tunnel = warp.WarpTunnel(tmp_path, family="ipv6")
    attempts = []

    async def fake_prepare(wgcf):
        return tmp_path / "wireproxy.conf"

    async def flaky_working():
        attempts.append(tunnel.family)
        if attempts.count("ipv4") == 1:
            raise RuntimeError("the tunnel did not start working (TimeoutError)")

    monkeypatch.setattr(warp, "RESTART_DELAYS", (0.01,))
    monkeypatch.setattr(warp.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(tunnel, "_prepare", fake_prepare)
    monkeypatch.setattr(tunnel, "_wait_until_working", flaky_working)
    tunnel._task = asyncio.create_task(tunnel._run("wgcf", "wireproxy"))
    assert await tunnel.wait_settled(2) is not None

    assert await tunnel.switch_family("ipv6", "test") is True
    assert attempts == ["ipv6", "ipv4", "ipv4"] and tunnel.status()["exit"] == "IPv4"
    await tunnel.stop()


async def test_requests_wait_for_a_restarting_tunnel(monkeypatch, tmp_path):
    import asyncio

    tunnel = warp.WarpTunnel(tmp_path)
    tunnel._task = asyncio.create_task(asyncio.sleep(10))  # the run loop, still busy (re)starting

    async def come_up():
        await asyncio.sleep(0.05)
        tunnel.proxy = "http://127.0.0.1:25345"
        tunnel._running.set()

    asyncio.create_task(come_up())
    assert await tunnel.wait_settled(2) == "http://127.0.0.1:25345"
    tunnel._task.cancel()


# ------------------------------------------------------------------ stalled requests

def _fake_tunnel(monkeypatch, tmp_path, carries_traffic):
    """A tunnel on the real run loop with fake tools. Returns it and the exits it was started on."""
    import asyncio

    class FakeProc:
        def __init__(self):
            self.returncode = None
            self._done = asyncio.Event()

        def terminate(self):
            self.returncode = 0
            self._done.set()

        def kill(self):
            self.terminate()

        async def wait(self):
            await self._done.wait()
            return self.returncode

    async def fake_exec(*args, **kwargs):
        return FakeProc()

    tunnel = warp.WarpTunnel(tmp_path, family="ipv6")
    started = []

    async def fake_prepare(wgcf):
        started.append(tunnel.family)
        return tmp_path / "wireproxy.conf"

    async def fake_working():
        tunnel.colo = "FRA"

    async def fake_trace():
        return carries_traffic()

    monkeypatch.setattr(warp.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(tunnel, "_prepare", fake_prepare)
    monkeypatch.setattr(tunnel, "_wait_until_working", fake_working)
    monkeypatch.setattr(tunnel, "_carries_traffic", fake_trace)
    tunnel._task = asyncio.create_task(tunnel._run("wgcf", "wireproxy"))
    return tunnel, started


async def test_a_stall_check_leaves_a_working_tunnel_alone(monkeypatch, tmp_path):
    tunnel, started = _fake_tunnel(monkeypatch, tmp_path, lambda: True)
    assert await tunnel.wait_settled(2) is not None
    assert await tunnel.recheck("search stalled") is True
    assert await tunnel.recheck("search stalled") is True  # within a minute: no second check
    assert started == ["ipv6"] and tunnel.rechecks == 1 and tunnel.repairs == 0
    await tunnel.stop()


async def test_a_tunnel_that_stopped_carrying_traffic_is_restarted_on_the_same_exit(monkeypatch, tmp_path):
    tunnel, started = _fake_tunnel(monkeypatch, tmp_path, lambda: False)
    assert await tunnel.wait_settled(2) is not None
    assert await tunnel.recheck("visionos stalled") is True  # restarted, and up again
    assert started == ["ipv6", "ipv6"] and tunnel.proxy and tunnel.family == "ipv6"
    assert tunnel.status()["stall_repairs"] == 1 and tunnel.status()["stall_checks"] == 1
    await tunnel.stop()


async def test_without_a_tunnel_a_stall_check_does_nothing(monkeypatch):
    monkeypatch.setattr(warp, "TUNNEL", None)
    assert await warp.recheck_tunnel("search stalled") is False


async def test_tunnel_tools_run_go_on_one_thread(monkeypatch, tmp_path):
    """Go's garbage collector bursting across cores used up the CPU allowance at once and stalled the audio."""
    import asyncio

    envs = []

    class FakeProc:
        returncode = None

        def __init__(self):
            self._done = asyncio.Event()

        def terminate(self):
            self.returncode = 0
            self._done.set()

        def kill(self):
            self.terminate()

        async def wait(self):
            await self._done.wait()
            return self.returncode

    async def fake_exec(*args, **kwargs):
        envs.append(kwargs.get("env") or {})
        return FakeProc()

    tunnel = warp.WarpTunnel(tmp_path)

    async def fake_prepare(wgcf):
        return tmp_path / "wireproxy.conf"

    async def fake_working():
        return None

    monkeypatch.setattr(warp.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(tunnel, "_prepare", fake_prepare)
    monkeypatch.setattr(tunnel, "_wait_until_working", fake_working)
    tunnel._task = asyncio.create_task(tunnel._run("wgcf", "wireproxy"))
    assert await tunnel.wait_settled(2) is not None
    await tunnel.stop()
    assert envs and envs[0].get("GOMAXPROCS") == "1" and "PATH" in envs[0]  # the rest of the environment kept
