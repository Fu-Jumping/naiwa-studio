"""Lightweight GitHub Releases update checker for Naiwa Studio."""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Any

import requests

from app import APP_VERSION

RELEASES_API_URL = "https://api.github.com/repos/Fu-Jumping/naiwa-studio/releases/latest"
ALLOWED_RELEASE_URL_PREFIX = "https://github.com/Fu-Jumping/naiwa-studio/releases/"
CACHE_TTL_SEC = 6 * 3600

_CACHE_LOCK = threading.Lock()
_CACHE_AT = 0.0
_CACHE_CURRENT = ""
_CACHE_RESULT: dict[str, Any] | None = None


def parse_version_tuple(raw: str) -> tuple[int, ...]:
    """Parse a version tag like `v0.1.2-beta.1` into an integer tuple `(0, 1, 2)`."""
    text = str(raw or "").strip()
    if text[:1].lower() == "v":
        text = text[1:]
    core = text.split("-", 1)[0].split("+", 1)[0].strip()
    if not core:
        return (0,)
    nums: list[int] = []
    for part in core.split("."):
        m = re.match(r"^(\d+)", part.strip())
        if not m:
            return (0,)
        nums.append(int(m.group(1)))
    return tuple(nums) if nums else (0,)


def is_newer_version(latest: str, current: str) -> bool:
    """Return True when `latest` numeric version tuple is strictly greater than `current`."""
    lt = parse_version_tuple(latest)
    ct = parse_version_tuple(current)
    width = max(len(lt), len(ct))
    lt_pad = lt + (0,) * (width - len(lt))
    ct_pad = ct + (0,) * (width - len(ct))
    return lt_pad > ct_pad


def clear_update_cache() -> None:
    """Reset the in-memory 6-hour release check cache (useful for tests)."""
    global _CACHE_AT, _CACHE_CURRENT, _CACHE_RESULT
    with _CACHE_LOCK:
        _CACHE_AT = 0.0
        _CACHE_CURRENT = ""
        _CACHE_RESULT = None


def check_latest_release(current: str = APP_VERSION, timeout: float = 4.0) -> dict[str, Any]:
    """Check GitHub latest release with 6-hour caching and safe error handling."""
    global _CACHE_AT, _CACHE_CURRENT, _CACHE_RESULT

    if os.environ.get("NAIWA_DISABLE_UPDATE_CHECK", "").strip() == "1":
        return {
            "enabled": False,
            "current": current,
            "latest": None,
            "hasUpdate": False,
            "url": "",
            "name": "",
        }

    now = time.monotonic()
    with _CACHE_LOCK:
        if _CACHE_RESULT is not None and _CACHE_CURRENT == current and (now - _CACHE_AT) < CACHE_TTL_SEC:
            return dict(_CACHE_RESULT)

    try:
        resp = requests.get(
            RELEASES_API_URL,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"NaiwaStudio/{current}",
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Invalid release response")
        raw_tag = str(data.get("tag_name") or "").strip()
        latest = raw_tag[1:] if raw_tag[:1].lower() == "v" else raw_tag
        url = str(data.get("html_url") or "").strip()
        name = str(data.get("name") or raw_tag or "").strip()
        published_at = str(data.get("published_at") or "").strip()

        if not url.startswith(ALLOWED_RELEASE_URL_PREFIX) or not latest:
            result: dict[str, Any] = {
                "enabled": True,
                "current": current,
                "latest": latest or None,
                "hasUpdate": False,
                "url": "",
                "name": name,
                "publishedAt": published_at,
            }
        else:
            result = {
                "enabled": True,
                "current": current,
                "latest": latest,
                "hasUpdate": is_newer_version(latest, current),
                "url": url,
                "name": name,
                "publishedAt": published_at,
            }
    except Exception as exc:
        return {
            "enabled": True,
            "current": current,
            "latest": None,
            "hasUpdate": False,
            "url": "",
            "name": "",
            "error": str(exc)[:200],
        }

    with _CACHE_LOCK:
        _CACHE_AT = now
        _CACHE_CURRENT = current
        _CACHE_RESULT = dict(result)
    return result
