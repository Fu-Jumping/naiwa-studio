"""Unified cloud video generation adapters for Naiwa Studio V2.

Supports four first-batch providers driven by `presets/video_models.json`:
1. `dashscope_wan`: Alibaba Cloud Model Studio (Wan 2.2–3.0 & HappyWan).
2. `minimax_video`: MiniMax H3 (V2) & Hailuo / 01 (V1) with automatic prefix routing.
3. `volc_seedance`: ByteDance Volcengine Ark / BytePlus Seedance (with DELETE cancel).
4. `openai_video`: OpenAI `/v1/videos` standard & compatible third-party relays.
"""

from __future__ import annotations

import base64
import io
import ipaddress
import json
import logging
import math
import os
import re
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import requests
from PIL import Image, ImageOps

from app import cloud_http, cloud_media, cloud_parsers
from app.backends import (
    CloudAPIError,
    ProgressCallback,
    _composite_white_rgb,
    _is_loopback_host,
    _resolve_safe_public_ips,
    _safe_http_request,
    _safe_http_stream,
)
from app.logging_setup import redact_text, register_secret
from app.runtime_paths import get_resource_root

_ORIG_RESOLVE_SAFE_PUBLIC_IPS = _resolve_safe_public_ips

_log = logging.getLogger("naiwa.video_backends")

MAX_VIDEO_DOWNLOAD_BYTES = 300 * 1024 * 1024  # 300 MB for 30–45s 1080P/4K MP4
MAX_INIT_IMAGE_BYTES = 8 * 1024 * 1024
DEFAULT_USD_TO_CNY = 7.2
VALID_VIDEO_MODES = frozenset({"i2v", "fl2v", "r2v", "t2v"})
_DASHSCOPE_PUBLIC_HOSTS = frozenset({"dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com"})
_EXPLICIT_RATIO_R2V_MODELS = frozenset({"minimax-h3-lite", "minimax-h3-nc"})
_RES_TO_OPENAI_SIZE = {
    "480P": "854x480",
    "720P": "1280x720",
    "1080P": "1920x1080",
    "2K": "1920x1080",
}
_PORTRAIT_RES_TO_OPENAI_SIZE = {
    "480P": "480x854",
    "720P": "720x1280",
    "1080P": "1080x1920",
    "2K": "1080x1920",
}
_SQUARE_RES_TO_OPENAI_SIZE = {
    "480P": "480x480",
    "720P": "720x720",
    "1080P": "1024x1024",
    "2K": "1024x1024",
}
_DASHSCOPE_SIZE_MAP: dict[tuple[str, str], str] = {
    ("480P", "16:9"): "832*480",
    ("480P", "9:16"): "480*832",
    ("480P", "1:1"): "624*624",
    ("480P", "4:3"): "720*544",
    ("480P", "3:4"): "544*720",
    ("720P", "16:9"): "1280*720",
    ("720P", "9:16"): "720*1280",
    ("720P", "1:1"): "960*960",
    ("720P", "4:3"): "1088*832",
    ("720P", "3:4"): "832*1088",
    ("1080P", "16:9"): "1920*1080",
    ("1080P", "9:16"): "1080*1920",
    ("1080P", "1:1"): "1440*1440",
    ("1080P", "4:3"): "1632*1248",
    ("1080P", "3:4"): "1248*1632",
}
_SIZE_RE = re.compile(r"^(\d{2,4})x(\d{2,4})$", re.IGNORECASE)
_MINIMAX_BASE_SUFFIX_RE = re.compile(r"(?<!/api)/v[12]$", re.IGNORECASE)
_RETRYABLE_NETWORK_EXCEPTIONS = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.SSLError,
)
_RETRYABLE_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524})
_RETRY_BACKOFF_SCHEDULE = (0.5, 1.0, 2.0, 4.0, 5.0)
_SAFE_RELAY_QUERY_KEYS = frozenset({"api-version", "key"})


class _AppShutdownPause(Exception):
    """Internal signal raised on graceful app shutdown to stop polling WITHOUT cancelling remote jobs."""


class _TransientPollError(CloudAPIError):
    """Raised when polling exhausts transient HTTP/network retries without cancelling remote billing."""
_DASHSCOPE_PROBE_OK_CODES = frozenset({
    "tasknotfound",
    "invalidtaskid",
    "invalidparameter.taskid",
    "resourcenotfound",
    "invalidparameter",
})
_DASHSCOPE_AUTH_CODES = frozenset({
    "invalidapikey",
    "accessdenied",
    "unauthorized",
    "forbidden",
    "authenticationerror",
})
_MINIMAX_PROBE_NOT_FOUND_CODES = frozenset({2013, 1026})


def _get_max_duration_for_resolution(spec: dict[str, Any] | None, resolution: str) -> int | None:
    if not spec:
        return None
    mapping = spec.get("max_duration_by_resolution")
    if not isinstance(mapping, dict) or not mapping:
        return None
    target = (resolution or "").strip().lower()
    for key, val in mapping.items():
        if str(key).strip().lower() == target:
            try:
                return int(val)
            except (TypeError, ValueError):
                return None
    return None


def _resolution_ratio_to_dashscope_size(resolution: str, ratio: str) -> str:
    res_key = (resolution or "720P").strip().upper()
    ratio_key = (ratio or "").strip()
    if (res_key, ratio_key) in _DASHSCOPE_SIZE_MAP:
        return _DASHSCOPE_SIZE_MAP[(res_key, ratio_key)]
    if res_key == "480P":
        return "832*480"
    if res_key == "1080P":
        return "1920*1080"
    return "1280*720"


@dataclass
class VideoGenRequest:
    prompt: str
    mode: str = "i2v"
    first_frame: Path | None = None
    last_frame: Path | None = None
    ref_images: list[Path] = field(default_factory=list)
    duration_sec: int = 5
    resolution: str = "720P"
    ratio: str = "adaptive"
    generate_audio: bool = False
    negative_prompt: str = ""
    model: str = ""


@dataclass
class VideoPollResult:
    status: str  # queued | running | succeeded | failed | cancelled
    video_url: str = ""
    file_id: str = ""
    error_message: str = ""
    progress_pct: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    trace_ids: dict[str, str] = field(default_factory=dict)


@dataclass
class VideoGenResult:
    mp4_path: Path
    provider: str
    model: str
    task_id: str
    duration_sec: int
    resolution: str
    has_audio: bool
    elapsed_sec: float
    bytes_size: int
    source_url: str = ""
    is_hls: bool = False
    warnings: list[str] = field(default_factory=list)
    trace_ids: dict[str, str] = field(default_factory=dict)


def _default_repo_root() -> Path:
    return get_resource_root(Path(__file__).resolve().parent.parent)


def load_video_models_catalog(repo_root: Path | None = None) -> dict[str, Any]:
    root = Path(repo_root) if repo_root is not None else _default_repo_root()
    path = root / "presets" / "video_models.json"
    return json.loads(path.read_text(encoding="utf-8"))


def find_video_model_spec(catalog: dict[str, Any], provider_id: str, model_id: str) -> dict[str, Any] | None:
    if not catalog or not provider_id or not model_id:
        return None
    target_pid = provider_id.strip()
    target_mid = model_id.strip().lower()
    for provider in catalog.get("providers") or ():
        if provider.get("id") != target_pid:
            continue
        for model in provider.get("models") or ():
            if str(model.get("id") or "").strip().lower() == target_mid:
                return model
    return None


def compute_poll_timeout_sec(duration_sec: int) -> float:
    dur = int(duration_sec or 0)
    if dur <= 10:
        return 600.0
    if dur <= 20:
        return 900.0
    return 1200.0


def estimate_video_cost(
    catalog: dict[str, Any],
    provider_id: str,
    model_id: str,
    duration_sec: int,
    resolution: str,
    generate_audio: bool = False,
) -> dict[str, Any]:
    raw_dur = int(duration_sec or 0)
    res_key = (resolution or "").strip()
    usd_to_cny = float(catalog.get("usd_to_cny") or DEFAULT_USD_TO_CNY) if catalog else DEFAULT_USD_TO_CNY
    spec = find_video_model_spec(catalog, provider_id, model_id)
    pricing = (spec or {}).get("pricing") or {}
    currency = str(pricing.get("currency") or "CNY").upper()
    if raw_dur <= 0:
        return {
            "known": False,
            "currency": currency,
            "estimated_amount": None,
            "estimated_cny": None,
            "high_cost_warning": False,
            "note": "视频时长需大于或等于 1 秒",
        }
    dur = raw_dur
    if not spec:
        return {
            "known": False,
            "currency": "CNY",
            "estimated_amount": None,
            "estimated_cny": None,
            "high_cost_warning": dur >= 15,
            "note": "自定义模型暂无法估算单价，请以平台控制台为准",
        }

    unit = str(pricing.get("unit") or "sec").lower()
    rates: dict[str, Any] = pricing.get("rates") or {}
    note = str(pricing.get("note") or "")

    max_dur_for_res = _get_max_duration_for_resolution(spec, res_key)
    if max_dur_for_res is not None and dur > max_dur_for_res:
        return {
            "known": False,
            "currency": currency,
            "estimated_amount": None,
            "estimated_cny": None,
            "high_cost_warning": False,
            "unsupported_combo": True,
            "note": f"{res_key} 分辨率下最长仅支持 {max_dur_for_res} 秒",
        }

    amount: float | None = None
    if unit == "clip":
        key = f"{res_key}_{dur}"
        if key in rates:
            amount = float(rates[key])
        else:
            for rk, rv in rates.items():
                if rk.lower() == key.lower():
                    amount = float(rv)
                    break
    else:
        suffix = "_audio" if generate_audio else "_silent"
        candidates = (f"{res_key}{suffix}", res_key)
        for cand in candidates:
            if cand in rates:
                amount = float(rates[cand]) * dur
                break
            found = next((float(v) for k, v in rates.items() if k.lower() == cand.lower()), None)
            if found is not None:
                amount = found * dur
                break

    if amount is None:
        return {
            "known": False,
            "currency": currency,
            "estimated_amount": None,
            "estimated_cny": None,
            "high_cost_warning": dur >= 15,
            "note": note or "当前分辨率或时长暂无参考单价",
        }

    estimated_amount = round(amount, 4)
    estimated_cny = round(amount * usd_to_cny if currency == "USD" else amount, 2)
    return {
        "known": True,
        "currency": currency,
        "estimated_amount": estimated_amount,
        "estimated_cny": estimated_cny,
        "high_cost_warning": bool(estimated_cny >= 5.0 or dur >= 15),
        "note": note,
    }


def normalize_video_error(
    exc_or_msg: Any,
    provider_id: str = "",
    status_code: int | None = None,
    api_key: str = "",
) -> str:
    raw = str(exc_or_msg or "").strip()
    if api_key and len(api_key) >= 4:
        raw = raw.replace(api_key, "***")
    raw = redact_text(raw)
    low = raw.lower()
    provider_label = provider_id or "云端视频平台"

    is_html = "<!doctype" in low[:200] or "<html" in low[:200]
    snippet = ""
    if raw and not is_html:
        compact = re.sub(r"\s+", " ", raw).strip()
        if compact and compact.lower() not in (f"http {status_code}".lower() if status_code is not None else "", "unauthorized", "invalid_api_key", "forbidden"):
            snippet = compact[:120]

    detail_suffix = f"（平台提示：{snippet}）" if snippet else ""

    if status_code in (401, 403) or "invalid_api_key" in low or "unauthorized" in low or "authentication" in low:
        return f"{provider_label} 密钥无效或没有调用权限，请检查「设置 → 视频接口」中的密钥与区域。{detail_suffix}"
    if status_code == 404:
        return f"{provider_label} 未找到对应接口或模型（404），请检查基础地址与模型名称是否正确。{detail_suffix}"
    if status_code == 429 or "rate limit" in low or "too many requests" in low or "throttl" in low:
        return f"{provider_label} 请求过于频繁或额度不足（429），请稍后再试或检查账户余额。{detail_suffix}"
    if status_code == 400 or "invalid parameter" in low or "invalidparameter" in low:
        clean_400 = "接口返回了网页而非错误详情" if is_html else raw[:240]
        return f"{provider_label} 参数不被接受：{clean_400}"
    if status_code is not None and status_code >= 500:
        return f"{provider_label} 服务暂时异常（{status_code}），请稍后重试。{detail_suffix}"
    if "timed out" in low or "timeout" in low:
        return f"连接 {provider_label} 超时，请检查网络或稍后重试。"
    if "connection" in low or "max retries" in low:
        return f"无法连接到 {provider_label}，请检查接口地址与网络连接。"
    if is_html:
        return f"{provider_label} 返回了网页而非模型数据，请检查基础地址或代理设置。"
    return raw[:320] if raw else f"{provider_label} 请求失败，请稍后重试。"


