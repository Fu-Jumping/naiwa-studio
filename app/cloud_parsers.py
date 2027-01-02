"""Universal media response extraction pipeline (S0–S6 / P0–P7), state machine & quality sentinel.

Handles 18 non-standard carriers, 12 SSE quirks, 48+ JSON field paths, 7 conflicting numeric
status systems (including `duomiapi` `2=failed/3=succeeded`), 79+ textual status strings,
ZIP/Alpha archives, and anti-false-positive safeguards (input fingerprint blacklist,
Pollinations 1.3 MB placeholder MD5, Jimeng 2K->1K silent downgrade, safety black/blur frames).
"""

from __future__ import annotations

import array
import base64
import binascii
import codecs
import hashlib
import io
import json
import logging
import math
import re
import sys
import unicodedata
import urllib.parse
import zipfile
from dataclasses import dataclass, field
from typing import Any

from PIL import Image, ImageChops, ImageStat

_log = logging.getLogger("naiwa.cloud_parsers")

POLLINATIONS_RATE_LIMIT_MD5 = "2090a5dc21c32952cbf8496339752bd1"
GEMINI_BLOCKED_FINISH_REASONS: tuple[str, ...] = (
    "IMAGE_SAFETY",
    "PROHIBITED_CONTENT",
    "NO_IMAGE",
    "SAFETY",
    "RECITATION",
    "BLOCKED",
)

_URL_HTML_ENTITY_MAP: dict[str, str] = {
    "&amp;": "&",
    "&quot;": '"',
    "&#39;": "'",
    "&#x27;": "'",
    "&lt;": "<",
    "&gt;": ">",
}
_URL_HTML_ENTITY_RE = re.compile(r"&(?:amp|quot|lt|gt|#39|#x27);", re.IGNORECASE)
_CHARSET_HDR_RE = re.compile(r"""charset\s*=\s*["']?([A-Za-z0-9._-]+)["']?""", re.IGNORECASE)
_XML_ENCODING_RE = re.compile(rb"""<\?xml[^>]*encoding\s*=\s*["']([A-Za-z0-9._-]+)["']""", re.IGNORECASE)
_HTML_META_CHARSET_RE = re.compile(
    rb"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9._-]+)["']?""",
    re.IGNORECASE,
)
_SAFE_FALLBACK_CHARSETS: frozenset[str] = frozenset(
    {
        "utf-8",
        "utf-8-sig",
        "utf-16",
        "utf-16-le",
        "utf-16-be",
        "utf-32",
        "utf-32-le",
        "utf-32-be",
        "gb18030",
        "gbk",
        "gb2312",
        "big5",
        "iso-8859-1",
        "iso8859-1",
        "latin-1",
        "latin1",
        "cp1252",
        "ascii",
        "shift_jis",
        "euc-jp",
        "euc-kr",
    }
)


def _unescape_url_entities(raw_url: str) -> str:
    """Unescape only explicit semicolon-terminated HTML entities (never `&region=` / `&timestamp=`)."""
    s = raw_url or ""
    if "&" not in s:
        return s
    return _URL_HTML_ENTITY_RE.sub(lambda m: _URL_HTML_ENTITY_MAP.get(m.group(0).lower(), m.group(0)), s)


def _decode_bytes_local(raw: bytes, content_type: str = "") -> str:
    """Charset-aware byte decoder (HTTP charset header -> BOM -> HTML/XML sniff -> UTF-8 -> GB18030)."""
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        try:
            return raw.decode("utf-32")
        except UnicodeDecodeError:
            pass
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return raw[3:].decode("utf-8", errors="replace")

    declared = ""
    if content_type:
        m = _CHARSET_HDR_RE.search(content_type)
        if m:
            declared = m.group(1).strip().lower()
    if not declared:
        ctype_low = (content_type or "").lower()
        head = raw[:1024]
        if "xml" in ctype_low or head.lstrip().startswith(b"<?xml"):
            mx = _XML_ENCODING_RE.search(head)
            if mx:
                declared = mx.group(1).decode("ascii", errors="ignore").lower()
        elif "html" in ctype_low or b"<meta" in head.lower():
            mh = _HTML_META_CHARSET_RE.search(head)
            if mh:
                declared = mh.group(1).decode("ascii", errors="ignore").lower()

    if declared:
        try:
            canon = codecs.lookup(declared).name.lower()
            if canon in _SAFE_FALLBACK_CHARSETS or declared in _SAFE_FALLBACK_CHARSETS:
                return raw.decode(canon, errors="replace")
        except LookupError:
            pass

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass

    ctype_low = (content_type or "").lower()
    if "json" not in ctype_low:
        for enc in ("gb18030", "gbk"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
    return raw.decode("utf-8", errors="replace")


def _decode_bytes(raw: bytes, content_type: str = "") -> str:
    """Prefer `cloud_http.decode_bytes_with_charset` when available, with a local charset-sniffing fallback."""
    try:
        from app import cloud_http as _ch

        fn = getattr(_ch, "decode_bytes_with_charset", None)
        if callable(fn):
            return fn(raw, content_type)
    except (ImportError, AttributeError) as exc:
        _log.debug("cloud_http.decode_bytes_with_charset unavailable; falling back to local decoder: %s", exc)
    except Exception as exc:
        _log.debug("cloud_http.decode_bytes_with_charset raised unexpectedly; falling back to local decoder: %s", exc)
    return _decode_bytes_local(raw, content_type)


def _is_truthy_flag(val: Any) -> bool:
    """Parse boolean/string/int flags such as Gemini `thought: \"true\"` without treating `\"false\"` or `0` as True."""
    if val is True:
        return True
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, int):
        return val == 1
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1")
    return False

# Match single-line base64 data URIs or standard 64/72/76/80-col wrapped MIME base64 without swallowing
# blank lines, text after `=` padding, or trailing English prose lines (R3-035).
_B64_WRAP_LINE_RE = r"(?:[A-Za-z0-9+/_\-]{76}|[A-Za-z0-9+/_\-]{64}|[A-Za-z0-9+/_\-]{72}|[A-Za-z0-9+/_\-]{80})"
_B64_CONT_END_RE = r"(?=$|\r?\n|[ \t)\"'<>,;\]}])"
_B64_CONT_DOT_END_RE = r"(?=$|\r?\n|[ \t)\"'<>,;\]}.])"
_B64_CONT_GUARD_RE = (
    rf"(?=[A-Za-z0-9+/_\-]{{32}}"
    rf"|[A-Za-z0-9+/_\-=]*(?:[0-9+/_\-=]|[a-z][A-Z])"
    rf"|(?:AAAA)+{_B64_CONT_DOT_END_RE})"
)
_DATA_URI_RE = re.compile(
    r"(?i:data:)(?P<mime>[A-Za-z0-9.+/-]+)(?i:;base64,)"
    r"(?P<data>"
    rf"(?:{_B64_WRAP_LINE_RE}(?=\r?\n)"
    rf"(?:\r?\n{_B64_WRAP_LINE_RE}(?=\r?\n))*"
    rf"(?:\r?\n(?:[A-Za-z0-9+/_\-]+={{1,2}}{_B64_CONT_DOT_END_RE}|(?:AAAA)+{_B64_CONT_DOT_END_RE}|{_B64_CONT_GUARD_RE}[A-Za-z0-9+/_\-]+{_B64_CONT_END_RE}))?"
    rf"|[A-Za-z0-9+/_\-]+(?:={{1,2}})?)"
    r")"
)
_MD_IMG_RE = re.compile(
    r"!\[[^\]]*\]\((?P<url>(?:[^()\s]+|\([^()]*\))+)(?:\s+\"[^\"]*\")?\)",
    re.IGNORECASE,
)
_MD_LINK_RE = re.compile(
    r"\[[^\]]*\]\((?P<url>https?://(?:[^()\s]+|\([^()]*\))+)(?:\s+\"[^\"]*\")?\)",
    re.IGNORECASE,
)
_HTML_MEDIA_RE = re.compile(
    r"<(?P<tag>video|source|img)\b[^>]*?(?<![A-Za-z0-9_-])src\s*=\s*[\"'](?P<url>[^\"']+)[\"']",
    re.IGNORECASE,
)
_RAW_URL_RE = re.compile(
    r"https?://(?:\[[0-9a-fA-F:]+\])?[^\s\"'<>\\\[\]{}|^`。，；：！？、》」』】）（「『《【]+",
    re.IGNORECASE,
)

# Subtrees to skip completely during recursive extraction to prevent echoing inputs as outputs
_BLACKLIST_SUBTREES: frozenset[str] = frozenset(
    {
        "prompt",
        "orig_prompt",
        "revised_prompt",
        "negative_prompt",
        "input",
        "input_image",
        "input_images",
        "image_input",
        "source_image",
        "source_images",
        "params",
        "parameters",
        "messages",
        "request",
        "reference_image",
        "reference_images",
        "reference_url",
        "reference_urls",
        "ref_image",
        "ref_images",
        "input_references",
        "init_image",
        "init_images",
        "first_frame",
        "first_frame_url",
        "first_frame_image",
        "last_frame_image",
        "end_frame_image",
        "end_frame_url",
        "mask",
        "avatar",
        "error",
        "trace",
    }
)
# Auxiliary/watermarked keys demoted below primary results
_AUX_MEDIA_KEYS: frozenset[str] = frozenset(
    {
        "cover_url",
        "thumbnail_url",
        "thumb_url",
        "poster",
        "poster_url",
        "last_frame_url",
        "watermarked_url",
        "watermark_url",
        "preview_url",
    }
)

_QUEUED_TEXTS: frozenset[str] = frozenset(
    {
        "init",
        "not_start",
        "created",
        "submitted",
        "pending",
        "preparing",
        "wait",
        "waiting",
        "queued",
        "queue",
        "queuing",
        "queueing",
        "in_queue",
        "inqueue",
        "starting",
        "staged",
        "throttled",
        "unassigned",
        "scheduled",
        "planned",
        "fetching",
        "preprocessing",
        "task_status_queued",
    }
)
_RUNNING_TEXTS: frozenset[str] = frozenset(
    {
        "running",
        "processing",
        "in_progress",
        "inprogress",
        "generating",
        "dreaming",
        "active",
        "rendering",
        "saving",
        "task_status_processing",
    }
)
_SUCCEEDED_TEXTS: frozenset[str] = frozenset(
    {
        "success",
        "succeed",
        "succeeded",
        "completed",
        "complete",
        "ready",
        "done",
        "finished",
        "task_status_succeed",
    }
)
_MODERATED_TEXTS: frozenset[str] = frozenset(
    {
        "request_moderated",
        "content_moderated",
        "image_safety",
        "content_filtered",
        "prohibited_content",
        "safety",
    }
)
_FAILED_TEXTS: frozenset[str] = frozenset(
    {
        "fail",
        "failed",
        "failure",
        "error",
        "rejected",
        "task_status_failed",
        "unknown",
    }
)
_CANCELLED_TEXTS: frozenset[str] = frozenset(
    {
        "cancel",
        "canceled",
        "cancelled",
        "aborted",
        "timeout",
        "timed_out",
        "expired",
        "not_found",
        "task_not_found",
    }
)


_BLACKLIST_STRIP_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "sig",
        "signature",
        "expires",
        "token",
        "auth",
        "policy",
        "key-pair-id",
        "ossaccesskeyid",
        "googleaccessid",
        "se",
        "st",
        "sv",
        "sp",
        "sr",
        "skoid",
        "sktid",
        "skt",
        "ske",
        "sks",
        "skv",
        "sign",
        "t",
        "timestamp",
        "e",
        "hm",
        "hdnea",
        "hdnts",
        "access_token",
        "x-signature",
    }
)
_BLACKLIST_STRIP_QUERY_PREFIXES: tuple[str, ...] = (
    "x-amz-",
    "x-oss-",
    "x-goog-",
    "x-cos-",
    "x-obs-",
    "x-tos-",
    "q-",
)
_CN_TRAILING_PUNCT = "。，；：！？、》」』】）"


def _canonicalize_blacklist_url(url: str, api_base: str = "") -> tuple[str, str]:
    clean = _unescape_url_entities((url or "").strip())
    if not clean:
        return "", ""
    try:
        if api_base and (clean.startswith("/") or ("://" not in clean and not clean.lower().startswith("data:"))):
            clean = urllib.parse.urljoin(api_base.rstrip("/") + "/", clean)
        parts = urllib.parse.urlsplit(clean)
    except ValueError:
        return clean, ""
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").rstrip(".").lower()
    host_netloc = f"[{host}]" if ":" in host and not host.startswith("[") else host
    try:
        port = parts.port
    except ValueError:
        port = None
    default_port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    netloc = f"{host_netloc}:{port}" if (port and port != default_port) else host_netloc
    kept_q = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if not (
            k.lower() in _BLACKLIST_STRIP_QUERY_KEYS
            or k.lower().startswith(_BLACKLIST_STRIP_QUERY_PREFIXES)
        )
    ]
    kept_q.sort()
    canonical = urllib.parse.urlunsplit((scheme, netloc, parts.path, urllib.parse.urlencode(kept_q), ""))
    return clean, canonical


