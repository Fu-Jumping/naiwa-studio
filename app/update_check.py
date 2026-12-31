"""Lightweight GitHub Releases update checker for Naiwa Studio."""

from __future__ import annotations

import os
import re
import threading
import time
import urllib.parse
from typing import Any

import requests

from app import APP_VERSION
from app.logging_setup import redact_text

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
        s = part.strip()
        if not re.fullmatch(r"[0-9]+", s):
            return (0,)
        nums.append(int(s))
    return tuple(nums) if nums else (0,)


def _parse_semver_components(raw: str) -> tuple[tuple[int, ...], tuple[tuple[int, int | str], ...] | None] | None:
    """Parse SemVer core + optional prerelease identifiers for precedence comparison."""
    text = str(raw or "").strip()
    if text[:1].lower() == "v":
        text = text[1:]
    no_build = text.split("+", 1)[0].strip()
    if not no_build:
        return None
    has_pre = "-" in no_build
    if has_pre:
        core_str, pre_str = no_build.split("-", 1)
    else:
        core_str, pre_str = no_build, ""
    core_str = core_str.strip()
    if not core_str:
        return None
    nums: list[int] = []
    for part in core_str.split("."):
        s = part.strip()
        if not re.fullmatch(r"[0-9]+", s):
            return None
        nums.append(int(s))
    if not nums:
        return None
    if not has_pre:
        return tuple(nums), None
    if not pre_str.strip():
        return None
    pre_parts: list[tuple[int, int | str]] = []
    for ident in pre_str.split("."):
        tok = ident.strip()
        if not tok:
            return None
        if re.fullmatch(r"[0-9]+", tok):
            pre_parts.append((0, int(tok)))
        else:
            pre_parts.append((1, tok.lower()))
    return tuple(nums), tuple(pre_parts)


def is_newer_version(latest: str, current: str) -> bool:
    """Return True when `latest` is strictly newer than `current` per SemVer precedence."""
    l_comp = _parse_semver_components(latest)
    if l_comp is None:
        return False
    c_comp = _parse_semver_components(current)
    lt, l_pre = l_comp
    ct, c_pre = c_comp if c_comp is not None else ((0,), None)
    width = max(len(lt), len(ct))
    lt_pad = lt + (0,) * (width - len(lt))
    ct_pad = ct + (0,) * (width - len(ct))
    if lt_pad != ct_pad:
        return lt_pad > ct_pad
    if l_pre is None and c_pre is None:
        return False
    if l_pre is None:
        # Final release (e.g. 0.1.3) is strictly newer than same-core prerelease (0.1.3-beta.1)
        return True
    if c_pre is None:
        # Prerelease (0.1.3-rc1) is NOT newer than final release (0.1.3)
        return False
    return l_pre > c_pre


def clear_update_cache() -> None:
    """Reset the in-memory 6-hour release check cache (useful for tests)."""
    global _CACHE_AT, _CACHE_CURRENT, _CACHE_RESULT
    with _CACHE_LOCK:
        _CACHE_AT = 0.0
        _CACHE_CURRENT = ""
        _CACHE_RESULT = None


def _is_safe_release_url(url: str) -> bool:
    if not url or not url.startswith(ALLOWED_RELEASE_URL_PREFIX):
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in url):
        return False
    if "\\" in url:
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
    ):
        return False
    decoded_path = parsed.path
    for _ in range(5):
        unq = urllib.parse.unquote(decoded_path)
        if unq == decoded_path:
            break
        decoded_path = unq
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in decoded_path) or "\\" in decoded_path:
        return False
    if ".." in parsed.path.split("/") or ".." in decoded_path.split("/"):
        return False
    return parsed.path.startswith("/Fu-Jumping/naiwa-studio/releases/") and decoded_path.startswith(
        "/Fu-Jumping/naiwa-studio/releases/"
    )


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

    resp: Any = None
    try:
        resp = requests.get(
            RELEASES_API_URL,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"NaiwaStudio/{current}",
            },
            timeout=timeout,
            allow_redirects=False,
        )
        status_code = getattr(resp, "status_code", None)
        if isinstance(status_code, int) and 300 <= status_code < 400:
            raise ValueError(f"Unexpected redirect status {status_code}")
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Invalid release response")
        raw_tag_val = data.get("tag_name")
        raw_tag = raw_tag_val.strip() if isinstance(raw_tag_val, str) else ""
        latest = raw_tag[1:] if raw_tag[:1].lower() == "v" else raw_tag
        raw_url_val = data.get("html_url")
        url = raw_url_val.strip() if isinstance(raw_url_val, str) else ""
        raw_name_val = data.get("name")
        name = (raw_name_val.strip() if isinstance(raw_name_val, str) else "") or raw_tag
        raw_pub_val = data.get("published_at")
        published_at = raw_pub_val.strip() if isinstance(raw_pub_val, str) else ""
        is_draft = bool(data.get("draft") is True)
        is_prerelease = bool(data.get("prerelease") is True)

        if is_draft or is_prerelease or not _is_safe_release_url(url) or not latest:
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
            "error": redact_text(str(exc))[:200],
        }
    finally:
        if resp is not None and callable(getattr(resp, "close", None)):
            try:
                resp.close()
            except Exception:
                pass

    with _CACHE_LOCK:
        _CACHE_AT = now
        _CACHE_CURRENT = current
        _CACHE_RESULT = dict(result)
    return result
