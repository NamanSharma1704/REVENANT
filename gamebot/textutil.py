"""Small text helpers shared by integrations and services."""

from __future__ import annotations

import html
import re
import unicodedata


def clean_text(text: str) -> str:
    """Unescape HTML entities and collapse whitespace."""
    text = html.unescape(text).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def normalize_title(title: str) -> str:
    """Comparable form of a game title, used for de-duplication and matching."""
    text = unicodedata.normalize("NFKD", clean_text(title)).encode("ascii", "ignore").decode()
    text = re.sub(r"\((game preview|early access)\)", " ", text, flags=re.I)
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text.lower())
    return text.strip()


def truncate(text: str | None, limit: int) -> str:
    if not text:
        return ""
    return text if len(text) <= limit else text[: max(0, limit - 1)].rstrip() + "…"