@dataclass
class InputFingerprintBlacklist:
    """Tracks input reference URLs and image SHA-256 digests so echoed inputs are never returned as outputs."""

    urls: set[str] = field(default_factory=set)
    paths: set[str] = field(default_factory=set)
    sha256s: set[str] = field(default_factory=set)
    api_base: str = ""

    def add_url(self, url: str, *, api_base: str = "") -> None:
        clean, canonical = _canonicalize_blacklist_url(url, api_base=api_base or self.api_base)
        if not clean:
            return
        self.urls.add(clean)
        if canonical:
            self.paths.add(canonical)

    def add_bytes(self, raw: bytes) -> None:
        if raw:
            self.sha256s.add(hashlib.sha256(raw).hexdigest())

    def add_prompt_urls(self, prompt: str) -> None:
        for m in _RAW_URL_RE.finditer(prompt or ""):
            self.add_url(_clean_extracted_url(m.group(0)))

    def is_blocked_url(self, url: str, *, api_base: str = "") -> bool:
        clean, canonical = _canonicalize_blacklist_url(url, api_base=api_base or self.api_base)
        if not clean:
            return True
        if clean in self.urls:
            return True
        return bool(canonical and canonical in self.paths)

    def is_blocked_bytes(self, raw: bytes) -> bool:
        if not raw:
            return True
        return hashlib.sha256(raw).hexdigest() in self.sha256s


_AVIF_BRANDS: frozenset[bytes] = frozenset({b"avif", b"avis"})
_HEIC_BRANDS: frozenset[bytes] = frozenset(
    {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"heif", b"mif1", b"msf1"}
)


_SVG_ROOT_RE = re.compile(rb"(?:<svg(?:\s|>|/)|<!doctype\s+svg(?:\s|>))")
_DATA_MEDIA_URI_HEAD_RE = re.compile(rb"data:(?:image|video)/[a-z0-9.+/-]+;base64,")
_FTYP_STOP_BOX_MARKERS: tuple[bytes, ...] = (b"mdat", b"moov", b"free", b"wide", b"skip")


_MARKUP_WS = b" \t\r\n\x0c"


def _strip_leading_markup_comments(buf: bytes) -> bytes:
    """Strip leading UTF-8 BOM, whitespace (incl. form feed), and `<!-- ... -->` comments."""
    out = buf.removeprefix(b"\xef\xbb\xbf").lstrip(_MARKUP_WS)
    while out.startswith(b"<!--"):
        end_idx = out.find(b"-->", 4)
        if end_idx == -1:
            return out
        out = out[end_idx + 3 :].lstrip(_MARKUP_WS)
    return out


def sniff_magic_bytes(data: bytes) -> str:
    """Identify true binary/text container type from leading bytes (never trust Content-Type alone)."""
    if not data:
        return "unknown"
    head = data[:128]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head.startswith(b"BM"):
        if len(head) >= 26:
            dib_size = int.from_bytes(head[14:18], "little")
            if dib_size in (12, 40, 52, 56, 108, 124):
                return "bmp"
        return "unknown"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return "zip"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        ebml_low = head.lower()
        if b"matroska" in ebml_low and b"webm" not in ebml_low:
            return "mkv"
        return "webm"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        box_size = int.from_bytes(head[0:4], "big")
        if box_size == 1:
            if len(head) < 20:
                return "unknown"
            ext_size = int.from_bytes(head[8:16], "big")
            end = min(ext_size, len(head)) if ext_size >= 24 else len(head)
            brand = head[16:20].lower()
            compat_start = 24
        elif box_size == 0:
            # ISO BMFF: box_size == 0 extends to EOF, but stop before subsequent box payload markers
            brand = head[8:12].lower()
            compat_start = 16
            end = len(head)
            head_low = head.lower()
            for marker in _FTYP_STOP_BOX_MARKERS:
                m_idx = head_low.find(marker, compat_start)
                if m_idx != -1 and m_idx < end:
                    end = m_idx
        else:
            brand = head[8:12].lower()
            end = min(box_size, len(head)) if box_size >= 16 else 16
            compat_start = 16
        compat_brands = {head[i : i + 4].lower() for i in range(compat_start, max(compat_start, end - 3), 4)}
        if brand in _AVIF_BRANDS or bool(compat_brands & _AVIF_BRANDS):
            return "avif"
        if brand in _HEIC_BRANDS or bool(compat_brands & _HEIC_BRANDS):
            return "heic"
        return "mp4"

    if data.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        enc = "utf-32-le" if data.startswith(b"\xff\xfe\x00\x00") else "utf-32-be"
        raw_bom = data[4:65536]
        raw_bom = raw_bom[: len(raw_bom) - (len(raw_bom) % 4)]
        sample = raw_bom.decode(enc, errors="ignore").encode("utf-8", errors="ignore")
    elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
        enc = "utf-16-le" if data.startswith(b"\xff\xfe") else "utf-16-be"
        raw_bom = data[2:65536]
        raw_bom = raw_bom[: len(raw_bom) - (len(raw_bom) % 2)]
        sample = raw_bom.decode(enc, errors="ignore").encode("utf-8", errors="ignore")
    else:
        lead = data[:4096].removeprefix(b"\xef\xbb\xbf").lstrip(_MARKUP_WS)
        sample_cap = 65536 if (not lead or lead.startswith(b"<")) else 2048
        sample = data[:sample_cap]
    stripped = _strip_leading_markup_comments(sample)
    low = stripped.lower()
    if stripped.startswith(b"#EXTM3U"):
        return "hls_m3u8"
    if _SVG_ROOT_RE.match(low):
        return "svg"
    if low.startswith(b"<?xml"):
        after_decl_end = stripped.find(b"?>")
        if after_decl_end != -1:
            after_decl = _strip_leading_markup_comments(stripped[after_decl_end + 2 :])
            while after_decl.startswith(b"<?"):
                pi_end = after_decl.find(b"?>", 2)
                if pi_end == -1:
                    break
                after_decl = _strip_leading_markup_comments(after_decl[pi_end + 2 :])
            if _SVG_ROOT_RE.match(after_decl.lower()):
                return "svg"
        return "xml"
    if low.startswith((b"<!doctype html", b"<html")):
        return "html"
    if low.startswith(b"<error"):
        return "xml"
    if _DATA_MEDIA_URI_HEAD_RE.match(low):
        return "unknown"
    if low.startswith((b"data:", b"event:", b":", b"id:", b"retry:")):
        return "sse"
    if low.startswith((b"{", b"[")):
        return "json"
    return "unknown"


_B64_STRIP_TRANS = str.maketrans({"-": "+", "_": "/", " ": None, "\t": None, "\r": None, "\n": None})
_DEFAULT_MAX_DECODED_B64_BYTES = 40 * 1024 * 1024