def prepare_video_init_image_b64(
    image_path: Path,
    *,
    max_side: int = 2048,
    min_side: int = 256,
    max_bytes: int = MAX_INIT_IMAGE_BYTES,
    jpeg_quality: int = 90,
) -> str:
    """Flatten image onto opaque white RGB, clamp dimensions, and encode lowercase JPEG data URL."""
    src = Path(image_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到参考图片：{src}")
    with Image.open(src) as raw:
        im = _composite_white_rgb(raw)

    w, h = im.size
    if w <= 0 or h <= 0:
        raise RuntimeError(f"参考图片尺寸异常：{src.name}")

    scale = 1.0
    if max(w, h) > max_side:
        scale = max_side / float(max(w, h))
    elif min(w, h) < min_side:
        scale = min_side / float(min(w, h))
        if max(w, h) * scale > max_side:
            scale = max_side / float(max(w, h))

    if abs(scale - 1.0) > 1e-4:
        new_w = max(1, int(round(w * scale)))
        new_h = max(1, int(round(h * scale)))
        im = im.resize((new_w, new_h), Image.Resampling.LANCZOS)

    data = b""
    for q in (jpeg_quality, 82, 76, 70):
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=q, optimize=True)
        data = buf.getvalue()
        if len(data) <= max_bytes:
            break

    while len(data) > max_bytes and max(im.size) > 512:
        nw = max(256, int(im.width * 0.8))
        nh = max(256, int(im.height * 0.8))
        im = im.resize((nw, nh), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=70, optimize=True)
        data = buf.getvalue()

    if len(data) > max_bytes:
        raise RuntimeError(f"参考图片压缩后仍超过 {max_bytes // (1024 * 1024)} MB 上限。")

    encoded = base64.b64encode(data).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def prepare_resized_jpeg_bytes(image_path: Path, target_size: tuple[int, int], jpeg_quality: int = 90) -> bytes:
    """Pad image onto opaque white RGB at exact `WxH` JPEG bytes without cropping heads/feet."""
    tw, th = int(target_size[0]), int(target_size[1])
    if tw <= 0 or th <= 0:
        raise ValueError(f"目标尺寸无效：{target_size}")
    src = Path(image_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到参考图片：{src}")
    with Image.open(src) as raw:
        im = _composite_white_rgb(raw)
        padded = ImageOps.pad(im, (tw, th), method=Image.Resampling.LANCZOS, color=(255, 255, 255))
        buf = io.BytesIO()
        padded.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
        return buf.getvalue()


def _origin_key(url: str) -> tuple[str, str, int]:
    return cloud_http.normalized_origin_key(url)


def _resolve_video_ips(
    url: str,
    *,
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
) -> list[str]:
    """Resolve safe IPs while respecting literal IP blocks, private LAN opt-in, proxy-first & test mocks."""
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").strip().strip("[]")
    except ValueError:
        return []
    if not host or parsed.scheme.lower() not in ("http", "https"):
        return []

    is_ip_literal = False
    try:
        ip_obj = ipaddress.ip_address(host)
        is_ip_literal = True
        if not cloud_http._is_ip_allowed(ip_obj, allow_loopback=allow_loopback, allow_private_lan=allow_private_lan):
            return []
    except ValueError:
        is_ip_literal = False

    ips = _resolve_safe_public_ips(url, allow_loopback=allow_loopback)
    if not ips and allow_private_lan and _resolve_safe_public_ips is _ORIG_RESOLVE_SAFE_PUBLIC_IPS:
        ips = cloud_http.resolve_safe_public_ips(url, allow_loopback=allow_loopback, allow_private_lan=True)
    if ips:
        return ips
    if not is_ip_literal and _resolve_safe_public_ips is _ORIG_RESOLVE_SAFE_PUBLIC_IPS and cloud_http.should_use_proxy(url):
        return [""]
    return []


def download_video_with_meta(
    video_url: str,
    dst_path: Path,
    *,
    api_base: str = "",
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
    headers: dict[str, str] | None = None,
    max_bytes: int = MAX_VIDEO_DOWNLOAD_BYTES,
    cancel_event: threading.Event | None = None,
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Download a remote video via shared `cloud_media.download_media_safely` keeping mock hooks intact."""
    return cloud_media.download_media_safely(
        video_url,
        dst_path,
        media_kind="video",
        api_base=api_base,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
        headers=headers,
        max_bytes=max_bytes,
        cancel_event=cancel_event,
        progress_cb=progress_cb,
        stream_opener=_safe_http_stream,
        ip_resolver=lambda u, allow_loopback=False: _resolve_video_ips(
            u,
            allow_loopback=allow_loopback,
            allow_private_lan=allow_private_lan,
        ),
        loopback_checker=_is_loopback_host,
    )


def download_video_safely(
    video_url: str,
    dst_path: Path,
    *,
    api_base: str = "",
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
    headers: dict[str, str] | None = None,
    max_bytes: int = MAX_VIDEO_DOWNLOAD_BYTES,
    cancel_event: threading.Event | None = None,
    progress_cb: ProgressCallback | None = None,
) -> Path:
    """Stream-download a remote video with SSRF pinning, redirect guards, and atomic write."""
    meta = download_video_with_meta(
        video_url,
        dst_path,
        api_base=api_base,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
        headers=headers,
        max_bytes=max_bytes,
        cancel_event=cancel_event,
        progress_cb=progress_cb,
    )
    return Path(meta["path"])


def _parse_json_safe(resp: requests.Response) -> dict[str, Any]:
    try:
        dec = cloud_http.decode_response_content(resp)
        if dec:
            data = json.loads(dec.decode("utf-8", errors="replace"))
        else:
            data = resp.json()
        return data if isinstance(data, dict) else {"data": data}
    except Exception:
        try:
            data = resp.json()
            return data if isinstance(data, dict) else {"data": data}
        except Exception:
            return {"raw_text": (getattr(resp, "text", "") or "")[:600]}


def _extract_error_message(payload: dict[str, Any], status_code: int | None = None) -> str:
    for key in ("message", "msg", "error_message", "detail"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    err = payload.get("error")
    if isinstance(err, dict):
        for key in ("message", "code", "type"):
            val = err.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    elif isinstance(err, str) and err.strip():
        return err.strip()
    base_resp = payload.get("base_resp")
    if isinstance(base_resp, dict):
        msg = base_resp.get("status_msg")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    raw_text = payload.get("raw_text")
    if isinstance(raw_text, str) and raw_text.strip():
        return raw_text.strip()
    return f"HTTP {status_code}" if status_code is not None else "未知错误"


def _parse_openai_size(resolution: str, ratio: str = "") -> tuple[str, tuple[int, int]]:
    clean = (resolution or "").strip()
    match = _SIZE_RE.match(clean)
    if match:
        w, h = int(match.group(1)), int(match.group(2))
        if not (256 <= w <= 4096 and 256 <= h <= 4096):
            raise ValueError(f"OpenAI 视频尺寸超出允许范围（256–4096）：{clean}")
        return (f"{w}x{h}", (w, h))
    res_up = clean.upper()
    ratio_clean = (ratio or "").strip()
    if ratio_clean in ("9:16", "3:4"):
        mapped = _PORTRAIT_RES_TO_OPENAI_SIZE.get(res_up, "720x1280")
    elif ratio_clean == "1:1":
        mapped = _SQUARE_RES_TO_OPENAI_SIZE.get(res_up, "720x720")
    else:
        mapped = _RES_TO_OPENAI_SIZE.get(res_up, "1280x720")
    mw, mh = mapped.split("x", 1)
    return (mapped, (int(mw), int(mh)))


def _safe_resp_headers(resp: Any) -> dict[str, str]:
    raw_h = getattr(resp, "headers", None)
    if isinstance(raw_h, (dict, requests.structures.CaseInsensitiveDict)):
        return {str(k): str(v) for k, v in raw_h.items()}
    return {}


def _safe_resp_text(resp: Any) -> str:
    txt = getattr(resp, "text", None)
    return txt if isinstance(txt, str) else ""


def _is_private_lan_hostname(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().strip("[]").lower()
        if not host:
            return False
        if cloud_http.is_valid_private_lan_hostname(host):
            return True
        ip_obj = ipaddress.ip_address(host)
        return cloud_http.is_private_lan_ip(ip_obj)
    except ValueError:
        return False


def _infer_concrete_ratio(image_path: Path | None, requested_ratio: str) -> str:
    clean = (requested_ratio or "").strip()
    if clean and clean.lower() != "adaptive":
        return clean
    if image_path is not None and Path(image_path).is_file():
        try:
            with Image.open(image_path) as im:
                w, h = im.size
            if w > 0 and h > 0:
                aspect = w / float(h)
                candidates = (
                    ("16:9", 16 / 9),
                    ("4:3", 4 / 3),
                    ("1:1", 1.0),
                    ("3:4", 3 / 4),
                    ("9:16", 9 / 16),
                )
                return min(candidates, key=lambda item: abs(math.log(aspect / item[1])))[0]
        except OSError:
            pass
    return "1:1"


class BaseCloudVideoAdapter:
    """Common submission, polling, SSRF-safe request & download lifecycle."""

    provider_id: str = ""
    poll_interval_min: float = 3.0
    poll_interval_max: float = 6.0

    def __init__(
        self,
        settings: dict[str, Any],
        *,
        catalog: dict[str, Any] | None = None,
        tmp_dir: Path | None = None,
        data_dir: Path | None = None,
    ) -> None:
        self.settings = dict(settings or {})
        self.catalog = catalog if catalog is not None else load_video_models_catalog()
        self.tmp_dir = tmp_dir
        self.data_dir = Path(data_dir) if data_dir is not None else None
        raw_base = str(self.settings.get("video_api_base") or "").strip()
        self.exact_url = bool(self.settings.get("video_exact_url"))
        if raw_base.endswith("#"):
            self.exact_url = True
            raw_base = raw_base[:-1]
        if self.provider_id == "openai_video":
            norm_base, is_exact = cloud_http.normalize_cloud_url(
                raw_base,
                exact_url=self.exact_url,
                strip_admin_suffix=True,
            )
            self.api_base = norm_base.rstrip("/")
            self.exact_url = is_exact
        else:
            self.api_base = raw_base.rstrip("/")
        self.api_key = str(self.settings.get("video_api_key") or "").strip()
        self.default_model = str(self.settings.get("video_model") or "").strip()
        self.allow_private_lan = bool(self.settings.get("allow_private_cloud_relay"))
        self._active_key_override: str = ""
        self._active_base_override: str = ""
        self._task_meta_store: dict[str, dict[str, Any]] = {}
        self.backup_base = str(self.settings.get("video_backup_base") or "").strip().rstrip("/")
        self.auth_mode = str(self.settings.get("video_auth_mode") or "auto").strip().lower()
        self.key_pool_mode = str(self.settings.get("video_key_pool_mode") or "client_rotate").strip().lower()
        self.dialect = str(self.settings.get("video_dialect") or "auto").strip().lower()
        if self.api_key:
            register_secret(self.api_key)
            for kpart in cloud_http.split_key_pool(self.api_key, self.key_pool_mode):
                if len(kpart) >= 4:
                    register_secret(kpart)

    def export_task_meta(self, task_id: str) -> dict[str, Any]:
        """Export persisted routing metadata for crash/restart recovery."""
        meta = dict(self._task_meta_store.get(task_id) or {})
        meta.setdefault("api_base", self.api_base)
        meta.setdefault("auth_mode", self.auth_mode)
        meta.setdefault("dialect", self.dialect)
        return meta

    def import_task_meta(self, task_id: str, meta: dict[str, Any]) -> None:
        if isinstance(meta, dict):
            self._task_meta_store[task_id] = dict(meta)

    def _active_api_key(self) -> str:
        if self._active_key_override:
            return self._active_key_override
        keys = cloud_http.split_key_pool(self.api_key, self.key_pool_mode)
        return keys[0] if keys else self.api_key

    def _auth_headers(self) -> dict[str, str]:
        hdrs, _ = self._auth_headers_and_params(default_mode="bearer")
        return hdrs

    def _effective_model(self, req_model: str = "") -> str:
        model = (req_model or self.default_model or "").strip()
        if not model:
            for p in self.catalog.get("providers") or ():
                if p.get("id") == self.provider_id:
                    model = str(p.get("default_model") or "").strip()
                    break
        return model

    def _allow_loopback(self) -> bool:
        return bool(self.api_base) and _is_loopback_host(self.api_base)

    def _active_api_key(self) -> str:
        keys = cloud_http.split_key_pool(self.api_key, self.key_pool_mode)
        return keys[0] if keys else self.api_key

    def _validate_base_and_key(self) -> None:
        if not self.api_base or not self.api_key:
            raise RuntimeError("尚未填写视频接口地址或访问密钥，请先在「设置 → 视频接口」中配置。")
        if "\x00" in self.api_base:
            raise RuntimeError("视频接口地址包含非法字符。")
        try:
            parsed = urllib.parse.urlparse(self.api_base)
            _ = parsed.port
        except ValueError as exc:
            raise RuntimeError("视频接口地址格式或端口无效。") from exc
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise RuntimeError("视频接口地址格式无效，请以 http:// 或 https:// 开头。")
        if parsed.username is not None or parsed.password is not None:
            raise RuntimeError("视频接口地址不允许包含内嵌账号密码。")
        if parsed.fragment:
            raise RuntimeError("视频接口地址请勿包含锚点。")
        if parsed.query:
            if self.provider_id == "openai_video":
                qkeys = {k.lower() for k, _ in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)}
                if not qkeys.issubset(_SAFE_RELAY_QUERY_KEYS):
                    raise RuntimeError("视频接口地址包含不支持的查询参数，仅支持 api-version 或 key。")
            else:
                raise RuntimeError("视频接口地址请勿包含查询参数或锚点。")
        if parsed.scheme == "http" and not _is_loopback_host(self.api_base):
            if not (self.allow_private_lan and _is_private_lan_hostname(self.api_base)):
                raise RuntimeError("远程视频接口地址必须使用 https://（仅本机回环地址或已开启内网中继时的局域网地址允许 http://）。")

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._active_api_key()}"}

    def _auth_headers_and_params(
        self,
        model: str = "",
        *,
        default_mode: str = "bearer",
    ) -> tuple[dict[str, str], dict[str, str]]:
        mode = self.auth_mode if self.auth_mode not in ("", "auto") else default_mode
        hdrs, params = cloud_http.build_auth_headers_and_params(
            self._active_api_key(),
            auth_mode=mode,
            model=model,
        )
        return hdrs, params

    def _request_raw(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
        cancel_event: threading.Event | None = None,
        **kwargs: Any,
    ) -> requests.Response:
        allow_loopback = self._allow_loopback()
        safe_ips = _resolve_video_ips(url, allow_loopback=allow_loopback, allow_private_lan=self.allow_private_lan)
        if not safe_ips:
            raise RuntimeError("视频接口地址未通过安全校验（已拦截非法或内网地址）。")
        merged_headers = dict(headers) if headers else {}
        merged_headers.setdefault("User-Agent", cloud_http.DEFAULT_USER_AGENT)
        req_kwargs = dict(kwargs)
        if cancel_event is not None:
            req_kwargs["cancel_event"] = cancel_event
        return _safe_http_request(method, url, pinned_ip=safe_ips[0], headers=merged_headers, timeout=timeout, **req_kwargs)

    def _check_response_errors(
        self,
        resp: Any,
        payload: dict[str, Any],
        *,
        allow_error_status: bool,
    ) -> None:
        status_code = int(getattr(resp, "status_code", 0) or 0)
        if allow_error_status:
            return
        raw_hdrs = _safe_resp_headers(resp)
        traces = cloud_http.extract_trace_ids(raw_hdrs, payload)
        if 300 <= status_code < 400:
            loc = raw_hdrs.get("Location") or raw_hdrs.get("location") or ""
            hint = f"（目标：{redact_text(loc[:80])}）" if loc else ""
            raise CloudAPIError(
                f"{self.provider_id} 接口发生重定向（HTTP {status_code}）{hint}，请直接使用最终接口地址。",
                category="network",
                status_code=status_code,
                trace_ids=traces,
            )
        if status_code >= 400:
            err_msg = _extract_error_message(payload, status_code)
            raise CloudAPIError(
                normalize_video_error(err_msg, self.provider_id, status_code, self._active_api_key()),
                category="auth" if status_code in (401, 403) else ("rate_limit" if status_code == 429 else "relay"),
                status_code=status_code,
                trace_ids=traces,
            )
        if status_code == 200:
            raw_text = _safe_resp_text(resp) or str(payload.get("raw_text") or "")
            check_payload: Any = payload
            if self.provider_id == "minimax_video" and isinstance(payload, dict) and "base_resp" in payload:
                check_payload = {k: v for k, v in payload.items() if k != "base_resp"}
            embedded = cloud_http.detect_embedded_error(status_code, raw_hdrs, raw_text, check_payload)
            if embedded:
                raise CloudAPIError(
                    normalize_video_error(embedded["message"], self.provider_id, status_code, self._active_api_key()),
                    category=str(embedded.get("category") or "relay"),
                    status_code=status_code,
                    trace_ids=traces,
                    retryable=bool(embedded.get("retryable")),
                )

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
        allow_error_status: bool = False,
        cancel_event: threading.Event | None = None,
        **kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        try:
            resp = self._request_raw(method, url, headers=headers, timeout=timeout, cancel_event=cancel_event, **kwargs)
        except _RETRYABLE_NETWORK_EXCEPTIONS as exc:
            raise CloudAPIError(
                normalize_video_error(exc, self.provider_id, api_key=self._active_api_key()),
                category="network",
                retryable=True,
            ) from exc
        except requests.RequestException as exc:
            raise CloudAPIError(
                normalize_video_error(exc, self.provider_id, api_key=self._active_api_key()),
                category="network",
            ) from exc

        payload = _parse_json_safe(resp)
        self._check_response_errors(resp, payload, allow_error_status=allow_error_status)
        return resp.status_code, payload

    def _request_json_with_retry(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
        allow_error_status: bool = False,
        max_retries: int = 5,
        allow_404_grace_sec: float = 0.0,
        started_at: float | None = None,
        raise_transient_on_exhaust: bool = False,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        **kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        t_origin = started_at if started_at is not None else time.time()
        grace_404_used = 0
        for attempt in range(max(0, int(max_retries)) + 1):
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消云端视频任务")
            try:
                resp = self._request_raw(
                    method,
                    url,
                    headers=headers,
                    timeout=timeout,
                    cancel_event=cancel_event,
                    **kwargs,
                )
            except _RETRYABLE_NETWORK_EXCEPTIONS as exc:
                if attempt >= max_retries:
                    err_cls = _TransientPollError if raise_transient_on_exhaust else CloudAPIError
                    raise err_cls(
                        normalize_video_error(exc, self.provider_id, api_key=self._active_api_key()),
                        category="network",
                        retryable=True,
                    ) from exc
                delay = _RETRY_BACKOFF_SCHEDULE[min(attempt, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                if deadline is not None:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        err_cls = _TransientPollError if raise_transient_on_exhaust else CloudAPIError
                        raise err_cls(
                            normalize_video_error(exc, self.provider_id, api_key=self._active_api_key()),
                            category="timeout",
                            retryable=True,
                        ) from exc
                    delay = min(delay, remaining)
                self._sleep_interruptible(delay, cancel_event)
                continue
            except requests.RequestException as exc:
                raise CloudAPIError(
                    normalize_video_error(exc, self.provider_id, api_key=self._active_api_key()),
                    category="network",
                ) from exc

            payload = _parse_json_safe(resp)
            status_code = int(getattr(resp, "status_code", 0) or 0)
            raw_hdrs = _safe_resp_headers(resp)
            if not allow_error_status and status_code in _RETRYABLE_HTTP_STATUSES and attempt < max_retries:
                retry_after = (
                    cloud_http.parse_retry_after(raw_hdrs.get("Retry-After") or raw_hdrs.get("retry-after"))
                    if status_code == 429
                    else None
                )
                delay = (
                    retry_after
                    if retry_after is not None
                    else _RETRY_BACKOFF_SCHEDULE[min(attempt, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                )
                if deadline is not None:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        err_msg = _extract_error_message(payload, status_code)
                        err_cls = _TransientPollError if raise_transient_on_exhaust else CloudAPIError
                        raise err_cls(
                            normalize_video_error(err_msg, self.provider_id, status_code, self._active_api_key()),
                            category="rate_limit" if status_code == 429 else "relay",
                            status_code=status_code,
                            trace_ids=cloud_http.extract_trace_ids(raw_hdrs, payload),
                            retryable=True,
                        )
                    delay = min(delay, remaining)
                self._sleep_interruptible(delay, cancel_event)
                continue
            if (
                not allow_error_status
                and status_code == 404
                and allow_404_grace_sec > 0
                and grace_404_used < 4
                and (time.time() - t_origin) < allow_404_grace_sec
                and attempt < max_retries
            ):
                grace_404_used += 1
                delay = min(2.0, 0.6 * grace_404_used)
                if deadline is not None:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        break
                    delay = min(delay, remaining)
                self._sleep_interruptible(delay, cancel_event)
                continue
            if not allow_error_status and status_code in _RETRYABLE_HTTP_STATUSES and raise_transient_on_exhaust:
                err_msg = _extract_error_message(payload, status_code)
                raise _TransientPollError(
                    normalize_video_error(err_msg, self.provider_id, status_code, self._active_api_key()),
                    category="rate_limit" if status_code == 429 else "relay",
                    status_code=status_code,
                    trace_ids=cloud_http.extract_trace_ids(raw_hdrs, payload),
                    retryable=True,
                )
            self._check_response_errors(resp, payload, allow_error_status=allow_error_status)
            return status_code, payload
        err_cls = _TransientPollError if raise_transient_on_exhaust else CloudAPIError
        raise err_cls(
            normalize_video_error("请求重试耗尽", self.provider_id, api_key=self._active_api_key()),
            category="network",
            retryable=True,
        )

    def validate_request(self, req: VideoGenRequest, model: str) -> None:
        self._validate_base_and_key()
        if not (req.prompt or "").strip():
            raise ValueError("视频动作描述不能为空。")
        mode = (req.mode or "i2v").strip().lower()
        if mode not in VALID_VIDEO_MODES:
            raise ValueError(f"不支持的视频生成模式：{mode}")
        if int(req.duration_sec or 0) < 1:
            raise ValueError("视频时长必须大于或等于 1 秒。")
        if mode in ("i2v", "fl2v") and req.first_frame is None:
            raise ValueError("图生视频或首尾帧模式必须提供首帧图片。")
        if mode == "fl2v" and req.last_frame is None:
            raise ValueError("首尾帧模式必须同时提供尾帧图片。")
        if mode == "r2v" and not req.ref_images:
            raise ValueError("多图参考模式至少需要提供 1 张参考图片。")
        if not model:
            raise ValueError("未指定视频模型名称。")
        spec = find_video_model_spec(self.catalog, self.provider_id, model)
        if spec:
            allowed_modes = [str(m).strip().lower() for m in (spec.get("modes") or ()) if str(m).strip()]
            if allowed_modes and mode not in allowed_modes:
                raise ValueError(f"模型 {model} 不支持「{mode}」模式，仅支持：{', '.join(allowed_modes)}")
            allowed_res = [str(r).strip().upper() for r in (spec.get("resolutions") or ()) if str(r).strip()]
            req_res_up = str(req.resolution or "").strip().upper()
            # Skip strict mismatch when caller/UI uses generic tier (`720P`/`1080P`) for WxH models (`1280x720`)
            uses_wxh = any("X" in r for r in allowed_res)
            if allowed_res and req_res_up and not (uses_wxh and req_res_up.endswith("P")) and req_res_up not in allowed_res:
                raise ValueError(f"模型 {model} 不支持 {req.resolution} 分辨率，仅支持：{', '.join(allowed_res)}")
            if spec.get("max_ref_images") is not None and mode == "r2v":
                max_refs = int(spec["max_ref_images"])
                if len(req.ref_images) > max_refs:
                    raise ValueError(f"模型 {model} 多图参考最多支持 {max_refs} 张图片，当前传入 {len(req.ref_images)} 张。")
            max_dur_res = _get_max_duration_for_resolution(spec, req.resolution)
            if max_dur_res is not None and int(req.duration_sec) > max_dur_res:
                raise ValueError(f"模型 {model} 在 {req.resolution} 分辨率下最长仅支持 {max_dur_res} 秒。")

    def submit_task(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        raise NotImplementedError

    def _build_dialect_poll_url(self, suffix: str, *, append_tid: str = "") -> str:
        """Build polling/download URL safely even when submit endpoint used `exact_url=True`."""
        if not self.exact_url:
            return cloud_http.build_endpoint_url(self.api_base, suffix, exact_url=False)
        sp = urllib.parse.urlsplit(self.api_base)
        if append_tid:
            clean_path = sp.path.rstrip("/")
            if not clean_path.endswith(f"/{append_tid}"):
                clean_path = f"{clean_path}/{append_tid}"
            return urllib.parse.urlunsplit((sp.scheme, sp.netloc, clean_path, sp.query, ""))
        origin_root = urllib.parse.urlunsplit((sp.scheme, sp.netloc, "", "", ""))
        return cloud_http.build_endpoint_url(origin_root, suffix, exact_url=False)

    def poll_task(
        self,
        task_id: str,
        model: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        started_at: float | None = None,
    ) -> VideoPollResult:
        raise NotImplementedError

    def resolve_download_url(
        self,
        poll_res: VideoPollResult,
        model: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> str:
        return poll_res.video_url

    def get_download_headers(self, video_url: str, model: str = "") -> dict[str, str]:
        return {}

    def cancel_task(self, task_id: str, model: str = "") -> bool:
        return False

    def test_connection(self) -> dict[str, Any]:
        raise NotImplementedError

    def _sleep_interruptible(
        self,
        seconds: float,
        cancel_event: threading.Event | None,
        shutdown_event: threading.Event | None = None,
    ) -> None:
        if shutdown_event is not None and shutdown_event.is_set():
            raise _AppShutdownPause("服务正在关闭，已暂停本地轮询并保留恢复记录。")
        if cancel_event is None and shutdown_event is None:
            time.sleep(seconds)
            return
        remaining = max(0.0, seconds)
        step = 0.25 if shutdown_event is not None else remaining
        deadline = time.monotonic() + remaining
        while True:
            if shutdown_event is not None and shutdown_event.is_set():
                raise _AppShutdownPause("服务正在关闭，已暂停本地轮询并保留恢复记录。")
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("已取消云端视频任务")
            left = deadline - time.monotonic()
            if left <= 0:
                return
            wait_s = min(step, left) if shutdown_event is not None else left
            if cancel_event is not None:
                if cancel_event.wait(timeout=wait_s):
                    raise InterruptedError("已取消云端视频任务")
            else:
                time.sleep(wait_s)

    def generate_video(
        self,
        req: VideoGenRequest,
        output_mp4_path: Path,
        *,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        shutdown_event: threading.Event | None = None,
        on_task_submitted: Callable[[str], None] | None = None,
    ) -> VideoGenResult:
        model = self._effective_model(req.model)
        self.validate_request(req, model)
        t0 = time.time()
        if shutdown_event and shutdown_event.is_set():
            raise _AppShutdownPause("服务正在关闭，未提交视频任务。")
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("已取消云端视频任务")

        if progress_cb:
            progress_cb(5, 100, f"正在向 {self.provider_id} 提交视频任务…")

        # Pre-write pending billing intent before unbilled submit POST
        cloud_http.append_cloud_audit_record(
            self.data_dir,
            {
                "kind": "video_submit",
                "phase": "pending",
                "provider": self.provider_id,
                "model": model,
                "mode": req.mode,
                "duration_sec": int(req.duration_sec),
                "resolution": str(req.resolution),
            },
            extra_secrets=(self._active_api_key(),),
        )
        # Multi-base & key-pool failover ONLY during unbilled submit stage; lock winning (base, key) once task_id returns
        bases = [self.api_base]
        if self.backup_base and self.backup_base != self.api_base:
            bases.append(self.backup_base)
        keys = cloud_http.split_key_pool(self.api_key, self.key_pool_mode) or [self.api_key]
        orig_base = self.api_base
        task_id = ""
        last_sub_exc: Exception | None = None
        locked_base = orig_base
        locked_key = self._active_api_key()
        for b_idx, cur_base in enumerate(bases):
            self.api_base = cur_base
            for k_idx, cur_key in enumerate(keys):
                self._active_key_override = cur_key
                try:
                    import inspect as _ins

                    _sig = _ins.signature(self.submit_task)
                    if "cancel_event" in _sig.parameters or any(
                        p.kind == _ins.Parameter.VAR_KEYWORD for p in _sig.parameters.values()
                    ):
                        task_id = self.submit_task(req, model, cancel_event=cancel_event)
                    else:
                        task_id = self.submit_task(req, model)
                    locked_base = cur_base
                    locked_key = cur_key
                    last_sub_exc = None
                    break
                except CloudAPIError as exc:
                    last_sub_exc = exc
                    if k_idx + 1 < len(keys) and exc.status_code in (401, 402, 403, 429) and exc.category != "deprecated":
                        continue
                    if b_idx + 1 < len(bases) and exc.status_code in (401, 402, 403, 404, 429) and exc.category != "deprecated":
                        break
                    raise
                except _RETRYABLE_NETWORK_EXCEPTIONS as net_exc:
                    last_sub_exc = net_exc
                    if b_idx + 1 < len(bases):
                        break
                    raise
            if last_sub_exc is None:
                break
        if last_sub_exc is not None:
            self.api_base = orig_base
            self._active_key_override = ""
            raise last_sub_exc
        self.api_base = locked_base
        self._active_key_override = locked_key
        if not task_id:
            raise RuntimeError(normalize_video_error("平台未返回任务编号", self.provider_id, api_key=self._active_api_key()))

        if on_task_submitted is not None:
            on_task_submitted(task_id)
        cloud_http.append_cloud_audit_record(
            self.data_dir,
            {
                "kind": "video_submit",
                "provider": self.provider_id,
                "model": model,
                "mode": req.mode,
                "duration_sec": int(req.duration_sec),
                "resolution": str(req.resolution),
                "task_id": task_id,
            },
            extra_secrets=(self._active_api_key(),),
        )
        return self.resume_from_task_id(
            task_id,
            model,
            output_mp4_path,
            duration_sec=int(req.duration_sec),
            resolution=str(req.resolution),
            has_audio=bool(req.generate_audio),
            started_at=t0,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            shutdown_event=shutdown_event,
        )

    def resume_from_task_id(
        self,
        task_id: str,
        model: str,
        output_mp4_path: Path,
        *,
        duration_sec: int = 5,
        resolution: str = "720P",
        has_audio: bool = False,
        started_at: float | None = None,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        shutdown_event: threading.Event | None = None,
        allow_one_overdue_poll: bool = False,
    ) -> VideoGenResult:
        """Poll an already-submitted remote video task and safely download the resulting file."""
        t0 = float(started_at) if started_at is not None else time.time()
        timeout_sec = compute_poll_timeout_sec(duration_sec)
        deadline = t0 + timeout_sec
        interval = max(0.01, float(self.poll_interval_min))
        max_interval = max(interval, float(self.poll_interval_max))
        consecutive_poll_errors = 0
        final_poll: VideoPollResult | None = None

        # Force at least one live poll_task() on crash/restart recovery even if original deadline elapsed
        first_recovery_poll = bool(allow_one_overdue_poll and time.time() > deadline)
        while True:
            if shutdown_event and shutdown_event.is_set():
                raise _AppShutdownPause("服务正在关闭，已暂停本地轮询并保留恢复记录。")
            if cancel_event and cancel_event.is_set():
                try:
                    self.cancel_task(task_id, model)
                except Exception:
                    pass
                raise InterruptedError("已取消云端视频任务")
            if time.time() > deadline and not first_recovery_poll:
                # Never auto-cancel on local polling timeout; remote task may already be billed and finishing.
                raise CloudAPIError(
                    f"云端视频生成超时（超过 {int(timeout_sec // 60)} 分钟），远端任务编号：{task_id}，请稍后核对平台记录或重启后自动恢复。",
                    category="timeout",
                    trace_ids={"body_task_id": task_id},
                )
            first_recovery_poll = False

            try:
                import inspect as _ins

                _psig = _ins.signature(self.poll_task)
                if "started_at" in _psig.parameters or any(
                    p.kind == _ins.Parameter.VAR_KEYWORD for p in _psig.parameters.values()
                ):
                    poll_res = self.poll_task(task_id, model, cancel_event=cancel_event, deadline=deadline, started_at=t0)
                else:
                    poll_res = self.poll_task(task_id, model, cancel_event=cancel_event, deadline=deadline)
            except _TransientPollError as exc:
                consecutive_poll_errors += 1
                if consecutive_poll_errors > 5:
                    raise CloudAPIError(
                        f"{exc}（远端任务编号：{task_id}）",
                        category=exc.category,
                        status_code=exc.status_code,
                        trace_ids={**exc.trace_ids, "body_task_id": task_id},
                    ) from exc
                delay = _RETRY_BACKOFF_SCHEDULE[min(consecutive_poll_errors - 1, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                try:
                    self._sleep_interruptible(min(delay, max(0.0, deadline - time.time())), cancel_event, shutdown_event)
                except InterruptedError:
                    try:
                        self.cancel_task(task_id, model)
                    except Exception:
                        pass
                    raise
                continue
            except _RETRYABLE_NETWORK_EXCEPTIONS as exc:
                consecutive_poll_errors += 1
                if consecutive_poll_errors > 5:
                    try:
                        self.cancel_task(task_id, model)
                    except Exception:
                        pass
                    raise RuntimeError(normalize_video_error(exc, self.provider_id, api_key=self._active_api_key())) from exc
                delay = _RETRY_BACKOFF_SCHEDULE[min(consecutive_poll_errors - 1, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                try:
                    self._sleep_interruptible(min(delay, max(0.0, deadline - time.time())), cancel_event, shutdown_event)
                except InterruptedError:
                    try:
                        self.cancel_task(task_id, model)
                    except Exception:
                        pass
                    raise
                continue
            consecutive_poll_errors = 0
            if poll_res.status == "succeeded":
                final_poll = poll_res
                break
            if poll_res.status == "cancelled":
                raise InterruptedError("云端视频任务已取消")
            if poll_res.status in ("failed", "moderated"):
                msg = poll_res.error_message or "云端任务执行失败"
                raise CloudAPIError(
                    normalize_video_error(msg, self.provider_id, api_key=self._active_api_key()),
                    category="safety" if poll_res.status == "moderated" else "relay",
                    trace_ids={**poll_res.trace_ids, "body_task_id": task_id},
                )

            if progress_cb:
                if poll_res.progress_pct is not None:
                    pct = max(10, min(85, int(10 + poll_res.progress_pct * 0.75)))
                else:
                    elapsed_poll = max(0.0, time.time() - t0)
                    pct = min(84, 12 + int(72 * (1.0 - math.exp(-elapsed_poll / 120.0))))
                label = "正在排队等待云端生成…" if poll_res.status == "queued" else "云端正在渲染视频画面…"
                progress_cb(pct, 100, label)

            try:
                self._sleep_interruptible(interval, cancel_event, shutdown_event)
            except InterruptedError:
                try:
                    self.cancel_task(task_id, model)
                except Exception:
                    pass
                raise
            interval = min(max_interval, interval * 1.25)

        if shutdown_event and shutdown_event.is_set():
            raise _AppShutdownPause("服务正在关闭，已暂停下载并保留恢复记录。")
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("已取消云端视频任务")
        assert final_poll is not None
        video_url = self.resolve_download_url(final_poll, model, cancel_event=cancel_event, deadline=deadline)
        if not video_url:
            raise CloudAPIError(
                "云端任务显示完成，但未返回视频下载地址。",
                category="relay",
                trace_ids={**final_poll.trace_ids, "body_task_id": task_id},
            )

        if progress_cb:
            progress_cb(86, 100, "正在下载云端生成视频…")
        import inspect as _ins

        _dh_sig = _ins.signature(self.get_download_headers)
        if "model" in _dh_sig.parameters or any(
            p.kind == _ins.Parameter.VAR_KEYWORD for p in _dh_sig.parameters.values()
        ):
            dl_headers = self.get_download_headers(video_url, model=model)
        else:
            dl_headers = self.get_download_headers(video_url)
        dl_meta = download_video_with_meta(
            video_url,
            Path(output_mp4_path),
            api_base=self.api_base,
            allow_loopback=self._allow_loopback(),
            allow_private_lan=self.allow_private_lan,
            headers=dl_headers,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
        out_path = Path(dl_meta["path"])
        if progress_cb:
            progress_cb(100, 100, "云端视频下载完成")

        traces = {**final_poll.trace_ids, "body_task_id": task_id}
        return VideoGenResult(
            mp4_path=out_path,
            provider=self.provider_id,
            model=model,
            task_id=task_id,
            duration_sec=int(duration_sec),
            resolution=str(resolution),
            has_audio=bool(has_audio),
            elapsed_sec=round(time.time() - t0, 2),
            bytes_size=int(dl_meta.get("bytes_size") or out_path.stat().st_size),
            source_url=str(dl_meta.get("final_url") or video_url),
            is_hls=bool(dl_meta.get("is_hls")),
            trace_ids=traces,
        )


class DashScopeWanAdapter(BaseCloudVideoAdapter):
    """Alibaba Cloud Model Studio (DashScope) Wan 2.2–3.0 & HappyWan adapter."""

    provider_id = "dashscope_wan"

    def _requires_workspace_domain(self, model: str) -> bool:
        low = model.lower()
        if low.startswith("happywan") or low.startswith("wan3.0"):
            return True
        spec = find_video_model_spec(self.catalog, self.provider_id, model)
        return bool(spec and spec.get("requires_workspace_domain"))

    def validate_request(self, req: VideoGenRequest, model: str) -> None:
        super().validate_request(req, model)
        host = (urllib.parse.urlparse(self.api_base).hostname or "").lower()
        if self._requires_workspace_domain(model) and host in _DASHSCOPE_PUBLIC_HOSTS:
            raise ValueError(
                f"模型 {model} 不支持百炼公共域名 {host}，请先在「设置 → 视频接口」中填入工作空间专属域名："
                "https://{WorkspaceId}.{region}.maas.aliyuncs.com/api/v1"
            )

    def _uses_unified_media_schema(self, model: str) -> bool:
        spec = find_video_model_spec(self.catalog, self.provider_id, model)
        if spec and str(spec.get("api_schema") or "").strip().lower() == "unified_media":
            return True
        low = (model or "").strip().lower()
        return low.startswith(("wan2.7-", "wan3.0-", "happywan"))

    def submit_task(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        mode = req.mode.lower()
        low_model = model.lower()
        is_unified = self._uses_unified_media_schema(model)
        is_dedicated_kf2v = (not is_unified) and ("kf2v" in low_model)
        is_wan26_r2v = low_model.startswith("wan2.6-r2v")
        res_upper = str(req.resolution or "720P").upper()
        endpoint = (
            "/services/aigc/image2video/video-synthesis"
            if is_dedicated_kf2v
            else "/services/aigc/video-generation/video-synthesis"
        )
        input_payload: dict[str, Any] = {"prompt": req.prompt.strip()}
        if (req.negative_prompt or "").strip():
            input_payload["negative_prompt"] = req.negative_prompt.strip()

        params: dict[str, Any] = {
            "duration": int(req.duration_sec),
            "prompt_extend": False,
        }
        spec = find_video_model_spec(self.catalog, self.provider_id, model)
        if (spec is not None and spec.get("supports_audio_toggle")) or (spec is None and req.generate_audio):
            params["audio"] = bool(req.generate_audio)

        if is_dedicated_kf2v:
            params["resolution"] = res_upper
            if req.first_frame:
                input_payload["first_frame_url"] = prepare_video_init_image_b64(req.first_frame)
            if req.last_frame:
                input_payload["last_frame_url"] = prepare_video_init_image_b64(req.last_frame)
        elif is_unified:
            params["resolution"] = res_upper
            req_ratio = (req.ratio or "").strip()
            if mode in ("t2v", "r2v"):
                if not req_ratio or req_ratio.lower() == "adaptive":
                    ref_for_ratio = req.ref_images[0] if req.ref_images else None
                    params["ratio"] = _infer_concrete_ratio(ref_for_ratio, req_ratio)
                else:
                    params["ratio"] = req_ratio
            elif req_ratio and req_ratio.lower() != "adaptive":
                params["ratio"] = req_ratio
            media_items: list[dict[str, str]] = []
            if mode in ("i2v", "fl2v") and req.first_frame:
                media_items.append({"type": "first_frame", "url": prepare_video_init_image_b64(req.first_frame)})
            if mode == "fl2v" and req.last_frame:
                media_items.append({"type": "last_frame", "url": prepare_video_init_image_b64(req.last_frame)})
            if mode == "r2v":
                for img_p in req.ref_images:
                    media_items.append({"type": "reference_image", "url": prepare_video_init_image_b64(img_p)})
            if media_items:
                input_payload["media"] = media_items
        elif is_wan26_r2v:
            r2v_ratio = (
                _infer_concrete_ratio(req.ref_images[0], req.ratio)
                if (req.ref_images and (not req.ratio or req.ratio.lower() == "adaptive"))
                else req.ratio
            )
            params["size"] = _resolution_ratio_to_dashscope_size(req.resolution, r2v_ratio)
            input_payload["reference_urls"] = [prepare_video_init_image_b64(p) for p in req.ref_images]
        elif mode == "t2v":
            params["size"] = _resolution_ratio_to_dashscope_size(req.resolution, req.ratio)
        else:
            params["resolution"] = res_upper
            if mode == "fl2v":
                if req.first_frame:
                    input_payload["img_url"] = prepare_video_init_image_b64(req.first_frame)
                if req.last_frame:
                    input_payload["last_frame_url"] = prepare_video_init_image_b64(req.last_frame)
                params["task_type"] = "kf2v"
            elif mode == "i2v":
                if req.first_frame:
                    input_payload["img_url"] = prepare_video_init_image_b64(req.first_frame)
            elif mode == "r2v":
                input_payload["reference_urls"] = [prepare_video_init_image_b64(p) for p in req.ref_images]

        headers = {**self._auth_headers(), "X-DashScope-Async": "enable", "Content-Type": "application/json"}
        body = {"model": model, "input": input_payload, "parameters": params}
        _, payload = self._request_json(
            "POST",
            f"{self.api_base}{endpoint}",
            headers=headers,
            json=body,
            timeout=120.0,
            cancel_event=cancel_event,
        )
        output = payload.get("output") if isinstance(payload.get("output"), dict) else {}
        return str(output.get("task_id") or payload.get("task_id") or "").strip()

    def poll_task(
        self,
        task_id: str,
        model: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        started_at: float | None = None,
    ) -> VideoPollResult:
        _, payload = self._request_json_with_retry(
            "GET",
            f"{self.api_base}/tasks/{urllib.parse.quote(task_id, safe='')}",
            headers=self._auth_headers(),
            timeout=30.0,
            raise_transient_on_exhaust=True,
            cancel_event=cancel_event,
            deadline=deadline,
            started_at=started_at,
        )
        output = payload.get("output") if isinstance(payload.get("output"), dict) else {}
        raw_status = str(output.get("task_status") or payload.get("task_status") or "").strip().upper()
        if not raw_status:
            return VideoPollResult(
                status="failed",
                error_message=str(output.get("message") or payload.get("message") or "百炼未返回任务状态"),
                raw=payload,
            )
        if raw_status == "SUCCEEDED":
            return VideoPollResult(status="succeeded", video_url=str(output.get("video_url") or ""), raw=payload)
        if raw_status in ("FAILED", "UNKNOWN", "EXPIRED"):
            return VideoPollResult(
                status="failed",
                error_message=str(output.get("message") or payload.get("message") or raw_status),
                raw=payload,
            )
        if raw_status in ("CANCELED", "CANCELLED"):
            return VideoPollResult(status="cancelled", raw=payload)
        if raw_status == "PENDING":
            return VideoPollResult(status="queued", raw=payload)
        return VideoPollResult(status="running", raw=payload)

    def test_connection(self) -> dict[str, Any]:
        model = self._effective_model()
        try:
            self._validate_base_and_key()
            host = (urllib.parse.urlparse(self.api_base).hostname or "").lower()
            if self._requires_workspace_domain(model) and host in _DASHSCOPE_PUBLIC_HOSTS:
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": (
                        f"模型 {model} 不支持百炼公共域名 {host}，请先填入工作空间专属域名："
                        "https://{WorkspaceId}.{region}.maas.aliyuncs.com/api/v1"
                    ),
                }
            code, payload = self._request_json(
                "GET",
                f"{self.api_base}/tasks/naiwa-connectivity-probe",
                headers=self._auth_headers(),
                timeout=15.0,
                allow_error_status=True,
            )
            if "raw_text" in payload:
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": f"百炼接口地址返回的不是有效 JSON（HTTP {code}），请检查基础地址是否正确。",
                }
            err_code = str(payload.get("code") or "").strip().lower()
            if code in (401, 403) or err_code in _DASHSCOPE_AUTH_CODES:
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": normalize_video_error(_extract_error_message(payload, code), self.provider_id, code, self.api_key),
                }
            if code == 200:
                return {"ok": True, "provider": self.provider_id, "model": model, "message": "百炼视频接口连通正常。"}
            if code in (400, 404):
                is_expected_probe_err = (
                    err_code in _DASHSCOPE_PROBE_OK_CODES
                    or (bool(payload.get("request_id")) and err_code not in _DASHSCOPE_AUTH_CODES)
                )
                if is_expected_probe_err:
                    return {"ok": True, "provider": self.provider_id, "model": model, "message": "百炼视频接口连通正常。"}
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": f"百炼接口未找到对应路径或响应格式异常（HTTP {code}），请检查基础地址是否正确。",
                }
            return {"ok": False, "provider": self.provider_id, "model": model, "message": f"百炼接口返回异常状态（HTTP {code}）。"}
        except Exception as exc:
            return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error(exc, self.provider_id, api_key=self.api_key)}


class MiniMaxVideoAdapter(BaseCloudVideoAdapter):
    """MiniMax video adapter auto-routing `MiniMax-H3*` (V2) vs Hailuo / 01 (V1)."""

    provider_id = "minimax_video"

    def __init__(
        self,
        settings: dict[str, Any],
        *,
        catalog: dict[str, Any] | None = None,
        tmp_dir: Path | None = None,
        data_dir: Path | None = None,
    ) -> None:
        super().__init__(settings, catalog=catalog, tmp_dir=tmp_dir, data_dir=data_dir)
        self.api_base = _MINIMAX_BASE_SUFFIX_RE.sub("", self.api_base).rstrip("/")

    @staticmethod
    def is_v2_model(model: str) -> bool:
        return bool(re.search(r"(?:^|/)minimax-h3", (model or "").strip().lower()))

    def _needs_explicit_ratio_in_r2v(self, model: str) -> bool:
        if model.strip().lower() in _EXPLICIT_RATIO_R2V_MODELS:
            return True
        spec = find_video_model_spec(self.catalog, self.provider_id, model)
        return bool(spec and spec.get("requires_explicit_ratio_in_r2v"))

    def validate_request(self, req: VideoGenRequest, model: str) -> None:
        super().validate_request(req, model)
        if self.is_v2_model(model):
            has_frames = bool(req.first_frame or req.last_frame)
            has_refs = bool(req.ref_images)
            if has_frames and has_refs:
                raise ValueError("MiniMax H3 不允许同时传入首尾帧和参考图片，请只保留其中一种。")

    def submit_task(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        if self.is_v2_model(model):
            return self._submit_v2(req, model, cancel_event=cancel_event)
        return self._submit_v1(req, model, cancel_event=cancel_event)

    def _submit_v2(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        mode = req.mode.lower()
        content: list[dict[str, Any]] = [{"type": "text", "text": req.prompt.strip()}]
        if mode in ("i2v", "fl2v") and req.first_frame:
            content.append(
                {
                    "type": "image_url",
                    "role": "first_frame",
                    "image_url": {"url": prepare_video_init_image_b64(req.first_frame)},
                }
            )
        if mode == "fl2v" and req.last_frame:
            content.append(
                {
                    "type": "image_url",
                    "role": "last_frame",
                    "image_url": {"url": prepare_video_init_image_b64(req.last_frame)},
                }
            )
        if mode == "r2v":
            for img_p in req.ref_images:
                content.append(
                    {
                        "type": "image_url",
                        "role": "reference_image",
                        "image_url": {"url": prepare_video_init_image_b64(img_p)},
                    }
                )

        body: dict[str, Any] = {
            "model": model,
            "content": content,
            "duration": int(req.duration_sec),
            "resolution": str(req.resolution or "480P"),
            "generate_audio": bool(req.generate_audio),
            "response_format": "task",
        }
        req_ratio = (req.ratio or "").strip()
        if mode == "t2v" or (mode == "r2v" and self._needs_explicit_ratio_in_r2v(model)):
            ref_for_ratio = req.ref_images[0] if req.ref_images else None
            body["ratio"] = _infer_concrete_ratio(ref_for_ratio, req_ratio)
        elif req_ratio and req_ratio.lower() != "adaptive":
            body["ratio"] = req_ratio

        headers = {**self._auth_headers(), "Content-Type": "application/json"}
        _, payload = self._request_json("POST", f"{self.api_base}/v2/video_generation", headers=headers, json=body, timeout=120.0, cancel_event=cancel_event)
        task_obj = payload.get("task") if isinstance(payload.get("task"), dict) else {}
        return str(payload.get("task_id") or task_obj.get("id") or "").strip()

    def _submit_v1(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        mode = req.mode.lower()
        low_m = (model or "").strip().lower()
        is_legacy_01 = low_m.startswith(("video-01", "t2v-01", "i2v-01"))
        body: dict[str, Any] = {
            "model": model,
            "prompt": req.prompt.strip(),
            "prompt_optimizer": False,
        }
        if not is_legacy_01:
            body["duration"] = int(req.duration_sec)
            body["resolution"] = str(req.resolution or "768P")
        if mode in ("i2v", "fl2v") and req.first_frame:
            body["first_frame_image"] = prepare_video_init_image_b64(req.first_frame)
        if mode == "fl2v" and req.last_frame:
            body["last_frame_image"] = prepare_video_init_image_b64(req.last_frame)
        if mode == "r2v" and req.ref_images:
            refs = req.ref_images[:1] if model.strip().lower() == "s2v-01" else req.ref_images
            body["subject_reference"] = [
                {"type": "character", "image": [prepare_video_init_image_b64(p) for p in refs]}
            ]

        headers = {**self._auth_headers(), "Content-Type": "application/json"}
        _, payload = self._request_json("POST", f"{self.api_base}/v1/video_generation", headers=headers, json=body, timeout=120.0, cancel_event=cancel_event)
        base_resp = payload.get("base_resp") if isinstance(payload.get("base_resp"), dict) else {}
        if base_resp and int(base_resp.get("status_code") or 0) != 0:
            raise RuntimeError(normalize_video_error(base_resp.get("status_msg") or "提交失败", self.provider_id, api_key=self.api_key))
        return str(payload.get("task_id") or "").strip()

    @staticmethod
    def _check_base_resp(payload: dict[str, Any], default_msg: str = "查询失败") -> str | None:
        base_resp = payload.get("base_resp") if isinstance(payload.get("base_resp"), dict) else {}
        if not base_resp:
            return None
        code_val = base_resp.get("status_code")
        try:
            code_int = int(code_val or 0)
        except (TypeError, ValueError):
            code_int = 1
        if code_int != 0:
            msg = str(base_resp.get("status_msg") or default_msg).strip()
            return f"{msg}（错误码 {code_int}）"
        return None

    def poll_task(
        self,
        task_id: str,
        model: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        started_at: float | None = None,
    ) -> VideoPollResult:
        if self.is_v2_model(model):
            _, payload = self._request_json_with_retry(
                "GET",
                f"{self.api_base}/v2/query/video_generation/{urllib.parse.quote(task_id, safe='')}",
                headers=self._auth_headers(),
                timeout=30.0,
                raise_transient_on_exhaust=True,
                cancel_event=cancel_event,
                deadline=deadline,
                started_at=started_at,
            )
            br_err = self._check_base_resp(payload, "MiniMax V2 查询失败")
            if br_err:
                return VideoPollResult(status="failed", error_message=br_err, raw=payload)
            task = payload.get("task") if isinstance(payload.get("task"), dict) else payload
            raw_status = str(task.get("status") or "").strip().lower()
            if not raw_status:
                err = task.get("error") if isinstance(task.get("error"), dict) else {}
                return VideoPollResult(
                    status="failed",
                    error_message=str(err.get("message") or task.get("message") or "MiniMax 未返回任务状态"),
                    raw=payload,
                )
            if raw_status == "succeeded":
                content = task.get("content") if isinstance(task.get("content"), dict) else {}
                return VideoPollResult(status="succeeded", video_url=str(content.get("url") or task.get("video_url") or ""), raw=payload)
            if raw_status in ("failed", "expired"):
                err = task.get("error") if isinstance(task.get("error"), dict) else {}
                return VideoPollResult(status="failed", error_message=str(err.get("message") or task.get("message") or "生成失败"), raw=payload)
            if raw_status in ("cancelled", "canceled"):
                return VideoPollResult(status="cancelled", raw=payload)
            if raw_status == "queued":
                return VideoPollResult(status="queued", raw=payload)
            return VideoPollResult(status="running", raw=payload)

        _, payload = self._request_json_with_retry(
            "GET",
            f"{self.api_base}/v1/query/video_generation",
            params={"task_id": task_id},
            headers=self._auth_headers(),
            timeout=30.0,
            raise_transient_on_exhaust=True,
            cancel_event=cancel_event,
            deadline=deadline,
            started_at=started_at,
        )
        br_err = self._check_base_resp(payload, "查询失败")
        if br_err:
            return VideoPollResult(status="failed", error_message=br_err, raw=payload)
        raw_status = str(payload.get("status") or "").strip().lower()
        if not raw_status:
            return VideoPollResult(status="failed", error_message="MiniMax 未返回任务状态", raw=payload)
        if raw_status == "success":
            return VideoPollResult(status="succeeded", file_id=str(payload.get("file_id") or ""), raw=payload)
        if raw_status in ("fail", "failed", "unknown", "expired"):
            return VideoPollResult(status="failed", error_message=str(payload.get("error_message") or "生成失败"), raw=payload)
        if raw_status in ("cancelled", "canceled"):
            return VideoPollResult(status="cancelled", raw=payload)
        if raw_status in ("preparing", "queueing", "queued"):
            return VideoPollResult(status="queued", raw=payload)
        return VideoPollResult(status="running", raw=payload)

    def resolve_download_url(
        self,
        poll_res: VideoPollResult,
        model: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> str:
        if poll_res.video_url:
            return poll_res.video_url
        if not poll_res.file_id:
            return ""
        _, payload = self._request_json_with_retry(
            "GET",
            f"{self.api_base}/v1/files/retrieve",
            params={"file_id": poll_res.file_id},
            headers=self._auth_headers(),
            timeout=30.0,
            raise_transient_on_exhaust=True,
            cancel_event=cancel_event,
            deadline=deadline,
        )
        br_err = self._check_base_resp(payload, "获取视频文件链接失败")
        if br_err:
            raise CloudAPIError(
                normalize_video_error(br_err, self.provider_id, api_key=self._active_api_key()),
                category="relay",
            )
        file_obj = payload.get("file") if isinstance(payload.get("file"), dict) else {}
        return str(file_obj.get("download_url") or payload.get("download_url") or "").strip()

    def test_connection(self) -> dict[str, Any]:
        model = self._effective_model()
        try:
            self._validate_base_and_key()
            if self.is_v2_model(model):
                code, payload = self._request_json(
                    "GET",
                    f"{self.api_base}/v2/query/video_generation/naiwa_probe",
                    headers=self._auth_headers(),
                    timeout=15.0,
                    allow_error_status=True,
                )
            else:
                code, payload = self._request_json(
                    "GET",
                    f"{self.api_base}/v1/query/video_generation",
                    params={"task_id": "naiwa_probe"},
                    headers=self._auth_headers(),
                    timeout=15.0,
                    allow_error_status=True,
                )
            if "raw_text" in payload:
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": f"MiniMax 接口地址返回的不是有效 JSON（HTTP {code}），请检查基础地址是否正确。",
                }
            base_resp = payload.get("base_resp") if isinstance(payload.get("base_resp"), dict) else {}
            bcode = 0
            if base_resp and base_resp.get("status_code") is not None:
                try:
                    bcode = int(base_resp.get("status_code"))
                except (TypeError, ValueError):
                    bcode = -1
            if code in (401, 403) or bcode in (1004, 2049, 1008):
                return {"ok": False, "provider": self.provider_id, "model": model, "message": "MiniMax 密钥无效、额度不足或没有调用权限。"}
            if bcode != 0 and bcode not in _MINIMAX_PROBE_NOT_FOUND_CODES:
                msg = str(base_resp.get("status_msg") or f"错误码 {bcode}")
                return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error(msg, self.provider_id, code, self.api_key)}
            if code == 200:
                return {"ok": True, "provider": self.provider_id, "model": model, "message": "MiniMax 视频接口连通正常。"}
            if code in (400, 404):
                err_msg_low = _extract_error_message(payload, code).lower()
                if bcode in _MINIMAX_PROBE_NOT_FOUND_CODES or (
                    self.is_v2_model(model) and ("not found" in err_msg_low or "not_found" in err_msg_low)
                ):
                    return {"ok": True, "provider": self.provider_id, "model": model, "message": "MiniMax 视频接口连通正常。"}
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": f"MiniMax 接口未找到对应路径或响应格式异常（HTTP {code}），请检查基础地址是否正确。",
                }
            return {"ok": False, "provider": self.provider_id, "model": model, "message": f"MiniMax 接口返回异常状态（HTTP {code}）。"}
        except Exception as exc:
            return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error(exc, self.provider_id, api_key=self.api_key)}


class VolcSeedanceAdapter(BaseCloudVideoAdapter):
    """ByteDance Volcengine Ark / BytePlus Seedance adapter with server-side DELETE cancel."""

    provider_id = "volc_seedance"

    def submit_task(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        mode = req.mode.lower()
        content: list[dict[str, Any]] = [{"type": "text", "text": req.prompt.strip()}]
        if mode in ("i2v", "fl2v") and req.first_frame:
            content.append(
                {
                    "type": "image_url",
                    "role": "first_frame",
                    "image_url": {"url": prepare_video_init_image_b64(req.first_frame)},
                }
            )
        if mode == "fl2v" and req.last_frame:
            content.append(
                {
                    "type": "image_url",
                    "role": "last_frame",
                    "image_url": {"url": prepare_video_init_image_b64(req.last_frame)},
                }
            )
        if mode == "r2v":
            for img_p in req.ref_images:
                content.append(
                    {
                        "type": "image_url",
                        "role": "reference_image",
                        "image_url": {"url": prepare_video_init_image_b64(img_p)},
                    }
                )

        raw_res = str(req.resolution or "720p").strip()
        norm_res = raw_res.lower() if raw_res.upper() in ("480P", "720P", "1080P") else raw_res
        req_ratio = (req.ratio or "").strip()
        if mode in ("t2v", "r2v") and (not req_ratio or req_ratio.lower() == "adaptive"):
            ref_for_ratio = req.ref_images[0] if req.ref_images else None
            eff_ratio = _infer_concrete_ratio(ref_for_ratio, req_ratio)
        else:
            eff_ratio = req_ratio or "adaptive"

        body: dict[str, Any] = {
            "model": model,
            "content": content,
            "duration": int(req.duration_sec),
            "resolution": norm_res,
            "ratio": eff_ratio,
            "watermark": False,
        }
        spec = find_video_model_spec(self.catalog, self.provider_id, model)
        low_m = (model or "").lower()
        supports_audio = bool(
            (spec is not None and spec.get("supports_audio_toggle"))
            or (spec is None and any(tok in low_m for tok in ("seedance-1-5", "seedance-1.5", "seedance-2", "2-0")))
        )
        if supports_audio:
            body["generate_audio"] = bool(req.generate_audio)
        headers = {**self._auth_headers(), "Content-Type": "application/json"}
        _, payload = self._request_json(
            "POST",
            f"{self.api_base}/contents/generations/tasks",
            headers=headers,
            json=body,
            timeout=120.0,
            cancel_event=cancel_event,
        )
        return str(payload.get("id") or payload.get("task_id") or "").strip()

    def poll_task(
        self,
        task_id: str,
        model: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        started_at: float | None = None,
    ) -> VideoPollResult:
        _, payload = self._request_json_with_retry(
            "GET",
            f"{self.api_base}/contents/generations/tasks/{urllib.parse.quote(task_id, safe='')}",
            headers=self._auth_headers(),
            timeout=30.0,
            raise_transient_on_exhaust=True,
            cancel_event=cancel_event,
            deadline=deadline,
            started_at=started_at,
        )
        raw_status = str(payload.get("status") or "").strip().lower()
        if not raw_status:
            err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            return VideoPollResult(
                status="failed",
                error_message=str(err.get("message") or payload.get("message") or "火山方舟未返回任务状态"),
                raw=payload,
            )
        if raw_status == "succeeded":
            content = payload.get("content") if isinstance(payload.get("content"), dict) else {}
            return VideoPollResult(status="succeeded", video_url=str(content.get("video_url") or ""), raw=payload)
        if raw_status in ("failed", "expired"):
            err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            return VideoPollResult(status="failed", error_message=str(err.get("message") or payload.get("message") or raw_status), raw=payload)
        if raw_status in ("cancelled", "canceled"):
            return VideoPollResult(status="cancelled", raw=payload)
        if raw_status == "queued":
            return VideoPollResult(status="queued", raw=payload)
        return VideoPollResult(status="running", raw=payload)

    def cancel_task(self, task_id: str, model: str = "") -> bool:
        if not task_id:
            return False
        code, _ = self._request_json(
            "DELETE",
            f"{self.api_base}/contents/generations/tasks/{urllib.parse.quote(task_id, safe='')}",
            headers=self._auth_headers(),
            timeout=15.0,
            allow_error_status=True,
        )
        return 200 <= code < 300

    def test_connection(self) -> dict[str, Any]:
        model = self._effective_model()
        try:
            self._validate_base_and_key()
            code, payload = self._request_json(
                "GET",
                f"{self.api_base}/contents/generations/tasks",
                params={"page_size": 1},
                headers=self._auth_headers(),
                timeout=15.0,
                allow_error_status=True,
            )
            if code in (401, 403):
                return {"ok": False, "provider": self.provider_id, "model": model, "message": "火山方舟 / BytePlus 密钥无效或没有调用权限。"}
            if "raw_text" in payload:
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": f"火山方舟接口返回的不是有效 JSON（HTTP {code}），请检查基础地址是否正确。",
                }
            embedded = cloud_http.detect_embedded_error(code, {}, "", payload) if 200 <= code < 300 else None
            if embedded:
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": normalize_video_error(embedded["message"], self.provider_id, code, self._active_api_key()),
                }
            if 200 <= code < 300:
                return {"ok": True, "provider": self.provider_id, "model": model, "message": "火山方舟 / BytePlus 视频接口连通正常。"}
            return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error(_extract_error_message(payload, code), self.provider_id, code, self._active_api_key())}
        except Exception as exc:
            return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error(exc, self.provider_id, api_key=self._active_api_key())}


class OpenAIVideoAdapter(BaseCloudVideoAdapter):
    """OpenAI `/v1/videos` standard & multi-dialect relay video adapter (8 dialects)."""

    provider_id = "openai_video"

    def __init__(
        self,
        settings: dict[str, Any],
        *,
        catalog: dict[str, Any] | None = None,
        tmp_dir: Path | None = None,
        data_dir: Path | None = None,
    ) -> None:
        super().__init__(settings, catalog=catalog, tmp_dir=tmp_dir, data_dir=data_dir)
        self._state_lock = threading.Lock()
        self._immediate_urls: dict[str, str] = {}
        self._task_meta: dict[str, dict[str, Any]] = {}

    def _effective_dialect(self, model: str = "") -> str:
        if self.dialect and self.dialect != "auto":
            return self.dialect
        low_model = (model or self.default_model or "").lower()
        host = (urllib.parse.urlparse(self.api_base).hostname or "").lower()
        if "kling" in low_model and ("klingai" in host or self.auth_mode == "kling_jwt"):
            return "kling_video"
        if "veo" in low_model and ("googleapis.com" in host or self.auth_mode == "x_goog_api_key"):
            return "gemini_veo"
        if "duomiapi" in host:
            return "duomi_video"
        if "grsai" in host:
            return "grsai_video"
        if "wuyinkeji" in host or "suchuang" in host:
            return "suchuang_video"
        return "openai_videos"

    def _record_task_meta(self, task_id: str, **meta: Any) -> None:
        with self._state_lock:
            cur = self._task_meta.get(task_id, {})
            cur.update(meta)
            self._task_meta[task_id] = cur

    def _get_task_meta(self, task_id: str) -> dict[str, Any]:
        with self._state_lock:
            return dict(self._task_meta.get(task_id) or {})

    @staticmethod
    def _strip_data_uri_prefix(data_uri: str) -> str:
        clean = (data_uri or "").strip()
        if clean.lower().startswith("data:") and "," in clean:
            return clean.split(",", 1)[1]
        return clean

    def _extract_task_id_any(self, payload: dict[str, Any]) -> str:
        for k in ("id", "task_id", "generation_id", "name"):
            v = payload.get(k)
            if isinstance(v, (str, int)) and str(v).strip():
                return str(v).strip()
        for nest_k in ("data", "output", "task", "result"):
            nest = payload.get(nest_k)
            if isinstance(nest, dict):
                for k in ("id", "task_id", "generation_id", "name"):
                    v = nest.get(k)
                    if isinstance(v, (str, int)) and str(v).strip():
                        return str(v).strip()
        return ""

    def _is_official_openai_host(self) -> bool:
        host = (urllib.parse.urlparse(self.api_base).hostname or "").lower()
        return host == "api.openai.com"

    def _dialect_auth(self, model: str, dialect: str) -> tuple[dict[str, str], dict[str, str]]:
        if dialect == "kling_video":
            default_mode = "kling_jwt" if ("|" in self._active_api_key() or ":" in self._active_api_key()) else "bearer"
            return self._auth_headers_and_params(model, default_mode=default_mode)
        if dialect == "gemini_veo":
            return self._auth_headers_and_params(model, default_mode="x_goog_api_key")
        if dialect == "suchuang_video":
            return self._auth_headers_and_params(model, default_mode="raw")
        return self._auth_headers_and_params(model, default_mode="bearer")

    def _submit_openai_videos(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        ref_for_ratio = req.first_frame or (req.ref_images[0] if req.ref_images else None)
        eff_ratio = (
            _infer_concrete_ratio(ref_for_ratio, req.ratio)
            if (ref_for_ratio is not None and (not req.ratio or req.ratio.lower() == "adaptive"))
            else req.ratio
        )
        size_str, target_dims = _parse_openai_size(req.resolution, eff_ratio)
        data: dict[str, str] = {
            "model": model,
            "prompt": req.prompt.strip(),
            "seconds": str(int(req.duration_sec)),
            "size": size_str,
        }
        headers, params = self._dialect_auth(model, "openai_videos")
        submit_url = cloud_http.build_endpoint_url(self.api_base, "/v1/videos", exact_url=self.exact_url)
        ref_path = req.first_frame or (req.ref_images[0] if req.ref_images else None)
        if req.mode.lower() != "t2v" and ref_path is not None:
            jpeg_bytes = prepare_resized_jpeg_bytes(ref_path, target_dims)
            files: Any = {"input_reference": ("input_reference.jpg", jpeg_bytes, "image/jpeg")}
            code, payload = self._request_json(
                "POST",
                submit_url,
                headers=headers,
                params=params or None,
                data=data,
                files=files,
                timeout=120.0,
                allow_error_status=True,
                cancel_event=cancel_event,
            )
            if code == 415:
                should_retry_json = True
            elif code in (400, 422):
                err_low = _extract_error_message(payload, code).lower()
                should_retry_json = any(
                    tok in err_low
                    for tok in ("multipart", "content-type", "boundary", "unsupported media", "expected json", "invalid json", "form-data")
                )
            else:
                should_retry_json = False
            if should_retry_json:
                json_body: dict[str, Any] = {
                    **data,
                    "image_url": prepare_video_init_image_b64(ref_path),
                }
                code, payload = self._request_json(
                    "POST",
                    submit_url,
                    headers={**headers, "Content-Type": "application/json"},
                    params=params or None,
                    json=json_body,
                    timeout=120.0,
                    allow_error_status=True,
                    cancel_event=cancel_event,
                )
        else:
            mp_fields: list[tuple[str, tuple[None, str]]] = [(k, (None, v)) for k, v in data.items()]
            code, payload = self._request_json(
                "POST",
                submit_url,
                headers=headers,
                params=params or None,
                files=mp_fields,
                timeout=120.0,
                allow_error_status=True,
                cancel_event=cancel_event,
            )
            if code == 415:
                should_retry_json = True
            elif code in (400, 422):
                err_low = _extract_error_message(payload, code).lower()
                should_retry_json = any(
                    tok in err_low
                    for tok in ("multipart", "content-type", "boundary", "unsupported media", "expected json", "invalid json", "form-data")
                )
            else:
                should_retry_json = False
            if should_retry_json:
                code, payload = self._request_json(
                    "POST",
                    submit_url,
                    headers={**headers, "Content-Type": "application/json"},
                    params=params or None,
                    json=data,
                    timeout=120.0,
                    allow_error_status=True,
                    cancel_event=cancel_event,
                )
        if code == 404 and not self._is_official_openai_host() and not self.exact_url:
            return self._submit_newapi_video(req, model, cancel_event=cancel_event)
        if 200 <= code < 400:
            raw_txt = str(payload.get("raw_text") or "") if isinstance(payload, dict) else ""
            embedded = cloud_http.detect_embedded_error(code, {}, raw_txt, payload, dialect="openai_videos")
            if embedded:
                raise CloudAPIError(
                    normalize_video_error(str(embedded["message"]), self.provider_id, code, self._active_api_key()),
                    category=str(embedded.get("category") or "relay"),
                    status_code=code,
                )
        if code >= 400:
            err_msg = _extract_error_message(payload, code)
            raise CloudAPIError(
                normalize_video_error(err_msg, self.provider_id, code, self._active_api_key()),
                category="auth" if code in (401, 403) else "relay",
                status_code=code,
            )
        task_id = self._extract_task_id_any(payload)
        if task_id:
            self._record_task_meta(task_id, dialect="openai_videos")
        return task_id

    def _submit_newapi_video(self, req: VideoGenRequest, model: str, *, webhook: str | None = None, cancel_event: threading.Event | None = None) -> str:
        size_str, _ = _parse_openai_size(req.resolution, req.ratio)
        ref_for_ratio = req.first_frame or (req.ref_images[0] if req.ref_images else None)
        concrete_ratio = _infer_concrete_ratio(ref_for_ratio, req.ratio)
        body: dict[str, Any] = {
            "model": model,
            "prompt": req.prompt.strip(),
            "duration": int(req.duration_sec),
            "size": size_str,
            "metadata": {"resolution": str(req.resolution or "720P"), "aspect_ratio": concrete_ratio},
        }
        if webhook is not None:
            body["webHook"] = webhook
        if req.first_frame:
            body["image"] = prepare_video_init_image_b64(req.first_frame)
        if req.last_frame:
            body["end_image"] = prepare_video_init_image_b64(req.last_frame)
        if req.mode.lower() == "r2v" and req.ref_images:
            body["images"] = [prepare_video_init_image_b64(p) for p in req.ref_images]
        dialect = "grsai_video" if webhook is not None else "newapi_video"
        headers, params = self._dialect_auth(model, dialect)
        url = cloud_http.build_endpoint_url(self.api_base, "/v1/video/generations", exact_url=self.exact_url)
        _, payload = self._request_json(
            "POST",
            url,
            headers={**headers, "Content-Type": "application/json"},
            params=params or None,
            json=body,
            timeout=120.0,
            cancel_event=cancel_event,
        )
        task_id = self._extract_task_id_any(payload)
        if task_id:
            self._record_task_meta(task_id, dialect=dialect)
        return task_id

    def _submit_kling_video(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        mode = req.mode.lower()
        kind = "text2video" if mode == "t2v" else "image2video"
        ref_for_ratio = req.first_frame or (req.ref_images[0] if req.ref_images else None)
        body: dict[str, Any] = {
            "model_name": model,
            "prompt": req.prompt.strip(),
            "duration": str(int(req.duration_sec)),
            "aspect_ratio": _infer_concrete_ratio(ref_for_ratio, req.ratio),
        }
        if (req.negative_prompt or "").strip():
            body["negative_prompt"] = req.negative_prompt.strip()
        if kind == "image2video" and req.first_frame:
            body["image"] = self._strip_data_uri_prefix(prepare_video_init_image_b64(req.first_frame))
        if mode == "fl2v" and req.last_frame:
            body["image_tail"] = self._strip_data_uri_prefix(prepare_video_init_image_b64(req.last_frame))
        headers, params = self._dialect_auth(model, "kling_video")
        url = cloud_http.build_endpoint_url(self.api_base, f"/v1/videos/{kind}", exact_url=self.exact_url)
        _, payload = self._request_json(
            "POST",
            url,
            headers={**headers, "Content-Type": "application/json"},
            params=params or None,
            json=body,
            timeout=120.0,
            cancel_event=cancel_event,
        )
        task_id = self._extract_task_id_any(payload)
        if task_id:
            self._record_task_meta(task_id, dialect="kling_video", kind=kind)
        return task_id

    def _submit_gemini_veo(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        ref_for_ratio = req.first_frame or (req.ref_images[0] if req.ref_images else None)
        instance: dict[str, Any] = {"prompt": req.prompt.strip()}
        if req.mode.lower() != "t2v" and ref_for_ratio:
            b64_uri = prepare_video_init_image_b64(ref_for_ratio)
            instance["image"] = {
                "bytesBase64Encoded": self._strip_data_uri_prefix(b64_uri),
                "mimeType": "image/jpeg",
            }
        body: dict[str, Any] = {
            "instances": [instance],
            "parameters": {
                "aspectRatio": _infer_concrete_ratio(ref_for_ratio, req.ratio),
                "durationSeconds": int(req.duration_sec),
            },
        }
        headers, params = self._dialect_auth(model, "gemini_veo")
        url = cloud_http.build_endpoint_url(
            self.api_base,
            f"/models/{urllib.parse.quote(model, safe='')}:predictLongRunning",
            exact_url=self.exact_url,
        )
        _, payload = self._request_json(
            "POST",
            url,
            headers={**headers, "Content-Type": "application/json"},
            params=params or None,
            json=body,
            timeout=120.0,
            cancel_event=cancel_event,
        )
        task_id = str(payload.get("name") or self._extract_task_id_any(payload)).strip()
        if task_id:
            self._record_task_meta(task_id, dialect="gemini_veo")
        return task_id

    def _submit_chat_video(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        content: list[dict[str, Any]] = [{"type": "text", "text": req.prompt.strip()}]
        if req.mode.lower() != "t2v":
            imgs = [req.first_frame] if req.first_frame else list(req.ref_images[:4])
            for p in imgs:
                if p:
                    content.append({"type": "image_url", "image_url": {"url": prepare_video_init_image_b64(p)}})
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "stream": True,
        }
        headers, params = self._dialect_auth(model, "chat_video")
        url = cloud_http.build_endpoint_url(self.api_base, "/v1/chat/completions", exact_url=self.exact_url)
        try:
            resp = self._request_raw(
                "POST",
                url,
                headers={**headers, "Content-Type": "application/json"},
                params=params or None,
                json=body,
                timeout=180.0,
                cancel_event=cancel_event,
            )
        except requests.RequestException as exc:
            raise CloudAPIError(
                normalize_video_error(exc, self.provider_id, api_key=self._active_api_key()),
                category="network",
            ) from exc
        if resp.status_code >= 400:
            payload = _parse_json_safe(resp)
            raise CloudAPIError(
                normalize_video_error(_extract_error_message(payload, resp.status_code), self.provider_id, resp.status_code, self._active_api_key()),
                category="auth" if resp.status_code in (401, 403) else "relay",
                status_code=resp.status_code,
            )
        raw_bytes = cloud_http.decode_response_content(resp)
        ctype = _safe_resp_headers(resp).get("Content-Type") or _safe_resp_headers(resp).get("content-type") or ""
        extracted = cloud_parsers.extract_media_candidates(
            raw_bytes,
            ctype,
            _safe_resp_headers(resp),
            status_code=resp.status_code,
            api_base=self.api_base,
            media_kind="video",
        )
        items = extracted.get("items") or []
        for it in items:
            if it.get("url"):
                synth_tid = f"chatvid-{uuid.uuid4().hex[:10]}"
                with self._state_lock:
                    self._immediate_urls[synth_tid] = str(it["url"])
                self._record_task_meta(synth_tid, dialect="chat_video")
                return synth_tid
        cand_tid = str(extracted.get("task_id") or "").strip()
        # NEVER treat OpenAI chat completion ID (`chatcmpl-*`) as an async video task ID!
        if cand_tid and not cand_tid.lower().startswith("chatcmpl-"):
            self._record_task_meta(cand_tid, dialect="newapi_video")
            return cand_tid
        if extracted.get("errors"):
            raise CloudAPIError(
                normalize_video_error("; ".join(str(e) for e in extracted["errors"]), self.provider_id, resp.status_code, self._active_api_key()),
                category="relay",
                status_code=resp.status_code,
            )
        raise CloudAPIError("对话视频接口未返回可下载的视频链接或任务编号。", category="relay")

    def _submit_duomi_video(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        if req.mode.lower() == "fl2v" and req.last_frame is not None:
            raise ValueError("当前多米视频方言暂不支持尾帧控制（首尾帧模式），请改用图生视频或切换其他平台。")
        ref_for_ratio = req.first_frame or (req.ref_images[0] if req.ref_images else None)
        body: dict[str, Any] = {
            "model": model,
            "prompt": req.prompt.strip(),
            "duration": int(req.duration_sec),
            "aspect_ratio": _infer_concrete_ratio(ref_for_ratio, req.ratio),
        }
        if req.first_frame:
            body["image"] = prepare_video_init_image_b64(req.first_frame)
        headers, params = self._dialect_auth(model, "duomi_video")
        url = cloud_http.build_endpoint_url(self.api_base, "/api/video/generate", exact_url=self.exact_url)
        _, payload = self._request_json(
            "POST",
            url,
            headers={**headers, "Content-Type": "application/json"},
            params=params or None,
            json=body,
            timeout=120.0,
            cancel_event=cancel_event,
        )
        task_id = self._extract_task_id_any(payload)
        if task_id:
            self._record_task_meta(task_id, dialect="duomi_video")
        return task_id

    def _submit_suchuang_video(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        if req.mode.lower() == "fl2v" and req.last_frame is not None:
            raise ValueError("当前速创视频方言暂不支持尾帧控制（首尾帧模式），请改用图生视频或切换其他平台。")
        ref_for_ratio = req.first_frame or (req.ref_images[0] if req.ref_images else None)
        form_data: dict[str, str] = {
            "model": model,
            "prompt": req.prompt.strip(),
            "duration": str(int(req.duration_sec)),
            "aspectRatio": _infer_concrete_ratio(ref_for_ratio, req.ratio),
        }
        if req.first_frame:
            form_data["img"] = prepare_video_init_image_b64(req.first_frame)
        headers, params = self._dialect_auth(model, "suchuang_video")
        url = cloud_http.build_endpoint_url(self.api_base, "/api/video/submit", exact_url=self.exact_url)
        _, payload = self._request_json(
            "POST",
            url,
            headers=headers,
            params=params or None,
            data=form_data,
            timeout=120.0,
            cancel_event=cancel_event,
        )
        task_id = self._extract_task_id_any(payload)
        if task_id:
            self._record_task_meta(task_id, dialect="suchuang_video")
        return task_id

    def submit_task(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        dialect = self._effective_dialect(model)
        if dialect == "newapi_video":
            return self._submit_newapi_video(req, model, cancel_event=cancel_event)
        if dialect == "kling_video":
            return self._submit_kling_video(req, model, cancel_event=cancel_event)
        if dialect == "gemini_veo":
            return self._submit_gemini_veo(req, model, cancel_event=cancel_event)
        if dialect == "chat_video":
            return self._submit_chat_video(req, model, cancel_event=cancel_event)
        if dialect == "duomi_video":
            return self._submit_duomi_video(req, model, cancel_event=cancel_event)
        if dialect == "grsai_video":
            return self._submit_newapi_video(req, model, webhook="-1", cancel_event=cancel_event)
        if dialect == "suchuang_video":
            return self._submit_suchuang_video(req, model, cancel_event=cancel_event)
        return self._submit_openai_videos(req, model, cancel_event=cancel_event)

    @staticmethod
    def _extract_video_url_from_payload(payload: dict[str, Any]) -> str:
        # 1. Explicit high-confidence dialect fields
        for k in ("video_url", "url", "download_url"):
            v = payload.get(k)
            if isinstance(v, str) and v.strip().startswith(("http://", "https://", "/")):
                return v.strip()
        # Kling: data.task_result.videos[0].url
        data_node = payload.get("data")
        if isinstance(data_node, dict):
            tr = data_node.get("task_result")
            if isinstance(tr, dict) and isinstance(tr.get("videos"), list) and tr["videos"]:
                v0 = tr["videos"][0]
                if isinstance(v0, dict) and isinstance(v0.get("url"), str) and v0["url"].strip():
                    return v0["url"].strip()
            # Kie.ai unwrapped resultJson.resultUrls[0]
            rj = data_node.get("resultJson")
            if isinstance(rj, dict) and isinstance(rj.get("resultUrls"), list) and rj["resultUrls"]:
                u0 = rj["resultUrls"][0]
                if isinstance(u0, str) and u0.strip():
                    return u0.strip()
            for k in ("video_url", "url", "download_url", "result_url"):
                v = data_node.get(k)
                if isinstance(v, str) and v.strip().startswith(("http://", "https://", "/")):
                    return v.strip()
        # Gemini Veo: response.generateVideoResponse.generatedSamples[0].video.uri
        resp_node = payload.get("response")
        if isinstance(resp_node, dict):
            gvr = resp_node.get("generateVideoResponse") or resp_node
            if isinstance(gvr, dict):
                samples = gvr.get("generatedSamples")
                if isinstance(samples, list) and samples:
                    vid = (samples[0] or {}).get("video") if isinstance(samples[0], dict) else None
                    if isinstance(vid, dict) and isinstance(vid.get("uri"), str) and vid["uri"].strip():
                        return vid["uri"].strip()
        # Luma: assets.video
        assets = payload.get("assets")
        if isinstance(assets, dict) and isinstance(assets.get("video"), str) and assets["video"].strip():
            return assets["video"].strip()
        # grsai: results[0].url
        results = payload.get("results")
        if isinstance(results, list) and results and isinstance(results[0], dict) and results[0].get("url"):
            return str(results[0]["url"]).strip()
        # Universal S0-S6 / P0-P7 fallback
        extracted = cloud_parsers.extract_media_candidates(
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json",
            media_kind="video",
        )
        for it in (extracted.get("items") or []):
            if it.get("url"):
                return str(it["url"]).strip()
        return ""

    def poll_task(
        self,
        task_id: str,
        model: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        started_at: float | None = None,
    ) -> VideoPollResult:
        with self._state_lock:
            imm_url = self._immediate_urls.get(task_id)
        if imm_url:
            return VideoPollResult(status="succeeded", video_url=imm_url, trace_ids={"body_task_id": task_id})

        meta = self._get_task_meta(task_id)
        dialect = str(meta.get("dialect") or self._effective_dialect(model))
        headers, params = self._dialect_auth(model, dialect)
        quoted_tid = urllib.parse.quote(task_id, safe="")
        grace_sec = 0.0 if self._is_official_openai_host() else 15.0

        if dialect == "grsai_video":
            poll_url = self._build_dialect_poll_url("/v1/draw/result")
            _, raw_payload = self._request_json_with_retry(
                "POST",
                poll_url,
                headers={**headers, "Content-Type": "application/json"},
                params=params or None,
                json={"id": task_id},
                timeout=30.0,
                raise_transient_on_exhaust=True,
                cancel_event=cancel_event,
                deadline=deadline,
                started_at=started_at,
            )
        elif dialect == "kling_video":
            kind = str(meta.get("kind") or "image2video")
            poll_url = self._build_dialect_poll_url(f"/v1/videos/{kind}/{quoted_tid}")
            _, raw_payload = self._request_json_with_retry(
                "GET",
                poll_url,
                headers=headers,
                params=params or None,
                timeout=30.0,
                allow_404_grace_sec=grace_sec,
                started_at=started_at,
                raise_transient_on_exhaust=True,
                cancel_event=cancel_event,
                deadline=deadline,
            )
        elif dialect == "gemini_veo":
            op_path = task_id if task_id.startswith("models/") or task_id.startswith("operations/") else f"operations/{quoted_tid}"
            poll_url = self._build_dialect_poll_url(f"/{op_path.lstrip('/')}")
            _, raw_payload = self._request_json_with_retry(
                "GET",
                poll_url,
                headers=headers,
                params=params or None,
                timeout=30.0,
                allow_404_grace_sec=grace_sec,
                started_at=started_at,
                raise_transient_on_exhaust=True,
                cancel_event=cancel_event,
                deadline=deadline,
            )
        elif dialect == "newapi_video":
            poll_url = self._build_dialect_poll_url(f"/v1/video/generations/{quoted_tid}")
            _, raw_payload = self._request_json_with_retry(
                "GET",
                poll_url,
                headers=headers,
                params=params or None,
                timeout=30.0,
                allow_404_grace_sec=grace_sec,
                started_at=started_at,
                raise_transient_on_exhaust=True,
                cancel_event=cancel_event,
                deadline=deadline,
            )
        elif dialect == "duomi_video":
            poll_url = self._build_dialect_poll_url(f"/api/video/status/{quoted_tid}")
            _, raw_payload = self._request_json_with_retry(
                "GET",
                poll_url,
                headers=headers,
                params=params or None,
                timeout=30.0,
                allow_404_grace_sec=grace_sec,
                started_at=started_at,
                raise_transient_on_exhaust=True,
                cancel_event=cancel_event,
                deadline=deadline,
            )
        elif dialect == "suchuang_video":
            poll_url = self._build_dialect_poll_url("/api/video/detail")
            q = dict(params or {})
            q["id"] = task_id
            _, raw_payload = self._request_json_with_retry(
                "GET",
                poll_url,
                headers=headers,
                params=q,
                timeout=30.0,
                allow_404_grace_sec=grace_sec,
                started_at=started_at,
                raise_transient_on_exhaust=True,
                cancel_event=cancel_event,
                deadline=deadline,
            )
        else:
            poll_url = self._build_dialect_poll_url(f"/v1/videos/{quoted_tid}", append_tid=quoted_tid)
            _, raw_payload = self._request_json_with_retry(
                "GET",
                poll_url,
                headers=headers,
                params=params or None,
                timeout=30.0,
                allow_404_grace_sec=grace_sec,
                started_at=started_at,
                raise_transient_on_exhaust=True,
                cancel_event=cancel_event,
                deadline=deadline,
            )

        payload = cloud_parsers.unwrap_nested_json(raw_payload, max_depth=3)
        if not isinstance(payload, dict):
            payload = {"data": payload}

        # Check Gemini Veo safety filter reasons
        resp_node = payload.get("response") if isinstance(payload.get("response"), dict) else {}
        gvr = resp_node.get("generateVideoResponse") if isinstance(resp_node.get("generateVideoResponse"), dict) else resp_node
        rai_reasons = gvr.get("raiMediaFilteredReasons") or payload.get("raiMediaFilteredReasons")
        if rai_reasons:
            return VideoPollResult(
                status="failed",
                error_message=f"平台内容安全策略拦截了视频生成：{rai_reasons}",
                raw=payload,
            )

        data_node = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        task_node = payload.get("task") if isinstance(payload.get("task"), dict) else {}
        out_node = payload.get("output") if isinstance(payload.get("output"), dict) else {}

        raw_status: Any = None
        # Prefer inner task/data/output status before outer envelope `{"status":"success","data":{"status":"processing"}}`
        for src in (data_node, task_node, out_node, payload):
            for skey in ("status", "task_status", "state"):
                if src.get(skey) is not None and str(src.get(skey)).strip() != "":
                    raw_status = src.get(skey)
                    break
            if raw_status is not None:
                break

        if dialect == "openai_videos" and raw_status is None and payload.get("done") is None:
            err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            return VideoPollResult(
                status="failed",
                error_message=str(err.get("message") or payload.get("message") or "OpenAI 兼容接口未返回任务状态"),
                raw=payload,
            )

        numeric_domain = "duomiapi" if dialect == "duomi_video" else ("cn_generic" if dialect == "suchuang_video" else "")
        norm_status = cloud_parsers.normalize_status_text(raw_status, payload, numeric_domain=numeric_domain)
        if isinstance(raw_status, str) and raw_status.strip().lower() in ("expired", "unknown"):
            norm_status = "failed"
        if norm_status == "unknown":
            if self._extract_video_url_from_payload(payload):
                norm_status = "succeeded"
            elif raw_status is None:
                norm_status = "failed"
            else:
                norm_status = "running"

        if norm_status == "succeeded":
            direct_url = self._extract_video_url_from_payload(payload)
            if not direct_url and dialect == "openai_videos":
                direct_url = self._build_dialect_poll_url(f"/v1/videos/{quoted_tid}/content", append_tid=f"{quoted_tid}/content")
            return VideoPollResult(status="succeeded", video_url=direct_url, raw=payload)
        if norm_status in ("failed", "moderated"):
            err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            msg = str(
                err.get("message")
                or data_node.get("task_status_msg")
                or data_node.get("fail_reason")
                or payload.get("fail_reason")
                or payload.get("message")
                or raw_status
                or "生成失败"
            )
            return VideoPollResult(status="failed", error_message=msg, raw=payload)
        if norm_status == "cancelled":
            return VideoPollResult(status="cancelled", raw=payload)

        prog = payload.get("progress") if payload.get("progress") is not None else data_node.get("progress")
        if not isinstance(prog, bool) and isinstance(prog, (int, float)) and math.isfinite(prog):
            prog_int: int | None = max(0, min(100, int(prog)))
        else:
            prog_int = None
        if norm_status == "queued":
            return VideoPollResult(status="queued", progress_pct=prog_int, raw=payload)
        return VideoPollResult(status="running", progress_pct=prog_int, raw=payload)

    def get_download_headers(self, video_url: str, model: str = "") -> dict[str, str]:
        eff_model = (model or self.default_model).strip()
        resolved_url = urllib.parse.urljoin(self.api_base.rstrip("/") + "/", video_url) if video_url and not video_url.startswith(("http://", "https://")) else video_url
        if _origin_key(resolved_url) == _origin_key(self.api_base):
            hdrs, _ = self._dialect_auth(eff_model, self._effective_dialect(eff_model))
            return hdrs
        parsed_vu = urllib.parse.urlparse(resolved_url)
        host = (parsed_vu.hostname or "").strip().rstrip(".").lower()
        if (
            self._effective_dialect(eff_model) == "gemini_veo"
            and parsed_vu.scheme.lower() == "https"
            and (host == "googleapis.com" or host.endswith(".googleapis.com"))
        ):
            return {"x-goog-api-key": self._active_api_key()}
        return {}

    def test_connection(self) -> dict[str, Any]:
        model = self._effective_model()
        try:
            self._validate_base_and_key()
            dialect = self._effective_dialect(model)
            if dialect == "kling_video" and ("|" in self._active_api_key() or ":" in self._active_api_key()):
                cloud_http.generate_kling_jwt(self._active_api_key())
            headers, params = self._dialect_auth(model, dialect)
            probe_url = cloud_http.build_endpoint_url(self.api_base, "/models", exact_url=self.exact_url)
            code, payload = self._request_json(
                "GET",
                probe_url,
                headers=headers,
                params=params or None,
                timeout=15.0,
                allow_error_status=True,
            )
            if code in (401, 403):
                return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error("密钥无效或没有权限", self.provider_id, code, self._active_api_key())}
            if "raw_text" in payload:
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": f"视频接口地址返回的不是有效 JSON（HTTP {code}），请检查是否漏填 /v1 或地址是否正确。",
                }
            embedded = cloud_http.detect_embedded_error(code, {}, "", payload) if 200 <= code < 300 else None
            if embedded:
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": normalize_video_error(embedded["message"], self.provider_id, code, self._active_api_key()),
                }
            if 200 <= code < 300:
                return {"ok": True, "provider": self.provider_id, "model": model, "message": "OpenAI 兼容视频接口连通正常。"}
            if code == 404 and dialect != "openai_videos":
                return {
                    "ok": True,
                    "provider": self.provider_id,
                    "model": model,
                    "message": f"接口域名可访问，但未提供 /models 列表（{dialect} 常见现象），实际请以生成任务为准。",
                }
            return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error(_extract_error_message(payload, code), self.provider_id, code, self._active_api_key())}
        except Exception as exc:
            return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error(exc, self.provider_id, api_key=self._active_api_key())}


VIDEO_ADAPTERS: dict[str, type[BaseCloudVideoAdapter]] = {
    "dashscope_wan": DashScopeWanAdapter,
    "minimax_video": MiniMaxVideoAdapter,
    "volc_seedance": VolcSeedanceAdapter,
    "openai_video": OpenAIVideoAdapter,
}


def create_video_backend(
    settings: dict[str, Any],
    *,
    catalog: dict[str, Any] | None = None,
    tmp_dir: Path | None = None,
    data_dir: Path | None = None,
) -> BaseCloudVideoAdapter:
    provider_id = str((settings or {}).get("video_provider") or "dashscope_wan").strip()
    adapter_cls = VIDEO_ADAPTERS.get(provider_id)
    if adapter_cls is None:
        raise ValueError(f"暂不支持的视频接口平台：{provider_id}")
    return adapter_cls(settings, catalog=catalog, tmp_dir=tmp_dir, data_dir=data_dir)


def test_video_connection(settings: dict[str, Any], *, catalog: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        adapter = create_video_backend(settings, catalog=catalog)
        return adapter.test_connection()
    except Exception as exc:
        provider_id = str((settings or {}).get("video_provider") or "")
        api_key = str((settings or {}).get("video_api_key") or "")
        return {
            "ok": False,
            "provider": provider_id,
            "model": str((settings or {}).get("video_model") or ""),
            "message": normalize_video_error(exc, provider_id, api_key=api_key),
        }
