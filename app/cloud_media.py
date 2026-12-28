"""Safe cloud media downloading, URL sanitization, Range resume, magic-bytes verification & atomic writes."""

from __future__ import annotations

import html
import inspect
import io
import os
import threading
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageOps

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
from app.cloud_parsers import sniff_magic_bytes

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
_REJECTED_CTYPES = ("text/html", "application/json", "application/xml", "text/xml")


def _origin_str(url: str) -> str:
    p = urllib.parse.urlsplit(url)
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
        import ipaddress
        from app.cloud_http import is_valid_private_lan_hostname

        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").strip().lower()
        if not host:
            return False
        if is_valid_private_lan_hostname(host):
            return True
        ip_obj = ipaddress.ip_address(host)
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
    """Unescape HTML entities (`&amp;`), resolve relative paths, preserve signed query strings untouched."""
    clean = html.unescape((raw_url or "").strip()).replace("\\/", "/")
    if not clean:
        return ""
    if clean.startswith("/") and api_base:
        clean = urllib.parse.urljoin(api_base.rstrip("/") + "/", clean)
    elif "://" not in clean and api_base and not clean.startswith("data:"):
        clean = urllib.parse.urljoin(api_base.rstrip("/") + "/", clean)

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

    # Do NOT re-encode or reorder query params when signed markers exist (prevents `%2520` / SignatureDoesNotMatch)
    low = clean.lower()
    if any(m in low for m in _SIGNED_QUERY_MARKERS):
        return clean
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
    max_bytes: int = MAX_CLOUD_VIDEO_BYTES,
    cancel_event: threading.Event | None = None,
    progress_cb: ProgressCb | None = None,
    stream_opener: Callable[..., Any] | None = None,
    ip_resolver: Callable[..., list[str]] | None = None,
    loopback_checker: Callable[[str], bool] | None = None,
    strict_magic: bool = True,
) -> dict[str, Any]:
    """Download media with SSRF checks, cross-origin secret stripping, Referer probe, Range resume & magic check."""
    cur_url = sanitize_download_url(media_url, api_base=api_base, rewrite_loopback=(not allow_loopback))
    if not cur_url:
        raise RuntimeError("云端未返回可下载的媒体地址。")

    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst.with_name(f".{dst.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.part")
    origin_0 = normalized_origin_key(api_base) if api_base else normalized_origin_key(cur_url)
    # Only allow private-LAN media fetches when `allow_private_lan` is on AND either no api_base was given
    # or `api_base` itself lives on private LAN (prevents a public API from 302-redirecting into LAN).
    eff_allow_lan = bool(allow_private_lan) and ((not api_base) or _host_is_private_lan_hint(api_base) or _host_is_private_lan_hint(cur_url))
    base_headers = dict(headers) if headers else {}
    base_headers.setdefault("User-Agent", DEFAULT_USER_AGENT)
    cur_allow_loopback = bool(allow_loopback)
    prev_scheme = urllib.parse.urlparse(cur_url).scheme.lower()
    keep_hosts_low = {h.lower() for h in keep_auth_hosts}
    open_fn = stream_opener if stream_opener is not None else safe_http_stream
    resolve_fn = ip_resolver if ip_resolver is not None else resolve_safe_public_ips
    loopback_fn = loopback_checker if loopback_checker is not None else is_loopback_host

    referer_idx = 0
    referer_cands = _build_referer_candidates(cur_url, api_base)
    resume_attempts = 0
    net_retries = 0
    etag = ""

    try:
        hops = 0
        while hops < 6:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消下载云端媒体任务")
            parsed_cur = urllib.parse.urlsplit(cur_url)
            cur_scheme = parsed_cur.scheme.lower()
            if cur_scheme not in ("http", "https"):
                raise RuntimeError("云端媒体下载地址只允许 http 或 https 链接。")
            if prev_scheme == "https" and cur_scheme == "http":
                raise RuntimeError("云端媒体下载地址发生不安全的 HTTPS 到 HTTP 降级跳转，已拦截。")
            cur_allow_loopback = cur_allow_loopback and loopback_fn(cur_url)
            # Re-scope private-LAN allowance per hop (public api_base cannot jump into LAN via 302)
            hop_allow_lan = eff_allow_lan if (hops == 0 or _host_is_private_lan_hint(api_base)) else False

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
                    if probe_res.status in ("FAKE_IP_PROXY_ONLY", "DNS_FAILED") and should_use_proxy(cur_url):
                        safe_ips = [""]
                    else:
                        raise RuntimeError("云端媒体下载地址未通过安全校验（已拦截内网或非法地址）。")
            else:
                _use_proxy, safe_ips, block_reason = resolve_request_targets(
                    cur_url,
                    allow_loopback=cur_allow_loopback,
                    allow_private_lan=hop_allow_lan,
                )
                if not safe_ips:
                    raise RuntimeError(block_reason or "云端媒体下载地址未通过安全校验（已拦截内网或非法地址）。")
            prev_scheme = cur_scheme

            req_headers = dict(base_headers)
            # Default to identity encoding so Content-Length matches decoded stream bytes
            req_headers.setdefault("Accept-Encoding", "identity")
            same_origin = normalized_origin_key(cur_url) == origin_0
            host_low = (parsed_cur.hostname or "").lower()
            if not same_origin and host_low not in keep_hosts_low:
                req_headers = strip_sensitive_headers(req_headers)
            # Apply Referer probe on 403 hotlink recovery
            if referer_idx > 0 and referer_idx < len(referer_cands):
                req_headers["Referer"] = referer_cands[referer_idx]

            existing_size = tmp_path.stat().st_size if tmp_path.is_file() else 0
            if existing_size > 0 and resume_attempts > 0:
                req_headers["Range"] = f"bytes={existing_size}-"
                if etag and not etag.startswith("W/"):
                    req_headers["If-Range"] = etag

            stream_kwargs: dict[str, Any] = {
                "pinned_ip": safe_ips[0],
                "headers": req_headers,
                "timeout": (15, 120),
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

            try:
                resp_cm = open_fn("GET", cur_url, **stream_kwargs)
                resp_entered = resp_cm.__enter__()
            except InterruptedError:
                raise
            except Exception:
                if net_retries < 2:
                    net_retries += 1
                    wait_s = 0.4 * net_retries
                    if cancel_event is not None:
                        if cancel_event.wait(timeout=wait_s):
                            raise InterruptedError("已取消下载云端媒体任务")
                    else:
                        import time as _t

                        _t.sleep(wait_s)
                    continue
                raise

            try:
                resp = resp_entered
                status = resp.status_code
                if 300 <= status < 400:
                    loc = resp.headers.get("Location")
                    if not loc:
                        raise RuntimeError(f"云端媒体地址返回重定向（HTTP {status}）但缺少目标地址。")
                    cur_url = sanitize_download_url(urllib.parse.urljoin(cur_url, loc), api_base=api_base)
                    # Reset Referer probe candidates for the new redirected origin
                    referer_idx = 0
                    referer_cands = _build_referer_candidates(cur_url, api_base)
                    hops += 1
                    continue

                # Hotlink Referer adaptive probe on 403 (max 2 extra tries)
                if status == 403 and referer_idx + 1 < len(referer_cands):
                    referer_idx += 1
                    continue

                if status in (429, 500, 502, 503, 504) and net_retries < 2:
                    net_retries += 1
                    wait_s = 0.5 * net_retries
                    if cancel_event is not None:
                        if cancel_event.wait(timeout=wait_s):
                            raise InterruptedError("已取消下载云端媒体任务")
                    else:
                        import time as _t

                        _t.sleep(wait_s)
                    continue

                # HTTP 416 Range Not Satisfiable -> reset partial file and retry full GET once
                if status == 416 and existing_size > 0 and resume_attempts < 2:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    resume_attempts += 1
                    continue

                if status >= 400:
                    raise RuntimeError(f"下载云端媒体失败（HTTP {status}）。")

                ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if any(bad in ctype for bad in _REJECTED_CTYPES) or (
                    ctype.startswith("text/") and "mpegurl" not in ctype and "plain" not in ctype
                ):
                    raise RuntimeError("云端媒体地址返回了网页或错误文本而非真实文件，已拒绝保存。")
                if ctype == "text/plain" and media_kind == "video":
                    # Only allow plain text if it turns out to be `#EXTM3U` HLS playlist; inspect below
                    pass
                elif ctype == "text/plain":
                    raise RuntimeError("云端媒体地址返回了纯文本内容而非图片文件，已拒绝保存。")

                content_enc = str(resp.headers.get("Content-Encoding") or "").strip().lower()
                is_encoded = bool(content_enc and content_enc != "identity")
                etag = "" if is_encoded else str(resp.headers.get("ETag") or "").strip()
                expected_len_raw = str(resp.headers.get("Content-Length") or "").strip()
                expected_len = (0 if is_encoded else (int(expected_len_raw) if expected_len_raw.isdigit() else 0))
                if expected_len > max_bytes:
                    raise RuntimeError(f"云端媒体体积超过 {max_bytes // (1024 * 1024)} MB 安全上限。")

                # Strict Range resume discipline: only append on HTTP 206 starting at existing_size!
                append_mode = False
                if existing_size > 0 and status == 206 and not is_encoded:
                    cr = str(resp.headers.get("Content-Range") or "")
                    if cr.startswith(f"bytes {existing_size}-"):
                        append_mode = True
                    elif resume_attempts < 2:
                        # Misaligned 206 offset -> wipe partial file, clear ETag, restart clean full GET
                        try:
                            tmp_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        etag = ""
                        resume_attempts += 1
                        continue
                if existing_size > 0 and not append_mode:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    etag = ""
                    existing_size = 0

                received_this_hop = 0
                total = existing_size
                first_bytes = b""
                if append_mode and tmp_path.is_file():
                    with open(tmp_path, "rb") as rfh:
                        first_bytes = rfh.read(64)

                truncated = False
                stream_broken = False
                with open(tmp_path, "ab" if append_mode else "wb") as fh:
                    try:
                        for chunk in resp.iter_content(chunk_size=65536):
                            if cancel_event and cancel_event.is_set():
                                raise InterruptedError("已取消下载云端媒体任务")
                            if not chunk:
                                continue
                            if len(first_bytes) < 64:
                                first_bytes = (first_bytes + chunk)[:64]
                            received_this_hop += len(chunk)
                            total += len(chunk)
                            if total > max_bytes:
                                raise RuntimeError(f"云端媒体体积超过 {max_bytes // (1024 * 1024)} MB 安全上限。")
                            fh.write(chunk)
                            if progress_cb:
                                if expected_len > 0:
                                    pct = min(98, 86 + int((received_this_hop / expected_len) * 12))
                                    progress_cb(pct, 100, "正在下载云端生成文件…")
                                else:
                                    # Chunked transfer without Content-Length: report live byte progress
                                    pct = min(97, 86 + int(min(11.0, total / (1024 * 1024) * 0.8)))
                                    progress_cb(pct, 100, f"正在下载云端文件（已接收 {_format_mb(total)}）…")
                    except InterruptedError:
                        raise
                    except Exception:
                        if expected_len > 0 and received_this_hop < expected_len:
                            stream_broken = True
                        else:
                            raise

                if stream_broken or (expected_len > 0 and received_this_hop < expected_len):
                    truncated = True
                    if resume_attempts < 2:
                        resume_attempts += 1
                        continue
                    raise RuntimeError(
                        f"云端媒体下载不完整（预期 {expected_len} 字节，实收 {received_this_hop} 字节），已拒绝保存。"
                    )

                if total == 0:
                    raise RuntimeError("云端返回了空的媒体文件。")

                magic = sniff_magic_bytes(first_bytes)
                if magic in ("html", "xml", "json"):
                    raise RuntimeError(f"云端媒体文件实际内容为错误文本（{magic}），已拒绝保存。")
                if media_kind == "video" and strict_magic and magic not in ("mp4", "webm", "hls_m3u8"):
                    raise RuntimeError("云端视频文件头校验未通过（不是有效的 MP4/WebM/HLS 流），已拒绝保存。")
                if media_kind == "image" and strict_magic and magic not in ("png", "jpeg", "webp", "gif", "avif", "heic", "bmp"):
                    raise RuntimeError("云端图片文件头校验未通过（不是有效的图片格式），已拒绝保存。")

                os.replace(tmp_path, dst)
                return {
                    "path": dst,
                    "bytes_size": total,
                    "magic": magic,
                    "final_url": cur_url,
                    "content_type": ctype,
                    "is_hls": magic == "hls_m3u8",
                    "truncated": truncated,
                }
            finally:
                resp_cm.__exit__(None, None, None)
        raise RuntimeError("云端媒体下载地址跳转次数过多。")
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def decode_and_save_image_atomic(
    raw_bytes: bytes,
    output_path: Path,
    *,
    max_bytes: int = MAX_CLOUD_IMAGE_BYTES,
    max_pixels: int = MAX_CLOUD_PIXELS,
    max_axis: int = MAX_CLOUD_AXIS,
) -> tuple[int, int]:
    """Validate magic bytes, fix EXIF orientation, convert CMYK->sRGB onto white RGB & write PNG atomically."""
    if not raw_bytes or len(raw_bytes) > max_bytes:
        raise RuntimeError("云端返回的图片体积异常或超过 30 MB 上限。")
    magic = sniff_magic_bytes(raw_bytes)
    if magic == "svg":
        raise RuntimeError("出于安全考虑不支持直接保存 SVG 矢量图。")
    if magic in ("html", "xml", "json"):
        raise RuntimeError("云端返回的是错误网页或文本内容而非图片文件。")

    base_formats = ["PNG", "JPEG", "WEBP", "GIF", "BMP"]
    for extra_fmt in ("AVIF", "HEIF"):
        if extra_fmt in Image.OPEN and extra_fmt not in base_formats:
            base_formats.append(extra_fmt)
    allowed_formats = tuple(base_formats)
    if magic == "heic" and "HEIF" not in Image.OPEN:
        raise RuntimeError("云端返回了 HEIC/HEIF 图片，但当前环境未安装 HEIC 解码组件（pillow-heif），请在中转站改选 PNG/JPEG 输出。")
    dst = Path(output_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst.with_name(f".{dst.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    try:
        with Image.open(io.BytesIO(raw_bytes), formats=allowed_formats) as probe:
            if max(probe.size) > max_axis or probe.width * probe.height > max_pixels:
                raise RuntimeError("云端返回的图片分辨率超过安全上限。")
            probe.verify()
        with Image.open(io.BytesIO(raw_bytes), formats=allowed_formats) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode == "CMYK":
                im = im.convert("RGB")
            elif im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                im = Image.alpha_composite(bg, rgba).convert("RGB")
            elif im.mode != "RGB":
                im = im.convert("RGB")
            im.save(tmp_path, "PNG")
            size = im.size
        os.replace(tmp_path, dst)
        return size
    except RuntimeError:
        tmp_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"云端返回的图片数据损坏无法解码：{exc}") from exc
