"""Safe cloud media downloading, URL sanitization, Range resume, magic-bytes verification & atomic writes."""

from __future__ import annotations

import codecs
import inspect
import io
import json
import math
import os
import re
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable

from PIL import Image, ImageChops, ImageOps

from app import cloud_http as _cloud_http
from app.cloud_http import (
    DEFAULT_USER_AGENT,
    is_loopback_host,
    is_private_lan_ip,
    normalized_origin_key,
    resolve_request_targets,
    resolve_safe_public_ips,
    safe_http_stream,
    should_use_proxy,
    strip_sensitive_headers,
    validate_target_url,
)
from app.cloud_parsers import _unescape_url_entities, convert_int16_to_i, normalize_float_image_to_l, sniff_magic_bytes

_ORIG_RESOLVE_SAFE_PUBLIC_IPS = resolve_safe_public_ips

MAX_CLOUD_IMAGE_BYTES = 30 * 1024 * 1024
MAX_CLOUD_VIDEO_BYTES = 300 * 1024 * 1024
MAX_CLOUD_PIXELS = 25_000_000
MAX_CLOUD_AXIS = 10_000

ProgressCb = Callable[[int, int, str], None]

_SIGNED_QUERY_MARKERS = (
    "signature=",
    "x-amz-signature=",
    "ossaccesskeyid=",
    "sig=",
    "hm=",
    "expires=",
    "x-goog-signature=",
)
_REJECTED_CTYPES = ("text/html", "application/json", "application/xml", "text/xml", "image/svg+xml", "text/svg")
_REDIRECT_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_FALLBACK_SENSITIVE_HEADERS_LOWER: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "x-goog-api-key",
        "api-key",
        "apikey",
        "xi-api-key",
        "x-fal-key",
        "x-auth-token",
        "x-dashscope-api-key",
        "x-api-secret",
        "x-secret-key",
        "private-token",
        "cf-access-client-id",
        "cf-access-client-secret",
        "cookie",
        "cookie2",
        "referer",
        "origin",
        "x-key",
        "mj-api-secret",
    }
)
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_MAX_HTTP_INT_DIGITS = 20
_CD_FILENAME_STAR_RE = re.compile(
    r"""(?:^|;)\s*filename\*\s*=\s*([A-Za-z0-9._-]+)'[^']*'([^;\r\n]+)""",
    re.IGNORECASE,
)
_CD_FILENAME_RE = re.compile(r"""(?:^|;)\s*filename\s*=\s*(?:"([^"]*)"|([^;\r\n]+))""", re.IGNORECASE)
_WIN_RESERVED_DEVICE_NAMES: frozenset[str] = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)
_WIN_FORBIDDEN_FILENAME_RE = re.compile(r'[\x00-\x1f\x7f<>:"|?*]+')
_EMPTY_ORIGIN_KEY = ("", "", 0)
_BUDGET_LOCK = threading.Lock()
_PILLOW_DECODERS_LOCK = threading.Lock()
_PILLOW_DECODERS_READY = False
_NON_RETRYABLE_SECURITY_HINTS = (
    "安全校验",
    "安全限制",
    "内网",
    "非法地址",
    "回环",
    "元数据",
    "降级",
    "已拦截",
    "只允许 http",
    "端口 0",
    "锚点片段",
    "内嵌账号密码",
    "反斜杠",
    "控制字符",
    "格式或端口无效",
    "非法 IP",
    "主机名不合法",
)


def _is_link_or_junction(path: Path | os.PathLike[str] | str) -> bool:
    """Return True if `path` is a symlink or a Windows NTFS directory junction."""
    s = os.fspath(path)
    try:
        if os.path.islink(s):
            return True
    except OSError:
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        try:
            if isjunction(s):
                return True
        except OSError:
            return True
    return False


def _has_junction_or_unc_ancestor(path: Path) -> bool:
    """Return True if `path` or any ancestor is a symlink, NTFS junction, or UNC path."""
    raw_s = str(path)
    if raw_s.startswith(("\\\\", "//")):
        return True
    cur = path if path.is_absolute() else path.absolute()
    for _ in range(64):
        s = str(cur)
        if s.startswith(("\\\\", "//")):
            return True
        if _is_link_or_junction(cur):
            return True
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


def _validate_safe_write_target(dst: Path, tmp_path: Path | None = None) -> None:
    if str(dst).startswith(("\\\\", "//")) or _has_junction_or_unc_ancestor(dst.parent):
        raise RuntimeError("安全限制：目标保存路径包含符号链接、目录联接或网络共享路径，已拒绝写入。")
    if _is_link_or_junction(dst):
        raise RuntimeError("安全限制：目标保存文件是符号链接或目录联接，已拒绝覆盖。")
    if tmp_path is not None and _is_link_or_junction(tmp_path):
        raise RuntimeError("安全限制：临时保存文件是符号链接或目录联接，已拒绝写入。")


def _safe_unlink_temp(tmp_path: Path) -> None:
    try:
        if not _is_link_or_junction(tmp_path):
            tmp_path.unlink(missing_ok=True)
    except OSError:
        pass


def _open_temp_binary_file(tmp_path: Path, *, append_mode: bool = False):
    if _is_link_or_junction(tmp_path) or _has_junction_or_unc_ancestor(tmp_path.parent):
        raise RuntimeError("安全限制：临时保存路径包含符号链接、目录联接或网络共享路径，已拒绝写入。")
    flags = os.O_WRONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    if append_mode:
        flags |= os.O_APPEND
        fd = os.open(os.fspath(tmp_path), flags)
        mode = "ab"
    else:
        flags |= os.O_CREAT | os.O_EXCL
        fd = os.open(os.fspath(tmp_path), flags, 0o600)
        mode = "wb"
    try:
        return os.fdopen(fd, mode)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _strip_cross_origin_headers(headers: dict[str, str]) -> dict[str, str]:
    """Strip all auth/cookie/referer/origin headers on cross-origin redirect (works even before cloud_http updates)."""
    cleaned = strip_sensitive_headers(headers)
    shared_sens = getattr(_cloud_http, "SENSITIVE_HEADERS_LOWER", None)
    blocked = _FALLBACK_SENSITIVE_HEADERS_LOWER | (frozenset(shared_sens) if shared_sens else frozenset())
    out: dict[str, str] = {}
    for k, v in cleaned.items():
        k_low = str(k).lower()
        if (
            k_low in blocked
            or k_low.endswith("api-key")
            or k_low.endswith("-api-secret")
            or k_low.endswith("-auth-token")
            or k_low.endswith("-access-token")
        ):
            continue
        out[k] = v
    return out


