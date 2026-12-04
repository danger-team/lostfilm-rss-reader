"""Helpers for identifying TV shows from LostFilm episode titles."""

import hashlib
import re
from typing import Dict, Optional, Tuple

# Preferred order when picking a single quality to auto-download.
DEFAULT_QUALITY_PREFERENCE = ("1080p", "720p", "SD", "MP4")


def normalize_name(name: str) -> str:
    """Normalize show name for matching."""
    return re.sub(r"[\W_]+", "", name).lower().strip()


def extract_series_names(title: str) -> Tuple[Optional[str], Optional[str]]:
    """
    Extract Russian and English show names from an episode title.
    Example: "Я тебя отыщу (I Will Find You). Эпизод четвёртый (S01E04)"
             -> ("Я тебя отыщу", "I Will Find You")
    """
    match = re.match(r"^(.*?)\s*\(([^)]+)\)", title)
    if match:
        russian_name = match.group(1).strip()
        english_name = match.group(2).strip()
        return russian_name, english_name
    return None, None


def make_show_id(name_ru: Optional[str], name_en: Optional[str]) -> Optional[str]:
    """
    Build a short, stable identifier for a show.

    The ID is derived from the normalized English name (falling back to the
    Russian one) so it stays the same across restarts and fits comfortably in
    Telegram's 64-byte ``callback_data`` limit.
    """
    key = normalize_name(name_en or "") or normalize_name(name_ru or "")
    if not key:
        return None
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def show_from_title(title: str) -> Optional[Tuple[str, str, str]]:
    """
    Identify the show an episode belongs to.

    Returns:
        ``(show_id, name_ru, name_en)`` or ``None`` if the title can't be parsed.
    """
    name_ru, name_en = extract_series_names(title)
    show_id = make_show_id(name_ru, name_en)
    if not show_id:
        return None
    return show_id, name_ru or "", name_en or ""


def pick_quality(
    qualities: Dict[str, str], preference: Tuple[str, ...] = DEFAULT_QUALITY_PREFERENCE
) -> Optional[Tuple[str, str]]:
    """Return ``(quality, url)`` for the most preferred available quality."""
    for q in preference:
        if q in qualities:
            return q, qualities[q]
    if qualities:
        q = sorted(qualities)[0]
        return q, qualities[q]
    return None
