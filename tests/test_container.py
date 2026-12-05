"""drop_privileges is POSIX-only, so the OS calls are faked to test the logic on any platform."""

import os
import sys
import types

from gamebot.container import drop_privileges


def test_does_nothing_outside_docker(tmp_path, monkeypatch):
    monkeypatch.delenv("GAMEBOT_RUN_AS", raising=False)
    assert drop_privileges(tmp_path / "data") is False
    assert not (tmp_path / "data").exists()


def test_does_nothing_when_not_root(tmp_path, monkeypatch):
    monkeypatch.setenv("GAMEBOT_RUN_AS", "bot")
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    assert drop_privileges(tmp_path / "data") is False


def test_chowns_data_then_drops_root_in_the_right_order(tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "sub").mkdir(parents=True)
    (data / "gamebot.sqlite3").write_text("x")
    (data / "sub" / "heartbeat").write_text("x")

    calls = []
    monkeypatch.setenv("HOME", "before")  # so monkeypatch restores HOME afterwards
    monkeypatch.setenv("GAMEBOT_RUN_AS", "bot")
    monkeypatch.setattr(os, "getuid", lambda: 0, raising=False)
    monkeypatch.setattr(os, "chown", lambda path, uid, gid: calls.append(("chown", os.path.relpath(path, data), uid, gid)), raising=False)
    monkeypatch.setattr(os, "setgroups", lambda groups: calls.append(("setgroups", groups)), raising=False)
    monkeypatch.setattr(os, "setgid", lambda gid: calls.append(("setgid", gid)), raising=False)
    monkeypatch.setattr(os, "setuid", lambda uid: calls.append(("setuid", uid)), raising=False)
    fake_pwd = types.SimpleNamespace(getpwnam=lambda name: types.SimpleNamespace(pw_uid=10001, pw_gid=10001, pw_dir="/home/bot"))
    monkeypatch.setitem(sys.modules, "pwd", fake_pwd)

    assert drop_privileges(data) is True
    chowned = {c[1] for c in calls if c[0] == "chown"}
    assert chowned == {".", "sub", "gamebot.sqlite3", os.path.join("sub", "heartbeat")}
    assert all(c[2:] == (10001, 10001) for c in calls if c[0] == "chown")
    # Root must be given up last: groups and gid first, uid at the very end.
    assert [c[0] for c in calls[-3:]] == ["setgroups", "setgid", "setuid"]
    assert os.environ["HOME"] == "/home/bot"


def test_the_bot_is_kept_on_two_cpu_cores(monkeypatch):
    """Spread over many cores, the 0.15 CPU allowance was claimed in 5 ms pieces and ran out at 4 to 6% use."""
    from gamebot import container

    chosen = []
    monkeypatch.setattr(container.os, "sched_getaffinity", lambda pid: set(range(16)), raising=False)
    monkeypatch.setattr(container.os, "sched_setaffinity", lambda pid, cpus: chosen.append(set(cpus)), raising=False)
    cores = container.keep_to_cores()
    assert len(cores) == 2 and chosen == [set(cores)] and set(cores) <= set(range(16))

    chosen.clear()
    monkeypatch.setattr(container.os, "sched_getaffinity", lambda pid: {0, 1}, raising=False)
    assert container.keep_to_cores() == [0, 1] and chosen == []  # already that few: left alone
    monkeypatch.delattr(container.os, "sched_setaffinity")
    assert container.keep_to_cores() is None  # Windows and macOS
