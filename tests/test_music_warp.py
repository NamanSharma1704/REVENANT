"""The WARP tunnel's settings: IPv6-only profile, private proxy, hidden keys, and skipping when not installed."""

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
    assert "AllowedIPs = ::/0" in tunnel_file.read_text()

    ran.clear()
    await tunnel._prepare("wgcf")  # the device is reused while the files survive
    assert ran == []
