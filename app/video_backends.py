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
from typing import Any

import requests
from PIL import Image, ImageOps

from app.backends import (
    ProgressCallback,
    _composite_white_rgb,
    _is_loopback_host,
    _resolve_safe_public_ips,
    _safe_http_request,
    _safe_http_stream,
)
from app.logging_setup import redact_text, register_secret
from app.runtime_paths import get_resource_root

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
_MINIMAX_BASE_SUFFIX_RE = re.compile(r"/v[12]$", re.IGNORECASE)
_RETRYABLE_NETWORK_EXCEPTIONS = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
)
_RETRYABLE_HTTP_STATUSES = frozenset({502, 503, 504})
_RETRY_BACKOFF_SCHEDULE = (0.5, 1.0, 2.0, 4.0, 5.0)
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

    if status_code in (401, 403) or "invalid_api_key" in low or "unauthorized" in low or "authentication" in low:
        return f"{provider_label} 密钥无效或没有调用权限，请检查「设置 → 视频接口」中的密钥与区域。"
    if status_code == 404:
        return f"{provider_label} 未找到对应接口或模型（404），请检查基础地址与模型名称是否正确。"
    if status_code == 429 or "rate limit" in low or "too many requests" in low or "throttl" in low:
        return f"{provider_label} 请求过于频繁或额度不足（429），请稍后再试或检查账户余额。"
    if status_code == 400 or "invalid parameter" in low or "invalidparameter" in low:
        return f"{provider_label} 参数不被接受：{raw[:240]}"
    if status_code is not None and status_code >= 500:
        return f"{provider_label} 服务暂时异常（{status_code}），请稍后重试。"
    if "timed out" in low or "timeout" in low:
        return f"连接 {provider_label} 超时，请检查网络或稍后重试。"
    if "connection" in low or "max retries" in low:
        return f"无法连接到 {provider_label}，请检查接口地址与网络连接。"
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
    """Crop/fit image onto opaque white RGB at exact `WxH` JPEG bytes for OpenAI `input_reference`."""
    tw, th = int(target_size[0]), int(target_size[1])
    if tw <= 0 or th <= 0:
        raise ValueError(f"目标尺寸无效：{target_size}")
    src = Path(image_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到参考图片：{src}")
    with Image.open(src) as raw:
        im = _composite_white_rgb(raw)
        fitted = ImageOps.fit(im, (tw, th), method=Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        fitted.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
        return buf.getvalue()


def _origin_key(url: str) -> tuple[str, str]:
    parsed = urllib.parse.urlsplit(url)
    return (parsed.scheme.lower(), parsed.netloc.lower())


def download_video_safely(
    video_url: str,
    dst_path: Path,
    *,
    allow_loopback: bool = False,
    headers: dict[str, str] | None = None,
    max_bytes: int = MAX_VIDEO_DOWNLOAD_BYTES,
    cancel_event: threading.Event | None = None,
    progress_cb: ProgressCallback | None = None,
) -> Path:
    """Stream-download a remote video with SSRF pinning, redirect guards, and atomic write."""
    cur_url = (video_url or "").strip()
    if not cur_url:
        raise RuntimeError("云端未返回可下载的视频地址。")
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst.with_name(f".{dst.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    origin_0 = _origin_key(cur_url)
    cur_headers = dict(headers) if headers else {}
    cur_allow_loopback = bool(allow_loopback)
    prev_scheme = urllib.parse.urlparse(cur_url).scheme.lower()

    try:
        for _ in range(6):
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消下载视频任务")
            cur_scheme = urllib.parse.urlparse(cur_url).scheme.lower()
            if cur_scheme not in ("http", "https"):
                raise RuntimeError("云端视频下载地址只允许 http 或 https 链接。")
            if prev_scheme == "https" and cur_scheme == "http":
                raise RuntimeError("云端视频下载地址发生不安全的 HTTPS 到 HTTP 跳转，已拦截。")
            cur_allow_loopback = cur_allow_loopback and _is_loopback_host(cur_url)
            safe_ips = _resolve_safe_public_ips(cur_url, allow_loopback=cur_allow_loopback)
            if not safe_ips:
                raise RuntimeError("云端视频下载地址未通过安全校验（已拦截内网或非法地址）。")
            prev_scheme = cur_scheme

            req_headers = dict(cur_headers)
            if _origin_key(cur_url) != origin_0:
                req_headers = {k: v for k, v in req_headers.items() if k.lower() != "authorization"}

            with _safe_http_stream("GET", cur_url, pinned_ip=safe_ips[0], headers=req_headers, timeout=(20, 120)) as resp:
                if 300 <= resp.status_code < 400:
                    loc = resp.headers.get("Location")
                    if not loc:
                        raise RuntimeError(f"云端视频下载地址返回重定向（HTTP {resp.status_code}）但缺少目标地址。")
                    cur_url = urllib.parse.urljoin(cur_url, loc)
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"下载云端视频失败（HTTP {resp.status_code}）。")
                ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if "text/html" in ctype or "application/json" in ctype or ctype.startswith("text/"):
                    raise RuntimeError("云端视频地址返回了网页或文本内容而非视频文件，已拒绝保存。")
                expected_len_raw = resp.headers.get("Content-Length") or ""
                expected_len = int(expected_len_raw) if expected_len_raw.isdigit() else 0
                if expected_len > max_bytes:
                    raise RuntimeError(f"云端视频体积超过 {max_bytes // (1024 * 1024)} MB 安全上限。")

                total = 0
                with open(tmp_path, "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if cancel_event and cancel_event.is_set():
                            raise InterruptedError("已取消下载视频任务")
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > max_bytes:
                            raise RuntimeError(f"云端视频体积超过 {max_bytes // (1024 * 1024)} MB 安全上限。")
                        fh.write(chunk)
                        if progress_cb and expected_len > 0:
                            pct = min(98, 86 + int((total / expected_len) * 12))
                            progress_cb(pct, 100, "正在下载云端生成视频…")

                if total == 0:
                    raise RuntimeError("云端返回了空的视频文件。")
                os.replace(tmp_path, dst)
                return dst
        raise RuntimeError("云端视频下载地址跳转次数过多。")
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _parse_json_safe(resp: requests.Response) -> dict[str, Any]:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {"data": data}
    except ValueError:
        return {"raw_text": (resp.text or "")[:600]}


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


def _parse_openai_size(resolution: str) -> tuple[str, tuple[int, int]]:
    clean = (resolution or "").strip()
    match = _SIZE_RE.match(clean)
    if match:
        w, h = int(match.group(1)), int(match.group(2))
        if not (256 <= w <= 4096 and 256 <= h <= 4096):
            raise ValueError(f"OpenAI 视频尺寸超出允许范围（256–4096）：{clean}")
        return (f"{w}x{h}", (w, h))
    mapped = _RES_TO_OPENAI_SIZE.get(clean.upper(), "1280x720")
    mw, mh = mapped.split("x", 1)
    return (mapped, (int(mw), int(mh)))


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
    ) -> None:
        self.settings = dict(settings or {})
        self.catalog = catalog if catalog is not None else load_video_models_catalog()
        self.tmp_dir = tmp_dir
        self.api_base = str(self.settings.get("video_api_base") or "").strip().rstrip("/")
        self.api_key = str(self.settings.get("video_api_key") or "").strip()
        self.default_model = str(self.settings.get("video_model") or "").strip()
        if self.api_key:
            register_secret(self.api_key)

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
        if parsed.query or parsed.fragment:
            raise RuntimeError("视频接口地址请勿包含查询参数或锚点。")
        if parsed.scheme == "http" and not _is_loopback_host(self.api_base):
            raise RuntimeError("远程视频接口地址必须使用 https://（仅本机回环地址允许 http://）。")

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    def _request_raw(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
        **kwargs: Any,
    ) -> requests.Response:
        allow_loopback = self._allow_loopback()
        safe_ips = _resolve_safe_public_ips(url, allow_loopback=allow_loopback)
        if not safe_ips:
            raise RuntimeError("视频接口地址未通过安全校验（已拦截非法或内网地址）。")
        merged_headers = dict(headers) if headers else {}
        return _safe_http_request(method, url, pinned_ip=safe_ips[0], headers=merged_headers, timeout=timeout, **kwargs)

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
        allow_error_status: bool = False,
        **kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        try:
            resp = self._request_raw(method, url, headers=headers, timeout=timeout, **kwargs)
        except _RETRYABLE_NETWORK_EXCEPTIONS as exc:
            raise RuntimeError(normalize_video_error(exc, self.provider_id, api_key=self.api_key)) from exc
        except requests.RequestException as exc:
            raise RuntimeError(normalize_video_error(exc, self.provider_id, api_key=self.api_key)) from exc

        payload = _parse_json_safe(resp)
        if not allow_error_status and resp.status_code >= 400:
            err_msg = _extract_error_message(payload, resp.status_code)
            raise RuntimeError(normalize_video_error(err_msg, self.provider_id, resp.status_code, self.api_key))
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
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        **kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        for attempt in range(max(0, int(max_retries)) + 1):
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消云端视频任务")
            try:
                resp = self._request_raw(method, url, headers=headers, timeout=timeout, **kwargs)
            except _RETRYABLE_NETWORK_EXCEPTIONS as exc:
                if attempt >= max_retries:
                    raise RuntimeError(normalize_video_error(exc, self.provider_id, api_key=self.api_key)) from exc
                delay = _RETRY_BACKOFF_SCHEDULE[min(attempt, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                if deadline is not None:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        raise RuntimeError(normalize_video_error(exc, self.provider_id, api_key=self.api_key)) from exc
                    delay = min(delay, remaining)
                self._sleep_interruptible(delay, cancel_event)
                continue
            except requests.RequestException as exc:
                raise RuntimeError(normalize_video_error(exc, self.provider_id, api_key=self.api_key)) from exc

            payload = _parse_json_safe(resp)
            if not allow_error_status and resp.status_code in _RETRYABLE_HTTP_STATUSES and attempt < max_retries:
                delay = _RETRY_BACKOFF_SCHEDULE[min(attempt, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                if deadline is not None:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        err_msg = _extract_error_message(payload, resp.status_code)
                        raise RuntimeError(normalize_video_error(err_msg, self.provider_id, resp.status_code, self.api_key))
                    delay = min(delay, remaining)
                self._sleep_interruptible(delay, cancel_event)
                continue
            if not allow_error_status and resp.status_code >= 400:
                err_msg = _extract_error_message(payload, resp.status_code)
                raise RuntimeError(normalize_video_error(err_msg, self.provider_id, resp.status_code, self.api_key))
            return resp.status_code, payload
        raise RuntimeError(normalize_video_error("请求重试耗尽", self.provider_id, api_key=self.api_key))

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
            max_dur_res = _get_max_duration_for_resolution(spec, req.resolution)
            if max_dur_res is not None and int(req.duration_sec) > max_dur_res:
                raise ValueError(f"模型 {model} 在 {req.resolution} 分辨率下最长仅支持 {max_dur_res} 秒。")

    def submit_task(self, req: VideoGenRequest, model: str) -> str:
        raise NotImplementedError

    def poll_task(
        self,
        task_id: str,
        model: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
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

    def get_download_headers(self, video_url: str) -> dict[str, str]:
        return {}

    def cancel_task(self, task_id: str, model: str = "") -> bool:
        return False

    def test_connection(self) -> dict[str, Any]:
        raise NotImplementedError

    def _sleep_interruptible(self, seconds: float, cancel_event: threading.Event | None) -> None:
        if cancel_event is None:
            time.sleep(seconds)
            return
        if cancel_event.wait(timeout=max(0.0, seconds)):
            raise InterruptedError("已取消云端视频任务")

    def generate_video(
        self,
        req: VideoGenRequest,
        output_mp4_path: Path,
        *,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> VideoGenResult:
        model = self._effective_model(req.model)
        self.validate_request(req, model)
        t0 = time.time()
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("已取消云端视频任务")

        if progress_cb:
            progress_cb(5, 100, f"正在向 {self.provider_id} 提交视频任务…")
        task_id = self.submit_task(req, model)
        if not task_id:
            raise RuntimeError(normalize_video_error("平台未返回任务编号", self.provider_id, api_key=self.api_key))

        timeout_sec = compute_poll_timeout_sec(req.duration_sec)
        deadline = time.time() + timeout_sec
        interval = max(0.01, float(self.poll_interval_min))
        max_interval = max(interval, float(self.poll_interval_max))
        poll_count = 0
        consecutive_poll_errors = 0
        final_poll: VideoPollResult | None = None

        while True:
            if cancel_event and cancel_event.is_set():
                try:
                    self.cancel_task(task_id, model)
                except Exception:
                    pass
                raise InterruptedError("已取消云端视频任务")
            if time.time() > deadline:
                try:
                    self.cancel_task(task_id, model)
                except Exception:
                    pass
                raise RuntimeError(f"云端视频生成超时（超过 {int(timeout_sec // 60)} 分钟），请稍后重试或缩短时长。")

            try:
                poll_res = self.poll_task(task_id, model, cancel_event=cancel_event, deadline=deadline)
            except _RETRYABLE_NETWORK_EXCEPTIONS as exc:
                consecutive_poll_errors += 1
                if consecutive_poll_errors > 5:
                    try:
                        self.cancel_task(task_id, model)
                    except Exception:
                        pass
                    raise RuntimeError(normalize_video_error(exc, self.provider_id, api_key=self.api_key)) from exc
                delay = _RETRY_BACKOFF_SCHEDULE[min(consecutive_poll_errors - 1, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                try:
                    self._sleep_interruptible(min(delay, max(0.0, deadline - time.time())), cancel_event)
                except InterruptedError:
                    try:
                        self.cancel_task(task_id, model)
                    except Exception:
                        pass
                    raise
                continue
            consecutive_poll_errors = 0
            poll_count += 1
            if poll_res.status == "succeeded":
                final_poll = poll_res
                break
            if poll_res.status == "cancelled":
                raise InterruptedError("云端视频任务已取消")
            if poll_res.status == "failed":
                msg = poll_res.error_message or "云端任务执行失败"
                raise RuntimeError(normalize_video_error(msg, self.provider_id, api_key=self.api_key))

            if progress_cb:
                if poll_res.progress_pct is not None:
                    pct = max(10, min(85, int(10 + poll_res.progress_pct * 0.75)))
                else:
                    pct = min(84, 12 + poll_count * 4)
                label = "正在排队等待云端生成…" if poll_res.status == "queued" else "云端正在渲染视频画面…"
                progress_cb(pct, 100, label)

            try:
                self._sleep_interruptible(interval, cancel_event)
            except InterruptedError:
                try:
                    self.cancel_task(task_id, model)
                except Exception:
                    pass
                raise
            interval = min(max_interval, interval * 1.25)

        if cancel_event and cancel_event.is_set():
            raise InterruptedError("已取消云端视频任务")
        assert final_poll is not None
        video_url = self.resolve_download_url(final_poll, model, cancel_event=cancel_event, deadline=deadline)
        if not video_url:
            raise RuntimeError("云端任务显示完成，但未返回视频下载地址。")

        if progress_cb:
            progress_cb(86, 100, "正在下载云端生成视频…")
        dl_headers = self.get_download_headers(video_url)
        out_path = download_video_safely(
            video_url,
            Path(output_mp4_path),
            allow_loopback=self._allow_loopback(),
            headers=dl_headers,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
        if progress_cb:
            progress_cb(100, 100, "云端视频下载完成")

        return VideoGenResult(
            mp4_path=out_path,
            provider=self.provider_id,
            model=model,
            task_id=task_id,
            duration_sec=int(req.duration_sec),
            resolution=str(req.resolution),
            has_audio=bool(req.generate_audio),
            elapsed_sec=round(time.time() - t0, 2),
            bytes_size=out_path.stat().st_size,
            source_url=video_url,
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

    @staticmethod
    def _uses_unified_media_schema(model: str) -> bool:
        low = (model or "").strip().lower()
        return low.startswith(("wan2.7-", "wan3.0-", "happywan"))

    def submit_task(self, req: VideoGenRequest, model: str) -> str:
        mode = req.mode.lower()
        low_model = model.lower()
        is_dedicated_kf2v = "kf2v" in low_model
        is_unified = self._uses_unified_media_schema(model)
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
        if spec is None or spec.get("supports_audio_toggle"):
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
            if req_ratio:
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
            params["size"] = _resolution_ratio_to_dashscope_size(req.resolution, req.ratio)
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
        _, payload = self._request_json("POST", f"{self.api_base}{endpoint}", headers=headers, json=body, timeout=120.0)
        output = payload.get("output") if isinstance(payload.get("output"), dict) else {}
        return str(output.get("task_id") or payload.get("task_id") or "").strip()

    def poll_task(
        self,
        task_id: str,
        model: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> VideoPollResult:
        _, payload = self._request_json_with_retry(
            "GET",
            f"{self.api_base}/tasks/{urllib.parse.quote(task_id, safe='')}",
            headers=self._auth_headers(),
            timeout=30.0,
            cancel_event=cancel_event,
            deadline=deadline,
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
    ) -> None:
        super().__init__(settings, catalog=catalog, tmp_dir=tmp_dir)
        self.api_base = _MINIMAX_BASE_SUFFIX_RE.sub("", self.api_base).rstrip("/")

    @staticmethod
    def is_v2_model(model: str) -> bool:
        return (model or "").strip().lower().startswith("minimax-h3")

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

    def submit_task(self, req: VideoGenRequest, model: str) -> str:
        if self.is_v2_model(model):
            return self._submit_v2(req, model)
        return self._submit_v1(req, model)

    def _submit_v2(self, req: VideoGenRequest, model: str) -> str:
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
        elif req_ratio:
            body["ratio"] = req_ratio

        headers = {**self._auth_headers(), "Content-Type": "application/json"}
        _, payload = self._request_json("POST", f"{self.api_base}/v2/video_generation", headers=headers, json=body, timeout=120.0)
        task_obj = payload.get("task") if isinstance(payload.get("task"), dict) else {}
        return str(payload.get("task_id") or task_obj.get("id") or "").strip()

    def _submit_v1(self, req: VideoGenRequest, model: str) -> str:
        mode = req.mode.lower()
        body: dict[str, Any] = {
            "model": model,
            "prompt": req.prompt.strip(),
            "duration": int(req.duration_sec),
            "resolution": str(req.resolution or "768P"),
            "prompt_optimizer": False,
        }
        if mode in ("i2v", "fl2v") and req.first_frame:
            body["first_frame_image"] = prepare_video_init_image_b64(req.first_frame)
        if mode == "fl2v" and req.last_frame:
            body["last_frame_image"] = prepare_video_init_image_b64(req.last_frame)
        if mode == "r2v" and req.ref_images:
            body["subject_reference"] = [
                {"type": "character", "image": [prepare_video_init_image_b64(p) for p in req.ref_images]}
            ]

        headers = {**self._auth_headers(), "Content-Type": "application/json"}
        _, payload = self._request_json("POST", f"{self.api_base}/v1/video_generation", headers=headers, json=body, timeout=120.0)
        base_resp = payload.get("base_resp") if isinstance(payload.get("base_resp"), dict) else {}
        if base_resp and int(base_resp.get("status_code") or 0) != 0:
            raise RuntimeError(normalize_video_error(base_resp.get("status_msg") or "提交失败", self.provider_id, api_key=self.api_key))
        return str(payload.get("task_id") or "").strip()

    def poll_task(
        self,
        task_id: str,
        model: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> VideoPollResult:
        if self.is_v2_model(model):
            _, payload = self._request_json_with_retry(
                "GET",
                f"{self.api_base}/v2/query/video_generation/{urllib.parse.quote(task_id, safe='')}",
                headers=self._auth_headers(),
                timeout=30.0,
                cancel_event=cancel_event,
                deadline=deadline,
            )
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
            cancel_event=cancel_event,
            deadline=deadline,
        )
        base_resp = payload.get("base_resp") if isinstance(payload.get("base_resp"), dict) else {}
        if base_resp and int(base_resp.get("status_code") or 0) != 0:
            return VideoPollResult(status="failed", error_message=str(base_resp.get("status_msg") or "查询失败"), raw=payload)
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
            cancel_event=cancel_event,
            deadline=deadline,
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

    def submit_task(self, req: VideoGenRequest, model: str) -> str:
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
            "resolution": str(req.resolution or "720p"),
            "ratio": str(req.ratio or "adaptive"),
            "generate_audio": bool(req.generate_audio),
            "watermark": False,
        }
        headers = {**self._auth_headers(), "Content-Type": "application/json"}
        _, payload = self._request_json(
            "POST",
            f"{self.api_base}/contents/generations/tasks",
            headers=headers,
            json=body,
            timeout=120.0,
        )
        return str(payload.get("id") or payload.get("task_id") or "").strip()

    def poll_task(
        self,
        task_id: str,
        model: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> VideoPollResult:
        _, payload = self._request_json_with_retry(
            "GET",
            f"{self.api_base}/contents/generations/tasks/{urllib.parse.quote(task_id, safe='')}",
            headers=self._auth_headers(),
            timeout=30.0,
            cancel_event=cancel_event,
            deadline=deadline,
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
            if 200 <= code < 300:
                return {"ok": True, "provider": self.provider_id, "model": model, "message": "火山方舟 / BytePlus 视频接口连通正常。"}
            return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error(_extract_error_message(payload, code), self.provider_id, code, self.api_key)}
        except Exception as exc:
            return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error(exc, self.provider_id, api_key=self.api_key)}


class OpenAIVideoAdapter(BaseCloudVideoAdapter):
    """OpenAI `/v1/videos` multipart standard & compatible relay adapter."""

    provider_id = "openai_video"

    def submit_task(self, req: VideoGenRequest, model: str) -> str:
        size_str, target_dims = _parse_openai_size(req.resolution)
        data: dict[str, str] = {
            "model": model,
            "prompt": req.prompt.strip(),
            "seconds": str(int(req.duration_sec)),
            "size": size_str,
        }
        ref_path = req.first_frame or (req.ref_images[0] if req.ref_images else None)
        if req.mode.lower() != "t2v" and ref_path is not None:
            jpeg_bytes = prepare_resized_jpeg_bytes(ref_path, target_dims)
            files: Any = {"input_reference": ("input_reference.jpg", jpeg_bytes, "image/jpeg")}
            _, payload = self._request_json(
                "POST",
                f"{self.api_base}/videos",
                headers=self._auth_headers(),
                data=data,
                files=files,
                timeout=120.0,
            )
        else:
            mp_fields: list[tuple[str, tuple[None, str]]] = [(k, (None, v)) for k, v in data.items()]
            code, payload = self._request_json(
                "POST",
                f"{self.api_base}/videos",
                headers=self._auth_headers(),
                files=mp_fields,
                timeout=120.0,
                allow_error_status=True,
            )
            if code == 415:
                code, payload = self._request_json(
                    "POST",
                    f"{self.api_base}/videos",
                    headers={**self._auth_headers(), "Content-Type": "application/json"},
                    json=data,
                    timeout=120.0,
                    allow_error_status=True,
                )
            if code >= 400:
                err_msg = _extract_error_message(payload, code)
                raise RuntimeError(normalize_video_error(err_msg, self.provider_id, code, self.api_key))
        return str(payload.get("id") or payload.get("task_id") or "").strip()

    def poll_task(
        self,
        task_id: str,
        model: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> VideoPollResult:
        _, payload = self._request_json_with_retry(
            "GET",
            f"{self.api_base}/videos/{urllib.parse.quote(task_id, safe='')}",
            headers=self._auth_headers(),
            timeout=30.0,
            cancel_event=cancel_event,
            deadline=deadline,
        )
        raw_status = str(payload.get("status") or "").strip().lower()
        if not raw_status:
            err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            return VideoPollResult(
                status="failed",
                error_message=str(err.get("message") or payload.get("message") or "OpenAI 兼容接口未返回任务状态"),
                raw=payload,
            )
        if raw_status in ("completed", "succeeded"):
            direct_url = str(payload.get("video_url") or payload.get("url") or "").strip()
            if not direct_url:
                direct_url = f"{self.api_base}/videos/{urllib.parse.quote(task_id, safe='')}/content"
            return VideoPollResult(status="succeeded", video_url=direct_url, raw=payload)
        if raw_status in ("failed", "expired"):
            err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            return VideoPollResult(status="failed", error_message=str(err.get("message") or payload.get("message") or raw_status), raw=payload)
        if raw_status in ("cancelled", "canceled"):
            return VideoPollResult(status="cancelled", raw=payload)
        prog = payload.get("progress")
        if not isinstance(prog, bool) and isinstance(prog, (int, float)) and math.isfinite(prog):
            prog_int: int | None = max(0, min(100, int(prog)))
        else:
            prog_int = None
        if raw_status == "queued":
            return VideoPollResult(status="queued", progress_pct=prog_int, raw=payload)
        return VideoPollResult(status="running", progress_pct=prog_int, raw=payload)

    def get_download_headers(self, video_url: str) -> dict[str, str]:
        if _origin_key(video_url) == _origin_key(self.api_base):
            return self._auth_headers()
        return {}

    def test_connection(self) -> dict[str, Any]:
        model = self._effective_model()
        try:
            self._validate_base_and_key()
            code, payload = self._request_json(
                "GET",
                f"{self.api_base}/models",
                headers=self._auth_headers(),
                timeout=15.0,
                allow_error_status=True,
            )
            if code in (401, 403):
                return {"ok": False, "provider": self.provider_id, "model": model, "message": "OpenAI / 聚合中转密钥无效或没有权限。"}
            if 200 <= code < 300:
                return {"ok": True, "provider": self.provider_id, "model": model, "message": "OpenAI 兼容视频接口连通正常。"}
            return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error(_extract_error_message(payload, code), self.provider_id, code, self.api_key)}
        except Exception as exc:
            return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error(exc, self.provider_id, api_key=self.api_key)}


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
) -> BaseCloudVideoAdapter:
    provider_id = str((settings or {}).get("video_provider") or "dashscope_wan").strip()
    adapter_cls = VIDEO_ADAPTERS.get(provider_id)
    if adapter_cls is None:
        raise ValueError(f"暂不支持的视频接口平台：{provider_id}")
    return adapter_cls(settings, catalog=catalog, tmp_dir=tmp_dir)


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
