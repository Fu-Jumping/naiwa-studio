"""Naiwa Studio V2 HTTP Server & Streaming Multi-Image Job Manager."""

from __future__ import annotations

import base64
import binascii
import concurrent.futures
import copy
import io
import json
import logging
import math
import mimetypes
import os
import platform
import queue
import socket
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
from app.cloud_import import parse_cloud_import_text
from app.logging_setup import redact_text, register_secret, scrub_home_dir, setup_logging, shutdown_logging
from app.presets_loader import PresetBundle, load_presets
from app.prompt_compiler import CompileRequest, compile_generation_tasks, compile_video_prompt, enhance_scene_prompt
from app.runtime_paths import is_frozen
from app.setup_manager import (
    VALID_LOCAL_BACKEND_MODES,
    VALID_SDCPP_VRAM_OPTIONS,
    LocalSetupRunner,
    describe_models_dir_error,
    describe_qil_path_error,
    describe_sdcpp_path_error,
    find_qil_executable,
    inspect_environment,
    normalize_qil_path_input,
    normalize_sdcpp_path_input,
    test_cloud_connection,
)
from app.storage import StudioStorage, WorkStateConflictError, _same_cloud_credential_scope
from app.update_check import check_latest_release
from app.video_backends import (
    VALID_VIDEO_MODES,
    VideoGenRequest,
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
_ENV_CACHE_LOCK = threading.Lock()
_ENV_CACHE: dict[tuple[str, str, tuple[Any, ...]], tuple[float, dict[str, Any]]] = {}


def _env_settings_sig(settings: dict[str, Any]) -> tuple[Any, ...]:
    return (
        str(settings.get("local_backend_mode") or "auto").strip(),
        str(settings.get("local_qil_path") or "").strip(),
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


def _get_cached_environment(repo_root: Path, data_dir: Path, settings: dict[str, Any]) -> dict[str, Any]:
    key = (str(repo_root.resolve()), str(data_dir.resolve()), _env_settings_sig(settings))
    now = time.monotonic()
    with _ENV_CACHE_LOCK:
        hit = _ENV_CACHE.get(key)
        if hit is not None and (now - hit[0]) < _ENV_CACHE_TTL_SEC:
            return copy.deepcopy(hit[1])
    fresh = inspect_environment(repo_root, settings, data_dir=data_dir)
    with _ENV_CACHE_LOCK:
        _ENV_CACHE[key] = (now, copy.deepcopy(fresh))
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
            if (repo_s is None or k[0] == repo_s) and (data_s is None or k[1] == data_s)
        ]
        for k in stale:
            _ENV_CACHE.pop(k, None)


def _create_local_backend(
    repo_root: Path,
    data_dir: Path,
    settings: dict[str, Any],
    presets: PresetBundle,
    tmp_dir: Path,
) -> Any:
    mode = str(settings.get("local_backend_mode") or "auto").strip()
    if mode == "qil":
        return LocalQwenBackend(settings, tmp_dir, presets=presets)
    if mode == "sdcpp":
        env_info = _get_cached_environment(repo_root, data_dir, settings)
        return LocalSDCppBackend(settings, tmp_dir, presets=presets, env_info=env_info)
    env_info = _get_cached_environment(repo_root, data_dir, settings)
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


def _build_diagnostics_zip(
    repo_root: Path,
    storage: StudioStorage,
) -> bytes:
    """Assemble a redacted ZIP archive of logs, environment snapshot, settings, and system metadata."""
    internal_settings = storage.get_internal_settings()
    for skey in ("cloud_api_key", "video_api_key"):
        raw_secret = str(internal_settings.get(skey) or "").strip()
        if raw_secret:
            register_secret(raw_secret)

    def _clean_text(raw: str) -> str:
        return scrub_home_dir(redact_text(raw))

    def _clean_json(payload: Any) -> bytes:
        text = json.dumps(_mask_sensitive_fields(payload), ensure_ascii=False, indent=2)
        return _clean_text(text).encode("utf-8")

    env_info = inspect_environment(repo_root, internal_settings, data_dir=storage.data_dir)
    pub_settings = storage.get_public_settings()
    frozen = is_frozen()
    system_info = {
        "appVersion": APP_VERSION,
        "frozen": frozen,
        "platform": platform.platform(),
        "python": sys.version,
        "gitHead": None if frozen else _get_git_short_head(repo_root),
        "dataDir": str(storage.data_dir),
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        logs_dir = storage.data_dir / "logs"
        if logs_dir.is_dir():
            for log_file in sorted(logs_dir.glob("naiwa.log*")):
                if log_file.is_file():
                    try:
                        content = log_file.read_text(encoding="utf-8", errors="replace")
                        zf.writestr(f"logs/{log_file.name}", _clean_text(content).encode("utf-8"))
                    except OSError:
                        pass
            audit_file = logs_dir / "cloud_audit.jsonl"
            if audit_file.is_file():
                try:
                    content = audit_file.read_text(encoding="utf-8", errors="replace")
                    zf.writestr("logs/cloud_audit.jsonl", _clean_text(content).encode("utf-8"))
                except OSError:
                    pass
        desktop_log = storage.data_dir / "desktop_error.log"
        if desktop_log.is_file():
            try:
                content = desktop_log.read_text(encoding="utf-8", errors="replace")
                zf.writestr("desktop_error.log", _clean_text(content).encode("utf-8"))
            except OSError:
                pass
        zf.writestr("environment.json", _clean_json(env_info))
        zf.writestr("settings.json", _clean_json(pub_settings))
        zf.writestr("system.json", _clean_json(system_info))
    return buf.getvalue()


def _scrub_obj_secrets(obj: Any, secrets: str | list[str]) -> Any:
    from app.logging_setup import expand_secret_variants, redact_text

    raw_list = [secrets] if isinstance(secrets, str) else list(secrets)
    expanded: list[str] = []
    seen: set[str] = set()
    for s in raw_list:
        for v in expand_secret_variants(s):
            if v not in seen:
                seen.add(v)
                expanded.append(v)
    if isinstance(obj, str):
        return redact_text(obj, extra_secrets=expanded)
    if isinstance(obj, list):
        return [_scrub_obj_secrets(x, expanded) for x in obj]
    if isinstance(obj, dict):
        return {k: _scrub_obj_secrets(v, expanded) for k, v in obj.items()}
    return obj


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
        self._shutdown = threading.Event()
        self._worker = threading.Thread(target=self._run_loop, name="naiwa-gen-worker", daemon=True)
        self._worker.start()
        self._cloud_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=3, thread_name_prefix="naiwa-cloud-img"
        )

    @staticmethod
    def _terminate_proc(proc: Any) -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass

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
            style_ref_path = self.storage.resolve_media_url(style_ref_url) if style_ref_url else None
            default_ratio = "1:1" if creation_type == "sticker" else self.presets.defaults["ratio"]
            ratio = str(payload.get("ratio") or default_ratio).strip()
            self.presets.get_ratio(ratio, strict=True)

            scene_text = str(payload.get("scene") or "")[:1000]
            scene_preset_id = "free" if creation_type == "sticker" else str(payload.get("scenePresetId") or "free")[:40]
            action_preset_id = _parse_optional_str(payload.get("actionPresetId"), "actionPresetId", "none").strip()[:40] or "none"
            self.presets.get_action(action_preset_id, strict=True)
            outfit_preset_id = _parse_optional_str(payload.get("outfitPresetId"), "outfitPresetId", "none").strip()[:40] or "none"
            self.presets.get_outfit(outfit_preset_id, strict=True)
            force_preset_lighting = bool(_parse_optional_bool(payload.get("forcePresetLighting"), "forcePresetLighting", False))
            reroll_work_id = str(payload.get("rerollWorkId") or "").strip() or None
            replace_existing = bool(_parse_optional_bool(payload.get("replaceActive"), "replaceActive", False))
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
            if reroll_work_id:
                found = self.storage.find_work(reroll_work_id)
                if not found:
                    raise ValueError("要重抽的目标作品不存在或已被删除")
                f_sess, f_run, f_item = found
                if f_item.get("mediaType") == "video" or f_item.get("video"):
                    raise ValueError("视频作品不支持静图重抽，请重新发起「转视频」")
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
                    _get_cached_environment(self.repo_root, self.storage.data_dir, settings)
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

            # Handle replace queue mode or conflict override replacement atomically inside _submit_lock
            if replace_existing or settings.get("queue_mode") == "replace":
                self.cancel_all_pending()
            elif reroll_work_id:
                # Serialize concurrent rerolls targeting the same workId so files/charges never collide
                self.cancel_jobs_for_works([reroll_work_id])
            elif channel == "cloud_ref" and not bool(settings.get("keep_versions", True)) and session_id:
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
                    self.cancel_job(sjid)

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
                keep_versions = bool(settings.get("keep_versions", True))
                session_id, run_id, active_run_idx, replace_run_id = self.storage.begin_run_in_session(
                    session_id,
                    {
                        "creationType": creation_type,
                        "charIds": char_ids,
                        "genMode": gen_mode,
                        "genCount": gen_count,
                        "styleMode": (style_mode if style_mode in VALID_STYLE_MODES else "world"),
                        "worldId": style_id,
                        "customStyleText": custom_style_text,
                        "styleRefUrl": style_ref_url,
                        "ratio": ratio,
                        "scenePresetId": scene_preset_id,
                        "actionPresetId": action_preset_id,
                        "outfitPresetId": outfit_preset_id,
                        "scene": scene_text,
                        "kind": kind,
                    },
                    keep_versions=keep_versions,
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
                self._prune_terminal_jobs_locked()
                self._jobs[job_id] = job
                self._cancels[job_id] = cancel_ev
                snapshot = self._public_job_locked(job)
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
                self._cloud_pool.submit(self._run_job_guarded, job_id)
            else:
                self._queue.put(job_id)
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
        active.sort(key=lambda item: float(item.get("createdAt") or 0.0))
        return active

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

    def cancel_jobs_for_works(self, work_ids: list[str]) -> None:
        id_set = set(work_ids)
        targets: list[str] = []
        with self._lock:
            for jid, j in self._jobs.items():
                if j["status"] in ("queued", "running") and j.get("rerollWorkId") in id_set:
                    targets.append(jid)
        for jid in targets:
            self.cancel_job(jid)

    def cancel_all_pending(self) -> None:
        to_cancel: list[str] = []
        with self._lock:
            for jid, job in self._jobs.items():
                if job["status"] in ("queued", "running"):
                    to_cancel.append(jid)
        for jid in to_cancel:
            self.cancel_job(jid)

    def wait_for_jobs_for_char(self, cid: str, timeout: float = 3.0) -> bool:
        """Cancel queued/running jobs referencing `cid` and wait up to `timeout` for active ones to exit."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._submit_lock:
            matching_ids: list[str] = []
            with self._lock:
                for jid, job in self._jobs.items():
                    if job.get("status") not in ("queued", "running"):
                        continue
                    units = job.get("_units") or []
                    unit_match = any(cid in (u["task"].target_char_ids or []) for u in units if u.get("task"))
                    cid_match = cid in (job.get("_charIds") or [])
                    if unit_match or cid_match:
                        matching_ids.append(jid)
            for jid in matching_ids:
                self.cancel_job(jid)
        while True:
            with self._lock:
                still_active = any(
                    (self._jobs.get(jid) or {}).get("status") in ("queued", "running")
                    for jid in matching_ids
                )
            if not still_active:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.04)

    def shutdown(self, timeout: float = 3.0) -> None:
        self._shutdown.set()
        self.cancel_all_pending()
        with self._proc_lock:
            procs = list(self._active_procs)
        for proc in procs:
            try:
                self._terminate_proc(proc)
            except OSError:
                pass
        self._queue.put(None)
        if self._worker.is_alive():
            self._worker.join(timeout=timeout)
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
            )
        if channel == "cloud_ref":
            return CloudRefBackend(settings, tmp_dir=self.storage.tmp_dir, data_dir=self.storage.data_dir)
        raise ValueError(f"不支持的生图通道：{channel}")

    def _run_job_guarded(self, job_id: str) -> None:
        try:
            self._execute_job(job_id)
        except Exception as exc:
            _log.exception("job failed id=%s err=%s", job_id, exc)
            discard_target = None
            err_cat = getattr(exc, "category", None)
            err_traces = getattr(exc, "trace_ids", None) or {}
            with self._lock:
                j = self._jobs.get(job_id)
                if j and j["status"] not in ("cancelled", "completed"):
                    j["status"] = "failed"
                    j["error"] = str(exc)
                    j["errorCategory"] = err_cat
                    j["traceIds"] = dict(err_traces)
                    j["stageText"] = f"生成失败：{exc}"
                    j["finishedAt"] = time.time()
                    j.pop("_units", None)
                    if not j["items"] and not j["rerollWorkId"]:
                        discard_target = (j["sessionId"], j["runId"])
                        j["runId"] = None
                        j["activeRunIndex"] = None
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
            done_n = len(job["items"])
            tot_n = job["totalCount"]
            job["status"] = "cancelled"
            job["stageText"] = f"已取消（已保留 {done_n}/{tot_n} 张）" if done_n > 0 else "已取消生成"
            job["finishedAt"] = time.time()
            job.pop("_units", None)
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
                    job["stepCurrent"] = cur
                    job["stepTotal"] = max(1, tot)
                    job["stageText"] = f"第 {i + 1}/{len(units)} 张 · {text}"

            out_name = f"gen_{int(time.time())}_{uuid.uuid4().hex[:8]}.png"
            out_path = self.storage.outputs_dir / out_name
            try:
                if channel == "local_qwen":
                    if not self._acquire_gpu_cancellable(cancel_ev):
                        self._finalize_cancelled(job)
                        return

                    last_proc: list[Any] = [None]

                    def _proc_register(proc: Any | None) -> None:
                        with self._proc_lock:
                            if last_proc[0] is not None:
                                self._active_procs.discard(last_proc[0])
                                last_proc[0] = None
                            if proc is not None:
                                self._active_procs.add(proc)
                                last_proc[0] = proc
                                if self._shutdown.is_set() or cancel_ev.is_set():
                                    try:
                                        self._terminate_proc(proc)
                                    except OSError:
                                        pass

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
                out_path.unlink(missing_ok=True)
                self._finalize_cancelled(job)
                return
            except Exception:
                out_path.unlink(missing_ok=True)
                raise

            # Re-check cancellation AFTER generation completes so cancelled runs never persist orphan results
            if cancel_ev.is_set():
                out_path.unlink(missing_ok=True)
                self._finalize_cancelled(job)
                return

            img_url = f"data/outputs/{out_name}"
            if job["rerollWorkId"]:
                try:
                    updated = self.storage.replace_work_image(
                        job["rerollWorkId"],
                        img_url,
                        extra_fields={
                            "seed": res.seed,
                            "elapsedSec": res.elapsed_sec,
                            "channel": res.channel_used,
                            "strategy": res.reference_strategy,
                            "charIds": list(task.target_char_ids),
                            "autoScene": dict(task.auto_scene) if task.auto_scene else None,
                        },
                    )
                except Exception:
                    out_path.unlink(missing_ok=True)
                    raise
                if updated is None:
                    out_path.unlink(missing_ok=True)
                    with self._lock:
                        job["status"] = "cancelled"
                        job["stageText"] = "目标作品已删除，已放弃覆盖"
                        job["finishedAt"] = time.time()
                        job.pop("_units", None)
                    return
                item_obj = updated
            else:
                item_obj = {
                    "id": f"w_{uuid.uuid4().hex[:10]}",
                    "charId": task.target_char_ids[0],
                    "charIds": list(task.target_char_ids),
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
                            cap_path.unlink(missing_ok=True)
                        cap_path = None
                        item_obj["captionStyle"] = "none"
                        item_obj["captionText"] = ""
                        item_obj["captionConfig"] = None
                        item_obj["captionedImage"] = ""
                        warn_msg = f"第 {idx + 1} 张自动配字失败（已保留无字原图）：{cap_exc}"
                        with self._lock:
                            job.setdefault("warnings", []).append(warn_msg[:200])
                if cancel_ev.is_set():
                    out_path.unlink(missing_ok=True)
                    if cap_path is not None:
                        cap_path.unlink(missing_ok=True)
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
                    out_path.unlink(missing_ok=True)
                    if cap_path is not None:
                        cap_path.unlink(missing_ok=True)
                    raise
                if not appended:
                    out_path.unlink(missing_ok=True)
                    if cap_path is not None:
                        cap_path.unlink(missing_ok=True)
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
            if cancel_ev.is_set():
                job["status"] = "cancelled"
                job["stageText"] = "已取消生成"
                job["finishedAt"] = time.time()
                job.pop("_units", None)
                return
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
        self._shutdown = threading.Event()
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="naiwa-video-pool")
        self._recover_persisted_jobs()

    def _register_active_proc(self, job_id: str, proc: subprocess.Popen[Any] | None) -> None:
        with self._lock:
            if proc is None:
                self._active_procs.pop(job_id, None)
                return
            self._active_procs[job_id] = proc
            cancel_ev = self._cancels.get(job_id)
            should_kill = self._shutdown.is_set() or (cancel_ev is not None and cancel_ev.is_set())
        if should_kill:
            try:
                JobManager._terminate_proc(proc)
            except OSError:
                pass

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
        active.sort(key=lambda item: float(item.get("createdAt") or 0.0))
        return active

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
            proc_to_kill = self._active_procs.get(job_id)
            if job["status"] == "queued":
                job["status"] = "cancelled"
                job["stageText"] = "已取消视频任务"
                job["finishedAt"] = time.time()
                job.pop("_spec", None)
                if not job["items"]:
                    discard_target = (job["sessionId"], job["runId"])
                    job["runId"] = None
                    job["activeRunIndex"] = None
        if proc_to_kill is not None:
            try:
                JobManager._terminate_proc(proc_to_kill)
            except OSError:
                pass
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

    def cancel_jobs_for_works(self, work_ids: list[str]) -> None:
        id_set = set(work_ids)
        targets: list[str] = []
        with self._lock:
            for jid, j in self._jobs.items():
                if j["status"] in ("queued", "running") and j.get("sourceWorkId") in id_set:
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

    def wait_for_jobs_for_char(self, cid: str, timeout: float = 3.0) -> bool:
        """Cancel queued/running video jobs referencing `cid` and wait up to `timeout` for them to exit."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._submit_lock:
            matching_ids: list[str] = []
            with self._lock:
                for jid, job in self._jobs.items():
                    if job.get("status") not in ("queued", "running"):
                        continue
                    spec = job.get("_spec") or {}
                    spec_cids = spec.get("charIds") or job.get("_charIds") or []
                    if cid in spec_cids:
                        matching_ids.append(jid)
            for jid in matching_ids:
                self.cancel_job(jid)
        while True:
            with self._lock:
                still_active = any(
                    (self._jobs.get(jid) or {}).get("status") in ("queued", "running")
                    for jid in matching_ids
                )
            if not still_active:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.04)

    def shutdown(self, timeout: float = 3.0) -> None:
        """Gracefully stop local video workers WITHOUT cancelling remote submitted jobs or erasing recovery records."""
        self._shutdown.set()
        unsubmitted_ids: list[str] = []
        with self._lock:
            for jid, job in self._jobs.items():
                if job.get("status") in ("queued", "running") and not job.get("remoteTaskId"):
                    unsubmitted_ids.append(jid)
            procs = list(self._active_procs.values())
        for jid in unsubmitted_ids:
            self.cancel_job(jid)
        def _terminate_procs_parallel(procs_list: list[Any], total_wait: float = 1.5) -> None:
            if not procs_list:
                return
            t_end = time.monotonic() + max(0.2, total_wait)
            for p in procs_list:
                try:
                    if p.poll() is None:
                        p.terminate()
                except OSError:
                    pass
            while time.monotonic() < t_end:
                if all(p.poll() is not None for p in procs_list):
                    return
                time.sleep(0.05)
            for p in procs_list:
                try:
                    if p.poll() is None:
                        p.kill()
                except OSError:
                    pass

        _terminate_procs_parallel(procs, total_wait=min(timeout, 2.0))
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _recover_persisted_jobs(self) -> None:
        try:
            records = self.storage.list_cloud_video_jobs()
        except Exception:
            return
        if not records:
            return
        now = time.time()
        settings = self.storage.get_internal_settings()
        cur_provider = str(settings.get("video_provider") or "").strip()
        cur_base = str(settings.get("video_api_base") or "").strip()
        cur_key = str(settings.get("video_api_key") or "").strip()
        for rec in records:
            try:
                jid = str(rec.get("job_id") or "").strip()
                tid = str(rec.get("task_id") or "").strip()
                provider = str(rec.get("provider") or "").strip()
                model = str(rec.get("model") or "").strip()
                submitted_at = float(rec.get("submitted_at") or 0.0)
                if not jid or not tid or not provider or not model:
                    if jid:
                        self.storage.remove_cloud_video_job(jid)
                    continue
                if submitted_at <= 0 or (now - submitted_at) > 86400:
                    self.storage.remove_cloud_video_job(jid)
                    if rec.get("session_id") and rec.get("run_id"):
                        self.storage.discard_empty_run(str(rec["session_id"]), str(rec["run_id"]))
                    continue
                rec_base = str(rec.get("api_base") or "").strip().rstrip("/")
                if rec_base and cur_base and not _same_cloud_credential_scope(rec_base, cur_base):
                    _log.warning("skip recovering video job %s: api_base changed", jid)
                    continue
                if not cur_base or not cur_key or (cur_provider and cur_provider != provider):
                    continue
                cancel_ev = threading.Event()
                job = {
                    "id": jid,
                    "jobType": "video",
                    "status": "queued",
                    "provider": provider,
                    "model": model,
                    "mode": str(rec.get("mode") or "i2v"),
                    "durationSec": int(rec.get("duration_sec") or 5),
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
                    "createdAt": submitted_at,
                    "finishedAt": None,
                    "_charIds": list(rec.get("char_ids") or []),
                }
                with self._lock:
                    self._jobs[jid] = job
                    self._cancels[jid] = cancel_ev
                self._pool.submit(self._run_recovered_job_guarded, jid, copy.deepcopy(rec))
            except Exception as exc:
                _log.warning("failed to schedule recovered video job: %s", exc)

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
            if raw_provider is not None and str(raw_provider).strip():
                provider = str(raw_provider).strip()
                if saved_provider and provider != saved_provider:
                    raise ValueError("当前所选视频平台与设置中已保存的平台不一致，请先在「设置 → 视频接口配置」切换平台并保存对应密钥")
            else:
                provider = saved_provider or str(vdefaults.get("provider") or "dashscope_wan").strip()
            provider_meta = self.presets.get_video_provider(provider, strict=True)
            model = str(payload.get("model") or settings.get("video_model") or provider_meta.get("default_model") or "").strip()
            if not model or len(model) > 120:
                raise ValueError("视频模型名称不能为空且不超过 120 字")

            mode = str(payload.get("mode") or vdefaults.get("mode") or "i2v").strip().lower()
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
            resolution = str(payload.get("resolution") or default_res).strip()
            ratio = str(payload.get("ratio") or vdefaults.get("ratio") or "adaptive").strip() or "adaptive"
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

            source_work_id = str(payload.get("sourceWorkId") or "").strip() or None
            session_id = str(payload.get("sessionId") or "").strip() or None
            source_img_url = ""
            first_frame_path: Path | None = None
            label = "云端视频"
            char_ids: list[str] = []

            if source_work_id:
                found = self.storage.find_work(source_work_id)
                if not found:
                    raise ValueError("来源作品不存在或已被删除")
                src_sess, _, src_item = found
                if not session_id:
                    session_id = src_sess["id"]
                char_ids = list(src_item.get("charIds") or ([src_item["charId"]] if src_item.get("charId") else []))
                label = f"{src_item.get('label') or '作品'} · 视频"
                source_img_url = str(src_item.get("captionedImage") or src_item.get("image") or "")
                if mode in ("i2v", "fl2v") and source_img_url:
                    first_frame_path = self.storage.resolve_media_url(source_img_url)
                    if first_frame_path is None:
                        raise ValueError("来源作品图片文件不存在或不可读取")

            if payload.get("charIds"):
                char_ids = _parse_str_list(payload.get("charIds"), "charIds")
            if not char_ids:
                char_ids = [self.presets.defaults["char_id"]]

            if first_frame_path is None and payload.get("firstFrameUrl"):
                f_url = str(payload.get("firstFrameUrl") or "").strip()
                resolved_f = self.storage.resolve_media_url(f_url)
                if resolved_f is None:
                    raise ValueError("首帧图片地址无效或文件不存在")
                first_frame_path = resolved_f
                source_img_url = f_url.lstrip("/")

            last_frame_path: Path | None = None
            last_work_id = str(payload.get("lastFrameWorkId") or "").strip()
            if last_work_id:
                lf_found = self.storage.find_work(last_work_id)
                if not lf_found:
                    raise ValueError("尾帧来源作品不存在")
                lf_url = str(lf_found[2].get("captionedImage") or lf_found[2].get("image") or "")
                last_frame_path = self.storage.resolve_media_url(lf_url)
                if last_frame_path is None:
                    raise ValueError("尾帧作品图片文件不存在")
            elif payload.get("lastFrameUrl"):
                lf_url = str(payload.get("lastFrameUrl") or "").strip()
                last_frame_path = self.storage.resolve_media_url(lf_url)
                if last_frame_path is None:
                    raise ValueError("尾帧图片地址无效或文件不存在")

            ref_images: list[Path] = []
            if mode == "r2v":
                for rwid in (payload.get("refWorkIds") or []):
                    rf = self.storage.find_work(str(rwid).strip())
                    if not rf:
                        continue
                    rurl = str(rf[2].get("captionedImage") or rf[2].get("image") or "")
                    rp = self.storage.resolve_media_url(rurl)
                    if rp is not None:
                        ref_images.append(rp)
                for rurl in (payload.get("refUrls") or []):
                    rp = self.storage.resolve_media_url(str(rurl).strip())
                    if rp is not None:
                        ref_images.append(rp)
                if bool(_parse_optional_bool(payload.get("includeCharSheet"), "includeCharSheet", False)):
                    max_refs = max(1, int((model_spec or {}).get("max_ref_images") or 4))
                    for cid in char_ids[:max_refs]:
                        ch = self.presets.get_variant(cid, custom_chars, strict=False)
                        sp = str(ch.get("sheet_path") or "").strip()
                        if sp:
                            rp = self.storage.resolve_media_url(sp)
                            if rp is None and sp.startswith("assets/"):
                                cand_p = self.presets.resolve_path(sp)
                                rp = cand_p if cand_p.is_file() else None
                            if rp is not None:
                                ref_images.append(rp)
                if not ref_images and source_img_url:
                    sp = self.storage.resolve_media_url(source_img_url)
                    if sp is not None:
                        ref_images.append(sp)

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
                data_dir=self.storage.data_dir,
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
                "createdAt": time.time(),
                "finishedAt": None,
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
                self._prune_terminal_jobs_locked()
                self._jobs[job_id] = job
                self._cancels[job_id] = cancel_ev
                snapshot = self._public_job_locked(job)
            _log.info("video job queued id=%s provider=%s model=%s mode=%s dur=%ds", job_id, provider, model, mode, duration_sec)
            self._pool.submit(self._run_job_guarded, job_id)
            return snapshot

    def _handle_job_exception(self, job_id: str, exc: Exception) -> None:
        _log.exception("video job failed id=%s err=%s", job_id, exc)
        discard_target = None
        err_cat = getattr(exc, "category", None)
        err_traces = getattr(exc, "trace_ids", None) or {}
        with self._lock:
            j = self._jobs.get(job_id)
            if j and j["status"] not in ("cancelled", "completed"):
                j["status"] = "failed"
                j["error"] = str(exc)
                j["errorCategory"] = err_cat
                if err_traces:
                    j.setdefault("traceIds", {}).update(dict(err_traces))
                j["stageText"] = f"视频生成失败：{exc}"
                j["finishedAt"] = time.time()
                j.pop("_spec", None)
                if not j["items"]:
                    discard_target = (j["sessionId"], j["runId"])
                    j["runId"] = None
                    j["activeRunIndex"] = None
        # Keep cloud_video_jobs.json intact on timeout / transient network errors so restart can recover!
        if err_cat not in ("timeout", "network") and not getattr(exc, "retryable", False):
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
            job["status"] = "cancelled"
            job["stageText"] = "已取消视频任务"
            job["finishedAt"] = time.time()
            job.pop("_spec", None)
            if not job["items"]:
                discard_target = (job["sessionId"], job["runId"])
                job["runId"] = None
                job["activeRunIndex"] = None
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

        ffmpeg_exe = find_ffmpeg_executable(spec.get("ffmpegPath"), data_dir=self.storage.data_dir)
        proc_reg = lambda proc: self._register_active_proc(job_id, proc)

        if getattr(res, "is_hls", False):
            if ffmpeg_exe is None:
                mp4_path.unlink(missing_ok=True)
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
                    parsed_src = urllib.parse.urlsplit(src_url)
                    allow_lb = (parsed_src.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")
                    dl_hdrs: dict[str, str] = {}
                    adapter_ref = spec.get("_adapter")
                    if adapter_ref is not None and hasattr(adapter_ref, "get_download_headers"):
                        dl_hdrs = adapter_ref.get_download_headers(src_url)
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
                    cancel_event=cancel_ev,
                    proc_register=proc_reg,
                )
            except InterruptedError:
                mp4_path.unlink(missing_ok=True)
                self._finalize_cancelled(job)
                return
            except Exception as exc:
                mp4_path.unlink(missing_ok=True)
                raise RuntimeError(f"合并云端 HLS 视频流失败：{exc}") from exc
            finally:
                shutil.rmtree(hls_dir, ignore_errors=True)

        if ffmpeg_exe is not None:
            try:
                info = probe_video_info(
                    mp4_path,
                    ffmpeg_path=ffmpeg_exe,
                    cancel_event=cancel_ev,
                    proc_register=proc_reg,
                )
            except InterruptedError:
                mp4_path.unlink(missing_ok=True)
                self._finalize_cancelled(job)
                return
            except Exception as exc:
                mp4_path.unlink(missing_ok=True)
                raise RuntimeError(f"云端视频文件已损坏或无法解码（已拒绝入库）：{exc}") from exc

            try:
                did_transcode, transcode_warns = ensure_webview_playable_mp4(
                    mp4_path,
                    ffmpeg_path=ffmpeg_exe,
                    cancel_event=cancel_ev,
                    proc_register=proc_reg,
                )
                if transcode_warns:
                    warnings.extend(transcode_warns)
                if did_transcode:
                    info = probe_video_info(
                        mp4_path,
                        ffmpeg_path=ffmpeg_exe,
                        cancel_event=cancel_ev,
                        proc_register=proc_reg,
                    )
            except InterruptedError:
                mp4_path.unlink(missing_ok=True)
                self._finalize_cancelled(job)
                return
            except Exception as exc:
                warnings.append(f"浏览器兼容性检查未完成（已保留原视频）：{exc}"[:160])

            if info.get("duration_sec"):
                actual_duration = round(float(info["duration_sec"]), 2)
            actual_has_audio = bool(info.get("has_audio"))

            try:
                p_name = f"poster_{ts}_{stem}.png"
                poster_path = self.storage.outputs_dir / p_name
                extract_poster_png(
                    mp4_path,
                    poster_path,
                    ffmpeg_path=ffmpeg_exe,
                    timestamp_sec=0.0,
                    cancel_event=cancel_ev,
                    proc_register=proc_reg,
                )
                poster_url = f"data/outputs/{p_name}"
            except InterruptedError:
                mp4_path.unlink(missing_ok=True)
                if poster_path is not None:
                    poster_path.unlink(missing_ok=True)
                self._finalize_cancelled(job)
                return
            except Exception as exc:
                if poster_path is not None:
                    poster_path.unlink(missing_ok=True)
                    poster_path = None
                warnings.append(f"提取视频封面失败：{exc}"[:160])

            if spec.get("autoGif"):
                on_progress(95, 100, "正在用 FFmpeg 压制循环 GIF…")
                try:
                    g_name = f"gif_{ts}_{stem}.gif"
                    gif_path = self.storage.outputs_dir / g_name
                    transcode_mp4_to_gif(
                        mp4_path,
                        gif_path,
                        ffmpeg_path=ffmpeg_exe,
                        fps=int(spec.get("gifFps") or 12),
                        width=int(spec.get("gifWidth") or 480),
                        max_mb=float(spec.get("gifMaxMb") or 0.0),
                        cancel_event=cancel_ev,
                        proc_register=proc_reg,
                    )
                    gif_url = f"data/outputs/{g_name}"
                except InterruptedError:
                    mp4_path.unlink(missing_ok=True)
                    if poster_path is not None:
                        poster_path.unlink(missing_ok=True)
                    if gif_path is not None:
                        gif_path.unlink(missing_ok=True)
                    self._finalize_cancelled(job)
                    return
                except Exception as exc:
                    if gif_path is not None:
                        gif_path.unlink(missing_ok=True)
                        gif_path = None
                    warnings.append(f"自动转 GIF 失败（已保留 MP4）：{exc}"[:160])
        else:
            warnings.append("未检测到 FFmpeg，已保存高清 MP4；如需自动转 GIF 或截取片段转 GIF，请在设置中一键安装 FFmpeg。")

        char_ids = list(spec.get("charIds") or [self.presets.defaults["char_id"]])
        item_obj = {
            "id": f"wv_{uuid.uuid4().hex[:10]}",
            "mediaType": "video",
            "charId": char_ids[0],
            "charIds": char_ids,
            "label": str(spec.get("label") or "云端视频"),
            "image": poster_url,
            "poster": poster_url,
            "video": f"data/outputs/{mp4_name}",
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
            mp4_path.unlink(missing_ok=True)
            if poster_path is not None:
                poster_path.unlink(missing_ok=True)
            if gif_path is not None:
                gif_path.unlink(missing_ok=True)
            self._finalize_cancelled(job)
            return

        try:
            appended = self.storage.append_item_to_run(job["sessionId"], job["runId"], item_obj)
        except OSError:
            mp4_path.unlink(missing_ok=True)
            if poster_path is not None:
                poster_path.unlink(missing_ok=True)
            if gif_path is not None:
                gif_path.unlink(missing_ok=True)
            raise
        if not appended:
            if cancel_ev.is_set():
                mp4_path.unlink(missing_ok=True)
                if poster_path is not None:
                    poster_path.unlink(missing_ok=True)
                if gif_path is not None:
                    gif_path.unlink(missing_ok=True)
                self._finalize_cancelled(job)
                return
            # NEVER delete an already-billed video just because original session/run was deleted!
            try:
                rec_sess = self.storage.create_session({"charIds": char_ids, "title": "自动恢复的云端视频"})
                rec_run = self.storage.begin_run_in_session(rec_sess["id"], {"kind": "video", "charIds": char_ids})
                if rec_run and self.storage.append_item_to_run(rec_sess["id"], rec_run["id"], item_obj):
                    with self._lock:
                        job["sessionId"] = rec_sess["id"]
                        job["runId"] = rec_run["id"]
                    warnings.append("原会话或版本已删除，已自动新建「自动恢复的云端视频」保存已生成的付费视频。")
                else:
                    raise RuntimeError("无法创建恢复会话保存视频")
            except Exception as rec_exc:
                _log.exception("failed to rescue orphan video %s: %s", mp4_name, rec_exc)
                warnings.append(f"原会话已删除且自动建档失败，视频文件已保留于 {mp4_name}，请勿删除。")

        self.storage.remove_cloud_video_job(job_id)
        with self._lock:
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
        _log.info("video job done id=%s elapsed=%.1fs bytes=%d", job_id, res.elapsed_sec, res.bytes_size)

    def _execute_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            cancel_ev = self._cancels.get(job_id)
            if not job or not cancel_ev or cancel_ev.is_set():
                if job and job["status"] != "cancelled":
                    self._finalize_cancelled(job)
                return
            job["status"] = "running"
            job["status"] = "running"
            job["currentIndex"] = 1
            spec = dict(job.get("_spec") or {})

        adapter = spec["adapter"]
        req: VideoGenRequest = spec["req"]
        spec["mode"] = req.mode
        ts = int(time.time())
        stem = uuid.uuid4().hex[:8]
        mp4_name = f"vid_{ts}_{stem}.mp4"
        mp4_path = self.storage.outputs_dir / mp4_name

        def on_progress(cur: int, tot: int, text: str) -> None:
            with self._lock:
                job["stepCurrent"] = cur
                job["stepTotal"] = max(1, tot)
                job["stageText"] = text

        def on_task_submitted(tid: str) -> None:
            with self._lock:
                job["remoteTaskId"] = tid
                job.setdefault("traceIds", {})["body_task_id"] = tid
            task_meta = adapter.export_task_meta(tid) if hasattr(adapter, "export_task_meta") else {}
            self.storage.save_cloud_video_job(
                {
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
            )

        spec["_adapter"] = adapter
        from app.video_backends import _AppShutdownPause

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
            mp4_path.unlink(missing_ok=True)
            return
        except InterruptedError:
            mp4_path.unlink(missing_ok=True)
            self._finalize_cancelled(job)
            return
        except Exception:
            mp4_path.unlink(missing_ok=True)
            raise

        if self._shutdown.is_set():
            mp4_path.unlink(missing_ok=True)
            return
        if cancel_ev.is_set():
            mp4_path.unlink(missing_ok=True)
            self._finalize_cancelled(job)
            return

        self._finalize_downloaded_video(job_id, job, cancel_ev, res, mp4_path, mp4_name, ts, stem, spec, on_progress)

    def _resume_persisted_job(self, job_id: str, rec: dict[str, Any]) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            cancel_ev = self._cancels.get(job_id)
            if not job or not cancel_ev or cancel_ev.is_set():
                if job and job["status"] != "cancelled":
                    self._finalize_cancelled(job)
                return
            job["status"] = "running"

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
            data_dir=self.storage.data_dir,
        )
        if isinstance(rec.get("task_meta"), dict) and hasattr(adapter, "import_task_meta"):
            adapter.import_task_meta(str(rec["task_id"]), rec["task_meta"])
        ts = int(time.time())
        stem = uuid.uuid4().hex[:8]
        mp4_name = f"vid_{ts}_{stem}.mp4"
        mp4_path = self.storage.outputs_dir / mp4_name

        def on_progress(cur: int, tot: int, text: str) -> None:
            with self._lock:
                job["stepCurrent"] = cur
                job["stepTotal"] = max(1, tot)
                job["stageText"] = text

        from app.video_backends import _AppShutdownPause

        try:
            res = adapter.resume_from_task_id(
                str(rec["task_id"]),
                str(rec["model"]),
                mp4_path,
                duration_sec=int(rec.get("duration_sec") or 5),
                resolution=str(rec.get("resolution") or "720P"),
                has_audio=bool(rec.get("has_audio")),
                started_at=float(rec.get("submitted_at") or time.time()),
                progress_cb=on_progress,
                cancel_event=cancel_ev,
                shutdown_event=self._shutdown,
                allow_one_overdue_poll=True,
            )
        except _AppShutdownPause:
            mp4_path.unlink(missing_ok=True)
            return
        except InterruptedError:
            mp4_path.unlink(missing_ok=True)
            self._finalize_cancelled(job)
            return
        except Exception:
            mp4_path.unlink(missing_ok=True)
            raise

        if self._shutdown.is_set():
            mp4_path.unlink(missing_ok=True)
            return
        if cancel_ev.is_set():
            mp4_path.unlink(missing_ok=True)
            self._finalize_cancelled(job)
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


class NaiwaServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True
    block_on_close = False
    request_queue_size = 64

    def __init__(self, server_address: tuple[str, int], repo_root: Path, data_dir: Path | None = None) -> None:
        self.repo_root = repo_root.resolve()
        self.web_root = (self.repo_root / "app" / "web").resolve()
        self.assets_root = (self.repo_root / "assets").resolve()
        self.presets = load_presets(self.repo_root)
        self.storage = StudioStorage(self.repo_root, self.presets, data_dir=data_dir)
        setup_logging(self.storage.data_dir)
        initial_settings = self.storage.get_internal_settings()
        for skey in ("cloud_api_key", "video_api_key"):
            initial_secret = str(initial_settings.get(skey) or "").strip()
            if initial_secret:
                register_secret(initial_secret)
        self.gpu_lock = threading.Lock()
        self.setup_runner = LocalSetupRunner()
        self._shutdown_event = threading.Event()
        self._preview_lock = threading.Lock()
        self._preview_procs: set[Any] = set()
        # Bind socket BEFORE spawning background worker thread so port-in-use OSError leaves zero orphan threads
        try:
            super().__init__(server_address, NaiwaRequestHandler)
        except Exception:
            shutdown_logging()
            raise
        self.jobs = JobManager(self.presets, self.storage, gpu_lock=self.gpu_lock, repo_root=self.repo_root)
        self.video_jobs = VideoJobManager(self.presets, self.storage, repo_root=self.repo_root)
        _log.info(
            "server started version=%s port=%d data_dir=%s platform=%s python=%s frozen=%s",
            APP_VERSION,
            self.server_port,
            self.storage.data_dir,
            platform.platform(),
            platform.python_version(),
            is_frozen(),
        )

    def server_close(self) -> None:
        super().server_close()
        shutdown_logging()

    def _make_preview_proc_register(self) -> Callable[[Any | None], None]:
        last: list[Any] = [None]

        def _reg(proc: Any | None) -> None:
            with self._preview_lock:
                if last[0] is not None:
                    self._preview_procs.discard(last[0])
                    last[0] = None
                if proc is not None:
                    self._preview_procs.add(proc)
                    last[0] = proc
                    if self._shutdown_event.is_set():
                        try:
                            JobManager._terminate_proc(proc)
                        except OSError:
                            pass

        return _reg

    def shutdown_workers(self, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + max(0.2, timeout)
        self._shutdown_event.set()
        with self._preview_lock:
            preview_procs = list(self._preview_procs)
        for proc in preview_procs:
            try:
                JobManager._terminate_proc(proc)
            except OSError:
                pass
        self.jobs.shutdown(timeout=max(0.2, deadline - time.monotonic()))
        self.video_jobs.shutdown(timeout=max(0.2, deadline - time.monotonic()))
        self.setup_runner.shutdown(timeout=max(0.2, deadline - time.monotonic()))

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
        try:
            self.connection.settimeout(15)
        except OSError:
            pass

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if self.server._shutdown_event.is_set():
            self.send_header("Connection", "close")
            self.close_connection = True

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
        ]
        if extra_secrets:
            for s in extra_secrets:
                sc = str(s or "").strip()
                if sc:
                    secrets.append(sc)
        cleaned = _scrub_obj_secrets(payload, secrets)
        raw = json.dumps(cleaned, ensure_ascii=False).encode("utf-8")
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
        if (self.headers.get("Transfer-Encoding") or "").strip().lower() == "chunked":
            raise ValueError("暂不支持 chunked 分块请求体")
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return {}
        try:
            length = int(raw_len.strip())
        except ValueError as exc:
            raise ValueError("请求头 Content-Length 必须是非负整数") from exc
        if length < 0:
            raise ValueError("请求头 Content-Length 不能为负数")
        if length == 0:
            return {}
        if length > 20 * 1024 * 1024:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("请求体不是合法的 UTF-8 JSON 格式") from exc
        if not isinstance(data, dict):
            raise ValueError("请求格式必须是 JSON 对象")
        return data

    def _stream_file_range(self, target: Path, start: int, end: int) -> None:
        remaining = end - start + 1
        try:
            with open(target, "rb") as fh:
                if start > 0:
                    fh.seek(start)
                while remaining > 0:
                    chunk = fh.read(min(_FILE_STREAM_CHUNK_BYTES, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            self.close_connection = True

    def _serve_file(self, base_dir: Path, rel_path: str, head_only: bool = False, is_private: bool = False) -> None:
        # Normalize backslashes BEFORE stripping leading slashes so Windows UNC (%5C%5Chost%5Cshare) can NEVER reach resolve()
        clean = urllib.parse.unquote(rel_path).replace("\\", "/").lstrip("/")
        parts = clean.split("/") if clean else []
        if (
            not clean
            or ".." in parts
            or "\x00" in clean
            or Path(clean).is_absolute()
            or (parts and ":" in parts[0])
        ):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "非法路径访问"}, head_only=head_only)
            return
        try:
            target = (base_dir / clean).resolve()
        except (ValueError, OSError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效路径"}, head_only=head_only)
            return
        if not target.is_relative_to(base_dir) or not target.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"}, head_only=head_only)
            return

        ext = target.suffix.lower()
        ctype = EXPLICIT_MIME_MAP.get(ext) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        file_size = target.stat().st_size
        if is_private:
            cache = "private, max-age=3600"
        elif base_dir == self.server.web_root and not clean.startswith("vendor/"):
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
                        suffix = int(end_s)
                        if suffix <= 0 or file_size == 0:
                            valid_range = False
                        else:
                            start = max(0, file_size - suffix)
                            end = file_size - 1
                    elif start_s != "" and end_s == "":
                        start = int(start_s)
                        end = file_size - 1
                    elif start_s != "" and end_s != "":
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
                    self._stream_file_range(target, start, end)
                return

        self.send_response(HTTPStatus.OK)
        self._send_security_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(file_size))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if not head_only and file_size > 0:
            self._stream_file_range(target, 0, file_size - 1)

    def _verify_host_header(self, head_only: bool = False) -> bool:
        host = (self.headers.get("Host") or "").strip()
        if not host:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "缺少 Host 请求头"}, head_only=head_only)
            return False
        try:
            parsed = urllib.parse.urlsplit(f"//{host}")
            port = parsed.port
        except ValueError:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "非法的 Host 请求头"}, head_only=head_only)
            return False
        if (
            parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "非法的 Host 请求头"}, head_only=head_only)
            return False
        if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "仅允许本机回环地址访问"}, head_only=head_only)
            return False
        if port is not None and port != self.server.server_port:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Host 端口与当前服务端口不匹配"}, head_only=head_only)
            return False
        return True

    def _verify_local_origin(self) -> bool:
        if not self._verify_host_header():
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            try:
                parsed = urllib.parse.urlparse(origin)
                port = parsed.port
            except ValueError:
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
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "拒绝跨站或跨端口写操作请求"})
                return False
        sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_site and sec_site not in ("same-origin", "none"):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "拒绝跨站写操作请求"})
            return False
        return True

    def _decode_segment(self, raw: str) -> str | None:
        seg = urllib.parse.unquote(raw).strip("/")
        if not seg or "/" in seg or "\x00" in seg:
            return None
        return seg

    def _handle_get_or_head(self, head_only: bool = False) -> None:
        if not self._verify_host_header(head_only=head_only):
            return
        try:
            parsed = urllib.parse.urlparse(self.path)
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
                )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "presets": self.server.presets.to_public_dict(),
                        "customCharacters": self.server.storage.list_custom_characters(),
                        "sessions": self.server.storage.list_sessions(),
                        "settings": settings,
                        "environment": env_info,
                        "activeJobs": self.server.jobs.list_active_jobs(),
                        "activeVideoJobs": self.server.video_jobs.list_active_jobs(),
                    },
                    head_only=head_only,
                )
                return

            if path == "/api/setup/inspect":
                env_info = inspect_environment(
                    self.server.repo_root,
                    self.server.storage.get_internal_settings(),
                    data_dir=self.server.storage.data_dir,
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
                resolved_media = self.server.storage.resolve_media_url(path.lstrip("/"))
                if resolved_media is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"}, head_only=head_only)
                    return
                rel_media = resolved_media.relative_to(self.server.storage.data_dir).as_posix()
                self._serve_file(self.server.storage.data_dir, rel_media, head_only=head_only, is_private=True)
                return
            self._serve_file(self.server.web_root, path, head_only=head_only)
        except Exception as exc:
            _log.exception("Unhandled %s error on %s", "HEAD" if head_only else "GET", self.path)
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)}, head_only=head_only)

    def do_GET(self) -> None:  # noqa: N802
        self._handle_get_or_head(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle_get_or_head(head_only=True)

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
        "/api/setup/parse-import": "_post_setup_parse_import",
        "/api/setup/install-local": "_post_setup_install_local",
        "/api/setup/install-ffmpeg": "_post_setup_install_ffmpeg",
        "/api/setup/install-cancel": "_post_setup_install_cancel",
    }

    _POST_PATTERN_ROUTES: tuple[tuple[Callable[[str], bool], str], ...] = (
        (lambda p: p.startswith("/api/jobs/") and p.endswith("/cancel"), "_post_job_cancel"),
        (lambda p: p.startswith("/api/works/") and p.endswith("/star"), "_post_work_star"),
        (lambda p: p.startswith("/api/works/") and p.endswith("/caption-preview"), "_post_work_caption_preview"),
        (lambda p: p.startswith("/api/works/") and p.endswith("/caption"), "_post_work_caption"),
    )

    def _post_upload_style_ref(self, path: str) -> None:
        ctype = (self.headers.get("Content-Type") or "").strip()
        if "multipart/form-data" in ctype.lower():
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw_len.strip())
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的上传大小请求头"})
                return
            if length <= 0 or length > 20 * 1024 * 1024:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "上传文件大小超出限制"})
                return
            raw_body = self.rfile.read(length)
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
        b64_data = str(body.get("dataUrl") or "")
        if "," in b64_data:
            b64_data = b64_data.split(",", 1)[1]
        try:
            raw_bytes = base64.b64decode(b64_data, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("上传图片数据格式无效") from exc
        saved = self.server.storage.save_uploaded_style_ref(str(body.get("filename") or "ref.png"), raw_bytes)
        self._send_json(HTTPStatus.OK, saved)

    def _post_generate(self, path: str, body: dict[str, Any]) -> None:
        job = self.server.jobs.submit_generation(body)
        self._send_json(HTTPStatus.ACCEPTED, job)

    def _post_video_generate(self, path: str, body: dict[str, Any]) -> None:
        job = self.server.video_jobs.submit_video_generation(body)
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
        )
        if ffmpeg_exe is None:
            raise ValueError("尚未安装本地 FFmpeg 工具，请先在「设置」中一键安装 FFmpeg 后再截取 GIF")

        gif_name = f"clip_{int(time.time())}_{uuid.uuid4().hex[:8]}.gif"
        dst_gif = self.server.storage.outputs_dir / gif_name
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
        try:
            clip_mp4_to_gif(
                src_mp4,
                dst_gif,
                start_sec=start_sec,
                end_sec=end_sec,
                ffmpeg_path=ffmpeg_exe,
                fps=fps,
                width=width,
                max_mb=max_mb,
            )
            gif_url = f"data/outputs/{gif_name}"
            target_field = "captionedGif" if used_captioned else "gif"
            updated = self.server.storage.update_work_media_fields(
                work_id,
                {target_field: gif_url, "gifClipWindow": clip_meta},
                expected_fields=expected_fields,
            )
        except WorkStateConflictError as exc:
            dst_gif.unlink(missing_ok=True)
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            return
        except Exception:
            dst_gif.unlink(missing_ok=True)
            raise
        if updated is None:
            dst_gif.unlink(missing_ok=True)
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "作品在保存期间已被删除"})
            return
        self._send_json(
            HTTPStatus.OK,
            {"gif": gif_url, "item": updated, "bytesSize": dst_gif.stat().st_size},
        )

    def _post_job_cancel(self, path: str, body: dict[str, Any]) -> None:
        job_id = self._decode_segment(path[len("/api/jobs/") : -len("/cancel")])
        ok = False
        if job_id:
            ok = self.server.jobs.cancel_job(job_id) or self.server.video_jobs.cancel_job(job_id)
        self._send_json(HTTPStatus.OK, {"cancelled": ok})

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
        self.server.jobs.cancel_jobs_for_works(ids)
        self.server.video_jobs.cancel_jobs_for_works(ids)
        count, removed_runs = self.server.storage.delete_works(ids)
        for rid in removed_runs:
            self.server.jobs.cancel_jobs_for_run(rid)
            self.server.video_jobs.cancel_jobs_for_run(rid)
        self._send_json(HTTPStatus.OK, {"deleted": count, "sessions": self.server.storage.list_sessions()})

    def _post_works_batch_caption(self, path: str, body: dict[str, Any]) -> None:
        ids = _parse_str_list(body.get("workIds"), "workIds")
        cap_style = _parse_optional_str(body.get("captionStyle"), "captionStyle", "none") or "none"
        cap_text = _parse_optional_str(body.get("captionText"), "captionText", "")
        items = self.server.storage.batch_apply_work_caption(
            ids,
            style=cap_style,
            text=cap_text,
            caption_config=body.get("captionConfig"),
        )
        self._send_json(HTTPStatus.OK, {"updated": len(items), "items": items})

    def _post_works_export_zip(self, path: str, body: dict[str, Any]) -> None:
        ids = _parse_str_list(body.get("workIds"), "workIds")
        zip_path = self.server.storage.build_works_zip_file(ids)
        try:
            file_size = zip_path.stat().st_size
            self.send_response(HTTPStatus.OK)
            self._send_security_headers()
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(file_size))
            self.send_header("Content-Disposition", 'attachment; filename="naiwa-studio-pack.zip"')
            self.end_headers()
            if file_size > 0:
                self._stream_file_range(zip_path, 0, file_size - 1)
        finally:
            zip_path.unlink(missing_ok=True)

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
        cap_text = _parse_optional_str(body.get("captionText"), "captionText", "")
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
        cap_text = _parse_optional_str(body.get("captionText"), "captionText", "")
        item = self.server.storage.apply_work_caption(
            work_id,
            style=cap_style,
            text=cap_text,
            caption_config=body.get("captionConfig"),
        )
        if not item:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该作品"})
            return
        self._send_json(HTTPStatus.OK, item)

    def _post_custom_char_preview(self, path: str, body: dict[str, Any]) -> None:
        raw_input = str(body.get("name") or "").strip()
        raw_name = raw_input.removeprefix("奶").strip()
        trait = str(body.get("trait") or "").strip()
        base_id = str(body.get("baseCharId") or "naiwa").strip()
        channel = str(body.get("channel") or self.server.storage.get_internal_settings().get("channel") or "local_qwen").strip()
        if channel not in VALID_CHANNELS:
            raise ValueError(f"不支持的生图通道：{channel}")
        if not raw_name or not trait or "\x00" in raw_name or "\x00" in trait:
            raise ValueError("请填写有效的角色名与外貌特征")
        if len(raw_name) > 20 or len(trait) > 300:
            raise ValueError("角色名不超过 20 字，特征描述不超过 300 字")
        full_name = f"奶{raw_name}"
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
            preview_path.unlink(missing_ok=True)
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
            preview_path.unlink(missing_ok=True)
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
            return
        except Exception:
            preview_path.unlink(missing_ok=True)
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
        name = str(body.get("name") or "").strip()
        trait = str(body.get("trait") or "").strip()
        base_id = str(body.get("baseCharId") or "naiwa").strip()
        preview_url = str(body.get("previewUrl") or "").strip().lstrip("/")
        clean_stem = name.removeprefix("奶").strip()
        if (
            not name
            or not clean_stem
            or not trait
            or any(ch in name for ch in ("\x00", "\r", "\n"))
            or any(ch in trait for ch in ("\x00",))
            or len(name) > 24
            or len(trait) > 300
        ):
            raise ValueError("角色名或特征描述不合法")
        if not preview_url.startswith("data/tmp/cc_prev_"):
            raise ValueError("无效的角色预览地址")
        preview_path = self.server.storage.resolve_media_url(preview_url)
        if not preview_path:
            raise ValueError("缺少有效的角色三视图预览")
        char_rec = self.server.storage.save_custom_character(name, trait, base_id, preview_path)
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
        )
        self._send_json(HTTPStatus.OK, env_info)

    def _post_setup_parse_import(self, path: str, body: dict[str, Any]) -> None:
        raw_text = body.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise ValueError("请粘贴需要导入的配置文本（支持 cURL / Cherry Studio / ChatBox / NextChat / .env）")
        if len(raw_text) > 32768:
            raise ValueError("导入文本过长（上限 32 KB）")
        parsed = parse_cloud_import_text(raw_text)
        raw_json = json.dumps(parsed, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            HTTPStatus.OK,
            "application/json; charset=utf-8",
            raw_json,
            {"Cache-Control": "no-store"},
        )

    def _post_setup_test_cloud(self, path: str, body: dict[str, Any]) -> None:
        for skey in ("cloud_api_base", "cloud_model", "cloud_api_key", "cloud_protocol", "cloud_auth_mode"):
            if skey in body and body[skey] is not None and not isinstance(body[skey], str):
                raise ValueError("参数格式错误：云端接口配置项必须是字符串")
        for bkey in ("cloud_exact_url", "allow_private_cloud_relay"):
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
        from app.cloud_http import is_cloud_key_optional
        from app.cloud_import import sanitize_api_key
        from app.storage import VALID_AUTH_MODES, VALID_CLOUD_PROTOCOLS, VALID_KEY_POOL_MODES

        if not req_base:
            raise ValueError("请先填写云端接口地址（Base URL）")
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
        key_opt = is_cloud_key_optional(req_base, req_model, req_proto, req_auth)
        if not req_key or req_key.startswith("****"):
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
            )
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, extra_secrets=[req_key] if req_key else None)
            return
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"测试云端连通失败：{exc}"}, extra_secrets=[req_key] if req_key else None)
            return
        self._send_json(HTTPStatus.OK, res_cloud, extra_secrets=[req_key] if req_key else None)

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
        for bkey in ("video_exact_url", "allow_private_cloud_relay"):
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
        from app.cloud_http import is_video_key_optional
        from app.cloud_import import sanitize_api_key
        from app.storage import VALID_AUTH_MODES, VALID_KEY_POOL_MODES, VALID_VIDEO_DIALECTS

        valid_vprovs = {
            str(p.get("id") or "") for p in (self.server.presets.video_models.get("providers") or []) if p.get("id")
        }
        if not req_base:
            raise ValueError("请先填写视频接口地址（Base URL）")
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
        if not req_key or req_key.startswith("****"):
            if is_video_key_optional(req_auth) and not _same_cloud_credential_scope(saved_base, req_base):
                req_key = ""
            elif _same_cloud_credential_scope(saved_base, req_base):
                req_key = str(internal.get("video_api_key") or "").strip()
            elif is_video_key_optional(req_auth):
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
        try:
            res_video = test_video_connection(
                {
                    "video_provider": req_provider,
                    "video_api_base": req_base,
                    "video_api_key": req_key,
                    "video_model": req_model,
                    "video_dialect": req_dialect,
                    "video_auth_mode": req_auth,
                    "video_key_pool_mode": req_pool,
                    "video_exact_url": req_exact,
                    "allow_private_cloud_relay": req_allow_lan,
                },
                catalog=self.server.presets.video_models,
            )
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, extra_secrets=[req_key] if req_key else None)
            return
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"测试视频连通失败：{exc}"}, extra_secrets=[req_key] if req_key else None)
            return
        self._send_json(HTTPStatus.OK, res_video, extra_secrets=[req_key] if req_key else None)

    def _post_setup_install_ffmpeg(self, path: str, body: dict[str, Any]) -> None:
        install_dir = str(body.get("installDir") or "").strip() or None
        st = self.server.setup_runner.start_ffmpeg(
            install_dir=install_dir,
            data_dir=self.server.storage.data_dir,
        )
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

        env_snap = inspect_environment(self.server.repo_root, eff_settings, data_dir=self.server.storage.data_dir)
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
        raw_install_dir = str(body.get("installDir") or "").strip()

        if target_engine == "sdcpp":
            install_base = (
                normalize_qil_path_input(raw_install_dir)
                or str(env_snap.get("recommended_install_dir") or "").strip()
            )
            existing_sd_str = str(env_snap.get("sdcpp_path") or "").strip()
            existing_sd = Path(existing_sd_str) if existing_sd_str and Path(existing_sd_str).is_file() else None
            sd_models_snap = env_snap.get("sdcpp_models") or {}
            models_dir_arg = (
                str(body.get("modelsDir") or "").strip()
                or str(sd_models_snap.get("models_dir") or "").strip()
                or None
            )
            st = self.server.setup_runner.start_sdcpp(
                install_dir=install_base,
                models_dir=models_dir_arg,
                source=source,
                speed=speed,
                existing_sdcpp=existing_sd,
                existing_models=sd_models_snap,
            )
            self._send_json(HTTPStatus.ACCEPTED, st)
            return

        qil = find_qil_executable(eff_settings.get("local_qil_path"))
        if not qil:
            raise ValueError("尚未定位到本机 qil.exe，请先安装或指定 qil.exe 路径，或切换为低显存兼容引擎安装")
        # Accept either unified installDir (puts BOTH runtime & models on non-C drive!) or explicit modelsDir/runtimeDir
        if raw_install_dir:
            base_p = Path(normalize_qil_path_input(raw_install_dir))
            models_dir = str(base_p / "models")
            # Reuse existing runtime dir if ComfyUI/deps already exist there; otherwise keep runtime off C: drive too!
            existing_rt = str((env_snap.get("qil_doctor") or {}).get("runtime_dir") or "").strip()
            runtime_dir = (
                existing_rt
                if existing_rt and (Path(existing_rt) / "ComfyUI" / "main.py").is_file()
                else str(base_p / "runtime")
            )
        else:
            models_dir = str(body.get("modelsDir") or env_snap.get("recommended_models_dir") or "").strip()
            runtime_dir = str(body.get("runtimeDir") or env_snap.get("recommended_runtime_dir") or "").strip()
        st = self.server.setup_runner.start(
            qil,
            models_dir=models_dir,
            runtime_dir=runtime_dir or None,
            source=source,
            speed=speed,
        )
        self._send_json(HTTPStatus.ACCEPTED, st)

    def _post_setup_install_cancel(self, path: str, body: dict[str, Any]) -> None:
        ok = self.server.setup_runner.cancel()
        self._send_json(HTTPStatus.OK, {"cancelled": ok, "status": self.server.setup_runner.get_status()})

    def do_POST(self) -> None:  # noqa: N802
        if not self._verify_local_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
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
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            _log.exception("Unhandled POST error on %s", path)
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_PUT(self) -> None:  # noqa: N802
        if not self._verify_local_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        try:
            if parsed.path == "/api/settings":
                body = self._read_json_body()
                updated = self.server.storage.update_settings(body)
                invalidate_environment_cache(self.server.repo_root, self.server.storage.data_dir)
                self._send_json(HTTPStatus.OK, updated)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "未知接口"})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._verify_local_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path.startswith("/api/works/"):
                work_id = self._decode_segment(path[len("/api/works/"):])
                if not work_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的作品编号"})
                    return
                self.server.jobs.cancel_jobs_for_works([work_id])
                self.server.video_jobs.cancel_jobs_for_works([work_id])
                count, removed_runs = self.server.storage.delete_works([work_id])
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
                self.server.jobs.cancel_jobs_for_run(rid)
                self.server.video_jobs.cancel_jobs_for_run(rid)
                outcome = self.server.storage.delete_run(sid, rid)
                if outcome == "not_found":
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
                with self.server.jobs._submit_lock, self.server.video_jobs._submit_lock:
                    drained_img = self.server.jobs.wait_for_jobs_for_char(cid, timeout=3.0)
                    drained_vid = self.server.video_jobs.wait_for_jobs_for_char(cid, timeout=3.0)
                    if not (drained_img and drained_vid):
                        self._send_json(
                            HTTPStatus.CONFLICT,
                            {"error": "该角色仍有生图或视频任务正在收尾退出，请稍后再试删除"},
                        )
                        return
                    ok = self.server.storage.delete_custom_character(cid)
                if not ok:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该自创角色"})
                    return
                self._send_json(HTTPStatus.OK, {"deleted": True, "customCharacters": self.server.storage.list_custom_characters()})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "未知接口"})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    repo_root: Path | None = None,
    data_dir: Path | None = None,
) -> NaiwaServer:
    root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
    return NaiwaServer((host, port), repo_root=root, data_dir=data_dir)