def parse_content_disposition_filename(header_value: str) -> str:
    """Parse RFC 5987 `filename*=` or plain `filename=` from Content-Disposition and strip path components."""
    raw = (header_value or "").strip()
    if not raw:
        return ""
    candidate = ""
    m_star = _CD_FILENAME_STAR_RE.search(raw)
    if m_star:
        charset = m_star.group(1).strip().lower() or "utf-8"
        encoded = m_star.group(2).strip().strip('"')
        safe_cs = "utf-8"
        try:
            canon = codecs.lookup(charset).name.lower()
            if canon in _cloud_http._SAFE_HTTP_CHARSETS or charset in _cloud_http._SAFE_HTTP_CHARSETS:
                safe_cs = canon
        except LookupError:
            safe_cs = "utf-8"
        try:
            candidate = urllib.parse.unquote(encoded, encoding=safe_cs, errors="replace")
        except (LookupError, UnicodeError):
            candidate = urllib.parse.unquote(encoded, encoding="utf-8", errors="replace")
    else:
        m = _CD_FILENAME_RE.search(raw)
        if m:
            candidate = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
    if not candidate:
        return ""
    candidate = candidate.replace("\x00", "").replace("\\", "/").rsplit("/", 1)[-1]
    candidate = _WIN_FORBIDDEN_FILENAME_RE.sub("", candidate).strip(" \t\r\n.")
    if candidate in ("", ".", ".."):
        return ""
    stem = candidate.split(".", 1)[0].strip().lower()
    if stem in _WIN_RESERVED_DEVICE_NAMES:
        candidate = f"_{candidate}"
    return candidate


def _header_get_ci(headers: Any, key: str) -> str:
    if not headers:
        return ""
    if hasattr(headers, "get"):
        val = headers.get(key)
        if val is not None:
            return str(val)
    key_low = key.lower()
    if hasattr(headers, "items"):
        for hk, hv in headers.items():
            if str(hk).lower() == key_low and hv is not None:
                return str(hv)
    return ""


def _parse_retry_after_capped(raw_value: str, *, max_wait: float = 5.0) -> float:
    s = (raw_value or "").strip()
    if not s:
        return 0.0
    fn = getattr(_cloud_http, "parse_retry_after", None)
    if callable(fn):
        parsed = fn(s)
        if parsed is None:
            return 0.0
        try:
            val = float(parsed)
        except (TypeError, ValueError):
            return 0.0
        if math.isfinite(val) and val > 0:
            return min(max_wait, val)
        return 0.0
    try:
        val = float(s)
        if not math.isfinite(val) or val <= 0:
            return 0.0
        return min(max_wait, val)
    except ValueError:
        return 0.0


def _read_bounded_error_prefix(resp: Any, max_bytes: int = 65536) -> bytes:
    """Read up to `max_bytes` from a streaming or mocked HTTP response without unbounded buffering."""
    try:
        cached = getattr(resp, "_content", None)
        if isinstance(cached, (bytes, bytearray)):
            return bytes(cached)[:max_bytes]
    except Exception:
        pass
    iter_fn = getattr(resp, "iter_content", None)
    if callable(iter_fn):
        buf = bytearray()
        try:
            for chunk in iter_fn(chunk_size=min(16384, max_bytes)):
                if not chunk:
                    continue
                need = max_bytes - len(buf)
                if need <= 0:
                    break
                buf.extend(chunk[:need])
                if len(buf) >= max_bytes:
                    break
            return bytes(buf)
        except Exception:
            if buf:
                return bytes(buf)
    try:
        raw_c = getattr(resp, "content", None)
        if isinstance(raw_c, (bytes, bytearray)):
            return bytes(raw_c)[:max_bytes]
    except Exception:
        pass
    try:
        raw_t = getattr(resp, "text", None)
        if isinstance(raw_t, str) and raw_t:
            return raw_t.encode("utf-8", errors="replace")[:max_bytes]
    except Exception:
        pass
    return b""


def _is_billing_429_response(resp: Any, *, max_bytes: int = 65536) -> bool:
    """Inspect a bounded prefix of an HTTP 429 body so quota/billing exhaustion is never retried."""
    try:
        prefix = _read_bounded_error_prefix(resp, max_bytes=max_bytes)
        if not prefix:
            return False
        ctype = _header_get_ci(getattr(resp, "headers", None), "Content-Type")
        decode_fn = getattr(_cloud_http, "decode_bytes_with_charset", None)
        text = decode_fn(prefix, ctype) if callable(decode_fn) else prefix.decode("utf-8", errors="replace")
        payload: Any = None
        if text.lstrip().startswith(("{", "[")):
            try:
                payload = json.loads(text)
            except (ValueError, RecursionError):
                payload = None
        extract_msg = getattr(_cloud_http, "_extract_nested_error_msg", None)
        extract_code = getattr(_cloud_http, "_extract_error_code_str", None)
        err_msg = (extract_msg(payload) if callable(extract_msg) else "") or text[:1024]
        raw_code = extract_code(payload) if callable(extract_code) else ""
        classify_fn = getattr(_cloud_http, "_classify_error_category", None)
        if callable(classify_fn):
            return classify_fn(429, err_msg, raw_code=raw_code)[0] == "billing"
    except Exception:
        return False
    return False


def _effective_port(parsed: urllib.parse.SplitResult) -> int | None:
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None:
        return port
    scheme = parsed.scheme.lower()
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    return None


