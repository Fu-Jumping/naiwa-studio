"""Unified cloud video generation adapters for Naiwa Studio V2.

Supports four first-batch providers driven by `presets/video_models.json`:
1. `dashscope_wan`: Alibaba Cloud Model Studio (Wan 2.2–3.0 & HappyWan).
2. `minimax_video`: MiniMax H3 (V2) & Hailuo / 01 (V1) with automatic prefix routing.
3. `volc_seedance`: ByteDance Volcengine Ark / BytePlus Seedance (with DELETE cancel).
4. `openai_video`: OpenAI `/v1/videos` standard & compatible third-party relays.
"""

from __future__ import annotations

import array
import base64
import contextlib
import io
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import struct
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import uuid
import zlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import requests
from PIL import Image, ImageChops, ImageOps, UnidentifiedImageError

from app import cloud_http, cloud_media, cloud_parsers
from app.backends import (
    CloudAPIError,
    ProgressCallback,
    _is_loopback_host,
    _is_pre_connect_network_error as _backends_is_pre_connect_network_error,
    _resolve_safe_public_ips,
    _safe_http_request,
    _safe_http_stream,
    same_credential_domain,
)
from app.logging_setup import redact_text, register_secret
from app.runtime_paths import get_resource_root

_ORIG_RESOLVE_SAFE_PUBLIC_IPS = _resolve_safe_public_ips

_log = logging.getLogger("naiwa.video_backends")

MAX_VIDEO_DOWNLOAD_BYTES = 300 * 1024 * 1024  # 300 MB for 30–45s 1080P/4K MP4
MAX_INIT_IMAGE_BYTES = 8 * 1024 * 1024
MAX_REF_IMAGE_AXIS = 16384
MAX_REF_IMAGE_PIXELS = 80_000_000
DEFAULT_USD_TO_CNY = 7.2
VALID_VIDEO_MODES = frozenset({"i2v", "fl2v", "r2v", "t2v"})
VALID_VIDEO_DIALECTS = frozenset({
    "auto",
    "openai_videos",
    "newapi_video",
    "kling_video",
    "gemini_veo",
    "chat_video",
    "duomi_video",
    "grsai_video",
    "suchuang_video",
})
_DASHSCOPE_PUBLIC_HOSTS = frozenset({"dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com"})
_EXPLICIT_RATIO_R2V_MODELS = frozenset({"minimax-h3-lite", "minimax-h3-nc"})
_RES_TO_OPENAI_SIZE = {
    "480P": "854x480",
    "720P": "1280x720",
    "1080P": "1920x1080",
    "2K": "1920x1080",
    "4K": "3840x2160",
}
_PORTRAIT_RES_TO_OPENAI_SIZE = {
    "480P": "480x854",
    "720P": "720x1280",
    "1080P": "1080x1920",
    "2K": "1080x1920",
    "4K": "2160x3840",
}
_SQUARE_RES_TO_OPENAI_SIZE = {
    "480P": "480x480",
    "720P": "720x720",
    "1080P": "1024x1024",
    "2K": "1024x1024",
    "4K": "2160x2160",
}
_OPENAI_RATIO_SIZE_MAP: dict[tuple[str, str], str] = {
    ("480P", "2:3"): "512x768",
    ("480P", "3:2"): "768x512",
    ("480P", "21:9"): "960x416",
    ("720P", "2:3"): "832x1248",
    ("720P", "3:2"): "1248x832",
    ("720P", "21:9"): "1680x720",
    ("1080P", "2:3"): "1280x1920",
    ("1080P", "3:2"): "1920x1280",
    ("1080P", "21:9"): "2520x1080",
    ("2K", "2:3"): "1280x1920",
    ("2K", "3:2"): "1920x1280",
    ("2K", "21:9"): "2520x1080",
    ("4K", "2:3"): "2160x3240",
    ("4K", "3:2"): "3240x2160",
    ("4K", "21:9"): "3840x1648",
}
_DASHSCOPE_SIZE_MAP: dict[tuple[str, str], str] = {
    ("480P", "16:9"): "832*480",
    ("480P", "9:16"): "480*832",
    ("480P", "1:1"): "624*624",
    ("480P", "4:3"): "720*544",
    ("480P", "3:4"): "544*720",
    ("480P", "2:3"): "544*832",
    ("480P", "3:2"): "832*544",
    ("480P", "21:9"): "960*416",
    ("720P", "16:9"): "1280*720",
    ("720P", "9:16"): "720*1280",
    ("720P", "1:1"): "960*960",
    ("720P", "4:3"): "1088*832",
    ("720P", "3:4"): "832*1088",
    ("720P", "2:3"): "832*1248",
    ("720P", "3:2"): "1248*832",
    ("720P", "21:9"): "1680*720",
    ("1080P", "16:9"): "1920*1080",
    ("1080P", "9:16"): "1080*1920",
    ("1080P", "1:1"): "1440*1440",
    ("1080P", "4:3"): "1632*1248",
    ("1080P", "3:4"): "1248*1632",
    ("1080P", "2:3"): "1280*1920",
    ("1080P", "3:2"): "1920*1280",
    ("1080P", "21:9"): "2520*1080",
    ("4K", "16:9"): "3840*2160",
    ("4K", "9:16"): "2160*3840",
    ("4K", "1:1"): "2160*2160",
    ("4K", "4:3"): "2880*2160",
    ("4K", "3:4"): "2160*2880",
    ("4K", "2:3"): "2160*3240",
    ("4K", "3:2"): "3240*2160",
    ("4K", "21:9"): "3840*1648",
}
_GENERIC_RES_TO_WXH_CANDIDATES: dict[str, tuple[str, ...]] = {
    "480P": ("480x854", "854x480", "480x480"),
    "720P": ("720x1280", "1280x720", "720x720"),
    "1080P": ("1080x1920", "1920x1080", "1024x1024"),
    "2K": ("1920x1080", "1080x1920"),
    "4K": ("3840x2160", "2160x3840"),
}
_SIZE_RE = re.compile(r"^(\d{2,4})x(\d{2,4})$", re.IGNORECASE)
_MINIMAX_BASE_SUFFIX_RE = re.compile(r"(?<!/api)/v[12]$", re.IGNORECASE)
_KNOWN_VIDEO_SUBMIT_SUFFIXES: tuple[str, ...] = (
    "/services/aigc/video-generation/video-synthesis",
    "/services/aigc/image2video/video-synthesis",
    "/contents/generations/tasks",
    "/v1/videos/text2video",
    "/v1/videos/image2video",
    "/v1/video/generations",
    "/v1/chat/completions",
    "/v2/video_generation",
    "/v1/video_generation",
    "/api/video/generate",
    "/api/video/submit",
    "/v1/videos",
)
_VEO_SUBMIT_SUFFIX_RE = re.compile(r"/models/[^/]+:predictLongRunning$", re.IGNORECASE)
_VEO_OP_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_PROGRESS_STR_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*%?\s*$")
_VIDEO_TERMINAL_MODERATED_TOKENS = frozenset({
    "moderation_blocked",
    "content_policy_violation",
    "content_filtered",
    "safety_blocked",
    "safety_filtered",
    "rai_filtered",
    "blocked",
    "nsfw",
    "censored",
    "policy_violation",
    "moderated",
})
_VIDEO_TERMINAL_FAILED_TOKENS = frozenset({
    "terminated",
    "system_error",
    "timeout",
    "timed_out",
    "time_out",
    "not_found",
    "task_not_found",
    "job_not_found",
    "expired",
    "unknown",
    "fail",
    "failed",
    "error",
    "errored",
    "abort",
    "aborted",
    "rejected",
    "invalid",
    "dead",
    "lost",
    "deleted",
    "removed",
})
_VIDEO_EXPLICIT_CANCEL_TOKENS = frozenset({
    "cancel",
    "cancelled",
    "canceled",
    "user_cancelled",
    "user_canceled",
    "stopped_by_user",
})
_VIDEO_FAILURE_SUBSTRINGS = (
    "error",
    "fail",
    "block",
    "reject",
    "invalid",
    "moderat",
    "safety",
    "policy",
    "filter",
    "terminat",
    "timeout",
    "timed_out",
    "not_found",
    "expir",
    "denied",
    "forbid",
    "quota",
    "limit",
)
_RESOLVE_DOWNLOAD_TIMEOUT_SEC = 60.0
_DOWNLOAD_WALL_TIMEOUT_SEC = 600.0
_DOWNLOAD_IDLE_TIMEOUT_SEC = 60.0
_POLL_LONG_BACKOFF_MAX_SEC = 10.0
_POLL_FAST_PHASE_SEC = 60.0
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
    if res_key == "4K":
        return "3840*2160"
    return "1280*720"


class _CombinedStopEvent:
    """Lightweight event view returning True when either cancel_event or shutdown_event is set."""

    def __init__(self, cancel_event: threading.Event | None, shutdown_event: threading.Event | None) -> None:
        self._cancel = cancel_event
        self._shutdown = shutdown_event

    def is_set(self) -> bool:
        return bool(
            (self._cancel is not None and self._cancel.is_set())
            or (self._shutdown is not None and self._shutdown.is_set())
        )

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        if self._cancel is not None and self._shutdown is None:
            return self._cancel.wait(timeout=timeout)
        if self._shutdown is not None and self._cancel is None:
            return self._shutdown.wait(timeout=timeout)
        if self._cancel is None and self._shutdown is None:
            if timeout is not None and timeout > 0:
                time.sleep(timeout)
            return False
        end = (time.monotonic() + float(timeout)) if timeout is not None else None
        while not self.is_set():
            if end is not None:
                rem = end - time.monotonic()
                if rem <= 0:
                    return self.is_set()
                step = min(0.1, rem)
            else:
                step = 0.1
            assert self._cancel is not None
            if self._cancel.wait(timeout=step):
                return True
        return True


def _normalize_video_poll_status(
    raw_status: Any,
    payload: dict[str, Any] | None = None,
    *,
    numeric_domain: str = "",
    extra_video_url: str = "",
) -> tuple[str, bool]:
    """Normalize remote status into `(status, is_unknown_raw)` preventing infinite polling on terminal states."""
    has_lro_done = isinstance(payload, dict) and isinstance(payload.get("done"), bool)
    if has_lro_done and payload["done"] is True and payload.get("error"):
        return "failed", False

    if raw_status is None or (isinstance(raw_status, str) and not raw_status.strip()):
        if has_lro_done:
            return ("succeeded", False) if payload["done"] is True else ("running", False)
        if extra_video_url:
            return "succeeded", False
        return "failed", False

    raw_norm = ""
    if isinstance(raw_status, str):
        raw_norm = re.sub(r"[\s-]+", "_", raw_status.strip().lower())
        if raw_norm in _VIDEO_TERMINAL_MODERATED_TOKENS:
            return "moderated", False
        if raw_norm in _VIDEO_TERMINAL_FAILED_TOKENS:
            return "failed", False
        if raw_norm in _VIDEO_EXPLICIT_CANCEL_TOKENS:
            return "cancelled", False

    # Evaluate raw_status independently of payload["done"] so `done: true` cannot mask explicit failure/cancel states.
    norm = cloud_parsers.normalize_status_text(raw_status, None, numeric_domain=numeric_domain)
    if (
        norm == "cancelled"
        and raw_norm
        and raw_norm not in _VIDEO_EXPLICIT_CANCEL_TOKENS
        and not (numeric_domain and cloud_parsers.resolve_numeric_status(numeric_domain, raw_status) == "cancelled")
    ):
        # Remote timeout / not_found / expired are failures, never user cancellations (VID-07)
        return "failed", False
    if norm == "unknown":
        if raw_norm and any(tok in raw_norm for tok in _VIDEO_FAILURE_SUBSTRINGS):
            return "failed", False
        if extra_video_url:
            return "succeeded", False
        if has_lro_done and payload["done"] is True:
            return "succeeded", False
        return "running", True
    return norm, False


def _validate_and_quote_veo_operation(task_id: str) -> str:
    """Validate Gemini Veo operation name against path traversal, query/fragment injection & schemes (VID-10)."""
    raw = (task_id or "").strip()
    if not raw:
        raise CloudAPIError("Gemini Veo 操作编号为空，无法查询进度。", category="relay")
    if (
        "://" in raw
        or "\\" in raw
        or "?" in raw
        or "#" in raw
        or "%" in raw
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw)
        or raw.startswith("/")
    ):
        raise CloudAPIError("Gemini Veo 返回了不合法的操作路径，已拒绝访问。", category="relay")
    parts = raw.split("/")
    if any(not seg or seg in (".", "..") or not _VEO_OP_SEG_RE.match(seg) for seg in parts):
        raise CloudAPIError("Gemini Veo 返回了不合法的操作路径段，已拒绝访问。", category="relay")
    quoted_parts = [urllib.parse.quote(seg, safe="") for seg in parts]
    if parts[0] in ("models", "operations"):
        return "/".join(quoted_parts)
    if len(parts) == 1:
        return f"operations/{quoted_parts[0]}"
    raise CloudAPIError("Gemini Veo 返回了不支持的操作路径前缀，已拒绝访问。", category="relay")


def _validate_path_segment(
    val: str,
    label: str,
    *,
    error_cls: type[Exception] = CloudAPIError,
) -> str:
    """Reject empty, dot-segment, path/query/fragment/encoded-traversal, or control-char path segments."""
    clean = (val or "").strip() if isinstance(val, str) else ""
    if (
        not clean
        or clean in (".", "..")
        or any(ch in clean for ch in ("/", "\\", "?", "#", "%"))
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in clean)
    ):
        if issubclass(error_cls, CloudAPIError):
            raise error_cls(f"{label}包含非法路径字符，已拒绝访问。", category="relay")
        raise error_cls(f"{label}包含非法路径字符，已拒绝访问。")
    return clean


def _strip_known_video_submit_suffix(path: str) -> str:
    """Strip a known trailing video submit endpoint while preserving reverse-proxy subpaths (VID-11)."""
    clean = re.sub(r"/{2,}", "/", path or "").rstrip("/")
    if not clean:
        return ""
    m_veo = _VEO_SUBMIT_SUFFIX_RE.search(clean)
    if m_veo:
        return clean[: m_veo.start()].rstrip("/")
    low = clean.lower()
    for suf in _KNOWN_VIDEO_SUBMIT_SUFFIXES:
        if low.endswith(suf):
            return clean[: -len(suf)].rstrip("/")
    return clean


def _is_json_container_text(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
        return True
    if s.startswith(("{", "[")) and ('"' in s[:80] and ":" in s[:120]):
        return True
    return False


def _is_pre_connect_network_error(exc: BaseException) -> bool:
    """Return True only when a connection failure clearly occurred before sending the HTTP request body."""
    shared_helper = getattr(cloud_http, "is_pre_connect_network_error", None)
    if callable(shared_helper):
        return bool(shared_helper(exc))
    return _backends_is_pre_connect_network_error(exc)


def _is_model_not_found_404(payload: dict[str, Any], err_msg: str) -> bool:
    """Distinguish a 404 model-not-found error from a missing-route 404 (CS-VID-06)."""
    err_obj = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    code_low = str(err_obj.get("code") or payload.get("code") or "").strip().lower()
    if code_low in ("model_not_found", "modelnotfound"):
        return True
    low = (err_msg or "").lower()
    if "model" in low and any(
        tok in low
        for tok in ("does not exist", "not found", "no such model", "invalid model", "unknown model", "unsupported model")
    ):
        return True
    if "模型" in (err_msg or "") and any(tok in (err_msg or "") for tok in ("不存在", "未找到", "无权", "不支持")):
        return True
    return False


@dataclass(frozen=True)
class VideoRouteDescriptor:
    """Immutable routing snapshot locked before submit and persisted for safe restart recovery (CS-VID-12)."""

    provider: str
    api_base: str
    exact_url: bool = False
    auth_mode: str = "auto"
    dialect: str = "auto"
    kind: str = ""
    response_family: str = ""
    key_index: int = 0
    immediate_url: str = ""
    resumable: bool = True
    max_submit_attempts: int = 1
    used_backup: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "api_base": self.api_base,
            "exact_url": bool(self.exact_url),
            "auth_mode": self.auth_mode,
            "dialect": self.dialect,
            "kind": self.kind,
            "response_family": self.response_family,
            "key_index": int(self.key_index),
            "immediate_url": self.immediate_url,
            "resumable": bool(self.resumable),
            "max_submit_attempts": 1,
            "used_backup": bool(self.used_backup),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, default_provider: str = "", default_base: str = "") -> "VideoRouteDescriptor":
        raw_kidx = data.get("key_index", 0)
        try:
            kidx = max(0, int(raw_kidx)) if not isinstance(raw_kidx, bool) else 0
        except (TypeError, ValueError):
            kidx = 0
        return cls(
            provider=str(data.get("provider") or default_provider),
            api_base=str(data.get("api_base") or default_base),
            exact_url=bool(data.get("exact_url", False)),
            auth_mode=str(data.get("auth_mode") or "auto"),
            dialect=str(data.get("dialect") or "auto"),
            kind=str(data.get("kind") or ""),
            response_family=str(data.get("response_family") or ""),
            key_index=kidx,
            immediate_url=str(data.get("immediate_url") or ""),
            resumable=bool(data.get("resumable", True)),
            max_submit_attempts=1,
            used_backup=bool(data.get("used_backup") or data.get("using_backup", False)),
        )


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
    seed: int | None = None
    watermark: bool = False
    kling_mode: str = ""
    cfg_scale: float | None = None
    callback_url: str = ""


