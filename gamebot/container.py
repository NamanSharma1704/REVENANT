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
from pathlib import Path

log = logging.getLogger(__name__)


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