def _matches_keep_auth(
    parsed_cur: urllib.parse.SplitResult,
    cur_origin_key: Any,
    origin_0: Any,
    origin_0_scheme: str,
    origin_0_port: int | None,
    keep_origins_norm: set[Any],
    keep_auth_hosts: tuple[str, ...],
) -> bool:
    has_valid_cur = bool(cur_origin_key) and cur_origin_key != _EMPTY_ORIGIN_KEY
    has_valid_orig = bool(origin_0) and origin_0 != _EMPTY_ORIGIN_KEY
    if has_valid_cur and has_valid_orig and cur_origin_key == origin_0:
        return True
    if has_valid_cur and cur_origin_key in keep_origins_norm:
        return True
    if not keep_auth_hosts:
        return False
    cur_scheme = parsed_cur.scheme.lower()
    cur_host = (parsed_cur.hostname or "").strip().lower()
    cur_port = _effective_port(parsed_cur)
    for entry in keep_auth_hosts:
        raw = (entry or "").strip()
        if not raw:
            continue
        if "://" in raw:
            if has_valid_cur and normalized_origin_key(raw) == cur_origin_key:
                return True
            continue
        if not cur_host:
            continue
        if raw.startswith("[") and "]" in raw:
            end_b = raw.index("]")
            e_host = raw[1:end_b].lower()
            rest = raw[end_b + 1 :]
            if rest.startswith(":") and rest[1:].isascii() and rest[1:].isdigit():
                if cur_host == e_host and cur_port == int(rest[1:]) and not (origin_0_scheme == "https" and cur_scheme != "https"):
                    return True
                continue
            if not rest:
                if cur_host == e_host and cur_port == origin_0_port and not (origin_0_scheme == "https" and cur_scheme != "https"):
                    return True
                continue
        if ":" in raw and not raw.startswith("["):
            e_host, e_port_s = raw.rsplit(":", 1)
            if e_port_s.isascii() and e_port_s.isdigit():
                if cur_host == e_host.lower() and cur_port == int(e_port_s) and not (origin_0_scheme == "https" and cur_scheme != "https"):
                    return True
                continue
        # Bare hostname: forbid cross-port leakage and HTTPS->HTTP downgrade!
        if cur_host == raw.lower() and cur_port == origin_0_port and not (origin_0_scheme == "https" and cur_scheme != "https"):
            return True
    return False


def _parse_content_range(header_value: str) -> tuple[int, int, int | None] | None:
    m = _CONTENT_RANGE_RE.match((header_value or "").strip())
    if not m:
        return None
    s_raw, e_raw, total_s = m.group(1), m.group(2), m.group(3)
    if len(s_raw) > _MAX_HTTP_INT_DIGITS or len(e_raw) > _MAX_HTTP_INT_DIGITS:
        return None
    if total_s != "*" and len(total_s) > _MAX_HTTP_INT_DIGITS:
        return None
    start = int(s_raw)
    end = int(e_raw)
    total = None if total_s == "*" else int(total_s)
    if end < start:
        return None
    if total is not None and end >= total:
        return None
    return start, end, total


def _ensure_pillow_image_decoders() -> None:
    """Initialize Pillow plugins (needed on cold start before checking `Image.OPEN`) and optional AVIF/HEIF."""
    global _PILLOW_DECODERS_READY
    if _PILLOW_DECODERS_READY:
        return
    with _PILLOW_DECODERS_LOCK:
        if _PILLOW_DECODERS_READY:
            return
        Image.init()
        if "AVIF" not in Image.OPEN:
            try:
                import pillow_avif  # type: ignore[import-not-found]  # noqa: F401
            except Exception:
                pass
        if "HEIF" not in Image.OPEN:
            try:
                import pillow_heif  # type: ignore[import-not-found]

                reg = getattr(pillow_heif, "register_heif_opener", None)
                if callable(reg):
                    reg()
            except Exception:
                pass
        _PILLOW_DECODERS_READY = True


def _origin_str(url: str) -> str:
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    host = (p.hostname or "").strip()
    if not p.scheme or not host:
        return ""
    scheme = p.scheme.lower()
    if ":" in host and not host.startswith("["):
        host_fmt = f"[{host}]"
    else:
        host_fmt = host
    try:
        port = p.port
    except ValueError:
        return ""
    default_port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    if port is not None and port != default_port:
        return f"{scheme}://{host_fmt}:{port}"
    return f"{scheme}://{host_fmt}"


def _host_is_private_lan_hint(url: str) -> bool:
    """Return True when `url` itself targets a private LAN IP or `.local`/`.ts.net` host."""
    try:
        from app.cloud_http import is_valid_private_lan_hostname

        parsed = urllib.parse.urlsplit(url)
        raw_host = (parsed.hostname or "").strip()
        if not raw_host:
            return False
        norm_host, ok, _ = _cloud_http._normalize_host_nfkc_for_security(raw_host)
        if not ok or not norm_host:
            return False
        if is_valid_private_lan_hostname(norm_host):
            return True
        ip_obj = _cloud_http._parse_literal_ip_strict(norm_host)
        if ip_obj is None:
            return False
        return is_private_lan_ip(ip_obj)
    except ValueError:
        return False


def _call_custom_ip_resolver(
    resolver: Callable[..., list[str]],
    url: str,
    *,
    allow_loopback: bool,
    allow_private_lan: bool,
) -> list[str]:
    """Call caller-supplied `ip_resolver`, forwarding `allow_private_lan` when accepted."""
    try:
        sig = inspect.signature(resolver)
        accepts_lan = "allow_private_lan" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (ValueError, TypeError):
        accepts_lan = False
    if accepts_lan:
        return resolver(url, allow_loopback=allow_loopback, allow_private_lan=allow_private_lan)
    return resolver(url, allow_loopback=allow_loopback)


def sanitize_download_url(raw_url: str, *, api_base: str = "", rewrite_loopback: bool = False) -> str:
    """Unescape explicit HTML entities (`&amp;` only), resolve relative paths, preserve signed query strings."""
    clean = _unescape_url_entities((raw_url or "").strip()).replace("\\/", "/")
    if not clean:
        return ""
    if api_base and (clean.startswith("/") or ("://" not in clean and not clean.startswith("data:"))):
        try:
            bp = urllib.parse.urlsplit(api_base)
            base_path = (bp.path or "").rstrip("/") + "/"
            join_base = urllib.parse.urlunsplit((bp.scheme, bp.netloc, base_path, "", ""))
        except ValueError:
            join_base = api_base.rstrip("/") + "/"
        clean = urllib.parse.urljoin(join_base, clean)

    # Detect loopback dead-link emitted by misconfigured 2api relay (`cache.base_url` missing)
    if rewrite_loopback and api_base and is_loopback_host(clean) and not is_loopback_host(api_base):
        parts_clean = urllib.parse.urlsplit(clean)
        parts_base = urllib.parse.urlsplit(api_base)
        rewritten = urllib.parse.urlunsplit(
            (parts_base.scheme, parts_base.netloc, parts_clean.path, parts_clean.query, "")
        )
        # Keep note for callers via exception if it clearly remains loopback later
        if is_loopback_host(rewritten):
            raise RuntimeError("中转站返回了本机回环地址（127.0.0.1/localhost），请提醒站长检查 cache.base_url 配置。")
        return rewritten

    # Do NOT re-encode or reorder query params so signed URLs avoid `%2520` / SignatureDoesNotMatch
    return clean