@dataclass
class VideoPollResult:
    status: str  # queued | running | succeeded | failed | cancelled | moderated
    video_url: str = ""
    file_id: str = ""
    error_message: str = ""
    progress_pct: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    trace_ids: dict[str, str] = field(default_factory=dict)
    unknown_raw_status: bool = False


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
    res_key = (resolution or "").strip()
    raw_rate = catalog.get("usd_to_cny") if catalog else None
    try:
        usd_to_cny = float(raw_rate) if raw_rate is not None and not isinstance(raw_rate, bool) else DEFAULT_USD_TO_CNY
    except (TypeError, ValueError):
        usd_to_cny = DEFAULT_USD_TO_CNY
    if not math.isfinite(usd_to_cny) or usd_to_cny <= 0:
        usd_to_cny = DEFAULT_USD_TO_CNY

    spec = find_video_model_spec(catalog, provider_id, model_id)
    pricing = (spec or {}).get("pricing") or {}
    currency = str(pricing.get("currency") or "CNY").upper()

    if isinstance(duration_sec, bool) or duration_sec is None:
        return {
            "known": False,
            "currency": currency,
            "estimated_amount": None,
            "estimated_cny": None,
            "high_cost_warning": False,
            "note": "视频时长格式无效，需为大于或等于 1 的整数秒",
        }
    try:
        dur_f = float(duration_sec)
        if not math.isfinite(dur_f) or not dur_f.is_integer():
            raise ValueError("non-integer")
        raw_dur = int(dur_f)
    except (TypeError, ValueError, OverflowError):
        return {
            "known": False,
            "currency": currency,
            "estimated_amount": None,
            "estimated_cny": None,
            "high_cost_warning": False,
            "note": "视频时长格式无效，需为大于或等于 1 的整数秒",
        }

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

    # Enforce model duration constraints in cost estimation (VID-18)
    allowed_durs = spec.get("allowed_durations")
    if isinstance(allowed_durs, list) and allowed_durs:
        valid_durs = [int(d) for d in allowed_durs if not isinstance(d, bool)]
        if valid_durs and dur not in valid_durs:
            return {
                "known": False,
                "currency": currency,
                "estimated_amount": None,
                "estimated_cny": None,
                "high_cost_warning": False,
                "unsupported_combo": True,
                "note": f"当前模型仅支持 {valid_durs} 秒",
            }
    min_dur = spec.get("min_duration")
    if min_dur is not None and dur < int(min_dur):
        return {
            "known": False,
            "currency": currency,
            "estimated_amount": None,
            "estimated_cny": None,
            "high_cost_warning": False,
            "unsupported_combo": True,
            "note": f"当前模型最短支持 {int(min_dur)} 秒",
        }
    max_dur = spec.get("max_duration")
    if max_dur is not None and dur > int(max_dur):
        return {
            "known": False,
            "currency": currency,
            "estimated_amount": None,
            "estimated_cny": None,
            "high_cost_warning": False,
            "unsupported_combo": True,
            "note": f"当前模型最长仅支持 {int(max_dur)} 秒",
        }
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

    # Expand generic tier (`720P`/`1080P`) to WxH keys for OpenAI-style pricing tables (VID-18)
    res_candidates: list[str] = [res_key]
    res_up = res_key.upper()
    if res_up in _GENERIC_RES_TO_WXH_CANDIDATES:
        for alt in _GENERIC_RES_TO_WXH_CANDIDATES[res_up]:
            if alt not in res_candidates:
                res_candidates.append(alt)

    amount: float | None = None
    if unit == "clip":
        for rc in res_candidates:
            key = f"{rc}_{dur}"
            if key in rates:
                amount = float(rates[key])
                break
            found = next((float(v) for rk, rv in rates.items() if rk.lower() == key.lower() and (v := rv) is not None), None)
            if found is not None:
                amount = found
                break
    else:
        suffix = "_audio" if generate_audio else "_silent"
        for rc in res_candidates:
            candidates = (f"{rc}{suffix}", rc)
            for cand in candidates:
                if cand in rates:
                    amount = float(rates[cand]) * dur
                    break
                found = next((float(v) for k, v in rates.items() if k.lower() == cand.lower()), None)
                if found is not None:
                    amount = found * dur
                    break
            if amount is not None:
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
    extra_secrets: list[str] = []
    if api_key:
        if len(api_key) >= 4:
            extra_secrets.append(api_key)
        for kpart in cloud_http.split_key_pool(api_key):
            if len(kpart) >= 4 and kpart not in extra_secrets:
                extra_secrets.append(kpart)
    for sec in extra_secrets:
        raw = raw.replace(sec, "***")
    raw = redact_text(raw, extra_secrets=tuple(extra_secrets) if extra_secrets else None)
    low = raw.lower()
    provider_label = provider_id or "云端视频平台"

    if isinstance(exc_or_msg, UnicodeEncodeError) or ("latin-1" in low and "can't encode" in low):
        return f"{provider_label} 请求头或密钥包含不支持的中文或非英文字符，请核对后重试。"

    is_html = "<!doctype" in low[:200] or "<html" in low[:200]
    compact = re.sub(r"\s+", " ", raw).strip() if raw else ""
    is_json_container = _is_json_container_text(compact)
    snippet = ""
    if compact and not is_html and not is_json_container:
        skip_exact = {
            f"http {status_code}".lower() if status_code is not None else "",
            "unauthorized",
            "invalid_api_key",
            "forbidden",
        }
        if compact.lower() not in skip_exact:
            snippet = compact[:120]

    detail_suffix = f"（平台提示：{snippet}）" if snippet else ""

    cat, _ = cloud_http._classify_error_category(int(status_code or 0), raw, html_waf=is_html)
    if is_html and status_code != 400:
        return f"{provider_label} 返回了网页而非模型数据，请检查基础地址或代理设置。"
    if cat == "safety":
        return f"{provider_label} 内容审核未通过，请调整动作描述或参考图片后重试。{detail_suffix}"
    if cat == "region":
        return f"{provider_label} 暂不支持当前网络所在地区，请切换网络节点或确认接口区域。{detail_suffix}"
    if cat == "permission":
        return f"{provider_label} 拒绝了当前客户端或调用方式（{status_code or 403}），请确认接口兼容说明。{detail_suffix}"
    if status_code == 402 or cat == "billing":
        return f"{provider_label} 账户余额或额度不足，请先充值或更换其他密钥。{detail_suffix}"
    if status_code in (401, 403) or cat == "auth" or "authentication" in low:
        return f"{provider_label} 密钥无效或没有调用权限，请检查「设置 → 视频接口」中的密钥与区域。{detail_suffix}"
    if status_code == 404:
        return f"{provider_label} 未找到对应接口或模型（404），请检查基础地址与模型名称是否正确。{detail_suffix}"
    if status_code == 429 or cat == "rate_limit" or "throttl" in low:
        return f"{provider_label} 请求过于频繁（429），请稍后再试。{detail_suffix}"
    if status_code == 413:
        return f"{provider_label} 拒绝了过大的参考图片或请求内容（413），请缩小图片后重试。{detail_suffix}"
    if status_code == 422:
        clean_422 = "接口返回了网页或原始数据" if (is_html or is_json_container) else raw[:240]
        return f"{provider_label} 参数格式不符合要求（422）：{clean_422}"
    if status_code == 400 or "invalid parameter" in low or "invalidparameter" in low:
        clean_400 = "接口返回了网页或原始数据而非错误详情" if (is_html or is_json_container) else raw[:240]
        return f"{provider_label} 参数不被接受：{clean_400}"
    if status_code is not None and status_code >= 500:
        return f"{provider_label} 服务暂时异常（{status_code}），请稍后重试。{detail_suffix}"
    if "timed out" in low or "timeout" in low:
        return f"连接 {provider_label} 超时，请检查网络或稍后重试。"
    if "connection" in low or "max retries" in low:
        return f"无法连接到 {provider_label}，请检查接口地址与网络连接。"
    if is_html:
        return f"{provider_label} 返回了网页而非模型数据，请检查基础地址或代理设置。"
    if is_json_container:
        return f"{provider_label} 返回了异常数据，请稍后重试或核对平台状态。"
    return raw[:320] if raw else f"{provider_label} 请求失败，请稍后重试。"


def _format_size_limit(max_bytes: int) -> str:
    if max_bytes < 1024 * 1024:
        return f"{max(1, int(round(max_bytes / 1024.0)))} KB"
    return f"{max_bytes / (1024 * 1024):.1f} MB"


def _safe_exif_transpose(im: Image.Image) -> Image.Image:
    try:
        return ImageOps.exif_transpose(im)
    except Exception:
        im.load()
        return im


def _convert_float_to_l(im: Image.Image) -> Image.Image:
    """Convert 32-bit float (`F`) image cleanly to 8-bit `L`, handling [0..1], [0..255], negatives & NaN/Inf."""
    lo, hi = im.getextrema()
    if math.isfinite(lo) and math.isfinite(hi):
        if 0.0 <= lo and hi <= 1.0:
            if hi == 0.0:
                return Image.new("L", im.size, 0)
            return im.point(lambda p: p * 255.0 + 0.5).convert("L")
        if 0.0 <= lo and hi <= 255.0:
            return im.point(lambda p: p + 0.5).convert("L")
        if lo == hi:
            if lo > 255.0:
                return im.point(lambda p: p * 0.0 + 255.0).convert("L")
            return Image.new("L", im.size, 0)
        scale = 255.0 / (hi - lo)
        offset = -lo * scale + 0.5
        return im.point(lambda p, s=scale, o=offset: p * s + o).convert("L")

    vals = array.array("f")
    vals.frombytes(im.tobytes())
    finite_lo = math.inf
    finite_hi = -math.inf
    for v in vals:
        if math.isfinite(v):
            if v < finite_lo:
                finite_lo = v
            if v > finite_hi:
                finite_hi = v
    out = bytearray(len(vals))
    if not math.isfinite(finite_lo):
        for idx, v in enumerate(vals):
            out[idx] = 255 if (math.isinf(v) and v > 0.0) else 0
        return Image.frombytes("L", im.size, bytes(out))
    if 0.0 <= finite_lo and finite_hi <= 1.0:
        scale, offset = (255.0, 0.5) if finite_hi > 0.0 else (0.0, 0.0)
    elif 0.0 <= finite_lo and finite_hi <= 255.0:
        scale, offset = 1.0, 0.5
    elif finite_lo == finite_hi:
        const_v = 255 if finite_lo > 255.0 else 0
        for idx, v in enumerate(vals):
            if math.isfinite(v):
                out[idx] = const_v
            elif math.isinf(v) and v > 0.0:
                out[idx] = 255
        return Image.frombytes("L", im.size, bytes(out))
    else:
        scale = 255.0 / (finite_hi - finite_lo)
        offset = -finite_lo * scale + 0.5
    for idx, v in enumerate(vals):
        if math.isfinite(v):
            iv = int(v * scale + offset)
            out[idx] = 0 if iv < 0 else (255 if iv > 255 else iv)
        elif math.isinf(v) and v > 0.0:
            out[idx] = 255
    return Image.frombytes("L", im.size, bytes(out))


def _composite_int_trns_white(l_im: Image.Image, i_im: Image.Image, trns_val: int) -> Image.Image:
    pos = i_im.point(lambda v, tv=trns_val: v - tv).convert("L")
    neg = i_im.point(lambda v, tv=trns_val: tv - v).convert("L")
    alpha_mask = ImageChops.lighter(pos, neg).point(lambda d: 0 if d == 0 else 255)
    return Image.composite(l_im, Image.new("L", l_im.size, 255), alpha_mask)


def _prepare_video_rgb_image(raw: Image.Image, src_name: str) -> Image.Image:
    """Validate size ceiling, apply EXIF orientation, normalize 16-bit/float/CMYK/alpha onto opaque white RGB."""
    w0, h0 = raw.size
    if w0 <= 0 or h0 <= 0:
        raise ValueError(f"参考图片尺寸异常：{src_name}")
    if w0 > MAX_REF_IMAGE_AXIS or h0 > MAX_REF_IMAGE_AXIS or (w0 * h0) > MAX_REF_IMAGE_PIXELS:
        raise ValueError(f"参考图片分辨率超出安全上限（{w0}x{h0}）：{src_name}")

    orig_trns = raw.info.get("transparency")
    im = _safe_exif_transpose(raw)
    mode = im.mode
    trns = im.info.get("transparency")
    if trns is None:
        trns = orig_trns

    if mode == "La":
        l_pre, a_ch = Image.frombytes("LA", im.size, im.tobytes()).split()
        out = ImageChops.add(l_pre, ImageOps.invert(a_ch)).convert("RGB")
        out.info.clear()
        return out

    if mode.startswith("I;16"):
        i_im = cloud_parsers.convert_int16_to_i(im)
        l_im = i_im.point(lambda p: p * (1.0 / 256.0)).convert("L")
        trns_val: int | None = None
        if isinstance(trns, int) and not isinstance(trns, bool):
            trns_val = trns
        elif isinstance(trns, (bytes, bytearray)) and len(trns) == 2:
            byte_order = "little" if mode == "I;16L" else (sys.byteorder if mode == "I;16N" else "big")
            trns_val = int.from_bytes(trns, byte_order)
        if trns_val is not None:
            l_im = _composite_int_trns_white(l_im, i_im, trns_val)
        l_im.info.pop("transparency", None)
        out = l_im.convert("RGB")
        out.info.clear()
        return out

    if mode == "I":
        lo, hi = im.getextrema()
        if 0 <= lo and hi <= 255:
            l_im = im.convert("L")
        elif lo == hi:
            v = int(lo * (1.0 / 256.0)) if (0 <= lo <= 65535) else (255 if lo > 255 else 0)
            l_im = Image.new("L", im.size, v)
        elif 0 <= lo and hi <= 65535:
            l_im = im.point(lambda p: p * (1.0 / 256.0)).convert("L")
        else:
            scale = 255.0 / (hi - lo)
            offset = -lo * scale + 0.5
            l_im = im.point(lambda p, s=scale, o=offset: p * s + o).convert("L")
        if isinstance(trns, int) and not isinstance(trns, bool):
            l_im = _composite_int_trns_white(l_im, im, trns)
        l_im.info.pop("transparency", None)
        out = l_im.convert("RGB")
        out.info.clear()
        return out

    if mode == "F":
        l_im = _convert_float_to_l(im)
        l_im.info.pop("transparency", None)
        out = l_im.convert("RGB")
        out.info.clear()
        return out

    has_trns = trns is not None or bool(getattr(im, "has_transparency_data", False))
    if mode in ("RGBA", "LA", "PA", "RGBa") or (has_trns and mode in ("P", "L", "RGB")):
        if trns is not None and "transparency" not in im.info and mode in ("P", "L", "RGB"):
            im.info["transparency"] = trns
        try:
            rgba = im.convert("RGBA")
        except (TypeError, ValueError):
            im.info.pop("transparency", None)
            rgba = im.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        out = Image.alpha_composite(bg, rgba).convert("RGB")
        out.info.clear()
        return out

    out = im.copy() if mode == "RGB" else im.convert("RGB")
    out.info.clear()
    return out


def _load_video_ref_rgb(image_path: Path) -> Image.Image:
    src = Path(image_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到参考图片：{src}")
    try:
        with Image.open(src) as raw:
            return _prepare_video_rgb_image(raw, src.name)
    except (FileNotFoundError, ValueError):
        raise
    except Image.DecompressionBombError as exc:
        raise ValueError(f"参考图片分辨率超出安全上限：{src.name}") from exc
    except (UnidentifiedImageError, OSError, SyntaxError, struct.error, zlib.error) as exc:
        raise ValueError(f"参考图片损坏或格式不受支持：{src.name}") from exc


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
    im = _load_video_ref_rgb(src)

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

    while len(data) > max_bytes and max(im.size) > 256:
        # Scale both axes by the same factor to preserve aspect ratio (VID-20)
        nw = max(1, int(round(im.width * 0.8)))
        nh = max(1, int(round(im.height * 0.8)))
        if (nw, nh) == im.size:
            break
        im = im.resize((nw, nh), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=70, optimize=True)
        data = buf.getvalue()

    if len(data) > max_bytes:
        raise RuntimeError(f"参考图片压缩后仍超过 {_format_size_limit(max_bytes)} 上限。")

    encoded = base64.b64encode(data).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def prepare_resized_jpeg_bytes(
    image_path: Path,
    target_size: tuple[int, int],
    jpeg_quality: int = 90,
    *,
    max_bytes: int = MAX_INIT_IMAGE_BYTES,
) -> bytes:
    """Pad image onto opaque white RGB at exact `WxH` JPEG bytes without cropping heads/feet."""
    try:
        raw_tw, raw_th = target_size
        if isinstance(raw_tw, bool) or isinstance(raw_th, bool):
            raise ValueError("bool")
        tw_f, th_f = float(raw_tw), float(raw_th)
        if not (math.isfinite(tw_f) and math.isfinite(th_f)):
            raise ValueError("non-finite")
        tw, th = int(tw_f), int(th_f)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"目标尺寸无效：{target_size}") from exc
    if tw <= 0 or th <= 0 or tw > MAX_REF_IMAGE_AXIS or th > MAX_REF_IMAGE_AXIS or (tw * th) > MAX_REF_IMAGE_PIXELS:
        raise ValueError(f"目标尺寸无效：{target_size}")
    im = _load_video_ref_rgb(Path(image_path))
    padded = ImageOps.pad(im, (tw, th), method=Image.Resampling.LANCZOS, color=(255, 255, 255))
    data = b""
    for q in (jpeg_quality, 82, 76, 70, 62, 54):
        buf = io.BytesIO()
        padded.save(buf, format="JPEG", quality=q, optimize=True)
        data = buf.getvalue()
        if max_bytes <= 0 or len(data) <= max_bytes:
            return data
    if max_bytes > 0 and len(data) > max_bytes:
        raise RuntimeError(f"参考图片压缩后仍超过 {_format_size_limit(max_bytes)} 上限。")
    return data


def _origin_key(url: str) -> tuple[str, str, int]:
    return cloud_http.normalized_origin_key(url)


_DNS_FAILED_REASONS = frozenset({"域名解析失败。", "域名未返回可用解析结果。"})
_CHATVID_NAME_RE = re.compile(r"^chatvid_[A-Za-z0-9._-]+\.mp4$")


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


def _open_exclusive_temp_file(target_dir: Path, prefix: str, suffix: str) -> tuple[Path, int]:
    """Create a new temp file exclusively with O_EXCL after verifying target_dir is not a link/junction/UNC."""
    dir_str = str(target_dir)
    if dir_str.startswith(("\\\\", "//")) or _is_link_or_junction(target_dir):
        raise RuntimeError("临时视频目录路径非法或为符号链接，已拒绝写入。")
    target_dir.mkdir(parents=True, exist_ok=True)
    if _is_link_or_junction(target_dir):
        raise RuntimeError("临时视频目录为符号链接或目录联接，已拒绝写入。")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    last_err: OSError | None = None
    for _ in range(16):
        tmp_p = target_dir / f"{prefix}{uuid.uuid4().hex[:8]}{suffix}"
        if _is_link_or_junction(tmp_p):
            continue
        try:
            fd = os.open(str(tmp_p), flags, 0o600)
            return tmp_p, fd
        except FileExistsError as exc:
            last_err = exc
            continue
    raise RuntimeError(f"无法安全创建临时视频文件：{last_err or '文件名冲突'}")


def _resolve_video_ips(
    url: str,
    *,
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
) -> list[str]:
    """Resolve safe IPs via `cloud_http.resolve_request_targets` (blocks SSRF before proxy routing, VID-01)."""
    ok, _reason = cloud_http.validate_target_url(
        url,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
    )
    if not ok:
        return []
    if _resolve_safe_public_ips is not _ORIG_RESOLVE_SAFE_PUBLIC_IPS:
        return list(_resolve_safe_public_ips(url, allow_loopback=allow_loopback) or [])
    _use_proxy, ips, _block_reason = cloud_http.resolve_request_targets(
        url,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
    )
    return list(ips) if ips else []


_ORIG_RESOLVE_VIDEO_IPS = _resolve_video_ips


def _resolve_video_targets(
    url: str,
    *,
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
) -> tuple[list[str], str]:
    """Resolve safe IPs while preserving `block_reason` so transient DNS blips are not masked as SSRF."""
    if _resolve_video_ips is not _ORIG_RESOLVE_VIDEO_IPS:
        return list(_resolve_video_ips(url, allow_loopback=allow_loopback, allow_private_lan=allow_private_lan) or []), ""
    ok, reason = cloud_http.validate_target_url(
        url,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
    )
    if not ok:
        return [], str(reason or "视频接口地址未通过安全校验（已拦截非法或内网地址）。")
    if _resolve_safe_public_ips is not _ORIG_RESOLVE_SAFE_PUBLIC_IPS:
        return list(_resolve_safe_public_ips(url, allow_loopback=allow_loopback) or []), ""
    _use_proxy, ips, block_reason = cloud_http.resolve_request_targets(
        url,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
    )
    return (list(ips) if ips else []), str(block_reason or "")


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
    idle_timeout: float = _DOWNLOAD_IDLE_TIMEOUT_SEC,
    wall_timeout: float | None = _DOWNLOAD_WALL_TIMEOUT_SEC,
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
        ip_resolver=lambda u, allow_loopback=False, allow_private_lan=allow_private_lan: _resolve_video_ips(
            u,
            allow_loopback=allow_loopback,
            allow_private_lan=allow_private_lan,
        ),
        loopback_checker=_is_loopback_host,
        idle_timeout=idle_timeout,
        wall_timeout=wall_timeout,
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


def _header_ci(hdrs: dict[str, str], name: str) -> str:
    """Case-insensitive HTTP header lookup over flattened response header dicts."""
    target = name.lower()
    for k, v in hdrs.items():
        if str(k).lower() == target:
            return str(v)
    return ""


def _parse_json_safe(resp: requests.Response) -> dict[str, Any]:
    raw_hdrs = getattr(resp, "headers", None)
    has_real_headers = isinstance(raw_hdrs, (dict, requests.structures.CaseInsensitiveDict))
    hdrs = _safe_resp_headers(resp)
    ctype = _header_ci(hdrs, "content-type")
    if has_real_headers:
        try:
            dec = cloud_http.decode_response_content(resp, wall_timeout=120.0)
        except (TimeoutError, InterruptedError, RuntimeError):
            raise
        except Exception:
            return {"raw_text": ""}
        if dec:
            try:
                data = json.loads(cloud_http.decode_bytes_with_charset(dec, ctype))
                return data if isinstance(data, dict) else {"data": data}
            except Exception:
                return {"raw_text": cloud_http.decode_bytes_with_charset(dec, ctype)[:600]}
        has_wire_source = (
            isinstance(resp, requests.Response)
            or isinstance(getattr(resp, "_content", None), (bytes, bytearray))
            or isinstance(getattr(resp, "content", None), (bytes, bytearray))
            or isinstance(getattr(resp, "raw", None), io.IOBase)
            or bool(_header_ci(hdrs, "content-encoding"))
        )
        if has_wire_source or not isinstance(getattr(resp, "text", None), str):
            return {}
        try:
            data = resp.json()
            return data if isinstance(data, dict) else {"data": data}
        except Exception:
            return {"raw_text": (getattr(resp, "text", "") or "")[:600]}
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {"data": data}
    except Exception:
        return {"raw_text": (getattr(resp, "text", "") or "")[:600]}


_OPENAI_VIDEOS_NON_FALLBACK_CATS: tuple[str, ...] = (
    "safety",
    "billing",
    "auth",
    "region",
    "permission",
    "deprecated",
    "rate_limit",
    "network",
    "timeout",
)


def _pick_valid_id(*values: Any) -> str:
    """Return the first non-empty string or non-bool integer ID, rejecting booleans/dicts/lists."""
    for v in values:
        if isinstance(v, (str, int)) and not isinstance(v, bool):
            s = str(v).strip()
            if s:
                return s
    return ""


def _should_retry_openai_videos_json(code: int, payload: Any, raw_hdrs: dict[str, Any] | None) -> bool:
    if code not in (400, 415, 422):
        return False
    err_msg = _extract_error_message(payload, code) if isinstance(payload, dict) else f"HTTP {code}"
    embedded = cloud_http.detect_embedded_error(
        code,
        dict(raw_hdrs or {}),
        err_msg,
        payload,
        dialect="openai_videos",
    )
    err_cat = str((embedded or {}).get("category") or "").lower()
    if err_cat in _OPENAI_VIDEOS_NON_FALLBACK_CATS:
        return False
    if code == 415:
        return True
    err_low = err_msg.lower()
    return any(
        tok in err_low
        for tok in ("multipart", "content-type", "boundary", "unsupported media", "expected json", "invalid json", "form-data")
    )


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
    if (res_up, ratio_clean) in _OPENAI_RATIO_SIZE_MAP:
        mapped = _OPENAI_RATIO_SIZE_MAP[(res_up, ratio_clean)]
    elif ratio_clean in ("9:16", "3:4", "2:3"):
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


