"""Container start-up helper: fix data directory ownership, then drop root.

Mounted volumes (a Docker Compose bind mount, a Render persistent disk) are
often owned by root, and a process that starts as an unprivileged user cannot
create the SQLite database on them. So the image starts as root, and when
GAMEBOT_RUN_AS names a user, this hands the data directory to that user and
permanently switches to it before any bot code runs.

Outside Docker (GAMEBOT_RUN_AS unset, not root, or Windows) it does nothing.
"""

from __future__ import annotations

import logging
import os
import random
from pathlib import Path

log = logging.getLogger(__name__)


# How many CPU cores the bot and everything it starts may use (see keep_to_cores).
CPU_CORES = 2


def keep_to_cores(count: int = CPU_CORES) -> list[int] | None:
    """Keep this process, its threads and every process it starts on `count` CPU cores (Linux).

    Under a CPU quota (Render's free plan: 15 ms per 100 ms) the kernel hands the allowance to each core
    in 5 ms slices, so three cores can claim all of it in a moment while each does much less work. Spread
    over many cores, the bot's processes (the bot, FFmpeg, wireproxy, the yt-dlp helper and its JavaScript
    runtime) ran out of allowance at 4 to 6% average use, about 330 times per song on 5 Dec, and each time
    every thread, the audio one included, waited for the next 100 ms period: a stutter. On two cores at
    most 10 ms can be claimed at once, so the allowance only runs out when it is really used.

    Must run before any thread starts: threads and child processes inherit the setting. Returns the cores
    used, or None where the system can't be told.
    """
    if not hasattr(os, "sched_setaffinity"):
        return None
    try:
        allowed = sorted(os.sched_getaffinity(0))
        if len(allowed) <= count:
            return allowed
        chosen = sorted(random.sample(allowed, count))  # not always the same cores as every other container
        os.sched_setaffinity(0, chosen)
    except (OSError, ValueError):
        return None
    return chosen


def drop_privileges(data_dir: Path) -> bool:
    """Returns True if privileges were dropped."""
    user = os.environ.get("GAMEBOT_RUN_AS")
    if not user or not hasattr(os, "getuid") or os.getuid() != 0:
        return False

    import pwd  # POSIX only, hence the late import

    entry = pwd.getpwnam(user)
    data_dir.mkdir(parents=True, exist_ok=True)
    os.chown(data_dir, entry.pw_uid, entry.pw_gid)
    for root, dirs, files in os.walk(data_dir):
        for name in dirs + files:
            os.chown(os.path.join(root, name), entry.pw_uid, entry.pw_gid)

    # Order matters: groups and gid must change while we are still root.
    os.setgroups([])
    os.setgid(entry.pw_gid)
    os.setuid(entry.pw_uid)
    os.environ["HOME"] = entry.pw_dir
    return True
