"""yt-dlp in its own process, so the bot can ration its CPU while music plays.

Run as `python -m gamebot.music.extract_worker` by worker.py. On a tiny cloud
CPU (Render's free plan gives 0.15 of a core), preparing the next song inside
the bot used the whole allowance for about 17 seconds, and the host then froze
the bot, audio included, many times a second. In a separate process the
work can be paused and resumed in small slices instead (see worker.py).

Protocol, one JSON object per line:
  in:  {"id": 1, "url": "...", "opts": {...yt-dlp options...}}   or   {"id": 1, "ping": true}
  out: {"id": 1, "ok": true, "info": {...}}  or  {"id": 1, "ok": false, "error": "..."}
"""

from __future__ import annotations

import base64
import json
import os
import sys
from typing import Any

# Only what the bot reads from an extraction; formats lists and captions are large.
DROP_KEYS = ("formats", "automatic_captions", "subtitles", "heatmap", "chapters", "requested_downloads",
             "_format_sort_fields", "requested_subtitles", "description")


def slim(info: Any) -> Any:
    if isinstance(info, list):
        return [slim(item) for item in info]
    if not isinstance(info, dict):
        return info
    out = {k: v for k, v in info.items() if k not in DROP_KEYS}
    if isinstance(out.get("thumbnails"), list):
        out["thumbnails"] = out["thumbnails"][-3:]
    if isinstance(out.get("requested_formats"), list):
        out["requested_formats"] = [{k: f.get(k) for k in ("url", "acodec", "ext")} for f in out["requested_formats"]]
    if isinstance(out.get("entries"), list):
        out["entries"] = slim(out["entries"])
    return out


def main() -> None:
    protocol = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8")
    sys.stdout = sys.stderr  # anything yt-dlp prints must not mix with the replies

    import yt_dlp  # imported here, once, so every later request is cheap

    for line in sys.stdin:
        if not line.strip():
            continue
        request = json.loads(line)
        reply: dict[str, Any] = {"id": request.get("id")}
        if request.get("ping"):
            reply["ok"] = True
        elif "card" in request:  # draw a Now Playing banner (Pillow), returned as base64 JPEG
            try:
                from gamebot.music.card import fetch_and_render

                job = request["card"]
                jpeg = fetch_and_render(job.get("artwork"), job.get("collection"), job["text"])
                reply.update(ok=True, jpeg=base64.b64encode(jpeg).decode("ascii"))
            except Exception as exc:
                reply.update(ok=False, error=str(exc), type=type(exc).__name__)
        else:
            try:
                with yt_dlp.YoutubeDL(request["opts"]) as ydl:
                    info = ydl.extract_info(request["url"], download=False)
                    reply.update(ok=True, info=slim(ydl.sanitize_info(info) if info else {}))
            except Exception as exc:  # reported back; the bot turns it into SourceError/BotCheckError
                reply.update(ok=False, error=str(exc), type=type(exc).__name__)
        protocol.write(json.dumps(reply) + "\n")
        protocol.flush()


if __name__ == "__main__":
    main()