def _build_referer_candidates(cur_url: str, api_base: str) -> list[str]:
    cands: list[str] = [""]
    cur_orig = _origin_str(cur_url)
    if cur_orig and cur_orig not in cands:
        cands.append(cur_orig + "/")
    base_orig = _origin_str(api_base)
    if base_orig and (base_orig + "/") not in cands:
        cands.append(base_orig + "/")
    return cands


def _format_mb(byte_count: int) -> str:
    return f"{byte_count / (1024 * 1024):.1f} MB"


def download_media_safely(
    media_url: str,
    dst_path: Path,
    *,
    media_kind: str = "video",
    api_base: str = "",
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
    headers: dict[str, str] | None = None,
    keep_auth_hosts: tuple[str, ...] = (),
    keep_auth_origins: Iterable[str] | None = None,
    max_bytes: int = MAX_CLOUD_VIDEO_BYTES,
    cancel_event: threading.Event | None = None,
    progress_cb: ProgressCb | None = None,
    stream_opener: Callable[..., Any] | None = None,
    ip_resolver: Callable[..., list[str]] | None = None,
    loopback_checker: Callable[[str], bool] | None = None,
    strict_magic: bool = True,
    skip_text_magic_check: bool = False,
    idle_timeout: float = 60.0,
    wall_timeout: float | None = None,
    byte_budget: list[int] | None = None,
) -> dict[str, Any]:
    """Download media with SSRF checks, cross-origin secret stripping, timeouts, shared byte budget & magic check.

    `byte_budget`: optional single-element list `[remaining_bytes]` shared across multiple downloads/redirects.
    """
    cur_url = sanitize_download_url(media_url, api_base=api_base, rewrite_loopback=(not allow_loopback))
    if not cur_url:
        raise RuntimeError("云端未返回可下载的媒体地址。")

    dst = Path(dst_path)
    _validate_safe_write_target(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst.with_name(f".{dst.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.part")
    _validate_safe_write_target(dst, tmp_path)
    origin_src_url = api_base if api_base else cur_url
    try:
        origin_0 = normalized_origin_key(origin_src_url)
        origin_0_parsed = urllib.parse.urlsplit(origin_src_url)
        prev_scheme = urllib.parse.urlsplit(cur_url).scheme.lower()
    except ValueError as exc:
        raise RuntimeError("云端媒体下载地址格式无效，已拦截。") from exc
    origin_0_scheme = origin_0_parsed.scheme.lower()
    origin_0_port = _effective_port(origin_0_parsed)
    keep_origins_norm = set()
    for o in (keep_auth_origins or ()):
        if (o or "").strip():
            try:
                ok_key = normalized_origin_key(o)
                if ok_key != _EMPTY_ORIGIN_KEY:
                    keep_origins_norm.add(ok_key)
            except ValueError:
                pass
    origin_is_lan = _host_is_private_lan_hint(origin_src_url)
    # Only allow private-LAN media fetches when `allow_private_lan` is on AND either no api_base was given
    # or `api_base` itself lives on private LAN (prevents a public API from returning or redirecting into LAN).
    eff_allow_lan = bool(allow_private_lan) and ((not api_base) or origin_is_lan)
    base_headers = dict(headers) if headers else {}
    base_headers.setdefault("User-Agent", DEFAULT_USER_AGENT)
    cur_allow_loopback = bool(allow_loopback)
    open_fn = stream_opener if stream_opener is not None else safe_http_stream
    resolve_fn = ip_resolver if ip_resolver is not None else resolve_safe_public_ips
    loopback_fn = loopback_checker if loopback_checker is not None else is_loopback_host

    eff_idle_timeout = max(0.05, float(idle_timeout))
    eff_wall_timeout = float(wall_timeout) if wall_timeout is not None else (120.0 if media_kind == "image" else 600.0)
    eff_wall_timeout = max(0.05, eff_wall_timeout)
    start_mono = time.monotonic()
    deadline = start_mono + eff_wall_timeout

    referer_idx = 0
    referer_cands = _build_referer_candidates(cur_url, api_base)
    resume_attempts = 0
    net_retries = 0
    etag = ""
    budget_charged_on_tmp = 0

    def _refund_tmp_budget() -> None:
        nonlocal budget_charged_on_tmp
        if byte_budget is not None and budget_charged_on_tmp > 0:
            with _BUDGET_LOCK:
                byte_budget[0] += budget_charged_on_tmp
            budget_charged_on_tmp = 0

    def _discard_tmp_part() -> None:
        _safe_unlink_temp(tmp_path)
        _refund_tmp_budget()

    def _sleep_capped(wait_s: float) -> None:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise RuntimeError("下载云端媒体超过总时长上限，已中止。")
        sleep_for = min(wait_s, rem)
        if cancel_event is not None:
            if cancel_event.wait(timeout=sleep_for):
                raise InterruptedError("已取消下载云端媒体任务")
        else:
            time.sleep(sleep_for)

    try:
        hops = 0
        while hops < 6:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消下载云端媒体任务")
            rem_wall = deadline - time.monotonic()
            if rem_wall <= 0:
                raise RuntimeError("下载云端媒体超过总时长上限，已中止。")
            try:
                parsed_cur = urllib.parse.urlsplit(cur_url)
            except ValueError as exc:
                raise RuntimeError("云端媒体下载地址格式无效，已拦截。") from exc
            cur_scheme = parsed_cur.scheme.lower()
            if cur_scheme not in ("http", "https"):
                raise RuntimeError("云端媒体下载地址只允许 http 或 https 链接。")
            if prev_scheme == "https" and cur_scheme == "http":
                raise RuntimeError("云端媒体下载地址发生不安全的 HTTPS 到 HTTP 降级跳转，已拦截。")
            cur_allow_loopback = cur_allow_loopback and loopback_fn(cur_url)
            # Re-scope private-LAN allowance per hop (public origin cannot access or jump into LAN;
            # when api_base="" and the initial media URL itself is private LAN, allow same-LAN 302 hops).
            hop_allow_lan = eff_allow_lan if (hops == 0 or origin_is_lan) else False

            if ip_resolver is not None:
                ok_url, bad_reason = validate_target_url(
                    cur_url,
                    allow_loopback=cur_allow_loopback,
                    allow_private_lan=hop_allow_lan,
                )
                if not ok_url:
                    raise RuntimeError(bad_reason or "云端媒体下载地址未通过安全校验（已拦截内网或非法地址）。")
                safe_ips = _call_custom_ip_resolver(
                    resolve_fn,
                    cur_url,
                    allow_loopback=cur_allow_loopback,
                    allow_private_lan=hop_allow_lan,
                )
                if not safe_ips:
                    # Allow proxy fallback only when custom resolver could not resolve (e.g. Fake-IP 198.18/15)
                    # and target passed strict pre-proxy literal validation.
                    from app.cloud_http import resolve_url_safety

                    probe_res = resolve_url_safety(
                        cur_url,
                        allow_loopback=cur_allow_loopback,
                        allow_private_lan=hop_allow_lan,
                    )
                    if probe_res.status == "FAKE_IP_PROXY_ONLY" and should_use_proxy(cur_url):
                        safe_ips = [""]
                    else:
                        raise RuntimeError("云端媒体下载地址未通过安全校验（已拦截内网或非法地址）。")
            else:
                patched_resolver = (
                    resolve_safe_public_ips
                    if resolve_safe_public_ips is not _ORIG_RESOLVE_SAFE_PUBLIC_IPS
                    else None
                )
                _use_proxy, safe_ips, block_reason = resolve_request_targets(
                    cur_url,
                    allow_loopback=cur_allow_loopback,
                    allow_private_lan=hop_allow_lan,
                    ip_resolver=patched_resolver,
                )
                if not safe_ips:
                    raise RuntimeError(block_reason or "云端媒体下载地址未通过安全校验（已拦截内网或非法地址）。")
            prev_scheme = cur_scheme

            req_headers = dict(base_headers)
            # Default to identity encoding so Content-Length matches decoded stream bytes
            if not any(str(k).lower() == "accept-encoding" for k in req_headers):
                req_headers["Accept-Encoding"] = "identity"
            cur_origin_key = normalized_origin_key(cur_url)
            allow_auth = _matches_keep_auth(
                parsed_cur,
                cur_origin_key,
                origin_0,
                origin_0_scheme,
                origin_0_port,
                keep_origins_norm,
                keep_auth_hosts,
            )
            if not allow_auth:
                req_headers = _strip_cross_origin_headers(req_headers)
            # Apply Referer probe on 403 hotlink recovery
            if referer_idx > 0 and referer_idx < len(referer_cands):
                req_headers["Referer"] = referer_cands[referer_idx]

            _validate_safe_write_target(dst, tmp_path)
            existing_size = tmp_path.stat().st_size if tmp_path.is_file() else 0
            sent_range = False
            if existing_size > 0 and resume_attempts > 0:
                req_headers["Range"] = f"bytes={existing_size}-"
                sent_range = True
                if etag and not etag.startswith("W/"):
                    req_headers["If-Range"] = etag

            read_to = min(120.0, eff_idle_timeout, max(0.05, deadline - time.monotonic()))
            connect_to = min(15.0, read_to)
            stream_kwargs: dict[str, Any] = {
                "pinned_ip": safe_ips[0],
                "headers": req_headers,
                "timeout": (connect_to, read_to),
            }
            try:
                open_sig = inspect.signature(open_fn)
                has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in open_sig.parameters.values())
                open_params = open_sig.parameters
            except (ValueError, TypeError):
                has_varkw = True
                open_params = {}
            if has_varkw or "allow_loopback" in open_params:
                stream_kwargs["allow_loopback"] = cur_allow_loopback
            if has_varkw or "allow_private_lan" in open_params:
                stream_kwargs["allow_private_lan"] = hop_allow_lan
            if has_varkw or "cancel_event" in open_params:
                stream_kwargs["cancel_event"] = cancel_event
            if "allow_cf_access_env" in open_params:
                stream_kwargs["allow_cf_access_env"] = allow_auth

            try:
                resp_cm = open_fn("GET", cur_url, **stream_kwargs)
                resp_entered = resp_cm.__enter__()
            except InterruptedError:
                raise
            except Exception as exc:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("已取消下载云端媒体任务") from None
                if isinstance(exc, RuntimeError) and any(h in str(exc) for h in _NON_RETRYABLE_SECURITY_HINTS):
                    raise
                if net_retries < 2 and time.monotonic() < deadline:
                    net_retries += 1
                    _sleep_capped(0.4 * net_retries)
                    continue
                raise

            body_exc_info: tuple[Any, Any, Any] = (None, None, None)
            try:
                resp = resp_entered
                status = resp.status_code
                if status in _REDIRECT_STATUS_CODES:
                    loc = str(resp.headers.get("Location") or "").strip()
                    if not loc:
                        raise RuntimeError(f"云端媒体地址返回重定向（HTTP {status}）但缺少目标地址。")
                    try:
                        joined_loc = urllib.parse.urljoin(cur_url, loc)
                    except ValueError as exc:
                        raise RuntimeError("云端媒体重定向地址格式无效，已拦截。") from exc
                    cur_url = sanitize_download_url(joined_loc, api_base=api_base)
                    # Reset Referer probe candidates for the new redirected origin
                    referer_idx = 0
                    referer_cands = _build_referer_candidates(cur_url, api_base)
                    hops += 1
                    continue

                if status == 304:
                    raise RuntimeError("云端媒体地址返回 HTTP 304（未返回文件内容），请稍后重试。")

                if 300 <= status < 400:
                    raise RuntimeError(f"下载云端媒体失败（HTTP {status}）。")

                # Hotlink Referer adaptive probe on 403 (max 2 extra tries)
                if status == 403 and referer_idx + 1 < len(referer_cands):
                    referer_idx += 1
                    continue

                if status in (429, 500, 502, 503, 504) and net_retries < 2 and time.monotonic() < deadline:
                    if not (status == 429 and _is_billing_429_response(resp)):
                        net_retries += 1
                        wait_s = 0.5 * net_retries
                        if status in (429, 503):
                            ra_wait = _parse_retry_after_capped(
                                _header_get_ci(resp.headers, "Retry-After"), max_wait=5.0
                            )
                            if ra_wait > 0:
                                wait_s = ra_wait
                        _sleep_capped(wait_s)
                        continue

                # HTTP 416 Range Not Satisfiable -> reset partial file and retry full GET once
                if status == 416 and existing_size > 0 and resume_attempts < 2:
                    _discard_tmp_part()
                    etag = ""
                    resume_attempts += 1
                    continue

                if status >= 400:
                    raise RuntimeError(f"下载云端媒体失败（HTTP {status}）。")

                ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if any(bad in ctype for bad in _REJECTED_CTYPES) or "svg" in ctype or (
                    ctype.startswith("text/") and "mpegurl" not in ctype and "plain" not in ctype
                ):
                    raise RuntimeError("云端媒体地址返回了网页、矢量脚本或错误文本而非真实文件，已拒绝保存。")
                if ctype == "text/plain" and media_kind == "video":
                    # Only allow plain text if it turns out to be `#EXTM3U` HLS playlist; inspect below
                    pass
                elif ctype == "text/plain":
                    raise RuntimeError("云端媒体地址返回了纯文本内容而非图片文件，已拒绝保存。")

                content_enc = str(resp.headers.get("Content-Encoding") or "").strip().lower()
                is_encoded = bool(content_enc and content_enc != "identity")
                etag = "" if is_encoded else str(resp.headers.get("ETag") or "").strip()
                expected_len_raw = str(resp.headers.get("Content-Length") or "").strip()
                if is_encoded or not expected_len_raw:
                    expected_len = 0
                elif expected_len_raw.isascii() and expected_len_raw.isdigit():
                    if len(expected_len_raw) > _MAX_HTTP_INT_DIGITS:
                        if expected_len_raw.lstrip("0"):
                            raise RuntimeError(f"云端媒体体积超过 {_format_mb(max_bytes)} 安全上限。")
                        expected_len = 0
                    else:
                        expected_len = int(expected_len_raw)
                else:
                    expected_len = 0
                if expected_len > max_bytes:
                    raise RuntimeError(f"云端媒体体积超过 {_format_mb(max_bytes)} 安全上限。")
                parsed_cr_pre = (
                    _parse_content_range(str(resp.headers.get("Content-Range") or ""))
                    if (status == 206 and not is_encoded)
                    else None
                )
                will_discard_tmp = existing_size > 0 and (
                    status != 206
                    or not sent_range
                    or parsed_cr_pre is None
                    or parsed_cr_pre[0] != existing_size
                )
                if byte_budget is not None and expected_len > 0:
                    with _BUDGET_LOCK:
                        avail_budget = byte_budget[0] + (budget_charged_on_tmp if will_discard_tmp else 0)
                    if expected_len > avail_budget:
                        raise RuntimeError("下载云端媒体超出共享总字节预算上限，已中止。")

                # Strict Range/206 discipline: never accept unexpected or misaligned partial 206 as a full file!
                append_mode = False
                expected_range_len = 0
                if status == 206:
                    parsed_cr = parsed_cr_pre
                    if not sent_range or existing_size == 0:
                        if parsed_cr is not None and parsed_cr[0] == 0 and parsed_cr[2] is not None and parsed_cr[1] == parsed_cr[2] - 1:
                            expected_range_len = parsed_cr[1] - parsed_cr[0] + 1
                        elif resume_attempts < 2:
                            _discard_tmp_part()
                            etag = ""
                            resume_attempts += 1
                            continue
                        else:
                            raise RuntimeError("云端返回了不完整的分段响应（HTTP 206），已拒绝保存。")
                    else:
                        if parsed_cr is not None and parsed_cr[0] == existing_size and (
                            parsed_cr[2] is None or parsed_cr[1] == parsed_cr[2] - 1
                        ):
                            append_mode = True
                            expected_range_len = parsed_cr[1] - parsed_cr[0] + 1
                            if expected_len > 0 and expected_len != expected_range_len:
                                _discard_tmp_part()
                                etag = ""
                                if resume_attempts < 2:
                                    resume_attempts += 1
                                    continue
                                raise RuntimeError("云端断点续传返回的长度与分段范围不符（HTTP 206），已拒绝保存。")
                        elif resume_attempts < 2:
                            # Misaligned 206 offset -> wipe partial file, clear ETag, restart clean full GET
                            _discard_tmp_part()
                            etag = ""
                            resume_attempts += 1
                            continue
                        else:
                            raise RuntimeError("云端断点续传返回了偏移不匹配的分段响应（HTTP 206），已拒绝保存。")

                if not append_mode and (existing_size > 0 or tmp_path.exists()):
                    _discard_tmp_part()
                    etag = ""
                    existing_size = 0

                projected_add = expected_len if expected_len > 0 else expected_range_len
                if append_mode and projected_add > 0 and (existing_size + projected_add) > max_bytes:
                    raise RuntimeError(f"云端媒体体积超过 {_format_mb(max_bytes)} 安全上限。")
                if not append_mode and expected_range_len > max_bytes:
                    raise RuntimeError(f"云端媒体体积超过 {_format_mb(max_bytes)} 安全上限。")

                def _needs_extended_magic_sample(buf: bytes) -> bool:
                    if not buf:
                        return False
                    if buf.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff", b"\xff\xfe", b"\xfe\xff")):
                        return True
                    stripped = buf[:4096].removeprefix(b"\xef\xbb\xbf").lstrip(b" \t\r\n\x0c")
                    return (not stripped) or stripped.startswith(b"<")

                received_this_hop = 0
                total = existing_size
                first_bytes = b""
                if append_mode and tmp_path.is_file():
                    _validate_safe_write_target(dst, tmp_path)
                    with open(tmp_path, "rb") as rfh:
                        first_bytes = rfh.read(4096)
                        if _needs_extended_magic_sample(first_bytes):
                            first_bytes += rfh.read(65536 - len(first_bytes))
                        else:
                            first_bytes = first_bytes[:2048]

                truncated = False
                stream_broken = False
                range_overshoot = False
                early_magic_checked = False
                early_2k_checked = False
                last_progress_mono = time.monotonic()
                slow_win_start = last_progress_mono
                slow_win_bytes = 0
                slow_win_sec = max(30.0, eff_idle_timeout)

                with _open_temp_binary_file(tmp_path, append_mode=append_mode) as fh:
                    chunk_iter = iter(resp.iter_content(chunk_size=65536))
                    while True:
                        try:
                            chunk = next(chunk_iter)
                        except StopIteration:
                            break
                        except InterruptedError:
                            raise
                        except RuntimeError:
                            raise
                        except Exception:
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("已取消下载云端媒体任务") from None
                            if time.monotonic() >= deadline:
                                raise RuntimeError("下载云端媒体超过总时长上限，已中止。") from None
                            if (expected_len > 0 and received_this_hop < expected_len) or (
                                expected_range_len > 0 and received_this_hop < expected_range_len
                            ):
                                stream_broken = True
                                break
                            raise

                        if cancel_event and cancel_event.is_set():
                            raise InterruptedError("已取消下载云端媒体任务")
                        now_mono = time.monotonic()
                        if now_mono >= deadline:
                            raise RuntimeError("下载云端媒体超过总时长上限，已中止。")
                        if not chunk:
                            if now_mono - last_progress_mono >= eff_idle_timeout:
                                raise RuntimeError("下载云端媒体长时间无数据响应（空闲超时），已中止。")
                            continue
                        last_progress_mono = now_mono
                        chunk_len = len(chunk)
                        if expected_range_len > 0 and (received_this_hop + chunk_len) > expected_range_len:
                            range_overshoot = True
                            break
                        slow_win_bytes += chunk_len
                        if eff_idle_timeout >= 5.0 and (now_mono - slow_win_start) >= slow_win_sec:
                            if slow_win_bytes < 1024:
                                raise RuntimeError("下载云端媒体速度过慢（疑似慢滴流），已中止。")
                            slow_win_start = now_mono
                            slow_win_bytes = 0

                        if total + chunk_len > max_bytes:
                            raise RuntimeError(f"云端媒体体积超过 {_format_mb(max_bytes)} 安全上限。")
                        if byte_budget is not None:
                            with _BUDGET_LOCK:
                                if byte_budget[0] - chunk_len < 0:
                                    raise RuntimeError("下载云端媒体超出共享总字节预算上限，已中止。")

                        probe_head = (first_bytes + chunk[:4096])[:4096] if len(first_bytes) < 4096 else first_bytes
                        first_cap = 65536 if _needs_extended_magic_sample(probe_head) else 2048
                        if len(first_bytes) < first_cap:
                            first_bytes = (first_bytes + chunk)[:first_cap]

                        # Abort early when server disguises HTML/XML/JSON/SVG as binary stream!
                        if not skip_text_magic_check and not early_magic_checked and (len(first_bytes) >= 16):
                            should_sniff = (
                                not early_2k_checked
                                or len(first_bytes) >= first_cap
                                or (b"<" in chunk)
                                or (b">" in chunk)
                            )
                            if should_sniff:
                                early_m = sniff_magic_bytes(first_bytes)
                                if early_m == "svg":
                                    raise RuntimeError("出于安全考虑拒绝保存 SVG 矢量图。")
                                if early_m in ("html", "xml", "json"):
                                    raise RuntimeError(f"云端媒体文件实际内容为错误文本（{early_m}），已拒绝保存。")
                                if len(first_bytes) >= 2048:
                                    early_2k_checked = True
                            if len(first_bytes) >= first_cap:
                                early_magic_checked = True

                        fh.write(chunk)
                        received_this_hop += chunk_len
                        total += chunk_len
                        if byte_budget is not None:
                            with _BUDGET_LOCK:
                                if byte_budget[0] - chunk_len < 0:
                                    raise RuntimeError("下载云端媒体超出共享总字节预算上限，已中止。")
                                byte_budget[0] -= chunk_len
                            budget_charged_on_tmp += chunk_len

                        rem_sock = min(120.0, eff_idle_timeout, max(0.05, deadline - now_mono))
                        _cloud_http._set_raw_socket_timeout(resp, rem_sock)
                        if progress_cb:
                            if expected_len > 0:
                                pct = min(98, 86 + int((received_this_hop / expected_len) * 12))
                                progress_cb(pct, 100, "正在下载云端生成文件…")
                            else:
                                pct = min(97, 86 + int(min(11.0, total / (1024 * 1024) * 0.8)))
                                progress_cb(pct, 100, f"正在下载云端文件（已接收 {_format_mb(total)}）…")

                if range_overshoot:
                    _discard_tmp_part()
                    etag = ""
                    if resume_attempts < 2 and time.monotonic() < deadline:
                        resume_attempts += 1
                        continue
                    raise RuntimeError(
                        f"云端媒体分段响应超出声明范围（预期 {expected_range_len} 字节），已拒绝保存。"
                    )

                if expected_range_len > 0 and received_this_hop != expected_range_len:
                    preserve_partial = (received_this_hop < expected_range_len) and stream_broken
                    if not preserve_partial:
                        _discard_tmp_part()
                        etag = ""
                    if resume_attempts < 2 and time.monotonic() < deadline:
                        resume_attempts += 1
                        continue
                    raise RuntimeError(
                        f"云端媒体分段下载不完整（预期 {expected_range_len} 字节，实收 {received_this_hop} 字节），已拒绝保存。"
                    )

                if stream_broken or (expected_len > 0 and received_this_hop < expected_len):
                    truncated = True
                    if resume_attempts < 2 and time.monotonic() < deadline:
                        resume_attempts += 1
                        continue
                    raise RuntimeError(
                        f"云端媒体下载不完整（预期 {expected_len} 字节，实收 {received_this_hop} 字节），已拒绝保存。"
                    )

                if total == 0:
                    raise RuntimeError("云端返回了空的媒体文件。")

                magic = sniff_magic_bytes(first_bytes)
                if not skip_text_magic_check:
                    if magic == "svg":
                        raise RuntimeError("出于安全考虑拒绝保存 SVG 矢量图。")
                    if magic in ("html", "xml", "json"):
                        raise RuntimeError(f"云端媒体文件实际内容为错误文本（{magic}），已拒绝保存。")
                if ctype == "image/octet-stream" and media_kind == "image" and magic not in (
                    "png",
                    "jpeg",
                    "webp",
                    "gif",
                    "avif",
                    "heic",
                    "bmp",
                ):
                    raise RuntimeError("云端返回了无法识别的 image/octet-stream 内容，已拒绝保存。")
                if media_kind == "video" and strict_magic and magic not in ("mp4", "webm", "hls_m3u8"):
                    raise RuntimeError("云端视频文件头校验未通过（不是有效的 MP4/WebM/HLS 流），已拒绝保存。")
                if media_kind == "image" and strict_magic and magic not in ("png", "jpeg", "webp", "gif", "avif", "heic", "bmp"):
                    raise RuntimeError("云端图片文件头校验未通过（不是有效的图片格式），已拒绝保存。")

                suggested_filename = parse_content_disposition_filename(str(resp.headers.get("Content-Disposition") or ""))
                _validate_safe_write_target(dst, tmp_path)
                last_replace_err: OSError | None = None
                for rep_attempt in range(3):
                    try:
                        os.replace(tmp_path, dst)
                        last_replace_err = None
                        break
                    except PermissionError as exc:
                        last_replace_err = exc
                        if rep_attempt < 2:
                            time.sleep(0.05 * (rep_attempt + 1))
                            continue
                    except OSError as exc:
                        last_replace_err = exc
                        break
                if last_replace_err is not None:
                    if isinstance(last_replace_err, PermissionError):
                        raise RuntimeError(
                            f"目标媒体文件正在被其他程序占用，无法保存：{last_replace_err}"
                        ) from last_replace_err
                    raise RuntimeError(f"保存云端媒体文件失败：{last_replace_err}") from last_replace_err
                return {
                    "path": dst,
                    "bytes_size": total,
                    "magic": magic,
                    "final_url": cur_url,
                    "content_type": ctype,
                    "is_hls": magic == "hls_m3u8",
                    "truncated": truncated,
                    "suggested_filename": suggested_filename,
                }
            except BaseException:
                body_exc_info = sys.exc_info()
                raise
            finally:
                resp_cm.__exit__(*body_exc_info)
        raise RuntimeError("云端媒体下载地址跳转次数过多。")
    except BaseException:
        _safe_unlink_temp(tmp_path)
        raise


