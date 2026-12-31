"""Naiwa Studio V2 HTTP Server & Streaming Multi-Image Job Manager."""

from __future__ import annotations

import base64
import binascii
import concurrent.futures
import contextlib
import copy
import errno
import inspect
import io
import json
import logging
import math
import mimetypes
import os
import platform
import queue
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import zipfile
from email.parser import BytesParser
from email.policy import default as email_default_policy
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from app import APP_VERSION
from app.backends import (
    CloudAPIError,
    CloudRefBackend,
    LocalQwenBackend,
    LocalSDCppBackend,
    check_sdcpp_vram_advisory,
    check_sdcpp_vram_preflight,
)
from app.captioner import is_caption_active, normalize_caption_config
from app.cloud_http import extract_url_query_secrets, is_cloud_key_optional, is_video_key_optional, preview_endpoint_url
from app.cloud_import import parse_cloud_import_text
from app.fs_utils import atomic_write_text, probe_dir_writable, unlink_file_with_retry
from app.logging_setup import redact_text, register_secret, scrub_home_dir, setup_logging, shutdown_logging
from app.presets_loader import PresetBundle, load_presets
from app.process_registry import get_global_process_registry, terminate_process_tree
from app.prompt_compiler import CompileRequest, compile_generation_tasks, compile_video_prompt, enhance_scene_prompt
from app.runtime_paths import (
    SingleInstanceLock,
    get_app_dir,
    is_extended_local_path,
    is_frozen,
    is_portable_mode,
    is_unc_path,
    read_storage_pointer,
    resolve_works_dir_info,
    strip_path_quotes,
    write_storage_pointer,
)
from app import setup_manager as _setup_manager
from app.setup_manager import (
    VALID_LOCAL_BACKEND_MODES,
    VALID_SDCPP_VRAM_OPTIONS,
    LocalSetupRunner,
    check_dangerous_target_dir,
    describe_models_dir_error,
    describe_qil_path_error,
    describe_sdcpp_path_error,
    find_qil_executable,
    inspect_environment,
    normalize_qil_path_input,
    normalize_sdcpp_path_input,
    test_cloud_connection,
)
from app.storage import (
    StudioStorage,
    WorkStateConflictError,
    _is_masked_secret_placeholder,
    _restore_masked_url_query_secrets,
    _same_cloud_credential_scope,
    _sanitize_custom_headers_setting,
    _sanitize_display_filename,
)
from app.update_check import check_latest_release
from app.video_backends import (
    OpenAIVideoAdapter,
    VALID_VIDEO_DIALECTS,
    VALID_VIDEO_MODES,
    VideoGenRequest,
    VideoGenResult,
    _AppShutdownPause,
    create_video_backend,
    find_video_model_spec,
    test_video_connection,
)
from app.video_transcoder import (
    clip_mp4_to_gif,
    ensure_webview_playable_mp4,
    extract_poster_png,
    find_ffmpeg_executable,
    probe_video_info,
    remux_hls_to_mp4,
    transcode_mp4_to_gif,
)


_log = logging.getLogger("naiwa.server")

_ENV_CACHE_TTL_SEC = 20.0
_ENV_CACHE_MAX_ENTRIES = 64
_ENV_CACHE_LOCK = threading.Lock()
_ENV_CACHE: dict[tuple[str, str, tuple[Any, ...]], tuple[float, dict[str, Any]]] = {}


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


def _terminate_procs_parallel(
    procs: list[Any],
    *,
    grace_sec: float,
    deadline: float,
    prefix: str,
) -> None:
    """Terminate subprocess trees in parallel with safe sequential fallback during interpreter shutdown."""
    if not procs:
        return
    if len(procs) == 1 or sys.is_finalizing():
        for p in procs:
            terminate_process_tree(p, grace_sec=grace_sec)
        return
    try:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(len(procs), 8), thread_name_prefix=prefix
        ) as killer:
            futs = [killer.submit(terminate_process_tree, p, grace_sec=grace_sec) for p in procs]
            for fut in futs:
                try:
                    fut.result(timeout=max(0.2, deadline - time.monotonic() + 0.5))
                except Exception:
                    pass
    except (RuntimeError, OSError):
        pass
    for p in procs:
        poll_fn = getattr(p, "poll", None)
        alive = True
        if callable(poll_fn):
            try:
                alive = poll_fn() is None
            except Exception:
                alive = False
        if alive:
            terminate_process_tree(p, grace_sec=grace_sec)


def _env_settings_sig(settings: dict[str, Any]) -> tuple[Any, ...]:
    return (
        str(settings.get("local_backend_mode") or "auto").strip(),
        str(settings.get("local_qil_path") or "").strip(),
        str(settings.get("local_qil_runtime_dir") or "").strip(),
        str(settings.get("local_sdcpp_path") or "").strip(),
        str(settings.get("local_sdcpp_models_dir") or "").strip(),
        str(settings.get("local_sdcpp_vram_gb") or "auto").strip(),
        str(settings.get("local_endpoint") or "").strip(),
        str(settings.get("cloud_api_base") or "").strip(),
        bool(str(settings.get("cloud_api_key") or "").strip()),
        str(settings.get("cloud_model") or "").strip(),
        str(settings.get("cloud_protocol") or "auto").strip(),
        str(settings.get("cloud_auth_mode") or "auto").strip(),
        bool(settings.get("cloud_exact_url")),
        str(settings.get("ffmpeg_path") or "").strip(),
        str(settings.get("video_provider") or "").strip(),
        str(settings.get("video_api_base") or "").strip(),
        bool(str(settings.get("video_api_key") or "").strip()),
        str(settings.get("video_model") or "").strip(),
        str(settings.get("video_auth_mode") or "auto").strip(),
        bool(settings.get("allow_private_cloud_relay")),
    )


def _get_cached_environment(
    repo_root: Path,
    data_dir: Path,
    settings: dict[str, Any],
    *,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    eff_state = (state_dir or data_dir).resolve()
    key = (str(repo_root.resolve()), f"{data_dir.resolve()}|{eff_state}", _env_settings_sig(settings))
    now = time.monotonic()
    with _ENV_CACHE_LOCK:
        hit = _ENV_CACHE.get(key)
        if hit is not None and (now - hit[0]) < _ENV_CACHE_TTL_SEC:
            return copy.deepcopy(hit[1])
    fresh = inspect_environment(repo_root, settings, data_dir=data_dir, state_dir=eff_state)
    stored_at = time.monotonic()
    with _ENV_CACHE_LOCK:
        expired = [k for k, (ts, _) in _ENV_CACHE.items() if (stored_at - ts) >= _ENV_CACHE_TTL_SEC]
        for k in expired:
            _ENV_CACHE.pop(k, None)
        if len(_ENV_CACHE) >= _ENV_CACHE_MAX_ENTRIES and key not in _ENV_CACHE:
            oldest_key = min(_ENV_CACHE.items(), key=lambda item: item[1][0])[0]
            _ENV_CACHE.pop(oldest_key, None)
        _ENV_CACHE[key] = (stored_at, copy.deepcopy(fresh))
    return fresh


def invalidate_environment_cache(repo_root: Path | None = None, data_dir: Path | None = None) -> None:
    if repo_root is None and data_dir is None:
        with _ENV_CACHE_LOCK:
            _ENV_CACHE.clear()
        return
    repo_s = str(repo_root.resolve()) if repo_root is not None else None
    data_s = str(data_dir.resolve()) if data_dir is not None else None
    with _ENV_CACHE_LOCK:
        stale = [
            k for k in _ENV_CACHE
            if (repo_s is None or k[0] == repo_s)
            and (data_s is None or k[1] == data_s or k[1].startswith(f"{data_s}|"))
        ]
        for k in stale:
            _ENV_CACHE.pop(k, None)


def _create_local_backend(
    repo_root: Path,
    data_dir: Path,
    settings: dict[str, Any],
    presets: PresetBundle,
    tmp_dir: Path,
    *,
    state_dir: Path | None = None,
) -> Any:
    mode = str(settings.get("local_backend_mode") or "auto").strip()
    if mode == "qil":
        return LocalQwenBackend(settings, tmp_dir, presets=presets)
    if mode == "sdcpp":
        env_info = _get_cached_environment(repo_root, data_dir, settings, state_dir=state_dir)
        return LocalSDCppBackend(settings, tmp_dir, presets=presets, env_info=env_info)
    env_info = _get_cached_environment(repo_root, data_dir, settings, state_dir=state_dir)
    if env_info.get("effective_local_engine") == "sdcpp":
        return LocalSDCppBackend(settings, tmp_dir, presets=presets, env_info=env_info)
    return LocalQwenBackend(settings, tmp_dir, presets=presets)

VALID_CHANNELS = {"local_qwen", "cloud_ref"}
VALID_STYLE_MODES = {"world", "custom", "ref"}
VALID_CREATION_TYPES = {"scene", "sticker"}
MAX_RETAINED_TERMINAL_JOBS = 200
EXPLICIT_MIME_MAP: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".ico": "image/x-icon",
}
_FILE_STREAM_CHUNK_BYTES = 65536
_DIAG_MAX_LOG_BYTES = 5 * 1024 * 1024
_DIAG_MAX_LOG_FILES = 8
_DIAG_MAX_TOTAL_LOG_BYTES = 12 * 1024 * 1024
_STATIC_IMAGE_EXTS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_VALID_VIDEO_RATIOS: frozenset[str] = frozenset(
    {"adaptive", "16:9", "9:16", "1:1", "4:3", "3:4", "3:2", "2:3", "21:9"}
)
_STRICT_DIGITS_RE = re.compile(r"^[0-9]+$")
_CUSTOM_RESOLUTION_RE = re.compile(
    r"^(?:(?:360|480|512|540|720|768|960|1080|1440|2160)[pP]|[124][kK]|(\d{3,4})[xX](\d{3,4}))$"
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_RAW_HTML_OR_TB_RE = re.compile(r"(?:<!doctype|<html|<head|<body|traceback \(most recent call last\))", re.IGNORECASE)
_IMAGE_ENDPOINT_SUFFIXES: dict[str, str] = {
    "auto": "/v1/images/generations",
    "openai_generations": "/v1/images/generations",
    "openai_edits": "/v1/images/edits",
    "openai_chat": "/v1/chat/completions",
    "dashscope_image": "/api/v1/services/aigc/multimodal-generation/generation",
    "comfyui": "/prompt",
    "pollinations": "/image",
}
_VIDEO_PROVIDER_SUFFIXES: dict[str, str] = {
    "dashscope_wan": "/api/v1/services/aigc/video-generation/video-synthesis",
    "minimax_video": "/v2/video_generation",
    "volc_seedance": "/api/v3/contents/generations/tasks",
    "openai_video": "/v1/videos",
}
_VIDEO_DIALECT_SUFFIXES: dict[str, str] = {
    "openai_videos": "/v1/videos",
    "newapi_video": "/v1/video/generations",
    "chat_video": "/v1/chat/completions",
    "duomi_video": "/api/video/generate",
    "grsai_video": "/v1/video/generations",
    "suchuang_video": "/api/video/submit",
}


def _friendly_server_error(action: str = "处理请求") -> str:
    return f"{action}时遇到意外问题，请稍后重试；如持续出现，可在「设置 → 导出诊断包」中导出日志反馈。"


def _format_user_facing_exception(exc: Exception, fallback: str) -> str:
    raw = str(exc or "").strip()
    if not raw or _RAW_HTML_OR_TB_RE.search(raw):
        return fallback
    if isinstance(exc, (CloudAPIError, ValueError, RuntimeError)) and _CJK_RE.search(raw):
        return raw[:400]
    return fallback


def _replace_non_finite_floats(obj: Any, _found: list[bool] | None = None) -> Any:
    if isinstance(obj, float):
        if not math.isfinite(obj):
            if _found is not None:
                _found.append(True)
            return None
        return obj
    if isinstance(obj, list):
        return [_replace_non_finite_floats(x, _found) for x in obj]
    if isinstance(obj, dict):
        return {k: _replace_non_finite_floats(v, _found) for k, v in obj.items()}
    return obj


def _is_static_image_path(path: Path) -> bool:
    return path.suffix.lower() in _STATIC_IMAGE_EXTS


def _parse_finite_timestamp(raw: Any) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            val = float(s)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(val) or val <= 0.0:
        return None
    return val


def _parse_persisted_duration(raw: Any, default: int = 5) -> int | None:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            return default
        try:
            val = float(s)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(val) or val <= 0.0 or val > 300.0:
        return None
    return int(round(val))


def _validate_video_ratio(ratio: str, model_spec: dict[str, Any] | None) -> str:
    clean = ratio.strip()
    if clean not in _VALID_VIDEO_RATIOS:
        raise ValueError(f"不支持的视频画面比例：{clean}（可选：{', '.join(sorted(_VALID_VIDEO_RATIOS))}）")
    spec_ratios = (model_spec or {}).get("supported_ratios")
    if isinstance(spec_ratios, list) and spec_ratios:
        allowed = {str(r).strip() for r in spec_ratios if str(r).strip()}
        if allowed and clean not in allowed:
            raise ValueError(f"当前模型不支持画面比例 {clean}（可选：{', '.join(sorted(allowed))}）")
    return clean


def _validate_video_resolution(resolution: str, model_spec: dict[str, Any] | None, model: str) -> str:
    clean = resolution.strip()
    if not clean:
        raise ValueError("视频分辨率不能为空")
    spec_resols = (model_spec or {}).get("resolutions")
    if isinstance(spec_resols, list) and spec_resols:
        by_low = {str(r).strip().lower(): str(r).strip() for r in spec_resols if str(r).strip()}
        hit = by_low.get(clean.lower())
        if hit is None:
            raise ValueError(f"模型 {model} 不支持分辨率 {clean}（可选：{', '.join(by_low.values())}）")
        return hit
    m = _CUSTOM_RESOLUTION_RE.match(clean)
    if not m:
        raise ValueError(f"不支持的视频分辨率格式：{clean}（示例：480P、720P、1080P、1280x720）")
    if m.group(1) and m.group(2):
        w, h = int(m.group(1)), int(m.group(2))
        if not (128 <= w <= 4096 and 128 <= h <= 4096):
            raise ValueError(f"自定义视频分辨率宽高超出合理范围（128–4096）：{clean}")
    return clean


def _read_file_tail_utf8(path: Path, max_bytes: int = _DIAG_MAX_LOG_BYTES) -> str:
    size = path.stat().st_size
    if size <= max_bytes:
        return path.read_text(encoding="utf-8", errors="replace")
    with open(path, "rb") as fh:
        fh.seek(max(0, size - max_bytes))
        chunk = fh.read(max_bytes)
    prefix = f"...[日志文件较大（共 {size} 字节），已仅截取末尾 {max_bytes} 字节]...\n"
    return prefix + chunk.decode("utf-8", errors="replace")


def _callable_accepts_kwarg(fn: Callable[..., Any], kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if kwarg_name in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _resolve_caption_text_arg(body: dict[str, Any]) -> str:
    raw_cfg = body.get("captionConfig")
    if isinstance(raw_cfg, dict) and "text" in raw_cfg:
        return _parse_optional_str(raw_cfg.get("text"), "captionConfig.text", "")
    return _parse_optional_str(body.get("captionText"), "captionText", "")


def _resolve_endpoint_preview_suffix(
    mode: str,
    *,
    protocol: str = "",
    provider: str = "",
    dialect: str = "",
    model: str = "",
    task_mode: str = "i2v",
    endpoint_suffix: str = "",
    base_url: str = "",
    auth_mode: str = "",
    has_refs: bool = True,
    video_catalog: dict[str, Any] | None = None,
) -> str:
    explicit = endpoint_suffix.strip()
    if explicit:
        return explicit if explicit.startswith("/") else f"/{explicit}"
    safe_model = model.strip().strip("/")
    clean_base = base_url.strip()
    if clean_base.endswith("#") and clean_base != "#":
        clean_base = clean_base[:-1]
    if mode == "video":
        p_low = provider.strip().lower()
        d_low = dialect.strip().lower()
        if (not d_low or d_low == "auto") and p_low in ("", "openai_video"):
            d_low = OpenAIVideoAdapter._effective_dialect(
                SimpleNamespace(
                    dialect="auto",
                    default_model=safe_model,
                    api_base=clean_base,
                    auth_mode=auth_mode.strip().lower(),
                ),
                safe_model,
            )
        if d_low and d_low != "auto":
            if d_low == "kling_video":
                return "/v1/videos/text2video" if task_mode == "t2v" else "/v1/videos/image2video"
            if d_low == "gemini_veo":
                return f"/v1beta/models/{safe_model or 'veo-2.0-generate-001'}:predictLongRunning"
            if d_low in _VIDEO_DIALECT_SUFFIXES:
                return _VIDEO_DIALECT_SUFFIXES[d_low]
        if p_low == "dashscope_wan":
            low_m = safe_model.lower()
            spec = find_video_model_spec(video_catalog, "dashscope_wan", safe_model) if video_catalog else None
            is_unified = bool(
                (spec and str(spec.get("api_schema") or "").strip().lower() == "unified_media")
                or low_m.startswith(("wan2.7-", "wan3.0-", "happywan"))
            )
            if (not is_unified) and ("kf2v" in low_m):
                return "/api/v1/services/aigc/image2video/video-synthesis"
            return "/api/v1/services/aigc/video-generation/video-synthesis"
        if p_low == "minimax_video" and safe_model.lower().startswith(("minimax-hailuo", "i2v-01", "t2v-01", "s2v-01")):
            return "/v1/video_generation"
        return _VIDEO_PROVIDER_SUFFIXES.get(p_low, "/v1/videos")
    pr_low = protocol.strip().lower()
    if pr_low == "gemini_native":
        return f"/v1beta/models/{safe_model or 'gemini-2.5-flash-image'}:generateContent"
    if pr_low == "bfl_flux":
        return f"/v1/{safe_model or 'flux-pro-1.1'}"
    if pr_low == "fal_queue":
        return f"/{safe_model or 'fal-ai/flux/dev'}"
    if pr_low == "dashscope_image":
        from app.cloud_image_profiles import resolve_dashscope_route

        return resolve_dashscope_route(safe_model, has_refs=has_refs).endpoint_suffix
    if pr_low == "pollinations":
        host_low = (urllib.parse.urlsplit(clean_base).hostname or "").strip().lower()
        return "/image" if "gen.pollinations.ai" in host_low else "/prompt"
    return _IMAGE_ENDPOINT_SUFFIXES.get(pr_low, "/v1/images/generations")


def _enrich_import_for_video_and_exact(raw_text: str, parsed: dict[str, Any]) -> dict[str, Any]:
    """Preserve trailing '#' exact_url and infer video_provider/video_dialect using raw input cues."""
    out = dict(parsed)
    api_base = str(out.get("api_base") or "").strip()
    model = str(out.get("model") or "").strip()
    auth_mode = str(out.get("auth_mode") or "auto").strip()
    if api_base and not out.get("exact_url"):
        if re.search(r"https?://[^\s'\"<>#]+#(?=$|[\s'\"<>])", raw_text):
            out["exact_url"] = True
    raw_low = raw_text.lower()
    try:
        sp = urllib.parse.urlsplit(api_base)
        host_low = (sp.hostname or "").strip().rstrip(".").lower()
        path_low = (sp.path or "").lower()
    except ValueError:
        host_low, path_low = "", ""
    model_low = model.lower()
    v_prov = ""
    v_dialect = "auto"
    if "/api/video/generate" in raw_low or "duomiapi" in host_low:
        v_prov, v_dialect = "openai_video", "duomi_video"
    elif "/api/video/submit" in raw_low or "wuyinkeji" in host_low or "suchuang" in host_low:
        v_prov, v_dialect = "openai_video", "suchuang_video"
    elif "grsai" in host_low:
        v_prov, v_dialect = "openai_video", "grsai_video"
    elif "/video/generations" in raw_low or "/video/generations" in path_low:
        v_prov, v_dialect = "openai_video", "newapi_video"
    elif (
        "/videos/text2video" in raw_low
        or "/videos/image2video" in raw_low
        or ("kling" in model_low and ("klingai" in host_low or auth_mode == "kling_jwt"))
    ):
        v_prov, v_dialect = "openai_video", "kling_video"
    elif (
        ":predictlongrunning" in raw_low
        or ("veo" in model_low and ("googleapis.com" in host_low or auth_mode == "x_goog_api_key"))
    ):
        v_prov, v_dialect = "openai_video", "gemini_veo"
    elif (
        host_low in ("dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com")
        or host_low.endswith(".maas.aliyuncs.com")
        or "/video-generation/video-synthesis" in raw_low
        or "/image2video/video-synthesis" in raw_low
    ):
        v_prov, v_dialect = "dashscope_wan", "auto"
    elif (
        "minimaxi" in host_low
        or "minimax" in host_low
        or "/v1/video_generation" in raw_low
        or "/v2/video_generation" in raw_low
    ):
        v_prov, v_dialect = "minimax_video", "auto"
    elif (
        host_low == "volces.com"
        or host_low.endswith(".volces.com")
        or host_low == "bytepluses.com"
        or host_low.endswith(".bytepluses.com")
        or "/contents/generations/tasks" in raw_low
    ):
        v_prov, v_dialect = "volc_seedance", "auto"
    elif "/v1/videos" in raw_low or "/v1/videos" in path_low or re.search(r"/videos(?:/|$|\?|#)", raw_low):
        v_prov, v_dialect = "openai_video", "openai_videos"
    elif "/chat/completions" in raw_low or "/chat/completions" in path_low:
        v_prov, v_dialect = "openai_video", "chat_video"
    else:
        eff_d = OpenAIVideoAdapter._effective_dialect(
            SimpleNamespace(dialect="auto", default_model=model, api_base=api_base, auth_mode=auth_mode),
            model,
        )
        if eff_d != "openai_videos":
            v_prov, v_dialect = "openai_video", eff_d
    out["video_provider"] = v_prov
    out["video_dialect"] = v_dialect
    return out


def _parse_hard_delete_flag(query: str) -> bool:
    params = urllib.parse.parse_qs(query or "")
    vals = params.get("hard") or []
    if not vals:
        return False
    return vals[0].strip().lower() in ("1", "true", "yes")


def _parse_str_list(raw: Any, field_name: str, allow_empty: bool = False) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError(f"{field_name} 必须是字符串数组")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field_name} 中包含无效空项")
        out.append(item.strip())
    if not allow_empty and not out:
        raise ValueError(f"{field_name} 不能为空")
    return out


def _parse_int_enum(raw: Any, valid: set[int], field_name: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{field_name} 必须是有效整数（允许值：{sorted(valid)}）")
    if raw not in valid:
        raise ValueError(f"{field_name} 超出允许范围（允许值：{sorted(valid)}）")
    return raw


def _parse_optional_bool(raw: Any, field_name: str, default: bool | None = None) -> bool | None:
    if raw is None:
        return default
    if not isinstance(raw, bool):
        raise ValueError(f"{field_name} 必须是布尔值（true/false）")
    return raw


def _parse_optional_str(raw: Any, field_name: str, default: str = "") -> str:
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} 必须是字符串")
    return raw


def _parse_finite_float(
    raw: Any,
    field_name: str,
    *,
    default: float | None = None,
    allow_none: bool = False,
) -> float:
    if raw is None:
        if allow_none and default is not None:
            return float(default)
        raise ValueError(f"{field_name} 必须是有效数字")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{field_name} 必须是有效数字")
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"{field_name} 不能是无穷大或非数字")
    return val


def _parse_finite_int(
    raw: Any,
    field_name: str,
    *,
    default: int | None = None,
    allow_none: bool = False,
) -> int:
    val = _parse_finite_float(
        raw,
        field_name,
        default=(float(default) if default is not None else None),
        allow_none=allow_none,
    )
    return int(val)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"JSON 包含非法数值常量：{token}")


def _get_git_short_head(repo_root: Path) -> str | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
            creationflags=(int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)) if os.name == "nt" else 0),
        )
        if res.returncode == 0:
            head = res.stdout.strip()
            return head or None
    except Exception:
        pass
    return None


def _mask_sensitive_fields(obj: Any) -> Any:
    if isinstance(obj, list):
        return [_mask_sensitive_fields(x) for x in obj]
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            low = str(k).lower()
            if (
                ("api_key" in low and not low.endswith("_set") and not low.endswith("_masked"))
                or "secret" in low
                or "password" in low
                or low in ("token", "access_token", "auth_token", "authorization")
            ):
                out[k] = "***" if v else ""
            else:
                out[k] = _mask_sensitive_fields(v)
        return out
    return obj


def _safe_sort_ts(raw: Any) -> float:
    if isinstance(raw, bool) or raw is None:
        return 0.0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return val if math.isfinite(val) else 0.0


