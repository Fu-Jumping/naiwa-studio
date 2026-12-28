"""Universal media response extraction pipeline (S0–S6 / P0–P7), state machine & quality sentinel.

Handles 18 non-standard carriers, 12 SSE quirks, 48+ JSON field paths, 7 conflicting numeric
status systems (including `duomiapi` `2=failed/3=succeeded`), 79+ textual status strings,
ZIP/Alpha archives, and anti-false-positive safeguards (input fingerprint blacklist,
Pollinations 1.3 MB placeholder MD5, Jimeng 2K->1K silent downgrade, safety black/blur frames).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import html
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any

from PIL import Image, ImageStat

POLLINATIONS_RATE_LIMIT_MD5 = "2090a5dc21c32952cbf8496339752bd1"

_DATA_URI_RE = re.compile(
    r"data:(?P<mime>[a-z0-9.+/-]+);base64,(?P<data>[A-Za-z0-9+/=_\-\r\n]+)",
    re.IGNORECASE,
)
_MD_IMG_RE = re.compile(r"!\[[^\]]*\]\((?P<url>[^)\s]+(?:\([^)]*\)[^)\s]*)*)(?:\s+\"[^\"]*\")?\)", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\((?P<url>https?://[^)\s]+)\)", re.IGNORECASE)
_HTML_MEDIA_RE = re.compile(
    r"<(?:video|source|img)\b[^>]*?\bsrc\s*=\s*[\"'](?P<url>[^\"']+)[\"']",
    re.IGNORECASE,
)
_RAW_URL_RE = re.compile(r"https?://[^\s\"'<>\\]+", re.IGNORECASE)

# Subtrees to skip completely during recursive extraction to prevent echoing inputs as outputs
_BLACKLIST_SUBTREES: frozenset[str] = frozenset(
    {
        "prompt",
        "orig_prompt",
        "revised_prompt",
        "negative_prompt",
        "input",
        "params",
        "parameters",
        "messages",
        "request",
        "reference_images",
        "input_references",
        "init_image",
        "first_frame",
        "first_frame_url",
        "first_frame_image",
        "last_frame_image",
        "end_frame_image",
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
    }
)
_MODERATED_TEXTS: frozenset[str] = frozenset(
    {
        "request moderated",
        "content moderated",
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
        "task not found",
    }
)


@dataclass
class InputFingerprintBlacklist:
    """Tracks input reference URLs and image SHA-256 digests so echoed inputs are never returned as outputs."""

    urls: set[str] = field(default_factory=set)
    paths: set[str] = field(default_factory=set)
    sha256s: set[str] = field(default_factory=set)

    def add_url(self, url: str) -> None:
        import urllib.parse

        clean = html.unescape((url or "").strip())
        if not clean:
            return
        self.urls.add(clean)
        # Strip ONLY temporary signing/expiry query params while preserving asset identifiers (e.g. ?filename=, ?id=)
        parts = urllib.parse.urlsplit(clean)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        try:
            port = parts.port
        except ValueError:
            port = None
        default_port = 443 if scheme == "https" else (80 if scheme == "http" else None)
        netloc = f"{host}:{port}" if (port and port != default_port) else host
        kept_q = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if not (
                k.lower() in ("sig", "signature", "expires", "token", "auth", "policy", "key-pair-id", "ossaccesskeyid", "googleaccessid")
                or k.lower().startswith(("x-amz-", "x-oss-", "x-goog-", "x-cos-", "x-obs-"))
            )
        ]
        kept_q.sort()
        canonical = urllib.parse.urlunsplit((scheme, netloc, parts.path, urllib.parse.urlencode(kept_q), ""))
        if canonical:
            self.paths.add(canonical)

    def add_bytes(self, raw: bytes) -> None:
        if raw:
            self.sha256s.add(hashlib.sha256(raw).hexdigest())

    def add_prompt_urls(self, prompt: str) -> None:
        for m in _RAW_URL_RE.finditer(prompt or ""):
            self.add_url(m.group(0).rstrip(".,;:!?)"))

    def is_blocked_url(self, url: str) -> bool:
        import urllib.parse

        clean = html.unescape((url or "").strip())
        if not clean:
            return True
        if clean in self.urls:
            return True
        parts = urllib.parse.urlsplit(clean)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        try:
            port = parts.port
        except ValueError:
            port = None
        default_port = 443 if scheme == "https" else (80 if scheme == "http" else None)
        netloc = f"{host}:{port}" if (port and port != default_port) else host
        kept_q = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if not (
                k.lower() in ("sig", "signature", "expires", "token", "auth", "policy", "key-pair-id", "ossaccesskeyid", "googleaccessid")
                or k.lower().startswith(("x-amz-", "x-oss-", "x-goog-", "x-cos-", "x-obs-"))
            )
        ]
        kept_q.sort()
        canonical = urllib.parse.urlunsplit((scheme, netloc, parts.path, urllib.parse.urlencode(kept_q), ""))
        return bool(canonical and canonical in self.paths)

    def is_blocked_bytes(self, raw: bytes) -> bool:
        if not raw:
            return True
        return hashlib.sha256(raw).hexdigest() in self.sha256s


def sniff_magic_bytes(data: bytes) -> str:
    """Identify true binary/text container type from leading bytes (never trust Content-Type alone)."""
    if not data:
        return "unknown"
    head = data[:64]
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
    if head.startswith(b"PK\x03\x04"):
        return "zip"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12].lower()
        compat = head[16:64].lower()
        if brand in (b"avif", b"avis") or b"avif" in compat or b"avis" in compat:
            return "avif"
        if brand in (b"heic", b"heix", b"hevc", b"mif1", b"msf1") or b"heic" in compat:
            return "heic"
        return "mp4"
    stripped = head.lstrip(b"\xef\xbb\xbf \t\r\n")
    low = stripped.lower()
    if stripped.startswith(b"#EXTM3U"):
        return "hls_m3u8"
    if low.startswith(b"<svg") or (low.startswith(b"<?xml") and b"<svg" in data[:512].lower()):
        return "svg"
    if low.startswith((b"<!doctype html", b"<html")):
        return "html"
    if low.startswith((b"<?xml", b"<error")):
        return "xml"
    if low.startswith((b"data:", b"event:", b":")):
        return "sse"
    if low.startswith((b"{", b"[")):
        return "json"
    return "unknown"


def decode_wild_base64(raw: str) -> bytes:
    """Decode wild base64 variants (data URI prefix, newlines, URL-safe, missing padding, `\\/`)."""
    if not raw or not isinstance(raw, str):
        raise ValueError("空的 Base64 图片数据")
    clean = raw.strip().strip('"').strip("'").replace("\\/", "/")
    if "," in clean and clean.lower().startswith("data:"):
        clean = clean.split(",", 1)[1]
    clean = re.sub(r"\s+", "", clean)
    clean = clean.replace("-", "+").replace("_", "/")
    rem = len(clean) % 4
    if rem == 1:
        raise ValueError("无效的 Base64 长度（余 1）")
    if rem:
        clean += "=" * (4 - rem)
    try:
        return base64.b64decode(clean, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError(f"Base64 解码失败：{exc}") from exc


def unwrap_nested_json(obj: Any, max_depth: int = 3, _tree_depth: int = 12) -> Any:
    """Recursively parse embedded JSON strings (e.g. Kie.ai `data.resultJson`) separating tree vs unwrap depth."""
    if max_depth <= 0 or _tree_depth <= 0:
        return obj
    if isinstance(obj, dict):
        return {k: unwrap_nested_json(v, max_depth, _tree_depth - 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [unwrap_nested_json(v, max_depth, _tree_depth - 1) for v in obj]
    if isinstance(obj, str):
        s = obj.strip()
        if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
            if len(s) <= 2_000_000:
                try:
                    parsed = json.loads(s)
                    return unwrap_nested_json(parsed, max_depth - 1, _tree_depth - 1)
                except ValueError:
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


def normalize_status_text(
    raw_status: Any,
    payload: dict[str, Any] | None = None,
    *,
    numeric_domain: str = "",
) -> str:
    """Normalize 79+ raw text/boolean/numeric task statuses to 6 canonical states."""
    if raw_status is not None and not isinstance(raw_status, bool):
        if numeric_domain:
            num_mapped = resolve_numeric_status(numeric_domain, raw_status)
            if num_mapped is not None:
                return num_mapped
        s = re.sub(r"[\s\-]+", "_", str(raw_status).strip().lower())
        if s:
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

    if isinstance(payload, dict) and payload.get("done") is True:
        if payload.get("error"):
            return "failed"
        return "succeeded"
    if isinstance(payload, dict) and payload.get("done") is False:
        return "running"

    if raw_status is None:
        return "unknown"
    if isinstance(raw_status, bool):
        return "succeeded" if raw_status else "running"
    return "unknown"


def _strip_embedded_sse_comments(json_text: str) -> str:
    """Remove `: keep-alive` or `: OPENROUTER PROCESSING` lines injected mid-line inside huge JSON."""
    cleaned = re.sub(r"\r?\n\s*:[^\r\n]*\r?\n", "", json_text)
    cleaned = re.sub(r":\s*(?:keep-alive|OPENROUTER PROCESSING|ping)\s*\r?\n?", "", cleaned, flags=re.IGNORECASE)
    return cleaned


def _extract_gemini_parts(
    parts: list[Any],
    final_images: list[dict[str, str]],
    thought_images: list[dict[str, str]],
    content_chunks: list[str],
) -> None:
    for part in parts:
        if not isinstance(part, dict):
            continue
        is_thought = bool(part.get("thought") is True)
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


def parse_sse_stream(raw_text_or_lines: str | bytes | list[str]) -> dict[str, Any]:
    """Parse SSE / NDJSON / Gemini JSON-array streams with keep-alive repair & draft/thought isolation."""
    if isinstance(raw_text_or_lines, bytes):
        text = raw_text_or_lines.decode("utf-8", errors="replace")
    elif isinstance(raw_text_or_lines, list):
        text = "\n".join(raw_text_or_lines)
    else:
        text = raw_text_or_lines or ""

    text = text.replace("\r\n", "\n").replace("\r", "\n")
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
    if stripped_all.startswith("[") and stripped_all.endswith("]") and "data:" not in stripped_all[:64]:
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
                        )
                result["content_text"] = "".join(content_chunks)
                result["reasoning_text"] = "".join(reasoning_chunks)
                result["done"] = True
                return result
        except ValueError:
            pass

    # Reconstruct `data:` payloads while tolerating `: keep-alive` injected mid-JSON
    current_event = ""
    pending_data: list[str] = []

    def _flush_pending() -> None:
        nonlocal pending_data, current_event
        if not pending_data:
            current_event = ""
            return
        joined = "\n".join(pending_data).strip()
        ev_name = current_event
        pending_data = []
        current_event = ""
        if not joined:
            return
        if joined == "[DONE]":
            result["done"] = True
            return
        obj: Any = None
        try:
            obj = json.loads(joined)
        except ValueError:
            repaired = _strip_embedded_sse_comments(joined)
            try:
                obj = json.loads(repaired)
            except ValueError:
                compact = _strip_embedded_sse_comments("".join(pending_data)) if pending_data else repaired.replace("\n", "")
                try:
                    obj = json.loads(compact)
                except ValueError:
                    # Fallback on joined with newlines stripped (mid-string `: keep-alive` splice repair)
                    try:
                        obj = json.loads(repaired.replace("\n", ""))
                    except ValueError:
                        if ev_name == "error":
                            result["errors"].append(joined[:240])
                        return
        if isinstance(obj, dict):
            _ingest_sse_json(obj, ev_name, result, content_chunks, reasoning_chunks)

    def _make_url_or_data_uri_item(val: Any, source: str = "") -> dict[str, Any]:
        u = _clean_extracted_url(str(val or ""))
        item: dict[str, Any] = {"data_uri": u} if u.lower().startswith("data:") else {"url": u}
        if source:
            item["source"] = source
        return item

    def _json_brace_balance(s: str) -> int:
        depth = 0
        in_str = False
        esc = False
        for ch in s:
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
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
        return depth

    lines = text.split("\n")
    in_unclosed_json = False
    for raw_line in lines:
        line = raw_line
        # Detect inline `: keep-alive` spliced right into a `data:` Base64 line
        if line.startswith("data:"):
            val = line[5:]
            if val.startswith(" "):
                val = val[1:]
            # Handle inline `: keep-alive` suffix appended without newline (or mid-base64)
            val = re.sub(r":\s*(?:keep-alive|OPENROUTER PROCESSING)\s*$", "", val, flags=re.IGNORECASE)
            val = re.sub(r":\s*keep-alive", "", val, flags=re.IGNORECASE)
            trimmed_v = val.strip()
            # If a brand-new complete JSON frame arrives while previous frame was broken, drop broken frame cleanly
            if in_unclosed_json and trimmed_v.startswith("{") and _json_brace_balance(trimmed_v) == 0:
                pending_data = []
                in_unclosed_json = False
            elif pending_data and not in_unclosed_json:
                _flush_pending()
            pending_data.append(val)
            if pending_data:
                joined_now = "\n".join(pending_data).strip()
                if joined_now.startswith("{"):
                    in_unclosed_json = _json_brace_balance(joined_now) > 0
                else:
                    in_unclosed_json = False
            continue

        if line.startswith(":"):
            # Comment / heartbeat line — ignore without breaking an unclosed JSON payload!
            continue

        if in_unclosed_json and line.strip():
            pending_data.append(line)
            joined_now = "\n".join(pending_data).strip()
            if _json_brace_balance(joined_now) <= 0:
                in_unclosed_json = False
                _flush_pending()
            continue

        if line.startswith("event:"):
            if pending_data and not in_unclosed_json:
                _flush_pending()
            current_event = line[6:].strip().lower()
            continue

        if not line.strip():
            if pending_data:
                # Reset broken/unclosed frame on blank SSE event delimiter so next event isn't poisoned
                in_unclosed_json = False
                _flush_pending()
            continue

        # NDJSON fallback line (raw JSON object without `data:` prefix)
        if line.lstrip().startswith("{") and line.rstrip().endswith("}"):
            if pending_data:
                _flush_pending()
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    _ingest_sse_json(obj, "", result, content_chunks, reasoning_chunks)
            except ValueError:
                pass

    _flush_pending()
    result["content_text"] = "".join(content_chunks)
    result["reasoning_text"] = "".join(reasoning_chunks)
    return result


def _make_url_or_data_uri(val: Any, source: str = "") -> dict[str, Any]:
    u = _clean_extracted_url(str(val or ""))
    item: dict[str, Any] = {"data_uri": u} if u.lower().startswith("data:") else {"url": u}
    if source:
        item["source"] = source
    return item


def _ingest_sse_json(
    obj: dict[str, Any],
    ev_name: str,
    result: dict[str, Any],
    content_chunks: list[str],
    reasoning_chunks: list[str],
) -> None:
    if ev_name == "error" or obj.get("error"):
        err = obj.get("error")
        if isinstance(err, dict):
            result["errors"].append(str(err.get("message") or err))
        else:
            result["errors"].append(str(err or obj.get("message") or "SSE 错误"))
        return

    obj_type = str(obj.get("type") or ev_name or "").lower()
    # OpenAI Responses / Images SSE preview vs final isolation
    if "partial_image" in obj_type or obj.get("partial_image_b64"):
        if obj.get("partial_image_b64"):
            result["preview_images"].append({"b64": str(obj["partial_image_b64"]), "mime": "image/png"})
        return
    if ("image_generation" in obj_type or "image_edit" in obj_type) and obj_type.endswith(".completed"):
        if obj.get("b64_json"):
            result["final_images"].append({"b64": str(obj["b64_json"]), "mime": "image/png"})
        elif obj.get("result"):
            result["final_images"].append({"b64": str(obj["result"]), "mime": "image/png"})
        return
    # OpenAI Responses `response.output_item.done` carrying an `image_generation_call`
    if obj_type == "response.output_item.done" and isinstance(obj.get("item"), dict):
        it = obj["item"]
        if it.get("type") == "image_generation_call" and it.get("result"):
            result["final_images"].append({"b64": str(it["result"]), "mime": "image/png"})
            return
    # Anthropic `content_block_start` / `content_block_delta` image block
    if obj_type in ("content_block_start", "content_block_delta"):
        blk = obj.get("content_block") if isinstance(obj.get("content_block"), dict) else (obj.get("delta") if isinstance(obj.get("delta"), dict) else {})
        if blk.get("type") == "image" and isinstance(blk.get("source"), dict):
            src = blk["source"]
            if src.get("type") == "base64" and src.get("data"):
                result["final_images"].append({"b64": str(src["data"]), "mime": str(src.get("media_type") or "image/png")})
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
                            if part.get("type") == "text" and part.get("text"):
                                content_chunks.append(str(part["text"]))
                            elif part.get("type") == "image_url" and isinstance(part.get("image_url"), dict):
                                u = part["image_url"].get("url")
                                if u:
                                    result["final_images"].append(_make_url_or_data_uri(u))
                if isinstance(node.get("reasoning_content"), str):
                    reasoning_chunks.append(node["reasoning_content"])
                if isinstance(node.get("images"), list):
                    for im in node["images"]:
                        if isinstance(im, dict):
                            iu = im.get("image_url")
                            if isinstance(iu, dict) and iu.get("url"):
                                result["final_images"].append(_make_url_or_data_uri(iu["url"]))
                            elif im.get("url"):
                                result["final_images"].append(_make_url_or_data_uri(im["url"]))
                            elif im.get("b64_json"):
                                result["final_images"].append({"b64": str(im["b64_json"]), "mime": "image/png"})
                if isinstance(node.get("multi_mod_content"), list):
                    for mm in node["multi_mod_content"]:
                        if isinstance(mm, dict) and isinstance(mm.get("inline_data"), dict):
                            ind = mm["inline_data"]
                            if ind.get("data"):
                                result["final_images"].append(
                                    {"b64": str(ind["data"]), "mime": str(ind.get("mime_type") or "image/png")}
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

    # Anthropic Messages SSE image block
    if obj.get("type") == "image" and isinstance(obj.get("source"), dict):
        src = obj["source"]
        if src.get("type") == "base64" and src.get("data"):
            result["final_images"].append({"b64": str(src["data"]), "mime": str(src.get("media_type") or "image/png")})


def _clean_extracted_url(raw_url: str) -> str:
    u = html.unescape((raw_url or "").strip()).replace("\\/", "/")
    # Strip trailing unmatched closing parens/punctuation from Markdown/prose
    while u and u[-1] in ".,;:!?'\"":
        u = u[:-1]
    while u.endswith(")") and u.count(")") > u.count("("):
        u = u[:-1]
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

    # 2. HTML <video>, <source>, <img> (for video, skip <img> tags so covers/posters never overwrite MP4)
    for m in _HTML_MEDIA_RE.finditer(text):
        tag_txt = m.group(0).lstrip().lower()
        if media_kind == "video" and tag_txt.startswith("<img"):
            continue
        u = _clean_extracted_url(m.group("url"))
        if u and u not in seen:
            seen.add(u)
            out.append(_make_url_or_data_uri(u))

    # 3. Markdown images & links (skip ![alt](...) when extracting video URLs)
    if media_kind != "video":
        for m in _MD_IMG_RE.finditer(text):
            u = _clean_extracted_url(m.group("url"))
            if u and not u.startswith("data:") and u not in seen:
                seen.add(u)
                out.append({"url": u})
    for m in _MD_LINK_RE.finditer(text):
        u = _clean_extracted_url(m.group("url"))
        if not u or u in seen:
            continue
        low = u.lower()
        if media_kind == "video" and any(ext in low for ext in (".mp4", ".webm", ".mov", ".m3u8", "/video")):
            seen.add(u)
            out.append({"url": u})
        elif media_kind == "image" and any(ext in low for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif")):
            seen.add(u)
            out.append({"url": u})

    # 4. Bare URLs fallback
    for m in _RAW_URL_RE.finditer(text):
        u = _clean_extracted_url(m.group(0))
        if not u or u in seen:
            continue
        low = u.lower()
        if media_kind == "video" and any(ext in low for ext in (".mp4", ".webm", ".mov", ".m3u8")):
            seen.add(u)
            out.append({"url": u})
        elif media_kind == "image" and any(ext in low for ext in (".png", ".jpg", ".jpeg", ".webp", ".avif")):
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


def _extract_zip_media(zip_bytes: bytes, *, media_kind: str = "image") -> list[dict[str, Any]]:
    """Safely extract images/video from NovelAI `201+ZIP` or composite Remove.bg `color.jpg + alpha.png`."""
    out: list[dict[str, Any]] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        entries: dict[str, bytes] = {}
        total_read = 0
        seen_entries = 0
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if info.is_dir() or name.startswith("/") or ".." in name.split("/"):
                continue
            if len(name) >= 2 and name[1] == ":":
                continue
            seen_entries += 1
            if seen_entries > _MAX_ZIP_ENTRIES:
                raise ValueError(f"压缩包内文件数量超过安全上限（{_MAX_ZIP_ENTRIES} 个），已拦截。")
            data = _read_zip_entry_capped(zf, info, _MAX_ZIP_ENTRY_BYTES, _MAX_ZIP_TOTAL_BYTES - total_read)
            total_read += len(data)
            entries[name] = data

        lower_map = {k.lower().rsplit("/", 1)[-1]: k for k in entries}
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

        allowed_kinds = ("mp4", "webm") if media_kind == "video" else ("png", "jpeg", "webp", "gif", "avif")
        for name, data in entries.items():
            kind = sniff_magic_bytes(data)
            if kind in allowed_kinds:
                out.append({"bytes": data, "mime": f"{'video' if kind in ('mp4', 'webm') else 'image'}/{kind}", "source": f"zip:{name}"})
    return out


def _filter_and_classify_item(
    item: dict[str, Any],
    blacklist: InputFingerprintBlacklist | None,
) -> bool:
    if blacklist is None:
        return True
    if item.get("url"):
        if blacklist.is_blocked_url(str(item["url"])):
            return False
    if item.get("bytes"):
        if blacklist.is_blocked_bytes(item["bytes"]):
            return False
    if item.get("b64") or item.get("data_uri"):
        try:
            raw_dec = decode_wild_base64(str(item.get("b64") or item.get("data_uri") or ""))
            if raw_dec and blacklist.is_blocked_bytes(raw_dec):
                return False
        except Exception:
            pass
    return True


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

    target = auxiliary if is_aux else primary
    for k, v in obj.items():
        k_low = str(k).lower()
        if k_low in _BLACKLIST_SUBTREES:
            continue
        child_aux = is_aux or (k_low in _AUX_MEDIA_KEYS)
        child_target = auxiliary if child_aux else primary

        if k_low in ("b64_json", "bytesbase64encoded", "binary_data_base64"):
            vals = v if isinstance(v, list) else [v]
            for s in vals:
                if isinstance(s, str) and len(s) > 32:
                    child_target.append({"b64": s, "source": k})
            continue
        if k_low == "image" and isinstance(v, str) and v.strip():
            s_val = _clean_extracted_url(v)
            if s_val.startswith("data:"):
                child_target.append({"data_uri": s_val, "source": "image_data_uri"})
            elif s_val.startswith(("http://", "https://", "/")):
                child_target.append({"url": s_val, "source": "image_url"})
            elif len(s_val) > 100:
                child_target.append({"b64": s_val, "source": "image_b64"})
            continue
        if k_low in (
            "url", "video_url", "image_url", "download_url", "resulturl", "imageurl",
            "motionmp4url", "remote_url", "img_url", "uri", "gcsuri", "sample",
            "video", "resultimage", "file_url",
        ):
            if isinstance(v, str) and v.strip():
                u = _clean_extracted_url(v)
                if u.startswith("data:"):
                    child_target.append({"data_uri": u, "source": k})
                elif u.startswith(("http://", "https://", "/")):
                    child_target.append({"url": u, "source": k})
            elif isinstance(v, dict) and isinstance(v.get("url"), str):
                child_target.append(_make_url_or_data_uri(v["url"], f"{k}.url"))
            continue
        if k_low in ("image_urls", "resulturls", "outputs", "output_images", "resultimage"):
            if isinstance(v, list):
                for item in v:
                    if isinstance(item, str) and item.strip():
                        u = _clean_extracted_url(item)
                        if u.startswith("data:"):
                            child_target.append({"data_uri": u, "source": k})
                        elif u.startswith(("http://", "https://", "/")):
                            child_target.append({"url": u, "source": k})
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
            for z_item in _extract_zip_media(response_bytes, media_kind=media_kind):
                if _filter_and_classify_item(z_item, blacklist):
                    primary.append(z_item)
        except (zipfile.BadZipFile, OSError, Image.UnidentifiedImageError, ValueError) as exc:
            warnings.append(f"压缩包解压失败：{exc}")
            # If it's a bomb/size limit error, propagate clearly instead of silently swallowing
            if "上限" in str(exc) or "炸弹" in str(exc):
                raise RuntimeError(str(exc)) from exc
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
        if _filter_and_classify_item(cand, blacklist):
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

    text = response_bytes.decode("utf-8", errors="replace")

    # SSE / NDJSON / Gemini chunked JSON array
    if "event-stream" in ctype or "ndjson" in ctype or magic == "sse":
        parsed_sse = parse_sse_stream(text)
        preview_items.extend(parsed_sse["preview_images"])
        thought_items.extend(parsed_sse["thought_images"])
        for it in parsed_sse["final_images"]:
            if _filter_and_classify_item(it, blacklist):
                primary.append(it)
        for it in _extract_from_text(parsed_sse["content_text"], media_kind=media_kind):
            if _filter_and_classify_item(it, blacklist):
                primary.append(it)
        # P7: reasoning_content fallback ONLY if no primary item was found
        if not primary and parsed_sse["reasoning_text"]:
            for it in _extract_from_text(parsed_sse["reasoning_text"], media_kind=media_kind):
                if _filter_and_classify_item(it, blacklist):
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
        except ValueError:
            raw_payload = None

    if isinstance(raw_payload, list) and raw_payload and all(isinstance(x, dict) and "candidates" in x for x in raw_payload):
        parsed_arr = parse_sse_stream(text)
        thought_items.extend(parsed_arr["thought_images"])
        for it in parsed_arr["final_images"]:
            if _filter_and_classify_item(it, blacklist):
                primary.append(it)
        return {
            "carrier": "gemini_json_array_stream",
            "status_code": status_code,
            "items": primary,
            "auxiliary": auxiliary,
            "preview_items": preview_items,
            "thought_items": thought_items,
            "task_id": task_id,
            "payload": raw_payload,
            "warnings": warnings,
        }

    if isinstance(raw_payload, dict):
        # Task ID hints
        for k in ("task_id", "id", "generation_id", "name"):
            if raw_payload.get(k) and isinstance(raw_payload.get(k), (str, int)):
                task_id = str(raw_payload[k]).strip()
                break
        if not task_id and isinstance(raw_payload.get("data"), dict):
            for k in ("task_id", "id", "generation_id"):
                if raw_payload["data"].get(k):
                    task_id = str(raw_payload["data"][k]).strip()
                    break
        if not task_id and isinstance(raw_payload.get("output"), dict) and raw_payload["output"].get("task_id"):
            task_id = str(raw_payload["output"]["task_id"]).strip()

        # P1: Strong-typed OpenAI / Responses / Gemini / OpenRouter fields
        if isinstance(raw_payload.get("data"), list):
            for entry in raw_payload["data"]:
                if isinstance(entry, dict):
                    if entry.get("b64_json"):
                        primary.append({"b64": str(entry["b64_json"]), "source": "data.b64_json"})
                    elif entry.get("url"):
                        u = _clean_extracted_url(str(entry["url"]))
                        item = {"data_uri": u} if u.startswith("data:") else {"url": u}
                        item["source"] = "data.url"
                        if _filter_and_classify_item(item, blacklist):
                            primary.append(item)

        if isinstance(raw_payload.get("output"), list):
            for out_node in raw_payload["output"]:
                if isinstance(out_node, dict) and out_node.get("type") == "image_generation_call" and out_node.get("result"):
                    primary.append({"b64": str(out_node["result"]), "source": "output.image_generation_call"})
                elif isinstance(out_node, str) and out_node.startswith(("http://", "https://")):
                    primary.append({"url": _clean_extracted_url(out_node), "source": "output[]"})

        if isinstance(raw_payload.get("candidates"), list):
            text_buf: list[str] = []
            for cand in raw_payload["candidates"]:
                if isinstance(cand, dict):
                    parts = (cand.get("content") or {}).get("parts") if isinstance(cand.get("content"), dict) else None
                    if isinstance(parts, list):
                        img_tmp: list[dict[str, str]] = []
                        _extract_gemini_parts(parts, img_tmp, thought_items, text_buf)
                        primary.extend(img_tmp)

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
                            if isinstance(iu, dict) and iu.get("url"):
                                primary.append(_make_url_or_data_uri(iu["url"]))
                            elif im.get("url"):
                                primary.append(_make_url_or_data_uri(im["url"]))
                if isinstance(msg.get("content"), str):
                    content_buf.append(msg["content"])
                elif isinstance(msg.get("content"), list):
                    for p in msg["content"]:
                        if isinstance(p, dict):
                            if p.get("type") == "text" and p.get("text"):
                                content_buf.append(str(p["text"]))
                            elif p.get("type") == "image_url" and isinstance(p.get("image_url"), dict) and p["image_url"].get("url"):
                                primary.append(_make_url_or_data_uri(p["image_url"]["url"], "choices.content.image_url"))
                if isinstance(msg.get("reasoning_content"), str):
                    reasoning_buf.append(msg["reasoning_content"])

            if not primary and content_buf:
                for it in _extract_from_text("".join(content_buf), media_kind=media_kind):
                    if _filter_and_classify_item(it, blacklist):
                        primary.append(it)
            if not primary and reasoning_buf:
                for it in _extract_from_text("".join(reasoning_buf), media_kind=media_kind):
                    if _filter_and_classify_item(it, blacklist):
                        primary.append(it)

        # P2–P3 & P6: Vendor whitelist + pruned recursive DFS (Kie resultJson already unwrapped!)
        if not primary:
            walk_p: list[dict[str, Any]] = []
            walk_aux: list[dict[str, Any]] = []
            _walk_json_media(raw_payload, walk_p, walk_aux, media_kind=media_kind)
            for it in walk_p:
                if _filter_and_classify_item(it, blacklist):
                    primary.append(it)
            for it in walk_aux:
                if _filter_and_classify_item(it, blacklist):
                    auxiliary.append(it)

        # Enforce input fingerprint blacklist uniformly across ALL primary JSON branches (incl. b64/inlineData)
        primary = [it for it in primary if _filter_and_classify_item(it, blacklist)]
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
        if _filter_and_classify_item(it, blacklist):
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
    if hdrs_low.get("finish-reason", "").strip().upper() == "CONTENT_FILTERED":
        return {
            "ok": False,
            "reason": "平台触发内容安全审核并返回了过滤图（finish-reason: CONTENT_FILTERED），已拦截。",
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
            for c in payload["candidates"]:
                if isinstance(c, dict) and str(c.get("finishReason") or "").upper() in (
                    "IMAGE_SAFETY",
                    "PROHIBITED_CONTENT",
                    "NO_IMAGE",
                    "SAFETY",
                ):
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
        # Jimeng / free-api 1006 / 5000 silent 2K->1K hint
        err_code = str(payload.get("code") or payload.get("ret") or "")
        if err_code in ("1006", "5000"):
            warnings.append("检测到上游积分不足提示码（1006/5000），平台可能已静默降低成图分辨率。")

    # 3. Inspect actual pixel variance (composite Alpha onto WHITE so black-line stickers never false-trigger!)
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
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                rgb = Image.alpha_composite(bg, rgba).convert("RGB")
            else:
                rgb = im.convert("RGB")
            stat = ImageStat.Stat(rgb)
            mean_lum = sum(stat.mean) / 3.0
            std_lum = sum(stat.stddev) / 3.0
            if mean_lum < 2.0 and std_lum < 1.0:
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
    except Exception:
        pass

    return {"ok": True, "reason": "", "code": "ok", "warnings": warnings}