def decode_and_save_image_atomic(
    raw_bytes: bytes,
    output_path: Path,
    *,
    max_bytes: int = MAX_CLOUD_IMAGE_BYTES,
    max_pixels: int = MAX_CLOUD_PIXELS,
    max_axis: int = MAX_CLOUD_AXIS,
) -> tuple[int, int]:
    """Validate magic bytes, init Pillow plugins, fix EXIF/16-bit/CMYK/alpha & write PNG atomically."""
    if not raw_bytes or len(raw_bytes) > max_bytes:
        raise RuntimeError(f"云端返回的图片体积异常或超过 {_format_mb(max_bytes)} 上限。")
    magic = sniff_magic_bytes(raw_bytes)
    if magic == "svg":
        raise RuntimeError("出于安全考虑不支持直接保存 SVG 矢量图。")
    if magic in ("html", "xml", "json"):
        raise RuntimeError("云端返回的是错误网页或文本内容而非图片文件。")

    _ensure_pillow_image_decoders()
    base_formats = ["PNG", "JPEG", "WEBP", "GIF", "BMP"]
    for extra_fmt in ("AVIF", "HEIF"):
        if extra_fmt in Image.OPEN and extra_fmt not in base_formats:
            base_formats.append(extra_fmt)
    allowed_formats = tuple(base_formats)
    if magic == "heic" and "HEIF" not in Image.OPEN:
        raise RuntimeError("云端返回了 HEIC/HEIF 图片，但当前环境未安装 HEIC 解码组件（pillow-heif），请在中转站改选 PNG/JPEG 输出。")
    dst = Path(output_path)
    _validate_safe_write_target(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst.with_name(f".{dst.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    _validate_safe_write_target(dst, tmp_path)
    try:
        with Image.open(io.BytesIO(raw_bytes), formats=allowed_formats) as probe:
            if max(probe.size) > max_axis or probe.width * probe.height > max_pixels:
                raise RuntimeError("云端返回的图片分辨率超过安全上限。")
            probe.verify()
        with Image.open(io.BytesIO(raw_bytes), formats=allowed_formats) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode == "CMYK":
                im = im.convert("RGB")
            elif im.mode in ("I;16", "I;16L", "I;16B", "I;16N", "I"):
                trans_val = im.info.get("transparency")
                if isinstance(trans_val, (bytes, bytearray)) and len(trans_val) == 2:
                    byte_order = "little" if im.mode == "I;16L" else (sys.byteorder if im.mode == "I;16N" else "big")
                    trans_val = int.from_bytes(trans_val, byte_order)
                im_i = convert_int16_to_i(im)
                _lo, hi = im_i.getextrema()
                scale = (1.0 / 256.0) if hi > 255 else 1.0
                im_l = im_i.point(lambda v, sc=scale: v * sc).convert("L")
                if isinstance(trans_val, int) and not isinstance(trans_val, bool):
                    pos = im_i.point(lambda v, tv=trans_val: v - tv).convert("L")
                    neg = im_i.point(lambda v, tv=trans_val: tv - v).convert("L")
                    alpha_mask = ImageChops.lighter(pos, neg).point(lambda d: 0 if d == 0 else 255)
                    im_l = Image.composite(im_l, Image.new("L", im_l.size, 255), alpha_mask)
                im_l.info.pop("transparency", None)
                im = im_l.convert("RGB")
            elif im.mode == "F":
                im = normalize_float_image_to_l(im).convert("RGB")
            elif im.mode == "La":
                rgba = im.convert("LA").convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                im = Image.alpha_composite(bg, rgba).convert("RGB")
            elif im.mode in ("RGBA", "LA", "PA", "RGBa") or "transparency" in im.info:
                rgba = im.convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                im = Image.alpha_composite(bg, rgba).convert("RGB")
            elif im.mode != "RGB":
                im = im.convert("RGB")
            with _open_temp_binary_file(tmp_path, append_mode=False) as tf:
                im.save(tf, "PNG")
            size = im.size
    except RuntimeError:
        _safe_unlink_temp(tmp_path)
        raise
    except Image.DecompressionBombError as exc:
        _safe_unlink_temp(tmp_path)
        raise RuntimeError("云端返回的图片分辨率超过安全上限。") from exc
    except Exception as exc:
        _safe_unlink_temp(tmp_path)
        raise RuntimeError(f"云端返回的图片数据损坏无法解码：{exc}") from exc
    except BaseException:
        _safe_unlink_temp(tmp_path)
        raise

    last_os_err: OSError | None = None
    try:
        _validate_safe_write_target(dst, tmp_path)
        for attempt in range(3):
            try:
                os.replace(tmp_path, dst)
                return size
            except PermissionError as exc:
                last_os_err = exc
                if attempt < 2:
                    time.sleep(0.05 * (attempt + 1))
                    continue
            except OSError as exc:
                last_os_err = exc
                break
    except BaseException:
        _safe_unlink_temp(tmp_path)
        raise
    _safe_unlink_temp(tmp_path)
    if isinstance(last_os_err, PermissionError):
        raise RuntimeError(
            f"目标图片文件正在被其他程序占用，无法覆盖保存，请关闭预览窗口后重试：{last_os_err}"
        ) from last_os_err
    raise RuntimeError(f"保存云端图片文件失败：{last_os_err}") from last_os_err