def _build_diagnostics_zip(
    repo_root: Path,
    storage: StudioStorage,
) -> bytes:
    """Assemble a redacted ZIP archive of logs, environment snapshot, settings, and system metadata."""
    internal_settings = storage.get_internal_settings()
    for skey in ("cloud_api_key", "video_api_key", "video_backup_api_key"):
        raw_secret = str(internal_settings.get(skey) or "").strip()
        if raw_secret:
            register_secret(raw_secret)
    for ukey in ("cloud_api_base", "cloud_backup_base", "video_api_base", "video_backup_base"):
        raw_u = str(internal_settings.get(ukey) or "").strip()
        if raw_u:
            q_secs, _ = extract_url_query_secrets(raw_u)
            for qs in q_secs:
                register_secret(qs)

    def _clean_text(raw: str) -> str:
        return scrub_home_dir(redact_text(raw))

    def _clean_json(payload: Any) -> bytes:
        masked = _replace_non_finite_floats(_mask_sensitive_fields(payload))
        text = json.dumps(masked, ensure_ascii=False, indent=2, allow_nan=False)
        return _clean_text(text).encode("utf-8")

    state_root_resolved = storage.state_dir.resolve()
    data_root_resolved = storage.data_dir.resolve()

    def _is_safe_diag_file(path: Path) -> bool:
        try:
            if _is_link_or_junction(path) or not path.is_file():
                return False
            resolved = path.resolve()
            return resolved.is_relative_to(state_root_resolved) or resolved.is_relative_to(data_root_resolved)
        except OSError:
            return False

    env_info = inspect_environment(
        repo_root,
        internal_settings,
        data_dir=storage.data_dir,
        state_dir=storage.state_dir,
    )
    pub_settings = storage.get_public_settings()
    frozen = is_frozen()
    system_info = {
        "appVersion": APP_VERSION,
        "frozen": frozen,
        "platform": platform.platform(),
        "python": sys.version,
        "gitHead": None if frozen else _get_git_short_head(repo_root),
        "dataDir": str(storage.data_dir),
        "stateDir": str(storage.state_dir),
        "storageHealth": storage.get_storage_health(),
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        remaining_log_bytes = _DIAG_MAX_TOTAL_LOG_BYTES
        written_arcs: set[str] = set()

        def _write_diag_log(src_path: Path, arc_name: str) -> None:
            nonlocal remaining_log_bytes
            if arc_name in written_arcs or remaining_log_bytes <= 0 or not _is_safe_diag_file(src_path):
                return
            try:
                file_sz = src_path.stat().st_size
                cap = min(_DIAG_MAX_LOG_BYTES, remaining_log_bytes)
                content = _read_file_tail_utf8(src_path, max_bytes=cap)
                zf.writestr(arc_name, _clean_text(content).encode("utf-8"))
                written_arcs.add(arc_name)
                remaining_log_bytes = max(0, remaining_log_bytes - min(file_sz, cap))
            except OSError:
                pass

        # Primary logs under `state_dir/logs/` (B-16), plus fallback to legacy `data_dir/logs/` & `data_dir/desktop_error.log`.
        # Always archive active primary logs BEFORE rotated archives so log floods cannot starve `desktop_error.log`.
        log_dirs: list[Path] = [storage.state_dir / "logs"]
        if storage.data_dir != storage.state_dir:
            log_dirs.append(storage.data_dir / "logs")
        safe_log_dirs = [d for d in log_dirs if d.is_dir() and not _is_link_or_junction(d)]
        for logs_dir in safe_log_dirs:
            _write_diag_log(logs_dir / "naiwa.log", "logs/naiwa.log")
            _write_diag_log(logs_dir / "cloud_audit.jsonl", "logs/cloud_audit.jsonl")
            _write_diag_log(logs_dir / "desktop_error.log", "logs/desktop_error.log")

        _write_diag_log(storage.data_dir / "desktop_error.log", "desktop_error.log")
        if storage.state_dir != storage.data_dir:
            _write_diag_log(storage.state_dir / "desktop_error.log", "desktop_error.log")

        for logs_dir in safe_log_dirs:
            if remaining_log_bytes <= 0:
                break
            rotated = [p for p in logs_dir.glob("naiwa.log*") if p.name != "naiwa.log"]

            def _rot_sort_key(p: Path) -> tuple[float, str]:
                try:
                    return (-p.lstat().st_mtime, p.name)
                except OSError:
                    return (0.0, p.name)

            rotated.sort(key=_rot_sort_key)
            for log_file in rotated[: max(0, _DIAG_MAX_LOG_FILES - 1)]:
                if remaining_log_bytes <= 0:
                    break
                _write_diag_log(log_file, f"logs/{log_file.name}")
        zf.writestr("environment.json", _clean_json(env_info))
        zf.writestr("settings.json", _clean_json(pub_settings))
        zf.writestr("system.json", _clean_json(system_info))
    return buf.getvalue()


_DATA_URI_MEDIA_PREFIXES = ("data:image/", "data:video/", "data:audio/")
_STRICT_B64_RE = re.compile(r"[A-Za-z0-9+/]+={0,2}")
_GOOGLE_KEY_EMBEDDED_RE = re.compile(r"AIzaSy[A-Za-z0-9_\-]{18,}")
_SCRUB_LARGE_THRESHOLD = 256 * 1024
_SCRUB_MAX_WINDOW_TOTAL = 512 * 1024


def _snapshot_all_secrets(expanded: list[str]) -> list[str]:
    from app import logging_setup as _ls

    with _ls._LOCK:
        reg = list(_ls._SECRETS)
    merged: list[str] = []
    seen: set[str] = set()
    for s in (*expanded, *reg):
        if s and s not in seen:
            seen.add(s)
            merged.append(s)
    merged.sort(key=len, reverse=True)
    return merged


def _redact_large_string(obj: str, expanded: list[str], redact_fn: Callable[..., str]) -> str:
    """Fast-path redaction for >256KB strings without stalling the GIL on multi-megabyte regex scans."""
    from app import logging_setup as _ls

    out = obj
    all_secs = _snapshot_all_secrets(expanded)
    for sec in all_secs:
        if sec in out:
            out = out.replace(sec, "***")
    if "sk-" in out or "AIza" in out or "FK-" in out or "r8_" in out:
        out = _ls._SK_RE.sub("***", out)
        if "AIzaSy" in out:
            out = _GOOGLE_KEY_EMBEDDED_RE.sub("***", out)
    if "eyJ" in out:
        out = _ls._JWT_RE.sub("***", out)
    if "://" in out:
        out = _ls._PROXY_URL_CREDS_RE.sub(r"\1***:***@", out)
    low = out.lower()
    if "/proxy" in low:
        out = _ls._PROXY_PATH_KEY_RE.sub(r"\1***", out)
        low = out.lower()
    if '\\"' in out:
        out = _ls._ESCAPED_JSON_APIKEY_RE.sub(r"\1***\3", out)
        low = out.lower()
    if '"' in out:
        out = _ls._JSON_APIKEY_RE.sub(r"\1***\3", out)
        low = out.lower()
    if "'" in out:
        out = _ls._PYDICT_APIKEY_RE.sub(r"\1***\3", out)
        low = out.lower()
    if "?" in out or "&" in out or "%3f" in low or "%26" in low or "\\u00" in low:
        out = _ls._QUERY_KEY_RE.sub(r"\1***", out)
        low = out.lower()

    hdr_keywords = tuple(
        dict.fromkeys(
            (
                *(k.lower() for k in _ls._SENSITIVE_HEADER_KEYS),
                "authorization",
                "cookie",
                "bearer",
                "appcode",
                "auth-token",
                "session-token",
            )
        )
    )
    spans: list[tuple[int, int]] = []
    n = len(low)
    for kw in hdr_keywords:
        if kw not in low:
            continue
        pos = 0
        while True:
            idx = low.find(kw, pos)
            if idx < 0:
                break
            spans.append((max(0, idx - 32), min(n, idx + len(kw) + 512)))
            pos = idx + len(kw)
            if len(spans) > 256:
                break
    if not spans:
        return out
    spans.sort()
    merged_spans: list[list[int]] = []
    for st, ed in spans:
        if merged_spans and st <= merged_spans[-1][1]:
            if ed > merged_spans[-1][1]:
                merged_spans[-1][1] = ed
        else:
            merged_spans.append([st, ed])
    total_span = sum(ed - st for st, ed in merged_spans)
    if total_span > _SCRUB_MAX_WINDOW_TOTAL:
        head_len = min(n, _SCRUB_LARGE_THRESHOLD)
        tail_start = max(head_len, n - _SCRUB_LARGE_THRESHOLD)
        if tail_start > head_len:
            return (
                redact_fn(out[:head_len], extra_secrets=expanded)
                + out[head_len:tail_start]
                + redact_fn(out[tail_start:], extra_secrets=expanded)
            )
        return redact_fn(out[:_SCRUB_MAX_WINDOW_TOTAL], extra_secrets=expanded) + out[_SCRUB_MAX_WINDOW_TOTAL:]
    parts: list[str] = []
    cursor = 0
    for st, ed in merged_spans:
        if st > cursor:
            parts.append(out[cursor:st])
        parts.append(redact_fn(out[st:ed], extra_secrets=expanded))
        cursor = ed
    if cursor < n:
        parts.append(out[cursor:])
    return "".join(parts)


def _scrub_walk(obj: Any, expanded: list[str], redact_fn: Callable[..., str]) -> Any:
    if isinstance(obj, str):
        # Skip heavy regex redaction only on strict standard Base64 media URIs with zero secret hits
        if len(obj) > 128 and obj.startswith(_DATA_URI_MEDIA_PREFIXES) and ";base64," in obj[:80]:
            _, _, tail = obj.partition(";base64,")
            if len(tail) > 64 and _STRICT_B64_RE.fullmatch(tail) is not None:
                all_secs = _snapshot_all_secrets(expanded)
                has_secret_hit = any(sec and sec in tail for sec in all_secs)
                has_token_hit = False
                if not has_secret_hit and "AIzaSy" in tail:
                    has_token_hit = _GOOGLE_KEY_EMBEDDED_RE.search(tail) is not None
                if not has_secret_hit and not has_token_hit:
                    return obj
                if len(obj) > _SCRUB_LARGE_THRESHOLD:
                    return _redact_large_string(obj, expanded, redact_fn)
                cleaned = redact_fn(obj, extra_secrets=expanded)
                if "AIzaSy" in cleaned:
                    cleaned = _GOOGLE_KEY_EMBEDDED_RE.sub("***", cleaned)
                return cleaned
        if len(obj) > _SCRUB_LARGE_THRESHOLD:
            return _redact_large_string(obj, expanded, redact_fn)
        return redact_fn(obj, extra_secrets=expanded)
    if isinstance(obj, list):
        return [_scrub_walk(x, expanded, redact_fn) for x in obj]
    if isinstance(obj, dict):
        return {k: _scrub_walk(v, expanded, redact_fn) for k, v in obj.items()}
    return obj


def _scrub_obj_secrets(obj: Any, secrets: str | list[str] | tuple[str, ...] | set[str] | None) -> Any:
    from app.logging_setup import expand_secret_variants, redact_text

    raw_list = [] if not secrets else ([secrets] if isinstance(secrets, str) else list(secrets))
    expanded: list[str] = []
    seen: set[str] = set()
    for s in raw_list:
        for v in expand_secret_variants(s):
            if v not in seen:
                seen.add(v)
                expanded.append(v)
    return _scrub_walk(obj, expanded, redact_text)


class JobManager:
    """Single-worker generation queue with streaming per-image arrival, safe cancellation & pruning."""

    def __init__(
        self,
        presets: PresetBundle,
        storage: StudioStorage,
        gpu_lock: threading.Lock,
        repo_root: Path | None = None,
    ) -> None:
        self.presets = presets
        self.storage = storage
        self.repo_root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
        self.gpu_lock = gpu_lock
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancels: dict[str, threading.Event] = {}
        self._lock = threading.RLock()
        self._submit_lock = threading.RLock()
        self._proc_lock = threading.Lock()
        self._active_procs: set[subprocess.Popen[Any]] = set()
        self._active_ref_urls_lock = threading.Lock()
        self._active_ref_urls_map: dict[str, tuple[str, ...]] = {}
        self._deleting_chars: dict[str, int] = {}
        self._shutdown = threading.Event()
        self._worker = threading.Thread(target=self._run_loop, name="naiwa-gen-worker", daemon=True)
        self._worker.start()
        self._cloud_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=3, thread_name_prefix="naiwa-cloud-img"
        )

    @staticmethod
    def _terminate_proc(proc: Any) -> None:
        terminate_process_tree(proc, grace_sec=1.5)

    def _set_active_ref_urls(self, job_id: str, urls: list[str] | set[str] | tuple[str, ...]) -> None:
        cleaned = tuple(dict.fromkeys(str(u).strip().lstrip("/") for u in urls if isinstance(u, str) and str(u).strip()))
        with self._active_ref_urls_lock:
            if cleaned:
                self._active_ref_urls_map[job_id] = cleaned
            else:
                self._active_ref_urls_map.pop(job_id, None)

    def _clear_active_ref_urls(self, job_id: str) -> None:
        with self._active_ref_urls_lock:
            self._active_ref_urls_map.pop(job_id, None)

    def get_active_referenced_urls(self) -> set[str]:
        with self._active_ref_urls_lock:
            out: set[str] = set()
            for tup in self._active_ref_urls_map.values():
                out.update(tup)
            return out

    def _prune_terminal_jobs_locked(self) -> None:
        terminal = [
            (j.get("finishedAt") or j.get("createdAt") or 0, jid)
            for jid, j in self._jobs.items()
            if j.get("status") in ("completed", "failed", "cancelled")
        ]
        if len(terminal) <= MAX_RETAINED_TERMINAL_JOBS:
            return
        terminal.sort()
        for _, jid in terminal[: len(terminal) - MAX_RETAINED_TERMINAL_JOBS]:
            self._jobs.pop(jid, None)
            self._cancels.pop(jid, None)
            self._clear_active_ref_urls(jid)

    def submit_generation(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._submit_lock:
            if self._shutdown.is_set():
                raise ValueError("服务正在关闭，无法提交新任务")
            settings = self.storage.get_internal_settings()
            custom_chars = self.storage.list_custom_characters()

            channel = str(payload.get("channel") or settings.get("channel") or "local_qwen").strip()
            if channel not in VALID_CHANNELS:
                raise ValueError(f"不支持的生图通道：{channel}")

            quality = str(payload.get("quality") or settings.get("quality") or "turbo").strip()
            self.presets.get_quality(quality, strict=True)

            gen_mode = str(payload.get("genMode") or "single").strip()
            if gen_mode not in ("single", "batch", "group"):
                raise ValueError(f"不支持的生成模式：{gen_mode}")

            raw_count = payload.get("genCount", 1)
            gen_count = 1 if raw_count is None else _parse_int_enum(raw_count, set(self.presets.generation_counts), "genCount")

            raw_char_ids = payload.get("charIds")
            if raw_char_ids is None:
                char_ids = [self.presets.defaults["char_id"]]
            else:
                char_ids = _parse_str_list(raw_char_ids, "charIds")
            if len(char_ids) > 8:
                raise ValueError("单次最多选择 8 位角色")
            if gen_mode == "group" and len(char_ids) > 4:
                raise ValueError("多人同框最多同时选择 4 位角色")
            with self._lock:
                if any(cid in self._deleting_chars for cid in char_ids):
                    raise ValueError("所选角色正在删除中，请稍后再试")

            raw_creation_type = payload.get("creationType")
            creation_type = "scene" if raw_creation_type is None else _parse_optional_str(raw_creation_type, "creationType", "scene").strip() or "scene"
            if creation_type not in VALID_CREATION_TYPES:
                raise ValueError(f"不支持的创作类型：{creation_type}")

            style_mode = str(payload.get("styleMode") or "world").strip()
            if creation_type == "scene" and style_mode not in VALID_STYLE_MODES:
                raise ValueError(f"不支持的风格模式：{style_mode}")

            raw_world_id = payload.get("worldId")
            if raw_world_id is not None and not isinstance(raw_world_id, str):
                raise ValueError("worldId 必须是字符串")
            style_id = (raw_world_id if isinstance(raw_world_id, str) else "").strip() or self.presets.defaults["style_id"]
            if creation_type == "scene" and style_mode == "world":
                self.presets.get_style(style_id, strict=True)

            custom_style_text = "" if creation_type == "sticker" else str(payload.get("customStyleText") or "")[:300]
            style_ref_url = "" if creation_type == "sticker" else str(payload.get("styleRefUrl") or "").strip()
            style_ref_name = (
                _sanitize_display_filename(payload.get("styleRefName"), max_len=60)
                if style_ref_url
                else ""
            )
            style_ref_path = self.storage.resolve_media_url(style_ref_url) if style_ref_url else None
            if style_ref_path is not None and not _is_static_image_path(style_ref_path):
                raise ValueError("风格参考图必须是静态图片格式（PNG / JPG / JPEG / WebP）")
            default_ratio = "1:1" if creation_type == "sticker" else self.presets.defaults["ratio"]
            ratio = str(payload.get("ratio") or default_ratio).strip()
            self.presets.get_ratio(ratio, strict=True)

            scene_text = str(payload.get("scene") or "")[:1000]
            norm_style_mode = style_mode if style_mode in VALID_STYLE_MODES else "world"
            scene_preset_id = str(payload.get("scenePresetId") or "free").strip()[:40] or "free"
            if creation_type == "sticker" or norm_style_mode != "world":
                scene_preset_id = "free"
            elif scene_preset_id != "free":
                matched_scene = next(
                    (sc for sc in self.presets.scenes if sc.get("id") == scene_preset_id),
                    None,
                )
                if matched_scene is None or matched_scene.get("style_id") != style_id:
                    scene_preset_id = "free"
            action_preset_id = _parse_optional_str(payload.get("actionPresetId"), "actionPresetId", "none").strip()[:40] or "none"
            self.presets.get_action(action_preset_id, strict=True)
            outfit_preset_id = _parse_optional_str(payload.get("outfitPresetId"), "outfitPresetId", "none").strip()[:40] or "none"
            self.presets.get_outfit(outfit_preset_id, strict=True)
            force_preset_lighting = bool(_parse_optional_bool(payload.get("forcePresetLighting"), "forcePresetLighting", False))
            reroll_work_id = str(payload.get("rerollWorkId") or "").strip() or None
            replace_existing = bool(_parse_optional_bool(payload.get("replaceActive"), "replaceActive", False))
            replace_session_id = _parse_optional_str(payload.get("replaceSessionId"), "replaceSessionId", "").strip() or None
            create_new_run = bool(_parse_optional_bool(payload.get("createNewRun"), "createNewRun", False))
            active_run_id_hint = str(payload.get("activeRunId") or "").strip() or None

            raw_pc = payload.get("postCaption")
            post_caption_cfg: dict[str, Any] | None = None
            if raw_pc is not None:
                if not isinstance(raw_pc, dict):
                    raise ValueError("postCaption 必须是 JSON 对象")
                if "captionConfig" in raw_pc and raw_pc.get("captionConfig") is not None and not isinstance(raw_pc.get("captionConfig"), dict):
                    raise ValueError("captionConfig 必须是对象")
                pc_raw_cfg = raw_pc.get("captionConfig") if isinstance(raw_pc.get("captionConfig"), dict) else raw_pc
                if "captionStyle" in raw_pc and raw_pc.get("captionStyle") is not None:
                    pc_style = _parse_optional_str(raw_pc.get("captionStyle"), "captionStyle", "none")
                else:
                    pc_style = _parse_optional_str(raw_pc.get("style"), "style", "none")
                if isinstance(raw_pc.get("captionConfig"), dict) and "text" in raw_pc["captionConfig"]:
                    pc_text = _parse_optional_str(raw_pc["captionConfig"].get("text"), "captionConfig.text", "")
                elif "captionText" in raw_pc:
                    pc_text = _parse_optional_str(raw_pc.get("captionText"), "captionText", "")
                else:
                    pc_text = _parse_optional_str(raw_pc.get("text"), "text", "")
                norm_post_cap = normalize_caption_config(pc_style, pc_text, pc_raw_cfg)
                if is_caption_active(norm_post_cap):
                    post_caption_cfg = norm_post_cap

            session_id = str(payload.get("sessionId") or "").strip() or None
            reroll_run_id: str | None = None
            reroll_run_idx: int | None = None
            job_ref_urls: set[str] = set()
            if style_ref_url:
                job_ref_urls.add(style_ref_url.lstrip("/"))
            for cid in char_ids:
                ch_meta = self.presets.get_variant(cid, custom_chars, strict=False)
                for ck in ("sheet_path", "thumb_path", "sample_image"):
                    cv = str(ch_meta.get(ck) or "").strip().lstrip("/")
                    if cv.startswith("data/"):
                        job_ref_urls.add(cv)
            if reroll_work_id:
                found = self.storage.find_work(reroll_work_id)
                if not found:
                    raise ValueError("要重抽的目标作品不存在或已被删除")
                f_sess, f_run, f_item = found
                if f_item.get("mediaType") == "video" or f_item.get("video"):
                    raise ValueError("视频作品不支持静图重抽，请重新发起「转视频」")
                for mk in ("image", "captionedImage"):
                    mv = str(f_item.get(mk) or "").strip().lstrip("/")
                    if mv.startswith("data/"):
                        job_ref_urls.add(mv)
                session_id = f_sess["id"]
                reroll_run_id = f_run["id"]
                reroll_run_idx = self.storage.get_run_index(session_id, reroll_run_id)

            req = CompileRequest(
                char_ids=char_ids,
                gen_mode=("group" if (reroll_work_id and gen_mode == "group" and len(char_ids) >= 2) else ("single" if reroll_work_id else gen_mode)),
                creation_type=creation_type,
                scene_text=scene_text,
                scene_preset_id=scene_preset_id,
                action_preset_id=action_preset_id,
                outfit_preset_id=outfit_preset_id,
                style_mode=(style_mode if style_mode in VALID_STYLE_MODES else "world"),
                style_id=style_id,
                custom_style_text=custom_style_text,
                style_ref_path=style_ref_path,
                ratio=ratio,
                force_preset_lighting=force_preset_lighting,
                auto_yield_light=bool(settings.get("auto_yield_light", True)),
                quality=quality,
            )
            tasks = compile_generation_tasks(
                req,
                self.presets,
                custom_chars,
                media_resolver=self.storage.resolve_media_url,
            )

            # Fail fast before canceling active jobs or allocating empty run slots on low-VRAM overflow
            vram_advisories: list[dict[str, str]] = []
            preflight_warnings: list[str] = []
            if channel == "local_qwen" and tasks:
                local_mode = str(settings.get("local_backend_mode") or "auto").strip()
                env_info = (
                    _get_cached_environment(
                        self.repo_root,
                        self.storage.data_dir,
                        settings,
                        state_dir=self.storage.state_dir,
                    )
                    if local_mode != "qil"
                    else None
                )
                eff_engine = (
                    "sdcpp"
                    if local_mode == "sdcpp"
                    else (str((env_info or {}).get("effective_local_engine") or "") if env_info else "qil")
                )
                if eff_engine == "sdcpp":
                    raw_vram = str(settings.get("local_sdcpp_vram_gb") or "auto").strip()
                    vram_budget = (
                        float(raw_vram)
                        if (raw_vram in VALID_SDCPP_VRAM_OPTIONS and raw_vram != "auto")
                        else float((env_info or {}).get("sdcpp_recommended_vram_gb") or 3.5)
                    )
                    for t in tasks:
                        total_input_images = (
                            len(t.reference_images)
                            if t.reference_strategy == "direct_style_embed"
                            else 1 + len(t.reference_images)
                        )
                        preflight_err = check_sdcpp_vram_preflight(
                            vram_budget,
                            total_input_images,
                            len(t.target_char_ids),
                        )
                        if preflight_err:
                            raise ValueError(preflight_err)
                        advisory = check_sdcpp_vram_advisory(
                            vram_budget,
                            total_input_images,
                            len(t.target_char_ids),
                        )
                        if advisory and advisory["type"] not in {a["type"] for a in vram_advisories}:
                            vram_advisories.append(advisory)
                            preflight_warnings.append(advisory["message"])

            eff_keep_versions = True if create_new_run else bool(settings.get("keep_versions", True))
            # Handle replace queue mode or conflict override replacement atomically inside _submit_lock
            cancelled_job_ids: list[str] = []
            if replace_existing:
                target_cancel_sid = replace_session_id or session_id
                if target_cancel_sid:
                    cancelled_job_ids.extend(self.cancel_pending_for_session(target_cancel_sid))
                else:
                    cancelled_job_ids.extend(self.cancel_all_pending())
            elif settings.get("queue_mode") == "replace":
                if replace_session_id:
                    cancelled_job_ids.extend(self.cancel_pending_for_session(replace_session_id))
                else:
                    cancelled_job_ids.extend(self.cancel_all_pending())
            elif reroll_work_id:
                # Serialize concurrent rerolls targeting the same workId so files/charges never collide
                cancelled_job_ids.extend(self.cancel_jobs_for_works([reroll_work_id]))
            elif channel == "cloud_ref" and not eff_keep_versions and session_id:
                # Prevent 3-worker cloud pool from capturing the same replace_run_id in parallel
                stale_sess_jids: list[str] = []
                with self._lock:
                    for sjid, sjob in self._jobs.items():
                        if (
                            sjob.get("status") in ("queued", "running")
                            and sjob.get("sessionId") == session_id
                            and not sjob.get("rerollWorkId")
                        ):
                            stale_sess_jids.append(sjid)
                for sjid in stale_sess_jids:
                    if self.cancel_job(sjid):
                        cancelled_job_ids.append(sjid)
            cancelled_job_ids = list(dict.fromkeys(cancelled_job_ids))

            units: list[dict[str, Any]] = []
            actual_count = 1 if reroll_work_id else gen_count
            for task in tasks:
                for k in range(actual_count):
                    lbl = (
                        f"{task.label} · #{k + 1}"
                        if (gen_mode == "batch" and actual_count > 1)
                        else (f"方案 #{k + 1}" if (gen_mode != "batch" and actual_count > 1) else task.label)
                    )
                    units.append({"task": task, "label": lbl, "variation_idx": k})

            total_count = len(units)
            conflicts: list[dict[str, str]] = []
            seen_c: set[str] = set()
            for t in tasks:
                for c in t.conflicts_resolved:
                    if c["type"] not in seen_c:
                        seen_c.add(c["type"])
                        conflicts.append(c)
            for adv in vram_advisories:
                if adv["type"] not in seen_c:
                    seen_c.add(adv["type"])
                    conflicts.append(adv)

            run_id = reroll_run_id
            active_run_idx = reroll_run_idx
            replace_run_id: str | None = None
            if not reroll_work_id:
                kind = "batch" if (gen_mode == "batch" and len(tasks) >= 2) else ("multi" if total_count > 1 else "single")
                session_id, run_id, active_run_idx, replace_run_id = self.storage.begin_run_in_session(
                    session_id,
                    {
                        "creationType": creation_type,
                        "charIds": char_ids,
                        "genMode": gen_mode,
                        "genCount": gen_count,
                        "styleMode": norm_style_mode,
                        "worldId": style_id,
                        "customStyleText": custom_style_text,
                        "styleRefUrl": style_ref_url,
                        "styleRefName": style_ref_name,
                        "ratio": ratio,
                        "scenePresetId": scene_preset_id,
                        "actionPresetId": action_preset_id,
                        "outfitPresetId": outfit_preset_id,
                        "scene": scene_text,
                        "kind": kind,
                    },
                    keep_versions=eff_keep_versions,
                    target_replace_run_id=active_run_id_hint,
                )

            job_id = f"job_{uuid.uuid4().hex[:12]}"
            cancel_ev = threading.Event()
            job = {
                "id": job_id,
                "status": "queued",
                "channel": channel,
                "quality": quality,
                "ratio": ratio,
                "sessionId": session_id,
                "runId": run_id,
                "replacedRunId": None,
                "activeRunIndex": active_run_idx,
                "rerollWorkId": reroll_work_id,
                "totalCount": total_count,
                "completedCount": 0,
                "currentIndex": 0,
                "stepCurrent": 0,
                "stepTotal": 100,
                "stageText": f"已加入队列（共 {total_count} 张）…",
                "items": [],
                "conflictsResolved": conflicts,
                "referenceStrategy": tasks[0].reference_strategy if tasks else "blank_canvas_first",
                "warnings": list(preflight_warnings),
                "error": None,
                "errorCategory": None,
                "traceIds": {},
                "createdAt": time.time(),
                "finishedAt": None,
                "_units": units,
                "_charIds": list(char_ids),
                "_replaceRunId": replace_run_id,
                "_postCaption": post_caption_cfg,
            }
            with self._lock:
                if self._shutdown.is_set():
                    if not reroll_work_id and session_id and run_id:
                        self.storage.discard_empty_run(session_id, run_id)
                    raise ValueError("服务正在关闭，无法提交新任务")
                self._prune_terminal_jobs_locked()
                self._jobs[job_id] = job
                self._cancels[job_id] = cancel_ev
                self._set_active_ref_urls(job_id, job_ref_urls)
                snapshot = self._public_job_locked(job)
            snapshot["cancelledJobIds"] = cancelled_job_ids
            _log.info(
                "job queued id=%s channel=%s quality=%s mode=%s count=%d prompt_len=%d",
                job_id,
                channel,
                quality,
                gen_mode,
                total_count,
                sum(len(u["task"].instruction) for u in units),
            )
            if channel == "cloud_ref":
                # Run cloud image jobs concurrently without waiting on local GPU queue (IMG-21)
                try:
                    self._cloud_pool.submit(self._run_job_guarded, job_id)
                except RuntimeError as exc:
                    self.cancel_job(job_id)
                    raise ValueError("服务正在关闭，无法提交新任务") from exc
            else:
                self._queue.put(job_id)
                if self._shutdown.is_set():
                    self.cancel_job(job_id)
                    raise ValueError("服务正在关闭，无法提交新任务")
            return snapshot

    def _attach_live_run_index(self, pub: dict[str, Any]) -> dict[str, Any]:
        if pub.get("sessionId") and pub.get("runId"):
            live_idx = self.storage.get_run_index(pub["sessionId"], pub["runId"])
            if live_idx is not None:
                pub["activeRunIndex"] = live_idx
        return pub

    def _public_job_locked(self, job: dict[str, Any]) -> dict[str, Any]:
        return copy.deepcopy({k: v for k, v in job.items() if not k.startswith("_")})

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            j = self._jobs.get(job_id)
            pub = self._public_job_locked(j) if j else None
        return self._attach_live_run_index(pub) if pub else None

    def list_active_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            active = [
                self._public_job_locked(j)
                for j in self._jobs.values()
                if j.get("status") in ("queued", "running")
            ]
        for pub in active:
            self._attach_live_run_index(pub)
        active.sort(key=lambda item: _safe_sort_ts(item.get("createdAt")))
        return active

    def get_active_tasks_summary(self) -> dict[str, Any]:
        active = self.list_active_jobs()
        return {"count": len(active), "jobs": active}

    def cancel_job(self, job_id: str) -> bool:
        discard_target: tuple[str | None, str | None] | None = None
        with self._lock:
            ev = self._cancels.get(job_id)
            job = self._jobs.get(job_id)
            if not ev or not job:
                return False
            if job["status"] in ("completed", "failed", "cancelled"):
                return False
            ev.set()
            if job["status"] == "queued":
                job["status"] = "cancelled"
                job["stageText"] = "已取消"
                job["finishedAt"] = time.time()
                job.pop("_units", None)
                self._clear_active_ref_urls(job_id)
                if not job["items"] and not job["rerollWorkId"]:
                    discard_target = (job["sessionId"], job["runId"])
                    job["runId"] = None
                    job["activeRunIndex"] = None
        if discard_target:
            self.storage.discard_empty_run(*discard_target)
        return True

    def cancel_jobs_for_run(self, run_id: str) -> None:
        targets: list[str] = []
        with self._lock:
            for jid, j in self._jobs.items():
                if j["status"] in ("queued", "running") and j.get("runId") == run_id:
                    targets.append(jid)
        for jid in targets:
            self.cancel_job(jid)

    def cancel_jobs_for_works(self, work_ids: list[str]) -> list[str]:
        id_set = set(work_ids)
        targets: list[str] = []
        with self._lock:
            for jid, j in self._jobs.items():
                if j["status"] in ("queued", "running") and j.get("rerollWorkId") in id_set:
                    targets.append(jid)
        cancelled: list[str] = []
        for jid in targets:
            if self.cancel_job(jid):
                cancelled.append(jid)
        return cancelled

    def cancel_pending_for_session(self, session_id: str) -> list[str]:
        sid = str(session_id or "").strip()
        if not sid:
            return []
        to_cancel: list[str] = []
        with self._lock:
            for jid, job in self._jobs.items():
                if job["status"] in ("queued", "running") and job.get("sessionId") == sid:
                    to_cancel.append(jid)
        cancelled: list[str] = []
        for jid in to_cancel:
            if self.cancel_job(jid):
                cancelled.append(jid)
        return cancelled

    def cancel_all_pending(self) -> list[str]:
        to_cancel: list[str] = []
        with self._lock:
            for jid, job in self._jobs.items():
                if job["status"] in ("queued", "running"):
                    to_cancel.append(jid)
        cancelled: list[str] = []
        for jid in to_cancel:
            if self.cancel_job(jid):
                cancelled.append(jid)
        return cancelled

    @staticmethod
    def _urls_reference_custom_char(urls: Any, cid: str) -> bool:
        if not cid or not urls:
            return False
        needle = f"data/custom_chars/{cid}/".lower()
        for raw_u in urls:
            if not isinstance(raw_u, str):
                continue
            norm = raw_u.strip().replace("\\", "/").lstrip("/").lower()
            if norm.startswith(needle):
                return True
        return False

    def begin_delete_char(self, cid: str) -> list[str]:
        """Mark `cid` as deleting, cancel matching jobs (by charId OR data/custom_chars/<cid>/ ref), without holding `_submit_lock`."""
        with self._submit_lock:
            matching_ids: list[str] = []
            with self._lock:
                self._deleting_chars[cid] = self._deleting_chars.get(cid, 0) + 1
                with self._active_ref_urls_lock:
                    ref_map_snap = dict(self._active_ref_urls_map)
                for jid, job in self._jobs.items():
                    if job.get("status") not in ("queued", "running"):
                        continue
                    units = job.get("_units") or []
                    unit_match = any(cid in (u["task"].target_char_ids or []) for u in units if u.get("task"))
                    cid_match = cid in (job.get("_charIds") or [])
                    url_match = self._urls_reference_custom_char(ref_map_snap.get(jid, ()), cid)
                    if unit_match or cid_match or url_match:
                        matching_ids.append(jid)
        for jid in matching_ids:
            self.cancel_job(jid)
        return matching_ids

    def end_delete_char(self, cid: str) -> None:
        with self._lock:
            rem = self._deleting_chars.get(cid, 0) - 1
            if rem <= 0:
                self._deleting_chars.pop(cid, None)
            else:
                self._deleting_chars[cid] = rem

    def wait_for_jobs_by_ids(self, job_ids: list[str], timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with self._lock:
                still_active = any(
                    (self._jobs.get(jid) or {}).get("status") in ("queued", "running")
                    for jid in job_ids
                )
            if not still_active:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.04)

    def wait_for_jobs_for_char(self, cid: str, timeout: float = 3.0) -> bool:
        """Cancel queued/running jobs referencing `cid` and wait up to `timeout` for active ones to exit."""
        matching_ids = self.begin_delete_char(cid)
        try:
            return self.wait_for_jobs_by_ids(matching_ids, timeout=timeout)
        finally:
            self.end_delete_char(cid)

    def shutdown(self, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + max(0.2, timeout)
        self._shutdown.set()
        self.cancel_all_pending()
        grace = max(0.2, min(1.5, deadline - time.monotonic()))
        get_global_process_registry().seal_and_terminate_all(
            kind="image_local",
            grace_sec=grace,
            seal=False,
        )
        with self._proc_lock:
            procs = list(self._active_procs)
        _terminate_procs_parallel(procs, grace_sec=grace, deadline=deadline, prefix="naiwa-img-kill")
        self._queue.put(None)
        if self._worker.is_alive():
            self._worker.join(timeout=max(0.2, deadline - time.monotonic()))
        self._cloud_pool.shutdown(wait=False, cancel_futures=True)

    def _make_backend(self, channel: str) -> Any:
        settings = self.storage.get_internal_settings()
        if channel == "local_qwen":
            return _create_local_backend(
                repo_root=self.repo_root,
                data_dir=self.storage.data_dir,
                settings=settings,
                presets=self.presets,
                tmp_dir=self.storage.tmp_dir,
                state_dir=self.storage.state_dir,
            )
        if channel == "cloud_ref":
            return CloudRefBackend(
                settings,
                tmp_dir=self.storage.tmp_dir,
                data_dir=self.storage.data_dir,
                state_dir=self.storage.state_dir,
            )
        raise ValueError(f"不支持的生图通道：{channel}")

    def _run_job_guarded(self, job_id: str) -> None:
        try:
            self._execute_job(job_id)
        except Exception as exc:
            _log.exception("job failed id=%s err=%s", job_id, exc)
            discard_target = None
            err_cat = getattr(exc, "category", None)
            err_traces = getattr(exc, "trace_ids", None) or {}
            cancel_job_obj: dict[str, Any] | None = None
            with self._lock:
                j = self._jobs.get(job_id)
                cancel_ev = self._cancels.get(job_id)
                if not j:
                    return
                if j["status"] in ("cancelled", "completed", "failed"):
                    return
                if cancel_ev is not None and cancel_ev.is_set():
                    cancel_job_obj = j
                else:
                    msg = _format_user_facing_exception(exc, "生图时遇到意外错误，请稍后重试或导出诊断包查看详情。")
                    j["status"] = "failed"
                    j["error"] = msg
                    j["errorCategory"] = err_cat
                    j["traceIds"] = dict(err_traces)
                    j["stageText"] = f"生成失败：{msg}"
                    j["finishedAt"] = time.time()
                    j.pop("_units", None)
                    self._clear_active_ref_urls(job_id)
                    if not j["items"] and not j["rerollWorkId"]:
                        discard_target = (j["sessionId"], j["runId"])
                        j["runId"] = None
                        j["activeRunIndex"] = None
            if cancel_job_obj is not None:
                self._finalize_cancelled(cancel_job_obj)
                return
            if discard_target:
                self.storage.discard_empty_run(*discard_target)

    def _run_loop(self) -> None:
        while True:
            job_id = self._queue.get()
            if job_id is None:
                self._queue.task_done()
                break
            try:
                self._run_job_guarded(job_id)
            finally:
                self._queue.task_done()

    def _finalize_cancelled(self, job: dict[str, Any]) -> None:
        discard_target = None
        with self._lock:
            if job.get("status") in ("completed", "failed", "cancelled"):
                return
            done_n = len(job["items"])
            tot_n = job["totalCount"]
            job["status"] = "cancelled"
            job["stageText"] = f"已取消（已保留 {done_n}/{tot_n} 张）" if done_n > 0 else "已取消生成"
            job["finishedAt"] = time.time()
            job.pop("_units", None)
            if job.get("id"):
                self._clear_active_ref_urls(str(job["id"]))
            if done_n == 0 and not job["rerollWorkId"]:
                discard_target = (job["sessionId"], job["runId"])
                job["runId"] = None
                job["activeRunIndex"] = None
        _log.info("job cancelled id=%s completed=%d/%d", job.get("id"), done_n, tot_n)
        if discard_target:
            self.storage.discard_empty_run(*discard_target)

    def _acquire_gpu_cancellable(self, cancel_ev: threading.Event) -> bool:
        while not cancel_ev.is_set():
            if self.gpu_lock.acquire(timeout=0.4):
                return True
        return False

    def _execute_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            cancel_ev = self._cancels.get(job_id)
            if not job or not cancel_ev or cancel_ev.is_set():
                if job and job["status"] != "cancelled":
                    pass
                else:
                    return
                should_cancel = True
            else:
                should_cancel = False
                job["status"] = "running"
                units = list(job.get("_units") or [])
                channel = job["channel"]
                quality = job["quality"]
                replace_run_id = job.get("_replaceRunId")
                post_caption = job.get("_postCaption")

        if should_cancel:
            assert job is not None
            self._finalize_cancelled(job)
            return

        backend = self._make_backend(channel)

        for idx, unit in enumerate(units):
            if cancel_ev.is_set():
                self._finalize_cancelled(job)
                return

            task = unit["task"]
            with self._lock:
                job["currentIndex"] = idx + 1
                job["stepCurrent"] = 0
                job["stepTotal"] = 100
                job["stageText"] = f"正在绘制第 {idx + 1}/{len(units)} 张（{unit['label']}）…"

            def on_progress(cur: int, tot: int, text: str, i: int = idx) -> None:
                with self._lock:
                    if job.get("status") != "running":
                        return
                    job["stepCurrent"] = cur
                    job["stepTotal"] = max(1, tot)
                    job["stageText"] = f"第 {i + 1}/{len(units)} 张 · {text}"

            out_name = f"gen_{int(time.time())}_{uuid.uuid4().hex[:8]}.png"
            out_path, img_url = self.storage.allocate_media_path("outputs", out_name)
            try:
                if channel == "local_qwen":
                    if not self._acquire_gpu_cancellable(cancel_ev):
                        self._finalize_cancelled(job)
                        return

                    last_proc: list[Any] = [None]
                    registry = get_global_process_registry()

                    def _proc_register(proc: Any | None) -> None:
                        old_proc: Any | None = None
                        should_kill = False
                        with self._proc_lock:
                            if last_proc[0] is not None:
                                old_proc = last_proc[0]
                                self._active_procs.discard(old_proc)
                                last_proc[0] = None
                            if proc is not None:
                                self._active_procs.add(proc)
                                last_proc[0] = proc
                                should_kill = self._shutdown.is_set() or cancel_ev.is_set()
                        if old_proc is not None:
                            registry.unregister(old_proc)
                        if proc is not None:
                            reg_ok = registry.register(proc, kind="image_local", job_id=job_id)
                            if (not reg_ok) or should_kill:
                                terminate_process_tree(proc, grace_sec=0.5)

                    try:
                        res = backend.generate_image(
                            task=task,
                            output_path=out_path,
                            quality=quality,
                            progress_cb=on_progress,
                            cancel_event=cancel_ev,
                            proc_register=_proc_register,
                        )
                    finally:
                        _proc_register(None)
                        self.gpu_lock.release()
                else:
                    res = backend.generate_image(
                        task=task,
                        output_path=out_path,
                        quality=quality,
                        progress_cb=on_progress,
                        cancel_event=cancel_ev,
                    )
            except InterruptedError:
                unlink_file_with_retry(out_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                self._finalize_cancelled(job)
                return
            except Exception:
                unlink_file_with_retry(out_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                raise

            # Re-check cancellation AFTER generation completes so cancelled runs never persist orphan results
            if cancel_ev.is_set():
                unlink_file_with_retry(out_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                self._finalize_cancelled(job)
                return

            primary_char_id = task.target_char_ids[0]
            custom_chars_snap = self.storage.list_custom_characters()
            char_meta = self.presets.get_variant(primary_char_id, custom_chars_snap, strict=False)
            char_name_snap = str(char_meta.get("name") or "")
            if job["rerollWorkId"]:
                reroll_warns: list[str] = []
                try:
                    replace_kw: dict[str, Any] = {
                        "extra_fields": {
                            "seed": res.seed,
                            "elapsedSec": res.elapsed_sec,
                            "channel": res.channel_used,
                            "strategy": res.reference_strategy,
                            "charIds": list(task.target_char_ids),
                            "charName": char_name_snap,
                            "autoScene": dict(task.auto_scene) if task.auto_scene else None,
                        },
                    }
                    if _callable_accepts_kwarg(self.storage.replace_work_image, "warnings_out"):
                        replace_kw["warnings_out"] = reroll_warns
                    updated = self.storage.replace_work_image(
                        job["rerollWorkId"],
                        img_url,
                        **replace_kw,
                    )
                except Exception:
                    unlink_file_with_retry(out_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    raise
                if reroll_warns:
                    with self._lock:
                        job.setdefault("warnings", []).extend(reroll_warns)
                if updated is None:
                    unlink_file_with_retry(out_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    with self._lock:
                        job["status"] = "cancelled"
                        job["stageText"] = "目标作品已删除，已放弃覆盖"
                        job["finishedAt"] = time.time()
                        job.pop("_units", None)
                        self._clear_active_ref_urls(job_id)
                    return
                item_obj = updated
            else:
                item_obj = {
                    "id": f"w_{uuid.uuid4().hex[:10]}",
                    "charId": primary_char_id,
                    "charIds": list(task.target_char_ids),
                    "charName": char_name_snap,
                    "label": unit["label"],
                    "image": img_url,
                    "starred": False,
                    "captionStyle": "none",
                    "captionText": "",
                    "captionConfig": None,
                    "captionedImage": "",
                    "seed": res.seed,
                    "elapsedSec": res.elapsed_sec,
                    "channel": res.channel_used,
                    "strategy": res.reference_strategy,
                }
                if task.auto_scene:
                    item_obj["autoScene"] = dict(task.auto_scene)
                cap_path: Path | None = None
                if post_caption:
                    try:
                        cap_path = self.storage.render_initial_caption_for_new_item(item_obj, post_caption)
                    except Exception as cap_exc:
                        # Preserve clean generated original image while guaranteeing zero orphan caption files
                        if cap_path is not None:
                            unlink_file_with_retry(cap_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                        cap_path = None
                        item_obj["captionStyle"] = "none"
                        item_obj["captionText"] = ""
                        item_obj["captionConfig"] = None
                        item_obj["captionedImage"] = ""
                        warn_msg = f"第 {idx + 1} 张自动配字失败（已保留无字原图）：{cap_exc}"
                        with self._lock:
                            job.setdefault("warnings", []).append(warn_msg[:200])
                if cancel_ev.is_set():
                    unlink_file_with_retry(out_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    if cap_path is not None:
                        unlink_file_with_retry(cap_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    self._finalize_cancelled(job)
                    return
                try:
                    appended = self.storage.append_item_to_run(
                        job["sessionId"],
                        job["runId"],
                        item_obj,
                        replace_run_id=replace_run_id if idx == 0 else None,
                    )
                except Exception:
                    unlink_file_with_retry(out_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    if cap_path is not None:
                        unlink_file_with_retry(cap_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    raise
                if not appended:
                    unlink_file_with_retry(out_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    if cap_path is not None:
                        unlink_file_with_retry(cap_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    self._finalize_cancelled(job)
                    return

            with self._lock:
                job["items"].append(item_obj)
                job["completedCount"] = len(job["items"])
                if getattr(res, "warnings", None):
                    job.setdefault("warnings", []).extend(list(res.warnings))
                if getattr(res, "trace_ids", None):
                    job.setdefault("traceIds", {}).update(dict(res.trace_ids))
                if idx == 0 and replace_run_id and not job["rerollWorkId"]:
                    job["replacedRunId"] = replace_run_id
            _log.info(
                "job item done id=%s idx=%d/%d elapsed=%.1fs seed=%s",
                job_id,
                idx + 1,
                len(units),
                float(res.elapsed_sec),
                res.seed,
            )

        with self._lock:
            if job.get("status") in ("cancelled", "completed", "failed"):
                return
            if cancel_ev.is_set():
                should_fin_cancel = True
            else:
                should_fin_cancel = False
                job["status"] = "completed"
                warns_list = list(job.get("warnings") or [])
                has_caption_warn = any("配字" in str(w) for w in warns_list)
                if has_caption_warn:
                    job["stageText"] = f"全部 {len(units)} 张已生成完毕（部分自动配字未完成，已保留无字原图）"
                elif warns_list:
                    job["stageText"] = f"全部 {len(units)} 张已生成完毕（含提示信息，请查看详情）"
                else:
                    job["stageText"] = f"全部 {len(units)} 张已生成完毕"
                job["finishedAt"] = time.time()
                job.pop("_units", None)
                self._clear_active_ref_urls(job_id)
        if should_fin_cancel:
            self._finalize_cancelled(job)


class VideoJobManager:
    """Dedicated concurrent cloud video pool (NEVER acquires gpu_lock; persists task_id for restart recovery)."""

    def __init__(self, presets: PresetBundle, storage: StudioStorage, repo_root: Path | None = None) -> None:
        self.presets = presets
        self.storage = storage
        self.repo_root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancels: dict[str, threading.Event] = {}
        self._lock = threading.RLock()
        self._submit_lock = threading.RLock()
        self._active_procs: dict[str, subprocess.Popen[Any]] = {}
        self._deleting_chars: dict[str, int] = {}
        self._recovery_skip_reasons: dict[str, str] = {}
        # Leaf lock guarding active media URL snapshot so storage._lock never deadlocks with self._lock
        self._active_ref_urls_lock = threading.Lock()
        self._active_ref_urls_map: dict[str, tuple[str, ...]] = {}
        self._shutdown = threading.Event()
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="naiwa-video-pool")
        self._recover_persisted_jobs()

    def _set_active_ref_urls(self, job_id: str, urls: list[str] | set[str] | tuple[str, ...]) -> None:
        cleaned = tuple(dict.fromkeys(str(u).strip().lstrip("/") for u in urls if isinstance(u, str) and str(u).strip()))
        with self._active_ref_urls_lock:
            if cleaned:
                self._active_ref_urls_map[job_id] = cleaned
            else:
                self._active_ref_urls_map.pop(job_id, None)

    def _clear_active_ref_urls(self, job_id: str) -> None:
        with self._active_ref_urls_lock:
            self._active_ref_urls_map.pop(job_id, None)

    def get_active_referenced_urls(self) -> set[str]:
        with self._active_ref_urls_lock:
            out: set[str] = set()
            for tup in self._active_ref_urls_map.values():
                out.update(tup)
            return out

    def _register_active_proc(self, job_id: str, proc: subprocess.Popen[Any] | None) -> None:
        registry = get_global_process_registry()
        old_proc: subprocess.Popen[Any] | None = None
        should_kill = False
        with self._lock:
            old_proc = self._active_procs.pop(job_id, None)
            if proc is not None:
                self._active_procs[job_id] = proc
                cancel_ev = self._cancels.get(job_id)
                should_kill = self._shutdown.is_set() or (cancel_ev is not None and cancel_ev.is_set())
        if old_proc is not None and old_proc is not proc:
            registry.unregister(old_proc)
        if proc is not None:
            reg_ok = registry.register(proc, kind="video_ffmpeg", job_id=job_id)
            if (not reg_ok) or should_kill:
                terminate_process_tree(proc, grace_sec=0.5)

    def _prune_terminal_jobs_locked(self) -> None:
        terminal = [
            (j.get("finishedAt") or j.get("createdAt") or 0, jid)
            for jid, j in self._jobs.items()
            if j.get("status") in ("completed", "failed", "cancelled")
        ]
        if len(terminal) <= MAX_RETAINED_TERMINAL_JOBS:
            return
        terminal.sort()
        for _, jid in terminal[: len(terminal) - MAX_RETAINED_TERMINAL_JOBS]:
            self._jobs.pop(jid, None)
            self._cancels.pop(jid, None)
            self._clear_active_ref_urls(jid)

    def _attach_live_run_index(self, pub: dict[str, Any]) -> dict[str, Any]:
        if pub.get("sessionId") and pub.get("runId"):
            live_idx = self.storage.get_run_index(pub["sessionId"], pub["runId"])
            if live_idx is not None:
                pub["activeRunIndex"] = live_idx
        return pub

    def _public_job_locked(self, job: dict[str, Any]) -> dict[str, Any]:
        return copy.deepcopy({k: v for k, v in job.items() if not k.startswith("_")})

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            j = self._jobs.get(job_id)
            pub = self._public_job_locked(j) if j else None
        return self._attach_live_run_index(pub) if pub else None

    def list_active_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            active = [
                self._public_job_locked(j)
                for j in self._jobs.values()
                if j.get("status") in ("queued", "running")
            ]
        for pub in active:
            self._attach_live_run_index(pub)
        active.sort(key=lambda item: _safe_sort_ts(item.get("createdAt")))
        return active

    def get_active_tasks_summary(self) -> dict[str, Any]:
        with self._lock:
            active_raw = [j for j in self._jobs.values() if j.get("status") in ("queued", "running")]
            submitting = sum(1 for j in active_raw if j.get("submitting") and not j.get("remoteTaskId"))
            polling = sum(1 for j in active_raw if j.get("remoteTaskId"))
            pubs = [self._public_job_locked(j) for j in active_raw]
        for pub in pubs:
            self._attach_live_run_index(pub)
        pubs.sort(key=lambda item: _safe_sort_ts(item.get("createdAt")))
        return {
            "count": len(pubs),
            "submitting": submitting,
            "polling": polling,
            "jobs": pubs,
        }

    def cancel_job(self, job_id: str) -> bool:
        discard_target: tuple[str | None, str | None] | None = None
        proc_to_kill: subprocess.Popen[Any] | None = None
        with self._lock:
            ev = self._cancels.get(job_id)
            job = self._jobs.get(job_id)
            if not ev or not job:
                return False
            if job["status"] in ("completed", "failed", "cancelled"):
                return False
            ev.set()
            job["cancelRequested"] = True
            proc_to_kill = self._active_procs.get(job_id)
            if job["status"] == "queued":
                job["status"] = "cancelled"
                job["stageText"] = "已取消视频任务"
                job["finishedAt"] = time.time()
                job.pop("_spec", None)
                self._clear_active_ref_urls(job_id)
                if not job["items"]:
                    discard_target = (job["sessionId"], job["runId"])
                    job["runId"] = None
                    job["activeRunIndex"] = None
            self._recovery_skip_reasons.pop(job_id, None)
        # Atomically remove recovery record so explicit cancel ALWAYS beats shutdown pause (CS-EDGE-02)
        try:
            self.storage.remove_cloud_video_job(job_id)
        except Exception as exc:
            _log.warning("failed to remove recovery record for cancelled video job %s: %s", job_id, exc)
        if proc_to_kill is not None:
            terminate_process_tree(proc_to_kill, grace_sec=0.5)
        get_global_process_registry().terminate_by_job(job_id, grace_sec=0.5)
        if discard_target:
            self.storage.discard_empty_run(*discard_target)
        return True

    def cancel_jobs_for_run(self, run_id: str) -> None:
        targets: list[str] = []
        with self._lock:
            for jid, j in self._jobs.items():
                if j["status"] in ("queued", "running") and j.get("runId") == run_id:
                    targets.append(jid)
        for jid in targets:
            self.cancel_job(jid)

    def cancel_jobs_for_works(self, work_ids: list[str], *, hard_delete: bool = False) -> None:
        id_set = {str(w).strip() for w in work_ids if str(w).strip()}
        if not id_set:
            return
        targets: list[str] = []
        with self._lock:
            for jid, j in self._jobs.items():
                if j["status"] not in ("queued", "running"):
                    continue
                ref_ids = {str(x) for x in (j.get("_referencedWorkIds") or ()) if x}
                if j.get("sourceWorkId"):
                    ref_ids.add(str(j["sourceWorkId"]))
                if not (ref_ids & id_set):
                    continue
                # Never kill an already-billed remote task or a running task on soft-delete
                if j.get("remoteTaskId"):
                    continue
                if not hard_delete and j["status"] != "queued":
                    continue
                targets.append(jid)
        for jid in targets:
            self.cancel_job(jid)

    def cancel_all_pending(self) -> None:
        targets: list[str] = []
        with self._lock:
            for jid, j in self._jobs.items():
                if j["status"] in ("queued", "running"):
                    targets.append(jid)
        for jid in targets:
            self.cancel_job(jid)

    def begin_delete_char(self, cid: str) -> list[str]:
        with self._submit_lock:
            matching_ids: list[str] = []
            with self._lock:
                self._deleting_chars[cid] = self._deleting_chars.get(cid, 0) + 1
                with self._active_ref_urls_lock:
                    ref_map_snap = dict(self._active_ref_urls_map)
                for jid, job in self._jobs.items():
                    if job.get("status") not in ("queued", "running"):
                        continue
                    spec = job.get("_spec") or {}
                    spec_cids = spec.get("charIds") or job.get("_charIds") or []
                    ref_urls = list(job.get("_referencedUrls") or ()) + list(ref_map_snap.get(jid, ()))
                    if spec.get("sourceImgUrl"):
                        ref_urls.append(str(spec["sourceImgUrl"]))
                    if cid in spec_cids or JobManager._urls_reference_custom_char(ref_urls, cid):
                        matching_ids.append(jid)
        for jid in matching_ids:
            self.cancel_job(jid)
        return matching_ids

    def has_pending_recovery_for_char(self, cid: str) -> bool:
        """Return True if any persisted pending cloud_video_jobs record references `cid` or `data/custom_chars/<cid>/` (B-21)."""
        try:
            records = self.storage.list_cloud_video_jobs()
        except Exception:
            return False
        for rec in records:
            if not isinstance(rec, dict):
                continue
            rec_cids = rec.get("char_ids") or []
            if cid in rec_cids:
                return True
            rec_urls = self.storage._iter_video_job_media_urls(rec)
            if JobManager._urls_reference_custom_char(rec_urls, cid):
                return True
        return False

    def end_delete_char(self, cid: str) -> None:
        with self._lock:
            rem = self._deleting_chars.get(cid, 0) - 1
            if rem <= 0:
                self._deleting_chars.pop(cid, None)
            else:
                self._deleting_chars[cid] = rem

    def wait_for_jobs_by_ids(self, job_ids: list[str], timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with self._lock:
                still_active = any(
                    (self._jobs.get(jid) or {}).get("status") in ("queued", "running")
                    for jid in job_ids
                )
            if not still_active:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.04)

    def wait_for_jobs_for_char(self, cid: str, timeout: float = 3.0) -> bool:
        """Cancel queued/running video jobs referencing `cid` and wait up to `timeout` for them to exit."""
        matching_ids = self.begin_delete_char(cid)
        try:
            return self.wait_for_jobs_by_ids(matching_ids, timeout=timeout)
        finally:
            self.end_delete_char(cid)

    def shutdown(self, timeout: float = 5.0) -> None:
        """Gracefully stop local video workers, waiting for in-flight submit POSTs so billed `task_id` is saved."""
        deadline = time.monotonic() + max(0.5, timeout)
        self._shutdown.set()
        queued_unsubmitted_ids: list[str] = []
        inflight_submit_events: list[tuple[str, threading.Event]] = []
        with self._lock:
            for jid, job in self._jobs.items():
                status = job.get("status")
                if status == "queued" and not job.get("remoteTaskId"):
                    queued_unsubmitted_ids.append(jid)
                elif status == "running" and job.get("submitting") and not job.get("remoteTaskId"):
                    sub_ev = job.get("_submitDone")
                    if isinstance(sub_ev, threading.Event):
                        inflight_submit_events.append((jid, sub_ev))
        for jid in queued_unsubmitted_ids:
            self.cancel_job(jid)

        if inflight_submit_events:
            submit_wait_cap = min(max(0.5, deadline - time.monotonic()), 5.0)
            submit_deadline = time.monotonic() + submit_wait_cap
            for jid, sub_ev in inflight_submit_events:
                rem = submit_deadline - time.monotonic()
                if rem <= 0:
                    _log.warning("video job %s still submitting at shutdown timeout", jid)
                    continue
                if not sub_ev.wait(timeout=rem):
                    _log.warning("video job %s did not return task_id before shutdown window elapsed", jid)

        grace = max(0.2, min(1.5, deadline - time.monotonic()))
        get_global_process_registry().seal_and_terminate_all(
            kind="video_ffmpeg",
            grace_sec=grace,
            seal=False,
        )
        with self._lock:
            procs = list(self._active_procs.values())
        _terminate_procs_parallel(procs, grace_sec=grace, deadline=deadline, prefix="naiwa-vid-kill")

        worker_wait_end = min(deadline, time.monotonic() + 0.8)
        while time.monotonic() < worker_wait_end:
            with self._lock:
                still_busy = any(j.get("status") == "running" and not j.get("submitting") for j in self._jobs.values())
            if not still_busy:
                break
            time.sleep(0.04)

        self._pool.shutdown(wait=False, cancel_futures=True)

    def _resolve_valid_local_mp4(self, raw_name: Any) -> Path | None:
        name = str(raw_name or "").strip().replace("\\", "/")
        if not name or name.startswith("/") or ".." in name.split("/") or "\x00" in name or ":" in name:
            return None
        try:
            outputs_raw = self.storage.media_roots["outputs"]
            if _is_link_or_junction(outputs_raw):
                return None
            outputs_resolved = outputs_raw.resolve()
            cur = outputs_resolved
            for seg in name.split("/"):
                if not seg or seg == ".":
                    continue
                cur = cur / seg
                if _is_link_or_junction(cur):
                    return None
            cand = cur.resolve()
            if not cand.is_relative_to(outputs_resolved):
                return None
            if not cand.is_file():
                return None
            if cand.stat().st_size <= 0:
                return None
            # Reject raw HLS playlists saved before remux so recovery never treats .m3u8 text as MP4
            with open(cand, "rb") as fh:
                head = fh.read(32)
            if head.lstrip().startswith(b"#EXTM3U"):
                return None
            return cand
        except OSError:
            return None

    def _evaluate_recovery_eligibility(
        self,
        rec: dict[str, Any],
        settings: dict[str, Any],
        now: float,
    ) -> tuple[bool, str, bool]:
        if self._resolve_valid_local_mp4(rec.get("local_mp4_path")) is not None:
            return True, "", False
        submitted_at = _parse_finite_timestamp(rec.get("submitted_at"))
        if submitted_at is None:
            return False, "任务提交时间记录已损坏", True
        if (now - submitted_at) > 86400:
            return False, "任务已超过 24 小时有效期", True
        cur_provider = str(settings.get("video_provider") or "").strip()
        cur_base = str(settings.get("video_api_base") or "").strip().rstrip("/")
        cur_backup_base = str(settings.get("video_backup_base") or "").strip().rstrip("/")
        cur_key = str(settings.get("video_api_key") or "").strip()
        provider = str(rec.get("provider") or "").strip()
        rec_base = str(rec.get("api_base") or "").strip().rstrip("/")
        rec_auth = str(rec.get("auth_mode") or settings.get("video_auth_mode") or "auto").strip()
        if cur_provider and cur_provider != provider:
            return False, f"当前视频平台（{cur_provider}）与任务原平台（{provider}）不同", False
        if rec_base:
            matches_primary = bool(cur_base) and _same_cloud_credential_scope(rec_base, cur_base)
            matches_backup = bool(cur_backup_base) and _same_cloud_credential_scope(rec_base, cur_backup_base)
            if not (matches_primary or matches_backup):
                return False, "当前视频接口地址与任务提交时的主/备用地址不一致，切回原地址后可恢复", False
        elif not cur_base:
            return False, "尚未配置视频接口地址", False
        if not cur_key and not is_video_key_optional(rec_auth, cur_base):
            return False, "缺少对应的视频 API Key", False
        return True, "", False

    def _schedule_recovery_record(self, rec: dict[str, Any], submitted_at: float, duration_sec: int) -> dict[str, Any]:
        jid = str(rec["job_id"]).strip()
        tid = str(rec["task_id"]).strip()
        provider = str(rec["provider"]).strip()
        model = str(rec["model"]).strip()
        cancel_ev = threading.Event()
        rec_urls = self.storage._iter_video_job_media_urls(rec)
        job = {
            "id": jid,
            "jobType": "video",
            "status": "queued",
            "provider": provider,
            "model": model,
            "mode": str(rec.get("mode") or "i2v"),
            "durationSec": duration_sec,
            "resolution": str(rec.get("resolution") or "720P"),
            "sessionId": rec.get("session_id"),
            "runId": rec.get("run_id"),
            "activeRunIndex": None,
            "sourceWorkId": rec.get("source_work_id"),
            "totalCount": 1,
            "completedCount": 0,
            "currentIndex": 1,
            "stepCurrent": 12,
            "stepTotal": 100,
            "stageText": "正在恢复重启前未完成的云端视频任务…",
            "items": [],
            "conflictsResolved": [],
            "warnings": [],
            "error": None,
            "errorCategory": None,
            "traceIds": {"body_task_id": tid},
            "remoteTaskId": tid,
            "submitting": False,
            "cancelRequested": False,
            "createdAt": submitted_at,
            "finishedAt": None,
            "_charIds": list(rec.get("char_ids") or []),
            "_referencedWorkIds": [str(rec["source_work_id"])] if rec.get("source_work_id") else [],
            "_referencedUrls": list(rec_urls),
        }
        already_live: dict[str, Any] | None = None
        with self._lock:
            existing = self._jobs.get(jid)
            if existing and existing.get("status") in ("queued", "running"):
                already_live = self._public_job_locked(existing)
            else:
                self._jobs[jid] = job
                self._cancels[jid] = cancel_ev
                self._recovery_skip_reasons.pop(jid, None)
                self._set_active_ref_urls(jid, rec_urls)
                snapshot = self._public_job_locked(job)
        if already_live is not None:
            return self._attach_live_run_index(already_live)
        try:
            self._pool.submit(self._run_recovered_job_guarded, jid, copy.deepcopy(rec))
        except RuntimeError as exc:
            with self._lock:
                self._jobs.pop(jid, None)
                self._cancels.pop(jid, None)
            self._clear_active_ref_urls(jid)
            raise ValueError("服务正在关闭，无法恢复视频任务") from exc
        return snapshot

    def _recover_persisted_jobs(self) -> None:
        try:
            records = self.storage.list_cloud_video_jobs()
        except Exception:
            return
        if not records:
            return
        now = time.time()
        settings = self.storage.get_internal_settings()
        seen_dedup: set[tuple[str, str, str]] = set()
        for rec in records:
            try:
                if not isinstance(rec, dict):
                    continue
                jid = str(rec.get("job_id") or "").strip()
                tid = str(rec.get("task_id") or "").strip()
                provider = str(rec.get("provider") or "").strip()
                model = str(rec.get("model") or "").strip()
                rec_base = str(rec.get("api_base") or "").strip().rstrip("/")
                submitted_at = _parse_finite_timestamp(rec.get("submitted_at"))
                duration_sec = _parse_persisted_duration(rec.get("duration_sec"), default=5)
                if not jid or not tid or not provider or not model or submitted_at is None or duration_sec is None:
                    _log.warning("drop corrupt persisted video recovery record jid=%s", jid or "<empty>")
                    if jid:
                        self.storage.remove_cloud_video_job(jid)
                    continue
                dedup_key = (provider, rec_base.lower(), tid)
                if dedup_key in seen_dedup:
                    _log.warning("drop duplicate persisted video recovery record jid=%s task_id=%s", jid, tid)
                    self.storage.remove_cloud_video_job(jid)
                    continue
                seen_dedup.add(dedup_key)
                has_local_mp4 = self._resolve_valid_local_mp4(rec.get("local_mp4_path")) is not None
                if (not has_local_mp4) and (now - submitted_at) > 86400:
                    self.storage.remove_cloud_video_job(jid)
                    with self._lock:
                        self._recovery_skip_reasons.pop(jid, None)
                    if rec.get("session_id") and rec.get("run_id"):
                        self.storage.discard_empty_run(str(rec["session_id"]), str(rec["run_id"]))
                    continue
                ok, reason, _ = self._evaluate_recovery_eligibility(rec, settings, now)
                if not ok:
                    with self._lock:
                        self._recovery_skip_reasons[jid] = reason
                    _log.warning("skip recovering video job %s: %s", jid, reason)
                    continue
                self._schedule_recovery_record(rec, submitted_at, duration_sec)
            except Exception as exc:
                _log.warning("failed to schedule recovered video job: %s", exc)

    def get_recovery_jobs(self) -> list[dict[str, Any]]:
        try:
            records = self.storage.list_cloud_video_jobs()
        except Exception:
            return []
        now = time.time()
        settings = self.storage.get_internal_settings()
        out: list[dict[str, Any]] = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            jid = str(rec.get("job_id") or "").strip()
            if not jid:
                continue
            submitted_at = _parse_finite_timestamp(rec.get("submitted_at"))
            duration_sec = _parse_persisted_duration(rec.get("duration_sec"), default=5)
            with self._lock:
                live = self._jobs.get(jid)
                live_status = str(live.get("status")) if live else "pending"
                saved_reason = self._recovery_skip_reasons.get(jid, "")
            if submitted_at is None or duration_sec is None:
                recoverable, reason, expired = False, "恢复记录已损坏（时间或时长字段无效）", True
            else:
                recoverable, reason, expired = self._evaluate_recovery_eligibility(rec, settings, now)
                if not reason and saved_reason and live_status == "pending":
                    reason = saved_reason
            out.append(
                {
                    "jobId": jid,
                    "taskId": str(rec.get("task_id") or ""),
                    "provider": str(rec.get("provider") or ""),
                    "model": str(rec.get("model") or ""),
                    "mode": str(rec.get("mode") or "i2v"),
                    "durationSec": duration_sec if duration_sec is not None else 0,
                    "resolution": str(rec.get("resolution") or "720P"),
                    "label": str(rec.get("label") or "云端视频"),
                    "sessionId": rec.get("session_id"),
                    "runId": rec.get("run_id"),
                    "submittedAt": submitted_at,
                    "pausedReason": str(rec.get("paused_reason") or ""),
                    "hasLocalMp4": self._resolve_valid_local_mp4(rec.get("local_mp4_path")) is not None,
                    "expired": expired,
                    "liveStatus": live_status,
                    "recoverable": recoverable,
                    "skipReason": reason,
                }
            )
        return out

    def retry_recovery_job(self, job_id: str) -> tuple[int, dict[str, Any]]:
        with self._submit_lock:
            if self._shutdown.is_set():
                raise ValueError("服务正在关闭，无法重试恢复任务")
            records = self.storage.list_cloud_video_jobs()
            rec = next((r for r in records if isinstance(r, dict) and str(r.get("job_id") or "").strip() == job_id), None)
            if rec is None:
                return HTTPStatus.NOT_FOUND, {"error": "未找到该待恢复视频任务"}
            already_live: dict[str, Any] | None = None
            with self._lock:
                live = self._jobs.get(job_id)
                if live and live.get("status") in ("queued", "running"):
                    already_live = self._public_job_locked(live)
            if already_live is not None:
                return HTTPStatus.OK, self._attach_live_run_index(already_live)
            submitted_at = _parse_finite_timestamp(rec.get("submitted_at"))
            duration_sec = _parse_persisted_duration(rec.get("duration_sec"), default=5)
            if submitted_at is None or duration_sec is None:
                self.storage.remove_cloud_video_job(job_id)
                raise ValueError("该恢复记录已损坏，已自动清理")
            now = time.time()
            settings = self.storage.get_internal_settings()
            ok, reason, expired = self._evaluate_recovery_eligibility(rec, settings, now)
            if expired:
                self.storage.remove_cloud_video_job(job_id)
                if rec.get("session_id") and rec.get("run_id"):
                    self.storage.discard_empty_run(str(rec["session_id"]), str(rec["run_id"]))
                raise ValueError(reason)
            if not ok:
                with self._lock:
                    self._recovery_skip_reasons[job_id] = reason
                raise ValueError(reason)
            snap = self._schedule_recovery_record(rec, submitted_at, duration_sec)
            return HTTPStatus.ACCEPTED, snap

    def discard_recovery_job(self, job_id: str) -> bool:
        with self._submit_lock:
            records = self.storage.list_cloud_video_jobs()
            rec = next((r for r in records if isinstance(r, dict) and str(r.get("job_id") or "").strip() == job_id), None)
            cancelled_live = self.cancel_job(job_id)
            if rec is None and not cancelled_live:
                return False
            self.storage.remove_cloud_video_job(job_id)
            with self._lock:
                self._recovery_skip_reasons.pop(job_id, None)
            if rec is not None and rec.get("session_id") and rec.get("run_id"):
                self.storage.discard_empty_run(str(rec["session_id"]), str(rec["run_id"]))
            return True

    def submit_video_generation(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._submit_lock:
            if self._shutdown.is_set():
                raise ValueError("服务正在关闭，无法提交视频任务")

            settings = self.storage.get_internal_settings()
            custom_chars = self.storage.list_custom_characters()
            vdefaults = self.presets.video_models.get("defaults") or {}

            saved_provider = str(settings.get("video_provider") or "").strip()
            saved_base = str(settings.get("video_api_base") or "").strip().rstrip("/")
            raw_provider = payload.get("provider")
            if raw_provider is not None and not isinstance(raw_provider, str):
                raise ValueError("provider 必须是字符串")
            if raw_provider is not None and raw_provider.strip():
                provider = raw_provider.strip()
                if saved_provider and provider != saved_provider:
                    raise ValueError("当前所选视频平台与设置中已保存的平台不一致，请先在「设置 → 视频接口配置」切换平台并保存对应密钥")
            else:
                provider = saved_provider or str(vdefaults.get("provider") or "dashscope_wan").strip()
            provider_meta = self.presets.get_video_provider(provider, strict=True)
            raw_model = _parse_optional_str(payload.get("model"), "model", "")
            model = (raw_model.strip() or str(settings.get("video_model") or provider_meta.get("default_model") or "")).strip()
            if not model or len(model) > 120:
                raise ValueError("视频模型名称不能为空且不超过 120 字")

            raw_mode = _parse_optional_str(payload.get("mode"), "mode", str(vdefaults.get("mode") or "i2v"))
            mode = (raw_mode.strip() or "i2v").lower()
            if mode not in VALID_VIDEO_MODES:
                raise ValueError(f"不支持的视频生成模式：{mode}")

            raw_dur = payload.get("durationSec", vdefaults.get("duration_sec", 5))
            duration_sec = _parse_finite_int(raw_dur, "视频时长")
            model_spec = find_video_model_spec(self.presets.video_models, provider, model)
            if model_spec:
                min_d = int(model_spec.get("min_duration") or 1)
                max_d = int(model_spec.get("max_duration") or 60)
                if duration_sec < min_d or duration_sec > max_d:
                    raise ValueError(f"模型 {model} 支持的时长范围为 {min_d}–{max_d} 秒")
                allowed_durs = model_spec.get("allowed_durations")
                if isinstance(allowed_durs, list) and allowed_durs and duration_sec not in [int(x) for x in allowed_durs]:
                    raise ValueError(f"模型 {model} 仅支持这些固定时长：{allowed_durs}")
            elif duration_sec < 1 or duration_sec > 60:
                raise ValueError("自定义视频模型时长需在 1–60 秒之间")

            default_res = str(
                (model_spec or {}).get("default_resolution") or vdefaults.get("resolution") or "720P"
            )
            raw_resolution = _parse_optional_str(payload.get("resolution"), "resolution", default_res)
            resolution = _validate_video_resolution(raw_resolution.strip() or default_res, model_spec, model)
            default_ratio = str(vdefaults.get("ratio") or "adaptive")
            raw_ratio = _parse_optional_str(payload.get("ratio"), "ratio", default_ratio)
            ratio = _validate_video_ratio(raw_ratio.strip() or default_ratio, model_spec)
            generate_audio = bool(_parse_optional_bool(payload.get("generateAudio"), "generateAudio", False))

            gif_auto_max = int(vdefaults.get("gif_auto_max_sec") or 8)
            auto_gif_opt = _parse_optional_bool(payload.get("autoGif"), "autoGif", None)
            auto_gif = (duration_sec <= gif_auto_max) if auto_gif_opt is None else bool(auto_gif_opt)
            raw_fps = payload.get("gifFps", vdefaults.get("gif_fps", 12))
            gif_fps = max(8, min(24, _parse_finite_int(raw_fps, "GIF 帧率")))
            raw_width = payload.get("gifWidth", vdefaults.get("gif_width", 480))
            gif_width = max(200, min(960, _parse_finite_int(raw_width, "GIF 宽度")))
            raw_max_mb = payload.get("gifMaxMb", 0)
            gif_max_mb = max(0.0, _parse_finite_float(raw_max_mb, "GIF 文件大小上限", default=0.0, allow_none=True))

            use_orig_image = bool(_parse_optional_bool(payload.get("useOriginalImage"), "useOriginalImage", False))

            def _pick_item_img_url(item: dict[str, Any]) -> str:
                if use_orig_image:
                    return str(item.get("image") or item.get("captionedImage") or "")
                return str(item.get("captionedImage") or item.get("image") or "")

            source_work_id = _parse_optional_str(payload.get("sourceWorkId"), "sourceWorkId", "").strip() or None
            session_id = _parse_optional_str(payload.get("sessionId"), "sessionId", "").strip() or None
            source_img_url = ""
            first_frame_path: Path | None = None
            label = "云端视频"
            char_ids: list[str] = []
            referenced_work_ids: set[str] = set()
            referenced_urls: set[str] = set()

            if source_work_id:
                found = self.storage.find_work(source_work_id)
                if not found:
                    raise ValueError("来源作品不存在或已被删除")
                referenced_work_ids.add(source_work_id)
                src_sess, _, src_item = found
                if not session_id:
                    session_id = src_sess["id"]
                char_ids = list(src_item.get("charIds") or ([src_item["charId"]] if src_item.get("charId") else []))
                label = f"{src_item.get('label') or '作品'} · 视频"
                source_img_url = _pick_item_img_url(src_item)
                if source_img_url:
                    referenced_urls.add(source_img_url.lstrip("/"))
                if mode in ("i2v", "fl2v") and source_img_url:
                    first_frame_path = self.storage.resolve_media_url(source_img_url)
                    if first_frame_path is None:
                        raise ValueError("来源作品图片文件不存在或不可读取")
                    if not _is_static_image_path(first_frame_path):
                        raise ValueError("首帧必须是静态图片格式（PNG / JPG / JPEG / WebP），不支持视频或动图文件")
            elif session_id and self.storage.get_session(session_id) is None:
                raise ValueError("指定的会话不存在或已被删除")

            known_char_ids = {str(v["id"]) for v in self.presets.variants if v.get("id")} | {
                str(c["id"]) for c in custom_chars if c.get("id")
            }
            if payload.get("charIds") is not None:
                raw_cids = _parse_str_list(payload.get("charIds"), "charIds")
                valid_cids = [cid for cid in raw_cids if cid in known_char_ids]
                char_ids = valid_cids if valid_cids else [self.presets.defaults["char_id"]]
            else:
                char_ids = [cid for cid in char_ids if cid in known_char_ids]
            if not char_ids:
                char_ids = [self.presets.defaults["char_id"]]
            with self._lock:
                if any(cid in self._deleting_chars for cid in char_ids):
                    raise ValueError("所选角色正在删除中，请稍后再试")

            raw_first_url = _parse_optional_str(payload.get("firstFrameUrl"), "firstFrameUrl", "").strip()
            if first_frame_path is None and raw_first_url:
                resolved_f = self.storage.resolve_media_url(raw_first_url)
                if resolved_f is None:
                    raise ValueError("首帧图片地址无效或文件不存在")
                if not _is_static_image_path(resolved_f):
                    raise ValueError("首帧必须是静态图片格式（PNG / JPG / JPEG / WebP），不支持视频或动图文件")
                first_frame_path = resolved_f
                source_img_url = raw_first_url.lstrip("/")
                referenced_urls.add(source_img_url)

            last_frame_path: Path | None = None
            last_work_id = _parse_optional_str(payload.get("lastFrameWorkId"), "lastFrameWorkId", "").strip()
            raw_last_url = _parse_optional_str(payload.get("lastFrameUrl"), "lastFrameUrl", "").strip()
            if last_work_id:
                lf_found = self.storage.find_work(last_work_id)
                if not lf_found:
                    raise ValueError("尾帧来源作品不存在")
                referenced_work_ids.add(last_work_id)
                lf_url = _pick_item_img_url(lf_found[2])
                if lf_url:
                    referenced_urls.add(lf_url.lstrip("/"))
                last_frame_path = self.storage.resolve_media_url(lf_url)
                if last_frame_path is None:
                    raise ValueError("尾帧作品图片文件不存在")
                if not _is_static_image_path(last_frame_path):
                    raise ValueError("尾帧必须是静态图片格式（PNG / JPG / JPEG / WebP），不支持视频或动图文件")
            elif raw_last_url:
                last_frame_path = self.storage.resolve_media_url(raw_last_url)
                if last_frame_path is None:
                    raise ValueError("尾帧图片地址无效或文件不存在")
                if not _is_static_image_path(last_frame_path):
                    raise ValueError("尾帧必须是静态图片格式（PNG / JPG / JPEG / WebP），不支持视频或动图文件")
                referenced_urls.add(raw_last_url.lstrip("/"))

            raw_ref_wids = payload.get("refWorkIds")
            ref_work_ids = (
                _parse_str_list(raw_ref_wids, "refWorkIds", allow_empty=True)
                if raw_ref_wids is not None
                else []
            )
            raw_ref_urls = payload.get("refUrls")
            ref_urls = (
                _parse_str_list(raw_ref_urls, "refUrls", allow_empty=True)
                if raw_ref_urls is not None
                else []
            )
            include_sheet = bool(_parse_optional_bool(payload.get("includeCharSheet"), "includeCharSheet", False))

            ref_images: list[Path] = []
            max_refs = max(1, int((model_spec or {}).get("max_ref_images") or 4))
            if mode == "r2v":
                for rwid in ref_work_ids:
                    rf = self.storage.find_work(rwid)
                    if not rf:
                        raise ValueError(f"参考图作品不存在或已被删除：{rwid}")
                    referenced_work_ids.add(rwid)
                    rurl = _pick_item_img_url(rf[2])
                    if rurl:
                        referenced_urls.add(rurl.lstrip("/"))
                    rp = self.storage.resolve_media_url(rurl)
                    if rp is None:
                        raise ValueError(f"参考图作品图片文件不存在：{rwid}")
                    if not _is_static_image_path(rp):
                        raise ValueError(f"参考图作品必须是静态图片格式（PNG / JPG / JPEG / WebP）：{rwid}")
                    ref_images.append(rp)
                for rurl in ref_urls:
                    rp = self.storage.resolve_media_url(rurl)
                    if rp is None:
                        raise ValueError(f"参考图地址无效或文件不存在：{rurl}")
                    if not _is_static_image_path(rp):
                        raise ValueError(f"参考图必须是静态图片格式（PNG / JPG / JPEG / WebP）：{rurl}")
                    referenced_urls.add(rurl.lstrip("/"))
                    ref_images.append(rp)
                if include_sheet:
                    remaining_slots = max(0, max_refs - len(ref_images))
                    for cid in char_ids[:remaining_slots]:
                        ch = self.presets.get_variant(cid, custom_chars, strict=False)
                        sp = str(ch.get("sheet_path") or "").strip()
                        if sp:
                            rp = self.storage.resolve_media_url(sp)
                            if rp is None and sp.startswith("assets/"):
                                cand_p = self.presets.resolve_path(sp)
                                rp = cand_p if cand_p.is_file() else None
                            if rp is not None and _is_static_image_path(rp):
                                if sp.lstrip("/").startswith("data/"):
                                    referenced_urls.add(sp.lstrip("/"))
                                ref_images.append(rp)
                if not ref_images and source_img_url:
                    sp = self.storage.resolve_media_url(source_img_url)
                    if sp is not None:
                        if not _is_static_image_path(sp):
                            raise ValueError("参考图必须是静态图片格式（PNG / JPG / JPEG / WebP），不支持视频或动图文件")
                        referenced_urls.add(source_img_url.lstrip("/"))
                        ref_images.append(sp)
                if len(ref_images) > max_refs:
                    raise ValueError(f"模型 {model} 最多支持 {max_refs} 张参考图片，当前已选择 {len(ref_images)} 张")

            motion_preset_id = _parse_optional_str(
                payload.get("motionPresetId"),
                "motionPresetId",
                str(vdefaults.get("motion_preset_id") or "gentle_blink"),
            ).strip() or "gentle_blink"
            custom_motion = _parse_optional_str(payload.get("customMotion"), "customMotion", "")[:600]
            compiled = compile_video_prompt(
                self.presets,
                char_ids,
                motion_preset_id=motion_preset_id,
                custom_motion=custom_motion,
                mode=mode,
                custom_chars=custom_chars,
            )
            user_neg = _parse_optional_str(payload.get("negativePrompt"), "negativePrompt", "")[:300].strip()
            neg_prompt = f"{compiled['negative_prompt']}, {user_neg}" if user_neg else compiled["negative_prompt"]

            video_req = VideoGenRequest(
                prompt=compiled["prompt"],
                mode=mode,
                first_frame=first_frame_path if mode in ("i2v", "fl2v") else None,
                last_frame=last_frame_path if mode == "fl2v" else None,
                ref_images=ref_images if mode == "r2v" else [],
                duration_sec=duration_sec,
                resolution=resolution,
                ratio=ratio,
                generate_audio=generate_audio,
                negative_prompt=neg_prompt,
                model=model,
            )

            raw_api_base = payload.get("apiBase")
            if raw_api_base is not None and str(raw_api_base).strip():
                req_api_base = str(raw_api_base).strip().rstrip("/")
                if req_api_base != saved_base:
                    raise ValueError("不允许在生成请求中临时更改视频接口地址，请先在「设置 → 视频接口配置」保存新地址与对应密钥")

            eff_settings = dict(settings)
            eff_settings["video_provider"] = provider
            eff_settings["video_model"] = model
            adapter = create_video_backend(
                eff_settings,
                catalog=self.presets.video_models,
                tmp_dir=self.storage.tmp_dir,
                data_dir=self.storage.state_dir,
            )
            # Fail fast BEFORE allocating an empty session run
            adapter.validate_request(video_req, model)

            run_meta: dict[str, Any] = {"kind": "video"}
            if not session_id:
                run_meta["charIds"] = char_ids
            session_id, run_id, active_run_idx, _ = self.storage.begin_run_in_session(
                session_id,
                run_meta,
                keep_versions=True,
            )

            job_id = f"vjob_{uuid.uuid4().hex[:12]}"
            cancel_ev = threading.Event()
            job = {
                "id": job_id,
                "jobType": "video",
                "status": "queued",
                "provider": provider,
                "model": model,
                "mode": mode,
                "durationSec": duration_sec,
                "resolution": resolution,
                "sessionId": session_id,
                "runId": run_id,
                "activeRunIndex": active_run_idx,
                "sourceWorkId": source_work_id,
                "totalCount": 1,
                "completedCount": 0,
                "currentIndex": 0,
                "stepCurrent": 0,
                "stepTotal": 100,
                "stageText": f"视频任务已加入队列（{model} · {duration_sec}s）…",
                "items": [],
                "conflictsResolved": compiled["conflicts_resolved"],
                "warnings": [],
                "error": None,
                "errorCategory": None,
                "traceIds": {},
                "remoteTaskId": "",
                "submitting": False,
                "cancelRequested": False,
                "createdAt": time.time(),
                "finishedAt": None,
                "_referencedWorkIds": sorted(referenced_work_ids),
                "_referencedUrls": sorted(referenced_urls),
                "_spec": {
                    "adapter": adapter,
                    "req": video_req,
                    "charIds": char_ids,
                    "label": label,
                    "sourceImgUrl": source_img_url,
                    "autoGif": auto_gif,
                    "gifFps": gif_fps,
                    "gifWidth": gif_width,
                    "gifMaxMb": gif_max_mb,
                    "ffmpegPath": str(settings.get("ffmpeg_path") or "").strip() or None,
                },
            }
            with self._lock:
                if self._shutdown.is_set():
                    if session_id and run_id:
                        self.storage.discard_empty_run(session_id, run_id)
                    raise ValueError("服务正在关闭，无法提交视频任务")
                self._prune_terminal_jobs_locked()
                self._jobs[job_id] = job
                self._cancels[job_id] = cancel_ev
                self._set_active_ref_urls(job_id, referenced_urls)
                snapshot = self._public_job_locked(job)
            _log.info("video job queued id=%s provider=%s model=%s mode=%s dur=%ds", job_id, provider, model, mode, duration_sec)
            try:
                self._pool.submit(self._run_job_guarded, job_id)
            except RuntimeError as exc:
                self.cancel_job(job_id)
                raise ValueError("服务正在关闭，无法提交视频任务") from exc
            return snapshot

    @staticmethod
    def _cleanup_media_files(*paths: Path | None) -> None:
        for p in paths:
            if p is not None:
                unlink_file_with_retry(p, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)

    def _mp4_rel_in_outputs(self, mp4_path: Path) -> str:
        try:
            return mp4_path.resolve().relative_to(self.storage.outputs_dir.resolve()).as_posix()
        except (ValueError, OSError):
            return mp4_path.name

    def _pause_for_shutdown(
        self,
        job_id: str,
        job: dict[str, Any],
        mp4_path: Path | None = None,
        *,
        poster_path: Path | None = None,
        gif_path: Path | None = None,
    ) -> None:
        """Pause a video job cleanly on app shutdown, keeping paid MP4, recovery record & run_id intact (CS-VID-02)."""
        self._cleanup_media_files(poster_path, gif_path)
        should_cancel = False
        with self._lock:
            cancel_ev = self._cancels.get(job_id)
            if job.get("status") in ("cancelled", "completed", "failed"):
                return
            if bool(job.get("cancelRequested")) or (cancel_ev is not None and cancel_ev.is_set()):
                should_cancel = True
            else:
                job["status"] = "interrupted"
                job["submitting"] = False
                job["stageText"] = "服务关闭前已暂停，已保留恢复记录（及已下载视频），下次启动可继续处理"
                job.pop("_spec", None)
                remote_tid = str(job.get("remoteTaskId") or "")
                if remote_tid:
                    try:
                        patch: dict[str, Any] = {"paused_reason": "shutdown"}
                        if mp4_path is not None and mp4_path.is_file() and mp4_path.stat().st_size > 0:
                            patch["local_mp4_path"] = self._mp4_rel_in_outputs(mp4_path)
                        self.storage.update_cloud_video_job(job_id, patch)
                    except Exception as exc:
                        _log.warning("failed to update paused recovery record for %s: %s", job_id, exc)
        if should_cancel:
            if mp4_path is not None:
                unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            self._finalize_cancelled(job)

    def _handle_job_exception(self, job_id: str, exc: Exception) -> None:
        _log.exception("video job failed id=%s err=%s", job_id, exc)
        discard_target = None
        err_cat = getattr(exc, "category", None)
        err_traces = getattr(exc, "trace_ids", None) or {}
        keep_for_recovery = err_cat in ("timeout", "network") or bool(getattr(exc, "retryable", False))
        cancel_job_obj: dict[str, Any] | None = None
        pause_job_obj: dict[str, Any] | None = None
        with self._lock:
            j = self._jobs.get(job_id)
            cancel_ev = self._cancels.get(job_id)
            if not j:
                return
            j["submitting"] = False
            sub_ev = j.get("_submitDone")
            if isinstance(sub_ev, threading.Event):
                sub_ev.set()
            if j["status"] in ("cancelled", "completed", "failed"):
                return
            # Priority 1: Explicit cancel ALWAYS beats shutdown pause & generic failures (SRV-08 / CS-EDGE-02)
            if (cancel_ev is not None and cancel_ev.is_set()) or j.get("cancelRequested"):
                cancel_job_obj = j
            # Priority 2: Shutdown pause NEVER deletes recovery record or run_id (CS-VID-02)
            elif self._shutdown.is_set() and (j.get("remoteTaskId") or keep_for_recovery):
                pause_job_obj = j
            else:
                tid = str(j.get("remoteTaskId") or err_traces.get("body_task_id") or "").strip()
                msg = _format_user_facing_exception(exc, "视频生成时遇到意外错误，请稍后重试或导出诊断包查看详情。")
                if tid and tid not in msg:
                    msg = f"{msg}（远端任务编号：{tid}）"
                j["status"] = "failed"
                j["error"] = msg
                j["errorCategory"] = err_cat
                if err_traces:
                    j.setdefault("traceIds", {}).update(dict(err_traces))
                j["stageText"] = f"视频生成失败：{msg}"
                j["finishedAt"] = time.time()
                j.pop("_spec", None)
                self._active_procs.pop(job_id, None)
                self._clear_active_ref_urls(job_id)
                # Keep BOTH cloud_video_jobs.json AND run_id intact when awaiting restart recovery (SRV-01)
                if not j["items"] and not keep_for_recovery:
                    discard_target = (j["sessionId"], j["runId"])
                    j["runId"] = None
                    j["activeRunIndex"] = None
        if cancel_job_obj is not None:
            self._finalize_cancelled(cancel_job_obj)
            return
        if pause_job_obj is not None:
            self._pause_for_shutdown(job_id, pause_job_obj)
            return
        if not keep_for_recovery:
            self.storage.remove_cloud_video_job(job_id)
        if discard_target:
            self.storage.discard_empty_run(*discard_target)

    def _run_job_guarded(self, job_id: str) -> None:
        try:
            self._execute_job(job_id)
        except Exception as exc:
            self._handle_job_exception(job_id, exc)

    def _run_recovered_job_guarded(self, job_id: str, rec: dict[str, Any]) -> None:
        try:
            self._resume_persisted_job(job_id, rec)
        except Exception as exc:
            self._handle_job_exception(job_id, exc)

    def _finalize_cancelled(self, job: dict[str, Any]) -> None:
        discard_target = None
        jid = str(job.get("id") or "")
        with self._lock:
            job["submitting"] = False
            sub_ev = job.get("_submitDone")
            if isinstance(sub_ev, threading.Event):
                sub_ev.set()
            if job.get("status") in ("completed", "failed", "cancelled"):
                return
            job["status"] = "cancelled"
            job["stageText"] = "已取消视频任务"
            job["finishedAt"] = time.time()
            job.pop("_spec", None)
            if jid:
                self._active_procs.pop(jid, None)
                self._clear_active_ref_urls(jid)
            if not job["items"]:
                discard_target = (job["sessionId"], job["runId"])
                job["runId"] = None
                job["activeRunIndex"] = None
            self._recovery_skip_reasons.pop(jid, None)
        if jid:
            self.storage.remove_cloud_video_job(jid)
        if discard_target:
            self.storage.discard_empty_run(*discard_target)

    def _finalize_downloaded_video(
        self,
        job_id: str,
        job: dict[str, Any],
        cancel_ev: threading.Event,
        res: Any,
        mp4_path: Path,
        mp4_name: str,
        ts: int,
        stem: str,
        spec: dict[str, Any],
        on_progress: Callable[[int, int, str], None],
    ) -> None:
        poster_path: Path | None = None
        gif_path: Path | None = None
        actual_duration = int(res.duration_sec)
        actual_has_audio = bool(res.has_audio)
        poster_url = str(spec.get("sourceImgUrl") or "")
        gif_url = ""
        warnings: list[str] = list(getattr(res, "warnings", None) or [])

        ffmpeg_exe = find_ffmpeg_executable(
            spec.get("ffmpegPath"),
            data_dir=self.storage.data_dir,
            state_dir=self.storage.state_dir,
        )
        proc_reg = lambda proc: self._register_active_proc(job_id, proc)

        if getattr(res, "is_hls", False):
            if ffmpeg_exe is None:
                if self._shutdown.is_set() and not cancel_ev.is_set():
                    unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    self._pause_for_shutdown(job_id, job, None)
                    return
                unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                raise RuntimeError("云端返回了 HLS 切片流（.m3u8），需要本地 FFmpeg 合并为 MP4，请在设置中一键安装 FFmpeg 后重试。")
            on_progress(90, 100, "正在安全下载并合并云端 HLS 视频流…")
            hls_dir = self.storage.tmp_dir / f"hls_{job_id}_{uuid.uuid4().hex[:6]}"
            try:
                from app.video_transcoder import download_hls_to_local_dir

                local_m3u8 = mp4_path
                src_url = str(getattr(res, "source_url", "") or "").strip()
                if src_url and ("://" in src_url):
                    cur_settings = self.storage.get_internal_settings()
                    allow_lan = bool(cur_settings.get("allow_private_cloud_relay"))
                    adapter_ref = spec.get("_adapter")
                    # SRV-10: derive allow_loopback from configured adapter origin, NEVER from remote src_url
                    allow_lb = (
                        bool(adapter_ref._allow_loopback())
                        if (adapter_ref is not None and hasattr(adapter_ref, "_allow_loopback"))
                        else False
                    )
                    dl_hdrs: dict[str, str] = {}
                    if adapter_ref is not None and hasattr(adapter_ref, "get_download_headers"):
                        hdr_fn = adapter_ref.get_download_headers
                        model_name = str(job.get("model") or getattr(res, "model", "") or "")
                        if _callable_accepts_kwarg(hdr_fn, "model"):
                            dl_hdrs = hdr_fn(src_url, model=model_name)
                        else:
                            dl_hdrs = hdr_fn(src_url)
                    local_m3u8, _uses_crypto = download_hls_to_local_dir(
                        mp4_path,
                        src_url,
                        hls_dir,
                        headers=dl_hdrs,
                        allow_loopback=allow_lb,
                        allow_private_lan=allow_lan,
                        cancel_event=cancel_ev,
                    )
                remux_hls_to_mp4(
                    local_m3u8,
                    mp4_path,
                    ffmpeg_path=ffmpeg_exe,
                    data_dir=self.storage.data_dir,
                    state_dir=self.storage.state_dir,
                    cancel_event=cancel_ev,
                    proc_register=proc_reg,
                    job_id=job_id,
                )
            except InterruptedError:
                unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                if cancel_ev.is_set():
                    self._finalize_cancelled(job)
                    return
                self._pause_for_shutdown(job_id, job, None)
                return
            except Exception as exc:
                unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                if cancel_ev.is_set():
                    self._finalize_cancelled(job)
                    return
                if self._shutdown.is_set():
                    self._pause_for_shutdown(job_id, job, None)
                    return
                raise RuntimeError(f"合并云端 HLS 视频流失败：{exc}") from exc
            finally:
                self.storage._remove_dir_no_follow(hls_dir)

        if ffmpeg_exe is not None:
            try:
                info = probe_video_info(
                    mp4_path,
                    ffmpeg_path=ffmpeg_exe,
                    data_dir=self.storage.data_dir,
                    state_dir=self.storage.state_dir,
                    cancel_event=cancel_ev,
                    proc_register=proc_reg,
                    job_id=job_id,
                )
            except InterruptedError:
                if cancel_ev.is_set():
                    unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    self._finalize_cancelled(job)
                    return
                self._pause_for_shutdown(job_id, job, mp4_path)
                return
            except Exception as exc:
                if cancel_ev.is_set():
                    unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    self._finalize_cancelled(job)
                    return
                if self._shutdown.is_set():
                    self._pause_for_shutdown(job_id, job, mp4_path)
                    return
                unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                raise RuntimeError(f"云端视频文件已损坏或无法解码（已拒绝入库）：{exc}") from exc

            try:
                did_transcode, transcode_warns = ensure_webview_playable_mp4(
                    mp4_path,
                    ffmpeg_path=ffmpeg_exe,
                    data_dir=self.storage.data_dir,
                    state_dir=self.storage.state_dir,
                    cancel_event=cancel_ev,
                    proc_register=proc_reg,
                    job_id=job_id,
                )
                if transcode_warns:
                    warnings.extend(transcode_warns)
                if did_transcode:
                    info = probe_video_info(
                        mp4_path,
                        ffmpeg_path=ffmpeg_exe,
                        data_dir=self.storage.data_dir,
                        state_dir=self.storage.state_dir,
                        cancel_event=cancel_ev,
                        proc_register=proc_reg,
                        job_id=job_id,
                    )
            except InterruptedError:
                if cancel_ev.is_set():
                    unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    self._finalize_cancelled(job)
                    return
                self._pause_for_shutdown(job_id, job, mp4_path)
                return
            except Exception as exc:
                if cancel_ev.is_set():
                    unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    self._finalize_cancelled(job)
                    return
                if self._shutdown.is_set():
                    self._pause_for_shutdown(job_id, job, mp4_path)
                    return
                warnings.append(f"浏览器兼容性检查未完成（已保留原视频）：{exc}"[:160])

            if info.get("duration_sec"):
                actual_duration = round(float(info["duration_sec"]), 2)
            actual_has_audio = bool(info.get("has_audio"))

            try:
                p_name = f"poster_{ts}_{stem}.png"
                poster_path, poster_url_cand = self.storage.allocate_media_path("outputs", p_name)
                extract_poster_png(
                    mp4_path,
                    poster_path,
                    ffmpeg_path=ffmpeg_exe,
                    data_dir=self.storage.data_dir,
                    state_dir=self.storage.state_dir,
                    timestamp_sec=0.0,
                    cancel_event=cancel_ev,
                    proc_register=proc_reg,
                    job_id=job_id,
                )
                poster_url = poster_url_cand
            except InterruptedError:
                if cancel_ev.is_set():
                    self._cleanup_media_files(mp4_path, poster_path)
                    self._finalize_cancelled(job)
                    return
                self._pause_for_shutdown(job_id, job, mp4_path, poster_path=poster_path)
                return
            except Exception as exc:
                if cancel_ev.is_set():
                    self._cleanup_media_files(mp4_path, poster_path)
                    self._finalize_cancelled(job)
                    return
                if self._shutdown.is_set():
                    self._pause_for_shutdown(job_id, job, mp4_path, poster_path=poster_path)
                    return
                if poster_path is not None:
                    unlink_file_with_retry(poster_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    poster_path = None
                warnings.append(f"提取视频封面失败：{exc}"[:160])

            if spec.get("autoGif"):
                on_progress(95, 100, "正在用 FFmpeg 压制循环 GIF…")
                try:
                    g_name = f"gif_{ts}_{stem}.gif"
                    gif_path, gif_url_cand = self.storage.allocate_media_path("outputs", g_name)
                    transcode_mp4_to_gif(
                        mp4_path,
                        gif_path,
                        ffmpeg_path=ffmpeg_exe,
                        data_dir=self.storage.data_dir,
                        state_dir=self.storage.state_dir,
                        tmp_dir=self.storage.tmp_dir,
                        fps=int(spec.get("gifFps") or 12),
                        width=int(spec.get("gifWidth") or 480),
                        max_mb=float(spec.get("gifMaxMb") or 0.0),
                        cancel_event=cancel_ev,
                        proc_register=proc_reg,
                        job_id=job_id,
                    )
                    gif_url = gif_url_cand
                except InterruptedError:
                    if cancel_ev.is_set():
                        self._cleanup_media_files(mp4_path, poster_path, gif_path)
                        self._finalize_cancelled(job)
                        return
                    self._pause_for_shutdown(job_id, job, mp4_path, poster_path=poster_path, gif_path=gif_path)
                    return
                except Exception as exc:
                    if cancel_ev.is_set():
                        self._cleanup_media_files(mp4_path, poster_path, gif_path)
                        self._finalize_cancelled(job)
                        return
                    if self._shutdown.is_set():
                        self._pause_for_shutdown(job_id, job, mp4_path, poster_path=poster_path, gif_path=gif_path)
                        return
                    if gif_path is not None:
                        unlink_file_with_retry(gif_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                        gif_path = None
                    warnings.append(f"自动转 GIF 失败（已保留 MP4）：{exc}"[:160])
        else:
            warnings.append("未检测到 FFmpeg，已保存高清 MP4；如需自动转 GIF 或截取片段转 GIF，请在设置中一键安装 FFmpeg。")

        char_ids = list(spec.get("charIds") or [self.presets.defaults["char_id"]])
        custom_chars_snap = self.storage.list_custom_characters()
        v_char_meta = self.presets.get_variant(char_ids[0], custom_chars_snap, strict=False)
        mp4_rel = self._mp4_rel_in_outputs(mp4_path)
        item_obj = {
            "id": f"wv_{uuid.uuid4().hex[:10]}",
            "mediaType": "video",
            "charId": char_ids[0],
            "charIds": char_ids,
            "charName": str(v_char_meta.get("name") or ""),
            "label": str(spec.get("label") or "云端视频"),
            "image": poster_url,
            "poster": poster_url,
            "video": f"data/outputs/{mp4_rel}",
            "gif": gif_url,
            "captionedImage": "",
            "captionedVideo": "",
            "captionedGif": "",
            "sourceWorkId": job.get("sourceWorkId"),
            "videoMode": str(spec.get("mode") or "i2v"),
            "videoProvider": res.provider,
            "videoModel": res.model,
            "durationSec": actual_duration,
            "resolution": res.resolution,
            "hasAudio": actual_has_audio,
            "elapsedSec": res.elapsed_sec,
            "taskId": res.task_id,
            "starred": False,
            "captionStyle": "none",
            "captionText": "",
            "captionConfig": None,
        }
        if cancel_ev.is_set():
            self._cleanup_media_files(mp4_path, poster_path, gif_path)
            self._finalize_cancelled(job)
            return
        if self._shutdown.is_set():
            self._pause_for_shutdown(job_id, job, mp4_path, poster_path=poster_path, gif_path=gif_path)
            return

        try:
            appended = self.storage.append_item_to_run(job["sessionId"], job["runId"], item_obj)
        except Exception:
            if not self._shutdown.is_set():
                self._cleanup_media_files(mp4_path, poster_path, gif_path)
            else:
                self._pause_for_shutdown(job_id, job, mp4_path, poster_path=poster_path, gif_path=gif_path)
                return
            raise
        if not appended:
            if cancel_ev.is_set():
                self._cleanup_media_files(mp4_path, poster_path, gif_path)
                self._finalize_cancelled(job)
                return
            # NEVER delete an already-billed video just because original session/run was deleted (SRV-01)
            rec_sid = ""
            rec_rid = ""
            try:
                rec_sess = self.storage.create_session({"charIds": char_ids, "title": "自动恢复的云端视频"})
                rec_sid, rec_rid, _, _ = self.storage.begin_run_in_session(
                    rec_sess["id"], {"kind": "video", "charIds": char_ids}
                )
                if rec_sid and rec_rid and self.storage.append_item_to_run(rec_sid, rec_rid, item_obj):
                    with self._lock:
                        job["sessionId"] = rec_sid
                        job["runId"] = rec_rid
                    warnings.append("原会话或版本已删除，已自动新建「自动恢复的云端视频」保存已生成的付费视频。")
                else:
                    raise RuntimeError("无法写入自动恢复会话")
            except Exception as rec_exc:
                _log.exception("failed to rescue orphan video %s: %s", mp4_name, rec_exc)
                if rec_sid and rec_rid:
                    try:
                        self.storage.discard_empty_run(rec_sid, rec_rid)
                    except Exception:
                        pass
                err_msg = (
                    f"原会话已删除且自动建档失败，已付费视频已保留于 {mp4_name}"
                    f"（远端任务编号：{res.task_id}），请勿删除该文件。"
                )
                with self._lock:
                    job["warnings"].append(err_msg)
                    job["status"] = "failed"
                    job["error"] = err_msg
                    job["stageText"] = err_msg
                    job["finishedAt"] = time.time()
                    job.pop("_spec", None)
                    self._clear_active_ref_urls(job_id)
                return

        try:
            self.storage.remove_cloud_video_job(job_id)
        except Exception as rm_exc:
            _log.warning("failed to remove completed recovery record for video job %s: %s", job_id, rm_exc)
        with self._lock:
            if job.get("status") in ("cancelled", "failed"):
                return
            job["items"].append(item_obj)
            job["completedCount"] = 1
            job["stepCurrent"] = 100
            job["stepTotal"] = 100
            if getattr(res, "trace_ids", None):
                job.setdefault("traceIds", {}).update(dict(res.trace_ids))
            if warnings:
                job["warnings"].extend(warnings)
            job["status"] = "completed"
            job["stageText"] = "视频已生成完毕（部分附加转换未执行，详见提示）" if warnings else "视频已生成完毕"
            job["finishedAt"] = time.time()
            job.pop("_spec", None)
            self._clear_active_ref_urls(job_id)
        _log.info("video job done id=%s elapsed=%.1fs bytes=%d", job_id, res.elapsed_sec, res.bytes_size)

    def _execute_job(self, job_id: str) -> None:
        submit_done = threading.Event()
        with self._lock:
            job = self._jobs.get(job_id)
            cancel_ev = self._cancels.get(job_id)
            if not job or not cancel_ev or cancel_ev.is_set() or job.get("cancelRequested"):
                if job and job["status"] != "cancelled":
                    should_cancel = True
                else:
                    return
                should_abort_shutdown = False
                spec = {}
            elif self._shutdown.is_set():
                should_cancel = True
                should_abort_shutdown = True
                spec = {}
            else:
                should_cancel = False
                should_abort_shutdown = False
                job["status"] = "running"
                job["submitting"] = True
                job["_submitDone"] = submit_done
                job["currentIndex"] = 1
                spec = dict(job.get("_spec") or {})

        if should_cancel or should_abort_shutdown:
            assert job is not None
            self._finalize_cancelled(job)
            return

        adapter = spec["adapter"]
        req: VideoGenRequest = spec["req"]
        spec["mode"] = req.mode
        ts = int(time.time())
        stem = uuid.uuid4().hex[:8]
        mp4_name = f"vid_{ts}_{stem}.mp4"
        mp4_path, _ = self.storage.allocate_media_path("outputs", mp4_name)

        def on_progress(cur: int, tot: int, text: str) -> None:
            with self._lock:
                if job.get("status") != "running":
                    return
                job["stepCurrent"] = cur
                job["stepTotal"] = max(1, tot)
                job["stageText"] = text

        def on_task_submitted(tid: str) -> None:
            task_meta = adapter.export_task_meta(tid) if hasattr(adapter, "export_task_meta") else {}
            cancelled_now = False
            with self._lock:
                job["remoteTaskId"] = tid
                job["submitting"] = False
                job.setdefault("traceIds", {})["body_task_id"] = tid
                cancelled_now = cancel_ev.is_set() or bool(job.get("cancelRequested"))
                if cancelled_now:
                    job["warnings"].append(f"取消前请求已送达远端（任务编号：{tid}），已不再自动恢复。")
            if cancelled_now:
                _log.warning("video job %s returned task_id=%s after cancel; not persisting recovery record", job_id, tid)
                submit_done.set()
                return
            rec: dict[str, Any] = {
                "job_id": job_id,
                "task_id": tid,
                "provider": str(job.get("provider") or ""),
                "model": str(job.get("model") or ""),
                "api_base": str(getattr(adapter, "api_base", "") or ""),
                "exact_url": bool(getattr(adapter, "exact_url", False)),
                "dialect": str(getattr(adapter, "dialect", "auto") or "auto"),
                "auth_mode": str(getattr(adapter, "auth_mode", "auto") or "auto"),
                "key_pool_mode": str(getattr(adapter, "key_pool_mode", "client_rotate") or "client_rotate"),
                "task_meta": task_meta,
                "mode": req.mode,
                "session_id": job.get("sessionId"),
                "run_id": job.get("runId"),
                "source_work_id": job.get("sourceWorkId"),
                "char_ids": list(spec.get("charIds") or []),
                "label": str(spec.get("label") or "云端视频"),
                "source_img_url": str(spec.get("sourceImgUrl") or ""),
                "duration_sec": int(req.duration_sec),
                "resolution": str(req.resolution),
                "has_audio": bool(req.generate_audio),
                "auto_gif": bool(spec.get("autoGif")),
                "gif_fps": int(spec.get("gifFps") or 12),
                "gif_width": int(spec.get("gifWidth") or 480),
                "gif_max_mb": float(spec.get("gifMaxMb") or 0.0),
                "ffmpeg_path": spec.get("ffmpegPath"),
                "submitted_at": time.time(),
            }
            if isinstance(task_meta, dict) and "key_index" in task_meta and not isinstance(task_meta.get("key_index"), bool):
                rec["key_index"] = task_meta["key_index"]
            try:
                cancelled_after = False
                with self._lock:
                    if cancel_ev.is_set() or bool(job.get("cancelRequested")):
                        job["warnings"].append(f"取消前请求已送达远端（任务编号：{tid}），已不再自动恢复。")
                        _log.warning("video job %s cancelled before persisting task_id=%s", job_id, tid)
                        return
                    self.storage.save_cloud_video_job(rec)
                    if cancel_ev.is_set() or bool(job.get("cancelRequested")):
                        cancelled_after = True
                        job["warnings"].append(f"取消前请求已送达远端（任务编号：{tid}），已不再自动恢复。")
                if cancelled_after:
                    try:
                        self.storage.remove_cloud_video_job(job_id)
                    except Exception as rm_exc:
                        _log.warning("failed to remove cancelled recovery record for %s: %s", job_id, rm_exc)
            except Exception as save_exc:
                # Never abort polling an already-billed task just because local persistence failed (CS-VID-07)
                _log.exception("failed to persist recovery record for video job %s tid=%s: %s", job_id, tid, save_exc)
                with self._lock:
                    job["warnings"].append(
                        f"远端视频任务已提交（任务编号：{tid}），但本地恢复记录保存失败，请勿关闭软件直至下载完成。"
                    )
            finally:
                submit_done.set()

        spec["_adapter"] = adapter

        try:
            res = adapter.generate_video(
                req,
                mp4_path,
                progress_cb=on_progress,
                cancel_event=cancel_ev,
                shutdown_event=self._shutdown,
                on_task_submitted=on_task_submitted,
            )
        except _AppShutdownPause:
            if cancel_ev.is_set() or job.get("cancelRequested"):
                unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                self._finalize_cancelled(job)
                return
            self._pause_for_shutdown(job_id, job, mp4_path)
            return
        except InterruptedError:
            unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            self._finalize_cancelled(job)
            return
        except Exception:
            unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            raise
        finally:
            with self._lock:
                job["submitting"] = False
            submit_done.set()

        if cancel_ev.is_set() or job.get("cancelRequested"):
            unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            self._finalize_cancelled(job)
            return
        if self._shutdown.is_set():
            self._pause_for_shutdown(job_id, job, mp4_path)
            return

        self._finalize_downloaded_video(job_id, job, cancel_ev, res, mp4_path, mp4_name, ts, stem, spec, on_progress)

    def _resume_persisted_job(self, job_id: str, rec: dict[str, Any]) -> None:
        should_cancel = False
        should_pause = False
        with self._lock:
            job = self._jobs.get(job_id)
            cancel_ev = self._cancels.get(job_id)
            if not job or not cancel_ev or cancel_ev.is_set() or job.get("cancelRequested"):
                if job and job["status"] != "cancelled":
                    should_cancel = True
                else:
                    return
            elif self._shutdown.is_set():
                should_pause = True
            else:
                job["status"] = "running"

        if should_cancel:
            assert job is not None
            self._finalize_cancelled(job)
            return
        if should_pause:
            assert job is not None
            self._pause_for_shutdown(job_id, job)
            return

        def on_progress(cur: int, tot: int, text: str) -> None:
            with self._lock:
                if job.get("status") != "running":
                    return
                job["stepCurrent"] = cur
                job["stepTotal"] = max(1, tot)
                job["stageText"] = text

        submitted_at = _parse_finite_timestamp(rec.get("submitted_at")) or time.time()
        duration_sec = _parse_persisted_duration(rec.get("duration_sec"), default=5) or 5
        ts = int(time.time())
        stem = uuid.uuid4().hex[:8]
        mp4_name = f"vid_{ts}_{stem}.mp4"
        mp4_path, _ = self.storage.allocate_media_path("outputs", mp4_name)

        local_mp4 = self._resolve_valid_local_mp4(rec.get("local_mp4_path"))
        adapter: Any = None
        if local_mp4 is not None:
            on_progress(85, 100, "检测到关机前已下载的本地视频，正在跳过重下并完成收尾…")
            mp4_name = local_mp4.name
            mp4_path = local_mp4
            res = VideoGenResult(
                mp4_path=local_mp4,
                provider=str(rec.get("provider") or ""),
                model=str(rec.get("model") or ""),
                task_id=str(rec["task_id"]),
                duration_sec=duration_sec,
                resolution=str(rec.get("resolution") or "720P"),
                has_audio=bool(rec.get("has_audio")),
                elapsed_sec=max(0.0, time.time() - submitted_at),
                bytes_size=local_mp4.stat().st_size,
                source_url="",
                is_hls=False,
                warnings=["已直接复用关机前下载到本地的视频文件，跳过重复下载。"],
            )
        else:
            settings = self.storage.get_internal_settings()
            eff_settings = dict(settings)
            eff_settings["video_provider"] = str(rec.get("provider") or "")
            eff_settings["video_model"] = str(rec.get("model") or "")
            if rec.get("api_base"):
                eff_settings["video_api_base"] = str(rec["api_base"])
            if "exact_url" in rec:
                eff_settings["video_exact_url"] = bool(rec["exact_url"])
            if rec.get("dialect"):
                eff_settings["video_dialect"] = str(rec["dialect"])
            if rec.get("auth_mode"):
                eff_settings["video_auth_mode"] = str(rec["auth_mode"])
            if rec.get("key_pool_mode"):
                eff_settings["video_key_pool_mode"] = str(rec["key_pool_mode"])
            adapter = create_video_backend(
                eff_settings,
                catalog=self.presets.video_models,
                tmp_dir=self.storage.tmp_dir,
                data_dir=self.storage.state_dir,
            )
            task_meta = copy.deepcopy(rec["task_meta"]) if isinstance(rec.get("task_meta"), dict) else {}
            if "key_index" not in task_meta and "key_index" in rec and not isinstance(rec.get("key_index"), bool):
                task_meta["key_index"] = rec["key_index"]
            if task_meta and hasattr(adapter, "import_task_meta"):
                adapter.import_task_meta(str(rec["task_id"]), task_meta)

            try:
                res = adapter.resume_from_task_id(
                    str(rec["task_id"]),
                    str(rec["model"]),
                    mp4_path,
                    duration_sec=duration_sec,
                    resolution=str(rec.get("resolution") or "720P"),
                    has_audio=bool(rec.get("has_audio")),
                    started_at=submitted_at,
                    progress_cb=on_progress,
                    cancel_event=cancel_ev,
                    shutdown_event=self._shutdown,
                    allow_one_overdue_poll=True,
                )
            except _AppShutdownPause:
                if cancel_ev.is_set() or job.get("cancelRequested"):
                    unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    self._finalize_cancelled(job)
                    return
                self._pause_for_shutdown(job_id, job, mp4_path)
                return
            except InterruptedError:
                unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                self._finalize_cancelled(job)
                return
            except Exception:
                unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                raise

        if cancel_ev.is_set() or job.get("cancelRequested"):
            unlink_file_with_retry(mp4_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            self._finalize_cancelled(job)
            return
        if self._shutdown.is_set():
            self._pause_for_shutdown(job_id, job, mp4_path)
            return

        spec = {
            "charIds": list(rec.get("char_ids") or [self.presets.defaults["char_id"]]),
            "label": str(rec.get("label") or "云端视频"),
            "sourceImgUrl": str(rec.get("source_img_url") or ""),
            "mode": str(rec.get("mode") or "i2v"),
            "autoGif": bool(rec.get("auto_gif")),
            "gifFps": int(rec.get("gif_fps") or 12),
            "gifWidth": int(rec.get("gif_width") or 480),
            "gifMaxMb": float(rec.get("gif_max_mb") or 0.0),
            "ffmpegPath": rec.get("ffmpeg_path"),
            "_adapter": adapter,
        }
        self._finalize_downloaded_video(job_id, job, cancel_ev, res, mp4_path, mp4_name, ts, stem, spec, on_progress)


_MIGRATION_MEDIA_SUBDIRS: tuple[str, ...] = ("outputs", "captioned", "uploads", "custom_chars")
_MIGRATION_JSON_FILES: tuple[str, ...] = (
    "sessions.json",
    "custom_characters.json",
    "trash.json",
    "cloud_video_jobs.json",
    "cloud_video_jobs_quarantine.json",
)
_MIGRATION_MANIFEST_NAME = ".naiwa_migrating.tmp"
_CLOUD_SYNC_TOKENS: tuple[str, ...] = (
    "onedrive",
    "baidunetdisk",
    "百度网盘",
    "dropbox",
    "iclouddrive",
    "google drive",
    "nutstore",
    "坚果云",
    "wpsdrive",
)
_DRIVE_REMOVABLE = 2
_DRIVE_REMOTE = 4
_PERIODIC_CLEANUP_INTERVAL_SEC = 1800.0
_STORAGE_VALID_MODES = frozenset({"migrate", "fresh", "connect_existing"})
_MANAGED_FOLDER_TARGETS = frozenset({"works", "models", "logs", "export"})


def _has_symlink_inside_subtree(root: Path, *, max_entries: int = 10000) -> bool:
    """Scan inside `root` for symlinks/junctions without checking ancestors above `root`."""
    if not root.is_dir():
        return False
    seen = 0
    stack: list[Path] = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    seen += 1
                    if seen > max_entries:
                        return False
                    p = Path(entry.path)
                    if _is_link_or_junction(p):
                        return True
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(p)
                    except OSError:
                        continue
        except OSError:
            continue
    return False


def _nearest_existing_ancestor(path: Path) -> Path | None:
    cur = Path(path)
    for _ in range(64):
        try:
            if cur.exists():
                return cur
        except OSError:
            return None
        if cur.parent == cur:
            return None
        cur = cur.parent
    return None


def _win_drive_type_for_path(path_str: str) -> int | None:
    if platform.system() != "Windows":
        return None
    drv = _setup_manager._extract_local_drive(path_str)
    if not drv:
        return None
    return _setup_manager._win_drive_type(f"{drv}\\")


def _same_path_key(a: Path, b: Path) -> bool:
    sa, sb = str(a), str(b)
    if os.name == "nt":
        return sa.lower() == sb.lower()
    return sa == sb


class StorageSwitchManager:
    """Asynchronous, cancellable, rollback-safe works-directory switcher & migrator (P1)."""

    def __init__(self, server: NaiwaServer) -> None:
        self._server = server
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = {
            "running": False,
            "status": "idle",
            "mode": "",
            "targetDir": "",
            "effectiveDir": "",
            "oldWorksDir": str(server.storage.data_dir),
            "progressPct": 0,
            "filesDone": 0,
            "filesTotal": 0,
            "bytesDone": 0,
            "bytesTotal": 0,
            "stageText": "",
            "error": None,
            "needsRestart": False,
            "startedAt": 0.0,
            "finishedAt": 0.0,
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._state)

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._state.get("running"))

    def cancel(self) -> tuple[bool, dict[str, Any]]:
        with self._lock:
            if not self._state.get("running"):
                return False, copy.deepcopy(self._state)
            self._cancel.set()
            self._state["stageText"] = "正在取消目录切换并回滚本次写入…"
            return True, copy.deepcopy(self._state)

    def shutdown(self, timeout: float = 3.0) -> None:
        th: threading.Thread | None = None
        with self._lock:
            if self._state.get("running"):
                self._cancel.set()
                th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=max(0.2, timeout))

    def start_switch(
        self,
        target_dir: str,
        *,
        mode: str = "migrate",
        create_subdir: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        clean_mode = str(mode or "migrate").strip().lower()
        if clean_mode not in _STORAGE_VALID_MODES:
            raise ValueError("不支持的切换模式（仅支持 migrate、fresh 或 connect_existing）")
        if not isinstance(target_dir, str) or not strip_path_quotes(target_dir):
            raise ValueError("请填写有效的目标作品库路径")

        if self._server.managed_by_env:
            return HTTPStatus.CONFLICT, {
                "error": "当前作品库路径由环境变量 NAIWA_DATA_DIR 或启动参数接管，无法在界面中切换。"
            }

        active_summary = self._server.get_active_tasks_summary()
        if active_summary.get("hasActive"):
            return HTTPStatus.CONFLICT, {
                "error": active_summary.get("message") or "当前有正在运行的生成、转码或安装任务，请等待完成或取消后再切换作品库目录。"
            }

        with self._lock:
            if self._state.get("running"):
                return HTTPStatus.CONFLICT, {"error": "已有作品库目录切换任务正在运行，请等待完成或先取消。"}

        # Stop any resident `qil --keep-engine` processes before migrating/switching
        registry = get_global_process_registry()
        registry.seal_and_terminate_all(kind="local_qwen", grace_sec=1.0, seal=False)
        registry.seal_and_terminate_all(kind="image_local", grace_sec=1.0, seal=False)

        pf = self._server.preflight_storage_target(
            target_dir,
            mode=clean_mode,
            create_subdir=create_subdir,
        )
        if not pf.get("ok"):
            blocks = pf.get("hardBlocks") or []
            first_msg = blocks[0]["message"] if blocks else "目标目录未通过安全校验"
            return HTTPStatus.BAD_REQUEST, {"error": first_msg, "preflight": pf}

        effective_target = Path(str(pf["effectiveDir"]))
        if clean_mode == "connect_existing" and not (effective_target / "sessions.json").is_file():
            return HTTPStatus.BAD_REQUEST, {
                "error": "目标目录中未找到 sessions.json，无法作为已有奶蛙作品库接入。",
                "preflight": pf,
            }
        if clean_mode in ("migrate", "fresh") and (effective_target / "sessions.json").is_file():
            return HTTPStatus.BAD_REQUEST, {
                "error": "目标目录已包含现有作品库（sessions.json），为防止覆盖数据，请选择「直接打开已有作品库」或勾选创建子文件夹。",
                "preflight": pf,
            }

        target_lock = SingleInstanceLock(effective_target)
        try:
            lock_ok = target_lock.acquire()
        except OSError as exc:
            return HTTPStatus.CONFLICT, {
                "error": f"无法获取目标目录实例锁：{scrub_home_dir(str(exc))}",
            }
        if not lock_ok:
            return HTTPStatus.CONFLICT, {
                "error": "目标目录正被另一份 Naiwa Studio 实例占用，请先关闭该实例后再切换。",
            }

        with self._lock:
            if self._state.get("running"):
                target_lock.release()
                return HTTPStatus.CONFLICT, {"error": "已有作品库目录切换任务正在运行，请等待完成或先取消。"}
            self._cancel.clear()
            self._state = {
                "running": True,
                "status": "running",
                "mode": clean_mode,
                "targetDir": str(pf["targetDir"]),
                "effectiveDir": str(effective_target),
                "oldWorksDir": str(self._server.storage.data_dir),
                "progressPct": 5,
                "filesDone": 0,
                "filesTotal": 0,
                "bytesDone": 0,
                "bytesTotal": 0,
                "stageText": "正在准备切换作品库目录…",
                "error": None,
                "needsRestart": False,
                "startedAt": time.time(),
                "finishedAt": 0.0,
            }
            th = threading.Thread(
                target=self._run_switch_worker,
                args=(effective_target, clean_mode, target_lock),
                name="naiwa-storage-switch",
                daemon=True,
            )
            self._thread = th
            try:
                th.start()
            except Exception as exc:
                self._state.update(
                    running=False,
                    status="failed",
                    error=scrub_home_dir(str(exc))[:260],
                    finishedAt=time.time(),
                )
                self._thread = None
                target_lock.release()
                raise
            return HTTPStatus.ACCEPTED, copy.deepcopy(self._state)

    @staticmethod
    def _write_manifest(
        manifest_path: Path,
        *,
        created_root: bool,
        created_dirs: list[str],
        created_files: list[str],
    ) -> None:
        payload = {
            "created_root": created_root,
            "created_dirs": created_dirs,
            "created_files": created_files,
        }
        atomic_write_text(
            manifest_path,
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
            fsync=False,
            retries=4,
        )

    @staticmethod
    def _rollback_migration(
        dst_root: Path,
        manifest_path: Path,
        created_files: list[str],
        created_dirs: list[str],
        created_root: bool,
    ) -> None:
        """Delete ONLY files and directories recorded in `.naiwa_migrating.tmp`, leaving pre-existing data intact."""
        for rel_f in reversed(created_files):
            fp = dst_root / rel_f
            unlink_file_with_retry(fp, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
        # Sort created dirs deepest-first so nested dirs rmdir cleanly
        for rel_d in sorted(set(created_dirs), key=lambda s: len(Path(s).parts), reverse=True):
            dp = dst_root / rel_d
            try:
                if dp.is_dir() and not _is_link_or_junction(dp):
                    dp.rmdir()
            except OSError:
                pass
        unlink_file_with_retry(manifest_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
        if created_root:
            try:
                if dst_root.is_dir() and not _is_link_or_junction(dst_root):
                    dst_root.rmdir()
            except OSError:
                pass

    def _copy_file_chunked(self, src_file: Path, dst_file: Path) -> int:
        copied = 0
        with open(src_file, "rb") as rfh, open(dst_file, "wb") as wfh:
            while True:
                if self._cancel.is_set() or self._server._shutdown_event.is_set():
                    raise InterruptedError("已取消作品库迁移")
                chunk = rfh.read(256 * 1024)
                if not chunk:
                    break
                wfh.write(chunk)
                copied += len(chunk)
                with self._lock:
                    self._state["bytesDone"] = int(self._state["bytesDone"]) + len(chunk)
                    tot_b = max(1, int(self._state["bytesTotal"]))
                    pct = 10 + int(78 * min(1.0, float(self._state["bytesDone"]) / float(tot_b)))
                    self._state["progressPct"] = max(int(self._state["progressPct"]), min(88, pct))
            wfh.flush()
            try:
                os.fsync(wfh.fileno())
            except OSError:
                pass
        return copied

    def _collect_migration_plan(self, src_root: Path) -> tuple[list[tuple[Path, str, int]], list[str]]:
        files_plan: list[tuple[Path, str, int]] = []
        dirs_needed: list[str] = []
        for sub in _MIGRATION_MEDIA_SUBDIRS:
            dirs_needed.append(sub)
            sub_dir = src_root / sub
            if _is_link_or_junction(sub_dir) or not sub_dir.is_dir():
                continue
            stack: list[Path] = [sub_dir]
            while stack:
                cur = stack.pop()
                try:
                    with os.scandir(cur) as it:
                        for entry in it:
                            p = Path(entry.path)
                            if _is_link_or_junction(p):
                                continue
                            rel = p.relative_to(src_root).as_posix()
                            try:
                                if entry.is_dir(follow_symlinks=False):
                                    dirs_needed.append(rel)
                                    stack.append(p)
                                elif entry.is_file(follow_symlinks=False):
                                    sz = int(entry.stat(follow_symlinks=False).st_size)
                                    files_plan.append((p, rel, sz))
                            except OSError:
                                continue
                except OSError:
                    continue
        for jf in _MIGRATION_JSON_FILES:
            jp = src_root / jf
            try:
                if jp.is_file() and not _is_link_or_junction(jp):
                    files_plan.append((jp, jf, int(jp.stat().st_size)))
            except OSError:
                continue
        return files_plan, dirs_needed

    def _run_migrate(self, dst_root: Path) -> None:
        src_root = self._server.storage.data_dir
        files_plan, dirs_needed = self._collect_migration_plan(src_root)
        total_files = len(files_plan)
        total_bytes = sum(sz for _, _, sz in files_plan)
        with self._lock:
            self._state.update(
                filesTotal=total_files,
                bytesTotal=total_bytes,
                progressPct=10,
                stageText=f"正在迁移作品与历史数据（共 {total_files} 个文件）…",
            )

        created_root = False
        created_dirs: list[str] = []
        created_files: list[str] = []
        manifest_path = dst_root / _MIGRATION_MANIFEST_NAME
        try:
            if not dst_root.exists():
                dst_root.mkdir(parents=True, exist_ok=True)
                created_root = True
            self._write_manifest(
                manifest_path,
                created_root=created_root,
                created_dirs=created_dirs,
                created_files=created_files,
            )

            for rel_d in sorted(set(dirs_needed), key=lambda s: len(Path(s).parts)):
                if self._cancel.is_set() or self._server._shutdown_event.is_set():
                    raise InterruptedError("已取消作品库迁移")
                dp = dst_root / rel_d
                if not dp.exists():
                    dp.mkdir(parents=True, exist_ok=True)
                    created_dirs.append(rel_d)
            self._write_manifest(
                manifest_path,
                created_root=created_root,
                created_dirs=created_dirs,
                created_files=created_files,
            )

            copied_count = 0
            copied_bytes = 0
            for idx, (src_file, rel_path, expected_sz) in enumerate(files_plan, start=1):
                if self._cancel.is_set() or self._server._shutdown_event.is_set():
                    raise InterruptedError("已取消作品库迁移")
                dst_file = dst_root / rel_path
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                if dst_file.exists() or _is_link_or_junction(dst_file):
                    raise FileExistsError(
                        f"目标目录已存在同名文件（{rel_path}），为防止覆盖现有数据已中止迁移并回滚。"
                    )
                created_files.append(rel_path)
                if idx == 1 or (idx % 16 == 0) or idx == total_files:
                    self._write_manifest(
                        manifest_path,
                        created_root=created_root,
                        created_dirs=created_dirs,
                        created_files=created_files,
                    )
                written = self._copy_file_chunked(src_file, dst_file)
                if written != expected_sz:
                    raise OSError(f"迁移文件大小不一致（{Path(rel_path).name}：预期 {expected_sz} 字节，实写 {written} 字节）")
                copied_count += 1
                copied_bytes += written
                with self._lock:
                    self._state["filesDone"] = copied_count
                    self._state["stageText"] = f"正在迁移作品文件（{copied_count}/{total_files}）…"

            self._write_manifest(
                manifest_path,
                created_root=created_root,
                created_dirs=created_dirs,
                created_files=created_files,
            )

            # Integrity verification: file count, total bytes, and JSON parseability of copied JSONs
            with self._lock:
                self._state["progressPct"] = 92
                self._state["stageText"] = "正在校验迁移完整性与数据文件可读性…"

            if copied_count != total_files or copied_bytes != total_bytes:
                raise OSError(
                    f"迁移完整性校验失败（文件数 {copied_count}/{total_files}，字节数 {copied_bytes}/{total_bytes}）"
                )
            for jf in _MIGRATION_JSON_FILES:
                copied_jp = dst_root / jf
                if copied_jp.is_file():
                    raw_txt = copied_jp.read_text(encoding="utf-8-sig")
                    json.loads(raw_txt)

            unlink_file_with_retry(manifest_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
        except BaseException:
            self._rollback_migration(dst_root, manifest_path, created_files, created_dirs, created_root)
            raise

    def _run_fresh(self, dst_root: Path) -> None:
        with self._lock:
            self._state["progressPct"] = 35
            self._state["stageText"] = "正在初始化全新作品库目录结构…"
        if self._cancel.is_set() or self._server._shutdown_event.is_set():
            raise InterruptedError("已取消切换作品库")
        dst_root.mkdir(parents=True, exist_ok=True)
        for sub in _MIGRATION_MEDIA_SUBDIRS:
            (dst_root / sub).mkdir(parents=True, exist_ok=True)

    def _run_connect_existing(self, dst_root: Path) -> None:
        with self._lock:
            self._state["progressPct"] = 40
            self._state["stageText"] = "正在校验目标已有作品库…"
        if self._cancel.is_set() or self._server._shutdown_event.is_set():
            raise InterruptedError("已取消切换作品库")
        sess_path = dst_root / "sessions.json"
        if not sess_path.is_file() or _is_link_or_junction(sess_path):
            raise ValueError("目标目录中找不到有效的 sessions.json，无法接入已有作品库。")
        try:
            parsed = json.loads(sess_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"目标目录的 sessions.json 无法读取或已损坏：{scrub_home_dir(str(exc))}") from exc
        if not isinstance(parsed, list):
            raise ValueError("目标目录的 sessions.json 格式不正确，无法接入已有作品库。")

    def _commit_storage_pointer(self, effective_target: Path) -> None:
        state_dir = self._server.storage.state_dir
        app_dir = get_app_dir(self._server.repo_root)
        cur_ptr = read_storage_pointer(state_dir, app_dir=app_dir)
        old_works_str = str(self._server.storage.data_dir)
        new_works_str = str(effective_target.resolve() if effective_target.exists() else effective_target)
        new_key = new_works_str.lower() if os.name == "nt" else new_works_str

        raw_recent = [old_works_str, *(cur_ptr.get("recent_works_dirs") or [])]
        recents: list[str] = []
        seen: set[str] = {new_key}
        for entry in raw_recent:
            s = strip_path_quotes(entry)
            if not s:
                continue
            k = s.lower() if os.name == "nt" else s
            if k in seen:
                continue
            seen.add(k)
            recents.append(s)
            if len(recents) >= 5:
                break

        merged = dict(cur_ptr)
        merged["works_dir"] = new_works_str
        merged["recent_works_dirs"] = recents
        write_storage_pointer(state_dir, merged, app_dir=app_dir)

    def _run_switch_worker(
        self,
        effective_target: Path,
        mode: str,
        target_lock: SingleInstanceLock,
    ) -> None:
        try:
            if mode == "migrate":
                self._run_migrate(effective_target)
            elif mode == "fresh":
                self._run_fresh(effective_target)
            elif mode == "connect_existing":
                self._run_connect_existing(effective_target)
            else:
                raise ValueError(f"不支持的切换模式：{mode}")

            if self._cancel.is_set() or self._server._shutdown_event.is_set():
                raise InterruptedError("已取消切换作品库")

            with self._lock:
                self._state["progressPct"] = 97
                self._state["stageText"] = "正在保存新作品库路径指针…"

            self._commit_storage_pointer(effective_target)
            with self._lock:
                self._state.update(
                    running=False,
                    status="completed",
                    progressPct=100,
                    needsRestart=True,
                    stageText="新作品库已准备就绪，重启 Naiwa Studio 后立即生效（原目录已完整保留作为备份）。",
                    error=None,
                    finishedAt=time.time(),
                )
        except InterruptedError:
            with self._lock:
                self._state.update(
                    running=False,
                    status="cancelled",
                    needsRestart=False,
                    stageText="已取消目录切换，原作品库与配置保持不变。",
                    error=None,
                    finishedAt=time.time(),
                )
        except OSError as exc:
            err_no = getattr(exc, "errno", None)
            winerr = getattr(exc, "winerror", None)
            if err_no == errno.ENOSPC or winerr in (39, 112):
                msg = "目标磁盘空间不足，迁移已中止并自动清理本次写入，原作品库不受影响。"
            elif isinstance(exc, PermissionError) or err_no in (errno.EACCES, errno.EPERM, errno.EROFS) or winerr in (5, 19, 32, 33):
                msg = "目标目录写入权限不足或文件被占用，迁移已中止并回滚，原作品库不受影响。"
            else:
                msg = f"迁移或切换目录失败（已自动回滚，原目录未改动）：{scrub_home_dir(str(exc))[:200]}"
            _log.error("Storage switch failed (mode=%s): %s", mode, exc)
            with self._lock:
                self._state.update(
                    running=False,
                    status="failed",
                    needsRestart=False,
                    stageText="目录切换失败，已自动回滚。",
                    error=msg,
                    finishedAt=time.time(),
                )
        except Exception as exc:
            msg = scrub_home_dir(str(exc))[:260] or "目录切换失败，已自动回滚。"
            _log.exception("Storage switch unexpected failure (mode=%s): %s", mode, exc)
            with self._lock:
                self._state.update(
                    running=False,
                    status="failed",
                    needsRestart=False,
                    stageText="目录切换失败，已自动回滚。",
                    error=msg,
                    finishedAt=time.time(),
                )
        finally:
            try:
                target_lock.release()
            except Exception:
                pass


class NaiwaServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True
    block_on_close = False
    request_queue_size = 64

    def __init__(
        self,
        server_address: tuple[str, int],
        repo_root: Path,
        data_dir: Path | None = None,
        *,
        state_dir: Path | None = None,
        managed_by_env: bool | None = None,
        works_dir_source: str | None = None,
    ) -> None:
        self.repo_root = repo_root.resolve()
        self.web_root = (self.repo_root / "app" / "web").resolve()
        self.assets_root = (self.repo_root / "assets").resolve()
        self.presets = load_presets(self.repo_root)
        self.storage = StudioStorage(self.repo_root, self.presets, data_dir=data_dir, state_dir=state_dir)

        if managed_by_env is None or works_dir_source is None:
            resolved_info = resolve_works_dir_info(self.repo_root, state_root=self.storage.state_dir)
            matches_resolved = _same_path_key(resolved_info["works_dir"], self.storage.data_dir)
            self.managed_by_env = (
                bool(managed_by_env)
                if managed_by_env is not None
                else (bool(resolved_info["managed_by_env"]) if matches_resolved else False)
            )
            self.works_dir_source = (
                str(works_dir_source)
                if works_dir_source is not None
                else (str(resolved_info["source"]) if matches_resolved else "default")
            )
        else:
            self.managed_by_env = bool(managed_by_env)
            self.works_dir_source = str(works_dir_source)

        setup_logging(self.storage.state_dir)
        initial_settings = self.storage.get_internal_settings()
        for skey in ("cloud_api_key", "video_api_key", "video_backup_api_key"):
            initial_secret = str(initial_settings.get(skey) or "").strip()
            if initial_secret:
                register_secret(initial_secret)
        self.gpu_lock = threading.Lock()
        self.setup_runner = (
            LocalSetupRunner(on_complete=self._on_setup_install_complete)
            if _callable_accepts_kwarg(LocalSetupRunner, "on_complete")
            else LocalSetupRunner()
        )
        self._shutdown_event = threading.Event()
        self._preview_lock = threading.Lock()
        self._preview_procs: set[Any] = set()
        self._media_ops_lock = threading.Lock()
        self._media_ops: dict[str, dict[str, Any]] = {}
        self._run_delete_lock = threading.Lock()
        self.storage_switcher = StorageSwitchManager(self)
        # Bind socket BEFORE spawning background worker thread so port-in-use OSError leaves zero orphan threads
        try:
            super().__init__(server_address, NaiwaRequestHandler)
        except Exception:
            shutdown_logging()
            raise
        self.jobs = JobManager(self.presets, self.storage, gpu_lock=self.gpu_lock, repo_root=self.repo_root)
        self.video_jobs = VideoJobManager(self.presets, self.storage, repo_root=self.repo_root)
        self.storage.set_extra_referenced_urls_provider(self._get_all_active_referenced_urls)
        self._cleanup_thread = threading.Thread(
            target=self._periodic_cleanup_loop,
            name="naiwa-periodic-cleanup",
            daemon=True,
        )
        self._cleanup_thread.start()
        _log.info(
            "server started version=%s port=%d data_dir=%s state_dir=%s platform=%s python=%s frozen=%s",
            APP_VERSION,
            self.server_port,
            self.storage.data_dir,
            self.storage.state_dir,
            platform.platform(),
            platform.python_version(),
            is_frozen(),
        )

    def _periodic_cleanup_loop(self) -> None:
        """Lightweight runtime housekeeping every 30 min (B-17); wakes & stops immediately on shutdown."""
        while not self._shutdown_event.wait(timeout=_PERIODIC_CLEANUP_INTERVAL_SEC):
            try:
                if not self.storage_switcher.is_running():
                    self.storage.run_periodic_cleanup()
            except Exception as exc:
                _log.warning("Periodic storage cleanup failed: %s", exc)

    def server_close(self) -> None:
        super().server_close()
        shutdown_logging()

    def _resolve_models_dir_for_display(self) -> str:
        settings = self.storage.get_internal_settings()
        explicit_m = str(settings.get("local_sdcpp_models_dir") or "").strip()
        if explicit_m:
            return explicit_m
        env_info = _get_cached_environment(
            self.repo_root,
            self.storage.data_dir,
            settings,
            state_dir=self.storage.state_dir,
        )
        sd_mdir = str((env_info.get("sdcpp_models") or {}).get("models_dir") or "").strip()
        if sd_mdir:
            return sd_mdir
        qil_mdir = str((env_info.get("qil_doctor") or {}).get("models_dir") or "").strip()
        if qil_mdir:
            return qil_mdir
        return str(env_info.get("recommended_models_dir") or "").strip()

    def get_storage_info(self) -> dict[str, Any]:
        prefs = self.storage.get_storage_preferences()
        disk_info = _setup_manager._detect_disk_recommendation(self.repo_root)
        return {
            "worksDir": str(self.storage.data_dir),
            "stateDir": str(self.storage.state_dir),
            "modelsDir": self._resolve_models_dir_for_display(),
            "exportDir": prefs["exportDir"],
            "askSaveAs": prefs["askSaveAs"],
            "folderLayout": prefs["folderLayout"],
            "namingPreset": prefs["namingPreset"],
            "customNamingTemplate": prefs["customNamingTemplate"],
            "sampleFilename": prefs["sampleFilename"],
            "recentWorksDirs": prefs["recentWorksDirs"],
            "managedByEnv": bool(self.managed_by_env),
            "worksDirSource": str(self.works_dir_source),
            "usage": self.storage.get_storage_usage(),
            "storageHealth": self.storage.get_storage_health(),
            "drives": list(disk_info.get("drives") or []),
        }

    def open_managed_folder(self, target: str) -> tuple[bool, str]:
        """Safely open a managed folder enum (`works|models|logs|export`) without ever creating missing dirs."""
        clean_target = str(target or "").strip().lower()
        if clean_target not in _MANAGED_FOLDER_TARGETS:
            return False, "不支持打开该目录类型（仅支持 works、models、logs、export）"

        folder: Path | None = None
        if clean_target == "works":
            folder = self.storage.data_dir
        elif clean_target == "logs":
            folder = self.storage.logs_dir
        elif clean_target == "export":
            raw_exp = str(read_storage_pointer(self.storage.state_dir).get("export_dir") or "").strip()
            if not raw_exp:
                return False, "尚未设置默认导出位置，请先在「设置 → 存储与目录」中选择默认导出文件夹。"
            folder = Path(raw_exp)
        elif clean_target == "models":
            raw_m = self._resolve_models_dir_for_display()
            if not raw_m:
                return False, "尚未定位到本地模型目录。"
            folder = Path(raw_m)

        assert folder is not None
        try:
            if not folder.exists() or not folder.is_dir():
                return False, f"目标目录不存在或所在磁盘未连接：{scrub_home_dir(str(folder))}"
            if _is_link_or_junction(folder):
                return False, "出于安全限制，不直接打开符号链接或目录联接。"
            resolved = folder.resolve()
            if platform.system() == "Windows":
                os.startfile(str(resolved), "explore")  # type: ignore[attr-defined]
            elif platform.system() == "Darwin":
                subprocess.Popen(["open", str(resolved)])
            else:
                subprocess.Popen(["xdg-open", str(resolved)])
            return True, str(resolved)
        except OSError as exc:
            return False, f"无法打开文件夹：{scrub_home_dir(str(exc))}"

    def preflight_storage_target(
        self,
        raw_target: str,
        *,
        mode: str = "migrate",
        create_subdir: bool = False,
    ) -> dict[str, Any]:
        """Strictly READ-ONLY preflight check (NEVER instantiates StudioStorage or creates stray folders)."""
        clean_mode = str(mode or "migrate").strip().lower()
        if clean_mode not in _STORAGE_VALID_MODES:
            raise ValueError("不支持的切换模式（仅支持 migrate、fresh 或 connect_existing）")
        if not isinstance(raw_target, str):
            raise ValueError("targetDir 必须是字符串")

        clean = strip_path_quotes(raw_target)
        hard_blocks: list[dict[str, str]] = []
        warnings: list[dict[str, str]] = []

        def _add_block(code: str, message: str) -> None:
            if not any(b["code"] == code for b in hard_blocks):
                hard_blocks.append({"code": code, "message": message})

        def _add_warn(code: str, message: str) -> None:
            if not any(w["code"] == code for w in warnings):
                warnings.append({"code": code, "message": message})

        current_works_bytes = self._measure_migration_source_bytes()
        required_migrate_bytes = int(current_works_bytes * 1.15) + 200 * 1024 * 1024
        has_active_tasks = bool(self.get_active_tasks_summary().get("hasActive"))

        # Hard Block 4a: empty / null / control chars / non-absolute
        if not clean or "\x00" in clean or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in clean):
            _add_block("invalid_path", "目标目录路径为空或包含非法字符，请输入有效的完整路径。")
            return {
                "ok": False,
                "targetDir": clean,
                "effectiveDir": clean,
                "mode": clean_mode,
                "hardBlocks": hard_blocks,
                "warnings": warnings,
                "existingWorkspace": False,
                "isNonEmpty": False,
                "suggestedSubdir": "",
                "hasActiveTasks": has_active_tasks,
                "managedByEnv": bool(self.managed_by_env),
                "currentWorksBytes": current_works_bytes,
                "requiredMigrateBytes": required_migrate_bytes,
                "driveFreeBytes": None,
                "recommendedMode": "migrate",
            }

        target_path = Path(clean)
        is_unc = is_unc_path(clean)
        is_ext_local = is_extended_local_path(clean)
        if not (target_path.is_absolute() or is_ext_local or is_unc):
            _add_block("invalid_path", "请填写完整的绝对路径（例如 D:\\NaiwaStudioData）。")
            return {
                "ok": False,
                "targetDir": clean,
                "effectiveDir": clean,
                "mode": clean_mode,
                "hardBlocks": hard_blocks,
                "warnings": warnings,
                "existingWorkspace": False,
                "isNonEmpty": False,
                "suggestedSubdir": "",
                "hasActiveTasks": has_active_tasks,
                "managedByEnv": bool(self.managed_by_env),
                "currentWorksBytes": current_works_bytes,
                "requiredMigrateBytes": required_migrate_bytes,
                "driveFreeBytes": None,
                "recommendedMode": "migrate",
            }

        effective_path = (target_path / "NaiwaStudioData") if create_subdir else target_path

        # Hard Block 4b: file collision + leaf or subtree symlink/junction (NO blanket ancestor-junction ban!)
        try:
            if effective_path.exists() and not effective_path.is_dir():
                _add_block("invalid_path", "目标路径已存在同名文件，无法作为作品库文件夹使用。")
            elif create_subdir and target_path.exists() and not target_path.is_dir():
                _add_block("invalid_path", "所选上级路径是一个文件而非文件夹，请重新选择目录。")
        except OSError:
            pass

        if _is_link_or_junction(effective_path):
            _add_block("symlink_inside_target", "目标目录本身是符号链接或目录联接，请改选真实文件夹。")
        elif effective_path.is_dir() and _has_symlink_inside_subtree(effective_path):
            _add_block("symlink_inside_target", "目标目录内部包含符号链接或目录联接，请先清理或改选其他文件夹。")

        # Hard Blocks 1 & 2: System/protected dirs + App/repo dirs (portable `<exe_dir>/studio_data` exempted)
        app_dir = get_app_dir(self.repo_root)
        portable_allow = (app_dir / "studio_data") if is_portable_mode(self.repo_root, app_dir=app_dir) else None
        if not is_unc:
            danger_msg = check_dangerous_target_dir(
                effective_path,
                repo_root=self.repo_root,
                app_dir=app_dir,
                allow_portable_data_dir=portable_allow,
            )
            if danger_msg:
                code = "app_or_repo_dir" if ("代码仓库" in danger_msg or "软件程序" in danger_msg or ".git" in danger_msg) else "system_dir"
                _add_block(code, danger_msg)

        # Hard Block 3: Overlap with current works_dir (same / descendant / ancestor)
        try:
            cur_works_res = _setup_manager._strip_extended_local_prefix(self.storage.data_dir.resolve())
            eff_res = _setup_manager._strip_extended_local_prefix(effective_path.resolve())
            if _same_path_key(eff_res, cur_works_res):
                _add_block("overlap_current", "目标目录与当前作品库相同，无需切换。")
            elif eff_res.is_relative_to(cur_works_res):
                _add_block("overlap_current", "目标目录不能位于当前作品库内部（会引发无限递归复制），请选择独立文件夹。")
            elif cur_works_res.is_relative_to(eff_res):
                _add_block("overlap_current", "目标目录不能包含当前作品库作为其子目录，请选择平级或独立文件夹。")
        except (OSError, ValueError):
            pass

        # Hard Block 3b: Overlap with state_dir root or internal state subdirs (allow state_dir/studio_data!)
        try:
            state_res = _setup_manager._strip_extended_local_prefix(self.storage.state_dir.resolve())
            eff_res_st = _setup_manager._strip_extended_local_prefix(effective_path.resolve())
            if _same_path_key(eff_res_st, state_res):
                _add_block("overlap_state", "目标目录不能直接使用应用运行状态根目录，请选择独立文件夹或其中的 studio_data 子目录。")
            else:
                for internal_sub in ("webview_cache", "logs", "tmp", "tools", "runtime"):
                    sub_res = state_res / internal_sub
                    if _same_path_key(eff_res_st, sub_res) or eff_res_st.is_relative_to(sub_res):
                        _add_block(
                            "overlap_state",
                            f"目标目录不能位于应用内部运行目录（{internal_sub}）内，请改选独立文件夹。",
                        )
                        break
        except (OSError, ValueError):
            pass

        # Hard Block 5: Live write-probe without creating stray directories
        probe_dir: Path | None = None
        if effective_path.exists():
            if effective_path.is_dir():
                probe_dir = effective_path
        else:
            anc = _nearest_existing_ancestor(effective_path)
            if anc is not None and anc.is_dir():
                probe_dir = anc

        if probe_dir is None:
            _add_block("not_writable", "目标目录所在磁盘未挂载或网络共享不可访问，请检查盘符与连接状态。")
        else:
            ok_w, w_err = probe_dir_writable(probe_dir, create=False)
            if not ok_w:
                _add_block("not_writable", w_err or "目标目录没有写入权限，请检查权限设置或更换其他目录。")

        # Disk free space check
        drive_free_bytes: int | None = None
        if probe_dir is not None:
            try:
                drive_free_bytes = int(shutil.disk_usage(probe_dir).free)
            except OSError:
                drive_free_bytes = None

        # Hard Block 6: Migration space check (`free < current * 1.15 + 200 MB`)
        if clean_mode == "migrate" and drive_free_bytes is not None and drive_free_bytes < required_migrate_bytes:
            need_mb = required_migrate_bytes / (1024 * 1024)
            free_mb = drive_free_bytes / (1024 * 1024)
            _add_block(
                "insufficient_space",
                f"目标磁盘可用空间不足（需要至少 {need_mb:.0f} MB，当前仅剩余 {free_mb:.0f} MB），请先清理磁盘或更换盘符。",
            )

        # Workspace detection (read-only)
        existing_workspace = False
        is_non_empty = False
        suggested_subdir = ""
        try:
            if effective_path.is_dir() and not _is_link_or_junction(effective_path):
                existing_workspace = (effective_path / "sessions.json").is_file()
                if not existing_workspace:
                    with os.scandir(effective_path) as it:
                        is_non_empty = next(it, None) is not None
                    if is_non_empty:
                        suggested_subdir = str(effective_path / "NaiwaStudioData")
        except OSError:
            pass

        # Soft Warning 1: Low space on `fresh` (< 2 GB, or < 5 GB if video configured)
        if clean_mode == "fresh" and drive_free_bytes is not None:
            env_snap = _get_cached_environment(
                self.repo_root,
                self.storage.data_dir,
                self.storage.get_internal_settings(),
                state_dir=self.storage.state_dir,
            )
            min_fresh = (5 * 1024**3) if env_snap.get("video_configured") else (2 * 1024**3)
            if drive_free_bytes < min_fresh:
                gb_need = 5 if env_snap.get("video_configured") else 2
                _add_warn(
                    "low_space",
                    f"目标磁盘剩余空间偏低（低于 {gb_need} GB），后续保存较多图片或视频时可能很快写满。",
                )

        # Soft Warning 2: Non-empty non-Naiwa directory
        if is_non_empty:
            _add_warn(
                "non_empty_dir",
                "目标文件夹内已有其他文件，建议勾选在其中新建「NaiwaStudioData」子文件夹，避免与现有文件混放。",
            )

        # Soft Warning 3: Cloud-sync directories
        eff_low = str(effective_path).lower()
        if any(tok in eff_low for tok in _CLOUD_SYNC_TOKENS):
            _add_warn(
                "cloud_sync",
                "检测到网盘同步目录（如 OneDrive / 百度网盘 / 坚果云等），实时同步可能引起记录文件锁冲突或消耗大量流量。",
            )

        # Soft Warning 4: Network share or removable drive
        dtype = _win_drive_type_for_path(str(effective_path))
        if is_unc or dtype == _DRIVE_REMOTE:
            _add_warn(
                "network_drive",
                "目标位于网络共享或映射盘，网络断连时将无法读写作品（注：FFmpeg 工具与本地模型仍保存在本机固定硬盘）。",
            )
        elif dtype == _DRIVE_REMOVABLE:
            _add_warn(
                "removable_drive",
                "目标位于移动磁盘 / U 盘，使用期间请勿直接拔出，拔出后重启可能无法打开该作品库。",
            )

        # Soft Warning 5: Long Windows base path (> 140 chars)
        if len(str(effective_path)) > 140:
            _add_warn(
                "long_path",
                "目标目录路径较长（超过 140 个字符），建议选更浅的目录层级，避免部分工具或旧版资源管理器遇到路径长度限制。",
            )

        return {
            "ok": len(hard_blocks) == 0,
            "targetDir": str(target_path),
            "effectiveDir": str(effective_path),
            "mode": clean_mode,
            "hardBlocks": hard_blocks,
            "warnings": warnings,
            "existingWorkspace": existing_workspace,
            "isNonEmpty": is_non_empty,
            "suggestedSubdir": suggested_subdir,
            "hasActiveTasks": has_active_tasks,
            "managedByEnv": bool(self.managed_by_env),
            "currentWorksBytes": current_works_bytes,
            "requiredMigrateBytes": required_migrate_bytes,
            "driveFreeBytes": drive_free_bytes,
            "recommendedMode": "connect_existing" if existing_workspace else "migrate",
        }

    def _measure_migration_source_bytes(self) -> int:
        usage = self.storage.get_storage_usage()
        return int(usage.get("totalBytes") or 0)

    def _on_setup_install_complete(self, status: dict[str, Any]) -> None:
        if not isinstance(status, dict) or str(status.get("status") or "") != "completed":
            return
        engine = str(status.get("engine") or "").strip().lower()
        patch: dict[str, Any] = {}
        if engine == "ffmpeg":
            ff_path = str(status.get("ffmpegPath") or "").strip()
            if ff_path:
                patch["ffmpeg_path"] = ff_path
        elif engine == "sdcpp":
            sdcpp_path = str(status.get("sdcppPath") or "").strip()
            models_dir = str(status.get("modelsDir") or "").strip()
            if sdcpp_path:
                patch["local_sdcpp_path"] = sdcpp_path
            if models_dir:
                patch["local_sdcpp_models_dir"] = models_dir
            patch["local_backend_mode"] = "sdcpp"
            patch["channel"] = "local_qwen"
            patch["onboarding_done"] = True
        elif engine == "qil":
            qil_path = str(status.get("qilPath") or "").strip()
            if qil_path:
                patch["local_qil_path"] = qil_path
            rt_dir = str(status.get("runtimeDir") or "").strip()
            if rt_dir:
                patch["local_qil_runtime_dir"] = rt_dir
            try:
                cur_mode = str(self.storage.get_internal_settings().get("local_backend_mode") or "auto").strip().lower()
            except Exception:
                cur_mode = "auto"
            if cur_mode == "sdcpp":
                patch["local_backend_mode"] = "qil"
            patch["channel"] = "local_qwen"
            patch["onboarding_done"] = True
        try:
            if patch:
                self.storage.update_settings(patch)
        except Exception as exc:
            _log.warning("Failed to persist settings after setup install complete (engine=%s): %s", engine, exc)
        finally:
            invalidate_environment_cache(self.repo_root, self.storage.data_dir)

    def _make_preview_proc_register(self) -> Callable[[Any | None], None]:
        last: list[Any] = [None]
        registry = get_global_process_registry()

        def _reg(proc: Any | None) -> None:
            old_proc: Any | None = None
            should_kill = False
            with self._preview_lock:
                if last[0] is not None:
                    old_proc = last[0]
                    self._preview_procs.discard(old_proc)
                    last[0] = None
                if proc is not None:
                    self._preview_procs.add(proc)
                    last[0] = proc
                    should_kill = self._shutdown_event.is_set()
            if old_proc is not None:
                registry.unregister(old_proc)
            if proc is not None:
                reg_ok = registry.register(proc, kind="preview_local", job_id="preview")
                if (not reg_ok) or should_kill:
                    terminate_process_tree(proc, grace_sec=0.5)

        return _reg

    def _get_all_active_referenced_urls(self) -> set[str]:
        urls = set(self.video_jobs.get_active_referenced_urls())
        urls.update(self.jobs.get_active_referenced_urls())
        with self._media_ops_lock:
            for info in self._media_ops.values():
                for u in info.get("refUrls") or ():
                    if isinstance(u, str) and u.strip():
                        urls.add(u.strip().lstrip("/"))
        return urls

    @contextlib.contextmanager
    def _track_media_op(
        self,
        kind: str,
        *,
        label: str = "媒体处理",
        work_ids: list[str] | None = None,
        ref_urls: list[str] | set[str] | tuple[str, ...] | None = None,
    ) -> Any:
        op_id = f"mjob_{uuid.uuid4().hex[:10]}"
        cancel_ev = threading.Event()
        if self._shutdown_event.is_set():
            cancel_ev.set()
        registry = get_global_process_registry()
        proc_lock = threading.Lock()
        last_proc: list[Any] = [None]

        def _proc_reg(proc: Any | None) -> None:
            old_p: Any | None = None
            should_kill = False
            with proc_lock:
                if last_proc[0] is not None:
                    old_p = last_proc[0]
                    last_proc[0] = None
                if proc is not None:
                    last_proc[0] = proc
                    should_kill = self._shutdown_event.is_set() or cancel_ev.is_set()
            if old_p is not None:
                registry.unregister(old_p)
            if proc is not None:
                reg_ok = registry.register(proc, kind="transcode", job_id=op_id)
                if (not reg_ok) or should_kill:
                    terminate_process_tree(proc, grace_sec=0.5)

        clean_refs = tuple(
            dict.fromkeys(str(u).strip().lstrip("/") for u in (ref_urls or ()) if isinstance(u, str) and u.strip())
        )
        with self._media_ops_lock:
            self._media_ops[op_id] = {
                "id": op_id,
                "kind": kind,
                "label": label,
                "workIds": [str(w) for w in (work_ids or []) if w],
                "refUrls": clean_refs,
                "cancelEvent": cancel_ev,
                "startedAt": time.time(),
            }
        try:
            yield op_id, cancel_ev, _proc_reg
        finally:
            _proc_reg(None)
            with self._media_ops_lock:
                self._media_ops.pop(op_id, None)

    def cancel_media_op(self, op_id: str) -> bool:
        with self._media_ops_lock:
            info = self._media_ops.get(op_id)
            if info is None:
                return False
            info["cancelEvent"].set()
        get_global_process_registry().terminate_by_job(op_id, grace_sec=0.5)
        return True

    def cancel_media_ops_for_works(self, work_ids: list[str]) -> None:
        id_set = {str(w).strip() for w in work_ids if str(w).strip()}
        if not id_set:
            return
        targets: list[str] = []
        with self._media_ops_lock:
            for oid, info in self._media_ops.items():
                if set(info.get("workIds") or ()) & id_set:
                    info["cancelEvent"].set()
                    targets.append(oid)
        registry = get_global_process_registry()
        for oid in targets:
            registry.terminate_by_job(oid, grace_sec=0.5)

    def get_active_tasks_summary(self) -> dict[str, Any]:
        """Unified active-task snapshot aligned with `desktop.py` quit confirmation & `/api/runtime/active-tasks`."""
        img_summary = self.jobs.get_active_tasks_summary()
        vid_summary = self.video_jobs.get_active_tasks_summary()
        setup_st = self.setup_runner.get_status()
        setup_running = bool(setup_st.get("running")) or str(setup_st.get("state") or "") in ("running", "installing")
        with self._media_ops_lock:
            media_items = [
                {"id": oid, "kind": info["kind"], "label": info["label"]}
                for oid, info in self._media_ops.items()
            ]
        with self._preview_lock:
            live_previews = 0
            for p in list(self._preview_procs):
                poll_fn = getattr(p, "poll", None)
                if callable(poll_fn):
                    try:
                        if poll_fn() is not None:
                            continue
                    except Exception:
                        continue
                live_previews += 1
        img_count = int(img_summary["count"])
        vid_count = int(vid_summary["count"])
        vid_sub = int(vid_summary["submitting"])
        media_count = len(media_items) + live_previews
        setup_count = 1 if setup_running else 0
        total_count = img_count + vid_count + media_count + setup_count
        details: list[str] = []
        if vid_count:
            details.append(f"云端视频 {vid_count} 项" + (f"（含提交中 {vid_sub} 项）" if vid_sub else ""))
        if img_count:
            details.append(f"生图 {img_count} 项")
        if media_count:
            details.append(f"转码/配字 {media_count} 项")
        if setup_running:
            details.append("环境安装 1 项")
        message = f"当前有 {total_count} 项生成/处理任务正在进行中（{'、'.join(details)}），直接退出可能中断保存。" if total_count else ""
        return {
            "hasActive": total_count > 0,
            "hasActiveTasks": total_count > 0,
            "total": total_count,
            "totalCount": total_count,
            "image": img_count,
            "imageCount": img_count,
            "video": vid_count,
            "videoCount": vid_count,
            "videoSubmitting": vid_sub,
            "videoSubmittingCount": vid_sub,
            "transcode": media_count,
            "mediaCount": media_count,
            "previewCount": live_previews,
            "setup": setup_count,
            "setupRunning": setup_running,
            "details": details,
            "message": message,
            "activeImageJobs": img_summary["jobs"],
            "activeVideoJobs": vid_summary["jobs"],
            "activeMediaOps": media_items,
            "setupStatus": setup_st,
        }

    def shutdown_workers(self, timeout: float = 5.0, *, seal_registry: bool = False) -> None:
        deadline = time.monotonic() + max(0.5, timeout)
        self._shutdown_event.set()
        with self._media_ops_lock:
            for info in self._media_ops.values():
                info["cancelEvent"].set()
        grace = max(0.2, min(1.5, deadline - time.monotonic()))
        registry = get_global_process_registry()
        registry.seal_and_terminate_all(kind="preview_local", grace_sec=grace, seal=False)
        registry.seal_and_terminate_all(kind="transcode", grace_sec=grace, seal=False)
        with self._preview_lock:
            preview_procs = list(self._preview_procs)
        _terminate_procs_parallel(preview_procs, grace_sec=grace, deadline=deadline, prefix="naiwa-prev-kill")
        self.video_jobs.shutdown(timeout=max(0.5, deadline - time.monotonic()))
        self.jobs.shutdown(timeout=max(0.2, deadline - time.monotonic()))
        self.setup_runner.shutdown(timeout=max(0.2, deadline - time.monotonic()))
        self.storage_switcher.shutdown(timeout=max(0.2, deadline - time.monotonic()))
        if getattr(self, "_cleanup_thread", None) is not None and self._cleanup_thread.is_alive():
            self._cleanup_thread.join(timeout=0.3)
        if seal_registry:
            registry.seal_and_terminate_all(grace_sec=max(0.2, deadline - time.monotonic()), seal=True)

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request: Any, client_address: Any) -> None:
        import sys

        _, exc_val, _ = sys.exc_info()
        if isinstance(exc_val, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class NaiwaRequestHandler(BaseHTTPRequestHandler):
    server: NaiwaServer  # type: ignore[assignment]
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        self._body_consumed = False
        self._headers_sent = False
        self._last_status_code = 0
        self._force_linger_close = False
        try:
            self.connection.settimeout(15)
        except OSError:
            pass

    def handle_one_request(self) -> None:
        self._body_consumed = False
        self._headers_sent = False
        self._last_status_code = 0
        self._force_linger_close = False
        self.headers = None  # type: ignore[assignment]
        super().handle_one_request()

    def send_response_only(self, code: int, message: str | None = None) -> None:
        self._last_status_code = int(code)
        super().send_response_only(code, message)

    def end_headers(self) -> None:
        if not (100 <= getattr(self, "_last_status_code", 200) < 200):
            self._headers_sent = True
        super().end_headers()

    def finish(self) -> None:
        try:
            wfile = getattr(self, "wfile", None)
            if wfile is not None and not getattr(wfile, "closed", True):
                try:
                    wfile.flush()
                except (OSError, ValueError):
                    pass
            # RFC 9112 §9.6 lingering close: on Windows, closing a socket with unread request body
            # in the kernel receive buffer emits TCP RST, aborting the client's read of our error response.
            if self._has_unconsumed_request_body() or getattr(self, "_force_linger_close", False):
                conn = getattr(self, "connection", None)
                shutdown_fn = getattr(conn, "shutdown", None)
                if callable(shutdown_fn):
                    try:
                        shutdown_fn(socket.SHUT_WR)
                    except (OSError, ValueError, AttributeError):
                        pass
                recv_fn = getattr(conn, "recv", None)
                settimeout_fn = getattr(conn, "settimeout", None)
                if callable(recv_fn):
                    deadline = time.monotonic() + 0.05
                    drained = 0
                    try:
                        while drained < 65536:
                            rem = deadline - time.monotonic()
                            if rem <= 0.0:
                                break
                            if callable(settimeout_fn):
                                settimeout_fn(rem)
                            chunk = recv_fn(4096)
                            if not chunk:
                                break
                            drained += len(chunk)
                    except (OSError, ValueError, AttributeError):
                        pass
        finally:
            super().finish()

    def parse_request(self) -> bool:
        self._body_consumed = False
        self._headers_sent = False
        self._last_status_code = 0
        self._force_linger_close = False
        ok = super().parse_request()
        if ok:
            for chdr in (self.headers.get_all("Connection") or []):
                if any(tok.strip().lower() == "close" for tok in chdr.split(",")):
                    self.close_connection = True
                    break
        return ok

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _has_unconsumed_request_body(self) -> bool:
        if getattr(self, "_body_consumed", False):
            return False
        hdrs = getattr(self, "headers", None)
        if hdrs is None:
            return False
        te_vals = [v.strip() for v in (hdrs.get_all("Transfer-Encoding") or []) if v and v.strip()]
        if te_vals:
            return True
        cl_vals = hdrs.get_all("Content-Length") or []
        if not cl_vals:
            return False
        if len(cl_vals) != 1:
            return True
        raw_cl = cl_vals[0].strip()
        return (not _STRICT_DIGITS_RE.fullmatch(raw_cl)) or int(raw_cl) != 0

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if self.server._shutdown_event.is_set() or self.close_connection or self._has_unconsumed_request_body():
            self.send_header("Connection", "close")
            self.close_connection = True

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self.close_connection = True
        if getattr(self, "_headers_sent", False):
            return
        if code in (HTTPStatus.REQUEST_URI_TOO_LONG, HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE):
            self._force_linger_close = True
        if getattr(self, "request_version", "") == "HTTP/0.9":
            self.request_version = self.protocol_version
        head_only = getattr(self, "command", None) == "HEAD"
        if code == HTTPStatus.NOT_IMPLEMENTED:
            err_msg = "不支持的请求方法"
        elif code == HTTPStatus.METHOD_NOT_ALLOWED:
            err_msg = "不允许的请求方法"
        elif code == HTTPStatus.REQUEST_URI_TOO_LONG:
            err_msg = "请求地址过长"
        elif code == HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE:
            err_msg = "请求头过大"
        elif code == HTTPStatus.HTTP_VERSION_NOT_SUPPORTED:
            err_msg = "不支持的 HTTP 协议版本"
        else:
            err_msg = "无效的 HTTP 请求"
        raw = json.dumps({"error": err_msg}, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if (
            not head_only
            and code >= 200
            and code not in (HTTPStatus.NO_CONTENT, HTTPStatus.RESET_CONTENT, HTTPStatus.NOT_MODIFIED)
        ):
            self._safe_write(raw)

    def _safe_write(self, data: bytes) -> None:
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            self.close_connection = True
            return

    def _send_json(
        self,
        status: int,
        payload: Any,
        head_only: bool = False,
        extra_secrets: list[str] | None = None,
    ) -> None:
        internal = self.server.storage.get_internal_settings()
        secrets = [
            str(internal.get("cloud_api_key") or "").strip(),
            str(internal.get("video_api_key") or "").strip(),
            str(internal.get("video_backup_api_key") or "").strip(),
        ]
        for ukey in ("cloud_api_base", "cloud_backup_base", "video_api_base", "video_backup_base"):
            raw_u = str(internal.get(ukey) or "").strip()
            if raw_u and "?" in raw_u:
                q_secs, _ = extract_url_query_secrets(raw_u)
                secrets.extend(q_secs)
        if extra_secrets:
            for s in extra_secrets:
                sc = str(s or "").strip()
                if sc:
                    secrets.append(sc)
        cleaned = _scrub_obj_secrets(payload, secrets)
        try:
            raw = json.dumps(cleaned, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except ValueError:
            found_nan: list[bool] = []
            sanitized = _replace_non_finite_floats(cleaned, found_nan)
            if found_nan:
                _log.warning("sanitized non-finite float in JSON response for %s", getattr(self, "path", ""))
            raw = json.dumps(sanitized, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head_only:
            self._safe_write(raw)

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        data: bytes,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if not head_only:
            self._safe_write(data)

    def _read_json_body(self) -> dict[str, Any]:
        te_headers = [v.strip() for v in (self.headers.get_all("Transfer-Encoding") or []) if v and v.strip()]
        if te_headers:
            self.close_connection = True
            raise ValueError("暂不支持 chunked 或 Transfer-Encoding 分块请求体")
        cl_headers = self.headers.get_all("Content-Length") or []
        if not cl_headers:
            self._body_consumed = True
            return {}
        if len(cl_headers) > 1:
            self.close_connection = True
            raise ValueError("请求包含重复的 Content-Length 请求头")
        raw_len = cl_headers[0].strip()
        if not _STRICT_DIGITS_RE.fullmatch(raw_len):
            self.close_connection = True
            raise ValueError("请求头 Content-Length 必须是非负整数")
        length = int(raw_len)
        if length == 0:
            self._body_consumed = True
            return {}
        if length > 20 * 1024 * 1024:
            self.close_connection = True
            raise ValueError("请求体过大")
        try:
            raw = self.rfile.read(length)
        except (TimeoutError, BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError) as exc:
            self.close_connection = True
            raise ValueError("请求体读取超时或连接中断") from exc
        if len(raw) < length:
            self.close_connection = True
            raise ValueError("请求体传输不完整")
        self._body_consumed = True
        try:
            data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("请求体不是合法的 UTF-8 JSON 格式") from exc
        if not isinstance(data, dict):
            raise ValueError("请求格式必须是 JSON 对象")
        return data

    def _stream_open_file_range(self, fh: Any, start: int, end: int) -> None:
        remaining = end - start + 1
        try:
            if start > 0:
                fh.seek(start)
            while remaining > 0:
                chunk = fh.read(min(_FILE_STREAM_CHUNK_BYTES, remaining))
                if not chunk:
                    self.close_connection = True
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
            self.close_connection = True

    def _stream_file_range(self, target: Path, start: int, end: int) -> None:
        try:
            with open(target, "rb") as fh:
                self._stream_open_file_range(fh, start, end)
        except OSError:
            self.close_connection = True

    def _serve_file(
        self,
        base_dir: Path,
        rel_path: str,
        head_only: bool = False,
        is_private: bool = False,
        already_unquoted: bool = False,
        no_store: bool = False,
    ) -> None:
        base_resolved = base_dir.resolve()
        # Normalize backslashes BEFORE stripping leading slashes so Windows UNC (%5C%5Chost%5Cshare) can NEVER reach resolve()
        raw_rel = rel_path if already_unquoted else urllib.parse.unquote(rel_path)
        clean = raw_rel.replace("\\", "/").lstrip("/")
        parts = clean.split("/") if clean else []
        if (
            not clean
            or ".." in parts
            or "\x00" in clean
            or ":" in clean
            or Path(clean).is_absolute()
        ):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "非法路径访问"}, head_only=head_only)
            return
        try:
            cur = base_resolved
            for seg in parts:
                if not seg or seg == ".":
                    continue
                cur = cur / seg
                if _is_link_or_junction(cur):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"}, head_only=head_only)
                    return
            target = cur.resolve()
        except (ValueError, OSError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效路径"}, head_only=head_only)
            return
        if not target.is_relative_to(base_resolved) or not target.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"}, head_only=head_only)
            return

        ext = target.suffix.lower()
        ctype = EXPLICIT_MIME_MAP.get(ext) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        try:
            fh = open(target, "rb")
        except OSError:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"}, head_only=head_only)
            return

        try:
            fstat = os.fstat(fh.fileno())
            if not stat.S_ISREG(fstat.st_mode):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"}, head_only=head_only)
                return
            file_size = fstat.st_size
            if no_store or (is_private and clean.startswith("tmp/")):
                cache = "no-store"
            elif is_private:
                cache = "private, max-age=3600"
            elif base_resolved == self.server.web_root and not clean.startswith("vendor/"):
                cache = "no-cache"
            else:
                cache = "public, max-age=86400"

            range_header = (self.headers.get("Range") or "").strip()
            if range_header.lower().startswith("bytes="):
                spec = range_header[6:].strip()
                if "," not in spec and "-" in spec:
                    start_s, end_s = spec.split("-", 1)
                    start_s, end_s = start_s.strip(), end_s.strip()
                    valid_range = True
                    start = 0
                    end = file_size - 1
                    try:
                        if start_s == "" and end_s != "":
                            if not _STRICT_DIGITS_RE.match(end_s):
                                valid_range = False
                            else:
                                suffix = int(end_s)
                                if suffix <= 0 or file_size == 0:
                                    valid_range = False
                                else:
                                    start = max(0, file_size - suffix)
                                    end = file_size - 1
                        elif start_s != "" and end_s == "":
                            if not _STRICT_DIGITS_RE.match(start_s):
                                valid_range = False
                            else:
                                start = int(start_s)
                                end = file_size - 1
                        elif start_s != "" and end_s != "":
                            if not (_STRICT_DIGITS_RE.match(start_s) and _STRICT_DIGITS_RE.match(end_s)):
                                valid_range = False
                            else:
                                start = int(start_s)
                                end = min(int(end_s), file_size - 1)
                        else:
                            valid_range = False
                    except ValueError:
                        valid_range = False

                    if not valid_range or start < 0 or start >= file_size or start > end:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self._send_security_headers()
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes */{file_size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return

                    length = end - start + 1
                    self.send_response(HTTPStatus.PARTIAL_CONTENT)
                    self._send_security_headers()
                    self.send_header("Content-Type", ctype)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                    self.send_header("Content-Length", str(length))
                    self.send_header("Cache-Control", cache)
                    self.end_headers()
                    if not head_only:
                        self._stream_open_file_range(fh, start, end)
                    return

            self.send_response(HTTPStatus.OK)
            self._send_security_headers()
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(file_size))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            if not head_only and file_size > 0:
                self._stream_open_file_range(fh, 0, file_size - 1)
        finally:
            fh.close()

    def _verify_host_header(self, head_only: bool = False) -> bool:
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1:
            self.close_connection = True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "缺少或重复的 Host 请求头"}, head_only=head_only)
            return False
        host = (hosts[0] or "").strip()
        if not host:
            self.close_connection = True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "缺少 Host 请求头"}, head_only=head_only)
            return False
        try:
            parsed = urllib.parse.urlsplit(f"//{host}")
            port = parsed.port
        except ValueError:
            self.close_connection = True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "非法的 Host 请求头"}, head_only=head_only)
            return False
        if (
            parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            self.close_connection = True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "非法的 Host 请求头"}, head_only=head_only)
            return False
        if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            self.close_connection = True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "仅允许本机回环地址访问"}, head_only=head_only)
            return False
        if port is not None and port != self.server.server_port:
            self.close_connection = True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Host 端口与当前服务端口不匹配"}, head_only=head_only)
            return False
        return True

    def _verify_local_origin(self) -> bool:
        if not self._verify_host_header():
            return False
        origins = self.headers.get_all("Origin") or []
        if len(origins) > 1:
            self.close_connection = True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "非法的重复 Origin 请求头"})
            return False
        origin = (origins[0] if origins else "").strip()
        if origin:
            try:
                parsed = urllib.parse.urlparse(origin)
                port = parsed.port
            except ValueError:
                self.close_connection = True
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "非法的 Origin 请求头"})
                return False
            eff_port = port if port is not None else (443 if parsed.scheme == "https" else 80)
            if (
                parsed.scheme != "http"
                or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
                or eff_port != self.server.server_port
            ):
                self.close_connection = True
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "拒绝跨站或跨端口写操作请求"})
                return False
        sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_site and sec_site not in ("same-origin", "none"):
            self.close_connection = True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "拒绝跨站写操作请求"})
            return False
        return True

    def _decode_segment(self, raw: str) -> str | None:
        seg = urllib.parse.unquote(raw).strip("/")
        if not seg or "/" in seg or "\\" in seg or "\x00" in seg or seg.strip() in ("", ".", ".."):
            return None
        return seg

    def _send_storage_os_error(self, exc: OSError, action: str = "保存数据") -> None:
        """Map storage OSError to actionable HTTP 507 / 403 / 500 without leaking raw home paths (B-09)."""
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
            self.close_connection = True
            return
        if getattr(self, "_headers_sent", False):
            self.close_connection = True
            return
        err_no = getattr(exc, "errno", None)
        winerr = getattr(exc, "winerror", None)
        raw_msg = str(exc or "").strip()
        if err_no == errno.ENOSPC or winerr in (39, 112):
            self._send_json(
                HTTPStatus.INSUFFICIENT_STORAGE,
                {"error": "磁盘空间不足，无法保存，请清理空间或更换作品库目录"},
            )
            return
        if (
            isinstance(exc, PermissionError)
            or err_no in (errno.EACCES, errno.EPERM, errno.EROFS)
            or winerr in (5, 19, 32, 33)
            or "只读保护" in raw_msg
        ):
            if "只读保护" in raw_msg and _CJK_RE.search(raw_msg):
                msg = scrub_home_dir(redact_text(raw_msg))[:300]
            else:
                msg = "存储目录或文件没有写入权限（可能是只读目录、被系统防护拦截或文件正被占用），请检查权限或更换作品库目录。"
            self._send_json(HTTPStatus.FORBIDDEN, {"error": msg})
            return
        self._send_json(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            {"error": f"{action}时读写本地存储失败，请检查磁盘连接、可用空间和写入权限后重试。"},
        )

    def _parse_request_target(self, *, head_only: bool = False) -> urllib.parse.SplitResult | None:
        raw_target = self.path or ""
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_target):
            self.close_connection = True
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的请求地址"}, head_only=head_only)
            return None
        try:
            parsed = urllib.parse.urlsplit(raw_target)
            port = parsed.port
        except ValueError:
            self.close_connection = True
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的请求地址"}, head_only=head_only)
            return None
        if parsed.scheme or parsed.netloc:
            eff_port = port if port is not None else (443 if parsed.scheme.lower() == "https" else 80)
            if (
                parsed.scheme.lower() != "http"
                or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
                or parsed.username is not None
                or parsed.password is not None
                or eff_port != self.server.server_port
            ):
                self.close_connection = True
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "请求地址与当前本机服务不匹配"}, head_only=head_only)
                return None
            if not parsed.path:
                parsed = parsed._replace(path="/")
        if not parsed.path.startswith("/"):
            self.close_connection = True
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的请求地址"}, head_only=head_only)
            return None
        return parsed

    def _handle_get_or_head(self, head_only: bool = False) -> None:
        if not self._verify_host_header(head_only=head_only):
            return
        parsed = self._parse_request_target(head_only=head_only)
        if parsed is None:
            return
        try:
            path = parsed.path

            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "app": "Naiwa Studio", "version": APP_VERSION}, head_only=head_only)
                return

            if path == "/api/bootstrap":
                settings = self.server.storage.get_public_settings()
                env_info = inspect_environment(
                    self.server.repo_root,
                    self.server.storage.get_internal_settings(),
                    data_dir=self.server.storage.data_dir,
                    state_dir=self.server.storage.state_dir,
                )
                storage_info = self.server.get_storage_info()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "presets": self.server.presets.to_public_dict(),
                        "customCharacters": self.server.storage.list_custom_characters(),
                        "sessions": self.server.storage.list_sessions(),
                        "settings": settings,
                        "environment": env_info,
                        "storageInfo": storage_info,
                        "storageHealth": storage_info["storageHealth"],
                        "activeJobs": self.server.jobs.list_active_jobs(),
                        "activeVideoJobs": self.server.video_jobs.list_active_jobs(),
                    },
                    head_only=head_only,
                )
                return

            if path == "/api/storage/info":
                self._send_json(HTTPStatus.OK, self.server.get_storage_info(), head_only=head_only)
                return

            if path == "/api/storage/switch-status":
                self._send_json(HTTPStatus.OK, self.server.storage_switcher.get_status(), head_only=head_only)
                return

            if path == "/api/setup/inspect":
                env_info = inspect_environment(
                    self.server.repo_root,
                    self.server.storage.get_internal_settings(),
                    data_dir=self.server.storage.data_dir,
                    state_dir=self.server.storage.state_dir,
                )
                self._send_json(HTTPStatus.OK, env_info, head_only=head_only)
                return

            if path == "/api/setup/install-status":
                self._send_json(HTTPStatus.OK, self.server.setup_runner.get_status(), head_only=head_only)
                return

            if path == "/api/settings":
                self._send_json(HTTPStatus.OK, self.server.storage.get_public_settings(), head_only=head_only)
                return

            if path == "/api/update-check":
                settings = self.server.storage.get_internal_settings()
                if not settings.get("update_check_enabled", True):
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "enabled": False,
                            "current": APP_VERSION,
                            "latest": None,
                            "hasUpdate": False,
                            "url": "",
                            "name": "",
                        },
                        head_only=head_only,
                    )
                    return
                self._send_json(HTTPStatus.OK, check_latest_release(APP_VERSION), head_only=head_only)
                return

            if path == "/api/runtime/active-tasks":
                self._send_json(HTTPStatus.OK, self.server.get_active_tasks_summary(), head_only=head_only)
                return

            if path == "/api/video/recovery-jobs":
                self._send_json(
                    HTTPStatus.OK,
                    {"jobs": self.server.video_jobs.get_recovery_jobs()},
                    head_only=head_only,
                )
                return

            if path == "/api/trash":
                list_fn = getattr(self.server.storage, "list_trash_items", None)
                if callable(list_fn):
                    self._send_json(
                        HTTPStatus.OK,
                        {"items": list_fn(), "supported": True},
                        head_only=head_only,
                    )
                else:
                    self._send_json(HTTPStatus.OK, {"items": [], "supported": False}, head_only=head_only)
                return

            if path == "/api/sessions":
                self._send_json(HTTPStatus.OK, {"sessions": self.server.storage.list_sessions()}, head_only=head_only)
                return

            if path.startswith("/api/jobs/"):
                job_id = self._decode_segment(path[len("/api/jobs/"):])
                job = None
                if job_id:
                    job = self.server.jobs.get_job(job_id) or self.server.video_jobs.get_job(job_id)
                if not job:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到生成任务"}, head_only=head_only)
                    return
                self._send_json(HTTPStatus.OK, job, head_only=head_only)
                return

            if path == "/" or path == "/index.html":
                self._serve_file(self.server.web_root, "index.html", head_only=head_only)
                return
            if path.startswith("/assets/"):
                self._serve_file(self.server.assets_root, path[len("/assets/"):], head_only=head_only)
                return
            if path.startswith("/data/"):
                raw_data_url = path.lstrip("/")
                resolved_media = self.server.storage.resolve_media_url(raw_data_url)
                if resolved_media is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"}, head_only=head_only)
                    return
                # Route via media_roots[subdir] with already_unquoted=True so `%2520` isn't double-unquoted (N-05)
                unquoted_parts = urllib.parse.unquote(raw_data_url).strip().replace("\\", "/").lstrip("/").split("/")
                subdir = unquoted_parts[1] if len(unquoted_parts) >= 3 else ""
                root_dir = self.server.storage.media_roots.get(subdir)
                if root_dir is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"}, head_only=head_only)
                    return
                root_resolved = root_dir.resolve()
                if not resolved_media.is_relative_to(root_resolved):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"}, head_only=head_only)
                    return
                rel_in_subdir = resolved_media.relative_to(root_resolved).as_posix()
                self._serve_file(
                    root_resolved,
                    rel_in_subdir,
                    head_only=head_only,
                    is_private=True,
                    already_unquoted=True,
                    no_store=(subdir == "tmp"),
                )
                return
            self._serve_file(self.server.web_root, path, head_only=head_only)
        except Exception:
            _log.exception("Unhandled %s error on %s", "HEAD" if head_only else "GET", self.path)
            if getattr(self, "_headers_sent", False):
                self.close_connection = True
            else:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": _friendly_server_error("读取数据")}, head_only=head_only)

    def do_GET(self) -> None:  # noqa: N802
        self._handle_get_or_head(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle_get_or_head(head_only=True)

    def do_OPTIONS(self) -> None:  # noqa: N802
        if not self._verify_host_header():
            return
        self._send_bytes(
            HTTPStatus.METHOD_NOT_ALLOWED,
            "application/json; charset=utf-8",
            json.dumps({"error": "不支持 OPTIONS 请求方法"}, ensure_ascii=False).encode("utf-8"),
            {"Allow": "GET, HEAD, POST, PUT, DELETE", "Cache-Control": "no-store"},
        )

    _POST_EXACT_ROUTES: dict[str, str] = {
        "/api/generate": "_post_generate",
        "/api/video/generate": "_post_video_generate",
        "/api/video/clip-gif": "_post_video_clip_gif",
        "/api/enhance-prompt": "_post_enhance_prompt",
        "/api/sessions": "_post_create_session",
        "/api/works/batch-star": "_post_works_batch_star",
        "/api/works/batch-delete": "_post_works_batch_delete",
        "/api/works/batch-caption": "_post_works_batch_caption",
        "/api/works/export-zip": "_post_works_export_zip",
        "/api/diagnostics/export": "_post_diagnostics_export",
        "/api/custom-characters/preview": "_post_custom_char_preview",
        "/api/custom-characters/save": "_post_custom_char_save",
        "/api/setup/test-engine": "_post_setup_test_engine",
        "/api/setup/test-cloud": "_post_setup_test_cloud",
        "/api/setup/test-video": "_post_setup_test_video",
        "/api/setup/list-models": "_post_setup_list_models",
        "/api/setup/preview-endpoint": "_post_setup_preview_endpoint",
        "/api/setup/parse-import": "_post_setup_parse_import",
        "/api/setup/install-local": "_post_setup_install_local",
        "/api/setup/install-ffmpeg": "_post_setup_install_ffmpeg",
        "/api/setup/install-cancel": "_post_setup_install_cancel",
        "/api/storage/preflight": "_post_storage_preflight",
        "/api/storage/switch": "_post_storage_switch",
        "/api/storage/switch-cancel": "_post_storage_switch_cancel",
        "/api/storage/cleanup": "_post_storage_cleanup",
        "/api/system/open-folder": "_post_system_open_folder",
    }

    _POST_PATTERN_ROUTES: tuple[tuple[Callable[[str], bool], str], ...] = (
        (lambda p: p.startswith("/api/jobs/") and p.endswith("/cancel"), "_post_job_cancel"),
        (lambda p: p.startswith("/api/video/recovery-jobs/") and p.endswith("/retry"), "_post_video_recovery_retry"),
        (lambda p: p.startswith("/api/trash/") and p.endswith("/restore"), "_post_trash_restore"),
        (lambda p: p.startswith("/api/works/") and p.endswith("/star"), "_post_work_star"),
        (lambda p: p.startswith("/api/works/") and p.endswith("/caption-preview"), "_post_work_caption_preview"),
        (lambda p: p.startswith("/api/works/") and p.endswith("/caption"), "_post_work_caption"),
    )

    def _post_upload_style_ref(self, path: str) -> None:
        ctype = (self.headers.get("Content-Type") or "").strip()
        if "multipart/form-data" in ctype.lower():
            te_headers = [v.strip() for v in (self.headers.get_all("Transfer-Encoding") or []) if v and v.strip()]
            if te_headers:
                self.close_connection = True
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "暂不支持 chunked 或 Transfer-Encoding 分块上传"})
                return
            cl_headers = self.headers.get_all("Content-Length") or []
            if len(cl_headers) != 1 or not _STRICT_DIGITS_RE.fullmatch(cl_headers[0].strip()):
                self.close_connection = True
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的上传大小请求头"})
                return
            length = int(cl_headers[0].strip())
            if length <= 0 or length > 20 * 1024 * 1024:
                self.close_connection = True
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "上传文件大小超出限制"})
                return
            try:
                raw_body = self.rfile.read(length)
            except (TimeoutError, BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "上传请求读取超时或连接中断"})
                return
            if len(raw_body) < length:
                self.close_connection = True
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "上传文件传输不完整"})
                return
            self._body_consumed = True
            safe_ctype = ctype.replace("\r", "").replace("\n", "")
            msg = BytesParser(policy=email_default_policy).parsebytes(
                f"Content-Type: {safe_ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + raw_body
            )
            file_bytes = None
            file_name = "ref.png"
            if msg.is_multipart():
                for part in msg.iter_parts():
                    if part.get_content_disposition() == "form-data" and part.get_filename():
                        file_name = part.get_filename()
                        file_bytes = part.get_payload(decode=True)
                        break
            if not file_bytes:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "缺少上传图片文件"})
                return
            saved = self.server.storage.save_uploaded_style_ref(file_name, file_bytes)
            self._send_json(HTTPStatus.OK, saved)
            return

        body = self._read_json_body()
        b64_data = _parse_optional_str(body.get("dataUrl"), "dataUrl", "")
        if "," in b64_data:
            b64_data = b64_data.split(",", 1)[1]
        try:
            raw_bytes = base64.b64decode(b64_data, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("上传图片数据格式无效") from exc
        fname = _parse_optional_str(body.get("filename"), "filename", "ref.png") or "ref.png"
        saved = self.server.storage.save_uploaded_style_ref(fname, raw_bytes)
        self._send_json(HTTPStatus.OK, saved)

    def _post_generate(self, path: str, body: dict[str, Any]) -> None:
        job = self.server.jobs.submit_generation(body)
        self._send_json(HTTPStatus.ACCEPTED, job)

    def _post_video_generate(self, path: str, body: dict[str, Any]) -> None:
        try:
            job = self.server.video_jobs.submit_video_generation(body)
        except (CloudAPIError, RuntimeError) as exc:
            raw_msg = str(exc or "").strip()
            if raw_msg and _CJK_RE.search(raw_msg) and not _RAW_HTML_OR_TB_RE.search(raw_msg):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": scrub_home_dir(redact_text(raw_msg))[:400]})
                return
            raise
        self._send_json(HTTPStatus.ACCEPTED, job)

    def _post_video_clip_gif(self, path: str, body: dict[str, Any]) -> None:
        work_id = str(body.get("workId") or "").strip()
        if not work_id:
            raise ValueError("缺少作品编号 workId")
        found = self.server.storage.find_work(work_id)
        if not found:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该视频作品"})
            return
        _, _, item = found
        used_captioned = bool(item.get("captionedVideo"))
        src_url = str(item.get("captionedVideo") or item.get("video") or "").strip()
        if not src_url:
            raise ValueError("该作品不是视频作品，无法截取片段转 GIF")
        src_mp4 = self.server.storage.resolve_media_url(src_url)
        if src_mp4 is None:
            raise ValueError("找不到该作品的 MP4 视频文件")

        raw_start = body.get("startSec", 0.0)
        raw_end = body.get("endSec")
        start_sec = _parse_finite_float(raw_start, "开始秒数")
        end_sec = _parse_finite_float(raw_end, "结束秒数")
        raw_fps = body.get("fps", 12)
        raw_width = body.get("width", 480)
        raw_max_mb = body.get("maxMb", 0)
        fps = max(8, min(24, _parse_finite_int(raw_fps, "GIF 帧率", default=12, allow_none=True)))
        width = max(200, min(960, _parse_finite_int(raw_width, "GIF 宽度", default=480, allow_none=True)))
        max_mb = max(0.0, _parse_finite_float(raw_max_mb, "GIF 文件大小上限", default=0.0, allow_none=True))

        settings = self.server.storage.get_internal_settings()
        ffmpeg_exe = find_ffmpeg_executable(
            str(settings.get("ffmpeg_path") or "").strip() or None,
            data_dir=self.server.storage.data_dir,
            state_dir=self.server.storage.state_dir,
        )
        if ffmpeg_exe is None:
            raise ValueError("尚未安装本地 FFmpeg 工具，请先在「设置」中一键安装 FFmpeg 后再截取 GIF")

        gif_name = f"clip_{int(time.time())}_{uuid.uuid4().hex[:8]}.gif"
        target_subdir = "captioned" if used_captioned else "outputs"
        dst_gif, gif_url = self.server.storage.allocate_media_path(target_subdir, gif_name)
        expected_fields = (
            {"captionedVideo": src_url}
            if used_captioned
            else {"captionedVideo": "", "video": src_url}
        )
        clip_meta = {
            "startSec": round(start_sec, 3),
            "endSec": round(end_sec, 3),
            "fps": fps,
            "width": width,
        }
        bytes_size = 0
        try:
            with self.server._track_media_op("clip_gif", label="截取 GIF", work_ids=[work_id], ref_urls=[src_url]) as (
                op_id,
                cancel_ev,
                proc_reg,
            ):
                clip_mp4_to_gif(
                    src_mp4,
                    dst_gif,
                    start_sec=start_sec,
                    end_sec=end_sec,
                    ffmpeg_path=ffmpeg_exe,
                    data_dir=self.server.storage.data_dir,
                    state_dir=self.server.storage.state_dir,
                    tmp_dir=self.server.storage.tmp_dir,
                    fps=fps,
                    width=width,
                    max_mb=max_mb,
                    cancel_event=cancel_ev,
                    proc_register=proc_reg,
                    job_id=op_id,
                )
                try:
                    bytes_size = int(dst_gif.stat().st_size)
                except OSError:
                    bytes_size = 0
            target_field = "captionedGif" if used_captioned else "gif"
            updated = self.server.storage.update_work_media_fields(
                work_id,
                {target_field: gif_url, "gifClipWindow": clip_meta},
                expected_fields=expected_fields,
            )
        except InterruptedError:
            unlink_file_with_retry(dst_gif, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            self._send_json(HTTPStatus.CONFLICT, {"error": "截取 GIF 已取消"})
            return
        except WorkStateConflictError as exc:
            unlink_file_with_retry(dst_gif, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            return
        except RuntimeError as exc:
            unlink_file_with_retry(dst_gif, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            raw_msg = str(exc or "").strip()
            if raw_msg and _CJK_RE.search(raw_msg) and not _RAW_HTML_OR_TB_RE.search(raw_msg):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": scrub_home_dir(redact_text(raw_msg))[:400]})
                return
            raise
        except Exception:
            unlink_file_with_retry(dst_gif, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            raise
        if updated is None:
            unlink_file_with_retry(dst_gif, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "作品在保存期间已被删除"})
            return
        self._send_json(
            HTTPStatus.OK,
            {"gif": gif_url, "item": updated, "bytesSize": bytes_size},
        )

    def _post_job_cancel(self, path: str, body: dict[str, Any]) -> None:
        job_id = self._decode_segment(path[len("/api/jobs/") : -len("/cancel")])
        ok = False
        if job_id:
            ok = (
                self.server.jobs.cancel_job(job_id)
                or self.server.video_jobs.cancel_job(job_id)
                or self.server.cancel_media_op(job_id)
            )
        self._send_json(HTTPStatus.OK, {"cancelled": ok})

    def _post_video_recovery_retry(self, path: str, body: dict[str, Any]) -> None:
        job_id = self._decode_segment(path[len("/api/video/recovery-jobs/") : -len("/retry")])
        if not job_id:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的恢复任务编号"})
            return
        status, payload = self.server.video_jobs.retry_recovery_job(job_id)
        self._send_json(status, payload)

    def _post_trash_restore(self, path: str, body: dict[str, Any]) -> None:
        item_id = self._decode_segment(path[len("/api/trash/") : -len("/restore")])
        if not item_id:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的回收站条目编号"})
            return
        restore_fn = getattr(self.server.storage, "restore_trash_item", None)
        if not callable(restore_fn):
            self._send_json(HTTPStatus.NOT_IMPLEMENTED, {"error": "当前版本暂未启用回收站恢复功能"})
            return
        res = restore_fn(item_id)
        if not res:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该回收站条目或已过期"})
            return
        self._send_json(
            HTTPStatus.OK,
            {"restored": True, "item": res, "sessions": self.server.storage.list_sessions()},
        )

    def _post_enhance_prompt(self, path: str, body: dict[str, Any]) -> None:
        scene_text = str(body.get("scene") or "")[:1000]
        creation_type = str(body.get("creationType") or "scene").strip()
        if creation_type == "sticker":
            self._send_json(HTTPStatus.OK, {"enhanced": scene_text})
            return
        style_mode = str(body.get("styleMode") or "world")
        style_id = body.get("worldId")
        style = self.server.presets.get_style(str(style_id), strict=True) if (style_mode == "world" and style_id) else None
        enhanced = enhance_scene_prompt(scene_text, style=style)
        self._send_json(HTTPStatus.OK, {"enhanced": enhanced})

    def _post_create_session(self, path: str, body: dict[str, Any]) -> None:
        sess = self.server.storage.create_session(body)
        self._send_json(HTTPStatus.CREATED, sess)

    def _post_works_batch_star(self, path: str, body: dict[str, Any]) -> None:
        ids = _parse_str_list(body.get("workIds"), "workIds", allow_empty=True)
        starred = bool(_parse_optional_bool(body.get("starred"), "starred", True))
        count = self.server.storage.batch_star_works(ids, starred)
        self._send_json(HTTPStatus.OK, {"updated": count})

    def _post_works_batch_delete(self, path: str, body: dict[str, Any]) -> None:
        ids = _parse_str_list(body.get("workIds"), "workIds", allow_empty=True)
        is_hard = _parse_hard_delete_flag(urllib.parse.urlsplit(self.path).query) or bool(
            _parse_optional_bool(body.get("hard"), "hard", False)
        )
        self.server.cancel_media_ops_for_works(ids)
        self.server.jobs.cancel_jobs_for_works(ids)
        vid_cancel_fn = self.server.video_jobs.cancel_jobs_for_works
        if _callable_accepts_kwarg(vid_cancel_fn, "hard_delete"):
            vid_cancel_fn(ids, hard_delete=is_hard)
        else:
            vid_cancel_fn(ids)
        protected_run_ids = {
            str(j.get("runId"))
            for j in (*self.server.jobs.list_active_jobs(), *self.server.video_jobs.list_active_jobs())
            if j.get("runId")
        }
        del_fn = self.server.storage.delete_works
        del_kw: dict[str, Any] = {}
        if _callable_accepts_kwarg(del_fn, "hard"):
            del_kw["hard"] = is_hard
        if _callable_accepts_kwarg(del_fn, "protected_run_ids"):
            del_kw["protected_run_ids"] = protected_run_ids
        count, removed_runs = del_fn(ids, **del_kw)
        for rid in removed_runs:
            self.server.jobs.cancel_jobs_for_run(rid)
            self.server.video_jobs.cancel_jobs_for_run(rid)
        self._send_json(HTTPStatus.OK, {"deleted": count, "sessions": self.server.storage.list_sessions()})

    def _post_works_batch_caption(self, path: str, body: dict[str, Any]) -> None:
        ids = _parse_str_list(body.get("workIds"), "workIds")
        cap_style = _parse_optional_str(body.get("captionStyle"), "captionStyle", "none") or "none"
        cap_text = _resolve_caption_text_arg(body)
        batch_fn = self.server.storage.batch_apply_work_caption
        batch_ref_urls: list[str] = []
        for wid in ids:
            found_b = self.server.storage.find_work(wid)
            if found_b:
                b_item = found_b[2]
                for bk in ("image", "video", "poster"):
                    bv = str(b_item.get(bk) or "").strip()
                    if bv:
                        batch_ref_urls.append(bv)
        try:
            with self.server._track_media_op("batch_caption", label="批量配字", work_ids=ids, ref_urls=batch_ref_urls) as (
                op_id,
                cancel_ev,
                proc_reg,
            ):
                extra_kw: dict[str, Any] = {}
                if _callable_accepts_kwarg(batch_fn, "cancel_event"):
                    extra_kw["cancel_event"] = cancel_ev
                if _callable_accepts_kwarg(batch_fn, "proc_register"):
                    extra_kw["proc_register"] = proc_reg
                if _callable_accepts_kwarg(batch_fn, "job_id"):
                    extra_kw["job_id"] = op_id
                res_batch = batch_fn(
                    ids,
                    style=cap_style,
                    text=cap_text,
                    caption_config=body.get("captionConfig"),
                    **extra_kw,
                )
        except InterruptedError:
            self._send_json(HTTPStatus.CONFLICT, {"error": "批量配字已取消"})
            return
        except RuntimeError as exc:
            err_msg = scrub_home_dir(redact_text(str(exc))).strip() or "批量配字处理失败，请重试"
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": err_msg})
            return
        if isinstance(res_batch, tuple) and len(res_batch) == 2:
            items, skipped_ids = res_batch
        else:
            items, skipped_ids = res_batch, []
        self._send_json(HTTPStatus.OK, {"updated": len(items), "items": items, "skippedIds": skipped_ids})

    def _post_works_export_zip(self, path: str, body: dict[str, Any]) -> None:
        ids = _parse_str_list(body.get("workIds"), "workIds")
        export_ref_urls: list[str] = []
        for wid in ids:
            found_e = self.server.storage.find_work(wid)
            if found_e:
                e_item = found_e[2]
                for ek in ("image", "captionedImage", "video", "gif", "captionedVideo", "captionedGif"):
                    ev = str(e_item.get(ek) or "").strip()
                    if ev:
                        export_ref_urls.append(ev)
        zip_path: Path | None = None
        try:
            with self.server._track_media_op("export_zip", label="导出作品包", work_ids=ids, ref_urls=export_ref_urls):
                res_zip = self.server.storage.build_works_zip_file(ids)
                if isinstance(res_zip, tuple) and len(res_zip) == 3:
                    zip_path, written_count, skipped_count = res_zip
                else:
                    zip_path, written_count, skipped_count = res_zip, len(ids), 0
                stamp = time.strftime("%Y%m%d-%H%M%S")
                with open(zip_path, "rb") as fh:
                    file_size = os.fstat(fh.fileno()).st_size
                    self.send_response(HTTPStatus.OK)
                    self._send_security_headers()
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(file_size))
                    self.send_header("Content-Disposition", f'attachment; filename="naiwa-pack-{stamp}.zip"')
                    self.send_header("X-Export-Count", str(written_count))
                    self.send_header("X-Skipped-Count", str(skipped_count))
                    self.end_headers()
                    if file_size > 0:
                        self._stream_open_file_range(fh, 0, file_size - 1)
        finally:
            if zip_path is not None:
                unlink_file_with_retry(zip_path, retries=6, base_delay=0.03, missing_ok=True, ignore_errors=True)

    def _post_diagnostics_export(self, path: str, body: dict[str, Any]) -> None:
        zip_bytes = _build_diagnostics_zip(self.server.repo_root, self.server.storage)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self._send_bytes(
            HTTPStatus.OK,
            "application/zip",
            zip_bytes,
            {"Content-Disposition": f'attachment; filename="naiwa-diagnostics-{stamp}.zip"'},
        )

    def _post_work_star(self, path: str, body: dict[str, Any]) -> None:
        work_id = self._decode_segment(path[len("/api/works/") : -len("/star")])
        if not work_id:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的作品编号"})
            return
        starred = _parse_optional_bool(body.get("starred"), "starred", None)
        item = self.server.storage.toggle_work_star(work_id, starred=starred)
        if not item:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该作品"})
            return
        self._send_json(HTTPStatus.OK, item)

    def _post_work_caption_preview(self, path: str, body: dict[str, Any]) -> None:
        work_id = self._decode_segment(path[len("/api/works/") : -len("/caption-preview")])
        if not work_id:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的作品编号"})
            return
        cap_style = _parse_optional_str(body.get("captionStyle"), "captionStyle", "none") or "none"
        cap_text = _resolve_caption_text_arg(body)
        preview = self.server.storage.preview_work_caption(
            work_id,
            style=cap_style,
            text=cap_text,
            caption_config=body.get("captionConfig"),
        )
        if not preview:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该作品"})
            return
        self._send_json(HTTPStatus.OK, preview)

    def _post_work_caption(self, path: str, body: dict[str, Any]) -> None:
        work_id = self._decode_segment(path[len("/api/works/") : -len("/caption")])
        if not work_id:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的作品编号"})
            return
        cap_style = _parse_optional_str(body.get("captionStyle"), "captionStyle", "none") or "none"
        cap_text = _resolve_caption_text_arg(body)
        cap_fn = self.server.storage.apply_work_caption
        cap_ref_urls: list[str] = []
        found_cap = self.server.storage.find_work(work_id)
        if found_cap:
            c_item = found_cap[2]
            for ck in ("image", "video", "poster"):
                cv = str(c_item.get(ck) or "").strip()
                if cv:
                    cap_ref_urls.append(cv)
        try:
            with self.server._track_media_op("caption", label="视频/图片配字", work_ids=[work_id], ref_urls=cap_ref_urls) as (
                op_id,
                cancel_ev,
                proc_reg,
            ):
                extra_kw: dict[str, Any] = {}
                if _callable_accepts_kwarg(cap_fn, "cancel_event"):
                    extra_kw["cancel_event"] = cancel_ev
                if _callable_accepts_kwarg(cap_fn, "proc_register"):
                    extra_kw["proc_register"] = proc_reg
                if _callable_accepts_kwarg(cap_fn, "job_id"):
                    extra_kw["job_id"] = op_id
                item = cap_fn(
                    work_id,
                    style=cap_style,
                    text=cap_text,
                    caption_config=body.get("captionConfig"),
                    **extra_kw,
                )
        except InterruptedError:
            self._send_json(HTTPStatus.CONFLICT, {"error": "配字处理已取消"})
            return
        except WorkStateConflictError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            return
        except RuntimeError as exc:
            raw_msg = str(exc or "").strip()
            if raw_msg and _CJK_RE.search(raw_msg) and not _RAW_HTML_OR_TB_RE.search(raw_msg):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": scrub_home_dir(redact_text(raw_msg))[:400]})
                return
            raise
        if not item:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该作品"})
            return
        self._send_json(HTTPStatus.OK, item)

    def _post_custom_char_preview(self, path: str, body: dict[str, Any]) -> None:
        raw_input = str(body.get("name") or "").strip()
        trait = str(body.get("trait") or "").strip()
        base_id = str(body.get("baseCharId") or "naiwa").strip()
        channel = str(body.get("channel") or self.server.storage.get_internal_settings().get("channel") or "local_qwen").strip()
        if channel not in VALID_CHANNELS:
            raise ValueError(f"不支持的生图通道：{channel}")
        if not raw_input or not trait or any(ch in raw_input for ch in ("\x00", "\r", "\n")) or "\x00" in trait:
            raise ValueError("请填写有效的角色名与外貌特征")
        full_name = raw_input if raw_input.startswith("奶") else f"奶{raw_input}"
        if len(full_name) < 2:
            raise ValueError("请在“奶”字后再输入至少 1 个字作为角色名")
        if len(full_name) > 24 or len(trait) > 300:
            raise ValueError("角色名不超过 24 字，特征描述不超过 300 字")
        self.server.storage.ensure_custom_character_name_available(full_name)
        base = self.server.presets.get_variant(base_id, strict=True)
        base_sheet = self.server.presets.resolve_path(base["sheet_path"])
        preview_name = f"cc_prev_{uuid.uuid4().hex[:10]}.png"
        preview_path = self.server.storage.tmp_dir / preview_name

        try:
            if self.server._shutdown_event.is_set():
                raise InterruptedError("服务正在关闭，已取消预览生成")
            if channel == "local_qwen":
                if not self.server.gpu_lock.acquire(timeout=0.5):
                    self._send_json(
                        HTTPStatus.CONFLICT,
                        {"error": "本地显卡正在执行生图任务，请等待当前任务完成或取消后再生成自创角色预览。"},
                    )
                    return
                proc_reg = self.server._make_preview_proc_register()
                try:
                    prompt = self.server.presets.custom_template["sheet_prompt_pattern"].format(
                        name=full_name, trait=trait
                    )
                    backend = _create_local_backend(
                        repo_root=self.server.repo_root,
                        data_dir=self.server.storage.data_dir,
                        settings=self.server.storage.get_internal_settings(),
                        presets=self.server.presets,
                        tmp_dir=self.server.storage.tmp_dir,
                        state_dir=self.server.storage.state_dir,
                    )
                    backend.generate_custom_sheet(
                        base_sheet,
                        prompt,
                        preview_path,
                        cancel_event=self.server._shutdown_event,
                        proc_register=proc_reg,
                    )
                finally:
                    proc_reg(None)
                    self.server.gpu_lock.release()
            else:
                prompt = self.server.presets.custom_template["sheet_prompt_pattern"].format(
                    name=full_name, trait=trait
                )
                req_cancel = threading.Event()
                watch_stop = threading.Event()

                def _watch_shutdown() -> None:
                    while not watch_stop.wait(0.1):
                        if self.server._shutdown_event.is_set():
                            req_cancel.set()
                            return

                watcher = threading.Thread(target=_watch_shutdown, daemon=True)
                watcher.start()
                try:
                    backend = CloudRefBackend(
                        self.server.storage.get_internal_settings(),
                        tmp_dir=self.server.storage.tmp_dir,
                        data_dir=self.server.storage.data_dir,
                        state_dir=self.server.storage.state_dir,
                    )
                    backend.generate_custom_sheet(
                        base_sheet,
                        prompt,
                        preview_path,
                        cancel_event=req_cancel,
                    )
                finally:
                    watch_stop.set()
                    watcher.join(timeout=0.3)
        except CloudAPIError as exc:
            unlink_file_with_retry(preview_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            self._send_json(
                HTTPStatus.BAD_GATEWAY if exc.status_code >= 500 or exc.category in ("network", "relay", "timeout") else HTTPStatus.BAD_REQUEST,
                {
                    "error": str(exc),
                    "errorCategory": exc.category,
                    "traceIds": exc.trace_ids,
                },
            )
            return
        except InterruptedError as exc:
            unlink_file_with_retry(preview_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
            return
        except RuntimeError as exc:
            unlink_file_with_retry(preview_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            raw_msg = str(exc or "").strip()
            if raw_msg and _CJK_RE.search(raw_msg) and not _RAW_HTML_OR_TB_RE.search(raw_msg):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": scrub_home_dir(redact_text(raw_msg))[:400]})
                return
            raise
        except Exception:
            unlink_file_with_retry(preview_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            raise

        self._send_json(
            HTTPStatus.OK,
            {
                "name": full_name,
                "trait": trait,
                "baseCharId": base_id,
                "previewUrl": f"data/tmp/{preview_name}",
            },
        )

    def _post_custom_char_save(self, path: str, body: dict[str, Any]) -> None:
        raw_input = str(body.get("name") or "").strip()
        trait = str(body.get("trait") or "").strip()
        base_id = str(body.get("baseCharId") or "naiwa").strip()
        preview_url = str(body.get("previewUrl") or "").strip().lstrip("/")
        if (
            not raw_input
            or not trait
            or any(ch in raw_input for ch in ("\x00", "\r", "\n"))
            or any(ch in trait for ch in ("\x00",))
            or len(trait) > 300
        ):
            raise ValueError("角色名或特征描述不合法")
        full_name = raw_input if raw_input.startswith("奶") else f"奶{raw_input}"
        if len(full_name) < 2 or len(full_name) > 24:
            raise ValueError("角色名或特征描述不合法")
        self.server.storage.ensure_custom_character_name_available(full_name)
        if not preview_url.startswith("data/tmp/cc_prev_"):
            raise ValueError("无效的角色预览地址")
        preview_path = self.server.storage.resolve_media_url(preview_url)
        if not preview_path or not _is_static_image_path(preview_path):
            raise ValueError("缺少有效的角色三视图预览")
        char_rec = self.server.storage.save_custom_character(full_name, trait, base_id, preview_path)
        self._send_json(HTTPStatus.CREATED, char_rec)

    def _post_setup_test_engine(self, path: str, body: dict[str, Any]) -> None:
        eff_settings = self.server.storage.get_internal_settings()
        if "local_backend_mode" in body and isinstance(body.get("local_backend_mode"), str):
            mode = body["local_backend_mode"].strip()
            if mode not in VALID_LOCAL_BACKEND_MODES:
                raise ValueError("无效的本地运行引擎选项")
            eff_settings["local_backend_mode"] = mode
        if "local_sdcpp_vram_gb" in body and body.get("local_sdcpp_vram_gb") is not None:
            vram_val = str(body["local_sdcpp_vram_gb"]).strip()
            if vram_val not in VALID_SDCPP_VRAM_OPTIONS:
                raise ValueError("无效的显存上限选项")
            eff_settings["local_sdcpp_vram_gb"] = vram_val
        # Allow testing unsaved local_qil_path / local_sdcpp_path / local_sdcpp_models_dir
        if "local_qil_path" in body and isinstance(body.get("local_qil_path"), str):
            probe_qil = normalize_qil_path_input(body["local_qil_path"])
            if probe_qil:
                err_msg = describe_qil_path_error(probe_qil)
                if err_msg:
                    raise ValueError(err_msg)
                eff_settings["local_qil_path"] = probe_qil
            else:
                eff_settings["local_qil_path"] = ""
        if "local_sdcpp_path" in body and isinstance(body.get("local_sdcpp_path"), str):
            probe_sd = normalize_sdcpp_path_input(body["local_sdcpp_path"])
            if probe_sd:
                err_msg = describe_sdcpp_path_error(probe_sd)
                if err_msg:
                    raise ValueError(err_msg)
                eff_settings["local_sdcpp_path"] = probe_sd
            else:
                eff_settings["local_sdcpp_path"] = ""
        if "local_sdcpp_models_dir" in body and isinstance(body.get("local_sdcpp_models_dir"), str):
            probe_md = normalize_qil_path_input(body["local_sdcpp_models_dir"])
            if probe_md:
                err_msg = describe_models_dir_error(probe_md)
                if err_msg:
                    raise ValueError(err_msg)
                eff_settings["local_sdcpp_models_dir"] = probe_md
            else:
                eff_settings["local_sdcpp_models_dir"] = ""
        env_info = inspect_environment(
            self.server.repo_root,
            eff_settings,
            data_dir=self.server.storage.data_dir,
            state_dir=self.server.storage.state_dir,
        )
        self._send_json(HTTPStatus.OK, env_info)

    def _post_setup_parse_import(self, path: str, body: dict[str, Any]) -> None:
        raw_text = body.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise ValueError("请粘贴需要导入的配置文本（支持 cURL / Cherry Studio / ChatBox / NextChat / .env）")
        if len(raw_text) > 32768:
            raise ValueError("导入文本过长（上限 32 KB）")
        parsed = _enrich_import_for_video_and_exact(raw_text, parse_cloud_import_text(raw_text))
        raw_json = json.dumps(parsed, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            HTTPStatus.OK,
            "application/json; charset=utf-8",
            raw_json,
            {"Cache-Control": "no-store"},
        )

    def _post_setup_test_cloud(self, path: str, body: dict[str, Any]) -> None:
        for skey in ("cloud_api_base", "cloud_model", "cloud_api_key", "cloud_protocol", "cloud_auth_mode", "cloud_key_pool_mode"):
            if skey in body and body[skey] is not None and not isinstance(body[skey], str):
                raise ValueError("参数格式错误：云端接口配置项必须是字符串")
        for bkey in ("cloud_exact_url", "allow_private_cloud_relay", "check_all_keys"):
            if bkey in body and body[bkey] is not None and not isinstance(body[bkey], bool):
                raise ValueError(f"参数格式错误：{bkey} 必须是布尔开关")
        internal = self.server.storage.get_internal_settings()
        saved_base = str(internal.get("cloud_api_base") or "").strip().rstrip("/")
        raw_base = body.get("cloud_api_base")
        req_base = raw_base.strip().rstrip("/") if isinstance(raw_base, str) else saved_base
        raw_model = body.get("cloud_model")
        req_model = (
            raw_model.strip()
            if isinstance(raw_model, str) and raw_model.strip()
            else str(internal.get("cloud_model") or "gpt-image-1")
        )
        req_proto = (
            str(body.get("cloud_protocol")).strip()
            if isinstance(body.get("cloud_protocol"), str) and body.get("cloud_protocol").strip()
            else str(internal.get("cloud_protocol") or "auto")
        )
        req_auth = (
            str(body.get("cloud_auth_mode")).strip()
            if isinstance(body.get("cloud_auth_mode"), str) and body.get("cloud_auth_mode").strip()
            else str(internal.get("cloud_auth_mode") or "auto")
        )
        req_exact = bool(body["cloud_exact_url"]) if isinstance(body.get("cloud_exact_url"), bool) else bool(internal.get("cloud_exact_url"))
        req_allow_lan = (
            bool(body["allow_private_cloud_relay"])
            if isinstance(body.get("allow_private_cloud_relay"), bool)
            else bool(internal.get("allow_private_cloud_relay"))
        )
        from app.cloud_import import sanitize_api_key
        from app.storage import VALID_AUTH_MODES, VALID_CLOUD_PROTOCOLS, VALID_KEY_POOL_MODES

        if not req_base:
            raise ValueError("请先填写云端接口地址（Base URL）")
        if req_base.endswith("#") and req_base != "#":
            req_exact = True
            req_base = req_base[:-1].rstrip("/")
        req_base = _restore_masked_url_query_secrets(req_base, saved_base)
        if req_proto not in VALID_CLOUD_PROTOCOLS:
            raise ValueError(f"不支持的云端生图协议：{req_proto}")
        if req_auth not in VALID_AUTH_MODES:
            raise ValueError(f"不支持的鉴权方式：{req_auth}")
        req_pool = (
            str(body.get("cloud_key_pool_mode")).strip()
            if isinstance(body.get("cloud_key_pool_mode"), str) and body.get("cloud_key_pool_mode").strip()
            else str(internal.get("cloud_key_pool_mode") or "client_rotate")
        )
        if req_pool not in VALID_KEY_POOL_MODES:
            raise ValueError(f"不支持的多密钥模式：{req_pool}")

        raw_key = body.get("cloud_api_key")
        req_key = raw_key.strip() if isinstance(raw_key, str) else ""
        if req_key and not _is_masked_secret_placeholder(req_key):
            san_pre = sanitize_api_key(req_key)
            if not san_pre["valid"]:
                raise ValueError("云端 API Key 包含非法或非英文字符，请核对是否误粘贴了中文或特殊符号")
            req_key = san_pre["key"]
        query_secrets, _ = extract_url_query_secrets(req_base)
        key_opt = is_cloud_key_optional(req_base, req_model, req_proto, req_auth)
        if not req_key or _is_masked_secret_placeholder(req_key):
            if key_opt and not _same_cloud_credential_scope(saved_base, req_base):
                req_key = ""
            elif _same_cloud_credential_scope(saved_base, req_base):
                req_key = str(internal.get("cloud_api_key") or "").strip()
            elif key_opt:
                req_key = ""
            else:
                raise ValueError("接口地址已变更，请先输入新地址对应的 API Key 再测试连通")
        if req_key:
            san = sanitize_api_key(req_key)
            if not san["valid"]:
                raise ValueError("云端 API Key 包含非法或非英文字符，请核对是否误粘贴了中文或特殊符号")
            req_key = san["key"]
            if len(req_key) > 4096:
                raise ValueError("云端 API Key 长度超出安全上限（4096 字符）")
        extra_kw: dict[str, Any] = {}
        if _callable_accepts_kwarg(test_cloud_connection, "check_all_keys") and isinstance(body.get("check_all_keys"), bool):
            extra_kw["check_all_keys"] = body["check_all_keys"]
        if "cloud_custom_headers" in body and body["cloud_custom_headers"] is not None:
            raw_hdr = body["cloud_custom_headers"]
            has_explicit_hdr = True
        elif "custom_headers" in body and body["custom_headers"] is not None:
            raw_hdr = body["custom_headers"]
            has_explicit_hdr = True
        else:
            raw_hdr = None
            has_explicit_hdr = False
        if has_explicit_hdr:
            if not isinstance(raw_hdr, dict):
                raise ValueError("自定义请求头必须是键值对对象")
            sanitized_hdr = _sanitize_custom_headers_setting(raw_hdr, strict=True)
            if _callable_accepts_kwarg(test_cloud_connection, "custom_headers"):
                extra_kw["custom_headers"] = sanitized_hdr
        elif (
            _callable_accepts_kwarg(test_cloud_connection, "custom_headers")
            and _same_cloud_credential_scope(saved_base, req_base)
            and isinstance(internal.get("cloud_custom_headers"), dict)
            and internal["cloud_custom_headers"]
        ):
            extra_kw["custom_headers"] = dict(internal["cloud_custom_headers"])
        scrub_secrets = list(dict.fromkeys([*([req_key] if req_key else []), *query_secrets])) or None
        try:
            res_cloud = test_cloud_connection(
                req_base,
                req_key,
                req_model,
                protocol=req_proto,
                auth_mode=req_auth,
                key_pool_mode=req_pool,
                exact_url=req_exact,
                allow_private_lan=req_allow_lan,
                **extra_kw,
            )
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, extra_secrets=scrub_secrets)
            return
        except Exception:
            _log.exception("test_cloud_connection failed")
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "测试云端生图接口时遇到意外错误，请检查地址与网络后重试；如持续出现可导出诊断包查看详情。"},
                extra_secrets=scrub_secrets,
            )
            return
        self._send_json(HTTPStatus.OK, res_cloud, extra_secrets=scrub_secrets)

    def _post_setup_list_models(self, path: str, body: dict[str, Any]) -> None:
        list_fn = getattr(_setup_manager, "list_cloud_models", None)
        if not callable(list_fn):
            self._send_json(HTTPStatus.NOT_IMPLEMENTED, {"error": "当前版本暂未启用模型列表同步接口"})
            return
        for skey in (
            "mode",
            "api_base",
            "api_key",
            "cloud_api_base",
            "cloud_api_key",
            "cloud_protocol",
            "cloud_auth_mode",
            "cloud_key_pool_mode",
            "video_api_base",
            "video_api_key",
            "video_auth_mode",
            "video_key_pool_mode",
            "protocol",
            "auth_mode",
            "key_pool_mode",
        ):
            if skey in body and body[skey] is not None and not isinstance(body[skey], str):
                raise ValueError("参数格式错误：接口配置项必须是字符串")
        for bkey in ("exact_url", "cloud_exact_url", "video_exact_url", "allow_private_cloud_relay"):
            if bkey in body and body[bkey] is not None and not isinstance(body[bkey], bool):
                raise ValueError(f"参数格式错误：{bkey} 必须是布尔开关")
        req_mode = (str(body.get("mode") or "image").strip().lower() or "image")
        if req_mode not in ("image", "video"):
            raise ValueError("mode 仅支持 image 或 video")

        internal = self.server.storage.get_internal_settings()
        is_video = req_mode == "video"
        saved_base = str(internal.get("video_api_base" if is_video else "cloud_api_base") or "").strip().rstrip("/")
        raw_base = body.get("api_base") if "api_base" in body else body.get("video_api_base" if is_video else "cloud_api_base")
        req_base = raw_base.strip().rstrip("/") if isinstance(raw_base, str) else saved_base
        req_proto = (
            str(body.get("protocol") or body.get("cloud_protocol") or ("" if is_video else internal.get("cloud_protocol")) or "auto").strip()
            if not is_video
            else "auto"
        )
        req_auth = str(
            body.get("auth_mode")
            or body.get("video_auth_mode" if is_video else "cloud_auth_mode")
            or internal.get("video_auth_mode" if is_video else "cloud_auth_mode")
            or "auto"
        ).strip()
        req_pool = str(
            body.get("key_pool_mode")
            or body.get("video_key_pool_mode" if is_video else "cloud_key_pool_mode")
            or internal.get("video_key_pool_mode" if is_video else "cloud_key_pool_mode")
            or "client_rotate"
        ).strip()
        exact_key = "video_exact_url" if is_video else "cloud_exact_url"
        if isinstance(body.get("exact_url"), bool):
            req_exact = body["exact_url"]
        elif isinstance(body.get(exact_key), bool):
            req_exact = body[exact_key]
        else:
            req_exact = bool(internal.get(exact_key))
        req_allow_lan = (
            bool(body["allow_private_cloud_relay"])
            if isinstance(body.get("allow_private_cloud_relay"), bool)
            else bool(internal.get("allow_private_cloud_relay"))
        )
        from app.cloud_import import sanitize_api_key
        from app.storage import VALID_AUTH_MODES, VALID_CLOUD_PROTOCOLS, VALID_KEY_POOL_MODES

        if not req_base:
            raise ValueError("请先填写云端接口地址（Base URL）")
        if req_base.endswith("#") and req_base != "#":
            req_exact = True
            req_base = req_base[:-1].rstrip("/")
        req_base = _restore_masked_url_query_secrets(req_base, saved_base)
        if not is_video and req_proto not in VALID_CLOUD_PROTOCOLS:
            raise ValueError(f"不支持的云端生图协议：{req_proto}")
        if req_auth not in VALID_AUTH_MODES:
            raise ValueError(f"不支持的鉴权方式：{req_auth}")
        if req_pool not in VALID_KEY_POOL_MODES:
            raise ValueError(f"不支持的多密钥模式：{req_pool}")

        raw_key = body.get("api_key") if "api_key" in body else body.get("video_api_key" if is_video else "cloud_api_key")
        req_key = raw_key.strip() if isinstance(raw_key, str) else ""
        if req_key and not _is_masked_secret_placeholder(req_key):
            san_pre = sanitize_api_key(req_key)
            if not san_pre["valid"]:
                raise ValueError("API Key 包含非法或非英文字符，请核对后重试")
            req_key = san_pre["key"]
        query_secrets, _ = extract_url_query_secrets(req_base)
        key_opt = (
            is_video_key_optional(req_auth, req_base)
            if is_video
            else is_cloud_key_optional(req_base, "", req_proto, req_auth)
        )
        if not req_key or _is_masked_secret_placeholder(req_key):
            if key_opt and not _same_cloud_credential_scope(saved_base, req_base):
                req_key = ""
            elif _same_cloud_credential_scope(saved_base, req_base):
                req_key = str(internal.get("video_api_key" if is_video else "cloud_api_key") or "").strip()
            elif key_opt:
                req_key = ""
            else:
                raise ValueError("接口地址已变更，请先输入新地址对应的 API Key 再拉取模型列表")
        if req_key:
            san = sanitize_api_key(req_key)
            if not san["valid"]:
                raise ValueError("API Key 包含非法或非英文字符，请核对后重试")
            req_key = san["key"]
            if len(req_key) > 4096:
                raise ValueError("API Key 长度超出安全上限（4096 字符）")
        call_kw: dict[str, Any] = {
            "protocol": req_proto,
            "auth_mode": req_auth,
            "key_pool_mode": req_pool,
            "exact_url": req_exact,
            "allow_private_lan": req_allow_lan,
        }
        hdr_key = "video_custom_headers" if is_video else "cloud_custom_headers"
        if hdr_key in body and body[hdr_key] is not None:
            raw_hdr = body[hdr_key]
            has_explicit_hdr = True
        elif "custom_headers" in body and body["custom_headers"] is not None:
            raw_hdr = body["custom_headers"]
            has_explicit_hdr = True
        else:
            raw_hdr = None
            has_explicit_hdr = False
        if has_explicit_hdr:
            if not isinstance(raw_hdr, dict):
                raise ValueError("自定义请求头必须是键值对对象")
            sanitized_hdr = _sanitize_custom_headers_setting(raw_hdr, strict=True)
            if _callable_accepts_kwarg(list_fn, "custom_headers"):
                call_kw["custom_headers"] = sanitized_hdr
        elif (
            _callable_accepts_kwarg(list_fn, "custom_headers")
            and _same_cloud_credential_scope(saved_base, req_base)
            and isinstance(internal.get(hdr_key), dict)
            and internal[hdr_key]
        ):
            call_kw["custom_headers"] = dict(internal[hdr_key])
        scrub_secrets = list(dict.fromkeys([*([req_key] if req_key else []), *query_secrets])) or None
        try:
            res_models = list_fn(req_base, req_key, **call_kw)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, extra_secrets=scrub_secrets)
            return
        except Exception:
            _log.exception("list_cloud_models failed")
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "拉取模型列表时遇到意外错误，请检查地址与网络后重试；如持续出现可导出诊断包查看详情。"},
                extra_secrets=scrub_secrets,
            )
            return
        self._send_json(HTTPStatus.OK, res_models, extra_secrets=scrub_secrets)

    def _post_setup_preview_endpoint(self, path: str, body: dict[str, Any]) -> None:
        for skey in (
            "mode",
            "base_url",
            "cloud_api_base",
            "video_api_base",
            "endpoint_suffix",
            "protocol",
            "cloud_protocol",
            "provider",
            "video_provider",
            "dialect",
            "video_dialect",
            "auth_mode",
            "video_auth_mode",
            "model",
            "task_mode",
        ):
            if skey in body and body[skey] is not None and not isinstance(body[skey], str):
                raise ValueError(f"参数格式错误：{skey} 必须是字符串")
        for bkey in ("exact_url", "cloud_exact_url", "video_exact_url", "has_refs"):
            if bkey in body and body[bkey] is not None and not isinstance(body[bkey], bool):
                raise ValueError(f"参数格式错误：{bkey} 必须是布尔开关")
        req_mode = (str(body.get("mode") or "image").strip().lower() or "image")
        if req_mode not in ("image", "video"):
            raise ValueError("mode 仅支持 image 或 video")
        base_url = str(
            body.get("base_url")
            or body.get("video_api_base" if req_mode == "video" else "cloud_api_base")
            or ""
        ).strip()
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in base_url):
            raise ValueError("接口地址包含非法控制字符")
        has_sharp = base_url.endswith("#") and base_url != "#"
        probe_base = base_url[:-1] if has_sharp else base_url
        if req_mode == "video":
            exact_url = bool(body["exact_url"]) if isinstance(body.get("exact_url"), bool) else bool(body.get("video_exact_url"))
            provider = str(body.get("provider") or body.get("video_provider") or "").strip()
            dialect = str(body.get("dialect") or body.get("video_dialect") or "auto").strip()
            auth_mode = str(body.get("auth_mode") or body.get("video_auth_mode") or "").strip()
            protocol = dialect
        else:
            exact_url = bool(body["exact_url"]) if isinstance(body.get("exact_url"), bool) else bool(body.get("cloud_exact_url"))
            provider = ""
            dialect = ""
            auth_mode = str(body.get("auth_mode") or "").strip()
            protocol = str(body.get("protocol") or body.get("cloud_protocol") or "auto").strip()
        if has_sharp:
            exact_url = True
        model = str(body.get("model") or "").strip()
        has_refs = bool(body["has_refs"]) if isinstance(body.get("has_refs"), bool) else True
        if req_mode == "image" and (not protocol or protocol.lower() == "auto"):
            try:
                from app.cloud_http import resolve_cloud_image_protocol as _resolve_img_proto

                protocol = _resolve_img_proto(probe_base, model, "auto")
            except Exception:
                protocol = "auto"
        elif req_mode == "video" and (not dialect or dialect.lower() == "auto") and provider.lower() in ("", "openai_video"):
            protocol = OpenAIVideoAdapter._effective_dialect(
                SimpleNamespace(
                    dialect="auto",
                    default_model=model,
                    api_base=probe_base,
                    auth_mode=auth_mode.lower(),
                ),
                model,
            )
        task_mode = str(body.get("task_mode") or "i2v").strip().lower() or "i2v"
        suffix = _resolve_endpoint_preview_suffix(
            req_mode,
            protocol=protocol,
            provider=provider,
            dialect=dialect,
            model=model,
            task_mode=task_mode,
            endpoint_suffix=str(body.get("endpoint_suffix") or ""),
            base_url=probe_base,
            auth_mode=auth_mode,
            has_refs=has_refs,
            video_catalog=self.server.presets.video_models,
        )
        preview_url = preview_endpoint_url(
            base_url,
            suffix,
            exact_url=exact_url,
            protocol=protocol,
            model=model,
            mode=req_mode,
        )
        self._send_json(
            HTTPStatus.OK,
            {
                "url": preview_url,
                "mode": req_mode,
                "protocol": protocol,
                "endpointSuffix": suffix,
                "exactUrl": exact_url,
            },
        )

    def _post_setup_test_video(self, path: str, body: dict[str, Any]) -> None:
        for skey in (
            "video_provider",
            "video_api_base",
            "video_model",
            "video_api_key",
            "video_dialect",
            "video_auth_mode",
            "video_key_pool_mode",
        ):
            if skey in body and body[skey] is not None and not isinstance(body[skey], str):
                raise ValueError("参数格式错误：视频接口配置项必须是字符串")
        for bkey in ("video_exact_url", "allow_private_cloud_relay", "check_all_keys"):
            if bkey in body and body[bkey] is not None and not isinstance(body[bkey], bool):
                raise ValueError(f"参数格式错误：{bkey} 必须是布尔开关")
        internal = self.server.storage.get_internal_settings()
        saved_base = str(internal.get("video_api_base") or "").strip().rstrip("/")
        raw_provider = body.get("video_provider")
        req_provider = (
            raw_provider.strip()
            if isinstance(raw_provider, str) and raw_provider.strip()
            else str(internal.get("video_provider") or "dashscope_wan")
        )
        raw_base = body.get("video_api_base")
        req_base = raw_base.strip().rstrip("/") if isinstance(raw_base, str) else saved_base
        raw_model = body.get("video_model")
        req_model = (
            raw_model.strip()
            if isinstance(raw_model, str) and raw_model.strip()
            else str(internal.get("video_model") or "")
        )
        req_dialect = (
            str(body.get("video_dialect")).strip()
            if isinstance(body.get("video_dialect"), str) and body.get("video_dialect").strip()
            else str(internal.get("video_dialect") or "auto")
        )
        req_auth = (
            str(body.get("video_auth_mode")).strip()
            if isinstance(body.get("video_auth_mode"), str) and body.get("video_auth_mode").strip()
            else str(internal.get("video_auth_mode") or "auto")
        )
        req_pool = (
            str(body.get("video_key_pool_mode")).strip()
            if isinstance(body.get("video_key_pool_mode"), str) and body.get("video_key_pool_mode").strip()
            else str(internal.get("video_key_pool_mode") or "client_rotate")
        )
        req_exact = bool(body["video_exact_url"]) if isinstance(body.get("video_exact_url"), bool) else bool(internal.get("video_exact_url"))
        req_allow_lan = (
            bool(body["allow_private_cloud_relay"])
            if isinstance(body.get("allow_private_cloud_relay"), bool)
            else bool(internal.get("allow_private_cloud_relay"))
        )
        from app.cloud_import import sanitize_api_key
        from app.storage import VALID_AUTH_MODES, VALID_KEY_POOL_MODES

        valid_vprovs = {
            str(p.get("id") or "") for p in (self.server.presets.video_models.get("providers") or []) if p.get("id")
        }
        if not req_base:
            raise ValueError("请先填写视频接口地址（Base URL）")
        if req_base.endswith("#") and req_base != "#":
            req_exact = True
            req_base = req_base[:-1].rstrip("/")
        req_base = _restore_masked_url_query_secrets(req_base, saved_base)
        if valid_vprovs and req_provider not in valid_vprovs:
            raise ValueError(f"不支持的视频平台：{req_provider}")
        if req_dialect not in VALID_VIDEO_DIALECTS:
            raise ValueError(f"不支持的视频中转方言：{req_dialect}")
        if req_auth not in VALID_AUTH_MODES:
            raise ValueError(f"不支持的视频鉴权方式：{req_auth}")
        if req_pool not in VALID_KEY_POOL_MODES:
            raise ValueError(f"不支持的多密钥模式：{req_pool}")

        raw_key = body.get("video_api_key")
        req_key = raw_key.strip() if isinstance(raw_key, str) else ""
        if req_key and not _is_masked_secret_placeholder(req_key):
            san_v_pre = sanitize_api_key(req_key)
            if not san_v_pre["valid"]:
                raise ValueError("视频 API Key 包含非法或非英文字符，请核对是否误粘贴了中文或特殊符号")
            req_key = san_v_pre["key"]
        query_secrets, _ = extract_url_query_secrets(req_base)
        v_key_opt = is_video_key_optional(req_auth, req_base)
        if not req_key or _is_masked_secret_placeholder(req_key):
            if v_key_opt and not _same_cloud_credential_scope(saved_base, req_base):
                req_key = ""
            elif _same_cloud_credential_scope(saved_base, req_base):
                req_key = str(internal.get("video_api_key") or "").strip()
            elif v_key_opt:
                req_key = ""
            else:
                raise ValueError("视频接口地址已变更，请先输入新地址对应的 API Key 再测试连通")
        if req_key:
            san_v = sanitize_api_key(req_key)
            if not san_v["valid"]:
                raise ValueError("视频 API Key 包含非法或非英文字符，请核对是否误粘贴了中文或特殊符号")
            req_key = san_v["key"]
            if len(req_key) > 4096:
                raise ValueError("视频 API Key 长度超出安全上限（4096 字符）")
        v_headers: dict[str, str] = {}
        raw_vhdr = (
            body["video_custom_headers"]
            if body.get("video_custom_headers") is not None
            else body.get("custom_headers")
        )
        if raw_vhdr is not None:
            if not isinstance(raw_vhdr, dict):
                raise ValueError("自定义请求头必须是键值对对象")
            v_headers = _sanitize_custom_headers_setting(raw_vhdr, strict=True)
        elif (
            _same_cloud_credential_scope(saved_base, req_base)
            and isinstance(internal.get("video_custom_headers"), dict)
            and internal["video_custom_headers"]
        ):
            v_headers = dict(internal["video_custom_headers"])
        scrub_secrets = list(dict.fromkeys([*([req_key] if req_key else []), *query_secrets])) or None
        try:
            v_cfg: dict[str, Any] = {
                "video_provider": req_provider,
                "video_api_base": req_base,
                "video_api_key": req_key,
                "video_model": req_model,
                "video_dialect": req_dialect,
                "video_auth_mode": req_auth,
                "video_key_pool_mode": req_pool,
                "video_exact_url": req_exact,
                "allow_private_cloud_relay": req_allow_lan,
            }
            if v_headers:
                v_cfg["video_custom_headers"] = v_headers
            v_test_kw: dict[str, Any] = {"catalog": self.server.presets.video_models}
            if _callable_accepts_kwarg(test_video_connection, "check_all_keys"):
                v_test_kw["check_all_keys"] = bool(body.get("check_all_keys"))
            res_video = test_video_connection(v_cfg, **v_test_kw)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, extra_secrets=scrub_secrets)
            return
        except Exception:
            _log.exception("test_video_connection failed")
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "测试云端视频接口时遇到意外错误，请检查地址与网络后重试；如持续出现可导出诊断包查看详情。"},
                extra_secrets=scrub_secrets,
            )
            return
        self._send_json(HTTPStatus.OK, res_video, extra_secrets=scrub_secrets)

    def _validate_installer_target_dir(self, raw_val: Any, field_name: str) -> str:
        """Enforce string type, dangerous-dir blocklist & non-works_dir boundary on installer dirs (W-07)."""
        if raw_val is None:
            return ""
        if not isinstance(raw_val, str):
            raise ValueError(f"参数格式错误：{field_name} 必须是字符串")
        clean = normalize_qil_path_input(raw_val)
        if not clean:
            return ""
        dir_err = describe_models_dir_error(clean)
        if dir_err:
            raise ValueError(dir_err)
        p = Path(clean)
        danger = check_dangerous_target_dir(
            p,
            repo_root=self.server.repo_root,
            app_dir=get_app_dir(self.server.repo_root),
        )
        if danger:
            raise ValueError(danger)
        try:
            resolved_p = _setup_manager._strip_extended_local_prefix(p.resolve())
            works_res = _setup_manager._strip_extended_local_prefix(self.server.storage.data_dir.resolve())
            if _same_path_key(resolved_p, works_res) or resolved_p.is_relative_to(works_res):
                raise ValueError("安全限制：不能将引擎、模型或 FFmpeg 安装到作品库目录内，请选择独立目录")
        except ValueError:
            raise
        except OSError:
            pass
        return clean

    def _post_setup_install_ffmpeg(self, path: str, body: dict[str, Any]) -> None:
        install_dir = self._validate_installer_target_dir(body.get("installDir"), "installDir") or None
        try:
            ff_kw: dict[str, Any] = {
                "install_dir": install_dir,
                "data_dir": self.server.storage.data_dir,
            }
            if _callable_accepts_kwarg(self.server.setup_runner.start_ffmpeg, "state_dir"):
                ff_kw["state_dir"] = self.server.storage.state_dir
            if _callable_accepts_kwarg(self.server.setup_runner.start_ffmpeg, "repo_root"):
                ff_kw["repo_root"] = self.server.repo_root
            st = self.server.setup_runner.start_ffmpeg(**ff_kw)
        except RuntimeError as exc:
            raw_msg = str(exc or "").strip()
            if "正在关闭" in raw_msg:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": raw_msg})
                return
            if raw_msg and _CJK_RE.search(raw_msg) and not _RAW_HTML_OR_TB_RE.search(raw_msg):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": scrub_home_dir(redact_text(raw_msg))[:400]})
                return
            raise
        self._send_json(HTTPStatus.ACCEPTED, st)

    def _post_setup_install_local(self, path: str, body: dict[str, Any]) -> None:
        eff_settings = self.server.storage.get_internal_settings()
        if "local_qil_path" in body and isinstance(body.get("local_qil_path"), str):
            probe_qil = normalize_qil_path_input(body["local_qil_path"])
            if probe_qil:
                err_msg = describe_qil_path_error(probe_qil)
                if err_msg:
                    raise ValueError(err_msg)
                eff_settings["local_qil_path"] = probe_qil
        if "local_sdcpp_path" in body and isinstance(body.get("local_sdcpp_path"), str):
            probe_sd = normalize_sdcpp_path_input(body["local_sdcpp_path"])
            if probe_sd:
                err_msg = describe_sdcpp_path_error(probe_sd)
                if err_msg:
                    raise ValueError(err_msg)
                eff_settings["local_sdcpp_path"] = probe_sd
        if "local_sdcpp_models_dir" in body and isinstance(body.get("local_sdcpp_models_dir"), str):
            probe_md = normalize_qil_path_input(body["local_sdcpp_models_dir"])
            if probe_md:
                err_msg = describe_models_dir_error(probe_md)
                if err_msg:
                    raise ValueError(err_msg)
                eff_settings["local_sdcpp_models_dir"] = probe_md

        # Strictly validate explicit target dir params before inspecting/installing (W-07)
        raw_install_dir = self._validate_installer_target_dir(body.get("installDir"), "installDir")
        explicit_models_dir = self._validate_installer_target_dir(body.get("modelsDir"), "modelsDir")
        explicit_runtime_dir = self._validate_installer_target_dir(body.get("runtimeDir"), "runtimeDir")

        env_snap = inspect_environment(
            self.server.repo_root,
            eff_settings,
            data_dir=self.server.storage.data_dir,
            state_dir=self.server.storage.state_dir,
        )
        req_engine = str(body.get("engine") or "auto").strip()
        if req_engine not in VALID_LOCAL_BACKEND_MODES:
            raise ValueError("无效的安装引擎类型")
        target_engine = (
            str(env_snap.get("preferred_install_engine") or "none")
            if req_engine == "auto"
            else req_engine
        )
        source = str(body.get("source") or "mirror").strip()
        speed = str(body.get("speed") or "turbo").strip()

        if target_engine == "sdcpp":
            install_base = (
                raw_install_dir
                or str(env_snap.get("recommended_install_dir") or "").strip()
            )
            existing_sd_str = str(env_snap.get("sdcpp_path") or "").strip()
            existing_sd = Path(existing_sd_str) if existing_sd_str and Path(existing_sd_str).is_file() else None
            sd_models_snap = env_snap.get("sdcpp_models") or {}
            models_dir_arg = (
                explicit_models_dir
                or str(sd_models_snap.get("models_dir") or "").strip()
                or None
            )
            try:
                st = self.server.setup_runner.start_sdcpp(
                    install_dir=install_base,
                    models_dir=models_dir_arg,
                    source=source,
                    speed=speed,
                    existing_sdcpp=existing_sd,
                    existing_models=sd_models_snap,
                )
            except RuntimeError as exc:
                raw_msg = str(exc or "").strip()
                if "正在关闭" in raw_msg:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": raw_msg})
                    return
                if raw_msg and _CJK_RE.search(raw_msg) and not _RAW_HTML_OR_TB_RE.search(raw_msg):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": scrub_home_dir(redact_text(raw_msg))[:400]})
                    return
                raise
            self._send_json(HTTPStatus.ACCEPTED, st)
            return

        qil = find_qil_executable(eff_settings.get("local_qil_path"))
        if not qil:
            raise ValueError("尚未定位到本机 qil.exe，请先安装或指定 qil.exe 路径，或切换为低显存兼容引擎安装")
        # Accept either unified installDir (puts BOTH runtime & models on non-C drive!) or explicit modelsDir/runtimeDir
        if raw_install_dir:
            base_p = Path(raw_install_dir)
            models_dir = str(base_p / "models")
            # Reuse existing runtime dir if ComfyUI/deps already exist there; otherwise keep runtime off C: drive too!
            existing_rt = str((env_snap.get("qil_doctor") or {}).get("runtime_dir") or "").strip()
            has_existing_rt = False
            if existing_rt:
                try:
                    has_existing_rt = (Path(existing_rt) / "ComfyUI" / "main.py").is_file()
                except OSError:
                    has_existing_rt = False
            runtime_dir = existing_rt if has_existing_rt else str(base_p / "runtime")
        else:
            models_dir = explicit_models_dir or str(env_snap.get("recommended_models_dir") or "").strip()
            runtime_dir = explicit_runtime_dir or str(env_snap.get("recommended_runtime_dir") or "").strip()
        try:
            st = self.server.setup_runner.start(
                qil,
                models_dir=models_dir,
                runtime_dir=runtime_dir or None,
                source=source,
                speed=speed,
            )
        except RuntimeError as exc:
            raw_msg = str(exc or "").strip()
            if "正在关闭" in raw_msg:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": raw_msg})
                return
            if raw_msg and _CJK_RE.search(raw_msg) and not _RAW_HTML_OR_TB_RE.search(raw_msg):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": scrub_home_dir(redact_text(raw_msg))[:400]})
                return
            raise
        self._send_json(HTTPStatus.ACCEPTED, st)

    def _post_setup_install_cancel(self, path: str, body: dict[str, Any]) -> None:
        ok = self.server.setup_runner.cancel()
        self._send_json(HTTPStatus.OK, {"cancelled": ok, "status": self.server.setup_runner.get_status()})

    def _post_storage_preflight(self, path: str, body: dict[str, Any]) -> None:
        raw_target = body.get("targetDir")
        if not isinstance(raw_target, str):
            raise ValueError("targetDir 必须是字符串")
        raw_mode = body.get("mode", "migrate")
        if raw_mode is not None and not isinstance(raw_mode, str):
            raise ValueError("mode 必须是字符串")
        create_subdir = bool(_parse_optional_bool(body.get("createSubdir"), "createSubdir", False))
        res = self.server.preflight_storage_target(
            raw_target,
            mode=str(raw_mode or "migrate"),
            create_subdir=create_subdir,
        )
        self._send_json(HTTPStatus.OK, res)

    def _post_storage_switch(self, path: str, body: dict[str, Any]) -> None:
        raw_target = body.get("targetDir")
        if not isinstance(raw_target, str):
            raise ValueError("targetDir 必须是字符串")
        raw_mode = body.get("mode", "migrate")
        if raw_mode is not None and not isinstance(raw_mode, str):
            raise ValueError("mode 必须是字符串")
        create_subdir = bool(_parse_optional_bool(body.get("createSubdir"), "createSubdir", False))
        status_code, payload = self.server.storage_switcher.start_switch(
            raw_target,
            mode=str(raw_mode or "migrate"),
            create_subdir=create_subdir,
        )
        self._send_json(status_code, payload)

    def _post_storage_switch_cancel(self, path: str, body: dict[str, Any]) -> None:
        cancelled, st = self.server.storage_switcher.cancel()
        self._send_json(HTTPStatus.OK, {"cancelled": cancelled, "status": st})

    def _post_storage_cleanup(self, path: str, body: dict[str, Any]) -> None:
        raw_target = body.get("target")
        if not isinstance(raw_target, str):
            raise ValueError("target 必须是字符串（tmp 或 trash）")
        target = raw_target.strip().lower()
        if target == "tmp":
            if self.server.get_active_tasks_summary().get("hasActive") or self.server.storage_switcher.is_running():
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {"error": "当前有正在进行的生成、转码或导出任务，请等待完成后再清理临时缓存。"},
                )
                return
            res = self.server.storage.cleanup_tmp()
        elif target == "trash":
            res = self.server.storage.empty_trash()
        else:
            raise ValueError("不支持的清理对象（仅支持 tmp 或 trash）")
        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "target": target,
                "removedCount": int(res.get("removedCount") or 0),
                "freedBytes": int(res.get("freedBytes") or 0),
                "usage": self.server.storage.get_storage_usage(),
            },
        )

    def _post_system_open_folder(self, path: str, body: dict[str, Any]) -> None:
        raw_target = body.get("target")
        if not isinstance(raw_target, str) or raw_target.strip().lower() not in _MANAGED_FOLDER_TARGETS:
            raise ValueError("不支持的目录类型（仅支持 works、models、logs、export）")
        target = raw_target.strip().lower()
        ok, info = self.server.open_managed_folder(target)
        if not ok:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "target": target, "error": info})
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "target": target, "path": info})

    def do_POST(self) -> None:  # noqa: N802
        if not self._verify_local_origin():
            return
        parsed = self._parse_request_target()
        if parsed is None:
            return
        path = parsed.path

        try:
            if path == "/api/uploads/style-ref":
                self._post_upload_style_ref(path)
                return

            body = self._read_json_body()

            exact_handler = self._POST_EXACT_ROUTES.get(path)
            if exact_handler is not None:
                getattr(self, exact_handler)(path, body)
                return

            for matcher, handler_name in self._POST_PATTERN_ROUTES:
                if matcher(path):
                    getattr(self, handler_name)(path, body)
                    return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"未知接口：{path}"})
        except ValueError as exc:
            if getattr(self, "_headers_sent", False):
                self.close_connection = True
            else:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": scrub_home_dir(str(exc))})
        except OSError as exc:
            _log.warning("Storage OSError on POST %s: %s", path, exc)
            self._send_storage_os_error(exc, "保存数据")
        except Exception:
            _log.exception("Unhandled POST error on %s", path)
            if getattr(self, "_headers_sent", False):
                self.close_connection = True
            else:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": _friendly_server_error("提交操作")})

    def do_PUT(self) -> None:  # noqa: N802
        if not self._verify_local_origin():
            return
        parsed = self._parse_request_target()
        if parsed is None:
            return
        try:
            if parsed.path == "/api/settings":
                body = self._read_json_body()
                updated = self.server.storage.update_settings(body)
                invalidate_environment_cache(self.server.repo_root, self.server.storage.data_dir)
                self._send_json(HTTPStatus.OK, updated)
                return
            if parsed.path == "/api/storage/preferences":
                body = self._read_json_body()
                self.server.storage.update_storage_preferences(body)
                self._send_json(HTTPStatus.OK, self.server.get_storage_info())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "未知接口"})
        except ValueError as exc:
            if getattr(self, "_headers_sent", False):
                self.close_connection = True
            else:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": scrub_home_dir(str(exc))})
        except OSError as exc:
            _log.warning("Storage OSError on PUT %s: %s", parsed.path, exc)
            self._send_storage_os_error(exc, "保存设置")
        except Exception:
            _log.exception("Unhandled PUT error on %s", parsed.path)
            if getattr(self, "_headers_sent", False):
                self.close_connection = True
            else:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": _friendly_server_error("保存设置")})

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._verify_local_origin():
            return
        parsed = self._parse_request_target()
        if parsed is None:
            return
        path = parsed.path
        is_hard = _parse_hard_delete_flag(parsed.query)
        try:
            if path.startswith("/api/video/recovery-jobs/"):
                job_id = self._decode_segment(path[len("/api/video/recovery-jobs/"):])
                if not job_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的恢复任务编号"})
                    return
                ok = self.server.video_jobs.discard_recovery_job(job_id)
                if not ok:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该待恢复视频任务"})
                    return
                self._send_json(HTTPStatus.OK, {"deleted": True, "jobId": job_id})
                return

            if path.startswith("/api/trash/"):
                item_id = self._decode_segment(path[len("/api/trash/"):])
                if not item_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的回收站条目编号"})
                    return
                purge_fn = getattr(self.server.storage, "purge_trash_item", None)
                if not callable(purge_fn):
                    self._send_json(HTTPStatus.NOT_IMPLEMENTED, {"error": "当前版本暂未启用回收站永久删除功能"})
                    return
                res = purge_fn(item_id)
                if res is None or res is False or (isinstance(res, dict) and res.get("deleted") is False):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该回收站条目"})
                    return
                self._send_json(HTTPStatus.OK, {"deleted": True, "itemId": item_id})
                return

            if path.startswith("/api/works/"):
                work_id = self._decode_segment(path[len("/api/works/"):])
                if not work_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的作品编号"})
                    return
                self.server.cancel_media_ops_for_works([work_id])
                self.server.jobs.cancel_jobs_for_works([work_id])
                vid_cancel_fn = self.server.video_jobs.cancel_jobs_for_works
                if _callable_accepts_kwarg(vid_cancel_fn, "hard_delete"):
                    vid_cancel_fn([work_id], hard_delete=is_hard)
                else:
                    vid_cancel_fn([work_id])
                protected_run_ids = {
                    str(j.get("runId"))
                    for j in (*self.server.jobs.list_active_jobs(), *self.server.video_jobs.list_active_jobs())
                    if j.get("runId")
                }
                del_fn = self.server.storage.delete_works
                del_kw: dict[str, Any] = {}
                if _callable_accepts_kwarg(del_fn, "hard"):
                    del_kw["hard"] = is_hard
                if _callable_accepts_kwarg(del_fn, "protected_run_ids"):
                    del_kw["protected_run_ids"] = protected_run_ids
                count, removed_runs = del_fn([work_id], **del_kw)
                for rid in removed_runs:
                    self.server.jobs.cancel_jobs_for_run(rid)
                    self.server.video_jobs.cancel_jobs_for_run(rid)
                self._send_json(HTTPStatus.OK, {"deleted": count, "sessions": self.server.storage.list_sessions()})
                return

            if path.startswith("/api/sessions/") and "/runs/" in path:
                rest = path[len("/api/sessions/"):]
                raw_sid, raw_rid = rest.split("/runs/", 1)
                sid = self._decode_segment(raw_sid)
                rid = self._decode_segment(raw_rid)
                if not sid or not rid:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的会话或版本编号"})
                    return
                with self.server._run_delete_lock:
                    sess_before = self.server.storage.get_session(sid)
                    runs_before = (sess_before.get("runs") or []) if sess_before else []
                    run_before = next((r for r in runs_before if r.get("id") == rid), None)
                    existed_before = run_before is not None
                    run_work_ids = [
                        str(it["id"])
                        for it in ((run_before or {}).get("items") or [])
                        if isinstance(it, dict) and it.get("id")
                    ]
                    if existed_before and len(runs_before) <= 1 and run_work_ids:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "当前只剩 1 个版本，无法删除"})
                        return
                    if existed_before:
                        if run_work_ids:
                            self.server.cancel_media_ops_for_works(run_work_ids)
                        self.server.jobs.cancel_jobs_for_run(rid)
                        self.server.video_jobs.cancel_jobs_for_run(rid)
                    del_run_fn = self.server.storage.delete_run
                    if _callable_accepts_kwarg(del_run_fn, "hard"):
                        outcome = del_run_fn(sid, rid, hard=is_hard)
                    else:
                        outcome = del_run_fn(sid, rid)
                if outcome == "not_found":
                    if existed_before:
                        self._send_json(HTTPStatus.OK, {"deleted": True, "sessions": self.server.storage.list_sessions()})
                        return
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到对应的会话或版本"})
                    return
                if outcome == "last_run":
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "当前只剩 1 个版本，无法删除"})
                    return
                self._send_json(HTTPStatus.OK, {"deleted": True, "sessions": self.server.storage.list_sessions()})
                return

            if path.startswith("/api/custom-characters/"):
                cid = self._decode_segment(path[len("/api/custom-characters/"):])
                if not cid:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的角色编号"})
                    return
                # Keep refcounted _deleting_chars guard while draining via wait_for_jobs_for_char (lock-free, preserves patch contract)
                with self.server.jobs._lock:
                    self.server.jobs._deleting_chars[cid] = self.server.jobs._deleting_chars.get(cid, 0) + 1
                with self.server.video_jobs._lock:
                    self.server.video_jobs._deleting_chars[cid] = self.server.video_jobs._deleting_chars.get(cid, 0) + 1
                try:
                    drained_img = self.server.jobs.wait_for_jobs_for_char(cid, timeout=3.0)
                    drained_vid = self.server.video_jobs.wait_for_jobs_for_char(cid, timeout=3.0)
                    if not (drained_img and drained_vid):
                        self._send_json(
                            HTTPStatus.CONFLICT,
                            {"error": "该角色仍有生图或视频任务正在收尾退出，请稍后再试删除"},
                        )
                        return
                    if self.server.video_jobs.has_pending_recovery_for_char(cid):
                        self._send_json(
                            HTTPStatus.CONFLICT,
                            {"error": "有待恢复的云端视频任务正在引用该角色素材，请先完成或放弃恢复任务后再删除"},
                        )
                        return
                    with self.server.jobs._submit_lock, self.server.video_jobs._submit_lock:
                        ok = self.server.storage.delete_custom_character(cid)
                finally:
                    self.server.jobs.end_delete_char(cid)
                    self.server.video_jobs.end_delete_char(cid)
                if not ok:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该自创角色"})
                    return
                self._send_json(HTTPStatus.OK, {"deleted": True, "customCharacters": self.server.storage.list_custom_characters()})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "未知接口"})
        except ValueError as exc:
            if getattr(self, "_headers_sent", False):
                self.close_connection = True
            else:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": scrub_home_dir(str(exc))})
        except OSError as exc:
            _log.warning("Storage OSError on DELETE %s: %s", path, exc)
            self._send_storage_os_error(exc, "删除数据")
        except Exception:
            _log.exception("Unhandled DELETE error on %s", path)
            if getattr(self, "_headers_sent", False):
                self.close_connection = True
            else:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": _friendly_server_error("删除操作")})


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    repo_root: Path | None = None,
    data_dir: Path | None = None,
    *,
    state_dir: Path | None = None,
    managed_by_env: bool | None = None,
    works_dir_source: str | None = None,
) -> NaiwaServer:
    root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
    return NaiwaServer(
        (host, port),
        repo_root=root,
        data_dir=data_dir,
        state_dir=state_dir,
        managed_by_env=managed_by_env,
        works_dir_source=works_dir_source,
    )