def _infer_concrete_ratio(
    image_path: Path | None,
    requested_ratio: str,
    *,
    allowed_ratios: Iterable[str] | None = None,
) -> str:
    clean = (requested_ratio or "").strip()
    if clean and clean.lower() != "adaptive":
        return clean
    all_candidates = (
        ("21:9", 21 / 9),
        ("16:9", 16 / 9),
        ("3:2", 3 / 2),
        ("4:3", 4 / 3),
        ("1:1", 1.0),
        ("3:4", 3 / 4),
        ("2:3", 2 / 3),
        ("9:16", 9 / 16),
    )
    candidates = all_candidates
    if allowed_ratios:
        allowed_set = {
            str(r).strip()
            for r in allowed_ratios
            if str(r).strip() and str(r).strip().lower() != "adaptive"
        }
        filtered = tuple(item for item in all_candidates if item[0] in allowed_set)
        if filtered:
            candidates = filtered
    if image_path is not None and Path(image_path).is_file():
        try:
            with Image.open(image_path) as raw_im:
                # Inspect header dimensions & EXIF orientation tag without decoding full pixel buffers (CS-EDGE-03)
                w, h = raw_im.size
                orient = 1
                try:
                    raw_orient = raw_im.getexif().get(0x0112, 1)
                    if isinstance(raw_orient, int) and not isinstance(raw_orient, bool) and 1 <= raw_orient <= 8:
                        orient = raw_orient
                except Exception:
                    orient = 1
                if orient in (5, 6, 7, 8):
                    w, h = h, w
            if w > 0 and h > 0:
                aspect = w / float(h)
                return min(candidates, key=lambda item: abs(math.log(aspect / item[1])))[0]
        except (OSError, Image.DecompressionBombError, ValueError, SyntaxError, struct.error, TypeError):
            pass
    if any(r == "1:1" for r, _ in candidates):
        return "1:1"
    return candidates[0][0]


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
        self._raw_api_base = str(self.settings.get("video_api_base") or "")
        self._raw_backup_base = str(self.settings.get("video_backup_base") or "")
        raw_base = self._raw_api_base.strip()
        self.exact_url = bool(self.settings.get("video_exact_url"))
        if raw_base.endswith("#"):
            self.exact_url = True
            raw_base = raw_base[:-1]
        self.api_base, self.exact_url = self._normalize_base_url(raw_base, exact_url=self.exact_url)
        self._primary_base = self.api_base

        raw_backup = self._raw_backup_base.strip()
        self.backup_exact_url = bool(self.settings.get("video_backup_exact_url"))
        if raw_backup.endswith("#"):
            self.backup_exact_url = True
            raw_backup = raw_backup[:-1]
        self.backup_base, self.backup_exact_url = self._normalize_base_url(
            raw_backup,
            exact_url=self.backup_exact_url,
        )

        self.api_key = str(self.settings.get("video_api_key") or "").strip()
        self.backup_api_key = str(self.settings.get("video_backup_api_key") or "").strip()
        self.default_model = str(self.settings.get("video_model") or "").strip()
        self.allow_private_lan = bool(self.settings.get("allow_private_cloud_relay"))
        self._active_key_override: str = ""
        self._active_key_index: int = 0
        self._preferred_key_index: int | None = None
        self._active_base_override: str = ""
        self._using_backup: bool = False
        self._state_lock = threading.Lock()
        self._private_inline_tmp_dir: Path | None = None
        self._task_meta_store: dict[str, dict[str, Any]] = {}
        self.auth_mode = str(self.settings.get("video_auth_mode") or "auto").strip().lower()
        self.key_pool_mode = str(self.settings.get("video_key_pool_mode") or "client_rotate").strip().lower()
        self.dialect = str(self.settings.get("video_dialect") or "auto").strip().lower()
        for secret_val in (self.api_key, self.backup_api_key):
            if secret_val:
                register_secret(secret_val)
                for kpart in cloud_http.split_key_pool(secret_val, self.key_pool_mode):
                    if len(kpart) >= 4:
                        register_secret(kpart)
        url_query_secrets, _ = cloud_http.extract_url_query_secrets(
            self._raw_api_base,
            self._raw_backup_base,
            self.api_base,
            self.backup_base,
        )
        for q_sec in url_query_secrets:
            if len(q_sec) >= 4:
                register_secret(q_sec)

    def _normalize_base_url(self, raw_base: str, *, exact_url: bool = False) -> tuple[str, bool]:
        if not raw_base:
            return "", bool(exact_url)
        if self.provider_id == "openai_video":
            norm_base, is_exact = cloud_http.normalize_cloud_url(
                raw_base,
                exact_url=exact_url,
                strip_admin_suffix=True,
            )
            return norm_base.rstrip("/"), is_exact
        return raw_base.rstrip("/"), bool(exact_url)

    def _get_inline_video_dir(self) -> Path:
        if self.tmp_dir is not None:
            target = Path(self.tmp_dir)
            if str(target).startswith(("\\\\", "//")) or _is_link_or_junction(target):
                raise RuntimeError("临时视频目录路径非法或为符号链接，已拒绝使用。")
            target.mkdir(parents=True, exist_ok=True)
            if _is_link_or_junction(target):
                raise RuntimeError("临时视频目录为符号链接或目录联接，已拒绝使用。")
            return target
        lock = getattr(self, "_state_lock", None)
        with (lock if lock is not None else contextlib.nullcontext()):
            if self._private_inline_tmp_dir is None or not self._private_inline_tmp_dir.is_dir():
                self._private_inline_tmp_dir = Path(tempfile.mkdtemp(prefix="naiwa_chatvid_"))
            return self._private_inline_tmp_dir

    def _cleanup_private_inline_tmp_dir(self) -> None:
        lock = getattr(self, "_state_lock", None)
        with (lock if lock is not None else contextlib.nullcontext()):
            priv_dir = getattr(self, "_private_inline_tmp_dir", None)
            if priv_dir is None:
                return
            if any(
                isinstance(v, dict) and bool(v.get("immediate_file_path"))
                for v in self._task_meta_store.values()
            ):
                return
            try:
                priv_dir.rmdir()
            except OSError:
                if priv_dir.exists():
                    return
            self._private_inline_tmp_dir = None

    def _safe_inline_video_path(self, raw_path: Any) -> Path | None:
        """Validate that an internal `immediate_file_path` is a non-link direct `chatvid_*.mp4` child of tmp_dir."""
        raw_str = str(raw_path or "").strip()
        if not raw_str or raw_str.startswith(("\\\\", "//")):
            return None
        base_raw = Path(self.tmp_dir) if self.tmp_dir is not None else self._private_inline_tmp_dir
        if base_raw is None or str(base_raw).startswith(("\\\\", "//")) or _is_link_or_junction(base_raw):
            return None
        try:
            base_resolved = base_raw.resolve()
        except OSError:
            return None
        cand = Path(raw_str)
        name = cand.name
        if not name or not _CHATVID_NAME_RE.fullmatch(name) or ".." in name:
            return None
        if _is_link_or_junction(cand) or _is_link_or_junction(cand.parent):
            return None
        try:
            cand_resolved = cand.resolve()
        except OSError:
            return None
        if cand_resolved.parent != base_resolved or cand_resolved.name != name:
            return None
        direct_child = base_resolved / name
        if _is_link_or_junction(direct_child):
            return None
        return direct_child

    def _build_route_descriptor(self, task_id: str) -> VideoRouteDescriptor:
        raw_meta = dict(self._task_meta_store.get(task_id) or {})
        raw_meta.pop("immediate_file_path", None)
        raw_meta.setdefault("provider", self.provider_id)
        raw_meta.setdefault("api_base", self.api_base)
        raw_meta.setdefault("exact_url", self.exact_url)
        raw_meta.setdefault("auth_mode", self.auth_mode)
        raw_meta.setdefault("dialect", self.dialect)
        raw_meta.setdefault("key_index", self._active_key_index)
        is_backup = bool(
            self._using_backup
            or raw_meta.get("using_backup")
            or raw_meta.get("used_backup")
            or (self.backup_base and self.api_base == self.backup_base and self.api_base != self._primary_base)
        )
        raw_meta["used_backup"] = is_backup
        return VideoRouteDescriptor.from_dict(
            raw_meta,
            default_provider=self.provider_id,
            default_base=self.api_base,
        )

    def export_task_meta(self, task_id: str) -> dict[str, Any]:
        """Export persisted immutable routing metadata for crash/restart recovery (VID-04 / CS-VID-12)."""
        meta = dict(self._task_meta_store.get(task_id) or {})
        meta.pop("immediate_file_path", None)
        desc = self._build_route_descriptor(task_id)
        desc_dict = desc.to_dict()
        desc_dict.pop("immediate_file_path", None)
        for k, v in desc_dict.items():
            meta.setdefault(k, v)
        meta["api_base"] = desc.api_base
        meta["exact_url"] = desc.exact_url
        meta["auth_mode"] = desc.auth_mode
        meta["dialect"] = desc.dialect
        meta["key_index"] = desc.key_index
        meta["resumable"] = desc.resumable
        meta["used_backup"] = bool(desc.used_backup)
        meta["using_backup"] = bool(desc.used_backup)
        meta["max_submit_attempts"] = 1
        meta["route_descriptor"] = desc_dict
        return meta

    def _keys_for_active_base(self) -> str:
        if self._using_backup:
            if self.backup_api_key:
                return self.backup_api_key
            if (
                self._primary_base
                and self.backup_base
                and self._primary_base != self.backup_base
                and self.api_base
                and same_credential_domain(self._primary_base, self.api_base)
            ):
                return self.api_key
            return ""
        if self.backup_base and self.api_base == self.backup_base and self.api_base != self._primary_base:
            if self.backup_api_key:
                return self.backup_api_key
            if self._primary_base and self.api_base and same_credential_domain(self._primary_base, self.api_base):
                return self.api_key
            return ""
        if not self._primary_base or self.api_base == self._primary_base:
            return self.api_key
        if self.auth_mode == "none":
            return ""
        if self.api_base and same_credential_domain(self._primary_base, self.api_base):
            return self.api_key
        if self.backup_base and self.backup_api_key and self.api_base and same_credential_domain(self.backup_base, self.api_base):
            return self.backup_api_key
        return ""

    def import_task_meta(self, task_id: str, meta: dict[str, Any]) -> None:
        if not isinstance(meta, dict):
            return
        merged = dict(meta)
        merged.pop("immediate_file_path", None)
        nested = merged.get("route_descriptor")
        if isinstance(nested, dict):
            nested_clean = dict(nested)
            nested_clean.pop("immediate_file_path", None)
            merged["route_descriptor"] = nested_clean
            for k, v in nested_clean.items():
                merged.setdefault(k, v)
        merged.pop("immediate_file_path", None)
        self._task_meta_store[task_id] = merged
        raw_base = str(merged.get("api_base") or "").strip()
        base_or_backup_changed = False
        if raw_base:
            norm_base, norm_exact = self._normalize_base_url(
                raw_base,
                exact_url=bool(merged["exact_url"]) if "exact_url" in merged else self.exact_url,
            )
            self.api_base = norm_base
            if "exact_url" in merged:
                self.exact_url = bool(merged["exact_url"]) or norm_exact
            base_or_backup_changed = True
        elif "exact_url" in merged:
            self.exact_url = bool(merged["exact_url"])
        if "using_backup" in merged or "used_backup" in merged:
            self._using_backup = bool(merged.get("using_backup") or merged.get("used_backup"))
            base_or_backup_changed = True
        elif self.backup_base and self.api_base == self.backup_base and self.api_base != self._primary_base:
            self._using_backup = True
            base_or_backup_changed = True
        elif raw_base:
            self._using_backup = False
        if base_or_backup_changed:
            self._active_key_override = ""
            self._preferred_key_index = None
        raw_auth = str(merged.get("auth_mode") or "").strip().lower()
        if raw_auth:
            self.auth_mode = raw_auth
        raw_dialect = str(merged.get("dialect") or "").strip().lower()
        if raw_dialect:
            self.dialect = raw_dialect
        if "key_index" in merged and not isinstance(merged.get("key_index"), bool):
            try:
                kidx = int(merged["key_index"])
                keys = cloud_http.split_key_pool(self._keys_for_active_base(), self.key_pool_mode)
                if 0 <= kidx < len(keys):
                    self._preferred_key_index = kidx
                    self._active_key_index = kidx
                    self._active_key_override = keys[kidx]
            except (TypeError, ValueError):
                pass

    def _active_api_key(self) -> str:
        if self._active_key_override:
            return self._active_key_override
        key_src = self._keys_for_active_base()
        keys = cloud_http.split_key_pool(key_src, self.key_pool_mode)
        if keys:
            if self._preferred_key_index is not None and 0 <= self._preferred_key_index < len(keys):
                return keys[self._preferred_key_index]
            return keys[0]
        return key_src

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

    @staticmethod
    def _has_illegal_control_chars(value: str) -> bool:
        return any(
            ch in ("\r", "\n", "\t", "\x00") or unicodedata.category(ch)[0] == "C"
            for ch in (value or "")
        )

    def _validate_single_base(self, base_url: str, *, label: str = "视频接口地址") -> None:
        if self._has_illegal_control_chars(base_url):
            raise RuntimeError(f"{label}包含非法控制字符。")
        try:
            parsed = urllib.parse.urlparse(base_url)
            port = parsed.port
        except ValueError as exc:
            raise RuntimeError(f"{label}格式或端口无效。") from exc
        if port == 0:
            raise RuntimeError(f"{label}不允许使用端口 0。")
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise RuntimeError(f"{label}格式无效，请以 http:// 或 https:// 开头。")
        if parsed.username is not None or parsed.password is not None:
            raise RuntimeError(f"{label}不允许包含内嵌账号密码。")
        if parsed.fragment:
            raise RuntimeError(f"{label}请勿包含锚点。")
        if parsed.query:
            if self.provider_id == "openai_video":
                qkeys = {k.lower() for k, _ in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)}
                if not qkeys.issubset(_SAFE_RELAY_QUERY_KEYS):
                    raise RuntimeError(f"{label}包含不支持的查询参数，仅支持 api-version 或 key。")
            else:
                raise RuntimeError(f"{label}请勿包含查询参数或锚点。")
        if parsed.scheme == "http" and not _is_loopback_host(base_url):
            if not (self.allow_private_lan and _is_private_lan_hostname(base_url)):
                raise RuntimeError(f"远程{label}必须使用 https://（仅本机回环地址或已开启内网中继时的局域网地址允许 http://）。")
        ok, reason = cloud_http.validate_target_url(
            base_url,
            allow_loopback=_is_loopback_host(base_url),
            allow_private_lan=self.allow_private_lan,
        )
        if not ok:
            raise RuntimeError(reason or f"{label}未通过安全校验。")

    def _validate_base_and_key(self) -> None:
        if self._has_illegal_control_chars(self._raw_api_base or ""):
            raise RuntimeError("视频接口地址包含非法控制字符，已拦截。")
        if self._has_illegal_control_chars(self._raw_backup_base or ""):
            raise RuntimeError("备用视频接口地址包含非法控制字符，已拦截。")
        if not self.api_base or (not self.api_key and not cloud_http.is_video_key_optional(self.auth_mode, self.api_base)):
            raise RuntimeError("尚未填写视频接口地址或访问密钥，请先在「设置 → 视频接口」中配置。")
        self._validate_single_base(self.api_base, label="视频接口地址")
        if self.backup_base:
            self._validate_single_base(self.backup_base, label="备用视频接口地址")

    def _auth_headers_and_params(
        self,
        model: str = "",
        *,
        default_mode: str = "bearer",
    ) -> tuple[dict[str, str], dict[str, str]]:
        mode = self.auth_mode if self.auth_mode not in ("", "auto") else default_mode
        eff_key = "" if mode == "none" else self._active_api_key()
        hdrs, params = cloud_http.build_auth_headers_and_params(
            eff_key,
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
        safe_ips, block_reason = _resolve_video_targets(
            url,
            allow_loopback=allow_loopback,
            allow_private_lan=self.allow_private_lan,
        )
        if not safe_ips:
            if block_reason in _DNS_FAILED_REASONS:
                raise CloudAPIError(
                    normalize_video_error(f"{self.provider_id} {block_reason}", self.provider_id, api_key=self._active_api_key()),
                    category="network",
                    status_code=0,
                    retryable=True,
                )
            raise RuntimeError("视频接口地址未通过安全校验（已拦截非法或内网地址）。")
        merged_headers = dict(headers) if headers else {}
        merged_headers.setdefault("User-Agent", cloud_http.DEFAULT_USER_AGENT)
        req_kwargs = dict(kwargs)
        if cancel_event is not None:
            req_kwargs["cancel_event"] = cancel_event
        return _safe_http_request(
            method,
            url,
            pinned_ip=safe_ips[0],
            headers=merged_headers,
            timeout=timeout,
            allow_loopback=allow_loopback,
            allow_private_lan=self.allow_private_lan,
            **req_kwargs,
        )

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
            loc = _header_ci(raw_hdrs, "location")
            hint = f"（目标：{redact_text(loc)[:80]}）" if loc else ""
            raise CloudAPIError(
                f"{self.provider_id} 接口发生重定向（HTTP {status_code}）{hint}，请直接使用最终接口地址。",
                category="network",
                status_code=status_code,
                trace_ids=traces,
            )
        if status_code >= 400:
            err_msg = _extract_error_message(payload, status_code)
            raw_code = ""
            if isinstance(payload.get("error"), dict):
                raw_code = str(payload["error"].get("code") or payload["error"].get("type") or "")
            raw_code = raw_code or str(payload.get("code") or "")
            cat, ret = cloud_http._classify_error_category(status_code, err_msg, raw_code=raw_code)
            raise CloudAPIError(
                normalize_video_error(err_msg, self.provider_id, status_code, self._active_api_key()),
                category=cat,
                status_code=status_code,
                trace_ids=traces,
                retryable=ret,
            )
        if 200 <= status_code < 300 and status_code != 204:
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

    def _request_json_impl(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
        allow_error_status: bool = False,
        cancel_event: threading.Event | None = None,
        **kwargs: Any,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        is_write = method.upper() not in ("GET", "HEAD")
        try:
            resp = self._request_raw(method, url, headers=headers, timeout=timeout, cancel_event=cancel_event, **kwargs)
        except requests.exceptions.ReadTimeout as exc:
            if is_write:
                # Never auto-retry write/POST ReadTimeout to prevent double billing (VID-06)
                raise CloudAPIError(
                    f"等待 {self.provider_id} 响应超时，结果未知（任务可能已提交并计费），为避免重复扣费未自动重发，请先核对平台记录。",
                    category="timeout",
                    retryable=False,
                    billed_or_submitted=True,
                ) from exc
            raise CloudAPIError(
                normalize_video_error(exc, self.provider_id, api_key=self._active_api_key()),
                category="timeout",
                retryable=True,
            ) from exc
        except requests.exceptions.ConnectTimeout as exc:
            raise CloudAPIError(
                normalize_video_error(exc, self.provider_id, api_key=self._active_api_key()),
                category="network",
                retryable=True,
            ) from exc
        except _RETRYABLE_NETWORK_EXCEPTIONS as exc:
            pre_conn = _is_pre_connect_network_error(exc)
            if is_write and not pre_conn:
                raise CloudAPIError(
                    f"向 {self.provider_id} 提交后连接中断，结果未知（任务可能已提交并计费），为避免重复扣费未自动重发，请先核对平台记录。",
                    category="network",
                    retryable=False,
                    billed_or_submitted=True,
                ) from exc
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
        return resp.status_code, payload, _safe_resp_headers(resp)

    def _request_json_with_headers(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
        allow_error_status: bool = False,
        cancel_event: threading.Event | None = None,
        **kwargs: Any,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        # Preserve compatibility with unit tests patching `_request_json` directly.
        if getattr(self._request_json, "__func__", None) is not BaseCloudVideoAdapter._request_json:
            code, payload = self._request_json(
                method,
                url,
                headers=headers,
                timeout=timeout,
                allow_error_status=allow_error_status,
                cancel_event=cancel_event,
                **kwargs,
            )
            return code, payload, {}
        return self._request_json_impl(
            method,
            url,
            headers=headers,
            timeout=timeout,
            allow_error_status=allow_error_status,
            cancel_event=cancel_event,
            **kwargs,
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
        code, payload, _ = self._request_json_impl(
            method,
            url,
            headers=headers,
            timeout=timeout,
            allow_error_status=allow_error_status,
            cancel_event=cancel_event,
            **kwargs,
        )
        return code, payload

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
            except CloudAPIError as exc:
                if exc.category == "network" and exc.retryable:
                    if attempt >= max_retries:
                        if raise_transient_on_exhaust:
                            raise _TransientPollError(
                                str(exc),
                                category=exc.category,
                                status_code=exc.status_code,
                                trace_ids=dict(exc.trace_ids),
                                retryable=True,
                            ) from exc
                        raise
                    delay = _RETRY_BACKOFF_SCHEDULE[min(attempt, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                    if deadline is not None:
                        remaining = deadline - time.time()
                        if remaining <= 0:
                            err_cls = _TransientPollError if raise_transient_on_exhaust else CloudAPIError
                            raise err_cls(
                                str(exc),
                                category="timeout",
                                status_code=exc.status_code,
                                trace_ids=dict(exc.trace_ids),
                                retryable=True,
                            ) from exc
                        delay = min(delay, remaining)
                    self._sleep_interruptible(delay, cancel_event)
                    continue
                raise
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
            is_billing_429 = False
            if not allow_error_status and status_code == 429:
                err_msg_429 = _extract_error_message(payload, status_code)
                raw_code_429 = ""
                if isinstance(payload.get("error"), dict):
                    raw_code_429 = str(payload["error"].get("code") or payload["error"].get("type") or "")
                raw_code_429 = raw_code_429 or str(payload.get("code") or "")
                cat_429, _ret_429 = cloud_http._classify_error_category(429, err_msg_429, raw_code=raw_code_429)
                is_billing_429 = cat_429 == "billing"
            if not allow_error_status and not is_billing_429 and status_code in _RETRYABLE_HTTP_STATUSES and attempt < max_retries:
                retry_after = (
                    cloud_http.parse_retry_after(_header_ci(raw_hdrs, "retry-after") or None)
                    if status_code in (429, 503)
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
                        err_msg = _extract_error_message(payload, status_code)
                        raise CloudAPIError(
                            normalize_video_error(err_msg, self.provider_id, status_code, self._active_api_key()),
                            category="timeout",
                            status_code=status_code,
                            trace_ids=cloud_http.extract_trace_ids(raw_hdrs, payload),
                        )
                    delay = min(delay, remaining)
                self._sleep_interruptible(delay, cancel_event)
                continue
            if not allow_error_status and not is_billing_429 and status_code in _RETRYABLE_HTTP_STATUSES and raise_transient_on_exhaust:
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
        if isinstance(req.duration_sec, bool) or req.duration_sec is None:
            raise ValueError("视频时长必须是大于或等于 1 的整数秒。")
        try:
            dur_f = float(req.duration_sec)
            if not math.isfinite(dur_f) or not dur_f.is_integer():
                raise ValueError("non-integer")
            dur_int = int(dur_f)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("视频时长必须是大于或等于 1 的整数秒。") from exc
        if dur_int < 1:
            raise ValueError("视频时长必须大于或等于 1 秒。")
        if mode in ("i2v", "fl2v") and (
            req.first_frame is None
            or not isinstance(req.first_frame, (str, os.PathLike))
            or not str(req.first_frame).strip()
        ):
            raise ValueError("图生视频或首尾帧模式必须提供首帧图片。")
        if mode == "fl2v" and (
            req.last_frame is None
            or not isinstance(req.last_frame, (str, os.PathLike))
            or not str(req.last_frame).strip()
        ):
            raise ValueError("首尾帧模式必须同时提供尾帧图片。")
        if mode == "r2v":
            if (
                isinstance(req.ref_images, (str, bytes, bytearray, os.PathLike))
                or not isinstance(req.ref_images, Sequence)
            ):
                raise ValueError("多图参考列表格式无效，必须为图片路径列表。")
            if not req.ref_images:
                raise ValueError("多图参考模式至少需要提供 1 张参考图片。")
            if any(p is None or not isinstance(p, (str, os.PathLike)) or not str(p).strip() for p in req.ref_images):
                raise ValueError("多图参考列表包含空的或无效的图片路径。")
        if not model:
            raise ValueError("未指定视频模型名称。")
        spec = find_video_model_spec(self.catalog, self.provider_id, model)
        if spec:
            allowed_modes = [str(m).strip().lower() for m in (spec.get("modes") or ()) if str(m).strip()]
            if allowed_modes and mode not in allowed_modes:
                raise ValueError(f"模型 {model} 不支持「{mode}」模式，仅支持：{', '.join(allowed_modes)}")
            allowed_res = [str(r).strip().upper() for r in (spec.get("resolutions") or ()) if str(r).strip()]
            req_res_up = str(req.resolution or "").strip().upper()
            uses_wxh = any("X" in r for r in allowed_res)
            if allowed_res and req_res_up and req_res_up not in allowed_res:
                wxh_ok = False
                if uses_wxh and req_res_up in _RES_TO_OPENAI_SIZE:
                    eff_ratio = req.ratio
                    if not req.ratio or req.ratio.strip().lower() == "adaptive":
                        ref_for_ratio = (req.first_frame if mode in ("i2v", "fl2v") else None) or (
                            req.ref_images[0] if mode == "r2v" and req.ref_images else None
                        )
                        if ref_for_ratio is not None:
                            eff_ratio = _infer_concrete_ratio(ref_for_ratio, req.ratio)
                    mapped_wxh = _parse_openai_size(req_res_up, eff_ratio)[0].upper()
                    wxh_ok = mapped_wxh in allowed_res
                if not wxh_ok:
                    raise ValueError(f"模型 {model} 不支持 {req.resolution} 分辨率，仅支持：{', '.join(allowed_res)}")
            if spec.get("max_ref_images") is not None and mode == "r2v":
                max_refs = int(spec["max_ref_images"])
                if len(req.ref_images) > max_refs:
                    raise ValueError(f"模型 {model} 多图参考最多支持 {max_refs} 张图片，当前传入 {len(req.ref_images)} 张。")
            # Enforce model duration constraints inside adapter layer as well (VID-18)
            dur = dur_int
            allowed_durs = spec.get("allowed_durations")
            if isinstance(allowed_durs, list) and allowed_durs:
                valid_durs = [int(d) for d in allowed_durs if not isinstance(d, bool)]
                if valid_durs and dur not in valid_durs:
                    raise ValueError(f"模型 {model} 仅支持 {valid_durs} 秒时长，当前传入 {dur} 秒。")
            min_dur = spec.get("min_duration")
            if min_dur is not None and dur < int(min_dur):
                raise ValueError(f"模型 {model} 最短支持 {int(min_dur)} 秒时长，当前传入 {dur} 秒。")
            max_dur = spec.get("max_duration")
            if max_dur is not None and dur > int(max_dur):
                raise ValueError(f"模型 {model} 最长仅支持 {int(max_dur)} 秒时长，当前传入 {dur} 秒。")
            max_dur_res = _get_max_duration_for_resolution(spec, req.resolution)
            if max_dur_res is not None and dur > max_dur_res:
                raise ValueError(f"模型 {model} 在 {req.resolution} 分辨率下最长仅支持 {max_dur_res} 秒。")
            allowed_ratios = [str(r).strip() for r in (spec.get("supported_ratios") or ()) if str(r).strip()]
            req_ratio_clean = str(req.ratio or "").strip()
            if allowed_ratios and req_ratio_clean and req_ratio_clean.lower() != "adaptive":
                if req_ratio_clean not in allowed_ratios:
                    raise ValueError(f"模型 {model} 不支持 {req_ratio_clean} 画幅比例，仅支持：{', '.join(allowed_ratios)}")

    def submit_task(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        raise NotImplementedError

    def _build_dialect_poll_url(self, suffix: str, *, append_tid: str = "") -> str:
        """Build polling/download URL preserving reverse-proxy subpath & query params when `exact_url=True` (VID-11)."""
        if not self.exact_url:
            return cloud_http.build_endpoint_url(self.api_base, suffix, exact_url=False)
        sp = urllib.parse.urlsplit(self.api_base)
        if append_tid:
            clean_path = sp.path.rstrip("/")
            if not clean_path.endswith(f"/{append_tid}"):
                clean_path = f"{clean_path}/{append_tid}"
            return urllib.parse.urlunsplit((sp.scheme, sp.netloc, clean_path, sp.query, ""))
        base_prefix_path = _strip_known_video_submit_suffix(sp.path)
        prefix_url = urllib.parse.urlunsplit((sp.scheme, sp.netloc, base_prefix_path, sp.query, ""))
        return cloud_http.build_endpoint_url(prefix_url, suffix, exact_url=False)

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
        # Always check cancel_event BEFORE shutdown_event so cancelled jobs never resurrect on restart (CS-EDGE-02)
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("已取消云端视频任务")
        if shutdown_event is not None and shutdown_event.is_set():
            raise _AppShutdownPause("服务正在关闭，已暂停本地轮询并保留恢复记录。")
        if cancel_event is None and shutdown_event is None:
            time.sleep(seconds)
            return
        remaining = max(0.0, seconds)
        step = 0.25 if shutdown_event is not None else remaining
        deadline = time.monotonic() + remaining
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("已取消云端视频任务")
            if shutdown_event is not None and shutdown_event.is_set():
                raise _AppShutdownPause("服务正在关闭，已暂停本地轮询并保留恢复记录。")
            left = deadline - time.monotonic()
            if left <= 0:
                return
            wait_s = min(step, left) if shutdown_event is not None else left
            if cancel_event is not None:
                if cancel_event.wait(timeout=wait_s):
                    raise InterruptedError("已取消云端视频任务")
            else:
                time.sleep(wait_s)

    def _try_cancel_remote(self, task_id: str, model: str) -> None:
        try:
            self.cancel_task(task_id, model)
        except Exception:
            pass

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
        req_duration_sec = int(float(req.duration_sec))
        t0 = time.time()
        # Check cancel before shutdown (CS-EDGE-02)
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("已取消云端视频任务")
        if shutdown_event and shutdown_event.is_set():
            raise _AppShutdownPause("服务正在关闭，未提交视频任务。")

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
                "duration_sec": req_duration_sec,
                "resolution": str(req.resolution),
            },
            extra_secrets=(self._active_api_key(), self.api_key, self.backup_api_key),
        )
        # Multi-base & key-pool failover ONLY during unbilled submit stage; lock winning (base, exact, key, index) once task_id returns
        base_entries: list[tuple[str, bool]] = [(self.api_base, self.exact_url)]
        if self.backup_base and self.backup_base != self.api_base:
            base_entries.append((self.backup_base, self.backup_exact_url))
        orig_base = self.api_base
        orig_exact = self.exact_url
        orig_key_override = self._active_key_override
        orig_key_index = self._active_key_index
        orig_using_backup = self._using_backup
        task_id = ""
        last_sub_exc: Exception | None = None
        locked = False
        locked_base = orig_base
        locked_exact = orig_exact
        locked_using_backup = orig_using_backup
        first_keys = cloud_http.split_key_pool(self.api_key, self.key_pool_mode) or [self.api_key]
        locked_key = orig_key_override or (first_keys[0] if first_keys else self.api_key)
        locked_key_idx = orig_key_index
        import inspect as _ins

        try:
            for b_idx, (cur_base, cur_exact) in enumerate(base_entries):
                cur_using_backup = (b_idx > 0) or orig_using_backup
                if b_idx == 0:
                    raw_key_for_base = self.api_key
                elif self.backup_api_key:
                    raw_key_for_base = self.backup_api_key
                elif same_credential_domain(orig_base, cur_base) or (self.auth_mode == "none" and not self.api_key):
                    raw_key_for_base = self.api_key
                else:
                    raise CloudAPIError(
                        "备用视频接口地址与主地址不属于同一域名且未配置备用密钥（video_backup_api_key），为防止主密钥泄露已拒绝切换，请填写备用密钥或使用同域备用站。",
                        category="config",
                        retryable=False,
                    ) from last_sub_exc
                keys = cloud_http.split_key_pool(raw_key_for_base, self.key_pool_mode) or [raw_key_for_base]
                self.api_base = cur_base
                self.exact_url = cur_exact
                self._using_backup = cur_using_backup
                for k_idx, cur_key in enumerate(keys):
                    if cancel_event and cancel_event.is_set():
                        raise InterruptedError("已取消云端视频任务")
                    if shutdown_event and shutdown_event.is_set():
                        raise _AppShutdownPause("服务正在关闭，已停止切换备用视频接口。")
                    self._active_key_override = cur_key
                    self._active_key_index = k_idx
                    try:
                        _sig = _ins.signature(self.submit_task)
                        if "cancel_event" in _sig.parameters or any(
                            p.kind == _ins.Parameter.VAR_KEYWORD for p in _sig.parameters.values()
                        ):
                            task_id = self.submit_task(req, model, cancel_event=cancel_event)
                        else:
                            task_id = self.submit_task(req, model)
                        locked = True
                        locked_base = cur_base
                        locked_exact = cur_exact
                        locked_using_backup = cur_using_backup
                        locked_key = cur_key
                        locked_key_idx = k_idx
                        last_sub_exc = None
                        break
                    except requests.exceptions.ReadTimeout as rt_exc:
                        # NEVER failover to backup_base or another key after POST ReadTimeout (VID-06)
                        raise CloudAPIError(
                            f"等待 {self.provider_id} 响应超时，结果未知（任务可能已提交并计费），为避免重复扣费未自动重发，请先核对平台记录。",
                            category="timeout",
                            retryable=False,
                            billed_or_submitted=True,
                        ) from rt_exc
                    except CloudAPIError as exc:
                        last_sub_exc = exc
                        if exc.billed_or_submitted or exc.category == "deprecated":
                            raise
                        status_code = int(exc.status_code or 0)
                        # 5xx / WAF-504 / 408 / timeout may already have been accepted & billed upstream;
                        # mark unknown and strictly forbid resending POST to avoid double charging.
                        if status_code >= 500 or status_code == 408 or exc.category == "timeout":
                            exc.billed_or_submitted = True
                            exc.retryable = False
                            raise
                        can_rotate_key = (
                            exc.category in ("auth", "billing", "rate_limit")
                            or (
                                status_code in (401, 402, 403, 429)
                                and exc.category not in ("region", "permission", "safety", "payload", "timeout")
                            )
                        )
                        if k_idx + 1 < len(keys) and can_rotate_key:
                            continue
                        can_switch_base = (
                            (
                                exc.category in ("auth", "billing", "rate_limit")
                                and status_code in (0, 200, 401, 402, 403, 404, 429)
                            )
                            or (exc.category == "network" and exc.retryable and status_code == 0)
                            or (
                                status_code in (401, 402, 403, 404, 429)
                                and exc.category not in ("safety", "payload", "timeout")
                            )
                        )
                        if b_idx + 1 < len(base_entries) and can_switch_base:
                            break
                        raise
                    except _RETRYABLE_NETWORK_EXCEPTIONS as net_exc:
                        last_sub_exc = net_exc
                        if not _is_pre_connect_network_error(net_exc):
                            raise CloudAPIError(
                                f"向 {self.provider_id} 提交后连接中断，结果未知（任务可能已提交并计费），为避免重复扣费未自动重发，请先核对平台记录。",
                                category="network",
                                retryable=False,
                                billed_or_submitted=True,
                            ) from net_exc
                        if b_idx + 1 < len(base_entries):
                            break
                        raise
                if last_sub_exc is None:
                    break
            if last_sub_exc is not None:
                raise last_sub_exc
            if not task_id:
                raise RuntimeError(normalize_video_error("平台未返回任务编号", self.provider_id, api_key=self._active_api_key()))
        finally:
            if locked and task_id:
                self.api_base = locked_base
                self.exact_url = locked_exact
                self._using_backup = locked_using_backup
                self._active_key_override = locked_key
                self._active_key_index = locked_key_idx
            else:
                # Always restore instance state on submit failure/cancel (CS-PROV-04)
                self.api_base = orig_base
                self.exact_url = orig_exact
                self._using_backup = orig_using_backup
                self._active_key_override = orig_key_override
                self._active_key_index = orig_key_index

        meta_entry = self._task_meta_store.get(task_id)
        if meta_entry is None:
            meta_entry = {}
            self._task_meta_store[task_id] = meta_entry
        meta_entry["provider"] = self.provider_id
        meta_entry["api_base"] = locked_base
        meta_entry["exact_url"] = locked_exact
        meta_entry["key_index"] = locked_key_idx
        meta_entry["using_backup"] = bool(locked_using_backup)
        meta_entry["used_backup"] = bool(locked_using_backup)
        meta_entry.setdefault("auth_mode", self.auth_mode)
        meta_entry.setdefault("dialect", self.dialect)
        meta_entry.setdefault("resumable", True)
        meta_entry["max_submit_attempts"] = 1

        try:
            if on_task_submitted is not None:
                on_task_submitted(task_id)
            cloud_http.append_cloud_audit_record(
                self.data_dir,
                {
                    "kind": "video_submit",
                    "phase": "submitted",
                    "provider": self.provider_id,
                    "model": model,
                    "mode": req.mode,
                    "duration_sec": req_duration_sec,
                    "resolution": str(req.resolution),
                    "task_id": task_id,
                    "key_index": locked_key_idx,
                },
                extra_secrets=(self._active_api_key(), self.api_key, self.backup_api_key),
            )
        except Exception:
            path_str = str(meta_entry.pop("immediate_file_path", "") or "")
            safe_imm = self._safe_inline_video_path(path_str)
            if safe_imm is not None:
                try:
                    safe_imm.unlink(missing_ok=True)
                except OSError:
                    pass
            self._cleanup_private_inline_tmp_dir()
            raise
        return self.resume_from_task_id(
            task_id,
            model,
            output_mp4_path,
            duration_sec=req_duration_sec,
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
        base_max_interval = max(interval, float(self.poll_interval_max))
        # Adaptive long-task backoff: 3-6s in first 60s, up to 10s thereafter (CS-VID-08)
        long_max_interval = max(base_max_interval, _POLL_LONG_BACKOFF_MAX_SEC) if base_max_interval >= 3.0 else base_max_interval
        consecutive_poll_errors = 0
        consecutive_unknown_statuses = 0
        final_poll: VideoPollResult | None = None

        # Force at least one live poll_task() on crash/restart recovery even if original deadline elapsed
        first_recovery_poll = bool(allow_one_overdue_poll and time.time() > deadline)
        poll_stop_ev = (
            _CombinedStopEvent(cancel_event, shutdown_event)
            if shutdown_event is not None
            else cancel_event
        )
        import inspect as _ins

        def _cleanup_inline_file() -> None:
            meta_ref = self._task_meta_store.get(task_id)
            if isinstance(meta_ref, dict):
                path_str = str(meta_ref.pop("immediate_file_path", "") or "")
                safe_imm = self._safe_inline_video_path(path_str)
                if safe_imm is not None:
                    try:
                        safe_imm.unlink(missing_ok=True)
                    except OSError:
                        pass
            self._cleanup_private_inline_tmp_dir()

        def _move_inline_file_to_output(*, strict: bool) -> Path | None:
            meta_ref = self._task_meta_store.get(task_id)
            if not isinstance(meta_ref, dict):
                return None
            imm_raw = str(meta_ref.get("immediate_file_path") or "")
            if not imm_raw:
                return None
            imm_path = self._safe_inline_video_path(imm_raw)
            if imm_path is None:
                meta_ref.pop("immediate_file_path", None)
                if strict:
                    raise CloudAPIError(
                        "检测到非法内联视频临时路径，已拒绝处理。",
                        category="relay",
                        trace_ids={"body_task_id": task_id},
                    )
                return None
            if not imm_path.is_file():
                meta_ref.pop("immediate_file_path", None)
                return None
            try:
                with imm_path.open("rb") as fh:
                    head = fh.read(128)
            except OSError as exc:
                meta_ref.pop("immediate_file_path", None)
                if strict:
                    raise CloudAPIError(
                        f"无法读取本地缓存视频文件：{exc}",
                        category="relay",
                        trace_ids={"body_task_id": task_id},
                    ) from exc
                return None
            if cloud_parsers.sniff_magic_bytes(head) not in ("mp4", "webm", "mkv"):
                meta_ref.pop("immediate_file_path", None)
                try:
                    imm_path.unlink(missing_ok=True)
                except OSError:
                    pass
                if strict:
                    raise CloudAPIError(
                        "对话视频接口返回的本地缓存文件不是有效视频格式。",
                        category="relay",
                        trace_ids={"body_task_id": task_id},
                    )
                return None

            out_path = Path(output_mp4_path)
            if str(out_path).startswith(("\\\\", "//")) or _is_link_or_junction(out_path) or _is_link_or_junction(out_path.parent):
                raise RuntimeError("视频输出路径非法或为符号链接，已拒绝写入。")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            if _is_link_or_junction(out_path.parent) or _is_link_or_junction(out_path):
                raise RuntimeError("视频输出路径非法或为符号链接，已拒绝写入。")
            try:
                os.replace(imm_path, out_path)
            except OSError:
                tmp_copy, fd = _open_exclusive_temp_file(out_path.parent, f".{out_path.name}.{os.getpid()}.", ".part")
                try:
                    with os.fdopen(fd, "wb") as dst_fh, imm_path.open("rb") as src_fh:
                        shutil.copyfileobj(src_fh, dst_fh, length=65536)
                    if _is_link_or_junction(out_path):
                        raise RuntimeError("视频输出路径为符号链接，已拒绝覆盖。")
                    os.replace(tmp_copy, out_path)
                finally:
                    if not _is_link_or_junction(tmp_copy):
                        tmp_copy.unlink(missing_ok=True)
                try:
                    imm_path.unlink(missing_ok=True)
                except OSError:
                    pass
            meta_ref.pop("immediate_file_path", None)
            return out_path

        try:
            while True:
                # Always check cancel_event BEFORE shutdown_event (CS-EDGE-02)
                if cancel_event and cancel_event.is_set():
                    self._try_cancel_remote(task_id, model)
                    raise InterruptedError("已取消云端视频任务")
                if shutdown_event and shutdown_event.is_set():
                    raise _AppShutdownPause("服务正在关闭，已暂停本地轮询并保留恢复记录。")
                if time.time() > deadline and not first_recovery_poll:
                    # Never auto-cancel on local polling timeout; remote task may already be billed and finishing.
                    raise CloudAPIError(
                        f"云端视频生成超时（超过 {int(timeout_sec // 60)} 分钟），远端任务编号：{task_id}，请稍后核对平台记录或重启后自动恢复。",
                        category="timeout",
                        trace_ids={"body_task_id": task_id},
                    )
                first_recovery_poll = False

                try:
                    _psig = _ins.signature(self.poll_task)
                    if "started_at" in _psig.parameters or any(
                        p.kind == _ins.Parameter.VAR_KEYWORD for p in _psig.parameters.values()
                    ):
                        poll_res = self.poll_task(task_id, model, cancel_event=poll_stop_ev, deadline=deadline, started_at=t0)  # type: ignore[arg-type]
                    else:
                        poll_res = self.poll_task(task_id, model, cancel_event=poll_stop_ev, deadline=deadline)  # type: ignore[arg-type]
                except InterruptedError:
                    # Cancel beats shutdown pause (CS-EDGE-02); shutdown pauses WITHOUT cancelling remote paid job.
                    if cancel_event and cancel_event.is_set():
                        self._try_cancel_remote(task_id, model)
                        raise
                    if shutdown_event and shutdown_event.is_set():
                        raise _AppShutdownPause("服务正在关闭，已暂停本地轮询并保留恢复记录。")
                    # Cancel triggered in-flight during poll HTTP wait MUST notify remote cancel_task (VID-05)
                    self._try_cancel_remote(task_id, model)
                    raise
                except _TransientPollError as exc:
                    consecutive_poll_errors += 1
                    if consecutive_poll_errors > 5:
                        raise CloudAPIError(
                            f"{exc}（远端任务编号：{task_id}）",
                            category=exc.category,
                            status_code=exc.status_code,
                            trace_ids={**exc.trace_ids, "body_task_id": task_id},
                            retryable=True,
                        ) from exc
                    delay = _RETRY_BACKOFF_SCHEDULE[min(consecutive_poll_errors - 1, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                    try:
                        self._sleep_interruptible(min(delay, max(0.0, deadline - time.time())), cancel_event, shutdown_event)
                    except InterruptedError:
                        self._try_cancel_remote(task_id, model)
                        raise
                    continue
                except _RETRYABLE_NETWORK_EXCEPTIONS as exc:
                    consecutive_poll_errors += 1
                    if consecutive_poll_errors > 5:
                        # Do NOT auto-cancel remote paid task or drop recovery record on transient network blips (VID-22)
                        raise CloudAPIError(
                            f"{normalize_video_error(exc, self.provider_id, api_key=self._active_api_key())}（远端任务编号：{task_id}）",
                            category="network",
                            retryable=True,
                            trace_ids={"body_task_id": task_id},
                        ) from exc
                    delay = _RETRY_BACKOFF_SCHEDULE[min(consecutive_poll_errors - 1, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                    try:
                        self._sleep_interruptible(min(delay, max(0.0, deadline - time.time())), cancel_event, shutdown_event)
                    except InterruptedError:
                        self._try_cancel_remote(task_id, model)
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
                if poll_res.unknown_raw_status:
                    consecutive_unknown_statuses += 1
                    if consecutive_unknown_statuses >= 5:
                        raise CloudAPIError(
                            f"{self.provider_id} 连续返回未知任务状态，已停止轮询（远端任务编号：{task_id}）。",
                            category="relay",
                            trace_ids={**poll_res.trace_ids, "body_task_id": task_id},
                        )
                else:
                    consecutive_unknown_statuses = 0

                elapsed_poll = max(0.0, time.time() - t0)
                if progress_cb:
                    if poll_res.progress_pct is not None:
                        pct = max(10, min(85, int(10 + poll_res.progress_pct * 0.75)))
                    else:
                        pct = min(84, 12 + int(72 * (1.0 - math.exp(-elapsed_poll / 120.0))))
                    label = "正在排队等待云端生成…" if poll_res.status == "queued" else "云端正在渲染视频画面…"
                    progress_cb(pct, 100, label)

                try:
                    sleep_dur = min(interval, max(0.0, deadline - time.time()))
                    self._sleep_interruptible(sleep_dur, cancel_event, shutdown_event)
                except InterruptedError:
                    self._try_cancel_remote(task_id, model)
                    raise
                cur_cap = long_max_interval if elapsed_poll >= _POLL_FAST_PHASE_SEC else base_max_interval
                interval = min(cur_cap, interval * 1.25)

            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消云端视频任务")
            if shutdown_event and shutdown_event.is_set():
                raise _AppShutdownPause("服务正在关闭，已暂停下载并保留恢复记录。")
            assert final_poll is not None

            # Record completed paid generation snapshot BEFORE download so download errors never obscure billing (CS-VID-11)
            traces = {**final_poll.trace_ids, "body_task_id": task_id}
            est_cost = estimate_video_cost(
                self.catalog,
                self.provider_id,
                model,
                duration_sec=int(duration_sec),
                resolution=str(resolution),
                generate_audio=bool(has_audio),
            )
            cloud_http.append_cloud_audit_record(
                self.data_dir,
                {
                    "kind": "video_succeeded",
                    "phase": "remote_completed",
                    "provider": self.provider_id,
                    "model": model,
                    "task_id": task_id,
                    "duration_sec": int(duration_sec),
                    "resolution": str(resolution),
                    "has_audio": bool(has_audio),
                    "key_index": self._active_key_index,
                    "estimated_cny": est_cost.get("estimated_cny"),
                    "currency": est_cost.get("currency"),
                    "estimated_amount": est_cost.get("estimated_amount"),
                },
                extra_secrets=(self._active_api_key(),),
            )

            # Support immediate inline video file saved by chat_video data URI / binary response (VID-15)
            moved_inline = _move_inline_file_to_output(strict=True)
            if moved_inline is not None:
                if progress_cb:
                    progress_cb(100, 100, "云端视频接收完成")
                return VideoGenResult(
                    mp4_path=moved_inline,
                    provider=self.provider_id,
                    model=model,
                    task_id=task_id,
                    duration_sec=int(duration_sec),
                    resolution=str(resolution),
                    has_audio=bool(has_audio),
                    elapsed_sec=round(time.time() - t0, 2),
                    bytes_size=moved_inline.stat().st_size,
                    source_url="",
                    is_hls=False,
                    trace_ids=traces,
                )
        except _AppShutdownPause:
            # Preserve already-paid chat_video_inline video at output_mp4_path on graceful shutdown (R1-098)
            if not (cancel_event and cancel_event.is_set()):
                try:
                    _move_inline_file_to_output(strict=False)
                except Exception as exc:
                    _log.warning("Failed to preserve inline video during shutdown for task %s: %s", task_id, exc)
            raise
        finally:
            _cleanup_inline_file()

        # Use an independent timeout budget for resolve_download_url instead of exhausted render deadline (CS-VID-08)
        resolve_deadline = time.time() + _RESOLVE_DOWNLOAD_TIMEOUT_SEC
        try:
            video_url = self.resolve_download_url(
                final_poll,
                model,
                cancel_event=poll_stop_ev,  # type: ignore[arg-type]
                deadline=resolve_deadline,
            )
        except InterruptedError:
            if cancel_event and cancel_event.is_set():
                raise
            if shutdown_event and shutdown_event.is_set():
                raise _AppShutdownPause("服务正在关闭，已暂停下载并保留恢复记录。")
            raise
        if not video_url:
            raise CloudAPIError(
                "云端任务显示完成，但未返回视频下载地址。",
                category="relay",
                trace_ids=traces,
            )

        stop_ev = _CombinedStopEvent(cancel_event, shutdown_event) if (cancel_event or shutdown_event) else None
        _dh_sig = _ins.signature(self.get_download_headers)
        dl_meta: dict[str, Any] | None = None
        cur_video_url = video_url
        for dl_try in range(2):
            if progress_cb:
                progress_cb(86, 100, "正在下载云端生成视频…" if dl_try == 0 else "下载链接已过期，正在刷新并重试…")
            if "model" in _dh_sig.parameters or any(
                p.kind == _ins.Parameter.VAR_KEYWORD for p in _dh_sig.parameters.values()
            ):
                dl_headers = self.get_download_headers(cur_video_url, model=model)
            else:
                dl_headers = self.get_download_headers(cur_video_url)
            try:
                dl_meta = download_video_with_meta(
                    cur_video_url,
                    Path(output_mp4_path),
                    api_base=self.api_base,
                    allow_loopback=self._allow_loopback(),
                    allow_private_lan=self.allow_private_lan,
                    headers=dl_headers,
                    cancel_event=stop_ev,  # type: ignore[arg-type]
                    progress_cb=progress_cb,
                    idle_timeout=_DOWNLOAD_IDLE_TIMEOUT_SEC,
                    wall_timeout=_DOWNLOAD_WALL_TIMEOUT_SEC,
                )
                break
            except InterruptedError:
                # Cancel beats shutdown pause (CS-EDGE-02)
                if cancel_event and cancel_event.is_set():
                    raise
                if shutdown_event and shutdown_event.is_set():
                    raise _AppShutdownPause("服务正在关闭，已暂停下载并保留恢复记录。")
                raise
            except (RuntimeError, CloudAPIError) as dl_exc:
                dl_msg = str(dl_exc)
                is_expired_link = ("HTTP 403" in dl_msg or "HTTP 410" in dl_msg)
                if (
                    dl_try == 0
                    and is_expired_link
                    and not (cancel_event and cancel_event.is_set())
                    and not (shutdown_event and shutdown_event.is_set())
                ):
                    # Refresh signed video URL once via poll_task + resolve_download_url (VID-13)
                    ref_deadline = time.time() + _RESOLVE_DOWNLOAD_TIMEOUT_SEC
                    try:
                        _psig = _ins.signature(self.poll_task)
                        if "started_at" in _psig.parameters or any(
                            p.kind == _ins.Parameter.VAR_KEYWORD for p in _psig.parameters.values()
                        ):
                            ref_poll = self.poll_task(task_id, model, cancel_event=poll_stop_ev, deadline=ref_deadline, started_at=t0)
                        else:
                            ref_poll = self.poll_task(task_id, model, cancel_event=poll_stop_ev, deadline=ref_deadline)
                        if ref_poll.status == "succeeded":
                            ref_url = self.resolve_download_url(
                                ref_poll,
                                model,
                                cancel_event=poll_stop_ev,
                                deadline=time.time() + _RESOLVE_DOWNLOAD_TIMEOUT_SEC,
                            )
                            if ref_url and ref_url != cur_video_url:
                                cur_video_url = ref_url
                                final_poll = ref_poll
                                continue
                    except InterruptedError:
                        if cancel_event and cancel_event.is_set():
                            raise
                        if shutdown_event and shutdown_event.is_set():
                            raise _AppShutdownPause(f"应用正在关闭，云端视频任务 {task_id} 已保留等待重启后继续恢复。")
                        raise
                    except Exception as exc:
                        _log.warning("Failed to refresh expired video download URL for task %s: %s", task_id, exc)
                raise

        assert dl_meta is not None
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
            source_url=str(dl_meta.get("final_url") or cur_video_url),
            is_hls=bool(dl_meta.get("is_hls")),
            trace_ids=traces,
        )


class DashScopeWanAdapter(BaseCloudVideoAdapter):
    """Alibaba Cloud Model Studio (DashScope) Wan 2.2–3.0 & HappyWan adapter."""

    provider_id = "dashscope_wan"

    @staticmethod
    def _is_public_dashscope_url(url: str) -> bool:
        host = (urllib.parse.urlparse(url).hostname or "").strip().rstrip(".").lower()
        return host in _DASHSCOPE_PUBLIC_HOSTS

    def _requires_workspace_domain(self, model: str) -> bool:
        low = model.lower()
        if low.startswith("happywan") or low.startswith("wan3.0"):
            return True
        spec = find_video_model_spec(self.catalog, self.provider_id, model)
        return bool(spec and spec.get("requires_workspace_domain"))

    def validate_request(self, req: VideoGenRequest, model: str) -> None:
        super().validate_request(req, model)
        if self._requires_workspace_domain(model) and self._is_public_dashscope_url(self.api_base):
            host = (urllib.parse.urlparse(self.api_base).hostname or "").strip().rstrip(".").lower()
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
            "watermark": bool(req.watermark),
        }
        if req.seed is not None and not isinstance(req.seed, bool):
            params["seed"] = int(req.seed)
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
                    params["ratio"] = _infer_concrete_ratio(
                        ref_for_ratio,
                        req_ratio,
                        allowed_ratios=spec.get("supported_ratios") if spec else None,
                    )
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
                _infer_concrete_ratio(
                    req.ref_images[0],
                    req.ratio,
                    allowed_ratios=spec.get("supported_ratios") if spec else None,
                )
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
        submit_url = cloud_http.build_endpoint_url(self.api_base, endpoint, exact_url=self.exact_url)
        _, payload = self._request_json(
            "POST",
            submit_url,
            headers=headers,
            json=body,
            timeout=120.0,
            cancel_event=cancel_event,
        )
        output = payload.get("output") if isinstance(payload.get("output"), dict) else {}
        return _pick_valid_id(output.get("task_id"), payload.get("task_id"))

    @staticmethod
    def _extract_dashscope_video_url(payload: dict[str, Any], output: dict[str, Any]) -> str:
        direct = str(output.get("video_url") or payload.get("video_url") or "").strip()
        if direct:
            return direct
        # Support output.results[0].url / video_urls[0] (CS-VID-06)
        results = output.get("results") or payload.get("results")
        if isinstance(results, list):
            for item in results:
                if isinstance(item, dict):
                    cand = str(item.get("url") or item.get("video_url") or "").strip()
                    if cand:
                        return cand
                elif isinstance(item, str) and item.strip().startswith(("http://", "https://")):
                    return item.strip()
        vurls = output.get("video_urls") or payload.get("video_urls")
        if isinstance(vurls, list):
            for item in vurls:
                if isinstance(item, str) and item.strip():
                    return item.strip()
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
        safe_tid = _validate_path_segment(task_id, "百炼任务编号")
        poll_url = self._build_dialect_poll_url(f"/tasks/{urllib.parse.quote(safe_tid, safe='')}")
        _, payload = self._request_json_with_retry(
            "GET",
            poll_url,
            headers=self._auth_headers(),
            timeout=30.0,
            max_retries=3,
            raise_transient_on_exhaust=True,
            cancel_event=cancel_event,
            deadline=deadline,
            started_at=started_at,
        )
        output = payload.get("output") if isinstance(payload.get("output"), dict) else {}
        raw_status = output.get("task_status") or payload.get("task_status")
        if raw_status is None or not str(raw_status).strip():
            return VideoPollResult(
                status="failed",
                error_message=str(output.get("message") or payload.get("message") or "百炼未返回任务状态"),
                raw=payload,
            )
        vid_url = self._extract_dashscope_video_url(payload, output)
        norm_status, is_unknown = _normalize_video_poll_status(raw_status, payload, extra_video_url=vid_url)
        if norm_status == "succeeded":
            return VideoPollResult(status="succeeded", video_url=vid_url, raw=payload)
        if norm_status in ("failed", "moderated"):
            return VideoPollResult(
                status=norm_status,
                error_message=str(output.get("message") or payload.get("message") or raw_status),
                raw=payload,
            )
        if norm_status == "cancelled":
            return VideoPollResult(status="cancelled", raw=payload)
        if norm_status == "queued":
            return VideoPollResult(status="queued", raw=payload)
        return VideoPollResult(status="running", raw=payload, unknown_raw_status=is_unknown)

    def test_connection(self) -> dict[str, Any]:
        model = self._effective_model()
        try:
            self._validate_base_and_key()
            if self._requires_workspace_domain(model) and self._is_public_dashscope_url(self.api_base):
                host = (urllib.parse.urlparse(self.api_base).hostname or "").strip().rstrip(".").lower()
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": (
                        f"模型 {model} 不支持百炼公共域名 {host}，请先填入工作空间专属域名："
                        "https://{WorkspaceId}.{region}.maas.aliyuncs.com/api/v1"
                    ),
                }
            probe_url = self._build_dialect_poll_url("/tasks/naiwa-connectivity-probe")
            code, payload = self._request_json(
                "GET",
                probe_url,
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
            if code in (401, 403) or err_code in _DASHSCOPE_AUTH_CODES or "invalidapikey" in err_code:
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": normalize_video_error(_extract_error_message(payload, code), self.provider_id, code, self._active_api_key()),
                }
            if code == 200:
                embedded = cloud_http.detect_embedded_error(code, {}, "", payload)
                if embedded:
                    return {
                        "ok": False,
                        "provider": self.provider_id,
                        "model": model,
                        "message": normalize_video_error(embedded["message"], self.provider_id, code, self._active_api_key()),
                    }
                if isinstance(payload.get("output"), dict) or (payload.get("request_id") and not err_code):
                    return {"ok": True, "provider": self.provider_id, "model": model, "message": "百炼视频接口连通正常。"}
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": "百炼接口返回的响应结构不符合预期，请检查基础地址是否正确。",
                }
            if code in (400, 404):
                # Strict whitelist only: never accept generic request_id error like Arrearage / InvalidApiKey.Expired (VID-09)
                if err_code in _DASHSCOPE_PROBE_OK_CODES:
                    return {"ok": True, "provider": self.provider_id, "model": model, "message": "百炼视频接口连通正常。"}
                if err_code:
                    return {
                        "ok": False,
                        "provider": self.provider_id,
                        "model": model,
                        "message": normalize_video_error(_extract_error_message(payload, code), self.provider_id, code, self._active_api_key()),
                    }
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": f"百炼接口未找到对应路径或响应格式异常（HTTP {code}），请检查基础地址是否正确。",
                }
            return {"ok": False, "provider": self.provider_id, "model": model, "message": f"百炼接口返回异常状态（HTTP {code}）。"}
        except Exception as exc:
            return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error(exc, self.provider_id, api_key=self._active_api_key())}


class MiniMaxVideoAdapter(BaseCloudVideoAdapter):
    """MiniMax video adapter auto-routing `MiniMax-H3*` (V2) vs Hailuo / 01 (V1)."""

    provider_id = "minimax_video"

    def _normalize_base_url(self, raw_base: str, *, exact_url: bool = False) -> tuple[str, bool]:
        norm, is_exact = super()._normalize_base_url(raw_base, exact_url=exact_url)
        # Preserve /v1 or /v2 suffix when user explicitly opted into exact_url (`#`) (CS-PROV-05)
        if norm and not is_exact:
            norm = _MINIMAX_BASE_SUFFIX_RE.sub("", norm).rstrip("/")
        return norm, is_exact

    @staticmethod
    def is_v2_model(model: str) -> bool:
        return bool(re.search(r"(?:^|/)minimax-h3", (model or "").strip().lower()))

    def _needs_explicit_ratio_in_r2v(self, model: str) -> bool:
        bare = (model or "").strip().lower().rsplit("/", 1)[-1]
        if bare in _EXPLICIT_RATIO_R2V_MODELS:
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

    def _raise_on_base_resp(self, payload: dict[str, Any], default_msg: str = "提交失败") -> None:
        info = self._check_base_resp_info(payload, default_msg)
        if info is None:
            return
        code_int, err_msg = info
        traces = cloud_http.extract_trace_ids({}, payload)
        if code_int in (1004, 2049):
            raise CloudAPIError(
                normalize_video_error(err_msg, self.provider_id, 401, self._active_api_key()),
                category="auth",
                status_code=401,
                trace_ids=traces,
            )
        if code_int == 1008:
            raise CloudAPIError(
                normalize_video_error(err_msg, self.provider_id, 402, self._active_api_key()),
                category="billing",
                status_code=402,
                trace_ids=traces,
            )
        cat, ret = cloud_http._classify_error_category(400, err_msg, raw_code=str(code_int))
        raise CloudAPIError(
            normalize_video_error(err_msg, self.provider_id, 400, self._active_api_key()),
            category=cat,
            status_code=400,
            trace_ids=traces,
            retryable=ret,
        )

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
            spec = find_video_model_spec(self.catalog, self.provider_id, model)
            body["ratio"] = _infer_concrete_ratio(
                ref_for_ratio,
                req_ratio,
                allowed_ratios=spec.get("supported_ratios") if spec else None,
            )
        elif req_ratio and req_ratio.lower() != "adaptive":
            body["ratio"] = req_ratio

        headers = {**self._auth_headers(), "Content-Type": "application/json"}
        submit_url = cloud_http.build_endpoint_url(self.api_base, "/v2/video_generation", exact_url=self.exact_url)
        _, payload = self._request_json("POST", submit_url, headers=headers, json=body, timeout=120.0, cancel_event=cancel_event)
        # Always check base_resp on V2 submit so 1004/1008 errors are never swallowed (CS-VID-04)
        self._raise_on_base_resp(payload, "MiniMax V2 提交失败")
        task_obj = payload.get("task") if isinstance(payload.get("task"), dict) else {}
        return _pick_valid_id(payload.get("task_id"), task_obj.get("id"))

    def _submit_v1(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        mode = req.mode.lower()
        low_m = (model or "").strip().lower()
        bare_m = low_m.rsplit("/", 1)[-1]
        is_legacy_01 = bare_m.startswith(("video-01", "t2v-01", "i2v-01", "s2v-01"))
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
            refs = req.ref_images
            if bare_m == "s2v-01" and len(req.ref_images) > 1:
                _log.warning("MiniMax S2V-01 仅支持 1 张角色参考图，已截断其余 %d 张。", len(req.ref_images) - 1)
                refs = req.ref_images[:1]
            body["subject_reference"] = [
                {"type": "character", "image": [prepare_video_init_image_b64(p) for p in refs]}
            ]

        headers = {**self._auth_headers(), "Content-Type": "application/json"}
        submit_url = cloud_http.build_endpoint_url(self.api_base, "/v1/video_generation", exact_url=self.exact_url)
        _, payload = self._request_json("POST", submit_url, headers=headers, json=body, timeout=120.0, cancel_event=cancel_event)
        # Reuse fault-tolerant base_resp parser raising structured CloudAPIError (VID-14)
        self._raise_on_base_resp(payload, "MiniMax V1 提交失败")
        return _pick_valid_id(payload.get("task_id"))

    @staticmethod
    def _check_base_resp_info(payload: dict[str, Any], default_msg: str = "查询失败") -> tuple[int, str] | None:
        base_resp = payload.get("base_resp") if isinstance(payload.get("base_resp"), dict) else {}
        if not base_resp:
            return None
        code_val = base_resp.get("status_code")
        if code_val is None or (isinstance(code_val, str) and code_val.strip() == ""):
            return None
        if isinstance(code_val, bool):
            code_int = -1
        elif isinstance(code_val, int):
            code_int = code_val
        elif isinstance(code_val, float):
            code_int = int(code_val) if (math.isfinite(code_val) and code_val.is_integer()) else -1
        elif isinstance(code_val, str):
            s_code = code_val.strip()
            code_int = int(s_code) if re.fullmatch(r"[+-]?\d+", s_code) else -1
        else:
            code_int = -1
        if code_int != 0:
            msg = str(base_resp.get("status_msg") or default_msg).strip()
            return code_int, f"{msg}（错误码 {code_int}）"
        return None

    @classmethod
    def _check_base_resp(cls, payload: dict[str, Any], default_msg: str = "查询失败") -> str | None:
        info = cls._check_base_resp_info(payload, default_msg)
        return info[1] if info is not None else None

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
            safe_tid = _validate_path_segment(task_id, "MiniMax 任务编号")
            poll_url = self._build_dialect_poll_url(f"/v2/query/video_generation/{urllib.parse.quote(safe_tid, safe='')}")
            _, payload = self._request_json_with_retry(
                "GET",
                poll_url,
                headers=self._auth_headers(),
                timeout=30.0,
                max_retries=3,
                raise_transient_on_exhaust=True,
                cancel_event=cancel_event,
                deadline=deadline,
                started_at=started_at,
            )
            br_info = self._check_base_resp_info(payload, "MiniMax V2 查询失败")
            if br_info is not None:
                code_int, br_err = br_info
                cat, ret = cloud_http._classify_error_category(400, br_err, raw_code=str(code_int))
                if ret or cat == "rate_limit":
                    raise _TransientPollError(
                        normalize_video_error(br_err, self.provider_id, 400, self._active_api_key()),
                        category=cat,
                        trace_ids=cloud_http.extract_trace_ids({}, payload),
                        retryable=True,
                    )
                return VideoPollResult(status="failed", error_message=br_err, raw=payload)
            task = payload.get("task") if isinstance(payload.get("task"), dict) else payload
            raw_status = task.get("status")
            if raw_status is None or not str(raw_status).strip():
                err = task.get("error") if isinstance(task.get("error"), dict) else {}
                return VideoPollResult(
                    status="failed",
                    error_message=str(err.get("message") or task.get("message") or "MiniMax 未返回任务状态"),
                    raw=payload,
                )
            content = task.get("content") if isinstance(task.get("content"), dict) else {}
            vid_url = str(content.get("url") or task.get("video_url") or "")
            norm_status, is_unknown = _normalize_video_poll_status(raw_status, payload, extra_video_url=vid_url)
            if norm_status == "succeeded":
                return VideoPollResult(status="succeeded", video_url=vid_url, raw=payload)
            if norm_status in ("failed", "moderated"):
                err = task.get("error") if isinstance(task.get("error"), dict) else {}
                return VideoPollResult(status=norm_status, error_message=str(err.get("message") or task.get("message") or "生成失败"), raw=payload)
            if norm_status == "cancelled":
                return VideoPollResult(status="cancelled", raw=payload)
            if norm_status == "queued":
                return VideoPollResult(status="queued", raw=payload)
            return VideoPollResult(status="running", raw=payload, unknown_raw_status=is_unknown)

        poll_url = self._build_dialect_poll_url("/v1/query/video_generation")
        _, payload = self._request_json_with_retry(
            "GET",
            poll_url,
            params={"task_id": task_id},
            headers=self._auth_headers(),
            timeout=30.0,
            max_retries=3,
            raise_transient_on_exhaust=True,
            cancel_event=cancel_event,
            deadline=deadline,
            started_at=started_at,
        )
        br_info = self._check_base_resp_info(payload, "查询失败")
        if br_info is not None:
            code_int, br_err = br_info
            cat, ret = cloud_http._classify_error_category(400, br_err, raw_code=str(code_int))
            if ret or cat == "rate_limit":
                raise _TransientPollError(
                    normalize_video_error(br_err, self.provider_id, 400, self._active_api_key()),
                    category=cat,
                    trace_ids=cloud_http.extract_trace_ids({}, payload),
                    retryable=True,
                )
            return VideoPollResult(status="failed", error_message=br_err, raw=payload)
        raw_status = payload.get("status")
        if raw_status is None or not str(raw_status).strip():
            return VideoPollResult(status="failed", error_message="MiniMax 未返回任务状态", raw=payload)
        norm_status, is_unknown = _normalize_video_poll_status(raw_status, payload)
        if norm_status == "succeeded" or str(raw_status).strip().lower() == "success":
            return VideoPollResult(status="succeeded", file_id=str(payload.get("file_id") or ""), raw=payload)
        if norm_status in ("failed", "moderated"):
            return VideoPollResult(status=norm_status, error_message=str(payload.get("error_message") or "生成失败"), raw=payload)
        if norm_status == "cancelled":
            return VideoPollResult(status="cancelled", raw=payload)
        if str(raw_status).strip().lower() in ("preparing", "queueing", "queued") or norm_status == "queued":
            return VideoPollResult(status="queued", raw=payload)
        return VideoPollResult(status="running", raw=payload, unknown_raw_status=is_unknown)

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
        retrieve_url = self._build_dialect_poll_url("/v1/files/retrieve")
        _, payload = self._request_json_with_retry(
            "GET",
            retrieve_url,
            params={"file_id": poll_res.file_id},
            headers=self._auth_headers(),
            timeout=30.0,
            max_retries=3,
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
                probe_url = self._build_dialect_poll_url("/v2/query/video_generation/naiwa_probe")
                code, payload = self._request_json(
                    "GET",
                    probe_url,
                    headers=self._auth_headers(),
                    timeout=15.0,
                    allow_error_status=True,
                )
            else:
                probe_url = self._build_dialect_poll_url("/v1/query/video_generation")
                code, payload = self._request_json(
                    "GET",
                    probe_url,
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
            br_info = self._check_base_resp_info(payload, "MiniMax 探测失败")
            bcode = br_info[0] if br_info is not None else 0
            if code in (401, 403) or bcode in (1004, 2049, 1008):
                return {"ok": False, "provider": self.provider_id, "model": model, "message": "MiniMax 密钥无效、额度不足或没有调用权限。"}
            if bcode != 0 and bcode not in _MINIMAX_PROBE_NOT_FOUND_CODES:
                msg = br_info[1] if br_info is not None else f"错误码 {bcode}"
                return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error(msg, self.provider_id, code, self._active_api_key())}
            if code == 200:
                check_payload = {k: v for k, v in payload.items() if k != "base_resp"}
                embedded = cloud_http.detect_embedded_error(code, {}, "", check_payload)
                if embedded:
                    return {
                        "ok": False,
                        "provider": self.provider_id,
                        "model": model,
                        "message": normalize_video_error(embedded["message"], self.provider_id, code, self._active_api_key()),
                    }
                has_mm_shape = (
                    isinstance(payload.get("base_resp"), dict)
                    or isinstance(payload.get("task"), dict)
                    or "status" in payload
                    or "task_id" in payload
                )
                if has_mm_shape:
                    return {"ok": True, "provider": self.provider_id, "model": model, "message": "MiniMax 视频接口连通正常。"}
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": "MiniMax 接口返回了无关的 JSON 结构，请检查基础地址是否正确。",
                }
            if code in (400, 404):
                # Never treat bare FastAPI {"detail": "Not Found"} as MiniMax success (VID-09)
                if bcode in _MINIMAX_PROBE_NOT_FOUND_CODES:
                    return {"ok": True, "provider": self.provider_id, "model": model, "message": "MiniMax 视频接口连通正常。"}
                err_msg_low = _extract_error_message(payload, code).lower()
                if (
                    self.is_v2_model(model)
                    and "detail" not in payload
                    and "task" in err_msg_low
                    and ("not found" in err_msg_low or "not_found" in err_msg_low)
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
            return {"ok": False, "provider": self.provider_id, "model": model, "message": normalize_video_error(exc, self.provider_id, api_key=self._active_api_key())}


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

        spec = find_video_model_spec(self.catalog, self.provider_id, model)
        raw_res = str(req.resolution or "720p").strip()
        # Normalize 4K casing consistently to lowercase `4k` alongside 480p/720p/1080p (VID-17)
        norm_res = raw_res.lower() if raw_res.upper() in ("480P", "720P", "1080P", "2K", "4K") else raw_res
        req_ratio = (req.ratio or "").strip()
        if mode in ("t2v", "r2v") and (not req_ratio or req_ratio.lower() == "adaptive"):
            ref_for_ratio = req.ref_images[0] if req.ref_images else None
            eff_ratio = _infer_concrete_ratio(
                ref_for_ratio,
                req_ratio,
                allowed_ratios=spec.get("supported_ratios") if spec else None,
            )
        else:
            eff_ratio = req_ratio or "adaptive"

        body: dict[str, Any] = {
            "model": model,
            "content": content,
            "duration": int(req.duration_sec),
            "resolution": norm_res,
            "ratio": eff_ratio,
            "watermark": bool(req.watermark),
        }
        if req.seed is not None and not isinstance(req.seed, bool):
            body["seed"] = int(req.seed)
        low_m = (model or "").lower()
        supports_audio = bool(
            (spec is not None and spec.get("supports_audio_toggle"))
            or (spec is None and any(tok in low_m for tok in ("seedance-1-5", "seedance-1.5", "seedance-2", "2-0")))
        )
        if supports_audio:
            body["generate_audio"] = bool(req.generate_audio)
        headers = {**self._auth_headers(), "Content-Type": "application/json"}
        submit_url = cloud_http.build_endpoint_url(self.api_base, "/contents/generations/tasks", exact_url=self.exact_url)
        _, payload = self._request_json(
            "POST",
            submit_url,
            headers=headers,
            json=body,
            timeout=120.0,
            cancel_event=cancel_event,
        )
        return _pick_valid_id(payload.get("id"), payload.get("task_id"))

    def poll_task(
        self,
        task_id: str,
        model: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        started_at: float | None = None,
    ) -> VideoPollResult:
        safe_tid = _validate_path_segment(task_id, "火山方舟任务编号")
        poll_url = self._build_dialect_poll_url(f"/contents/generations/tasks/{urllib.parse.quote(safe_tid, safe='')}")
        _, payload = self._request_json_with_retry(
            "GET",
            poll_url,
            headers=self._auth_headers(),
            timeout=30.0,
            max_retries=3,
            raise_transient_on_exhaust=True,
            cancel_event=cancel_event,
            deadline=deadline,
            started_at=started_at,
        )
        raw_status = payload.get("status")
        if raw_status is None or not str(raw_status).strip():
            err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            return VideoPollResult(
                status="failed",
                error_message=str(err.get("message") or payload.get("message") or "火山方舟未返回任务状态"),
                raw=payload,
            )
        content = payload.get("content") if isinstance(payload.get("content"), dict) else {}
        vid_url = str(content.get("video_url") or "")
        norm_status, is_unknown = _normalize_video_poll_status(raw_status, payload, extra_video_url=vid_url)
        if norm_status == "succeeded":
            return VideoPollResult(status="succeeded", video_url=vid_url, raw=payload)
        if norm_status in ("failed", "moderated"):
            err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            return VideoPollResult(status=norm_status, error_message=str(err.get("message") or payload.get("message") or raw_status), raw=payload)
        if norm_status == "cancelled":
            return VideoPollResult(status="cancelled", raw=payload)
        if norm_status == "queued":
            return VideoPollResult(status="queued", raw=payload)
        return VideoPollResult(status="running", raw=payload, unknown_raw_status=is_unknown)

    def cancel_task(self, task_id: str, model: str = "") -> bool:
        try:
            safe_tid = _validate_path_segment(task_id, "火山方舟任务编号")
        except CloudAPIError:
            return False
        cancel_url = self._build_dialect_poll_url(f"/contents/generations/tasks/{urllib.parse.quote(safe_tid, safe='')}")
        code, _ = self._request_json(
            "DELETE",
            cancel_url,
            headers=self._auth_headers(),
            timeout=15.0,
            allow_error_status=True,
        )
        return 200 <= code < 300

    def test_connection(self) -> dict[str, Any]:
        model = self._effective_model()
        try:
            self._validate_base_and_key()
            probe_url = self._build_dialect_poll_url("/contents/generations/tasks")
            code, payload = self._request_json(
                "GET",
                probe_url,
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
                if isinstance(payload.get("items"), list) or isinstance(payload.get("data"), list):
                    return {"ok": True, "provider": self.provider_id, "model": model, "message": "火山方舟 / BytePlus 视频接口连通正常。"}
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": "火山方舟接口返回的响应结构不符合预期（缺少 items/data 列表），请检查基础地址是否正确。",
                }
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
        self._immediate_urls: dict[str, str] = {}
        # Share base `_task_meta_store` as single source of truth for crash/restart recovery (VID-04)
        self._task_meta = self._task_meta_store

    def export_task_meta(self, task_id: str) -> dict[str, Any]:
        with self._state_lock:
            imm = self._immediate_urls.get(task_id)
            if imm:
                entry = self._task_meta_store.setdefault(task_id, {})
                entry.setdefault("immediate_url", imm)
                entry.setdefault("resumable", True)
            return super().export_task_meta(task_id)

    def import_task_meta(self, task_id: str, meta: dict[str, Any]) -> None:
        with self._state_lock:
            super().import_task_meta(task_id, meta)
            stored = self._task_meta_store.get(task_id) or {}
            imm = str(stored.get("immediate_url") or "")
            if imm:
                self._immediate_urls[task_id] = imm

    def _effective_dialect(self, model: str = "") -> str:
        if self.dialect and self.dialect != "auto":
            return self.dialect
        low_model = (model or self.default_model or "").lower()
        host = (urllib.parse.urlparse(self.api_base).hostname or "").strip().rstrip(".").lower()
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
            cur = self._task_meta_store.get(task_id, {})
            cur.update(meta)
            cur.setdefault("provider", self.provider_id)
            cur.setdefault("api_base", self.api_base)
            cur.setdefault("exact_url", self.exact_url)
            cur.setdefault("auth_mode", self.auth_mode)
            cur.setdefault("key_index", self._active_key_index)
            cur.setdefault("using_backup", self._using_backup)
            cur.setdefault("used_backup", self._using_backup)
            cur.setdefault("resumable", True)
            cur["max_submit_attempts"] = 1
            self._task_meta_store[task_id] = cur

    @staticmethod
    def _strip_data_uri_prefix(data_uri: str) -> str:
        clean = (data_uri or "").strip()
        if clean.lower().startswith("data:") and "," in clean:
            return clean.split(",", 1)[1]
        return clean

    def _extract_task_id_any(self, payload: dict[str, Any]) -> str:
        for k in ("id", "task_id", "generation_id", "name"):
            v = payload.get(k)
            if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v).strip():
                return str(v).strip()
        for nest_k in ("data", "output", "task", "result"):
            nest = payload.get(nest_k)
            if isinstance(nest, dict):
                for k in ("id", "task_id", "generation_id", "name"):
                    v = nest.get(k)
                    if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v).strip():
                        return str(v).strip()
        return ""

    def _is_official_openai_host(self) -> bool:
        host = (urllib.parse.urlparse(self.api_base).hostname or "").strip().rstrip(".").lower()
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
        mode = req.mode.lower()
        if self._is_official_openai_host():
            if mode == "fl2v" and req.last_frame is not None:
                raise ValueError("官方 OpenAI 视频接口暂不支持首尾帧尾帧控制，请改用图生视频或切换兼容平台。")
            if mode == "r2v" and len(req.ref_images) > 1:
                raise ValueError("官方 OpenAI 视频接口暂不支持多张参考图，请只保留 1 张或切换支持多图的平台。")

        ref_for_ratio = (req.first_frame if mode in ("i2v", "fl2v") else None) or (
            req.ref_images[0] if mode == "r2v" and req.ref_images else None
        )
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

        # Preserve all reference images & tail frame without silent dropping (VID-08)
        def _build_json_payload() -> dict[str, Any]:
            jb: dict[str, Any] = {
                "model": model,
                "prompt": req.prompt.strip(),
                # Send numeric integer seconds on JSON fallback (CS-VID-06)
                "seconds": int(req.duration_sec),
                "size": size_str,
            }
            if req.seed is not None and not isinstance(req.seed, bool):
                jb["seed"] = int(req.seed)
            if mode == "r2v" and req.ref_images:
                ref_b64s = [prepare_video_init_image_b64(p) for p in req.ref_images]
                jb["image_url"] = ref_b64s[0]
                if len(ref_b64s) > 1:
                    jb["images"] = ref_b64s
            elif mode != "t2v" and req.first_frame is not None:
                jb["image_url"] = prepare_video_init_image_b64(req.first_frame)
            if mode == "fl2v" and req.last_frame is not None:
                jb["end_image"] = prepare_video_init_image_b64(req.last_frame)
            return jb

        has_images = mode != "t2v" and (
            req.first_frame is not None or req.last_frame is not None or bool(req.ref_images)
        )
        if has_images:
            mp_files: list[tuple[str, tuple[Any, ...]]] = [(k, (None, v)) for k, v in data.items()]
            if mode == "r2v" and req.ref_images:
                for idx, ref_p in enumerate(req.ref_images):
                    jb_bytes = prepare_resized_jpeg_bytes(ref_p, target_dims)
                    mp_files.append(("input_reference", (f"input_reference_{idx}.jpg", jb_bytes, "image/jpeg")))
            elif req.first_frame is not None:
                jpeg_bytes = prepare_resized_jpeg_bytes(req.first_frame, target_dims)
                mp_files.append(("input_reference", ("input_reference.jpg", jpeg_bytes, "image/jpeg")))
            if mode == "fl2v" and req.last_frame is not None:
                tail_bytes = prepare_resized_jpeg_bytes(req.last_frame, target_dims)
                mp_files.append(("last_frame", ("last_frame.jpg", tail_bytes, "image/jpeg")))
            code, payload, raw_hdrs = self._request_json_with_headers(
                "POST",
                submit_url,
                headers=headers,
                params=params or None,
                files=mp_files,
                timeout=120.0,
                allow_error_status=True,
                cancel_event=cancel_event,
            )
            if _should_retry_openai_videos_json(code, payload, raw_hdrs):
                code, payload, raw_hdrs = self._request_json_with_headers(
                    "POST",
                    submit_url,
                    headers={**headers, "Content-Type": "application/json"},
                    params=params or None,
                    json=_build_json_payload(),
                    timeout=120.0,
                    allow_error_status=True,
                    cancel_event=cancel_event,
                )
        else:
            mp_fields: list[tuple[str, tuple[None, str]]] = [(k, (None, v)) for k, v in data.items()]
            code, payload, raw_hdrs = self._request_json_with_headers(
                "POST",
                submit_url,
                headers=headers,
                params=params or None,
                files=mp_fields,
                timeout=120.0,
                allow_error_status=True,
                cancel_event=cancel_event,
            )
            if _should_retry_openai_videos_json(code, payload, raw_hdrs):
                code, payload, raw_hdrs = self._request_json_with_headers(
                    "POST",
                    submit_url,
                    headers={**headers, "Content-Type": "application/json"},
                    params=params or None,
                    json=_build_json_payload(),
                    timeout=120.0,
                    allow_error_status=True,
                    cancel_event=cancel_event,
                )
        err_msg_404 = _extract_error_message(payload, code) if code == 404 else ""
        # Only fall back to /v1/video/generations on route-missing 404, NEVER on model-not-found 404 (CS-VID-06)
        if (
            code == 404
            and not self._is_official_openai_host()
            and not self.exact_url
            and not _is_model_not_found_404(payload, err_msg_404)
        ):
            return self._submit_newapi_video(req, model, cancel_event=cancel_event)
        traces = cloud_http.extract_trace_ids(raw_hdrs, payload)
        if 300 <= code < 400:
            raise CloudAPIError(
                f"{self.provider_id} 接口发生重定向（HTTP {code}），请直接使用最终接口地址。",
                category="network",
                status_code=code,
                trace_ids=traces,
            )
        if 200 <= code < 300:
            raw_txt = str(payload.get("raw_text") or "") if isinstance(payload, dict) else ""
            embedded = cloud_http.detect_embedded_error(code, raw_hdrs, raw_txt, payload, dialect="openai_videos")
            if embedded:
                raise CloudAPIError(
                    normalize_video_error(str(embedded["message"]), self.provider_id, code, self._active_api_key()),
                    category=str(embedded.get("category") or "relay"),
                    status_code=code,
                    trace_ids=traces,
                    retryable=bool(embedded.get("retryable")),
                )
        if code >= 400:
            err_msg = _extract_error_message(payload, code)
            raw_code = ""
            if isinstance(payload.get("error"), dict):
                raw_code = str(payload["error"].get("code") or payload["error"].get("type") or "")
            raw_code = raw_code or str(payload.get("code") or "")
            err_head = err_msg.lstrip().lower()[:200]
            is_html_waf = err_head.startswith(("<!doctype", "<html"))
            cat, ret = cloud_http._classify_error_category(code, err_msg, html_waf=is_html_waf, raw_code=raw_code)
            raise CloudAPIError(
                normalize_video_error(err_msg, self.provider_id, code, self._active_api_key()),
                category=cat,
                status_code=code,
                trace_ids=traces,
                retryable=ret,
            )
        task_id = self._extract_task_id_any(payload)
        if task_id:
            self._record_task_meta(task_id, dialect="openai_videos", response_family="openai_videos")
        return task_id

    def _submit_newapi_video(self, req: VideoGenRequest, model: str, *, webhook: str | None = None, cancel_event: threading.Event | None = None) -> str:
        mode = req.mode.lower()
        ref_for_ratio = (req.first_frame if mode in ("i2v", "fl2v") else None) or (
            req.ref_images[0] if mode == "r2v" and req.ref_images else None
        )
        concrete_ratio = _infer_concrete_ratio(ref_for_ratio, req.ratio)
        size_str, _ = _parse_openai_size(req.resolution, concrete_ratio)
        body: dict[str, Any] = {
            "model": model,
            "prompt": req.prompt.strip(),
            "duration": int(req.duration_sec),
            "size": size_str,
            "metadata": {"resolution": str(req.resolution or "720P"), "aspect_ratio": concrete_ratio},
        }
        if (req.negative_prompt or "").strip():
            body["negative_prompt"] = req.negative_prompt.strip()
        if req.generate_audio:
            body["generate_audio"] = True
        if req.seed is not None and not isinstance(req.seed, bool):
            body["seed"] = int(req.seed)
        if webhook is not None:
            body["webHook"] = webhook
        if mode in ("i2v", "fl2v") and req.first_frame:
            body["image"] = prepare_video_init_image_b64(req.first_frame)
        if mode == "fl2v" and req.last_frame:
            body["end_image"] = prepare_video_init_image_b64(req.last_frame)
        if mode == "r2v" and req.ref_images:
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
            self._record_task_meta(task_id, dialect=dialect, response_family=dialect)
        return task_id

    def _submit_kling_video(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        mode = req.mode.lower()
        kind = "text2video" if mode == "t2v" else "image2video"
        ref_for_ratio = (req.first_frame if mode in ("i2v", "fl2v") else None) or (
            req.ref_images[0] if mode == "r2v" and req.ref_images else None
        )
        body: dict[str, Any] = {
            "model_name": model,
            "prompt": req.prompt.strip(),
            "duration": str(int(req.duration_sec)),
            "aspect_ratio": _infer_concrete_ratio(ref_for_ratio, req.ratio),
        }
        if (req.negative_prompt or "").strip():
            body["negative_prompt"] = req.negative_prompt.strip()
        if (req.kling_mode or "").strip().lower() in ("std", "pro"):
            body["mode"] = req.kling_mode.strip().lower()
        if req.cfg_scale is not None and not isinstance(req.cfg_scale, bool) and math.isfinite(float(req.cfg_scale)):
            body["cfg_scale"] = float(req.cfg_scale)
        if req.generate_audio:
            body["sound"] = "on"
        if (req.callback_url or "").strip():
            body["callback_url"] = req.callback_url.strip()
        if kind == "image2video":
            if mode in ("i2v", "fl2v") and req.first_frame:
                body["image"] = self._strip_data_uri_prefix(prepare_video_init_image_b64(req.first_frame))
            elif mode == "r2v" and req.ref_images:
                # Pass all reference images in r2v mode instead of dropping them (VID-08)
                encoded_refs = [self._strip_data_uri_prefix(prepare_video_init_image_b64(p)) for p in req.ref_images]
                body["image"] = encoded_refs[0]
                if len(encoded_refs) > 1:
                    body["image_list"] = [{"image": b64} for b64 in encoded_refs]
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
            self._record_task_meta(task_id, dialect="kling_video", kind=kind, response_family="kling_video")
        return task_id

    def _submit_gemini_veo(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        mode = req.mode.lower()
        clean_model = _validate_path_segment(
            re.sub(r"^models/", "", (model or "").strip(), flags=re.IGNORECASE),
            "Gemini Veo 模型名称",
            error_cls=ValueError,
        )
        ref_for_ratio = (req.first_frame if mode in ("i2v", "fl2v") else None) or (
            req.ref_images[0] if mode == "r2v" and req.ref_images else None
        )
        instance: dict[str, Any] = {"prompt": req.prompt.strip()}
        if mode in ("i2v", "fl2v") and req.first_frame:
            b64_uri = prepare_video_init_image_b64(req.first_frame)
            instance["image"] = {
                "bytesBase64Encoded": self._strip_data_uri_prefix(b64_uri),
                "mimeType": "image/jpeg",
            }
        elif mode == "r2v" and len(req.ref_images) == 1:
            b64_uri = prepare_video_init_image_b64(req.ref_images[0])
            instance["image"] = {
                "bytesBase64Encoded": self._strip_data_uri_prefix(b64_uri),
                "mimeType": "image/jpeg",
            }
        if mode == "fl2v" and req.last_frame:
            tail_uri = prepare_video_init_image_b64(req.last_frame)
            instance["lastFrame"] = {
                "bytesBase64Encoded": self._strip_data_uri_prefix(tail_uri),
                "mimeType": "image/jpeg",
            }

        veo_params: dict[str, Any] = {
            "aspectRatio": _infer_concrete_ratio(ref_for_ratio, req.ratio),
            "durationSeconds": int(req.duration_sec),
        }
        if (req.negative_prompt or "").strip():
            veo_params["negativePrompt"] = req.negative_prompt.strip()
        if (req.resolution or "").strip().lower() in ("720p", "1080p", "4k"):
            veo_params["resolution"] = req.resolution.strip().lower()
        if req.generate_audio:
            veo_params["generateAudio"] = True
        if mode == "r2v" and req.ref_images:
            veo_params["referenceImages"] = [
                {
                    "image": {
                        "bytesBase64Encoded": self._strip_data_uri_prefix(prepare_video_init_image_b64(p)),
                        "mimeType": "image/jpeg",
                    },
                    "referenceType": "asset",
                }
                for p in req.ref_images
            ]

        body: dict[str, Any] = {
            "instances": [instance],
            "parameters": veo_params,
        }
        headers, params = self._dialect_auth(clean_model, "gemini_veo")
        url = cloud_http.build_endpoint_url(
            self.api_base,
            f"/models/{urllib.parse.quote(clean_model, safe='')}:predictLongRunning",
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
        task_id = _pick_valid_id(payload.get("name")) or self._extract_task_id_any(payload)
        if task_id:
            self._record_task_meta(task_id, dialect="gemini_veo", response_family="gemini_veo")
        return task_id

    def _save_immediate_video_bytes(self, data: bytes) -> Path:
        if not data:
            raise CloudAPIError("对话视频接口返回了空的视频数据。", category="relay")
        if len(data) > MAX_VIDEO_DOWNLOAD_BYTES:
            raise CloudAPIError("对话视频接口返回的视频数据超出安全体积上限。", category="relay")
        target_dir = self._get_inline_video_dir()
        dst = target_dir / f"chatvid_{uuid.uuid4().hex[:12]}.mp4"
        tmp_p, fd = _open_exclusive_temp_file(target_dir, f".{dst.name}.", ".part")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            if _is_link_or_junction(dst):
                raise RuntimeError("临时视频目标路径为符号链接，已拒绝覆盖。")
            os.replace(tmp_p, dst)
        finally:
            if not _is_link_or_junction(tmp_p):
                tmp_p.unlink(missing_ok=True)
        return dst

    def _stream_immediate_video_to_file(self, first_bytes: bytes, chunk_iter: Iterable[bytes], resp: Any) -> Path:
        if not first_bytes:
            raise CloudAPIError("对话视频接口返回了空的视频数据。", category="relay")
        target_dir = self._get_inline_video_dir()
        dst = target_dir / f"chatvid_{uuid.uuid4().hex[:12]}.mp4"
        tmp_p, fd = _open_exclusive_temp_file(target_dir, f".{dst.name}.", ".part")
        total = 0
        try:
            with os.fdopen(fd, "wb") as fh:
                total += len(first_bytes)
                if total > MAX_VIDEO_DOWNLOAD_BYTES:
                    cloud_http.CancellableRequestScope._force_close(resp)
                    raise CloudAPIError("对话视频接口返回的视频数据超出安全体积上限。", category="relay")
                fh.write(first_bytes)
                for chunk in chunk_iter:
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_VIDEO_DOWNLOAD_BYTES:
                        cloud_http.CancellableRequestScope._force_close(resp)
                        raise CloudAPIError("对话视频接口返回的视频数据超出安全体积上限。", category="relay")
                    fh.write(chunk)
            if total <= 0:
                raise CloudAPIError("对话视频接口返回了空的视频数据。", category="relay")
            if _is_link_or_junction(dst):
                raise RuntimeError("临时视频目标路径为符号链接，已拒绝覆盖。")
            os.replace(tmp_p, dst)
        finally:
            if not _is_link_or_junction(tmp_p):
                tmp_p.unlink(missing_ok=True)
        return dst

    def _submit_chat_video(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        mode = req.mode.lower()
        content: list[dict[str, Any]] = [{"type": "text", "text": req.prompt.strip()}]
        if mode != "t2v":
            # Pass first_frame, last_frame & ALL ref_images gated strictly by mode (VID-08 / R1-111)
            imgs: list[Path] = []
            if mode in ("i2v", "fl2v") and req.first_frame:
                imgs.append(req.first_frame)
            if mode == "fl2v" and req.last_frame:
                imgs.append(req.last_frame)
            if mode == "r2v":
                for rp in req.ref_images:
                    if rp and rp not in imgs:
                        imgs.append(rp)
            for p in imgs:
                content.append({"type": "image_url", "image_url": {"url": prepare_video_init_image_b64(p)}})
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "stream": True,
        }
        headers, params = self._dialect_auth(model, "chat_video")
        url = cloud_http.build_endpoint_url(self.api_base, "/v1/chat/completions", exact_url=self.exact_url)
        req_headers = {**headers, "Content-Type": "application/json"}
        req_headers.setdefault("User-Agent", cloud_http.DEFAULT_USER_AGENT)

        is_request_raw_patched = (
            "_request_raw" in getattr(self, "__dict__", {})
            or type(self)._request_raw is not BaseCloudVideoAdapter._request_raw
        )

        allow_loopback = self._allow_loopback()
        if is_request_raw_patched:
            def _open_stream() -> Any:
                return contextlib.nullcontext(
                    self._request_raw(
                        "POST",
                        url,
                        headers=req_headers,
                        params=params or None,
                        json=body,
                        timeout=180.0,
                        cancel_event=cancel_event,
                    )
                )
        else:
            safe_ips, block_reason = _resolve_video_targets(
                url,
                allow_loopback=allow_loopback,
                allow_private_lan=self.allow_private_lan,
            )
            if not safe_ips:
                if block_reason in _DNS_FAILED_REASONS:
                    raise CloudAPIError(
                        normalize_video_error(f"{self.provider_id} {block_reason}", self.provider_id, api_key=self._active_api_key()),
                        category="network",
                        status_code=0,
                        retryable=True,
                    )
                raise RuntimeError("视频接口地址未通过安全校验（已拦截非法或内网地址）。")

            def _open_stream() -> Any:
                return _safe_http_stream(
                    "POST",
                    url,
                    pinned_ip=safe_ips[0],
                    headers=req_headers,
                    params=params or None,
                    json=body,
                    timeout=180.0,
                    allow_loopback=allow_loopback,
                    allow_private_lan=self.allow_private_lan,
                    cancel_event=cancel_event,
                )

        try:
            with _open_stream() as resp:
                resp_hdrs = _safe_resp_headers(resp)
                if 300 <= resp.status_code < 400:
                    loc = _header_ci(resp_hdrs, "location")
                    hint = f"（目标：{redact_text(loc)[:80]}）" if loc else ""
                    raise CloudAPIError(
                        f"{self.provider_id} 接口发生重定向（HTTP {resp.status_code}）{hint}，请直接使用最终接口地址。",
                        category="network",
                        status_code=resp.status_code,
                        trace_ids=cloud_http.extract_trace_ids(resp_hdrs, None),
                    )
                if resp.status_code >= 400:
                    payload = _parse_json_safe(resp)
                    err_msg = _extract_error_message(payload, resp.status_code)
                    raw_code = ""
                    if isinstance(payload.get("error"), dict):
                        raw_code = str(payload["error"].get("code") or payload["error"].get("type") or "")
                    raw_code = raw_code or str(payload.get("code") or "")
                    cat, ret = cloud_http._classify_error_category(resp.status_code, err_msg, raw_code=raw_code)
                    raise CloudAPIError(
                        normalize_video_error(err_msg, self.provider_id, resp.status_code, self._active_api_key()),
                        category=cat,
                        status_code=resp.status_code,
                        trace_ids=cloud_http.extract_trace_ids(resp_hdrs, payload),
                        retryable=ret,
                    )

                ctype = _header_ci(resp_hdrs, "content-type")
                ctype_low = ctype.split(";", 1)[0].strip().lower()
                enc_raw = _header_ci(resp_hdrs, "content-encoding").strip().lower()
                is_uncompressed = (not enc_raw) or (enc_raw == "identity")

                # Check header-level WAF/safety traps (cf-mitigated / finish-reason) before reading body
                if (
                    _header_ci(resp_hdrs, "cf-mitigated")
                    or _header_ci(resp_hdrs, "finish-reason")
                    or _header_ci(resp_hdrs, "x-finish-reason")
                ):
                    hdr_emb = cloud_http.detect_embedded_error(resp.status_code, resp_hdrs, "", None)
                    if hdr_emb:
                        raise CloudAPIError(
                            normalize_video_error(str(hdr_emb["message"]), self.provider_id, resp.status_code, self._active_api_key()),
                            category=str(hdr_emb.get("category") or "relay"),
                            status_code=resp.status_code,
                            trace_ids=cloud_http.extract_trace_ids(resp_hdrs, None),
                            retryable=bool(hdr_emb.get("retryable")),
                        )

                is_binary_candidate = (
                    is_uncompressed
                    and not is_request_raw_patched
                    and (ctype_low.startswith("video/") or ctype_low in ("", "application/octet-stream", "binary/octet-stream"))
                )
                raw_bytes: bytes
                if is_binary_candidate:
                    chunk_iter = cloud_http._iter_raw_chunks(
                        resp,
                        chunk_size=65536,
                        idle_timeout=180.0,
                        wall_timeout=_DOWNLOAD_WALL_TIMEOUT_SEC,
                        cancel_event=cancel_event,
                    )
                    peek_buf = bytearray()
                    for ch in chunk_iter:
                        if not ch:
                            continue
                        peek_buf.extend(ch)
                        if len(peek_buf) >= 128:
                            break
                    peek_bytes = bytes(peek_buf)
                    peek_kind = cloud_parsers.sniff_magic_bytes(peek_bytes[:128])
                    if peek_kind in ("mp4", "webm", "mkv"):
                        saved_path = self._stream_immediate_video_to_file(peek_bytes, chunk_iter, resp)
                        synth_tid = f"chatvid-{uuid.uuid4().hex[:10]}"
                        self._record_task_meta(
                            synth_tid,
                            dialect="chat_video",
                            response_family="chat_video_inline",
                            immediate_file_path=str(saved_path),
                            resumable=False,
                        )
                        return synth_tid
                    non_vid_limit = cloud_http.DEFAULT_MAX_DECOMPRESSED_BYTES
                    if len(peek_buf) > non_vid_limit:
                        cloud_http.CancellableRequestScope._force_close(resp)
                        raise RuntimeError(f"响应体积超出安全上限（{max(1, non_vid_limit // (1024 * 1024))} MB）。")
                    for ch in chunk_iter:
                        if not ch:
                            continue
                        if len(peek_buf) + len(ch) > non_vid_limit:
                            cloud_http.CancellableRequestScope._force_close(resp)
                            raise RuntimeError(f"响应体积超出安全上限（{max(1, non_vid_limit // (1024 * 1024))} MB）。")
                        peek_buf.extend(ch)
                    raw_bytes = bytes(peek_buf)
                else:
                    raw_bytes = cloud_http.decode_response_content(
                        resp,
                        max_decompressed_bytes=cloud_http.DEFAULT_MAX_DECOMPRESSED_BYTES,
                        idle_timeout=180.0,
                        wall_timeout=360.0,
                        cancel_event=cancel_event,
                    )
        except requests.exceptions.ReadTimeout as rt_exc:
            raise CloudAPIError(
                f"等待 {self.provider_id} 响应超时，结果未知（任务可能已提交并计费），为避免重复扣费未自动重发，请先核对平台记录。",
                category="timeout",
                retryable=False,
                billed_or_submitted=True,
            ) from rt_exc
        except TimeoutError as to_exc:
            raise CloudAPIError(
                f"等待 {self.provider_id} 响应超时，结果未知（任务可能已提交并计费），为避免重复扣费未自动重发，请先核对平台记录。",
                category="timeout",
                retryable=False,
                billed_or_submitted=True,
            ) from to_exc
        except requests.exceptions.ConnectTimeout as ct_exc:
            raise CloudAPIError(
                normalize_video_error(ct_exc, self.provider_id, api_key=self._active_api_key()),
                category="network",
                retryable=True,
            ) from ct_exc
        except _RETRYABLE_NETWORK_EXCEPTIONS as net_exc:
            if not _is_pre_connect_network_error(net_exc):
                raise CloudAPIError(
                    f"向 {self.provider_id} 提交后连接中断，结果未知（任务可能已提交并计费），为避免重复扣费未自动重发，请先核对平台记录。",
                    category="network",
                    retryable=False,
                    billed_or_submitted=True,
                ) from net_exc
            raise CloudAPIError(
                normalize_video_error(net_exc, self.provider_id, api_key=self._active_api_key()),
                category="network",
                retryable=True,
            ) from net_exc
        except requests.RequestException as exc:
            raise CloudAPIError(
                normalize_video_error(exc, self.provider_id, api_key=self._active_api_key()),
                category="network",
            ) from exc

        sniff_kind = cloud_parsers.sniff_magic_bytes(raw_bytes[:128])

        # Direct binary video response gated strictly on magic bytes (never Content-Type alone, R1-102)
        if sniff_kind in ("mp4", "webm", "mkv"):
            saved_path = self._save_immediate_video_bytes(raw_bytes)
            synth_tid = f"chatvid-{uuid.uuid4().hex[:10]}"
            self._record_task_meta(
                synth_tid,
                dialect="chat_video",
                response_family="chat_video_inline",
                immediate_file_path=str(saved_path),
                resumable=False,
            )
            return synth_tid

        if len(raw_bytes) > cloud_http.DEFAULT_MAX_DECOMPRESSED_BYTES:
            limit_mb = max(1, cloud_http.DEFAULT_MAX_DECOMPRESSED_BYTES // (1024 * 1024))
            raise RuntimeError(f"响应体积超出安全上限（{limit_mb} MB）。")

        # Run embedded-error detection on ALL non-video responses (HTML/WAF, XML, HTTP 200 JSON, error headers; R1-101)
        head_txt = cloud_http.decode_bytes_with_charset(raw_bytes[:4096], ctype)
        parsed_json: dict[str, Any] | None = None
        if sniff_kind == "json" or "json" in ctype_low or head_txt.lstrip().startswith("{"):
            try:
                full_txt = cloud_http.decode_bytes_with_charset(raw_bytes, ctype)
                loaded = cloud_parsers.unwrap_nested_json(json.loads(full_txt), max_depth=3)
                if isinstance(loaded, dict):
                    parsed_json = loaded
            except Exception:
                parsed_json = None

        embedded = cloud_http.detect_embedded_error(resp.status_code, resp_hdrs, head_txt, parsed_json)
        if embedded:
            raise CloudAPIError(
                normalize_video_error(str(embedded["message"]), self.provider_id, resp.status_code, self._active_api_key()),
                category=str(embedded.get("category") or "relay"),
                status_code=resp.status_code,
                trace_ids=cloud_http.extract_trace_ids(resp_hdrs, parsed_json),
                retryable=bool(embedded.get("retryable")),
            )

        if ctype_low == "text/html" or sniff_kind in ("html", "svg", "xml"):
            raise CloudAPIError(
                normalize_video_error("接口返回了网页而非视频数据", self.provider_id, resp.status_code, self._active_api_key()),
                category="network",
                status_code=resp.status_code,
                trace_ids=cloud_http.extract_trace_ids(resp_hdrs, parsed_json),
            )

        extracted = cloud_parsers.extract_media_candidates(
            raw_bytes,
            ctype,
            resp_hdrs,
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
                self._record_task_meta(
                    synth_tid,
                    dialect="chat_video",
                    response_family="chat_video_url",
                    immediate_url=str(it["url"]),
                    resumable=True,
                )
                return synth_tid
            if isinstance(it.get("bytes"), (bytes, bytearray)) and it["bytes"]:
                saved_path = self._save_immediate_video_bytes(bytes(it["bytes"]))
                synth_tid = f"chatvid-{uuid.uuid4().hex[:10]}"
                self._record_task_meta(
                    synth_tid,
                    dialect="chat_video",
                    response_family="chat_video_inline",
                    immediate_file_path=str(saved_path),
                    resumable=False,
                )
                return synth_tid
            if it.get("data_uri"):
                d_bytes = cloud_parsers.decode_wild_base64(
                    str(it["data_uri"]),
                    max_decoded_bytes=MAX_VIDEO_DOWNLOAD_BYTES,
                )
                if d_bytes:
                    saved_path = self._save_immediate_video_bytes(d_bytes)
                    synth_tid = f"chatvid-{uuid.uuid4().hex[:10]}"
                    self._record_task_meta(
                        synth_tid,
                        dialect="chat_video",
                        response_family="chat_video_inline",
                        immediate_file_path=str(saved_path),
                        resumable=False,
                    )
                    return synth_tid
        cand_tid = str(extracted.get("task_id") or "").strip()
        # NEVER treat OpenAI chat completion ID (`chatcmpl-*`) as an async video task ID!
        if cand_tid and not cand_tid.lower().startswith("chatcmpl-"):
            self._record_task_meta(cand_tid, dialect="newapi_video", response_family="newapi_video")
            return cand_tid
        if extracted.get("errors"):
            raise CloudAPIError(
                normalize_video_error("; ".join(str(e) for e in extracted["errors"]), self.provider_id, resp.status_code, self._active_api_key()),
                category="relay",
                status_code=resp.status_code,
            )
        raise CloudAPIError("对话视频接口未返回可下载的视频链接或任务编号。", category="relay")

    def _submit_duomi_video(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        mode = req.mode.lower()
        if mode == "fl2v" and req.last_frame is not None:
            raise ValueError("当前多米视频方言暂不支持尾帧控制（首尾帧模式），请改用图生视频或切换其他平台。")
        ref_for_ratio = (req.first_frame if mode in ("i2v", "fl2v") else None) or (
            req.ref_images[0] if mode == "r2v" and req.ref_images else None
        )
        body: dict[str, Any] = {
            "model": model,
            "prompt": req.prompt.strip(),
            "duration": int(req.duration_sec),
            "aspect_ratio": _infer_concrete_ratio(ref_for_ratio, req.ratio),
        }
        if mode in ("i2v", "fl2v") and req.first_frame:
            body["image"] = prepare_video_init_image_b64(req.first_frame)
        elif mode == "r2v" and req.ref_images:
            # Pass all reference images in r2v mode instead of dropping them (VID-08)
            encoded_refs = [prepare_video_init_image_b64(p) for p in req.ref_images]
            body["image"] = encoded_refs[0]
            if len(encoded_refs) > 1:
                body["images"] = encoded_refs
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
            self._record_task_meta(task_id, dialect="duomi_video", response_family="duomi_video")
        return task_id

    def _submit_suchuang_video(self, req: VideoGenRequest, model: str, *, cancel_event: threading.Event | None = None) -> str:
        mode = req.mode.lower()
        if mode == "fl2v" and req.last_frame is not None:
            raise ValueError("当前速创视频方言暂不支持尾帧控制（首尾帧模式），请改用图生视频或切换其他平台。")
        ref_for_ratio = (req.first_frame if mode in ("i2v", "fl2v") else None) or (
            req.ref_images[0] if mode == "r2v" and req.ref_images else None
        )
        form_data: dict[str, str] = {
            "model": model,
            "prompt": req.prompt.strip(),
            "duration": str(int(req.duration_sec)),
            "aspectRatio": _infer_concrete_ratio(ref_for_ratio, req.ratio),
        }
        if mode in ("i2v", "fl2v") and req.first_frame:
            form_data["img"] = prepare_video_init_image_b64(req.first_frame)
        elif mode == "r2v" and req.ref_images:
            # Pass all reference images in r2v mode instead of dropping them (VID-08)
            encoded_refs = [prepare_video_init_image_b64(p) for p in req.ref_images]
            form_data["img"] = encoded_refs[0]
            if len(encoded_refs) > 1:
                form_data["referenceImages"] = json.dumps(encoded_refs)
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
            self._record_task_meta(task_id, dialect="suchuang_video", response_family="suchuang_video")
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
        # 1. Explicit high-confidence top-level video URL fields (check generic "url" only after vendor fields)
        for k in ("video_url", "download_url"):
            v = payload.get(k)
            if isinstance(v, str) and v.strip().startswith(("http://", "https://", "/")):
                return v.strip()
        # 2. Vendor-specific nested fields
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
            for k in ("video_url", "download_url", "result_url"):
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
        if isinstance(results, list) and results and isinstance(results[0], dict):
            u = results[0].get("url")
            if isinstance(u, str) and u.strip().startswith(("http://", "https://", "/")):
                return u.strip()
        # 3. Generic "url" fallback only after vendor-specific fields (R1-113)
        if isinstance(data_node, dict):
            v = data_node.get("url")
            if isinstance(v, str) and v.strip().startswith(("http://", "https://", "/")):
                return v.strip()
        v = payload.get("url")
        if isinstance(v, str) and v.strip().startswith(("http://", "https://", "/")):
            return v.strip()
        # 4. Universal S0-S6 / P0-P7 fallback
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
            meta_entry = dict(self._task_meta_store.get(task_id) or {})
            imm_url = self._immediate_urls.get(task_id) or str(meta_entry.get("immediate_url") or "")
            imm_file = str(meta_entry.get("immediate_file_path") or "")
        imm_path = self._safe_inline_video_path(imm_file)
        if imm_url or (imm_path is not None and imm_path.is_file()):
            return VideoPollResult(status="succeeded", video_url=imm_url, trace_ids={"body_task_id": task_id})

        meta = meta_entry
        dialect = str(meta.get("dialect") or self._effective_dialect(model))
        headers, params = self._dialect_auth(model, dialect)
        quoted_tid = (
            ""
            if dialect in ("grsai_video", "gemini_veo", "suchuang_video")
            else urllib.parse.quote(_validate_path_segment(task_id, "任务编号"), safe="")
        )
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
                max_retries=3,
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
                max_retries=3,
                allow_404_grace_sec=grace_sec,
                started_at=started_at,
                raise_transient_on_exhaust=True,
                cancel_event=cancel_event,
                deadline=deadline,
            )
        elif dialect == "gemini_veo":
            # Strictly validate & quote Veo operation path against traversal / query / fragment injection (VID-10)
            op_path = _validate_and_quote_veo_operation(task_id)
            poll_url = self._build_dialect_poll_url(f"/{op_path}")
            _, raw_payload = self._request_json_with_retry(
                "GET",
                poll_url,
                headers=headers,
                params=params or None,
                timeout=30.0,
                max_retries=3,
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
                max_retries=3,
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
                max_retries=3,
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
                max_retries=3,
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
                max_retries=3,
                allow_404_grace_sec=grace_sec,
                started_at=started_at,
                raise_transient_on_exhaust=True,
                cancel_event=cancel_event,
                deadline=deadline,
            )

        payload = cloud_parsers.unwrap_nested_json(raw_payload, max_depth=3)
        if not isinstance(payload, dict):
            payload = {"data": payload}

        # Check Gemini Veo safety filter reasons / filtered count
        resp_node = payload.get("response") if isinstance(payload.get("response"), dict) else {}
        gvr = resp_node.get("generateVideoResponse") if isinstance(resp_node.get("generateVideoResponse"), dict) else resp_node
        rai_reasons = gvr.get("raiMediaFilteredReasons") or payload.get("raiMediaFilteredReasons")
        rai_count_raw = gvr.get("raiMediaFilteredCount")
        if rai_count_raw is None:
            rai_count_raw = payload.get("raiMediaFilteredCount")
        rai_count = 0
        if (
            not isinstance(rai_count_raw, bool)
            and rai_count_raw is not None
            and not (isinstance(rai_count_raw, float) and not math.isfinite(rai_count_raw))
        ):
            try:
                rai_count = int(rai_count_raw)
            except (TypeError, ValueError, OverflowError):
                rai_count = 0
        if (rai_reasons or rai_count > 0) and not self._extract_video_url_from_payload(payload):
            detail = f"：{rai_reasons}" if rai_reasons else f"（已过滤 {rai_count} 条结果）"
            return VideoPollResult(
                status="moderated",
                error_message=f"平台内容安全策略拦截了视频生成{detail}",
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

        # Google Veo protobuf JSON may omit default `done: false` while an operation is still running.
        if (
            dialect == "gemini_veo"
            and raw_status is None
            and payload.get("done") is None
            and not payload.get("error")
            and not payload.get("response")
            and isinstance(payload.get("name"), str)
            and payload["name"].strip()
        ):
            return VideoPollResult(status="running", raw=payload)

        numeric_domain = "duomiapi" if dialect == "duomi_video" else ("cn_generic" if dialect == "suchuang_video" else "")
        extracted_url_hint = self._extract_video_url_from_payload(payload)
        norm_status, is_unknown = _normalize_video_poll_status(
            raw_status,
            payload,
            numeric_domain=numeric_domain,
            extra_video_url=extracted_url_hint,
        )

        if norm_status == "succeeded":
            direct_url = extracted_url_hint
            if not direct_url and dialect == "openai_videos":
                direct_url = self._build_dialect_poll_url(f"/v1/videos/{quoted_tid}/content", append_tid=f"{quoted_tid}/content")
            return VideoPollResult(status="succeeded", video_url=direct_url, raw=payload)
        if norm_status in ("failed", "moderated"):
            msg = ""
            for node in (data_node, task_node, out_node, payload):
                if not isinstance(node, dict):
                    continue
                raw_e = node.get("error")
                if isinstance(raw_e, dict):
                    m = raw_e.get("message") or raw_e.get("status")
                    if m is not None and str(m).strip():
                        msg = str(m).strip()
                        break
                    if raw_e.get("code") is not None and str(raw_e.get("code")).strip():
                        msg = f"错误码 {raw_e['code']}"
                        break
                elif isinstance(raw_e, str) and raw_e.strip():
                    msg = raw_e.strip()
                    break
            if not msg:
                for node in (data_node, task_node, out_node, payload):
                    if not isinstance(node, dict):
                        continue
                    for k in ("task_status_msg", "fail_reason", "error_message"):
                        v = node.get(k)
                        if isinstance(v, str) and v.strip():
                            msg = v.strip()
                            break
                    if msg:
                        break
            if not msg:
                for node in (data_node, task_node, out_node, payload):
                    if not isinstance(node, dict):
                        continue
                    v = node.get("message")
                    if isinstance(v, str) and v.strip():
                        msg = v.strip()
                        break
            if not msg:
                msg = str(raw_status or "生成失败")
            return VideoPollResult(status=norm_status, error_message=msg, raw=payload)
        if norm_status == "cancelled":
            return VideoPollResult(status="cancelled", raw=payload)

        prog = payload.get("progress") if payload.get("progress") is not None else data_node.get("progress")
        prog_int: int | None = None
        if not isinstance(prog, bool) and isinstance(prog, (int, float)) and math.isfinite(prog):
            prog_int = max(0, min(100, int(prog)))
        elif isinstance(prog, str):
            # Parse string progress like "45%" or "45.5" (VID-21)
            m_prog = _PROGRESS_STR_RE.match(prog)
            if m_prog:
                val = float(m_prog.group(1))
                if math.isfinite(val):
                    prog_int = max(0, min(100, int(val)))
        if norm_status == "queued":
            return VideoPollResult(status="queued", progress_pct=prog_int, raw=payload)
        return VideoPollResult(status="running", progress_pct=prog_int, raw=payload, unknown_raw_status=is_unknown)

    @staticmethod
    def _join_api_base_relative(api_base: str, rel_url: str) -> str:
        if not rel_url:
            return rel_url
        if rel_url.lower().startswith(("http://", "https://")):
            sp_rel = urllib.parse.urlsplit(rel_url)
            return urllib.parse.urlunsplit(
                (sp_rel.scheme.lower(), sp_rel.netloc, sp_rel.path, sp_rel.query, sp_rel.fragment)
            )
        sp = urllib.parse.urlsplit(api_base)
        base_dir = urllib.parse.urlunsplit((sp.scheme, sp.netloc, sp.path.rstrip("/") + "/", "", ""))
        return urllib.parse.urljoin(base_dir, rel_url)

    def resolve_download_url(
        self,
        poll_res: VideoPollResult,
        model: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> str:
        url = (poll_res.video_url or "").strip()
        if not url:
            return ""
        eff_model = (model or self.default_model).strip()
        resolved_url = self._join_api_base_relative(self.api_base, url)
        # Preserve query_key auth parameters on same-origin downloads without re-encoding signed params (VID-16)
        if _origin_key(resolved_url) == _origin_key(self.api_base):
            _, params = self._dialect_auth(eff_model, self._effective_dialect(eff_model))
            if params:
                sp = urllib.parse.urlsplit(resolved_url)
                existing_keys = {k.lower() for k, _ in urllib.parse.parse_qsl(sp.query, keep_blank_values=True)}
                add_params = [(pk, pv) for pk, pv in params.items() if pk.lower() not in existing_keys and pv]
                if add_params:
                    extra_q = urllib.parse.urlencode(add_params)
                    new_query = f"{sp.query}&{extra_q}" if sp.query else extra_q
                    resolved_url = urllib.parse.urlunsplit(
                        (sp.scheme, sp.netloc, sp.path, new_query, sp.fragment)
                    )
        return resolved_url

    def get_download_headers(self, video_url: str, model: str = "") -> dict[str, str]:
        eff_model = (model or self.default_model).strip()
        resolved_url = self._join_api_base_relative(self.api_base, video_url) if video_url else video_url
        if _origin_key(resolved_url) == _origin_key(self.api_base):
            hdrs, _ = self._dialect_auth(eff_model, self._effective_dialect(eff_model))
            return hdrs
        parsed_vu = urllib.parse.urlparse(resolved_url)
        host = (parsed_vu.hostname or "").strip().rstrip(".").lower()
        parsed_base = urllib.parse.urlparse(self.api_base)
        base_host = (parsed_base.hostname or "").strip().rstrip(".").lower()
        try:
            vu_port = parsed_vu.port
            base_port = parsed_base.port
        except ValueError:
            return {}
        # Only attach x-goog-api-key when BOTH api_base and download URL are official Gemini API host
        # on standard HTTPS port 443 and auth_mode != "none", preventing third-party relay or cross-port leaks (VID-10).
        if (
            self._effective_dialect(eff_model) == "gemini_veo"
            and self.auth_mode != "none"
            and parsed_base.scheme.lower() == "https"
            and base_host == "generativelanguage.googleapis.com"
            and base_port in (None, 443)
            and parsed_vu.scheme.lower() == "https"
            and host == "generativelanguage.googleapis.com"
            and vu_port in (None, 443)
        ):
            active_key = self._active_api_key()
            return {"x-goog-api-key": active_key} if active_key else {}
        return {}

    def test_connection(self) -> dict[str, Any]:
        model = self._effective_model()
        try:
            self._validate_base_and_key()
            dialect = self._effective_dialect(model)
            if dialect == "kling_video" and ("|" in self._active_api_key() or ":" in self._active_api_key()):
                cloud_http.generate_kling_jwt(self._active_api_key())
            headers, params = self._dialect_auth(model, dialect)
            # Derive /v1/models probe from base prefix instead of GET-ing a POST-only exact_url endpoint (VID-09 / VID-11)
            probe_url = (
                self._build_dialect_poll_url("/v1/models")
                if self.exact_url
                else cloud_http.build_endpoint_url(self.api_base, "/models", exact_url=False)
            )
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
                has_models_shape = (
                    isinstance(payload.get("data"), list)
                    or isinstance(payload.get("models"), list)
                    or payload.get("object") == "list"
                )
                if has_models_shape:
                    return {"ok": True, "provider": self.provider_id, "model": model, "message": "OpenAI 兼容视频接口连通正常。"}
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "message": "视频接口返回的模型列表格式不符合预期，请检查基础地址是否正确。",
                }
            if code == 404 and dialect != "openai_videos":
                # Do NOT report ok=True when key validity was never verified (VID-09)
                return {
                    "ok": False,
                    "provider": self.provider_id,
                    "model": model,
                    "reachable": True,
                    "verified_key": False,
                    "message": f"接口域名可访问，但未提供 /models 列表（{dialect}），未能验证密钥有效性，请发起短时长任务确认。",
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


def _mask_key_for_receipt(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return f"{s[:2]}****" if len(s) >= 2 else "****"
    return f"{s[:4]}…{s[-4:]}"


def test_video_connection(
    settings: dict[str, Any],
    *,
    catalog: dict[str, Any] | None = None,
    check_all_keys: bool = False,
) -> dict[str, Any]:
    try:
        cfg = dict(settings or {})
        raw_pool = str(cfg.get("video_api_key") or "")
        pool_mode = str(cfg.get("video_key_pool_mode") or "client_rotate").strip().lower()
        keys = cloud_http.split_key_pool(raw_pool, pool_mode) if raw_pool else []
        if check_all_keys and len(keys) >= 2:
            max_probe = 20
            to_probe = keys[:max_probe]
            key_results: list[dict[str, Any]] = []
            ok_count = 0
            for idx, single_key in enumerate(to_probe):
                one_cfg = dict(cfg)
                one_cfg["video_api_key"] = single_key
                one_res = create_video_backend(one_cfg, catalog=catalog).test_connection()
                one_ok = bool(one_res.get("ok"))
                if one_ok:
                    ok_count += 1
                key_results.append(
                    {
                        "index": idx,
                        "key_masked": _mask_key_for_receipt(single_key),
                        "ok": one_ok,
                        "message": str(one_res.get("message") or ""),
                    }
                )
            cap_note = f"（密钥共 {len(keys)} 把，已检测前 {max_probe} 把）" if len(keys) > max_probe else ""
            summary_msg = f"逐把测活完成：{ok_count}/{len(to_probe)} 把可用{cap_note}"
            first_ok = next((r for r in key_results if r["ok"]), None)
            return {
                "ok": ok_count > 0,
                "provider": str(cfg.get("video_provider") or ""),
                "model": str(cfg.get("video_model") or ""),
                "message": summary_msg if first_ok else f"{summary_msg}；首个错误：{key_results[0]['message']}",
                "key_results": key_results,
            }
        adapter = create_video_backend(cfg, catalog=catalog)
        res = adapter.test_connection()
        if keys and "key_results" not in res:
            res["key_results"] = [
                {
                    "index": 0,
                    "key_masked": _mask_key_for_receipt(keys[0]),
                    "ok": bool(res.get("ok")),
                    "message": str(res.get("message") or ""),
                }
            ]
        return res
    except Exception as exc:
        provider_id = str((settings or {}).get("video_provider") or "")
        api_key = str((settings or {}).get("video_api_key") or "")
        return {
            "ok": False,
            "provider": provider_id,
            "model": str((settings or {}).get("video_model") or ""),
            "message": normalize_video_error(exc, provider_id, api_key=api_key),
        }