def decode_wild_base64(raw: str, *, max_decoded_bytes: int = _DEFAULT_MAX_DECODED_B64_BYTES) -> bytes:
    """Decode wild base64 variants with strict size cap & non-empty validation."""
    if not raw or not isinstance(raw, str):
        raise ValueError("空的 Base64 图片数据")
    if max_decoded_bytes > 0 and len(raw) > max_decoded_bytes * 4 + 1024:
        raise ValueError(f"Base64 数据长度超过安全上限（{max_decoded_bytes // (1024 * 1024)} MB）。")
    clean = raw.strip().strip('"').strip("'")
    if "\\/" in clean:
        clean = clean.replace("\\/", "/")
    if "," in clean and clean[:64].lower().startswith("data:"):
        clean = clean.split(",", 1)[1]
    clean = clean.translate(_B64_STRIP_TRANS)
    if any(ch.isspace() for ch in clean):
        clean = re.sub(r"\s+", "", clean)
    if not clean:
        raise ValueError("空的 Base64 图片数据")
    max_b64_len = ((max_decoded_bytes + 2) // 3) * 4 if max_decoded_bytes > 0 else 0
    if max_b64_len and len(clean) > max_b64_len:
        raise ValueError(f"Base64 解码体积超过安全上限（{max_decoded_bytes // (1024 * 1024)} MB）。")
    rem = len(clean) % 4
    if rem == 1:
        raise ValueError("无效的 Base64 长度（余 1）")
    if rem:
        clean += "=" * (4 - rem)
    try:
        decoded = base64.b64decode(clean, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError(f"Base64 解码失败：{exc}") from exc
    if not decoded:
        raise ValueError("空的 Base64 图片数据")
    if max_decoded_bytes > 0 and len(decoded) > max_decoded_bytes:
        raise ValueError(f"Base64 解码体积超过安全上限（{max_decoded_bytes // (1024 * 1024)} MB）。")
    return decoded


_MAX_UNWRAP_NESTING_DEPTH = 64


def _json_exceeds_nesting_limit(text: str, limit: int) -> bool:
    """Linear scan: report whether bracket nesting in `text` exceeds `limit` (ignores string literals)."""
    depth = 0
    in_str = False
    escaped = False
    for ch in text:
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "[{":
            depth += 1
            if depth > limit:
                return True
        elif ch in "]}":
            depth -= 1
    return False


def unwrap_nested_json(obj: Any, max_depth: int = 3, _tree_depth: int = 12, max_str_bytes: int = 16_000_000) -> Any:
    """Recursively parse embedded JSON strings (e.g. Kie.ai `data.resultJson`) separating tree vs unwrap depth."""
    if max_depth <= 0 or _tree_depth <= 0:
        return obj
    if isinstance(obj, dict):
        return {k: unwrap_nested_json(v, max_depth, _tree_depth - 1, max_str_bytes=max_str_bytes) for k, v in obj.items()}
    if isinstance(obj, list):
        return [unwrap_nested_json(v, max_depth, _tree_depth - 1, max_str_bytes=max_str_bytes) for v in obj]
    if isinstance(obj, str):
        s = obj.strip()
        if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
            if len(s) <= max_str_bytes and not _json_exceeds_nesting_limit(s, _MAX_UNWRAP_NESTING_DEPTH):
                try:
                    parsed = json.loads(s)
                    return unwrap_nested_json(parsed, max_depth - 1, _tree_depth - 1, max_str_bytes=max_str_bytes)
                except (ValueError, RecursionError):
                    return obj
    return obj


def resolve_numeric_status(domain: str, raw_val: Any) -> str | None:
    """Map provider-scoped numeric status codes without colliding across platforms."""
    if raw_val is None or isinstance(raw_val, bool):
        return None
    try:
        n = int(str(raw_val).strip())
    except (TypeError, ValueError):
        return None
    dom = (domain or "").strip().lower()
    if dom == "duomiapi":
        # CRITICAL: duomiapi uses 2=failed and 3=succeeded!
        return {0: "queued", 1: "running", 2: "failed", 3: "succeeded"}.get(n)
    if dom == "cn_generic":
        return {0: "queued", 1: "queued", 2: "running", 3: "succeeded", 4: "failed", 5: "cancelled"}.get(n)
    if dom == "pixverse":
        return {1: "succeeded", 5: "running", 6: "cancelled", 7: "moderated", 8: "failed"}.get(n)
    if dom == "hunyuan":
        return {1: "queued", 2: "running", 4: "failed", 5: "succeeded"}.get(n)
    if dom == "mj_submit":
        if n == 1:
            return "queued"
        if n == 22:
            return "queued"
        if n in (21, 23, 24):
            return "failed"
        return None
    if dom in ("volc_cv", "jimeng_cv"):
        if n == 50:
            return "succeeded"
        if n == 10000:
            return "running"
        if n in (20, 42, 45):
            return "running"
        return "failed"
    if dom in ("minimax_kling", "minimax", "kling"):
        return "running" if n == 0 else "failed"
    return None


def _map_single_status_token(raw_status: Any, *, numeric_domain: str = "") -> str | None:
    if raw_status is None or isinstance(raw_status, bool):
        return None
    if numeric_domain:
        num_mapped = resolve_numeric_status(numeric_domain, raw_status)
        if num_mapped is not None:
            return num_mapped
    if isinstance(raw_status, (dict, list)):
        return None
    s = re.sub(r"[\s\-]+", "_", str(raw_status).strip().lower())
    if not s:
        return None
    if s in _FAILED_TEXTS:
        return "failed"
    if s in _MODERATED_TEXTS:
        return "moderated"
    if s in _CANCELLED_TEXTS:
        return "cancelled"
    if s in _SUCCEEDED_TEXTS:
        return "succeeded"
    if s in _QUEUED_TEXTS:
        return "queued"
    if s in _RUNNING_TEXTS:
        return "running"
    return None


def _extract_nested_payload_status(
    payload: dict[str, Any], *, numeric_domain: str = ""
) -> tuple[str | None, str | None]:
    """Return `(inner_status, outer_status)` so nested task statuses outrank outer HTTP wrapper envelopes."""
    outer_candidates: list[Any] = [
        payload.get("task_status"),
        payload.get("status"),
        payload.get("state"),
    ]
    inner_candidates: list[Any] = []
    for container_key in ("output", "data", "task"):
        sub = payload.get(container_key)
        if isinstance(sub, dict):
            inner_candidates.extend((sub.get("task_status"), sub.get("status"), sub.get("state")))
            for deep_key in ("task", "output"):
                deep = sub.get(deep_key)
                if isinstance(deep, dict):
                    inner_candidates.extend((deep.get("task_status"), deep.get("status"), deep.get("state")))

    def _pick(cands: list[Any]) -> str | None:
        first_non_terminal: str | None = None
        for cand in cands:
            mapped = _map_single_status_token(cand, numeric_domain=numeric_domain)
            if mapped in ("failed", "moderated", "cancelled"):
                return mapped
            if mapped is not None and first_non_terminal is None:
                first_non_terminal = mapped
        return first_non_terminal

    return _pick(inner_candidates), _pick(outer_candidates)


def normalize_status_text(
    raw_status: Any,
    payload: dict[str, Any] | None = None,
    *,
    numeric_domain: str = "",
) -> str:
    """Normalize 79+ raw text/boolean/numeric task statuses to 6 canonical states."""
    if isinstance(payload, dict) and payload.get("done") is True:
        if payload.get("error"):
            return "failed"
        for sub_k in ("data", "task", "output"):
            sub = payload.get(sub_k)
            if isinstance(sub, dict) and sub.get("error"):
                return "failed"

    direct = _map_single_status_token(raw_status, numeric_domain=numeric_domain)
    if direct in ("failed", "moderated", "cancelled"):
        return direct

    inner_st: str | None = None
    outer_st: str | None = None
    if isinstance(payload, dict):
        inner_st, outer_st = _extract_nested_payload_status(payload, numeric_domain=numeric_domain)
    # Explicit terminal failure/cancel/moderation anywhere beats generic wrapper/done tokens
    for st in (inner_st, outer_st):
        if st in ("failed", "moderated", "cancelled"):
            return st
    # Nested task status (`data`/`task`/`output`) beats outer HTTP envelope `"success"`/`"succeeded"`
    if inner_st is not None:
        if direct is None or direct == "succeeded" or inner_st in ("queued", "running"):
            return inner_st
    if direct is not None:
        return direct
    if outer_st is not None:
        return outer_st

    if isinstance(payload, dict):
        if payload.get("done") is True:
            return "succeeded"
        if payload.get("done") is False:
            return "running"

    if raw_status is None:
        return "unknown"
    if isinstance(raw_status, bool):
        return "succeeded" if raw_status else "running"
    return "unknown"


_SSE_KEEPALIVE_ONLY_RE = re.compile(
    r":\s*(?:keep-?alive|openrouter\s+processing|ping)\s*",
    re.IGNORECASE,
)
_SSE_TOP_LEVEL_RESET_KEYS: frozenset[str] = frozenset({"choices", "candidates", "output", "object", "error", "data"})


def _is_sse_keepalive_payload(s: str) -> bool:
    return bool(_SSE_KEEPALIVE_ONLY_RE.fullmatch(s.strip()))


def _strip_embedded_sse_comments(json_text: str) -> str:
    """Remove `: keep-alive` / `: keepalive` / `: OPENROUTER PROCESSING` injected inside huge JSON (fallback only)."""
    cleaned = re.sub(r"\r?\n(?:\s*:[^\r\n]*\r?\n)+", "\n", json_text)
    cleaned = re.sub(r":\s*(?:keep-?alive|OPENROUTER PROCESSING|ping)\s*\r?\n?", "", cleaned, flags=re.IGNORECASE)
    return cleaned


def _update_json_brace_state(chunk: str, depth: int, in_str: bool, esc: bool) -> tuple[int, bool, bool]:
    """Incrementally track JSON container (`{}` / `[]`) depth in O(len(chunk)) time."""
    for ch in chunk:
        if esc:
            esc = False
            continue
        if in_str:
            if ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in ("{", "["):
            depth += 1
        elif ch in ("}", "]"):
            depth -= 1
    return depth, in_str, esc


def _is_new_top_level_sse_json(trimmed: str) -> bool:
    if not (trimmed.startswith("{") and trimmed.endswith("}")):
        return False
    try:
        cand = json.loads(trimmed)
    except (ValueError, RecursionError):
        return False
    if not isinstance(cand, dict):
        return False
    if cand.keys() & _SSE_TOP_LEVEL_RESET_KEYS:
        return True
    t = str(cand.get("type") or "").lower()
    return t.startswith(("response.", "image_generation.", "image_edit.", "content_block_"))


def _extract_gemini_parts(
    parts: list[Any],
    final_images: list[dict[str, str]],
    thought_images: list[dict[str, str]],
    content_chunks: list[str],
) -> None:
    for part in parts:
        if not isinstance(part, dict):
            continue
        is_thought = _is_truthy_flag(part.get("thought"))
        if isinstance(part.get("text"), str) and not is_thought:
            content_chunks.append(part["text"])
        inline = part.get("inlineData") or part.get("inline_data")
        if isinstance(inline, dict) and inline.get("data"):
            item = {
                "b64": str(inline["data"]),
                "mime": str(inline.get("mimeType") or inline.get("mime_type") or "image/png"),
            }
            if is_thought:
                thought_images.append(item)
            else:
                final_images.append(item)


def _decode_json_objects_sequence(text: str) -> list[dict[str, Any]]:
    """Decode one or more concatenated JSON objects/arrays (`{...}{...}` or `[...][...]`) safely."""
    objs: list[dict[str, Any]] = []
    decoder = json.JSONDecoder()
    idx = 0
    n = len(text)
    while idx < n:
        while idx < n and text[idx].isspace():
            idx += 1
        if idx >= n or text[idx] not in ("{", "["):
            break
        try:
            obj, end_idx = decoder.raw_decode(text, idx)
        except (ValueError, RecursionError):
            break
        if isinstance(obj, dict):
            objs.append(obj)
        elif isinstance(obj, list):
            for item_obj in obj:
                if isinstance(item_obj, dict):
                    objs.append(item_obj)
        if end_idx <= idx:
            break
        idx = end_idx
    return objs


def _utf8_byte_len(s: str) -> int:
    return len(s) if s.isascii() else len(s.encode("utf-8"))


_SSE_LINE_PREFIXES_TUPLE: tuple[str, ...] = ("data:", "event:", "id:", "retry:", ":")


class _SseJoinState:
    """Incrementally track SSE JSON string/container state across arbitrary chunk splits (R3-014)."""

    __slots__ = ("prefix_buf", "mode", "depth", "in_str", "esc", "last_non_ws")

    def __init__(self) -> None:
        self.prefix_buf = ""
        self.mode = "prefix"  # "prefix" | "json" | "other"
        self.depth = 0
        self.in_str = False
        self.esc = False
        self.last_non_ws = ""

    def reset_line(self) -> None:
        self.prefix_buf = ""
        self.mode = "prefix"

    def needs_newline_before(self, lead_s: str, *, sse_prefixes: tuple[str, ...]) -> bool:
        if self.in_str:
            return False
        if lead_s.startswith(sse_prefixes):
            return True
        if lead_s.startswith(":") and not lead_s.startswith("://"):
            if self.depth > 0 and self.last_non_ws == '"' and not _is_sse_keepalive_payload(lead_s):
                return False
            return True
        return False

    def feed(self, text: str) -> None:
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == "\n" or ch == "\r":
                if self.in_str:
                    self.in_str = False
                    self.esc = False
                    self.depth = 0
                self.reset_line()
                i += 1
                continue
            if self.mode == "prefix":
                self.prefix_buf += ch
                i += 1
                stripped = self.prefix_buf.lstrip(" \t")
                if not stripped:
                    continue
                if stripped.startswith("data:"):
                    rest = stripped[5:].lstrip(" \t")
                    if not rest:
                        continue
                    if rest.startswith(":"):
                        self.mode = "other"
                    elif self.depth > 0 or rest[0] in ("{", "["):
                        self.mode = "json"
                        for rc in rest:
                            self._feed_json_char(rc)
                    else:
                        self.mode = "other"
                elif stripped.startswith((":", "event:", "id:", "retry:")):
                    self.mode = "other"
                elif not any(p.startswith(stripped) for p in _SSE_LINE_PREFIXES_TUPLE):
                    if self.depth > 0 or stripped[0] in ("{", "["):
                        self.mode = "json"
                        for pc in stripped:
                            self._feed_json_char(pc)
                    else:
                        self.mode = "other"
                continue
            if self.mode == "other":
                nl_pos = text.find("\n", i)
                cr_pos = text.find("\r", i)
                if nl_pos == -1 and cr_pos == -1:
                    return
                if nl_pos == -1:
                    i = cr_pos
                elif cr_pos == -1:
                    i = nl_pos
                else:
                    i = min(nl_pos, cr_pos)
                continue
            self._feed_json_char(ch)
            i += 1

    def _feed_json_char(self, ch: str) -> None:
        if self.esc:
            self.esc = False
            self.last_non_ws = ch
            return
        if self.in_str:
            if ch == "\\":
                self.esc = True
            elif ch == '"':
                self.in_str = False
            self.last_non_ws = ch
            return
        if ch in (" ", "\t"):
            return
        self.last_non_ws = ch
        if ch == '"':
            self.in_str = True
        elif ch in ("{", "["):
            self.depth += 1
        elif ch in ("}", "]"):
            if self.depth > 0:
                self.depth -= 1


def parse_sse_stream(
    raw_text_or_lines: str | bytes | list[str] | list[bytes] | tuple[bytes, ...],
    *,
    content_type: str = "",
    media_kind: str = "image",
    max_total_bytes: int = 48 * 1024 * 1024,
    max_event_bytes: int = 44 * 1024 * 1024,
) -> dict[str, Any]:
    """Parse SSE / NDJSON / Gemini JSON-array streams in O(N) time with keepalive & draft/thought isolation."""
    if isinstance(raw_text_or_lines, (bytes, bytearray)):
        if max_total_bytes > 0 and len(raw_text_or_lines) > max_total_bytes:
            raise ValueError(f"SSE 流体积超过安全上限（{max_total_bytes // (1024 * 1024)} MB）。")
        text = _decode_bytes(bytes(raw_text_or_lines), content_type=content_type)
    elif isinstance(raw_text_or_lines, (list, tuple)):
        _sse_field_prefixes_s = ("data:", "event:", "id:", "retry:")

        if raw_text_or_lines and all(isinstance(x, (bytes, bytearray)) for x in raw_text_or_lines):
            # Guard total size BEFORE/WHILE joining pairwise to prevent pre-allocation OOM
            # while never gluing mixed newline/newline-less SSE events or breaking split UTF-8 / JSON strings.
            has_any_nl_b = any((b"\n" in x or b"\r" in x) for x in raw_text_or_lines)
            out_b: list[bytes] = []
            total_b = 0
            last_b = b""
            join_state_b = _SseJoinState()
            for raw_item in raw_text_or_lines:
                cur_b = bytes(raw_item)
                if not cur_b:
                    if (
                        (not has_any_nl_b)
                        and (not join_state_b.in_str)
                        and join_state_b.depth == 0
                        and last_b
                        and not last_b.endswith((b"\r", b"\n"))
                        and last_b[-1] < 0x80
                    ):
                        total_b += 2
                        if max_total_bytes > 0 and total_b > max_total_bytes:
                            raise ValueError(f"SSE 流体积超过安全上限（{max_total_bytes // (1024 * 1024)} MB）。")
                        out_b.append(b"\n\n")
                        last_b = b"\n\n"
                        join_state_b.feed("\n\n")
                    continue
                need_nl_b = False
                if last_b and not last_b.endswith((b"\r", b"\n")):
                    lead_s_b = cur_b.lstrip(b" \t")[:48].decode("latin-1")
                    need_nl_b = join_state_b.needs_newline_before(lead_s_b, sse_prefixes=_sse_field_prefixes_s)
                total_b += len(cur_b) + (1 if need_nl_b else 0)
                if max_total_bytes > 0 and total_b > max_total_bytes:
                    raise ValueError(f"SSE 流体积超过安全上限（{max_total_bytes // (1024 * 1024)} MB）。")
                if need_nl_b:
                    out_b.append(b"\n")
                    join_state_b.feed("\n")
                out_b.append(cur_b)
                join_state_b.feed(cur_b.decode("latin-1"))
                last_b = cur_b
            text = _decode_bytes(b"".join(out_b), content_type=content_type)
        else:
            raw_strs = [str(x) for x in raw_text_or_lines]
            has_any_nl_s = any(("\n" in sx or "\r" in sx) for sx in raw_strs)
            out_s: list[str] = []
            total_u8 = 0
            last_s = ""
            join_state_s = _SseJoinState()
            for cur_s in raw_strs:
                if not cur_s:
                    if (
                        (not has_any_nl_s)
                        and (not join_state_s.in_str)
                        and join_state_s.depth == 0
                        and last_s
                        and not last_s.endswith(("\r", "\n"))
                    ):
                        total_u8 += 2
                        if max_total_bytes > 0 and total_u8 > max_total_bytes:
                            raise ValueError(f"SSE 流体积超过安全上限（{max_total_bytes // (1024 * 1024)} MB）。")
                        out_s.append("\n\n")
                        last_s = "\n\n"
                        join_state_s.feed("\n\n")
                    continue
                need_nl_s = False
                if last_s and not last_s.endswith(("\r", "\n")):
                    lead_s = cur_s.lstrip(" \t")[:48]
                    need_nl_s = join_state_s.needs_newline_before(lead_s, sse_prefixes=_sse_field_prefixes_s)
                total_u8 += _utf8_byte_len(cur_s) + (1 if need_nl_s else 0)
                if max_total_bytes > 0 and total_u8 > max_total_bytes:
                    raise ValueError(f"SSE 流体积超过安全上限（{max_total_bytes // (1024 * 1024)} MB）。")
                if need_nl_s:
                    out_s.append("\n")
                    join_state_s.feed("\n")
                out_s.append(cur_s)
                join_state_s.feed(cur_s)
                last_s = cur_s
            text = "".join(out_s)
    else:
        text = raw_text_or_lines or ""

    if max_total_bytes > 0:
        if len(text) > max_total_bytes or (not text.isascii() and len(text.encode("utf-8")) > max_total_bytes):
            raise ValueError(f"SSE 流体积超过安全上限（{max_total_bytes // (1024 * 1024)} MB）。")

    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    result: dict[str, Any] = {
        "final_images": [],
        "preview_images": [],
        "thought_images": [],
        "content_text": "",
        "reasoning_text": "",
        "errors": [],
        "done": False,
    }
    content_chunks: list[str] = []
    reasoning_chunks: list[str] = []

    stripped_all = text.strip()
    # Gemini without `?alt=sse` returns a chunked JSON array `[ {...}, {...} ]`
    if stripped_all.startswith("[") and stripped_all.endswith("]"):
        try:
            arr = json.loads(stripped_all)
            if isinstance(arr, list):
                for obj in arr:
                    if isinstance(obj, dict):
                        _ingest_sse_json(
                            obj,
                            "",
                            result,
                            content_chunks,
                            reasoning_chunks,
                            media_kind=media_kind,
                        )
                result["content_text"] = "".join(content_chunks)
                result["reasoning_text"] = "".join(reasoning_chunks)
                result["done"] = True
                return result
        except (ValueError, RecursionError):
            pass

    # Reconstruct `data:` payloads in O(N) while tolerating `: keep-alive` / `: keepalive` injected mid-JSON
    current_event = ""
    pending_data: list[str] = []
    pending_bytes = 0
    started_json = False
    in_unclosed_json = False
    brace_depth = 0
    in_str = False
    esc = False
    last_non_ws = ""

    def _reset_pending() -> None:
        nonlocal pending_data, pending_bytes, started_json, in_unclosed_json, brace_depth, in_str, esc, last_non_ws
        pending_data = []
        pending_bytes = 0
        started_json = False
        in_unclosed_json = False
        brace_depth = 0
        in_str = False
        esc = False
        last_non_ws = ""

    def _flush_pending() -> None:
        nonlocal current_event
        if not pending_data:
            current_event = ""
            return
        raw_parts = pending_data
        ev_name = current_event
        _reset_pending()
        current_event = ""
        joined = "\n".join(raw_parts).strip()
        if not joined:
            return
        if _is_sse_keepalive_payload(joined):
            return
        if joined == "[DONE]":
            result["done"] = True
            return
        obj: Any = None
        multi_objs: list[dict[str, Any]] = []
        try:
            obj = json.loads(joined)
        except (ValueError, RecursionError):
            repaired = _strip_embedded_sse_comments(joined)
            try:
                obj = json.loads(repaired)
            except (ValueError, RecursionError):
                compact = repaired.replace("\n", "")
                try:
                    obj = json.loads(compact)
                except (ValueError, RecursionError):
                    if compact.startswith(("{", "[")):
                        multi_objs = _decode_json_objects_sequence(compact)
                    if not multi_objs:
                        if ev_name == "error" and not _is_sse_keepalive_payload(joined):
                            result["errors"].append(joined[:240])
                        return
        if isinstance(obj, dict):
            _ingest_sse_json(obj, ev_name, result, content_chunks, reasoning_chunks, media_kind=media_kind)
        elif isinstance(obj, list):
            for item_obj in obj:
                if isinstance(item_obj, dict):
                    _ingest_sse_json(item_obj, ev_name, result, content_chunks, reasoning_chunks, media_kind=media_kind)
        elif multi_objs:
            for item_obj in multi_objs:
                _ingest_sse_json(item_obj, ev_name, result, content_chunks, reasoning_chunks, media_kind=media_kind)

    def _append_pending(chunk: str) -> None:
        nonlocal pending_bytes, started_json, in_unclosed_json, brace_depth, in_str, esc, last_non_ws
        chunk_len = _utf8_byte_len(chunk) + (1 if pending_data else 0)
        if max_event_bytes > 0 and pending_bytes + chunk_len > max_event_bytes:
            raise ValueError(f"单条 SSE 事件体积超过安全上限（{max_event_bytes // (1024 * 1024)} MB）。")
        had_non_ws = bool(last_non_ws)
        pending_data.append(chunk)
        pending_bytes += chunk_len
        stripped_chunk = chunk.strip()
        if stripped_chunk:
            last_non_ws = stripped_chunk[-1]
        if not had_non_ws:
            stripped_first = chunk.lstrip()
            if stripped_first.startswith(("{", "[")):
                started_json = True
                brace_depth, in_str, esc = _update_json_brace_state(stripped_first, 0, False, False)
                in_unclosed_json = brace_depth > 0
            else:
                started_json = False
                brace_depth, in_str, esc = 0, False, False
                in_unclosed_json = False
        elif in_unclosed_json:
            brace_depth, in_str, esc = _update_json_brace_state(chunk, brace_depth, in_str, esc)
            if brace_depth <= 0 and not in_str:
                in_unclosed_json = False

    lines = text.split("\n")
    for raw_line in lines:
        line = raw_line
        if line.startswith("data:"):
            val = line[5:]
            if val.startswith(" "):
                val = val[1:]
            # Drop standalone wrapped heartbeat frames (`data: : keepalive`, `data:: keep-alive`, etc.)
            # without corrupting literal JSON text like `"Connection: keep-alive header test"`.
            if _is_sse_keepalive_payload(val):
                continue
            trimmed_v = val.strip()
            if trimmed_v == "[DONE]":
                if in_unclosed_json:
                    _reset_pending()
                elif pending_data:
                    _flush_pending()
                result["done"] = True
                current_event = ""
                continue
            if in_unclosed_json:
                # Only treat a new `{...}` frame as a mid-stream crash recovery reset when the open
                # JSON buffer is NOT syntactically expecting a nested value/element (`,`, `[`, `:`).
                expects_nested_val = (not in_str) and (last_non_ws in (",", "[", ":"))
                if not expects_nested_val and _is_new_top_level_sse_json(trimmed_v):
                    _reset_pending()
            elif pending_data and started_json and trimmed_v.startswith(("{", "[")):
                # Non-spec relays sometimes omit blank lines between consecutive complete JSON `data:` frames
                _flush_pending()
            _append_pending(val)
            continue

        if line.startswith(":"):
            # Comment / heartbeat line — ignore without breaking an unclosed JSON payload!
            continue

        if (not in_str) and line.startswith(("id:", "retry:")):
            continue

        if (not in_str) and line.startswith("event:"):
            if pending_data and not in_unclosed_json:
                _flush_pending()
            if not in_unclosed_json:
                current_event = line[6:].strip().lower()
            continue

        if in_unclosed_json and line.strip():
            _append_pending(line)
            if not in_unclosed_json:
                _flush_pending()
            continue

        if not line.strip():
            if pending_data:
                _flush_pending()
            else:
                current_event = ""
            continue

        # NDJSON fallback line (raw JSON object(s) without `data:` prefix)
        stripped_line = line.strip()
        if stripped_line.startswith("{") and stripped_line.endswith("}"):
            if max_event_bytes > 0 and _utf8_byte_len(stripped_line) > max_event_bytes:
                raise ValueError(f"单条 SSE 事件体积超过安全上限（{max_event_bytes // (1024 * 1024)} MB）。")
            if pending_data:
                _flush_pending()
            try:
                obj = json.loads(stripped_line)
                if isinstance(obj, dict):
                    _ingest_sse_json(obj, "", result, content_chunks, reasoning_chunks, media_kind=media_kind)
            except (ValueError, RecursionError):
                for item_obj in _decode_json_objects_sequence(stripped_line):
                    _ingest_sse_json(item_obj, "", result, content_chunks, reasoning_chunks, media_kind=media_kind)

    _flush_pending()
    if (
        not result["final_images"]
        and not result["preview_images"]
        and not result["thought_images"]
        and not content_chunks
        and not reasoning_chunks
        and not result["errors"]
        and not result["done"]
        and stripped_all.startswith("{")
        and stripped_all.endswith("}")
    ):
        try:
            single_obj = json.loads(stripped_all)
            if isinstance(single_obj, dict):
                _ingest_sse_json(single_obj, "", result, content_chunks, reasoning_chunks, media_kind=media_kind)
        except (ValueError, RecursionError):
            pass
    result["content_text"] = "".join(content_chunks)
    result["reasoning_text"] = "".join(reasoning_chunks)
    return result


def _make_url_or_data_uri(val: Any, source: str = "") -> dict[str, Any]:
    u = _clean_extracted_url(str(val or ""))
    item: dict[str, Any] = {"data_uri": u} if u.lower().startswith("data:") else {"url": u}
    if source:
        item["source"] = source
    return item


def _make_b64_or_url_item(val: Any, source: str = "", mime: str = "image/png") -> dict[str, Any] | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    if s.lower().startswith(("http://", "https://", "data:")):
        return _make_url_or_data_uri(s, source)
    item: dict[str, Any] = {"b64": s}
    if mime:
        item["mime"] = mime
    if source:
        item["source"] = source
    return item


def _extract_sse_error_message(err: Any, parent: dict[str, Any] | None = None) -> str:
    if isinstance(err, dict):
        msg = err.get("message") or err.get("msg") or err.get("detail") or err.get("error") or str(err)
        return str(msg)
    if err:
        return str(err)
    if isinstance(parent, dict):
        msg = parent.get("message") or parent.get("msg") or parent.get("detail")
        if msg:
            return str(msg)
    return "SSE 错误"


def _extract_responses_output_items(
    out_list: list[Any],
    media_kind: str,
) -> list[dict[str, Any]]:
    extracted: list[dict[str, Any]] = []
    for out_node in out_list:
        if isinstance(out_node, dict):
            if out_node.get("type") == "image_generation_call":
                it_res = _make_b64_or_url_item(out_node.get("result"), "output.image_generation_call", mime="")
                if it_res is not None:
                    extracted.append(it_res)
                elif isinstance(out_node.get("b64_json"), str) and out_node["b64_json"].strip():
                    extracted.append({"b64": out_node["b64_json"].strip(), "source": "output.image_generation_call"})
                elif isinstance(out_node.get("url"), str) and out_node["url"].strip():
                    extracted.append(_make_url_or_data_uri(out_node["url"], "output.image_generation_call.url"))
                continue
            content_nodes = out_node.get("content")
            if not isinstance(content_nodes, list) and isinstance(out_node.get("message"), dict):
                content_nodes = out_node["message"].get("content")
            if isinstance(content_nodes, list):
                text_parts: list[str] = []
                for cn in content_nodes:
                    if isinstance(cn, dict):
                        if isinstance(cn.get("text"), str) and cn["text"]:
                            text_parts.append(cn["text"])
                        elif isinstance(cn.get("image_url"), dict) and isinstance(cn["image_url"].get("url"), str) and cn["image_url"]["url"].strip():
                            extracted.append(_make_url_or_data_uri(cn["image_url"]["url"], "output.content.image_url"))
                        elif isinstance(cn.get("image_url"), str) and cn["image_url"].strip():
                            extracted.append(_make_url_or_data_uri(cn["image_url"], "output.content.image_url"))
                if text_parts:
                    extracted.extend(_extract_from_text("\n".join(text_parts), media_kind=media_kind))
            elif isinstance(content_nodes, str) and content_nodes:
                extracted.extend(_extract_from_text(content_nodes, media_kind=media_kind))
        elif isinstance(out_node, str) and out_node.lower().startswith(("http://", "https://")):
            extracted.append({"url": _clean_extracted_url(out_node), "source": "output[]"})
    return extracted


def _ingest_sse_json(
    obj: dict[str, Any],
    ev_name: str,
    result: dict[str, Any],
    content_chunks: list[str],
    reasoning_chunks: list[str],
    *,
    media_kind: str = "image",
) -> None:
    obj_type = str(obj.get("type") or ev_name or "").lower()
    if ev_name == "error" or obj.get("error") or obj_type in ("error", "response.failed"):
        err = obj.get("error")
        if not err and isinstance(obj.get("response"), dict):
            err = obj["response"].get("error")
        result["errors"].append(_extract_sse_error_message(err, obj))
        return

    # OpenAI Responses / Images SSE preview vs final isolation
    if "partial_image" in obj_type or obj.get("partial_image_b64"):
        if isinstance(obj.get("partial_image_b64"), str) and obj["partial_image_b64"].strip():
            result["preview_images"].append({"b64": obj["partial_image_b64"].strip(), "mime": "image/png"})
        return
    if ("image_generation" in obj_type or "image_edit" in obj_type) and obj_type.endswith(".completed"):
        if isinstance(obj.get("b64_json"), str) and obj["b64_json"].strip():
            result["final_images"].append({"b64": obj["b64_json"].strip(), "mime": "image/png"})
        elif isinstance(obj.get("base64_json"), str) and obj["base64_json"].strip():
            result["final_images"].append({"b64": obj["base64_json"].strip(), "mime": "image/png"})
        else:
            it_res = _make_b64_or_url_item(obj.get("result"), obj_type)
            if it_res is not None:
                result["final_images"].append(it_res)
            elif isinstance(obj.get("url"), str) and obj["url"].strip():
                result["final_images"].append(_make_url_or_data_uri(obj["url"], obj_type))
        return
    # OpenAI Responses `response.output_item.done` carrying an `image_generation_call`
    if obj_type == "response.output_item.done" and isinstance(obj.get("item"), dict):
        it = obj["item"]
        if it.get("type") == "image_generation_call":
            it_res = _make_b64_or_url_item(it.get("result"), obj_type)
            if it_res is not None:
                result["final_images"].append(it_res)
                return
            if isinstance(it.get("b64_json"), str) and it["b64_json"].strip():
                result["final_images"].append({"b64": it["b64_json"].strip(), "mime": "image/png"})
                return
            if isinstance(it.get("url"), str) and it["url"].strip():
                result["final_images"].append(_make_url_or_data_uri(it["url"], obj_type))
                return
    # OpenAI Responses `response.completed` carrying `response.output[]` or `response.error`
    if obj_type == "response.completed" and isinstance(obj.get("response"), dict):
        resp_obj = obj["response"]
        if resp_obj.get("error"):
            result["errors"].append(_extract_sse_error_message(resp_obj.get("error"), resp_obj))
            result["done"] = True
            return
        out_list = resp_obj.get("output")
        if isinstance(out_list, list):
            for it in _extract_responses_output_items(out_list, media_kind=media_kind):
                if it.get("b64") and "mime" not in it:
                    it["mime"] = "image/png"
                result["final_images"].append(it)
            result["done"] = True
            return
    # Anthropic `content_block_start` / `content_block_delta` text & image blocks
    if obj_type in ("content_block_start", "content_block_delta"):
        blk = (
            obj.get("content_block")
            if isinstance(obj.get("content_block"), dict)
            else (obj.get("delta") if isinstance(obj.get("delta"), dict) else {})
        )
        blk_type = str(blk.get("type") or "").lower()
        if blk_type in ("text_delta", "text") and isinstance(blk.get("text"), str) and blk["text"]:
            content_chunks.append(blk["text"])
            return
        if blk_type == "image" and isinstance(blk.get("source"), dict):
            src = blk["source"]
            src_type = str(src.get("type") or "").lower()
            if src_type == "base64" and isinstance(src.get("data"), str) and src["data"].strip():
                result["final_images"].append(
                    {"b64": src["data"].strip(), "mime": str(src.get("media_type") or "image/png")}
                )
                return
            if src_type == "url" and isinstance(src.get("url"), str) and src["url"].strip():
                result["final_images"].append(_make_url_or_data_uri(src["url"], "sse.anthropic.image"))
                return

    # OpenAI Chat Completions deltas
    choices = obj.get("choices")
    if isinstance(choices, list):
        for ch in choices:
            if not isinstance(ch, dict):
                continue
            for key in ("delta", "message"):
                node = ch.get(key)
                if not isinstance(node, dict):
                    continue
                if isinstance(node.get("content"), str):
                    content_chunks.append(node["content"])
                elif isinstance(node.get("content"), list):
                    for part in node["content"]:
                        if isinstance(part, dict):
                            if part.get("type") == "text" and isinstance(part.get("text"), str) and part["text"]:
                                content_chunks.append(part["text"])
                            elif part.get("type") == "image_url":
                                iu_val = part.get("image_url")
                                if isinstance(iu_val, dict) and isinstance(iu_val.get("url"), str) and iu_val["url"].strip():
                                    result["final_images"].append(_make_url_or_data_uri(iu_val["url"], "sse.choices.image_url"))
                                elif isinstance(iu_val, str) and iu_val.strip():
                                    result["final_images"].append(_make_url_or_data_uri(iu_val, "sse.choices.image_url"))
                if isinstance(node.get("reasoning_content"), str):
                    reasoning_chunks.append(node["reasoning_content"])
                if isinstance(node.get("images"), list):
                    for im in node["images"]:
                        if isinstance(im, dict):
                            iu = im.get("image_url")
                            if isinstance(iu, dict) and isinstance(iu.get("url"), str) and iu["url"].strip():
                                result["final_images"].append(_make_url_or_data_uri(iu["url"], "sse.choices.images"))
                            elif isinstance(iu, str) and iu.strip():
                                result["final_images"].append(_make_url_or_data_uri(iu, "sse.choices.images"))
                            elif isinstance(im.get("url"), str) and im["url"].strip():
                                result["final_images"].append(_make_url_or_data_uri(im["url"], "sse.choices.images"))
                            elif isinstance(im.get("b64_json"), str) and im["b64_json"].strip():
                                result["final_images"].append({"b64": im["b64_json"].strip(), "mime": "image/png", "source": "sse.choices.images"})
                            elif isinstance(im.get("base64_json"), str) and im["base64_json"].strip():
                                result["final_images"].append({"b64": im["base64_json"].strip(), "mime": "image/png", "source": "sse.choices.images"})
                        elif isinstance(im, str) and im.strip():
                            result["final_images"].append(_make_url_or_data_uri(im, "sse.choices.images"))
                if isinstance(node.get("multi_mod_content"), list):
                    for mm in node["multi_mod_content"]:
                        if isinstance(mm, dict):
                            ind = mm.get("inline_data") or mm.get("inlineData")
                            if isinstance(ind, dict) and isinstance(ind.get("data"), str) and ind["data"].strip():
                                result["final_images"].append(
                                    {
                                        "b64": ind["data"].strip(),
                                        "mime": str(ind.get("mime_type") or ind.get("mimeType") or "image/png"),
                                        "source": "sse.choices.multi_mod_content",
                                    }
                                )

    # Gemini SSE chunk
    candidates = obj.get("candidates")
    if isinstance(candidates, list):
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            parts = (cand.get("content") or {}).get("parts") if isinstance(cand.get("content"), dict) else None
            if isinstance(parts, list):
                _extract_gemini_parts(parts, result["final_images"], result["thought_images"], content_chunks)

    # OpenAI Images/Media top-level `data[]` inside SSE frame
    data_list = obj.get("data")
    if isinstance(data_list, list):
        for entry in data_list:
            if not isinstance(entry, dict):
                continue
            raw_b64_primary = entry.get("b64_json")
            b64_val = raw_b64_primary.strip() if isinstance(raw_b64_primary, str) and raw_b64_primary.strip() else ""
            if not b64_val:
                raw_b64_alt = entry.get("base64_json")
                if isinstance(raw_b64_alt, str) and raw_b64_alt.strip():
                    b64_val = raw_b64_alt.strip()
            if b64_val:
                if media_kind == "video":
                    if b64_val.lower().startswith("data:video/"):
                        result["final_images"].append({"data_uri": b64_val, "source": "sse.data.b64_json"})
                else:
                    result["final_images"].append({"b64": b64_val, "mime": "image/png"})
                    continue
            if isinstance(entry.get("url"), str) and entry["url"].strip():
                result["final_images"].append(_make_url_or_data_uri(entry["url"], "sse.data.url"))

    # Anthropic Messages SSE image block
    if obj.get("type") == "image" and isinstance(obj.get("source"), dict):
        src = obj["source"]
        src_type = str(src.get("type") or "").lower()
        if src_type == "base64" and isinstance(src.get("data"), str) and src["data"].strip():
            result["final_images"].append({"b64": src["data"].strip(), "mime": str(src.get("media_type") or "image/png")})
        elif src_type == "url" and isinstance(src.get("url"), str) and src["url"].strip():
            result["final_images"].append(_make_url_or_data_uri(src["url"], "sse.anthropic.image"))


def _clean_extracted_url(raw_url: str) -> str:
    u = _unescape_url_entities((raw_url or "").strip()).replace("\\/", "/")
    # Strip trailing punctuation (ASCII + Chinese prose) and unmatched closing brackets/parens
    while u and (u[-1] in ".,;:!?'\"`" or u[-1] in _CN_TRAILING_PUNCT):
        u = u[:-1]
    while u:
        if u.endswith(")") and u.count(")") > u.count("("):
            u = u[:-1]
        elif u.endswith("]") and u.count("]") > u.count("["):
            u = u[:-1]
        elif u and (u[-1] in ".,;:!?'\"`" or u[-1] in _CN_TRAILING_PUNCT):
            u = u[:-1]
        else:
            break
    return u.strip()


def _extract_from_text(text: str, media_kind: str = "image") -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    if not text:
        return out

    # 1. Data URIs first (inline images/videos)
    for m in _DATA_URI_RE.finditer(text):
        mime = m.group("mime").lower()
        if media_kind == "image" and not mime.startswith("image/"):
            continue
        if media_kind == "video" and not mime.startswith("video/"):
            continue
        full = m.group(0)
        if full not in seen:
            seen.add(full)
            out.append({"data_uri": full, "mime": mime})

    # 2. HTML <video>, <source>, <img> (enforce media_kind & safe URL schemes)
    for m in _HTML_MEDIA_RE.finditer(text):
        tag = m.group("tag").lower()
        if media_kind == "video" and tag == "img":
            continue
        if media_kind == "image" and tag in ("video", "source"):
            continue
        u = _clean_extracted_url(m.group("url"))
        if not u or u in seen:
            continue
        u_low = u.lower()
        if u_low.startswith("data:"):
            if media_kind == "image" and not u_low.startswith("data:image/"):
                continue
            if media_kind == "video" and not u_low.startswith("data:video/"):
                continue
        elif not (u_low.startswith(("http://", "https://")) or u.startswith("/")):
            continue
        else:
            if media_kind == "video" and _url_looks_image(u) and not _url_looks_video(u):
                continue
            if media_kind == "image" and _url_looks_video(u) and not _url_looks_image(u):
                continue
        seen.add(u)
        out.append(_make_url_or_data_uri(u))

    # 3. Markdown images & links (skip ![alt](...) when extracting video URLs)
    if media_kind != "video":
        for m in _MD_IMG_RE.finditer(text):
            u = _clean_extracted_url(m.group("url"))
            u_low = u.lower()
            if (
                u
                and not u_low.startswith("data:")
                and (u_low.startswith(("http://", "https://")) or u.startswith("/"))
                and not (media_kind == "image" and _url_looks_video(u) and not _url_looks_image(u))
                and u not in seen
            ):
                seen.add(u)
                out.append({"url": u})
    for m in _MD_LINK_RE.finditer(text):
        u = _clean_extracted_url(m.group("url"))
        if not u or u in seen:
            continue
        if media_kind == "video" and (_url_looks_video(u) or _url_path_has_video_segment(u)):
            seen.add(u)
            out.append({"url": u})
        elif media_kind == "image" and _url_looks_image(u):
            seen.add(u)
            out.append({"url": u})

    # 4. Bare URLs fallback
    for m in _RAW_URL_RE.finditer(text):
        u = _clean_extracted_url(m.group(0))
        if not u or u in seen:
            continue
        if media_kind == "video" and _url_looks_video(u):
            seen.add(u)
            out.append({"url": u})
        elif media_kind == "image" and _url_looks_image(u):
            seen.add(u)
            out.append({"url": u})
    return out


_MAX_ZIP_ENTRIES = 32
_MAX_ZIP_ENTRY_BYTES = 30 * 1024 * 1024
_MAX_ZIP_TOTAL_BYTES = 60 * 1024 * 1024
_MAX_ZIP_IMAGE_PIXELS = 25_000_000
_MAX_ZIP_IMAGE_AXIS = 10_000


def _read_zip_entry_capped(zf: zipfile.ZipFile, info: zipfile.ZipInfo, entry_limit: int, total_remaining: int) -> bytes:
    """Stream-read a zip entry without trusting forgeable header `info.file_size`."""
    limit = min(entry_limit, total_remaining)
    if limit <= 0:
        raise ValueError("压缩包解压总大小超出安全上限（60 MB）。")
    chunks: list[bytes] = []
    read_bytes = 0
    with zf.open(info, "r") as zfp:
        while True:
            chunk = zfp.read(65536)
            if not chunk:
                break
            read_bytes += len(chunk)
            if read_bytes > entry_limit:
                raise ValueError("压缩包单个文件解压体积超过安全上限（30 MB），已拦截疑似压缩炸弹。")
            if read_bytes > total_remaining:
                raise ValueError("压缩包总解压体积超过安全上限（60 MB），已拦截疑似压缩炸弹。")
            chunks.append(chunk)
    return b"".join(chunks)


def _extract_zip_media(
    zip_bytes: bytes,
    *,
    media_kind: str = "image",
    warnings_out: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Safely extract images/video from NovelAI `201+ZIP` or composite Remove.bg `color.jpg + alpha.png`."""
    out: list[dict[str, Any]] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        entries: dict[str, bytes] = {}
        seen_norm_paths: set[str] = set()
        total_read = 0
        seen_entries = 0
        skipped_traversal = 0
        for info in zf.infolist():
            raw_name = info.filename
            if "\x00" in raw_name:
                raise ValueError("压缩包内包含非法文件名（空字符），已拦截。")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError("压缩包内包含符号链接，已拦截疑似越界读取攻击。")
            name = raw_name.replace("\\", "/")
            parts = name.split("/")
            seen_entries += 1
            if seen_entries > _MAX_ZIP_ENTRIES:
                raise ValueError(f"压缩包内文件数量超过安全上限（{_MAX_ZIP_ENTRIES} 个），已拦截。")
            if info.is_dir():
                continue
            if name.startswith("/") or ".." in parts or (len(name) >= 2 and name[1] == ":"):
                skipped_traversal += 1
                continue
            if "__proto__" in parts:
                raise ValueError("压缩包内包含非法路径片段（__proto__），已拦截。")
            norm_path = unicodedata.normalize("NFC", name).casefold()
            if norm_path in seen_norm_paths:
                raise ValueError("压缩包内存在重名或 Unicode 规范化冲突文件，已拦截。")
            seen_norm_paths.add(norm_path)
            data = _read_zip_entry_capped(zf, info, _MAX_ZIP_ENTRY_BYTES, _MAX_ZIP_TOTAL_BYTES - total_read)
            total_read += len(data)
            entries[name] = data

        if skipped_traversal and warnings_out is not None:
            warnings_out.append(f"已跳过压缩包中 {skipped_traversal} 个越界/绝对路径条目。")

        lower_map = {unicodedata.normalize("NFC", k.rsplit("/", 1)[-1]).casefold(): k for k in entries}
        # Remove.bg / ZeroBG / Cutout Labs split color + alpha composite
        if media_kind == "image" and "color.jpg" in lower_map and "alpha.png" in lower_map:
            color_bytes = entries[lower_map["color.jpg"]]
            alpha_bytes = entries[lower_map["alpha.png"]]
            allowed_fmt = ("JPEG", "PNG", "WEBP")
            with Image.open(io.BytesIO(color_bytes), formats=allowed_fmt) as c_im, Image.open(
                io.BytesIO(alpha_bytes), formats=allowed_fmt
            ) as a_im:
                if (
                    max(c_im.size) > _MAX_ZIP_IMAGE_AXIS
                    or c_im.width * c_im.height > _MAX_ZIP_IMAGE_PIXELS
                    or max(a_im.size) > _MAX_ZIP_IMAGE_AXIS
                    or a_im.width * a_im.height > _MAX_ZIP_IMAGE_PIXELS
                ):
                    raise ValueError("压缩包内图片像素超过安全上限，已拦截。")
                rgb = c_im.convert("RGB")
                alpha = a_im.convert("L")
                if alpha.size != rgb.size:
                    alpha = alpha.resize(rgb.size, Image.Resampling.LANCZOS)
                rgb.putalpha(alpha)
                buf = io.BytesIO()
                rgb.save(buf, format="PNG")
                out.append({"bytes": buf.getvalue(), "mime": "image/png", "source": "zip_alpha_composite"})
                return out

        allowed_kinds = ("mp4", "webm") if media_kind == "video" else ("png", "jpeg", "webp", "gif", "avif", "bmp", "heic")
        for name, data in entries.items():
            kind = sniff_magic_bytes(data)
            if kind in allowed_kinds:
                out.append({"bytes": data, "mime": f"{'video' if kind in ('mp4', 'webm') else 'image'}/{kind}", "source": f"zip:{name}"})
    return out


def _filter_and_classify_item(
    item: dict[str, Any],
    blacklist: InputFingerprintBlacklist | None,
    *,
    api_base: str = "",
) -> bool:
    if blacklist is None:
        return True
    if item.get("url"):
        if blacklist.is_blocked_url(str(item["url"]), api_base=api_base):
            return False
    if item.get("bytes"):
        if blacklist.is_blocked_bytes(item["bytes"]):
            return False
    if blacklist.sha256s and (item.get("b64") or item.get("data_uri")):
        try:
            raw_dec = decode_wild_base64(str(item.get("b64") or item.get("data_uri") or ""))
            if raw_dec and blacklist.is_blocked_bytes(raw_dec):
                return False
        except ValueError as exc:
            _log.debug("Skipping fingerprint check for non-base64 candidate: %s", exc)
    return True


_VIDEO_ONLY_KEYS: frozenset[str] = frozenset({"video_url", "video_urls", "motionmp4url", "video", "videos"})
_IMAGE_ONLY_KEYS: frozenset[str] = frozenset(
    {
        "image_url",
        "image_urls",
        "img_url",
        "image",
        "images",
        "image_base64",
        "base64_json",
        "b64_json",
        "bytesbase64encoded",
        "binary_data_base64",
        "resultimage",
        "output_images",
    }
)
_B64_FIELD_KEYS: frozenset[str] = frozenset(
    {"b64_json", "base64_json", "bytesbase64encoded", "binary_data_base64", "image_base64"}
)
_SINGLE_URL_KEYS: frozenset[str] = frozenset(
    {
        "url",
        "video_url",
        "image_url",
        "download_url",
        "resulturl",
        "result_url",
        "imageurl",
        "motionmp4url",
        "remote_url",
        "img_url",
        "uri",
        "gcsuri",
        "sample",
        "video",
        "resultimage",
        "file_url",
    }
)
_ARRAY_MEDIA_KEYS: frozenset[str] = frozenset(
    {"image_urls", "video_urls", "resulturls", "outputs", "output_images", "resultimage", "images", "videos"}
)


def _url_looks_video(u: str) -> bool:
    try:
        path_low = urllib.parse.urlsplit(u).path.lower()
    except ValueError:
        return False
    return path_low.endswith((".mp4", ".webm", ".mov", ".m3u8"))


def _url_looks_image(u: str) -> bool:
    try:
        path_low = urllib.parse.urlsplit(u).path.lower()
    except ValueError:
        return False
    return path_low.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif", ".bmp", ".heic"))


def _url_path_has_video_segment(u: str) -> bool:
    try:
        path_low = urllib.parse.urlsplit(u).path.lower()
    except ValueError:
        return False
    if _url_looks_image(u):
        return False
    return bool(re.search(r"(?:^|/)videos?(?:/|$)", path_low))


def _is_image_only_candidate(item: dict[str, Any]) -> bool:
    """Return True if an extracted item is clearly an image asset (not a video) for video-mode demotion."""
    mime = str(item.get("mime") or "").strip().lower()
    if mime.startswith("image/"):
        return True
    src = str(item.get("source") or "").strip().lower()
    if item.get("b64") and not mime.startswith("video/"):
        return True
    du = str(item.get("data_uri") or "").strip().lower()
    if du.startswith("data:image/"):
        return True
    u = str(item.get("url") or "").strip()
    if u:
        if _url_looks_image(u) and not _url_looks_video(u):
            return True
        if ("images" in src or "image_url" in src) and not _url_looks_video(u):
            return True
    return False


def _walk_json_media(
    obj: Any,
    primary: list[dict[str, Any]],
    auxiliary: list[dict[str, Any]],
    *,
    media_kind: str,
    depth: int = 0,
    is_aux: bool = False,
) -> None:
    if depth > 10:
        return
    if isinstance(obj, list):
        for elem in obj:
            _walk_json_media(elem, primary, auxiliary, media_kind=media_kind, depth=depth + 1, is_aux=is_aux)
        return
    if not isinstance(obj, dict):
        return

    for k, v in obj.items():
        k_low = str(k).lower()
        if k_low in _BLACKLIST_SUBTREES:
            continue
        is_key_aux = is_aux or (k_low in _AUX_MEDIA_KEYS)
        cross_kind_aux = (
            (media_kind == "video" and k_low in _IMAGE_ONLY_KEYS)
            or (media_kind == "image" and k_low in _VIDEO_ONLY_KEYS)
        )
        child_aux = is_key_aux or cross_kind_aux
        child_target = auxiliary if child_aux else primary

        def _pick_target_for_url(u: str) -> list[dict[str, Any]]:
            if child_aux:
                return auxiliary
            if media_kind == "video" and _url_looks_image(u) and not _url_looks_video(u):
                return auxiliary
            if media_kind == "image" and _url_looks_video(u) and not _url_looks_image(u):
                return auxiliary
            return primary

        if k_low in _AUX_MEDIA_KEYS and isinstance(v, str) and v.strip():
            u = _clean_extracted_url(v)
            u_low = u.lower()
            if u_low.startswith("data:"):
                auxiliary.append({"data_uri": u, "source": k})
            elif u_low.startswith(("http://", "https://")) or u.startswith("/"):
                auxiliary.append({"url": u, "source": k})
            continue

        if k_low in _B64_FIELD_KEYS:
            vals = v if isinstance(v, list) else [v]
            for s in vals:
                if isinstance(s, str) and len(s) > 32:
                    child_target.append({"b64": s, "source": k})
            continue
        if k_low == "image" and isinstance(v, str) and v.strip():
            s_val = _clean_extracted_url(v)
            s_low = s_val.lower()
            if s_low.startswith("data:"):
                _pick_target_for_url(s_val).append({"data_uri": s_val, "source": "image_data_uri"})
            elif s_low.startswith(("http://", "https://")) or s_val.startswith("/"):
                _pick_target_for_url(s_val).append({"url": s_val, "source": "image_url"})
            elif len(s_val) > 100:
                child_target.append({"b64": s_val, "source": "image_b64"})
            continue
        if k_low in _SINGLE_URL_KEYS and not (isinstance(v, list) and k_low in _ARRAY_MEDIA_KEYS):
            if isinstance(v, str) and v.strip():
                u = _clean_extracted_url(v)
                u_low = u.lower()
                tgt = _pick_target_for_url(u)
                if u_low.startswith("data:"):
                    tgt.append({"data_uri": u, "source": k})
                elif u_low.startswith(("http://", "https://")) or u.startswith("/"):
                    tgt.append({"url": u, "source": k})
                continue
            if isinstance(v, dict) and isinstance(v.get("url"), str) and v["url"].strip():
                u_item = _make_url_or_data_uri(v["url"], f"{k}.url")
                _pick_target_for_url(u_item.get("url") or u_item.get("data_uri") or "").append(u_item)
                continue
            if isinstance(v, (dict, list)):
                _walk_json_media(v, primary, auxiliary, media_kind=media_kind, depth=depth + 1, is_aux=child_aux)
            continue
        if k_low in _ARRAY_MEDIA_KEYS:
            if isinstance(v, list):
                for item in v:
                    if isinstance(item, str) and item.strip():
                        u = _clean_extracted_url(item)
                        u_low = u.lower()
                        if u_low.startswith("data:"):
                            _pick_target_for_url(u).append({"data_uri": u, "source": k})
                        elif u_low.startswith(("http://", "https://")) or u.startswith("/"):
                            _pick_target_for_url(u).append({"url": u, "source": k})
                        elif len(u) > 64:
                            child_target.append({"b64": u, "source": k})
                    elif isinstance(item, dict):
                        _walk_json_media(item, primary, auxiliary, media_kind=media_kind, depth=depth + 1, is_aux=child_aux)
            continue
        if isinstance(v, (dict, list)):
            _walk_json_media(v, primary, auxiliary, media_kind=media_kind, depth=depth + 1, is_aux=child_aux)


def extract_media_candidates(
    response_bytes: bytes,
    content_type: str,
    headers: dict[str, str] | None = None,
    *,
    status_code: int = 200,
    api_base: str = "",
    blacklist: InputFingerprintBlacklist | None = None,
    media_kind: str = "image",
) -> dict[str, Any]:
    """Run S0–S6 / P0–P7 universal media extraction decision tree."""
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    magic = sniff_magic_bytes(response_bytes)
    primary: list[dict[str, Any]] = []
    auxiliary: list[dict[str, Any]] = []
    preview_items: list[dict[str, Any]] = []
    thought_items: list[dict[str, Any]] = []
    warnings: list[str] = []
    task_id = ""
    raw_payload: Any = None

    # P0: Direct binary image / video / HLS / ZIP archive (trust magic bytes, never blindly trust Content-Type)
    if magic == "zip":
        try:
            for z_item in _extract_zip_media(response_bytes, media_kind=media_kind, warnings_out=warnings):
                if _filter_and_classify_item(z_item, blacklist, api_base=api_base):
                    primary.append(z_item)
        except RuntimeError as exc:
            err_l = str(exc).lower()
            if "encrypted" in err_l or "password" in err_l:
                raise RuntimeError("压缩包已加密，需要密码无法解压。") from exc
            raise
        except Image.DecompressionBombError as exc:
            raise RuntimeError(f"压缩包内图片触发解压炸弹安全上限：{exc}") from exc
        except (zipfile.BadZipFile, OSError, Image.UnidentifiedImageError, ValueError) as exc:
            msg = str(exc)
            msg_low = msg.lower()
            warnings.append(f"压缩包解压失败：{msg}")
            if any(
                kw in msg
                for kw in ("上限", "炸弹", "符号链接", "重名", "冲突", "规范化", "非法文件名", "非法路径", "加密", "密码")
            ) or "decompression bomb" in msg_low or "exceeds limit" in msg_low:
                raise RuntimeError(msg) from exc
        else:
            return {
                "carrier": "zip",
                "status_code": status_code,
                "items": primary,
                "auxiliary": auxiliary,
                "preview_items": preview_items,
                "thought_items": thought_items,
                "task_id": task_id,
                "payload": raw_payload,
                "warnings": warnings,
            }
    elif "application/zip" in ctype:
        # Upstream lied with Content-Type: application/zip on non-zip payload (e.g. JSON error body)
        warnings.append("响应头标记为压缩包但实际内容不是 ZIP，已改为按文本/JSON 提取错误信息。")

    if magic in ("png", "jpeg", "webp", "gif", "avif", "heic", "bmp") and media_kind == "image":
        cand = {"bytes": response_bytes, "mime": f"image/{magic}", "source": "direct_binary"}
        if _filter_and_classify_item(cand, blacklist, api_base=api_base):
            primary.append(cand)
        return {
            "carrier": "direct_binary_image",
            "status_code": status_code,
            "items": primary,
            "auxiliary": auxiliary,
            "preview_items": preview_items,
            "thought_items": thought_items,
            "task_id": task_id,
            "payload": raw_payload,
            "warnings": warnings,
        }

    if magic in ("mp4", "webm", "hls_m3u8") and media_kind == "video":
        cand = {"bytes": response_bytes, "mime": "application/vnd.apple.mpegurl" if magic == "hls_m3u8" else f"video/{magic}", "source": "direct_binary"}
        primary.append(cand)
        return {
            "carrier": f"direct_binary_{magic}",
            "status_code": status_code,
            "items": primary,
            "auxiliary": auxiliary,
            "preview_items": preview_items,
            "thought_items": thought_items,
            "task_id": task_id,
            "payload": raw_payload,
            "warnings": warnings,
        }

    text = _decode_bytes(response_bytes, content_type=content_type)

    # SSE / NDJSON / Gemini chunked JSON array
    if "event-stream" in ctype or "ndjson" in ctype or magic == "sse":
        parsed_sse = parse_sse_stream(text, media_kind=media_kind)
        preview_items.extend(parsed_sse["preview_images"])
        thought_items.extend(parsed_sse["thought_images"])
        for it in parsed_sse["final_images"]:
            if not _filter_and_classify_item(it, blacklist, api_base=api_base):
                continue
            if media_kind == "video" and _is_image_only_candidate(it):
                auxiliary.append(it)
            else:
                primary.append(it)
        for it in _extract_from_text(parsed_sse["content_text"], media_kind=media_kind):
            if _filter_and_classify_item(it, blacklist, api_base=api_base):
                primary.append(it)
        # P7: reasoning_content fallback ONLY if no primary item was found
        if not primary and parsed_sse["reasoning_text"]:
            for it in _extract_from_text(parsed_sse["reasoning_text"], media_kind=media_kind):
                if _filter_and_classify_item(it, blacklist, api_base=api_base):
                    primary.append(it)
        # Fallback if a raw `data:<media>;base64,...` body was served with an SSE Content-Type
        if (
            not primary
            and not auxiliary
            and not preview_items
            and not thought_items
            and not parsed_sse["errors"]
            and re.match(r"data:(?:image|video)/[a-z0-9.+/-]+;base64,", text.lstrip(), flags=re.IGNORECASE)
        ):
            for it in _extract_from_text(text, media_kind=media_kind):
                if _filter_and_classify_item(it, blacklist, api_base=api_base):
                    primary.append(it)
        return {
            "carrier": "sse",
            "status_code": status_code,
            "items": primary,
            "auxiliary": auxiliary,
            "preview_items": preview_items,
            "thought_items": thought_items,
            "errors": parsed_sse["errors"],
            "task_id": task_id,
            "payload": parsed_sse,
            "warnings": warnings,
        }

    # Try JSON parsing (including nested JSON string unwrapping like Kie `resultJson`)
    if magic == "json" or "json" in ctype or text.lstrip().startswith(("{", "[")):
        try:
            raw_payload = unwrap_nested_json(json.loads(text), max_depth=3)
        except (ValueError, RecursionError):
            raw_payload = None

    if isinstance(raw_payload, list) and raw_payload and any(
        isinstance(x, dict) and ("candidates" in x or bool(x.get("error"))) for x in raw_payload
    ):
        parsed_arr = parse_sse_stream(text, media_kind=media_kind)
        thought_items.extend(parsed_arr["thought_images"])
        for it in parsed_arr["final_images"]:
            if not _filter_and_classify_item(it, blacklist, api_base=api_base):
                continue
            if media_kind == "video" and _is_image_only_candidate(it):
                auxiliary.append(it)
            else:
                primary.append(it)
        if not primary and parsed_arr["content_text"]:
            for it in _extract_from_text(parsed_arr["content_text"], media_kind=media_kind):
                if _filter_and_classify_item(it, blacklist, api_base=api_base):
                    primary.append(it)
        if not primary:
            non_cand_payload = [
                x for x in raw_payload if not (isinstance(x, dict) and "candidates" in x)
            ]
            if non_cand_payload:
                walked_pri: list[dict[str, Any]] = []
                walked_aux: list[dict[str, Any]] = []
                _walk_json_media(non_cand_payload, walked_pri, walked_aux, media_kind=media_kind)
                for it in walked_pri:
                    if not _filter_and_classify_item(it, blacklist, api_base=api_base):
                        continue
                    if media_kind == "video" and _is_image_only_candidate(it):
                        auxiliary.append(it)
                    else:
                        primary.append(it)
                for it in walked_aux:
                    if _filter_and_classify_item(it, blacklist, api_base=api_base):
                        auxiliary.append(it)
        return {
            "carrier": "gemini_json_array_stream",
            "status_code": status_code,
            "items": primary,
            "auxiliary": auxiliary,
            "preview_items": preview_items,
            "thought_items": thought_items,
            "errors": parsed_arr["errors"],
            "task_id": task_id,
            "payload": raw_payload,
            "warnings": warnings,
        }

    def _add_primary(item: dict[str, Any]) -> bool:
        if _filter_and_classify_item(item, blacklist, api_base=api_base):
            primary.append(item)
            return True
        return False

    def _add_choice_media(item: dict[str, Any]) -> None:
        if not _filter_and_classify_item(item, blacklist, api_base=api_base):
            return
        if media_kind == "video" and _is_image_only_candidate(item):
            auxiliary.append(item)
        else:
            primary.append(item)

    if isinstance(raw_payload, dict):
        # Task ID hints: prioritize explicit `task_id` across top-level/data/output before generic `id`/`name`
        def _valid_tid(val: Any) -> str:
            if isinstance(val, (str, int)) and not isinstance(val, bool):
                s = str(val).strip()
                if s:
                    return s
            return ""

        data_sub = raw_payload.get("data") if isinstance(raw_payload.get("data"), dict) else None
        out_sub = raw_payload.get("output") if isinstance(raw_payload.get("output"), dict) else None

        explicit_tids: list[str] = []
        for container in (raw_payload, data_sub, out_sub):
            if isinstance(container, dict):
                cand = _valid_tid(container.get("task_id"))
                if cand and not cand.lower().startswith("chatcmpl-"):
                    explicit_tids.append(cand)
        if explicit_tids:
            task_id = explicit_tids[0]
        else:
            fallback_tids: list[str] = []
            for container in (raw_payload, data_sub, out_sub):
                if isinstance(container, dict):
                    for k in ("id", "generation_id"):
                        cand = _valid_tid(container.get(k))
                        if cand:
                            fallback_tids.append(cand)
            non_chatcmpl = [c for c in fallback_tids if not c.lower().startswith("chatcmpl-")]
            if non_chatcmpl:
                task_id = non_chatcmpl[0]
            else:
                is_error_envelope = bool(raw_payload.get("error")) or (
                    ("message" in raw_payload or "msg" in raw_payload)
                    and not any(k in raw_payload for k in ("data", "output", "candidates", "choices", "done"))
                )
                name_cand = "" if is_error_envelope else _valid_tid(raw_payload.get("name"))
                if name_cand:
                    task_id = name_cand
                elif fallback_tids:
                    task_id = fallback_tids[0]

        # P1: Strong-typed OpenAI / Responses / Gemini / OpenRouter / MiniMax / AiHubMix fields
        if isinstance(raw_payload.get("data"), list):
            for entry in raw_payload["data"]:
                if not isinstance(entry, dict):
                    continue
                raw_b64_primary = entry.get("b64_json")
                b64_s = raw_b64_primary.strip() if isinstance(raw_b64_primary, str) and raw_b64_primary.strip() else ""
                b64_src = "data.b64_json"
                if not b64_s:
                    raw_b64_alt = entry.get("base64_json")
                    if isinstance(raw_b64_alt, str) and raw_b64_alt.strip():
                        b64_s = raw_b64_alt.strip()
                        b64_src = "data.base64_json"
                entry_type = str(entry.get("type") or entry.get("mime_type") or entry.get("mimeType") or "").strip().lower()
                if b64_s:
                    if media_kind == "video":
                        # Filter pure image b64_json in video mode; only accept explicit video data URIs
                        if b64_s.lower().startswith("data:video/"):
                            _add_primary({"data_uri": b64_s, "source": b64_src})
                    else:
                        if _add_primary({"b64": b64_s, "source": b64_src}):
                            continue
                raw_u_node = entry.get("url")
                if isinstance(raw_u_node, str) and raw_u_node.strip():
                    u = _clean_extracted_url(raw_u_node)
                    item = {"data_uri": u} if u.lower().startswith("data:") else {"url": u}
                    item["source"] = "data.url"
                    is_img_entry = (
                        u.lower().startswith("data:image/")
                        or entry_type.startswith("image")
                        or entry_type in ("poster", "thumbnail", "thumb", "cover", "preview")
                        or (_url_looks_image(u) and not _url_looks_video(u))
                    )
                    if media_kind == "video" and is_img_entry:
                        if _filter_and_classify_item(item, blacklist, api_base=api_base):
                            auxiliary.append(item)
                    else:
                        _add_primary(item)
        elif isinstance(raw_payload.get("data"), dict) and media_kind != "video":
            img_b64_node = raw_payload["data"].get("image_base64")
            b64_vals = img_b64_node if isinstance(img_b64_node, list) else ([img_b64_node] if isinstance(img_b64_node, str) else [])
            for s in b64_vals:
                if isinstance(s, str) and len(s.strip()) > 32:
                    s_clean = s.strip()
                    if s_clean.lower().startswith("data:"):
                        _add_primary({"data_uri": _clean_extracted_url(s_clean), "source": "data.image_base64"})
                    else:
                        _add_primary({"b64": s_clean, "source": "data.image_base64"})

        if isinstance(raw_payload.get("output"), list):
            for it in _extract_responses_output_items(raw_payload["output"], media_kind=media_kind):
                _add_choice_media(it)

        if isinstance(raw_payload.get("candidates"), list):
            text_buf: list[str] = []
            for cand in raw_payload["candidates"]:
                if isinstance(cand, dict):
                    parts = (cand.get("content") or {}).get("parts") if isinstance(cand.get("content"), dict) else None
                    if isinstance(parts, list):
                        img_tmp: list[dict[str, str]] = []
                        _extract_gemini_parts(parts, img_tmp, thought_items, text_buf)
                        for it in img_tmp:
                            _add_choice_media(it)
            if not primary and text_buf:
                for it in _extract_from_text("\n".join(text_buf), media_kind=media_kind):
                    _add_choice_media(it)

        if isinstance(raw_payload.get("choices"), list):
            reasoning_buf: list[str] = []
            content_buf: list[str] = []
            for ch in raw_payload["choices"]:
                if not isinstance(ch, dict):
                    continue
                msg = ch.get("message") or ch.get("delta") or {}
                if not isinstance(msg, dict):
                    continue
                if isinstance(msg.get("images"), list):
                    for im in msg["images"]:
                        if isinstance(im, dict):
                            iu = im.get("image_url")
                            if isinstance(iu, dict) and isinstance(iu.get("url"), str) and iu["url"].strip():
                                _add_choice_media(_make_url_or_data_uri(iu["url"], "choices.images"))
                            elif isinstance(iu, str) and iu.strip():
                                _add_choice_media(_make_url_or_data_uri(iu, "choices.images"))
                            elif isinstance(im.get("url"), str) and im["url"].strip():
                                _add_choice_media(_make_url_or_data_uri(im["url"], "choices.images"))
                            elif isinstance(im.get("b64_json"), str) and im["b64_json"].strip():
                                _add_choice_media({"b64": im["b64_json"], "mime": "image/png", "source": "choices.images.b64_json"})
                            elif isinstance(im.get("base64_json"), str) and im["base64_json"].strip():
                                _add_choice_media({"b64": im["base64_json"], "mime": "image/png", "source": "choices.images.base64_json"})
                        elif isinstance(im, str) and im.strip():
                            _add_choice_media(_make_url_or_data_uri(im, "choices.images"))
                if isinstance(msg.get("multi_mod_content"), list):
                    for mm in msg["multi_mod_content"]:
                        if isinstance(mm, dict):
                            ind = mm.get("inline_data") or mm.get("inlineData")
                            if isinstance(ind, dict) and isinstance(ind.get("data"), str) and ind["data"].strip():
                                _add_choice_media(
                                    {
                                        "b64": ind["data"],
                                        "mime": str(ind.get("mime_type") or ind.get("mimeType") or "image/png"),
                                        "source": "choices.multi_mod_content",
                                    }
                                )
                if isinstance(msg.get("content"), str):
                    content_buf.append(msg["content"])
                elif isinstance(msg.get("content"), list):
                    for p in msg["content"]:
                        if isinstance(p, dict):
                            if p.get("type") == "text" and isinstance(p.get("text"), str) and p["text"]:
                                content_buf.append(p["text"])
                            elif p.get("type") == "image_url":
                                iu_val = p.get("image_url")
                                if isinstance(iu_val, dict) and isinstance(iu_val.get("url"), str) and iu_val["url"].strip():
                                    _add_choice_media(_make_url_or_data_uri(iu_val["url"], "choices.content.image_url"))
                                elif isinstance(iu_val, str) and iu_val.strip():
                                    _add_choice_media(_make_url_or_data_uri(iu_val, "choices.content.image_url"))
                if isinstance(msg.get("reasoning_content"), str):
                    reasoning_buf.append(msg["reasoning_content"])

            if not primary and content_buf:
                for it in _extract_from_text("\n".join(content_buf), media_kind=media_kind):
                    _add_primary(it)
            if not primary and reasoning_buf:
                for it in _extract_from_text("\n".join(reasoning_buf), media_kind=media_kind):
                    _add_primary(it)

        # P2–P3 & P6: Vendor whitelist + pruned recursive DFS (Kie resultJson already unwrapped!)
        if not primary:
            walk_p: list[dict[str, Any]] = []
            walk_aux: list[dict[str, Any]] = []
            _walk_json_media(raw_payload, walk_p, walk_aux, media_kind=media_kind)
            for it in walk_p:
                _add_primary(it)
            seen_aux = {str(a.get("url") or a.get("data_uri") or a.get("b64") or "") for a in auxiliary}
            for it in walk_aux:
                if _filter_and_classify_item(it, blacklist, api_base=api_base):
                    aux_key = str(it.get("url") or it.get("data_uri") or it.get("b64") or "")
                    if not aux_key or aux_key not in seen_aux:
                        if aux_key:
                            seen_aux.add(aux_key)
                        auxiliary.append(it)

        return {
            "carrier": "json",
            "status_code": status_code,
            "items": primary,
            "auxiliary": auxiliary,
            "preview_items": preview_items,
            "thought_items": thought_items,
            "task_id": task_id,
            "payload": raw_payload,
            "warnings": warnings,
        }
    elif isinstance(raw_payload, list):
        walk_p: list[dict[str, Any]] = []
        walk_aux: list[dict[str, Any]] = []
        _walk_json_media(raw_payload, walk_p, walk_aux, media_kind=media_kind)
        for it in walk_p:
            _add_primary(it)
        for it in walk_aux:
            if _filter_and_classify_item(it, blacklist, api_base=api_base):
                auxiliary.append(it)
        if not primary:
            for elem in raw_payload:
                if isinstance(elem, str) and elem.strip():
                    u = _clean_extracted_url(elem)
                    u_low = u.lower()
                    if u_low.startswith("data:") or u_low.startswith(("http://", "https://")) or u.startswith("/"):
                        _add_choice_media(_make_url_or_data_uri(u, "json_array"))
        return {
            "carrier": "json",
            "status_code": status_code,
            "items": primary,
            "auxiliary": auxiliary,
            "preview_items": preview_items,
            "thought_items": thought_items,
            "task_id": task_id,
            "payload": raw_payload,
            "warnings": warnings,
        }

    # Fallback text / Markdown response
    for it in _extract_from_text(text, media_kind=media_kind):
        if _filter_and_classify_item(it, blacklist, api_base=api_base):
            primary.append(it)
    return {
        "carrier": "text",
        "status_code": status_code,
        "items": primary,
        "auxiliary": auxiliary,
        "preview_items": preview_items,
        "thought_items": thought_items,
        "task_id": task_id,
        "payload": raw_payload,
        "warnings": warnings,
    }


def normalize_float_image_to_l(im: Image.Image) -> Image.Image:
    """Convert a 32-bit float ('F') image safely to 8-bit 'L', handling [0,1], HDR >255, and NaN/Inf."""
    lo_f, hi_f = im.getextrema()
    if not (math.isfinite(lo_f) and math.isfinite(hi_f)):
        sample = im if (im.width * im.height) <= 262_144 else im.resize((256, 256), Image.Resampling.NEAREST)
        arr = array.array("f")
        arr.frombytes(sample.tobytes())
        lo_fin = math.inf
        hi_fin = -math.inf
        for v in arr:
            if math.isfinite(v):
                if v < lo_fin:
                    lo_fin = v
                if v > hi_fin:
                    hi_fin = v
        if math.isfinite(lo_fin) and math.isfinite(hi_fin):
            lo_f, hi_f = lo_fin, hi_fin
    if math.isfinite(lo_f) and math.isfinite(hi_f):
        if -1.0 <= lo_f and hi_f <= 1.0:
            im_l = im.point(lambda v: v * 255.0).convert("L")
        elif hi_f > 255.0:
            span = max(1e-6, hi_f - min(0.0, lo_f))
            off = -min(0.0, lo_f)
            sc = 255.0 / span
            im_l = im.point(lambda v, sc=sc, off=off: (v + off) * sc).convert("L")
        else:
            im_l = im.convert("L")
    else:
        im_l = im.convert("L")
    im_l.info.pop("transparency", None)
    return im_l


def convert_int16_to_i(im: Image.Image) -> Image.Image:
    """Convert 16-bit integer modes (including Pillow 12+ ``I;16N``) to 32-bit ``I`` without 8-bit clamping.

    In Pillow 12.x, ``Image.convert("I")`` on ``I;16N`` falls back through ``getmodebase("I;16N") == "L"``
    and silently clamps values > 255 to 255. Re-wrapping raw native-endian bytes as ``I;16L`` / ``I;16B``
    preserves the full 0..65535 range.
    """
    if im.mode == "I":
        return im
    if im.mode == "I;16N":
        explicit_mode = "I;16L" if sys.byteorder == "little" else "I;16B"
        im = Image.frombytes(explicit_mode, im.size, im.tobytes())
    return im.convert("I")


def inspect_image_quality(
    raw_bytes: bytes,
    *,
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    requested_min_side: int = 0,
) -> dict[str, Any]:
    """Quality sentinel catching Pollinations 1.3 MB placeholder, safety black/blur frames & 2K->1K downgrade."""
    warnings: list[str] = []
    hdrs_low = {str(k).lower(): str(v) for k, v in (dict(headers).items() if headers else ())}

    # 1. Pollinations.ai rate-limit static placeholder MD5
    md5_hex = hashlib.md5(raw_bytes).hexdigest()
    if md5_hex == POLLINATIONS_RATE_LIMIT_MD5:
        return {
            "ok": False,
            "reason": "检测到免费接口返回的限流占位提示图（Pollinations 1.3 MB 静态图），已拦截未入库。",
            "code": "rate_limit_placeholder",
            "warnings": warnings,
        }

    # 2. Header / payload safety rejections
    for fr_key in ("finish-reason", "x-finish-reason"):
        fr_val = hdrs_low.get(fr_key, "").strip().upper()
        if fr_val in ("CONTENT_FILTERED", "SAFETY", "BLOCKED"):
            return {
                "ok": False,
                "reason": f"平台触发内容安全审核并返回了过滤图（{fr_key}: {fr_val}），已拦截。",
                "code": "content_filtered",
                "warnings": warnings,
            }

    if isinstance(payload, dict):
        nsfw_flags = payload.get("has_nsfw_concepts")
        if isinstance(nsfw_flags, list) and any(bool(x) for x in nsfw_flags):
            return {
                "ok": False,
                "reason": "生成结果触发内容审查（has_nsfw_concepts），平台可能返回了纯黑占位图，已拦截。",
                "code": "nsfw_filtered",
                "warnings": warnings,
            }
        # Gemini IMAGE_SAFETY / Veo raiMediaFilteredReasons
        if isinstance(payload.get("candidates"), list):
            blocked_reasons = GEMINI_BLOCKED_FINISH_REASONS
            has_valid_cand_img = False
            for c in payload["candidates"]:
                if not isinstance(c, dict):
                    continue
                if str(c.get("finishReason") or "").strip().upper() in blocked_reasons:
                    continue
                parts = (c.get("content") or {}).get("parts") if isinstance(c.get("content"), dict) else None
                if isinstance(parts, list):
                    for part in parts:
                        if not isinstance(part, dict) or _is_truthy_flag(part.get("thought")):
                            continue
                        inline = part.get("inlineData") or part.get("inline_data")
                        if isinstance(inline, dict) and isinstance(inline.get("data"), str) and inline["data"].strip():
                            mime = str(inline.get("mimeType") or inline.get("mime_type") or "image/png").strip().lower()
                            mime_base = mime.split(";", 1)[0].strip()
                            if mime_base.startswith("image/") and "svg" not in mime_base:
                                has_valid_cand_img = True
                                break
                if has_valid_cand_img:
                    break
            if not has_valid_cand_img:
                for c in payload["candidates"]:
                    if isinstance(c, dict) and str(c.get("finishReason") or "").strip().upper() in blocked_reasons:
                        return {
                            "ok": False,
                            "reason": f"Gemini 触发审核或未返回图片（{c.get('finishReason')}）。",
                            "code": "image_safety",
                            "warnings": warnings,
                        }
        rai_reasons = payload.get("raiMediaFilteredReasons")
        if rai_reasons:
            return {
                "ok": False,
                "reason": f"生成结果被平台安全策略过滤：{rai_reasons}",
                "code": "rai_filtered",
                "warnings": warnings,
            }
        # Jimeng / free-api 1006 / 5000 silent 2K->1K hint (top-level or nested data.code)
        nested_data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        err_code = ""
        for cand_code in (payload.get("code"), payload.get("ret"), nested_data.get("code"), nested_data.get("ret")):
            if cand_code is None or isinstance(cand_code, bool):
                continue
            s_code = str(cand_code).strip()
            if s_code and s_code != "0":
                err_code = s_code
                break
        if err_code in ("1006", "5000"):
            warnings.append("检测到上游积分不足提示码（1006/5000），平台可能已静默降低成图分辨率。")

    # 3. Inspect actual pixel variance (composite Alpha/transparency onto WHITE so black-line stickers never false-trigger!)
    def _frame_lum_stats(frame: Image.Image) -> tuple[float, float]:
        if frame.mode in ("I;16", "I;16L", "I;16B", "I;16N", "I"):
            trans_val = frame.info.get("transparency")
            if isinstance(trans_val, (bytes, bytearray)) and len(trans_val) == 2:
                byte_order = "little" if frame.mode == "I;16L" else (sys.byteorder if frame.mode == "I;16N" else "big")
                trans_val = int.from_bytes(trans_val, byte_order)
            im_i = convert_int16_to_i(frame)
            _lo, hi = im_i.getextrema()
            scale = (1.0 / 256.0) if hi > 255 else 1.0
            im_l = im_i.point(lambda v, sc=scale: v * sc).convert("L")
            if isinstance(trans_val, int) and not isinstance(trans_val, bool):
                pos = im_i.point(lambda v, tv=trans_val: v - tv).convert("L")
                neg = im_i.point(lambda v, tv=trans_val: tv - v).convert("L")
                alpha_mask = ImageChops.lighter(pos, neg).point(lambda d: 0 if d == 0 else 255)
                im_l = Image.composite(im_l, Image.new("L", im_l.size, 255), alpha_mask)
            im_l.info.pop("transparency", None)
            rgb = im_l.convert("RGB")
        elif frame.mode == "F":
            rgb = normalize_float_image_to_l(frame).convert("RGB")
        elif frame.mode == "La":
            rgba = frame.convert("LA").convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb = Image.alpha_composite(bg, rgba).convert("RGB")
        elif frame.mode in ("RGBA", "LA", "PA", "RGBa") or "transparency" in frame.info:
            rgba = frame.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb = Image.alpha_composite(bg, rgba).convert("RGB")
        else:
            rgb = frame.convert("RGB")
        stat = ImageStat.Stat(rgb)
        return (sum(stat.mean) / 3.0, sum(stat.stddev) / 3.0)

    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            w, h = im.size
            if max(w, h) > 10_000 or (w * h) > 25_000_000:
                return {
                    "ok": False,
                    "reason": "云端返回的图片分辨率超过安全上限。",
                    "code": "pixel_limit",
                    "warnings": warnings,
                }
            mean_lum, std_lum = _frame_lum_stats(im)
            if mean_lum < 2.0 and std_lum < 1.0:
                is_non_black = False
                n_frames = int(getattr(im, "n_frames", 1) or 1)
                if bool(getattr(im, "is_animated", False)) and n_frames > 1:
                    for frame_idx in dict.fromkeys((n_frames // 2, n_frames - 1)):
                        if frame_idx > 0:
                            im.seek(frame_idx)
                            fm, fs = _frame_lum_stats(im)
                            if not (fm < 2.0 and fs < 1.0):
                                is_non_black = True
                                break
                if not is_non_black:
                    return {
                        "ok": False,
                        "reason": "检测到纯黑占位图（可能是内容审核拦截后的黑图废片），已拦截。",
                        "code": "black_frame",
                        "warnings": warnings,
                    }
            if requested_min_side > 0 and max(w, h) < int(requested_min_side * 0.8):
                warnings.append(
                    f"实际成图分辨率（{w}x{h}）低于请求规格（长边预期≥{requested_min_side}），平台可能已静默降低画质。"
                )
    except Image.DecompressionBombError:
        return {
            "ok": False,
            "reason": "云端返回的图片分辨率或解压像素超过安全上限。",
            "code": "pixel_limit",
            "warnings": warnings,
        }
    except (Image.UnidentifiedImageError, OSError, SyntaxError, ValueError):
        return {
            "ok": False,
            "reason": "云端返回的图片数据损坏或无法识别。",
            "code": "corrupt_image",
            "warnings": warnings,
        }

    return {"ok": True, "reason": "", "code": "ok", "warnings": warnings}
