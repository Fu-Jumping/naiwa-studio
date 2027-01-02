"""Real multi-reference image generation backends for Naiwa Studio V2.

Supports two production channels:
1. `local_qwen`: Local Qwen-Image-2.1 via `qil.exe edit` (8 GB+ NVIDIA) or `sd-cli.exe`
   (4–6 GB / AMD / Intel Vulkan) with Blank-Canvas-First support, non-blocking stdout
   reader thread, hard deadline + instant cancel, VRAM aux-ref scaling, capped monotonic
   progress, and 1-time transient cold-start retry.
2. `cloud_ref`: Cloud multi-image edit API (OpenAI `/images/edits` multipart upload) with
   URL normalization, SSRF/size/pixel-bomb download guards, and zero API key leakage.
"""

from __future__ import annotations

import base64
import binascii
import codecs
import contextlib
import hashlib
import inspect
import io
import ipaddress
import json
import logging
import math
import os
import platform
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import requests
from PIL import Image, ImageChops, ImageOps

from app import cloud_http, cloud_image_profiles as cip, cloud_media, cloud_parsers
from app.logging_setup import redact_text, register_secret
from app.presets_loader import PresetBundle
from app.process_registry import get_global_process_registry, terminate_process_tree
from app.prompt_compiler import CompiledTask, compile_cloud_instruction, compile_local_lora_instruction
from app.setup_manager import (
    _probe_comfyui,
    collect_sdcpp_model_search_dirs,
    compute_recommended_sdcpp_vram_gb,
    find_qil_executable,
    find_sdcpp_executable,
    inspect_sdcpp_models,
)

ProgressCallback = Callable[[int, int, str], None]
_log = logging.getLogger("naiwa.backends")
ProcRegisterCallback = Callable[[subprocess.Popen[Any] | None], None]

if os.name == "nt":
    import ctypes
    import ctypes.wintypes as _wintypes
    import msvcrt as _msvcrt

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _PEEK_NAMED_PIPE = _KERNEL32.PeekNamedPipe
    _PEEK_NAMED_PIPE.argtypes = [
        _wintypes.HANDLE,
        ctypes.c_void_p,
        _wintypes.DWORD,
        ctypes.POINTER(_wintypes.DWORD),
        ctypes.POINTER(_wintypes.DWORD),
        ctypes.POINTER(_wintypes.DWORD),
    ]
    _PEEK_NAMED_PIPE.restype = _wintypes.BOOL
else:
    _PEEK_NAMED_PIPE = None

STEP_RE = re.compile(
    r"(?:(?:step|steps|采样|进度)\s*[:：]?\s*(\d+)\s*/\s*(\d+)|(\d+)\s*/\s*(\d+)\s*\[[^\]]*(?:it/s|s/it))",
    re.IGNORECASE,
)
SDCPP_STEP_RE = re.compile(r"(\d+)\s*/\s*(\d+)\s*-\s*[0-9.]+\s*(?:s/it|it/s)", re.IGNORECASE)
PCT_RE = re.compile(r"(\d{1,3})\s*%\s*\|")
TURBO_8STEP_SIGMAS = "1.0,0.978453,0.95418,0.926626,0.89508,0.845148,0.704534,0.414568,0.0"

MAX_CLOUD_IMAGE_BYTES = 30 * 1024 * 1024  # 30 MB
MAX_CLOUD_B64_CHARS = 45 * 1024 * 1024
MAX_CLOUD_PIXELS = 25_000_000
MAX_CLOUD_AXIS = 10_000
# Characters whose signature facial features sit cleanly on the front pose (center turnaround pose is near-profile)
FRONT_REF_PREFERRED_CHAR_IDS: frozenset[str] = frozenset({"naigou", "naifen"})
# Characters that benefit from a cropped high-detail square front portrait even in single-person vertical frames
PORTRAIT_FRONT_REF_CHAR_IDS: frozenset[str] = frozenset({"naifen", "naigou"})


def _use_single_pose_char_ref(task: CompiledTask, char_id: str) -> bool:
    """Decide whether a character's 3-view sheet should be cropped down to one pose before generation.

    Scene canvases always use one pose: with the full turnaround sheet, Qwen-Image-2.1 painted 2-3 copies of
    the same character in about a quarter of single-character portrait scenes. Pure-white stickers keep the
    previous rule (crop only for landscape / group canvases or front-preferred characters).
    """
    if task.reference_strategy != "solid_white_canvas":
        return True
    landscape_or_group = (task.canvas_size[0] >= task.canvas_size[1]) or (len(task.target_char_ids) >= 2)
    return landscape_or_group or char_id in PORTRAIT_FRONT_REF_CHAR_IDS
_VULKAN_DEVICE_RE = re.compile(
    r"ggml_vulkan:\s*(\d+)\s*=\s*([^|]+)\|([^\r\n]+)",
    re.IGNORECASE,
)
_BACKEND_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_SDCPP_BACKEND_CACHE: dict[tuple[str, int], str | None] = {}
_SDCPP_BACKEND_CACHE_LOCK = threading.Lock()
_SDCPP_PHASE_RANK: dict[str, int] = {
    "loading": 0,
    "vae_encode": 1,
    "encoding": 2,
    "sampling": 3,
    "vae_decode": 4,
}


def check_sdcpp_vram_preflight(
    vram_budget_gb: float,
    total_input_images: int,
    char_count: int = 1,
) -> str | None:
    """Return a plain-Chinese error message when low-VRAM sd-cli input image count exceeds safe limits."""
    budget = float(vram_budget_gb or 0.0)
    total = int(total_input_images or 0)
    chars = max(1, int(char_count or 1))
    if budget <= 3.5 and total >= 5:
        return (
            f"当前低显存上限（{budget:g} GB）无法承载 {total} 张参考图同框（{chars} 位角色，极易超出显存预算直接失败）。"
            "请减少角色数量、移除风格参考板，或改用「套图」模式逐张生成；也可切换云端接口。"
        )
    if budget <= 4.5 and total >= 6:
        return (
            f"当前低显存上限（{budget:g} GB）下 {total} 张参考图同框（{chars} 位角色）极易爆显存或严重卡慢。"
            "请减少角色数量、改用「套图」模式逐张生成，或将显存上限调至 5–6 GB / 切换云端接口。"
        )
    return None


def check_sdcpp_vram_advisory(
    vram_budget_gb: float,
    total_input_images: int,
    char_count: int = 1,
) -> dict[str, str] | None:
    """Return a non-blocking slow-generation advisory for 5–6 GB VRAM with 6+ input images."""
    budget = float(vram_budget_gb or 0.0)
    total = int(total_input_images or 0)
    chars = max(1, int(char_count or 1))
    if 4.5 < budget <= 6.5 and total >= 6:
        return {
            "type": "vram_slow_advisory",
            "message": (
                f"当前低显存上限（{budget:g} GB）下 {chars} 人同框（共 {total} 张参考图）显存较吃紧，"
                "单张预计耗时 10–12 分钟；建议改用「套图」逐张生成或减少至 2–3 人同框。"
            ),
        }
    return None


def _parse_preferred_vulkan_backend(device_output: str) -> str | None:
    """Pick the best Vulkan device index favoring discrete GPUs with bf16 & matrix cores."""
    candidates: list[tuple[tuple[int, int, int, int, int], str]] = []
    for match in _VULKAN_DEVICE_RE.finditer(device_output or ""):
        idx = int(match.group(1))
        name_low = match.group(2).strip().lower()
        meta = match.group(3).lower()
        m_uma = re.search(r"\buma\s*:\s*([01])", meta)
        m_bf16 = re.search(r"\bbf16\s*:\s*([01])", meta)
        m_mc = re.search(r"\bmatrix\s+cores\s*:\s*([^|]+)", meta)
        uma_val = int(m_uma.group(1)) if m_uma else 1
        bf16_val = int(m_bf16.group(1)) if m_bf16 else 0
        mc_val = m_mc.group(1).strip() if m_mc else "none"
        discrete_vendor = int(
            any(tok in name_low for tok in ("nvidia", "geforce", "rtx", "gtx", "amd", "radeon", "rx ", "arc"))
        )
        score = (
            1 if uma_val == 0 else 0,
            1 if bf16_val == 1 else 0,
            1 if mc_val and mc_val != "none" else 0,
            discrete_vendor,
            -idx,
        )
        candidates.append((score, f"Vulkan{idx}"))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _detect_sdcpp_preferred_vulkan_backend(sdcpp: Path) -> str | None:
    """Run `sd-cli --list-devices` (cached by path + mtime_ns) and pick the best Vulkan backend."""
    try:
        resolved = sdcpp.resolve()
        mtime_ns = resolved.stat().st_mtime_ns
    except OSError:
        return None
    cache_key = (str(resolved), mtime_ns)
    with _SDCPP_BACKEND_CACHE_LOCK:
        if cache_key in _SDCPP_BACKEND_CACHE:
            return _SDCPP_BACKEND_CACHE[cache_key]

    picked: str | None = None
    try:
        kwargs: dict[str, Any] = {}
        if platform.system() == "Windows":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            [str(resolved), "--list-devices"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            check=False,
            cwd=str(resolved.parent),
            **kwargs,
        )
        picked = _parse_preferred_vulkan_backend(res.stderr or "") or _parse_preferred_vulkan_backend(res.stdout or "")
    except (OSError, subprocess.TimeoutExpired):
        picked = None

    with _SDCPP_BACKEND_CACHE_LOCK:
        _SDCPP_BACKEND_CACHE[cache_key] = picked
    return picked


def _ensure_clean_rgb_png(output_path: Path) -> tuple[int, int]:
    """Normalize non-RGB PNG outputs (e.g. RGBA with faint alpha jitter) onto white RGB atomically."""
    with Image.open(output_path) as raw:
        size = raw.size
        if raw.mode == "RGB":
            return size
        clean = _composite_white_rgb(raw)
    tmp_out = output_path.with_name(f".{output_path.stem}_{uuid.uuid4().hex[:8]}.rgb.png")
    try:
        clean.save(tmp_out, "PNG")
        os.replace(tmp_out, output_path)
    finally:
        tmp_out.unlink(missing_ok=True)
    return clean.size


@dataclass
class GenerationResult:
    output_path: Path
    seed: int
    width: int
    height: int
    elapsed_sec: float
    channel_used: str
    reference_strategy: str
    warnings: list[str] | None = None
    trace_ids: dict[str, str] | None = None
    lora_used: dict[str, Any] | None = None


class CloudAPIError(RuntimeError):
    """Structured cloud failure retaining category, trace IDs, retryability, and billing flag."""

    def __init__(
        self,
        message: str,
        *,
        category: str = "relay",
        status_code: int = 0,
        trace_ids: dict[str, str] | None = None,
        retryable: bool = False,
        billed_or_submitted: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.status_code = int(status_code or 0)
        self.trace_ids = dict(trace_ids or {})
        self.retryable = bool(retryable)
        self.billed_or_submitted = bool(billed_or_submitted)
        self.retry_after = retry_after


def _composite_white_rgb(im: Image.Image) -> Image.Image:
    im = ImageOps.exif_transpose(im)
    if im.mode in ("I;16", "I;16L", "I;16B", "I;16N", "I"):
        trans_val = im.info.get("transparency")
        if isinstance(trans_val, (bytes, bytearray)) and len(trans_val) == 2:
            byte_order = "little" if im.mode == "I;16L" else (sys.byteorder if im.mode == "I;16N" else "big")
            trans_val = int.from_bytes(trans_val, byte_order)
        im_i = cloud_parsers.convert_int16_to_i(im)
        _lo, hi = im_i.getextrema()
        scale = (1.0 / 256.0) if hi > 255 else 1.0
        im_l = im_i.point(lambda v, sc=scale: v * sc).convert("L")
        if isinstance(trans_val, int) and not isinstance(trans_val, bool):
            pos = im_i.point(lambda v, tv=trans_val: v - tv).convert("L")
            neg = im_i.point(lambda v, tv=trans_val: tv - v).convert("L")
            alpha_mask = ImageChops.lighter(pos, neg).point(lambda d: 0 if d == 0 else 255)
            im_l = Image.composite(im_l, Image.new("L", im_l.size, 255), alpha_mask)
        im_l.info.pop("transparency", None)
        return im_l.convert("RGB")
    if im.mode == "F":
        return cloud_parsers.normalize_float_image_to_l(im).convert("RGB")
    if im.mode == "La":
        rgba = im.convert("LA").convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(bg, rgba).convert("RGB")
    if im.mode in ("RGBA", "LA", "PA", "RGBa") or "transparency" in im.info:
        rgba = im.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(bg, rgba).convert("RGB")
    return im.convert("RGB")


def _create_blank_canvas(tmp_dir: Path, size: tuple[int, int], color: tuple[int, int, int]) -> Path:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    canvas_path = tmp_dir / f"canvas_{size[0]}x{size[1]}_{uuid.uuid4().hex[:8]}.png"
    Image.new("RGB", size, color).save(canvas_path, "PNG")
    return canvas_path


def _prepare_scaled_ref(tmp_dir: Path, src_path: Path, max_long_edge: int) -> Path | None:
    """Downscale auxiliary reference images for 8 GB VRAM stability without touching <image1> canvas."""
    with Image.open(src_path) as raw:
        try:
            orientation = int(raw.getexif().get(0x0112, 1))
        except Exception:
            orientation = 1
        has_trns = "transparency" in raw.info
        im = _composite_white_rgb(raw)
        w, h = im.size
        if max(w, h) <= max_long_edge and raw.mode == "RGB" and not has_trns and orientation == 1:
            return None
        if max(w, h) > max_long_edge:
            im.thumbnail((max_long_edge, max_long_edge), Image.Resampling.LANCZOS)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        out = tmp_dir / f"ref_opt_{uuid.uuid4().hex[:8]}.png"
        im.save(out, "PNG")
        return out


def _prepare_style_texture_swatch(
    tmp_dir: Path,
    board_path: Path,
    canvas_size: tuple[int, int],
    max_long_edge: int,
) -> Path:
    """Crop style board into a non-matching aspect-ratio texture swatch for blank_canvas_first.

    Prevents a 3:4 style board from hijacking spatial attention on a 3:4 blank canvas (e.g. pond
    bleeding over an indoor desk), while preserving 100% of brushwork, paper grain, and color palette.
    """
    with Image.open(board_path) as raw:
        rgb = _composite_white_rgb(raw)
    w, h = rgb.size
    canvas_is_square = abs(canvas_size[0] - canvas_size[1]) <= max(16, int(min(canvas_size) * 0.05))
    if canvas_is_square:
        # Target 4:3 swatch so it differs from 1:1 canvas
        target_w = w
        target_h = min(h, max(64, int(w * 0.75)))
    else:
        # Target 1:1 center swatch so it never matches 3:4 / 2:3 / 9:16 / 16:9 canvas framing
        side = min(w, h)
        target_w = side
        target_h = side
    left = max(0, (w - target_w) // 2)
    top = max(0, (h - target_h) // 2)
    swatch = rgb.crop((left, top, left + target_w, top + target_h))
    swatch.thumbnail((max_long_edge, max_long_edge), Image.Resampling.LANCZOS)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    out = tmp_dir / f"style_swatch_{uuid.uuid4().hex[:8]}.png"
    swatch.save(out, "PNG")
    return out


def _find_valley_x(rgb: Image.Image, frac_lo: float, frac_hi: float) -> int:
    """Locate the cleanest pure-white vertical valley separating adjacent poses in a 3-view sheet."""
    w, h = rgb.size
    small_w = min(w, 384)
    scale = small_w / max(1, w)
    small_h = max(16, int(h * scale))
    sm = rgb.resize((small_w, small_h), Image.Resampling.BILINEAR)
    px = sm.load()
    y0, y1 = int(small_h * 0.08), int(small_h * 0.88)
    x_start = max(1, int(small_w * frac_lo))
    x_end = min(small_w - 1, int(small_w * frac_hi))

    col_scores: list[tuple[int, int]] = []
    for x in range(x_start, x_end):
        non_white = 0
        for y in range(y0, y1):
            r, g, b = px[x, y]
            if r < 236 or g < 236 or b < 236:
                non_white += 1
        col_scores.append((non_white, x))
    if not col_scores:
        return int(w * ((frac_lo + frac_hi) / 2.0))
    min_score = min(s for s, _ in col_scores)
    valleys = [x for s, x in col_scores if s <= min_score + 1]
    best_x = valleys[len(valleys) // 2] if valleys else int(small_w * ((frac_lo + frac_hi) / 2.0))
    return max(1, min(w - 1, int(best_x / scale)))


def _prepare_single_pose_char_ref(
    tmp_dir: Path,
    sheet_path: Path,
    max_long_edge: int,
    prefer_front: bool = False,
) -> Path | None:
    """Crop the center 45-degree 3/4 single character out of a 16:9 3-view sheet onto a clean square canvas.

    Prevents Qwen-Image-2.1 from cloning 3 side-by-side turnaround copies onto landscape (16:9/21:9/3:2/4:3)
    or multi-character group canvases while keeping face, belly, limbs, and tail 100% visible!
    When `prefer_front=True` and a sibling `front.png` exists, uses the front pose directly so characters
    whose signature facial features sit on the front (e.g. naigou's wide smiling mouth) never lose them
    to a near-profile turnaround crop.
    """
    if prefer_front and sheet_path.name == "sheet.png":
        sibling_front = sheet_path.parent / "front.png"
        if sibling_front.is_file():
            with Image.open(sibling_front) as raw_f:
                rgb_f = _composite_white_rgb(raw_f)
            side_f = min(max_long_edge, max(rgb_f.width, rgb_f.height))
            rgb_f.thumbnail((side_f, side_f), Image.Resampling.LANCZOS)
            square_f = Image.new("RGB", (side_f, side_f), (255, 255, 255))
            square_f.paste(rgb_f, ((side_f - rgb_f.width) // 2, (side_f - rgb_f.height) // 2))
            tmp_dir.mkdir(parents=True, exist_ok=True)
            out_f = tmp_dir / f"char_front_{uuid.uuid4().hex[:8]}.png"
            square_f.save(out_f, "PNG")
            return out_f

    with Image.open(sheet_path) as raw:
        rgb = _composite_white_rgb(raw)
    w, h = rgb.size
    if w <= int(h * 1.35):
        return _prepare_scaled_ref(tmp_dir, sheet_path, max_long_edge)

    left_x = _find_valley_x(rgb, 0.25, 0.42)
    right_x = _find_valley_x(rgb, 0.58, 0.76)
    if right_x <= left_x + int(w * 0.16):
        left_x, right_x = int(w * 0.33), int(w * 0.67)

    crop = rgb.crop((left_x, 0, right_x, h))
    # Trim excess pure-white padding around the center pose, then center in a clean white square
    inv = ImageOps.invert(crop.convert("L"))
    bbox = inv.point(lambda p: 255 if p > 18 else 0).getbbox()
    if bbox:
        pad_x = int((bbox[2] - bbox[0]) * 0.14)
        pad_y = int((bbox[3] - bbox[1]) * 0.14)
        crop = crop.crop((
            max(0, bbox[0] - pad_x),
            max(0, bbox[1] - pad_y),
            min(crop.width, bbox[2] + pad_x),
            min(crop.height, bbox[3] + pad_y),
        ))

    side = min(max_long_edge, max(crop.width, crop.height))
    crop.thumbnail((side, side), Image.Resampling.LANCZOS)
    square = Image.new("RGB", (side, side), (255, 255, 255))
    square.paste(crop, ((side - crop.width) // 2, (side - crop.height) // 2))
    tmp_dir.mkdir(parents=True, exist_ok=True)
    out = tmp_dir / f"char_3q_{uuid.uuid4().hex[:8]}.png"
    square.save(out, "PNG")
    return out


def _verify_output_png(path: Path) -> tuple[int, int] | None:
    if not path.is_file() or path.stat().st_size <= 0:
        return None
    try:
        with Image.open(path) as im:
            im.load()
            return im.size
    except Exception:
        return None


def _prepare_local_reference_inputs(
    task: CompiledTask,
    tmp_dir: Path,
    *,
    crop_user_style_ref: bool = False,
) -> tuple[list[Path], list[Path]]:
    """Prepare scaled/cropped local reference images and return `(image_inputs, temp_files_to_cleanup)`."""
    tmp_files: list[Path] = []
    image_inputs: list[Path] = []
    try:
        if task.reference_strategy == "direct_style_embed":
            raw_inputs = list(task.reference_images)
        else:
            tmp_canvas = _create_blank_canvas(tmp_dir, task.canvas_size, task.canvas_color)
            tmp_files.append(tmp_canvas)
            raw_inputs = [tmp_canvas, *task.reference_images]

        n_imgs = len(raw_inputs)
        # Tune auxiliary reference cap tightly for 8 GB / 4 GB / 6-image VRAM stability
        aux_cap = 320 if n_imgs >= 6 else (384 if n_imgs == 5 else (448 if n_imgs == 4 else (512 if n_imgs == 3 else 640)))
        board_swatch_cap = 288 if n_imgs >= 6 else (320 if n_imgs == 5 else 384)
        char_ref_count = len(task.target_char_ids)
        char_start_idx = 1
        style_board_idx = (
            char_start_idx + char_ref_count
            if (task.reference_strategy == "blank_canvas_first" and n_imgs > char_start_idx + char_ref_count)
            else -1
        )

        for idx, img_p in enumerate(raw_inputs):
            if idx == 0:
                image_inputs.append(img_p)
            elif idx == style_board_idx and (
                task.style_ref_is_board or (crop_user_style_ref and "style_ref" in task.slots_used)
            ):
                swatch = _prepare_style_texture_swatch(tmp_dir, img_p, task.canvas_size, board_swatch_cap)
                tmp_files.append(swatch)
                image_inputs.append(swatch)
            elif char_start_idx <= idx < char_start_idx + char_ref_count and _use_single_pose_char_ref(
                task, task.target_char_ids[idx - char_start_idx]
            ):
                char_id = task.target_char_ids[idx - char_start_idx]
                cropped = _prepare_single_pose_char_ref(
                    tmp_dir,
                    img_p,
                    aux_cap,
                    prefer_front=(char_id in FRONT_REF_PREFERRED_CHAR_IDS),
                )
                if cropped is not None:
                    tmp_files.append(cropped)
                    image_inputs.append(cropped)
                else:
                    image_inputs.append(img_p)
            else:
                scaled = _prepare_scaled_ref(tmp_dir, img_p, aux_cap)
                if scaled is not None:
                    tmp_files.append(scaled)
                    image_inputs.append(scaled)
                else:
                    image_inputs.append(img_p)
        return image_inputs, tmp_files
    except Exception:
        for tf in tmp_files:
            try:
                tf.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _release_comfyui_vram_if_running(endpoint: str) -> None:
    """Stop a live local ComfyUI server on `endpoint` before launching `sd-cli.exe` so VRAM is free."""
    clean_ep = (endpoint or "http://127.0.0.1:8188").strip() or "http://127.0.0.1:8188"
    if not cloud_http.is_loopback_host(clean_ep):
        return
    if not _probe_comfyui(clean_ep):
        return
    try:
        parsed = urllib.parse.urlparse(clean_ep)
        port = int(parsed.port) if parsed.port is not None else 8188
    except ValueError:
        port = 8188
    if platform.system() == "Windows":
        if not (1 <= port <= 65535):
            return
        pwsh = shutil.which("pwsh") or shutil.which("powershell")
        if pwsh:
            port_re = rf"(?:--port(?:\s+|=)){port}(?:\s|$)"
            if port == 8188:
                port_clause = f"($_.CommandLine -match '{port_re}' -or $_.CommandLine -notmatch '--port(?:\\s+|=)')"
            else:
                port_clause = f"$_.CommandLine -match '{port_re}'"
            ps_cmd = (
                "Get-CimInstance Win32_Process | "
                f"Where-Object {{ $_.ProcessId -ne $PID -and $_.Name -like 'python*' -and $_.CommandLine -match 'ComfyUI' -and {port_clause} }} | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            try:
                subprocess.run(
                    [pwsh, "-NoProfile", "-Command", ps_cmd],
                    capture_output=True,
                    timeout=5,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not _probe_comfyui(clean_ep):
            return
        time.sleep(0.25)


def _trim_subprocess_buf(buf: bytes, keep_bytes: int = 8192) -> bytes:
    """Keep trailing bytes of an oversized unterminated line without slicing inside a UTF-8 character."""
    if len(buf) <= keep_bytes:
        return buf
    tail = buf[-keep_bytes:]
    for skip in range(1, min(4, len(tail))):
        if not (0x80 <= tail[skip - 1] <= 0xBF):
            break
        # Incremental UTF-8 decode with final=False tolerates an incomplete multi-byte sequence at the tail end
        # while verifying that skipping `skip` leading continuation bytes restores valid UTF-8.
        probe = tail[skip : min(len(tail), skip + 256)]
        try:
            codecs.getincrementaldecoder("utf-8")(errors="strict").decode(probe, final=False)
            return tail[skip:]
        except UnicodeDecodeError:
            continue
    return tail


def _normalize_local_seed(seed: int | None) -> int:
    if seed is not None and not isinstance(seed, bool):
        try:
            return int(seed)
        except (TypeError, ValueError):
            pass
    return random.randint(100000, 999999999)


def _decode_subprocess_line(raw_line: bytes) -> str:
    """Decode one subprocess output line preferring UTF-8, falling back to Windows GB18030/GBK."""
    if not raw_line:
        return ""
    try:
        return raw_line.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        if os.name == "nt":
            for enc in ("gb18030", "gbk"):
                try:
                    return raw_line.decode(enc, errors="strict")
                except UnicodeDecodeError:
                    continue
        return raw_line.decode("utf-8", errors="replace")


def _pipe_bytes_available(fd: int) -> int | None:
    if os.name == "nt":
        if _PEEK_NAMED_PIPE is None:
            return None
        try:
            handle = _msvcrt.get_osfhandle(fd)
        except OSError:
            return None
        avail = _wintypes.DWORD(0)
        ok = _PEEK_NAMED_PIPE(_wintypes.HANDLE(handle), None, 0, None, ctypes.byref(avail), None)
        if not ok:
            return None
        return int(avail.value)
    import select

    try:
        if hasattr(select, "poll"):
            poller = select.poll()
            poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
            events = poller.poll(50)
            return 4096 if events else 0
        rlist, _, _ = select.select([fd], [], [], 0.05)
        return 4096 if rlist else 0
    except (OSError, ValueError):
        return None


def _terminate_subproc(proc: subprocess.Popen[Any]) -> None:
    terminate_process_tree(proc)


class LocalQwenBackend:
    """Calls local `qil.exe edit` (Qwen-Image-2.1) with non-blocking reader, hard timeout, and cold-start retry."""

    def __init__(self, settings: dict[str, Any], tmp_dir: Path, presets: PresetBundle | None = None) -> None:
        self.settings = settings
        self.tmp_dir = tmp_dir
        self.presets = presets

    def _require_qil(self) -> Path:
        qil = find_qil_executable(self.settings.get("local_qil_path"))
        if not qil:
            raise RuntimeError(
                "未在本机检测到本地千问生图程序（qil.exe）。请在「设置 → 生图引擎」指定程序路径，或切换至「云端接口」。"
            )
        return qil

    def _sanitize_error_tail(self, logs: list[str], qil_path: Path, rc: int) -> str:
        tail = " | ".join(logs[-4:]) if logs else f"exit={rc}"
        tail = tail.replace(str(qil_path), "qil.exe")
        return tail[:260]

    def _run_qil_command(
        self,
        qil: Path,
        cmd: list[str],
        output_path: Path,
        est_total_sec: float,
        timeout_sec: float = 900.0,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        proc_register: ProcRegisterCallback | None = None,
        zero_ref_lora: bool = False,
    ) -> tuple[int, int]:
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        last_tail = ""

        for attempt in range(2):
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消当前本地生图任务")

            output_path.unlink(missing_ok=True)
            attempt_t0 = time.monotonic()

            popen_kwargs: dict[str, Any] = {}
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                **popen_kwargs,
            )
            if not get_global_process_registry().register(proc, kind="local_qwen"):
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
                raise InterruptedError("软件正在关闭，已取消当前本地生图任务")

            stop_helpers = threading.Event()
            seen_explicit_step = threading.Event()
            prog_lock = threading.Lock()
            max_reported_pct = [0]
            step_base_pct = [0]
            collected_logs: list[str] = []
            reader_thread: threading.Thread | None = None
            hb_thread: threading.Thread | None = None
            timed_out = False

            def _emit_pct(pct: int, text: str, force: bool = False) -> None:
                if progress_cb is None:
                    return
                clamped = max(0, min(100, int(pct)))
                with prog_lock:
                    if not force and stop_helpers.is_set():
                        return
                    if not force and clamped < max_reported_pct[0]:
                        clamped = max_reported_pct[0]
                    else:
                        max_reported_pct[0] = clamped
                    progress_cb(clamped, 100, text)

            def _terminate_proc() -> None:
                terminate_process_tree(proc)

            def _reader_loop(read_fd: int) -> None:
                buf = b""
                try:
                    while True:
                        avail = _pipe_bytes_available(read_fd)
                        if avail is None:
                            break
                        if avail == 0:
                            if stop_helpers.is_set():
                                break
                            stop_helpers.wait(timeout=0.05)
                            continue
                        chunk = os.read(read_fd, min(4096, avail))
                        if not chunk:
                            break
                        buf += chunk
                        parts = re.split(rb"[\r\n]+", buf)
                        buf = parts[-1]
                        if len(buf) > 16384:
                            buf = _trim_subprocess_buf(buf, 8192)
                        for raw_line in parts[:-1]:
                            text_line = _decode_subprocess_line(raw_line).strip()
                            if not text_line:
                                continue
                            collected_logs.append(text_line[:400])
                            if len(collected_logs) > 60:
                                del collected_logs[:20]
                            m_step = STEP_RE.search(text_line)
                            m_pct = PCT_RE.search(text_line)
                            if m_step:
                                g1 = m_step.group(1) or m_step.group(3)
                                g2 = m_step.group(2) or m_step.group(4)
                                cur, tot = int(g1), max(1, int(g2))
                                if cur <= tot and 2 <= tot <= 100:
                                    if not seen_explicit_step.is_set():
                                        with prog_lock:
                                            step_base_pct[0] = min(30, max_reported_pct[0])
                                        seen_explicit_step.set()
                                    mapped = step_base_pct[0] + int((98 - step_base_pct[0]) * (cur / tot))
                                    _emit_pct(mapped, f"本地千问正在渲染（第 {cur}/{tot} 步）…")
                            elif m_pct:
                                raw_p = min(99, int(m_pct.group(1)))
                                if not seen_explicit_step.is_set():
                                    with prog_lock:
                                        step_base_pct[0] = min(30, max_reported_pct[0])
                                    seen_explicit_step.set()
                                mapped = step_base_pct[0] + int((98 - step_base_pct[0]) * (raw_p / 100.0))
                                _emit_pct(mapped, f"本地千问正在渲染（{raw_p}%）…")
                except OSError:
                    pass
                finally:
                    try:
                        os.close(read_fd)
                    except OSError:
                        pass
                    if buf:
                        tail_line = _decode_subprocess_line(buf).strip()
                        if tail_line:
                            collected_logs.append(tail_line[:400])

            try:
                if proc_register is not None:
                    try:
                        proc_register(proc)
                    except Exception:
                        pass

                assert proc.stdout is not None
                reader_fd = os.dup(proc.stdout.fileno())
                try:
                    reader_thread = threading.Thread(target=_reader_loop, args=(reader_fd,), daemon=True)
                    reader_thread.start()
                except Exception:
                    try:
                        os.close(reader_fd)
                    except OSError:
                        pass
                    reader_thread = None
                    raise

                if progress_cb is not None:
                    def _heartbeat() -> None:
                        while not stop_helpers.wait(timeout=1.5):
                            if proc.poll() is not None or seen_explicit_step.is_set():
                                continue
                            elapsed = max(1, int(time.monotonic() - attempt_t0))
                            # Asymptotic smooth progress capped at 88% when qil emits no step ticks
                            est_pct = min(88, max(3, int(88 * (1.0 - 1.0 / (1.0 + elapsed / (est_total_sec * 0.45))))))
                            phase = "正在装载模型与参考图" if elapsed < 12 else "本地千问正在渲染画面"
                            _emit_pct(est_pct, f"{phase}（已耗时 {elapsed} 秒）…")

                    hb_thread = threading.Thread(target=_heartbeat, daemon=True)
                    hb_thread.start()

                deadline = attempt_t0 + timeout_sec
                while True:
                    if cancel_event and cancel_event.is_set():
                        stop_helpers.set()
                        _terminate_proc()
                        break
                    if time.monotonic() > deadline:
                        timed_out = True
                        stop_helpers.set()
                        _terminate_proc()
                        break
                    try:
                        proc.wait(timeout=0.4)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                stop_helpers.set()
                if proc.poll() is None:
                    _terminate_proc()
                if hb_thread is not None:
                    hb_thread.join(timeout=1.0)
                # Drain reader briefly, then close stdout to prevent --keep-engine inherited-handle hang
                if reader_thread is not None:
                    reader_thread.join(timeout=1.5)
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
                get_global_process_registry().unregister(proc)
                if proc_register is not None:
                    try:
                        proc_register(None)
                    except Exception:
                        pass

            if cancel_event and cancel_event.is_set():
                output_path.unlink(missing_ok=True)
                raise InterruptedError("已取消当前本地生图任务")
            if timed_out:
                output_path.unlink(missing_ok=True)
                raise RuntimeError("本地千问生图超时，已中止当前进程")

            rc = proc.returncode if proc.returncode is not None else -1
            verified_size = _verify_output_png(output_path) if rc == 0 else None
            if verified_size is not None:
                _emit_pct(100, "渲染完成", force=True)
                return verified_size

            output_path.unlink(missing_ok=True)
            recent_blob = "\n".join(collected_logs[-20:]).lower()
            last_tail = self._sanitize_error_tail(collected_logs, qil, rc)
            _log.error(
                "qil command failed rc=%s attempt=%d tail:\n%s",
                rc,
                attempt + 1,
                "\n".join(collected_logs[-40:]).replace(str(qil), "qil.exe"),
            )
            is_transient_cold_start = attempt == 0 and (
                "hostbuf_file_reader_read" in recent_blob or "starting engine" in recent_blob
            )
            if is_transient_cold_start:
                if progress_cb:
                    progress_cb(5, 100, "本地引擎冷启动重试中…")
                if cancel_event is not None:
                    if cancel_event.wait(timeout=2.0):
                        raise InterruptedError("已取消当前本地生图任务")
                else:
                    time.sleep(2.0)
                continue
            raise RuntimeError(f"本地千问出图失败：{last_tail}")

        raise RuntimeError(f"本地千问出图失败：{last_tail}")

    def generate_image(
        self,
        task: CompiledTask,
        output_path: Path,
        quality: str = "turbo",
        seed: int | None = None,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        proc_register: ProcRegisterCallback | None = None,
        preserve_full_ref: bool = False,
    ) -> GenerationResult:
        qil = self._require_qil()
        use_seed = _normalize_local_seed(seed)
        if self.presets is not None:
            qil_preset = str(self.presets.get_quality(quality).get("qil_preset") or "draft")
        else:
            qil_preset = "draft" if quality == "turbo" else "standard"
        t0 = time.time()

        tmp_files: list[Path] = []
        image_inputs: list[Path] = []
        try:
            image_inputs, tmp_files = _prepare_local_reference_inputs(task, self.tmp_dir)
            n_imgs = len(image_inputs)

            output_path.parent.mkdir(parents=True, exist_ok=True)
            safe_instruction = str(task.instruction or "").replace("\x00", "")
            cmd = [str(qil), "edit", safe_instruction]
            for img_p in image_inputs:
                cmd.extend(["-i", str(img_p)])
            cmd.extend(["--preset", qil_preset, "--seed", str(use_seed), "--out", str(output_path), "--keep-engine"])

            if progress_cb:
                progress_cb(2, 100, "正在唤醒本地千问引擎并装载参考图…")

            est_sec = (100.0 if quality == "turbo" else 180.0) * (1.4 if n_imgs >= 3 else 1.0)
            w, h = self._run_qil_command(
                qil=qil,
                cmd=cmd,
                output_path=output_path,
                est_total_sec=est_sec,
                timeout_sec=900.0,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                proc_register=proc_register,
            )

            return GenerationResult(
                output_path=output_path,
                seed=use_seed,
                width=w,
                height=h,
                elapsed_sec=round(time.time() - t0, 1),
                channel_used="local_qwen",
                reference_strategy=task.reference_strategy,
            )
        finally:
            for tf in tmp_files:
                if tf.exists():
                    try:
                        tf.unlink(missing_ok=True)
                    except OSError:
                        pass

    def generate_custom_sheet(
        self,
        base_sheet_path: Path,
        prompt: str,
        output_path: Path,
        seed: int | None = None,
        cancel_event: threading.Event | None = None,
        proc_register: ProcRegisterCallback | None = None,
    ) -> Path:
        qil = self._require_qil()
        use_seed = _normalize_local_seed(seed)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        safe_prompt = str(prompt or "").replace("\x00", "")
        cmd = [
            str(qil), "edit", safe_prompt,
            "-i", str(base_sheet_path),
            "--preset", "draft",
            "--seed", str(use_seed),
            "--out", str(output_path),
            "--keep-engine",
        ]
        try:
            self._run_qil_command(
                qil=qil,
                cmd=cmd,
                output_path=output_path,
                est_total_sec=110.0,
                timeout_sec=360.0,
                cancel_event=cancel_event,
                proc_register=proc_register,
            )
        except Exception:
            output_path.unlink(missing_ok=True)
            raise
        return output_path


class LocalSDCppBackend:
    """Low-VRAM & cross-vendor GPU local Qwen-Image-2.1 runner using `stable-diffusion.cpp` (`sd-cli.exe`)."""

    def __init__(
        self,
        settings: dict[str, Any],
        tmp_dir: Path,
        presets: PresetBundle | None = None,
        env_info: dict[str, Any] | None = None,
    ) -> None:
        self.settings = settings
        self.tmp_dir = tmp_dir
        self.presets = presets
        self.env_info = env_info

    def _require_sdcpp_and_models(self) -> tuple[Path, dict[str, Any]]:
        sdcpp = find_sdcpp_executable(self.settings.get("local_sdcpp_path"))
        if not sdcpp:
            raise RuntimeError(
                "未在本机检测到低显存兼容引擎（sd-cli.exe）。请在「设置 → 生图引擎」一键安装或指定程序路径。"
            )
        qil_models_dir = ""
        if self.env_info and isinstance(self.env_info.get("qil_doctor"), dict):
            qil_models_dir = str(self.env_info["qil_doctor"].get("models_dir") or "").strip()
        search_dirs = collect_sdcpp_model_search_dirs(
            custom_models_dir=str(self.settings.get("local_sdcpp_models_dir") or "").strip() or None,
            qil_models_dir=qil_models_dir or None,
        )
        models = inspect_sdcpp_models(search_dirs)
        if not models.get("ready"):
            missing = "、".join(models.get("missing_items") or ["模型权重"])
            raise RuntimeError(
                f"低显存兼容引擎缺少以下模型权重：{missing}。请在「设置 → 生图引擎」点击「一键安装」补齐。"
            )
        return sdcpp, models

    @staticmethod
    def _select_dit_and_schedule(models: dict[str, Any], quality: str) -> tuple[str, int, str | None]:
        dit_turbo = str(models.get("dit_turbo_path") or "").strip()
        dit_base = str(models.get("dit_base_path") or "").strip()
        if quality == "turbo" and dit_turbo:
            return dit_turbo, 8, TURBO_8STEP_SIGMAS
        if quality == "base" and dit_base:
            return dit_base, 20, None
        if dit_turbo:
            return dit_turbo, 8, TURBO_8STEP_SIGMAS
        return dit_base, 20, None

    def _resolve_vram_budget_gb(self) -> float:
        override = str(self.settings.get("local_sdcpp_vram_gb") or "auto").strip()
        gpu: dict[str, Any] | None = None
        if self.env_info:
            gpu = self.env_info.get("primary_gpu") or self.env_info.get("gpu")
        if gpu is None and override == "auto":
            from app.setup_manager import _detect_gpu, _detect_non_nvidia_gpus

            nv = _detect_gpu()
            if nv.get("detected"):
                gpu = {**nv, "vendor": "nvidia"}
            else:
                others = _detect_non_nvidia_gpus()
                gpu = max(others, key=lambda g: (1 if g.get("vulkan_capable") else 0, g.get("vram_gb") or 0.0)) if others else None
        return compute_recommended_sdcpp_vram_gb(gpu, override=override)

    def _resolve_sdcpp_backend(self, sdcpp: Path) -> str | None:
        raw_override = str(
            self.settings.get("local_sdcpp_backend") or os.environ.get("NAIWA_SDCPP_BACKEND") or ""
        ).strip()
        if raw_override and raw_override.lower() != "auto" and _BACKEND_TOKEN_RE.fullmatch(raw_override):
            return raw_override
        return _detect_sdcpp_preferred_vulkan_backend(sdcpp)

    def _build_sdcpp_cmd(
        self,
        sdcpp: Path,
        dit_path: str,
        llm_path: str,
        vae_path: str,
        image_inputs: list[Path],
        prompt_file: Path,
        output_path: Path,
        width: int,
        height: int,
        steps: int,
        sigmas: str | None,
        seed: int,
        vram_budget_gb: float,
        backend: str | None = None,
        disable_prefix_cache: bool = False,
        lora_model_dir: Path | None = None,
        lora_apply_mode: str | None = None,
    ) -> list[str]:
        vram_arg = f"{vram_budget_gb:g}"
        cmd = [
            str(sdcpp),
            "--diffusion-model",
            dit_path,
            "--llm",
            llm_path,
            "--vae",
            vae_path,
            "--offload-to-cpu",
            "--vae-tiling",
            "--attn-type",
            "flash,vae=off",
            "--max-vram",
            vram_arg,
            "--cfg-scale",
            "1.0",
            "--sampling-method",
            "euler",
            "--steps",
            str(steps),
        ]
        if backend:
            cmd.extend(["--backend", backend])
        if lora_model_dir is not None:
            cmd.extend(["--lora-model-dir", str(lora_model_dir)])
            cmd.extend(["--lora-apply-mode", (lora_apply_mode or "forward")])
        if disable_prefix_cache:
            cmd.extend(["--model-args", "qwen_image_2_1_prefix_cache=0"])
        if sigmas:
            cmd.extend(["--sigmas", sigmas])
        for img_p in image_inputs:
            cmd.extend(["-r", str(img_p)])
        cmd.extend(
            [
                "-W",
                str(width),
                "-H",
                str(height),
                "-s",
                str(seed),
                "--prompt-file",
                str(prompt_file),
                "-o",
                str(output_path),
                "-v",
            ]
        )
        return cmd

    def _sanitize_error_tail(self, logs: list[str], sdcpp_path: Path, rc: int) -> str:
        tail = " | ".join(logs[-4:]) if logs else f"exit={rc}"
        tail = tail.replace(str(sdcpp_path), "sd-cli.exe")
        return tail[:260]

    def _run_sdcpp_command(
        self,
        sdcpp: Path,
        cmd: list[str],
        output_path: Path,
        est_total_sec: float,
        timeout_sec: float = 1200.0,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        proc_register: ProcRegisterCallback | None = None,
        zero_ref_lora: bool = False,
    ) -> tuple[int, int]:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("已取消当前本地生图任务")

        output_path.unlink(missing_ok=True)
        attempt_t0 = time.monotonic()
        popen_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=str(sdcpp.parent),
            **popen_kwargs,
        )
        if not get_global_process_registry().register(proc, kind="local_sdcpp"):
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            raise InterruptedError("软件正在关闭，已取消当前本地生图任务")

        stop_helpers = threading.Event()
        drain_done = threading.Event()
        seen_sampling_step = threading.Event()
        prog_lock = threading.Lock()
        max_reported_pct = [0]
        phase_state = ["loading"]
        phase_label = ["正在装载低显存模型与角色增强补丁" if zero_ref_lora else "正在装载低显存模型与参考图"]
        last_reader_emit_t = [0.0]
        collected_logs: list[str] = []
        reader_thread: threading.Thread | None = None
        hb_thread: threading.Thread | None = None
        timed_out = False

        def _advance_phase(target: str, label: str) -> bool:
            with prog_lock:
                cur_rank = _SDCPP_PHASE_RANK.get(phase_state[0], 0)
                tgt_rank = _SDCPP_PHASE_RANK.get(target, 0)
                if tgt_rank < cur_rank:
                    return False
                phase_state[0] = target
                phase_label[0] = label
                return True

        def _emit_pct(pct: int, text: str, force: bool = False, from_reader: bool = False) -> None:
            if progress_cb is None:
                return
            clamped = max(0, min(100, int(pct)))
            with prog_lock:
                if not force and drain_done.is_set():
                    return
                if not force and not from_reader and seen_sampling_step.is_set():
                    return
                if from_reader:
                    last_reader_emit_t[0] = time.monotonic()
                if not force and clamped < max_reported_pct[0]:
                    clamped = max_reported_pct[0]
                else:
                    max_reported_pct[0] = clamped
                progress_cb(clamped, 100, text)

        def _reader_loop(read_fd: int) -> None:
            buf = b""
            try:
                while True:
                    avail = _pipe_bytes_available(read_fd)
                    if avail is None:
                        break
                    if avail == 0:
                        if stop_helpers.is_set():
                            break
                        stop_helpers.wait(timeout=0.05)
                        continue
                    chunk = os.read(read_fd, min(4096, avail))
                    if not chunk:
                        break
                    buf += chunk
                    parts = re.split(rb"[\r\n]+", buf)
                    buf = parts[-1]
                    if len(buf) > 16384:
                        buf = _trim_subprocess_buf(buf, 8192)
                    for raw_line in parts[:-1]:
                        text_line = _decode_subprocess_line(raw_line).strip()
                        if not text_line:
                            continue
                        collected_logs.append(text_line[:400])
                        if len(collected_logs) > 60:
                            del collected_logs[:20]
                        low = text_line.lower()
                        is_plan_line = "phase " in low and ":" in low
                        m_sd = SDCPP_STEP_RE.search(text_line)
                        m_step = STEP_RE.search(text_line)
                        if m_sd:
                            cur, tot = int(m_sd.group(1)), max(1, int(m_sd.group(2)))
                            if cur <= tot and 2 <= tot <= 512:
                                is_vae_decode = (
                                    ("vae" in low and "encod" not in low)
                                    or ("decod" in low and not is_plan_line)
                                )
                                if tot >= 32:
                                    with prog_lock:
                                        cur_phase = phase_state[0]
                                    if seen_sampling_step.is_set() or is_vae_decode or cur_phase == "vae_decode":
                                        _advance_phase("vae_decode", "正在解码高清画面")
                                        mapped = 88 + int(10 * (cur / tot))
                                        _emit_pct(mapped, f"正在解码高清画面（{cur}/{tot}）…", from_reader=True)
                                    elif cur_phase == "vae_encode":
                                        mapped = 8 + int(5 * (cur / tot))
                                        _emit_pct(mapped, f"正在编码参考图分块（{cur}/{tot}）…", from_reader=True)
                                    elif cur_phase == "loading":
                                        mapped = 4 + int(4 * (cur / tot))
                                        _emit_pct(mapped, f"正在装载模型权重（{cur}/{tot}）…", from_reader=True)
                                else:
                                    seen_sampling_step.set()
                                    _advance_phase("sampling", "低显存兼容引擎渲染中")
                                    mapped = 18 + int(70 * (cur / tot))
                                    _emit_pct(mapped, f"低显存兼容引擎渲染中（第 {cur}/{tot} 步）…", from_reader=True)
                        elif m_step:
                            g1 = m_step.group(1) or m_step.group(3)
                            g2 = m_step.group(2) or m_step.group(4)
                            cur, tot = int(g1), max(1, int(g2))
                            if cur <= tot and 2 <= tot <= 512:
                                seen_sampling_step.set()
                                _advance_phase("sampling", "低显存兼容引擎渲染中")
                                mapped = 18 + int(70 * (cur / tot))
                                _emit_pct(mapped, f"低显存兼容引擎渲染中（第 {cur}/{tot} 步）…", from_reader=True)
                        elif is_plan_line:
                            continue
                        elif (
                            "vae_encode" in low
                            or "vae encode tile" in low
                            or "encoding image" in low
                            or ("num tiles" in low and not seen_sampling_step.is_set())
                        ):
                            with prog_lock:
                                cur_phase = phase_state[0]
                            if _SDCPP_PHASE_RANK.get(cur_phase, 0) < _SDCPP_PHASE_RANK["vae_encode"]:
                                _advance_phase("vae_encode", "正在编码参考图分块")
                                _emit_pct(8, "正在编码参考图分块…", from_reader=True)
                        elif "qwen3vl" in low or "encoding condition" in low or "encode_prompt completed" in low:
                            with prog_lock:
                                cur_phase = phase_state[0]
                            if _SDCPP_PHASE_RANK.get(cur_phase, 0) < _SDCPP_PHASE_RANK["encoding"]:
                                enc_lbl = "正在理解提示词与角色增强特征" if zero_ref_lora else "正在理解提示词与参考图特征"
                                _advance_phase("encoding", enc_lbl)
                                _emit_pct(14, f"{enc_lbl}…", from_reader=True)
                        elif "sampling started" in low:
                            with prog_lock:
                                cur_phase = phase_state[0]
                            if _SDCPP_PHASE_RANK.get(cur_phase, 0) < _SDCPP_PHASE_RANK["sampling"]:
                                _advance_phase("sampling", "正在准备采样生成画面")
                                _emit_pct(16, "正在准备采样生成画面…", from_reader=True)
                        elif ("decoding" in low and "latent" in low) or "vae decode tile" in low or "vae_decode" in low:
                            with prog_lock:
                                cur_phase = phase_state[0]
                            if _SDCPP_PHASE_RANK.get(cur_phase, 0) < _SDCPP_PHASE_RANK["vae_decode"]:
                                _advance_phase("vae_decode", "正在解码高清画面")
                                _emit_pct(90, "正在解码高清画面…", from_reader=True)
            except OSError:
                pass
            finally:
                try:
                    os.close(read_fd)
                except OSError:
                    pass
                if buf:
                    tail_line = _decode_subprocess_line(buf).strip()
                    if tail_line:
                        collected_logs.append(tail_line[:400])

        try:
            if proc_register is not None:
                try:
                    proc_register(proc)
                except Exception:
                    pass

            assert proc.stdout is not None
            reader_fd = os.dup(proc.stdout.fileno())
            try:
                reader_thread = threading.Thread(target=_reader_loop, args=(reader_fd,), daemon=True)
                reader_thread.start()
            except Exception:
                try:
                    os.close(reader_fd)
                except OSError:
                    pass
                reader_thread = None
                raise

            if progress_cb is not None:
                def _heartbeat() -> None:
                    while not stop_helpers.wait(timeout=1.5):
                        if stop_helpers.is_set() or proc.poll() is not None or seen_sampling_step.is_set():
                            return
                        with prog_lock:
                            cur_phase = phase_state[0]
                            cur_label = phase_label[0]
                            cur_pct = max_reported_pct[0]
                            since_reader = time.monotonic() - last_reader_emit_t[0]
                        if cur_phase == "vae_decode":
                            return
                        if cur_phase == "vae_encode" and since_reader < 3.0:
                            continue
                        elapsed = max(1, int(time.monotonic() - attempt_t0))
                        # Pre-sampling heartbeat stays capped at <= 16% and never flips stage wording backwards
                        raw_est = max(3, int(16 * (1.0 - 1.0 / (1.0 + elapsed / max(8.0, est_total_sec * 0.12)))))
                        est_pct = min(16, max(cur_pct, raw_est))
                        _emit_pct(est_pct, f"{cur_label}（已耗时 {elapsed} 秒）…")

                hb_thread = threading.Thread(target=_heartbeat, daemon=True)
                hb_thread.start()

            deadline = attempt_t0 + timeout_sec
            while True:
                if cancel_event and cancel_event.is_set():
                    stop_helpers.set()
                    _terminate_subproc(proc)
                    break
                if time.monotonic() > deadline:
                    timed_out = True
                    stop_helpers.set()
                    _terminate_subproc(proc)
                    break
                try:
                    proc.wait(timeout=0.4)
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            stop_helpers.set()
            if proc.poll() is None:
                _terminate_subproc(proc)
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)
            if reader_thread is not None:
                reader_thread.join(timeout=1.5)
            drain_done.set()
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            get_global_process_registry().unregister(proc)
            if proc_register is not None:
                try:
                    proc_register(None)
                except Exception:
                    pass

        if cancel_event and cancel_event.is_set():
            output_path.unlink(missing_ok=True)
            raise InterruptedError("已取消当前本地生图任务")
        if timed_out:
            output_path.unlink(missing_ok=True)
            raise RuntimeError("低显存兼容引擎生图超时，已中止当前进程")

        rc = proc.returncode if proc.returncode is not None else -1
        verified_size = _verify_output_png(output_path) if rc == 0 else None
        if verified_size is not None:
            clean_size = _ensure_clean_rgb_png(output_path)
            _emit_pct(100, "渲染完成", force=True)
            return clean_size

        output_path.unlink(missing_ok=True)
        last_tail = self._sanitize_error_tail(collected_logs, sdcpp, rc)
        _log.error(
            "sd-cli command failed rc=%s tail:\n%s",
            rc,
            "\n".join(collected_logs[-40:]).replace(str(sdcpp), "sd-cli.exe"),
        )
        raise RuntimeError(f"低显存兼容引擎出图失败：{last_tail}")

    def generate_image(
        self,
        task: CompiledTask,
        output_path: Path,
        quality: str = "turbo",
        seed: int | None = None,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        proc_register: ProcRegisterCallback | None = None,
        preserve_full_ref: bool = False,
        lora_spec: dict[str, Any] | None = None,
    ) -> GenerationResult:
        sdcpp, models = self._require_sdcpp_and_models()
        vram_budget = self._resolve_vram_budget_gb()
        use_lora = isinstance(lora_spec, dict) and bool(str(lora_spec.get("path") or "").strip())
        lora_path: Path | None = None
        lora_weight = 0.8
        lora_used_meta: dict[str, Any] | None = None
        if use_lora:
            assert lora_spec is not None
            lora_path = Path(str(lora_spec["path"])).resolve()
            if not lora_path.is_file():
                raise RuntimeError(f"角色专属增强补丁文件不存在：{lora_path.name}")
            if any(ch in lora_path.stem for ch in (":", "<", ">", "\r", "\n")):
                raise ValueError(f"角色专属增强补丁文件名包含不支持的字符：{lora_path.name}")
            raw_w = float(lora_spec.get("weight", 0.8))
            lora_weight = max(0.05, min(2.0, raw_w))
        else:
            est_input_images = (
                len(task.reference_images)
                if task.reference_strategy == "direct_style_embed"
                else 1 + len(task.reference_images)
            )
            preflight_err = check_sdcpp_vram_preflight(vram_budget, est_input_images, len(task.target_char_ids))
            if preflight_err:
                raise ValueError(preflight_err)

        dit_path, steps, sigmas = self._select_dit_and_schedule(models, quality)
        use_seed = _normalize_local_seed(seed)
        t0 = time.time()

        _release_comfyui_vram_if_running(str(self.settings.get("local_endpoint") or "http://127.0.0.1:8188"))

        tmp_files: list[Path] = []
        try:
            if use_lora and lora_path is not None:
                assert lora_spec is not None
                # Strict zero-reference mode: avoids 8 GB VRAM thrashing and frontal pose lock-in
                image_inputs: list[Path] = []
                trigger_word = str(lora_spec.get("trigger_word") or "").strip()
                char_anchor = str(lora_spec.get("char_anchor") or "").strip()
                char_name = str(lora_spec.get("char_name") or "").strip()
                lora_body = compile_local_lora_instruction(
                    task,
                    trigger_word=trigger_word,
                    char_anchor=char_anchor,
                )
                prompt_text = f"<lora:{lora_path.stem}:{lora_weight:g}> {lora_body}"
                lora_used_meta = {
                    "charId": str(lora_spec.get("char_id") or (task.target_char_ids[0] if task.target_char_ids else "")),
                    "charName": char_name or task.label,
                    "filename": lora_path.name,
                    "weight": round(lora_weight, 2),
                    "triggerWord": trigger_word,
                }
            else:
                image_inputs, tmp_files = _prepare_local_reference_inputs(
                    task,
                    self.tmp_dir,
                    crop_user_style_ref=True,
                )
                prompt_text = task.instruction
            width, height = int(task.canvas_size[0]), int(task.canvas_size[1])

            self.tmp_dir.mkdir(parents=True, exist_ok=True)
            prompt_file = self.tmp_dir / f"sd_prompt_{uuid.uuid4().hex[:8]}.txt"
            safe_prompt = str(prompt_text or "").replace("\x00", "")
            prompt_file.write_text(safe_prompt, encoding="utf-8")
            tmp_files.append(prompt_file)

            output_path.parent.mkdir(parents=True, exist_ok=True)
            preferred_backend = self._resolve_sdcpp_backend(sdcpp)
            cmd = self._build_sdcpp_cmd(
                sdcpp=sdcpp,
                dit_path=dit_path,
                llm_path=str(models["llm_path"]),
                vae_path=str(models["vae_path"]),
                image_inputs=image_inputs,
                prompt_file=prompt_file,
                output_path=output_path,
                width=width,
                height=height,
                steps=steps,
                sigmas=sigmas,
                seed=use_seed,
                vram_budget_gb=vram_budget,
                backend=preferred_backend,
                disable_prefix_cache=(vram_budget <= 6.0 and len(image_inputs) >= 2),
                lora_model_dir=(lora_path.parent if lora_path is not None else None),
                lora_apply_mode=("forward" if lora_path is not None else None),
            )

            if progress_cb:
                if lora_used_meta:
                    progress_cb(
                        2,
                        100,
                        f"已启用「{lora_used_meta['charName']}」专属增强（零参考图，显存上限 {vram_budget:g} GB）…",
                    )
                else:
                    progress_cb(2, 100, f"正在唤醒低显存兼容引擎（显存上限 {vram_budget:g} GB）…")

            est_sec = (
                (95.0 if steps <= 20 else 180.0)
                if lora_used_meta
                else ((130.0 if steps <= 8 else 320.0) * (1.25 if len(image_inputs) >= 4 else 1.0))
            )
            w, h = self._run_sdcpp_command(
                sdcpp=sdcpp,
                cmd=cmd,
                output_path=output_path,
                est_total_sec=est_sec,
                timeout_sec=1200.0,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                proc_register=proc_register,
                zero_ref_lora=bool(lora_used_meta),
            )
            return GenerationResult(
                output_path=output_path,
                seed=use_seed,
                width=w,
                height=h,
                elapsed_sec=round(time.time() - t0, 1),
                channel_used="local_qwen",
                reference_strategy=("character_lora_zero_ref" if lora_used_meta else task.reference_strategy),
                lora_used=lora_used_meta,
            )
        finally:
            for tf in tmp_files:
                if tf.exists():
                    try:
                        tf.unlink(missing_ok=True)
                    except OSError:
                        pass

    def generate_custom_sheet(
        self,
        base_sheet_path: Path,
        prompt: str,
        output_path: Path,
        seed: int | None = None,
        cancel_event: threading.Event | None = None,
        proc_register: ProcRegisterCallback | None = None,
    ) -> Path:
        sdcpp, models = self._require_sdcpp_and_models()
        dit_path, steps, sigmas = self._select_dit_and_schedule(models, "base")
        use_seed = _normalize_local_seed(seed)
        _release_comfyui_vram_if_running(str(self.settings.get("local_endpoint") or "http://127.0.0.1:8188"))

        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_files: list[Path] = []
        prompt_file = self.tmp_dir / f"sd_cc_prompt_{uuid.uuid4().hex[:8]}.txt"
        safe_prompt = str(prompt or "").replace("\x00", "")
        prompt_file.write_text(safe_prompt, encoding="utf-8")
        tmp_files.append(prompt_file)
        try:
            scaled_sheet = _prepare_scaled_ref(self.tmp_dir, base_sheet_path, max_long_edge=1024)
            if scaled_sheet is not None:
                tmp_files.append(scaled_sheet)
                sheet_input = scaled_sheet
            else:
                sheet_input = base_sheet_path

            output_path.parent.mkdir(parents=True, exist_ok=True)
            vram_budget = self._resolve_vram_budget_gb()
            preferred_backend = self._resolve_sdcpp_backend(sdcpp)
            cmd = self._build_sdcpp_cmd(
                sdcpp=sdcpp,
                dit_path=dit_path,
                llm_path=str(models["llm_path"]),
                vae_path=str(models["vae_path"]),
                image_inputs=[sheet_input],
                prompt_file=prompt_file,
                output_path=output_path,
                width=1344,
                height=768,
                steps=steps,
                sigmas=sigmas,
                seed=use_seed,
                vram_budget_gb=vram_budget,
                backend=preferred_backend,
            )
            self._run_sdcpp_command(
                sdcpp=sdcpp,
                cmd=cmd,
                output_path=output_path,
                est_total_sec=320.0 if steps > 8 else 150.0,
                timeout_sec=900.0 if steps > 8 else 600.0,
                cancel_event=cancel_event,
                proc_register=proc_register,
            )
        except Exception:
            output_path.unlink(missing_ok=True)
            raise
        finally:
            for tf in tmp_files:
                if tf.exists():
                    try:
                        tf.unlink(missing_ok=True)
                    except OSError:
                        pass
        return output_path


def _is_loopback_host(url: str) -> bool:
    """Return True strictly for literal loopback IPs or `localhost`/`*.localhost` (no spoofable DNS lookup)."""
    return cloud_http.is_loopback_host(url)


_NAT64_NET = ipaddress.IPv6Network("64:ff9b::/96")
_IPV4_TRANSLATED_NET = ipaddress.IPv6Network("::ffff:0:0:0/96")
_GPT_IMAGE_RE = re.compile(r"(^|/)gpt-image", re.IGNORECASE)
_UNKNOWN_PARAM_RE = re.compile(
    r"(?:unknown\s+parameter|unrecognized\s+(?:request\s+)?(?:argument|field|parameter)|extra\s+inputs\s+are\s+not\s+permitted)[^'\"`]*['\"`]([a-zA-Z0-9_-]+)['\"`]",
    re.IGNORECASE,
)
# Word-boundary fallback list intentionally excludes bare single-letter `"n"` (IMG-03).
_OPTIONAL_STRIPPABLE_PARAMS = (
    "response_format",
    "quality",
    "watermark",
    "style",
    "background",
    "output_format",
    "output-format",
    "modalities",
    "image_config",
    "guidance_scale",
    "num_inference_steps",
    "prompt_enhancement",
    "negative_prompt",
)


def _resolve_safe_public_ips(
    url: str,
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
) -> list[str]:
    """Resolve DNS once and return validated IPs sorted IPv4-first (delegates to `cloud_http`)."""
    return cloud_http.resolve_safe_public_ips(
        url,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
        getaddrinfo_fn=socket.getaddrinfo,
    )


_ORIG_RESOLVE_SAFE_PUBLIC_IPS = _resolve_safe_public_ips


def _is_safe_public_url(url: str, allow_loopback: bool = False) -> bool:
    return bool(_resolve_safe_public_ips(url, allow_loopback=allow_loopback))


class _PinnedIPAdapter(cloud_http.PinnedIPAdapter):
    """HTTPAdapter that pins TLS SNI and certificate hostname verification to `orig_host`."""


def _should_use_proxy(url: str) -> bool:
    return cloud_http.should_use_proxy(url)


def _prepare_pinned_url_and_headers(
    url: str,
    pinned_ip: str,
    headers: dict[str, str] | None,
) -> tuple[str, str, bool, dict[str, str]]:
    return cloud_http.prepare_pinned_url_and_headers(url, pinned_ip, headers)


def _coerce_timeout_pair(timeout: Any, default_connect: float = 12.0, default_read: float = 180.0) -> tuple[float, float]:
    if isinstance(timeout, tuple) and len(timeout) == 2:
        return (float(timeout[0]), float(timeout[1]))
    if isinstance(timeout, (int, float)):
        t = float(timeout)
        return (min(default_connect, t), t)
    return (default_connect, default_read)


@contextlib.contextmanager
def _safe_http_stream(
    method: str,
    url: str,
    *,
    pinned_ip: str,
    headers: dict[str, str] | None = None,
    cancel_event: threading.Event | None = None,
    **kwargs: Any,
):
    """Send a single-hop streaming request using pooled sessions, proxy-first routing & cancellation."""
    if "timeout" in kwargs:
        kwargs["timeout"] = _coerce_timeout_pair(kwargs["timeout"], default_connect=12.0, default_read=60.0)
    with cloud_http.safe_http_stream(
        method,
        url,
        pinned_ip=pinned_ip,
        headers=headers,
        cancel_event=cancel_event,
        **kwargs,
    ) as resp:
        yield resp


def _safe_http_request(
    method: str,
    url: str,
    *,
    pinned_ip: str,
    headers: dict[str, str] | None = None,
    cancel_event: threading.Event | None = None,
    allow_loopback: bool | None = None,
    allow_private_lan: bool | None = None,
    max_decompressed_bytes: int = cloud_http.DEFAULT_MAX_DECOMPRESSED_BYTES,
    idle_timeout: float | None = None,
    wall_timeout: float | None = None,
    allow_cf_access_env: bool = False,
    cf_access_origins: set[str] | set[tuple[str, str, int]] | list[str] | tuple[str, ...] | None = None,
    **kwargs: Any,
) -> requests.Response:
    """Send a buffered single-hop request with bounded streaming decode, pinned-IP validation & proxy-first routing."""
    cloud_http.inject_system_truststore()
    kwargs["allow_redirects"] = False
    kwargs.pop("stream", None)
    timeout_pair = _coerce_timeout_pair(kwargs.get("timeout"), default_connect=12.0, default_read=300.0)
    if "timeout" in kwargs:
        kwargs["timeout"] = timeout_pair
    eff_idle = float(idle_timeout) if idle_timeout is not None else float(timeout_pair[1])

    merged_headers = dict(headers) if headers else {}
    merged_headers.setdefault("User-Agent", cloud_http.DEFAULT_USER_AGENT)
    merged_headers = cloud_http.apply_tunnel_headers(
        url,
        merged_headers,
        allowed_origins=cf_access_origins,
        allow_cf_access_env=allow_cf_access_env,
    )

    def _finalize_bounded_response(resp: requests.Response, sess_key: str) -> requests.Response:
        iso_sess = getattr(resp, "_naiwa_isolated_sess", None)
        try:
            decoded = cloud_http.decode_response_content(
                resp,
                max_decompressed_bytes=max_decompressed_bytes,
                idle_timeout=eff_idle,
                wall_timeout=wall_timeout,
                cancel_event=cancel_event,
            )
            resp._content = decoded
            resp._content_consumed = True
            setattr(resp, "_naiwa_decoded", True)
            return resp
        except InterruptedError:
            cloud_http.CancellableRequestScope._force_close(resp)
            cloud_http.reset_thread_session(sess_key)
            raise
        except Exception as exc:
            cloud_http.CancellableRequestScope._force_close(resp)
            if cancel_event is not None and cancel_event.is_set():
                cloud_http.reset_thread_session(sess_key)
                raise InterruptedError("已取消云端请求") from exc
            if isinstance(exc, (*cloud_http._RETRYABLE_NET_ERRORS, OSError, TimeoutError)):
                cloud_http.reset_thread_session(sess_key)
            raise
        finally:
            if iso_sess is not None:
                cloud_http._close_session_safely(iso_sess)
            try:
                resp.close()
            except Exception:
                pass

    try:
        parsed_target_url = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise RuntimeError("接口地址格式或端口无效。") from exc
    url_host = cloud_http._normalize_hostname(parsed_target_url.hostname or "")
    url_lit_ip = cloud_http._parse_literal_ip_strict(url_host)
    if allow_loopback is None:
        eff_allow_loop = cloud_http._is_localhost_name(url_host) or bool(
            url_lit_ip is not None and cloud_http._unwrap_ipv4_embedded(url_lit_ip).is_loopback
        )
    else:
        eff_allow_loop = bool(allow_loopback)
    if allow_private_lan is None:
        eff_allow_lan = bool(
            url_lit_ip is not None and cloud_http.is_private_lan_ip(url_lit_ip)
        ) or cloud_http.is_valid_private_lan_hostname(url_host)
    else:
        eff_allow_lan = bool(allow_private_lan)

    # Always validate the target URL itself (blocks literal metadata/private/fragment SSRF even with proxy + pinned_ip="").
    ok_url, bad_url_reason = cloud_http.validate_target_url(
        url, allow_loopback=eff_allow_loop, allow_private_lan=eff_allow_lan
    )
    if not ok_url:
        raise RuntimeError(bad_url_reason or "接口地址未通过安全校验（已拦截非法或内网地址）。")

    use_proxy = _should_use_proxy(url)
    # Defense-in-depth validation of `pinned_ip` BEFORE proxy or direct connect (CS-NET-05).
    # In proxy mode, `""` is permitted solely as the Fake-IP proxy-only sentinel from `resolve_request_targets`.
    if (not use_proxy) or str(pinned_ip or "").strip():
        lit_ip = cloud_http._parse_literal_ip_strict(pinned_ip)
        if lit_ip is None:
            raise RuntimeError("接口地址未通过安全校验（已拦截非法或内网地址）。")
        if not cloud_http._is_ip_allowed(lit_ip, allow_loopback=eff_allow_loop, allow_private_lan=eff_allow_lan):
            raise RuntimeError("接口地址未通过安全校验（已拦截非法或内网地址）。")

    with cloud_http.CancellableRequestScope(cancel_event) as scope:
        if use_proxy:
            proxies = cloud_http.resolve_proxy_config(url)
            px_fp = cloud_http._proxy_fingerprint(proxies)
            px_sess_key = f"proxy:{px_fp}"
            if cancel_event is not None:
                resp = cloud_http.execute_cancellable_request(
                    method,
                    url,
                    headers=merged_headers,
                    proxies=proxies,
                    cancel_event=cancel_event,
                    trust_env=False,
                    stream=True,
                    **kwargs,
                )
                scope.attach_response(resp)
                return _finalize_bounded_response(resp, px_sess_key)
            sess = cloud_http._get_thread_session(key=px_sess_key, trust_env=False, proxy_fingerprint=px_fp)
            try:
                resp = sess.request(method, url, headers=merged_headers, proxies=proxies, stream=True, **kwargs)
                scope.attach_response(resp)
                return _finalize_bounded_response(resp, px_sess_key)
            except cloud_http._RETRYABLE_NET_ERRORS:
                cloud_http.reset_thread_session(px_sess_key)
                raise

        pinned_url, orig_host, is_https, pinned_hdrs = _prepare_pinned_url_and_headers(url, pinned_ip, merged_headers)
        sess_key = f"direct:{'https' if is_https else 'http'}:{orig_host}:{pinned_ip}"
        if cancel_event is not None:
            resp = cloud_http.execute_cancellable_request(
                method,
                pinned_url,
                headers=pinned_hdrs,
                orig_host=orig_host,
                is_https=is_https,
                cancel_event=cancel_event,
                trust_env=False,
                stream=True,
                **kwargs,
            )
            scope.attach_response(resp)
            return _finalize_bounded_response(resp, sess_key)
        sess = cloud_http._get_thread_session(key=sess_key, orig_host=orig_host, is_https=is_https, trust_env=False)
        try:
            resp = sess.request(method, pinned_url, headers=pinned_hdrs, stream=True, **kwargs)
            scope.attach_response(resp)
            return _finalize_bounded_response(resp, sess_key)
        except cloud_http._RETRYABLE_NET_ERRORS:
            cloud_http.reset_thread_session(sess_key)
            raise


def _decode_safe_image_bytes(raw_bytes: bytes, output_path: Path) -> tuple[int, int]:
    return cloud_media.decode_and_save_image_atomic(
        raw_bytes,
        output_path,
        max_bytes=MAX_CLOUD_IMAGE_BYTES,
        max_pixels=MAX_CLOUD_PIXELS,
        max_axis=MAX_CLOUD_AXIS,
    )


def _mime_from_bytes(path: Path) -> str:
    try:
        with open(path, "rb") as fh:
            head = fh.read(64)
    except OSError:
        head = b""
    magic = cloud_parsers.sniff_magic_bytes(head)
    if magic == "jpeg":
        return "image/jpeg"
    if magic == "webp":
        return "image/webp"
    if magic == "gif":
        return "image/gif"
    return "image/png"


def _prepare_cloud_reference_inputs(
    task: CompiledTask,
    tmp_dir: Path,
    *,
    drop_blank_canvas: bool,
    preserve_full_ref: bool = False,
    is_json_base64: bool = False,
    budget_bytes_override: int | None = None,
    max_edge_override: int | None = None,
    quality_override: int | None = None,
    allow_alpha: bool = True,
) -> tuple[list[Path], list[Path], bool]:
    """Scale/compress cloud reference images under gateway budget and optionally strip blank canvas.

    Uses `RefImagePrepCache` so source bytes stay immutable across failovers, preserves real
    transparency (preventing white text on transparent PNGs from turning blank white), pads
    `<15px` tiny references, and strips MPO multi-frame JPEG containers.

    Returns `(image_paths, temp_files_to_cleanup, did_drop_blank_canvas)`.
    """
    tmp_files: list[Path] = []
    did_drop_blank = False
    raw_refs = list(task.reference_images)

    if task.reference_strategy == "direct_style_embed":
        raw_inputs = raw_refs
    elif drop_blank_canvas:
        did_drop_blank = True
        raw_inputs = raw_refs
    else:
        tmp_canvas = _create_blank_canvas(tmp_dir, task.canvas_size, task.canvas_color)
        tmp_files.append(tmp_canvas)
        raw_inputs = [tmp_canvas, *raw_refs]

    if not raw_inputs:
        return [], tmp_files, did_drop_blank

    n_imgs = len(raw_inputs)
    max_edge = int(max_edge_override) if max_edge_override else (1024 if n_imgs >= 4 else 1280)
    base_quality = int(quality_override) if quality_override else 90
    char_count = len(task.target_char_ids)
    # In `direct_style_embed`, input order is `[style_board, *char_sheets]` (IMG-02).
    if task.reference_strategy == "direct_style_embed":
        style_idx = 0
        char_start = 1
    elif did_drop_blank:
        char_start = 0
        style_idx = char_count if n_imgs > char_count else -1
    else:
        char_start = 1
        style_idx = 1 + char_count if n_imgs > 1 + char_count else -1

    cache = cip.get_global_ref_cache()
    tmp_dir.mkdir(parents=True, exist_ok=True)
    processed: list[Path] = []
    try:
        for idx, img_p in enumerate(raw_inputs):
            if not img_p.is_file():
                raise FileNotFoundError(f"缺少角色或风格参考图文件：{img_p.name}")
            if not did_drop_blank and task.reference_strategy != "direct_style_embed" and idx == 0:
                processed.append(img_p)
                continue

            chosen_src = img_p
            if (
                not preserve_full_ref
                and task.reference_strategy != "direct_style_embed"
                and idx == style_idx
                and task.style_ref_is_board
            ):
                sw = _prepare_style_texture_swatch(tmp_dir, img_p, task.canvas_size, max_edge)
                tmp_files.append(sw)
                chosen_src = sw
            elif (
                not preserve_full_ref
                and char_start <= idx < char_start + char_count
                and _use_single_pose_char_ref(task, task.target_char_ids[idx - char_start])
            ):
                char_id = task.target_char_ids[idx - char_start]
                cropped = _prepare_single_pose_char_ref(
                    tmp_dir,
                    img_p,
                    max_edge,
                    prefer_front=(char_id in FRONT_REF_PREFERRED_CHAR_IDS),
                )
                if cropped is not None:
                    tmp_files.append(cropped)
                    chosen_src = cropped

            raw_bytes = chosen_src.read_bytes()
            prepared = cache.prepare(
                raw_bytes,
                max_edge=max_edge,
                quality=base_quality,
                allow_alpha=allow_alpha,
                min_edge=cip.MIN_REF_IMAGE_EDGE,
                protect_tall=True,
            )
            out_p = tmp_dir / f"cref_{idx}_{uuid.uuid4().hex[:8]}{prepared.ext}"
            out_p.write_bytes(prepared.data)
            tmp_files.append(out_p)
            processed.append(out_p)

        # Enforce tighter budget for JSON Base64 (~1.33x expansion) vs multipart uploads
        if budget_bytes_override is not None:
            budget_bytes = max(256_000, int(budget_bytes_override))
        else:
            budget_bytes = 5_500_000 if is_json_base64 else 7_500_000
        total_size = sum(p.stat().st_size for p in processed if p.is_file())
        if total_size > budget_bytes:
            for qual, edge_cap in ((80, 960), (70, 800), (62, 640), (50, 512)):
                shrunk: list[Path] = []
                for idx, p in enumerate(processed):
                    src_b = p.read_bytes()
                    prep_s = cache.prepare(
                        src_b,
                        max_edge=min(edge_cap, max_edge),
                        quality=min(qual, base_quality),
                        allow_alpha=allow_alpha,
                        min_edge=cip.MIN_REF_IMAGE_EDGE,
                        protect_tall=False,
                    )
                    sp = tmp_dir / f"cref_s_{idx}_{uuid.uuid4().hex[:8]}{prep_s.ext}"
                    sp.write_bytes(prep_s.data)
                    tmp_files.append(sp)
                    shrunk.append(sp)
                processed = shrunk
                total_size = sum(p.stat().st_size for p in processed if p.is_file())
                if total_size <= budget_bytes:
                    break
    except Exception:
        for tp in tmp_files:
            try:
                tp.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    return processed, tmp_files, did_drop_blank


def _recompress_paths_under_budget(
    img_paths: list[Path],
    budget_bytes: int,
    *,
    tiers: tuple[tuple[int, int], ...] = ((80, 960), (70, 800), (62, 640), (50, 512)),
    allow_alpha: bool = True,
) -> list[tuple[bytes, str, str]]:
    """Return in-memory `(raw_bytes, filename, mime)` compressed under `budget_bytes` without mutating originals."""
    cache = cip.get_global_ref_cache()
    entries: list[tuple[bytes, str, str]] = []
    for p in img_paths:
        raw_b = p.read_bytes()
        entries.append((raw_b, p.name, _mime_from_bytes(p)))
    if sum(len(b) for b, _, _ in entries) <= budget_bytes:
        return entries
    for qual, edge_cap in tiers:
        next_entries: list[tuple[bytes, str, str]] = []
        for idx, (raw_b, name, _mime) in enumerate(entries):
            prep = cache.prepare(
                raw_b,
                max_edge=edge_cap,
                quality=qual,
                allow_alpha=allow_alpha,
                min_edge=cip.MIN_REF_IMAGE_EDGE,
                protect_tall=False,
            )
            stem = Path(name).stem or f"ref_{idx}"
            next_entries.append((prep.data, f"{stem}{prep.ext}", prep.mime))
        entries = next_entries
        if sum(len(b) for b, _, _ in entries) <= budget_bytes:
            break
    return entries


_MULTI_TENANT_HOSTING_SUFFIXES: frozenset[str] = frozenset(
    {
        "workers.dev",
        "pages.dev",
        "vercel.app",
        "netlify.app",
        "github.io",
        "gitlab.io",
        "bitbucket.io",
        "aliyuncs.com",
        "amazonaws.com",
        "amazonaws.com.cn",
        "azurewebsites.net",
        "cloudfront.net",
        "herokuapp.com",
        "railway.app",
        "render.com",
        "onrender.com",
        "fly.dev",
        "deno.dev",
        "supabase.co",
        "appspot.com",
        "run.app",
        "cloudfunctions.net",
        "web.app",
        "firebaseapp.com",
        "hf.space",
        "replit.app",
        "repl.co",
        "glitch.me",
        "ngrok.io",
        "ngrok-free.app",
        "trycloudflare.com",
        "duckdns.org",
        "no-ip.com",
        "myqcloud.com",
        "tencentcs.com",
        "volces.com",
        "bytepluses.com",
        "myhuaweicloud.com",
        "bcebos.com",
        "baidubce.com",
        "r2.dev",
        "cloudapp.net",
        "cloudapp.azure.com",
        "windows.net",
        "fastly.net",
        "edgecompute.app",
        "b-cdn.net",
        "eu.org",
        "us.org",
        "in.net",
    }
)
_MULTI_LABEL_PUBLIC_SUFFIXES: frozenset[str] = frozenset(
    {
        "com.cn",
        "net.cn",
        "org.cn",
        "gov.cn",
        "edu.cn",
        "ac.cn",
        "co.uk",
        "org.uk",
        "ac.uk",
        "gov.uk",
        "me.uk",
        "net.uk",
        "co.kr",
        "ne.kr",
        "or.kr",
        "go.kr",
        "ac.kr",
        "co.jp",
        "ne.jp",
        "or.jp",
        "go.jp",
        "ac.jp",
        "com.au",
        "net.au",
        "org.au",
        "edu.au",
        "gov.au",
        "com.hk",
        "org.hk",
        "net.hk",
        "edu.hk",
        "gov.hk",
        "com.tw",
        "org.tw",
        "net.tw",
        "edu.tw",
        "gov.tw",
        "co.nz",
        "org.nz",
        "net.nz",
        "com.br",
        "org.br",
        "net.br",
        "com.sg",
        "org.sg",
        "co.in",
        "net.in",
        "org.in",
        "co.za",
        "com.mx",
        "com.tr",
        "com.ar",
        "com.vn",
        "co.id",
        "co.th",
        "co.il",
    }
)


def _is_multi_tenant_hosting_host(host: str) -> bool:
    return any(host == suf or host.endswith(f".{suf}") for suf in _MULTI_TENANT_HOSTING_SUFFIXES)


def same_credential_domain(primary_base: str, backup_base: str) -> bool:
    """Return True when backup may safely share primary's credential without explicit backup key (IMG-16).

    Requires identical scheme (never downgrading https->http) and effective port, exact host match,
    or matching private registrable domain that is NOT a public hosting or multi-label public suffix.
    """
    try:
        p1 = urllib.parse.urlsplit(primary_base)
        p2 = urllib.parse.urlsplit(backup_base)
        port1 = p1.port
        port2 = p2.port
    except ValueError:
        return False
    s1 = (p1.scheme or "").strip().lower()
    s2 = (p2.scheme or "").strip().lower()
    if s1 not in ("http", "https") or s1 != s2:
        return False
    eff_port1 = port1 if port1 is not None else (443 if s1 == "https" else 80)
    eff_port2 = port2 if port2 is not None else (443 if s2 == "https" else 80)
    if eff_port1 != eff_port2:
        return False
    h1 = cloud_http._normalize_hostname(p1.hostname or "")
    h2 = cloud_http._normalize_hostname(p2.hostname or "")
    if not h1 or not h2:
        return False
    if h1 == h2:
        return True
    # Reject bare IPs mismatch
    if cloud_http._parse_literal_ip_strict(h1) or cloud_http._parse_literal_ip_strict(h2):
        return False
    # Never share credentials across tenants on shared cloud/PaaS hosting suffixes
    if _is_multi_tenant_hosting_host(h1) or _is_multi_tenant_hosting_host(h2):
        return False
    parts1 = h1.split(".")
    parts2 = h2.split(".")
    if len(parts1) < 2 or len(parts2) < 2:
        return False
    tail2_1 = ".".join(parts1[-2:])
    tail2_2 = ".".join(parts2[-2:])
    if tail2_1 in _MULTI_LABEL_PUBLIC_SUFFIXES or tail2_2 in _MULTI_LABEL_PUBLIC_SUFFIXES:
        return len(parts1) >= 4 and len(parts2) >= 4 and parts1[-3:] == parts2[-3:]
    return tail2_1 == tail2_2


_same_credential_domain = same_credential_domain


def _compile_cloud_prompt_safe(
    task: CompiledTask,
    *,
    protocol: str,
    dropped_blank_canvas: bool,
    supports_refs: bool,
) -> str:
    """Call `compile_cloud_instruction`, passing `supports_refs` if supported, with local zero-ref fallback (IMG-12).

    When blank canvas was stripped on `dashscope_image` (IMG-04 / IMG-06), delegate with
    `protocol="openai_edits"` so `<image1>` is stripped and `<imageN>` shifts to match the
    actual uploaded reference list (since `prompt_compiler` skips rewriting for `"dashscope_image"`).
    """
    eff_proto = "openai_edits" if (protocol == "dashscope_image" and dropped_blank_canvas and supports_refs) else protocol
    try:
        sig = inspect.signature(compile_cloud_instruction)
        if "supports_refs" in sig.parameters:
            text = compile_cloud_instruction(
                task,
                protocol=eff_proto,
                dropped_blank_canvas=dropped_blank_canvas,
                supports_refs=supports_refs,
            )
        else:
            text = compile_cloud_instruction(
                task,
                protocol=eff_proto,
                dropped_blank_canvas=dropped_blank_canvas,
            )
    except TypeError:
        text = compile_cloud_instruction(
            task,
            protocol=eff_proto,
            dropped_blank_canvas=dropped_blank_canvas,
        )
    if supports_refs:
        return text
    cleaned = str(text or "")
    cleaned = re.sub(
        r"（?参考图仅用于[^）)]*）?",
        "",
        cleaned,
    )
    cleaned = re.sub(
        r"在\s*<image\d+>\s*的?(?:空白(?:画布|背景)?|纯[白黑灰]色?(?:的)?(?:画布|背景)?|画布)上(?:全新)?(?:构图|绘制|创作)[，,。；;]?",
        "全新构图绘制：",
        cleaned,
    )
    cleaned = re.sub(
        r"(?:严格)?(?:参考|依据|基于|保持|采用|遵循)\s*(?:第\s*\d+\s*张(?:参考图|图)|<image\d+>)\s*(?:中?的?)?",
        "",
        cleaned,
    )
    cleaned = re.sub(r"第\s*\d+\s*张(?:参考图|图)", "", cleaned)
    cleaned = re.sub(r"<image\d+>", "", cleaned)
    cleaned = re.sub(r"切勿(?:原样)?照搬三视图[^，,。；;）)]*", "", cleaned)
    cleaned = re.sub(r"[，,]{2,}", "，", cleaned)
    cleaned = re.sub(r"：\s*[，,。；;]", "：", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        cleaned = f"请绘制角色「{task.label}」的插画。"
    return cleaned


def _ratio_from_size(w: int, h: int) -> str:
    if w <= 0 or h <= 0:
        return "1:1"
    aspect = w / float(h)
    cands = (
        ("1:1", 1.0),
        ("3:4", 3 / 4),
        ("4:3", 4 / 3),
        ("2:3", 2 / 3),
        ("3:2", 3 / 2),
        ("9:16", 9 / 16),
        ("16:9", 16 / 9),
        ("21:9", 21 / 9),
    )
    return min(cands, key=lambda item: abs(math.log(aspect / item[1])))[0]


def _extract_response_bytes(resp: Any) -> bytes:
    """Extract raw/decompressed response bytes without ever swallowing compression-bomb errors (CS-NET-01)."""
    already_decoded = bool(getattr(resp, "_naiwa_decoded", False))
    hdrs = getattr(resp, "headers", None) or {}
    enc_raw = str(hdrs.get("Content-Encoding") or hdrs.get("content-encoding") or "").strip().lower()
    encodings = [e.strip() for e in enc_raw.split(",") if e.strip() and e.strip() != "identity"]

    if not already_decoded and encodings:
        raw_stream = getattr(resp, "raw", None)
        if raw_stream is not None and (hasattr(raw_stream, "read1") or hasattr(raw_stream, "read")):
            # Propagate RuntimeError (compression bomb / corrupt stream / unsupported encoding) directly!
            return cloud_http.decode_response_content(resp)
        raw_buf = getattr(resp, "content", None)
        if isinstance(raw_buf, (bytes, bytearray)):
            cur = bytes(raw_buf)
            for enc in reversed(encodings):
                cur = cloud_http._decompress_bytes_single(cur, enc, cloud_http.DEFAULT_MAX_DECOMPRESSED_BYTES)
            return cur
        return cloud_http.decode_response_content(resp)

    raw = getattr(resp, "content", None)
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    text_val = getattr(resp, "text", "")
    return str(text_val or "").encode("utf-8", errors="replace")


def _parse_unknown_param_name(text: str) -> str | None:
    """Parse an unknown optional parameter name strictly enforcing word boundaries & core-field protection (IMG-03)."""
    raw = text or ""
    m = _UNKNOWN_PARAM_RE.search(raw)
    if m:
        cand = m.group(1).strip()
        if cand in cip.CORE_PROTECTED_PARAMS or cand.lower() in cip.CORE_PROTECTED_PARAMS:
            return None
        if cand in cip.ALLOWED_AUTO_STRIP_PARAMS or cand.lower() in cip.ALLOWED_AUTO_STRIP_PARAMS:
            return cand
        return None
    low = raw.lower()
    if "unknown parameter" in low or "unrecognized" in low or "extra inputs" in low or "not supported" in low:
        for opt in _OPTIONAL_STRIPPABLE_PARAMS:
            if opt in cip.CORE_PROTECTED_PARAMS:
                continue
            if re.search(rf"(?<![a-z0-9_-]){re.escape(opt)}(?![a-z0-9_-])", low):
                return opt
    return None


class CloudRefBackend:
    """Multi-protocol cloud image generation & editing backend with auto-discovery and fault tolerance."""

    def __init__(self, settings: dict[str, Any], tmp_dir: Path | None = None, data_dir: Path | None = None) -> None:
        self.settings = dict(settings or {})
        self.api_base, self.exact_url = cloud_http.normalize_cloud_url(
            str(settings.get("cloud_api_base") or ""),
            exact_url=bool(settings.get("cloud_exact_url")),
        )
        self.backup_base, self.backup_exact_url = cloud_http.normalize_cloud_url(
            str(settings.get("cloud_backup_base") or ""),
            exact_url=bool(settings.get("cloud_backup_exact_url")),
        )
        self.api_key = str(settings.get("cloud_api_key") or "").strip()
        self.backup_api_key = str(settings.get("cloud_backup_api_key") or "").strip()
        self.backup_share_key = bool(settings.get("cloud_backup_share_key"))
        self.model = str(settings.get("cloud_model") or "gpt-image-1").strip()
        self.protocol = str(settings.get("cloud_protocol") or "auto").strip().lower()
        self.auth_mode = str(settings.get("cloud_auth_mode") or "auto").strip().lower()
        self.key_pool_mode = str(settings.get("cloud_key_pool_mode") or "client_rotate").strip().lower()
        self.allow_private_lan = bool(settings.get("allow_private_cloud_relay"))
        self.custom_headers = settings.get("cloud_custom_headers") if isinstance(settings.get("cloud_custom_headers"), dict) else {}
        self.custom_body = settings.get("cloud_custom_body") if isinstance(settings.get("cloud_custom_body"), dict) else {}
        self.comfyui_workflow = settings.get("comfyui_workflow")
        self.chat_image_config = bool(settings.get("cloud_chat_image_config"))
        raw_timeout = settings.get("cloud_request_timeout_sec")
        try:
            parsed_to = float(raw_timeout) if raw_timeout not in (None, "") else cip.DEFAULT_SYNC_IMAGE_READ_TIMEOUT
        except (TypeError, ValueError):
            parsed_to = cip.DEFAULT_SYNC_IMAGE_READ_TIMEOUT
        self.request_timeout_sec = max(30.0, min(900.0, parsed_to)) if math.isfinite(parsed_to) else cip.DEFAULT_SYNC_IMAGE_READ_TIMEOUT
        self.tmp_dir = tmp_dir
        self.data_dir = data_dir
        self._active_remote_task: dict[str, Any] | None = None
        for sec in self._collect_secret_values():
            register_secret(sec)

    def _collect_secret_values(self, *extra: str) -> tuple[str, ...]:
        """Gather raw keys, split pool keys (all delimiters), and URL query secrets for full scrubbing."""
        items: list[str] = []
        for raw_k in (self.api_key, self.backup_api_key, *extra):
            clean = str(raw_k or "").strip()
            if not clean:
                continue
            items.append(clean)
            for part in cloud_http.split_key_pool(clean, self.key_pool_mode):
                if part and part != clean:
                    items.append(part)
        url_secs, _ = cloud_http.extract_url_query_secrets(self.api_base, self.backup_base)
        items.extend(url_secs)
        return tuple(dict.fromkeys(items))

    def _safe_error(self, msg: str) -> str:
        return redact_text(msg, extra_secrets=self._collect_secret_values())

    def _build_edits_url(self, base: str | None = None, *, exact_url: bool | None = None) -> str:
        target = base if base is not None else self.api_base
        eff_exact = self.exact_url if exact_url is None else bool(exact_url)
        return cloud_http.build_endpoint_url(target, "/v1/images/edits", exact_url=eff_exact)

    def _resolve_protocol(self, base: str | None = None) -> str:
        return cloud_http.resolve_cloud_image_protocol(
            base or self.api_base,
            self.model,
            self.protocol,
        )

    def _wire_profile(self, protocol: str, base: str | None = None) -> cip.ImageWireProfile:
        return cip.resolve_image_wire_profile(protocol, base if base is not None else self.api_base, self.model)

    def _effective_auth_mode(self, protocol: str, base: str | None = None) -> str:
        return cloud_http.resolve_default_auth_mode(
            protocol,
            base if base is not None else self.api_base,
            self.auth_mode,
        )

    def _read_timeout_for(self, profile: cip.ImageWireProfile, *, is_submit: bool = False) -> float:
        if "cloud_request_timeout_sec" in self.settings and self.settings.get("cloud_request_timeout_sec") not in (None, ""):
            return self.request_timeout_sec if not is_submit else min(self.request_timeout_sec, profile.submit_read_timeout)
        return profile.submit_read_timeout if is_submit else profile.default_read_timeout

    def _merged_custom_headers(self, headers: dict[str, str], warnings_out: list[str] | None = None) -> dict[str, str]:
        if not self.custom_headers:
            return headers
        custom_clean, c_warns = cip.sanitize_custom_headers(
            self.custom_headers,
            reserved_lower=frozenset(k.lower() for k in headers.keys()) | frozenset({"content-type"}),
        )
        if warnings_out is not None:
            warnings_out.extend(c_warns)
        if not custom_clean:
            return headers
        merged = dict(custom_clean)
        merged.update(headers)
        return merged

    def _merged_custom_body(
        self,
        core_body: dict[str, Any],
        warnings_out: list[str] | None = None,
        *,
        custom_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        src = self.custom_body if custom_body is None else custom_body
        if not src:
            return dict(core_body)
        merged, c_warns = cip.merge_custom_body(core_body, src)
        if warnings_out is not None:
            warnings_out.extend(c_warns)
        return merged

    def _map_size(self, task: CompiledTask, protocol: str, base: str | None = None) -> str:
        w, h = task.canvas_size
        return cip.map_image_size(
            w,
            h,
            protocol,
            base if base is not None else self.api_base,
            self.model,
        )

    def _download_cloud_image(
        self,
        img_url: str,
        allow_loopback: bool,
        cancel_event: threading.Event | None,
        *,
        extra_headers: dict[str, str] | None = None,
        keep_auth_hosts: tuple[str, ...] = (),
        api_base: str | None = None,
    ) -> bytes:
        import tempfile as _tempfile

        dst_dir = self.tmp_dir or Path(_tempfile.gettempdir())
        tmp_dl = dst_dir / f"cdl_{uuid.uuid4().hex[:10]}.bin"
        eff_api_base = self.api_base if api_base is None else api_base
        try:
            info = cloud_media.download_media_safely(
                img_url,
                tmp_dl,
                media_kind="image",
                api_base=eff_api_base,
                allow_loopback=allow_loopback,
                allow_private_lan=self.allow_private_lan,
                headers=extra_headers,
                keep_auth_hosts=keep_auth_hosts,
                max_bytes=MAX_CLOUD_IMAGE_BYTES,
                cancel_event=cancel_event,
                stream_opener=_safe_http_stream,
                ip_resolver=_resolve_safe_public_ips,
                loopback_checker=_is_loopback_host,
                strict_magic=False,
            )
            return Path(info["path"]).read_bytes()
        except RuntimeError as exc:
            msg = str(exc)
            # Keep phrasing compatible with existing tests expecting "降级重定向" / "重定向次数过多"
            if "降级跳转" in msg:
                msg = msg.replace("降级跳转", "降级重定向")
            if "跳转次数过多" in msg:
                msg = msg.replace("跳转次数过多", "重定向次数过多")
            raise RuntimeError(msg) from exc
        finally:
            tmp_dl.unlink(missing_ok=True)

    def _check_and_unwrap_response(
        self,
        resp: Any,
        *,
        protocol: str,
        dialect: str = "",
    ) -> tuple[bytes, str, Any, dict[str, str]]:
        code = int(getattr(resp, "status_code", 0) or 0)
        hdrs = dict(getattr(resp, "headers", {}) or {})
        raw_bytes = _extract_response_bytes(resp)
        ctype = str(hdrs.get("Content-Type") or hdrs.get("content-type") or "").strip()
        text = cloud_http.decode_bytes_with_charset(raw_bytes, ctype)

        if 300 <= code < 400:
            raise CloudAPIError(
                f"云端生图接口拒绝重定向响应（HTTP {code}），请填写最终直连地址。",
                category="config",
                status_code=code,
            )

        payload: Any = None
        magic = cloud_parsers.sniff_magic_bytes(raw_bytes)
        if magic == "json" or "json" in ctype.lower():
            try:
                payload = cloud_parsers.unwrap_nested_json(json.loads(text), max_depth=3)
            except ValueError:
                payload = None

        traces = cloud_http.extract_trace_ids(hdrs, payload)
        # Skip HTML error check when direct binary image/zip returned (includes heic/heif per IMG-14)
        if magic not in ("png", "jpeg", "webp", "gif", "avif", "bmp", "heic", "heif", "zip"):
            if (protocol == "comfyui" or dialect == "comfyui") and isinstance(payload, dict) and payload.get("node_errors"):
                detail_msg = cip.format_comfyui_prompt_error(payload, text[:240])
                raise CloudAPIError(
                    self._safe_error(f"云端接口返回 HTTP {code}：{detail_msg}"),
                    category="payload",
                    status_code=code,
                    trace_ids=traces,
                )
            err = cloud_http.detect_embedded_error(code, hdrs, text, payload, dialect=dialect or protocol)
            retry_after_val = cloud_http.parse_retry_after(hdrs.get("Retry-After") or hdrs.get("retry-after")) if code == 429 else None
            if err:
                raise CloudAPIError(
                    self._safe_error(f"云端接口返回 HTTP {code}：{err['message']}"),
                    category=str(err.get("category") or "relay"),
                    status_code=code,
                    trace_ids=traces,
                    retryable=bool(err.get("retryable")),
                    retry_after=retry_after_val,
                )
            if code >= 400:
                raise CloudAPIError(
                    self._safe_error(f"云端接口返回 HTTP {code}：{text[:240]}"),
                    category="relay",
                    status_code=code,
                    trace_ids=traces,
                    retry_after=retry_after_val,
                )
        elif code >= 400:
            retry_after_val = cloud_http.parse_retry_after(hdrs.get("Retry-After") or hdrs.get("retry-after")) if code == 429 else None
            raise CloudAPIError(
                self._safe_error(f"云端接口返回 HTTP {code}。"),
                category="relay",
                status_code=code,
                trace_ids=traces,
                retry_after=retry_after_val,
            )
        return raw_bytes, ctype, payload, traces

    @staticmethod
    def _is_literal_blocked_ip(url: str, *, allow_loopback: bool) -> bool:
        host = (urllib.parse.urlsplit(url).hostname or "").strip().strip("[]")
        if not host:
            return True
        try:
            ip_obj = ipaddress.ip_address(host)
        except ValueError:
            return False
        return not cloud_http._is_ip_allowed(ip_obj, allow_loopback=allow_loopback, allow_private_lan=False)

    def _safe_send(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        allow_loopback: bool,
        cancel_event: threading.Event | None,
        timeout: tuple[float, float] | float = (12.0, 300.0),
        **kwargs: Any,
    ) -> Any:
        if _resolve_safe_public_ips is not _ORIG_RESOLVE_SAFE_PUBLIC_IPS:
            _use_proxy, safe_cands, block_reason = cloud_http.resolve_request_targets(
                url,
                allow_loopback=allow_loopback,
                allow_private_lan=self.allow_private_lan,
                ip_resolver=_resolve_safe_public_ips,
            )
        else:
            _use_proxy, safe_cands, block_reason = cloud_http.resolve_request_targets(
                url,
                allow_loopback=allow_loopback,
                allow_private_lan=self.allow_private_lan,
                getaddrinfo_fn=socket.getaddrinfo,
            )
        if not safe_cands:
            raise CloudAPIError(
                block_reason or "云端接口地址未通过安全校验（已拦截非法或内网地址）。",
                category="config",
            )
        return _safe_http_request(
            method,
            url,
            pinned_ip=safe_cands[0],
            headers=headers,
            cancel_event=cancel_event,
            timeout=timeout,
            allow_loopback=allow_loopback,
            allow_private_lan=self.allow_private_lan,
            **kwargs,
        )

    @staticmethod
    def _is_private_lan_literal(url: str) -> bool:
        host = (urllib.parse.urlsplit(url).hostname or "").strip().strip("[]")
        try:
            return cloud_http.is_private_lan_ip(ipaddress.ip_address(host))
        except ValueError:
            return False

    def _poll_async_image(
        self,
        poll_url: str,
        headers: dict[str, str],
        *,
        allow_loopback: bool,
        cancel_event: threading.Event | None,
        protocol: str,
        progress_cb: ProgressCallback | None,
        deadline_sec: float = 240.0,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        deadline = time.time() + deadline_sec
        interval = 1.5
        while time.time() < deadline:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消云端生图任务")
            resp = cloud_http.request_with_policy(
                "GET",
                poll_url,
                headers=headers,
                params=params or None,
                timeout=(10.0, 30.0),
                allow_loopback=allow_loopback,
                allow_private_lan=self.allow_private_lan,
                allow_404_grace_sec=12.0,
                cancel_event=cancel_event,
                deadline=deadline,
            ).response
            raw_b, ctype, payload, traces = self._check_and_unwrap_response(resp, protocol=protocol)
            if not isinstance(payload, dict):
                raise CloudAPIError("异步生图轮询未返回有效 JSON。", category="relay", trace_ids=traces)

            out_dict = payload.get("output") if isinstance(payload.get("output"), dict) else {}
            data_dict = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            task_dict = payload.get("task") if isinstance(payload.get("task"), dict) else {}
            raw_status = (
                out_dict.get("task_status")
                or out_dict.get("status")
                or data_dict.get("task_status")
                or data_dict.get("status")
                or task_dict.get("task_status")
                or task_dict.get("status")
                or payload.get("task_status")
                or payload.get("status")
                or payload.get("state")
            )
            norm = cloud_parsers.normalize_status_text(raw_status, payload=payload)
            if norm == "succeeded":
                return {"bytes": raw_b, "ctype": ctype, "payload": payload, "headers": dict(resp.headers), "traces": traces}
            if norm in ("failed", "moderated", "cancelled"):
                msg = str(
                    out_dict.get("message")
                    or out_dict.get("error")
                    or data_dict.get("message")
                    or data_dict.get("error")
                    or task_dict.get("message")
                    or task_dict.get("error")
                    or payload.get("error")
                    or payload.get("message")
                    or f"异步生图任务失败（{raw_status}）"
                )
                raise CloudAPIError(
                    self._safe_error(msg),
                    category="safety" if norm == "moderated" else "relay",
                    trace_ids=traces,
                )
            if progress_cb:
                progress_cb(60, 100, f"云端异步绘图排队/生成中（{raw_status or '处理中'}）…")
            if cancel_event is not None:
                if cancel_event.wait(timeout=interval):
                    raise InterruptedError("已取消云端生图任务")
            else:
                time.sleep(interval)
            interval = min(4.0, interval * 1.25)
        raise CloudAPIError("云端异步生图等待超时，请稍后到平台查看记录。", category="timeout")

    def cancel_remote_task(
        self,
        protocol: str | None = None,
        task_id: str | None = None,
        *,
        base: str | None = None,
        api_key: str | None = None,
        allow_loopback: bool = False,
    ) -> bool:
        """Best-effort idempotent remote task cancellation hook (ComfyUI queue.delete + version-gated interrupt)."""
        info = dict(self._active_remote_task or {})
        eff_proto = (protocol or info.get("protocol") or "").strip().lower()
        eff_tid = (task_id or info.get("task_id") or "").strip()
        if not eff_proto or not eff_tid:
            return False
        if info.get("cancelled") and info.get("task_id") == eff_tid:
            return True
        if eff_proto != "comfyui":
            return False
        eff_base = (base or info.get("base") or self.api_base).strip()
        if api_key is not None:
            eff_key = api_key
        elif info.get("active_key"):
            eff_key = str(info["active_key"])
        else:
            pool = cloud_http.split_key_pool(self.api_key, self.key_pool_mode)
            eff_key = pool[0] if pool else self.api_key
        eff_loop = bool(allow_loopback or info.get("allow_loopback"))
        if not eff_base:
            return False
        headers, qparams = cloud_http.build_auth_headers_and_params(
            eff_key, auth_mode=self._effective_auth_mode("comfyui", eff_base)
        )
        cancelled_any = False
        try:
            q_url = cip.build_comfyui_url(eff_base, "/queue", qparams or None)
            self._safe_send(
                "POST",
                q_url,
                headers={**headers, "Content-Type": "application/json"},
                allow_loopback=eff_loop,
                cancel_event=None,
                json={"delete": [eff_tid]},
                timeout=(4.0, 6.0),
            )
            cancelled_any = True
        except Exception:
            pass
        # Only send `/interrupt` with prompt_id when ComfyUI >= 0.3.57 so shared servers never kill others' jobs!
        try:
            stats_url = cip.build_comfyui_url(eff_base, "/system_stats", qparams or None)
            s_resp = cloud_http.request_with_policy(
                "GET",
                stats_url,
                headers=headers,
                allow_loopback=eff_loop,
                allow_private_lan=self.allow_private_lan,
                max_retries=0,
                timeout=(4.0, 6.0),
            ).response
            if s_resp.status_code == 200:
                s_bytes = _extract_response_bytes(s_resp)
                s_text = cloud_http.decode_bytes_with_charset(s_bytes, str((s_resp.headers or {}).get("Content-Type") or ""))
                s_data = json.loads(s_text) if s_text else {}
                ver = str(((s_data.get("system") or {}).get("comfyui_version") if isinstance(s_data, dict) else "") or "")
                if ver and cip.compare_semver(ver, "0.3.57") >= 0:
                    int_url = cip.build_comfyui_url(eff_base, "/interrupt", qparams or None)
                    self._safe_send(
                        "POST",
                        int_url,
                        headers={**headers, "Content-Type": "application/json"},
                        allow_loopback=eff_loop,
                        cancel_event=None,
                        json={"prompt_id": eff_tid},
                        timeout=(4.0, 6.0),
                    )
                    cancelled_any = True
        except Exception:
            pass
        if self._active_remote_task and self._active_remote_task.get("task_id") == eff_tid:
            self._active_remote_task["cancelled"] = True
        return cancelled_any

    def discover_comfyui_workflows(
        self,
        base: str | None = None,
        api_key: str | None = None,
        *,
        allow_loopback: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> list[str]:
        """Discover saved workflows via ComfyUI `/v2/userdata?path=workflows` safely (CS-IMG-11)."""
        eff_base = (base or self.api_base).strip()
        if not eff_base:
            return []
        eff_key = self.api_key if api_key is None else api_key
        headers, qparams = cloud_http.build_auth_headers_and_params(
            eff_key, auth_mode=self._effective_auth_mode("comfyui", eff_base)
        )
        wf_url = cip.build_comfyui_url(eff_base, "/v2/userdata", {"path": "workflows", **(qparams or {})})
        resp = cloud_http.request_with_policy(
            "GET",
            wf_url,
            headers=headers,
            allow_loopback=allow_loopback,
            allow_private_lan=self.allow_private_lan,
            max_retries=0,
            timeout=(5.0, 10.0),
            cancel_event=cancel_event,
        ).response
        if resp.status_code != 200:
            return []
        raw_b = _extract_response_bytes(resp)
        txt = cloud_http.decode_bytes_with_charset(raw_b, str((resp.headers or {}).get("Content-Type") or ""))
        try:
            data = json.loads(txt) if txt else []
        except ValueError:
            return []
        return cip.filter_safe_comfyui_workflow_paths(data)

    def _run_openai_edits(
        self,
        base: str,
        api_key: str,
        task: CompiledTask,
        instruction: str,
        size_str: str,
        quality: str,
        img_paths: list[Path],
        *,
        allow_loopback: bool,
        cancel_event: threading.Event | None,
        exact_url: bool | None = None,
        warnings_out: list[str] | None = None,
    ) -> tuple[bytes, str, Any, dict[str, str], dict[str, str]]:
        url = self._build_edits_url(base, exact_url=exact_url)
        profile = self._wire_profile("openai_edits", base)
        read_timeout = self._read_timeout_for(profile)
        eff_auth = self._effective_auth_mode("openai_edits", base)
        headers, qparams = cloud_http.build_auth_headers_and_params(
            api_key, auth_mode=eff_auth, model=self.model
        )
        headers = self._merged_custom_headers(headers, warnings_out)
        is_gpt_image = bool(_GPT_IMAGE_RE.search(self.model))
        core_data: dict[str, str] = {"prompt": instruction, "size": size_str, "n": "1"}
        if eff_auth != "pruna_model":
            core_data["model"] = self.model
        if is_gpt_image:
            core_data["quality"] = "medium" if quality == "turbo" else "high"
        merged_data_any = self._merged_custom_body(core_data, warnings_out)
        data: dict[str, str] = {k: str(v) for k, v in merged_data_any.items()}

        def _send_multipart(field_name: str, cur_data: dict[str, str]) -> Any:
            opened: list[Any] = []
            try:
                files = []
                for p in img_paths:
                    fh = open(p, "rb")
                    opened.append(fh)
                    files.append((field_name, (p.name, fh, _mime_from_bytes(p))))
                return self._safe_send(
                    "POST",
                    url,
                    headers=headers,
                    params=qparams or None,
                    allow_loopback=allow_loopback,
                    cancel_event=cancel_event,
                    data=cur_data,
                    files=files,
                    timeout=(12.0, read_timeout),
                )
            finally:
                for fh in opened:
                    try:
                        fh.close()
                    except OSError:
                        pass

        def _send_json_edits(cur_data: dict[str, str]) -> Any:
            # Re-verify tighter 5.5 MB raw budget before JSON Base64 (~1.33x expansion) (IMG-05)
            packed = _recompress_paths_under_budget(img_paths, 5_500_000)
            data_urls = [
                f"data:{mime};base64,{base64.b64encode(raw_b).decode('ascii')}"
                for raw_b, _name, mime in packed
            ]
            body: dict[str, Any] = dict(cur_data)
            if "n" in body:
                try:
                    body["n"] = int(body["n"])
                except (TypeError, ValueError):
                    body["n"] = 1
            body["images"] = data_urls
            return self._safe_send(
                "POST",
                url,
                headers={**headers, "Content-Type": "application/json"},
                params=qparams or None,
                allow_loopback=allow_loopback,
                cancel_event=cancel_event,
                json=body,
                timeout=(12.0, read_timeout),
            )

        def _is_explicit_multipart_rejection(status_code: int, err_low: str) -> bool:
            if status_code == 415:
                return True
            if status_code not in (400, 422):
                return False
            return any(
                phrase in err_low
                for phrase in (
                    "unsupported media type",
                    "multipart unsupported",
                    "multipart is not supported",
                    "multipart/form-data is not supported",
                    "does not support multipart",
                    "not accept multipart",
                    "send json",
                    "use application/json",
                    "expected application/json",
                    "content-type must be application/json",
                    "invalid content-type",
                    "missing boundary",
                    "no boundary",
                )
            )

        field_mode = "image[]" if len(img_paths) > 1 else "image"
        resp = _send_multipart(field_mode, data)
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("已取消云端生图任务")

        # Safe fallback on 400/415/422 validation errors (strictly unbilled):
        for _ in range(4):
            if resp.status_code not in (400, 415, 422):
                break
            err_text = getattr(resp, "text", "") or ""
            if cip.is_payload_too_large_error(resp.status_code, err_text):
                break
            bad_param = _parse_unknown_param_name(err_text)
            if bad_param and bad_param in data and bad_param in cip.ALLOWED_AUTO_STRIP_PARAMS:
                data.pop(bad_param, None)
                resp = _send_multipart(field_mode, data)
                continue
            low_e = err_text.lower()
            if field_mode == "image[]" and any(k in low_e for k in ("image", "field", "unexpected", "missing", "unprocessable")):
                field_mode = "image"
                resp = _send_multipart(field_mode, data)
                continue
            if _is_explicit_multipart_rejection(resp.status_code, low_e):
                resp = _send_json_edits(data)
                break
            break

        raw_b, ctype, payload, traces = self._check_and_unwrap_response(resp, protocol="openai_edits")
        return raw_b, ctype, payload, dict(getattr(resp, "headers", {}) or {}), traces

    def _run_openai_generations(
        self,
        base: str,
        api_key: str,
        task: CompiledTask,
        instruction: str,
        size_str: str,
        quality: str,
        img_paths: list[Path],
        *,
        allow_loopback: bool,
        cancel_event: threading.Event | None,
        exact_url: bool | None = None,
        warnings_out: list[str] | None = None,
    ) -> tuple[bytes, str, Any, dict[str, str], dict[str, str]]:
        eff_exact = self.exact_url if exact_url is None else bool(exact_url)
        url = cloud_http.build_endpoint_url(base, "/v1/images/generations", exact_url=eff_exact)
        profile = self._wire_profile("openai_generations", base)
        read_timeout = self._read_timeout_for(profile)
        eff_auth = self._effective_auth_mode("openai_generations", base)
        headers, qparams = cloud_http.build_auth_headers_and_params(
            api_key, auth_mode=eff_auth, model=self.model
        )
        headers = self._merged_custom_headers(headers, warnings_out)
        is_sf = cip.is_siliconflow_host(base)
        is_aihub_doubao = cip.is_aihubmix_host(base) and "seedream" in self.model.lower()
        is_ark = (not is_sf) and cip.is_ark_or_seedream_generations(base, self.model)

        core_body: dict[str, Any] = {"prompt": instruction}
        if eff_auth != "pruna_model":
            core_body["model"] = self.model
        if is_sf:
            core_body["image_size"] = size_str
            core_body["batch_size"] = 1
        else:
            core_body["n"] = 1
            core_body["size"] = cip.normalize_image_size(size_str)
        if is_aihub_doubao:
            core_body["response_format"] = "url"
        if _GPT_IMAGE_RE.search(self.model):
            core_body["quality"] = "medium" if quality == "turbo" else "high"
        if is_sf and img_paths:
            if len(img_paths) > 3 and warnings_out is not None:
                warnings_out.append("硅基流动单次最多支持 3 张参考图，已自动保留前 3 张。")
            slot_keys = ("image", "image2", "image3")
            for idx, p in enumerate(img_paths[:3]):
                core_body[slot_keys[idx]] = f"data:{_mime_from_bytes(p)};base64,{base64.b64encode(p.read_bytes()).decode('ascii')}"
        elif is_ark and img_paths:
            if len(img_paths) > 4 and warnings_out is not None:
                warnings_out.append("火山/Seedream 接口已自动保留前 4 张参考图。")
            encoded_refs = [
                f"data:{_mime_from_bytes(p)};base64,{base64.b64encode(p.read_bytes()).decode('ascii')}"
                for p in img_paths[:4]
            ]
            # Single ref sent as string for strict Ark/AiHubMix relays; multi-ref sent as list (CS-IMG-09).
            core_body["image"] = encoded_refs[0] if len(encoded_refs) == 1 else encoded_refs

        body = self._merged_custom_body(core_body, warnings_out)
        if is_ark:
            body = cip.strip_unsupported_seedream_keys(body)
            sd_violations = cip.validate_seedream_params(
                size=str(body.get("size") or ""),
                image_resolution=str(body.get("image_resolution") or body.get("imageResolution") or ""),
                background=str(body.get("background") or ""),
                output_format=str(body.get("output_format") or body.get("outputFormat") or ""),
            )
            if sd_violations:
                raise CloudAPIError("；".join(sd_violations), category="payload")

        resp = self._safe_send(
            "POST",
            url,
            headers={**headers, "Content-Type": "application/json"},
            params=qparams or None,
            allow_loopback=allow_loopback,
            cancel_event=cancel_event,
            json=body,
            timeout=(12.0, read_timeout),
        )
        toggled_image_shape = False
        for _ in range(3):
            if resp.status_code not in (400, 422):
                break
            err_txt = getattr(resp, "text", "") or ""
            bad_param = _parse_unknown_param_name(err_txt)
            if bad_param and bad_param in body and bad_param in cip.ALLOWED_AUTO_STRIP_PARAMS:
                body.pop(bad_param, None)
                resp = self._safe_send(
                    "POST",
                    url,
                    headers={**headers, "Content-Type": "application/json"},
                    params=qparams or None,
                    allow_loopback=allow_loopback,
                    cancel_event=cancel_event,
                    json=body,
                    timeout=(12.0, read_timeout),
                )
                continue
            # Single-string <-> list fallback when a strict Seedream relay explicitly rejects image field type
            if is_ark and not toggled_image_shape and isinstance(body.get("image"), str) and any(
                tok in err_txt.lower() for tok in ("expected list", "must be an array", "should be array", "not a list")
            ):
                toggled_image_shape = True
                body["image"] = [body["image"]]
                resp = self._safe_send(
                    "POST",
                    url,
                    headers={**headers, "Content-Type": "application/json"},
                    params=qparams or None,
                    allow_loopback=allow_loopback,
                    cancel_event=cancel_event,
                    json=body,
                    timeout=(12.0, read_timeout),
                )
                continue
            break
        raw_b, ctype, payload, traces = self._check_and_unwrap_response(resp, protocol="openai_generations")
        return raw_b, ctype, payload, dict(getattr(resp, "headers", {}) or {}), traces

    def _run_openai_chat(
        self,
        base: str,
        api_key: str,
        task: CompiledTask,
        instruction: str,
        img_paths: list[Path],
        *,
        allow_loopback: bool,
        cancel_event: threading.Event | None,
        exact_url: bool | None = None,
        warnings_out: list[str] | None = None,
    ) -> tuple[bytes, str, Any, dict[str, str], dict[str, str]]:
        eff_exact = self.exact_url if exact_url is None else bool(exact_url)
        url = cloud_http.build_endpoint_url(base, "/v1/chat/completions", exact_url=eff_exact)
        profile = self._wire_profile("openai_chat", base)
        read_timeout = self._read_timeout_for(profile)
        eff_auth = self._effective_auth_mode("openai_chat", base)
        headers, qparams = cloud_http.build_auth_headers_and_params(
            api_key, auth_mode=eff_auth, model=self.model
        )
        headers = self._merged_custom_headers(headers, warnings_out)
        content_parts: list[dict[str, Any]] = [{"type": "text", "text": instruction}]
        for p in img_paths:
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            content_parts.append({"type": "image_url", "image_url": {"url": f"data:{_mime_from_bytes(p)};base64,{b64}"}})
        core_body: dict[str, Any] = {
            "messages": [{"role": "user", "content": content_parts}],
        }
        if eff_auth != "pruna_model":
            core_body["model"] = self.model
        if (
            "openrouter.ai" in base.lower()
            or self.chat_image_config
            or cip.is_gemini_image_model(self.model)
        ):
            core_body["modalities"] = ["image", "text"]
            w, h = task.canvas_size
            core_body["image_config"] = {"aspect_ratio": _ratio_from_size(w, h)}
        body = self._merged_custom_body(core_body, warnings_out)
        resp = self._safe_send(
            "POST",
            url,
            headers={**headers, "Content-Type": "application/json"},
            params=qparams or None,
            allow_loopback=allow_loopback,
            cancel_event=cancel_event,
            json=body,
            timeout=(12.0, read_timeout),
        )
        for _ in range(3):
            if resp.status_code not in (400, 422):
                break
            bad_param = _parse_unknown_param_name(getattr(resp, "text", "") or "")
            if bad_param and bad_param in body and bad_param in cip.ALLOWED_AUTO_STRIP_PARAMS:
                body.pop(bad_param, None)
                resp = self._safe_send(
                    "POST",
                    url,
                    headers={**headers, "Content-Type": "application/json"},
                    params=qparams or None,
                    allow_loopback=allow_loopback,
                    cancel_event=cancel_event,
                    json=body,
                    timeout=(12.0, read_timeout),
                )
            else:
                break
        raw_b, ctype, payload, traces = self._check_and_unwrap_response(resp, protocol="openai_chat")
        return raw_b, ctype, payload, dict(getattr(resp, "headers", {}) or {}), traces

    @staticmethod
    def _is_trusted_callback_url(callback_url: str, submit_base: str, allowed_suffixes: tuple[str, ...]) -> bool:
        """Allow polling callbacks only on same origin or official vendor HTTPS domain; block HTTPS->HTTP downgrade."""
        try:
            ps = urllib.parse.urlsplit(submit_base)
            pc = urllib.parse.urlsplit(callback_url)
        except ValueError:
            return False
        cs = pc.scheme.lower()
        ss = ps.scheme.lower()
        if cs not in ("http", "https"):
            return False
        if ss == "https" and cs == "http":
            return False
        if cloud_http.normalized_origin_key(callback_url) == cloud_http.normalized_origin_key(submit_base):
            return True
        if cs != "https":
            return False
        ch = (pc.hostname or "").strip().rstrip(".").lower()
        for suf in allowed_suffixes:
            bare = suf.lstrip(".")
            if ch == bare or ch.endswith("." + bare):
                return True
        return False

    def _run_gemini_native(
        self,
        base: str,
        api_key: str,
        task: CompiledTask,
        instruction: str,
        img_paths: list[Path],
        *,
        allow_loopback: bool,
        cancel_event: threading.Event | None,
        exact_url: bool | None = None,
        warnings_out: list[str] | None = None,
    ) -> tuple[bytes, str, Any, dict[str, str], dict[str, str]]:
        eff_exact = self.exact_url if exact_url is None else bool(exact_url)
        clean_model = self.model.strip()
        for prefix in ("models/", "google/"):
            if clean_model.lower().startswith(prefix):
                clean_model = clean_model[len(prefix):].strip()
        if clean_model.lower().startswith("models/"):
            clean_model = clean_model[len("models/"):].strip()
        url = cloud_http.build_endpoint_url(
            base,
            f"/v1beta/models/{urllib.parse.quote(clean_model, safe='')}:generateContent",
            exact_url=eff_exact,
        )
        profile = self._wire_profile("gemini_native", base)
        read_timeout = self._read_timeout_for(profile)
        headers, qparams = cloud_http.build_auth_headers_and_params(
            api_key, auth_mode=self._effective_auth_mode("gemini_native", base), model=self.model
        )
        headers = self._merged_custom_headers(headers, warnings_out)

        def _build_body(inline_items: list[tuple[bytes, str, str]], *, include_image_config: bool = True) -> dict[str, Any]:
            parts: list[dict[str, Any]] = [{"text": instruction}]
            for raw_b, _name, mime in inline_items:
                parts.append(
                    {
                        "inlineData": {
                            "mimeType": mime,
                            "data": base64.b64encode(raw_b).decode("ascii"),
                        }
                    }
                )
            w, h = task.canvas_size
            gen_cfg: dict[str, Any] = {"responseModalities": ["TEXT", "IMAGE"]}
            if include_image_config:
                gen_cfg["imageConfig"] = {"aspectRatio": _ratio_from_size(w, h)}
            core_b: dict[str, Any] = {
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": gen_cfg,
            }
            return self._merged_custom_body(core_b, warnings_out)

        inline_entries: list[tuple[bytes, str, str]] = [
            (p.read_bytes(), p.name, _mime_from_bytes(p)) for p in img_paths
        ]
        body = _build_body(inline_entries, include_image_config=True)

        # CS-IMG-04: Preflight serialized UTF-8 byte budget (20 MB hard cap) for Gemini inlineData
        serialized_len = len(json.dumps(body, ensure_ascii=False).encode("utf-8"))
        if serialized_len > cip.GEMINI_INLINE_MAX_BODY_BYTES and inline_entries:
            for qual, edge_cap in ((75, 800), (62, 640), (50, 512)):
                inline_entries = _recompress_paths_under_budget(
                    img_paths,
                    budget_bytes=0,
                    tiers=((qual, edge_cap),),
                    allow_alpha=False,
                )
                body = _build_body(inline_entries, include_image_config=True)
                serialized_len = len(json.dumps(body, ensure_ascii=False).encode("utf-8"))
                if serialized_len <= cip.GEMINI_INLINE_MAX_BODY_BYTES:
                    if warnings_out is not None:
                        warnings_out.append("Gemini 请求总大小超过 20 MB，已自动压缩参考图后再发送。")
                    break
        if serialized_len > cip.GEMINI_INLINE_MAX_BODY_BYTES:
            raise CloudAPIError(
                f"Gemini 请求总大小（{serialized_len / 1_000_000:.1f} MB）超过 20 MB 上限，请减少参考图数量或精简描述后重试。",
                category="payload",
            )

        resp = self._safe_send(
            "POST",
            url,
            headers={**headers, "Content-Type": "application/json"},
            params=qparams or None,
            allow_loopback=allow_loopback,
            cancel_event=cancel_event,
            json=body,
            timeout=(12.0, read_timeout),
        )
        # 1-time 400 fallback stripping `imageConfig` for older Gemini endpoints (IMG-10)
        if resp.status_code == 400 and "imageconfig" in (getattr(resp, "text", "") or "").lower():
            body_no_cfg = _build_body(inline_entries, include_image_config=False)
            resp = self._safe_send(
                "POST",
                url,
                headers={**headers, "Content-Type": "application/json"},
                params=qparams or None,
                allow_loopback=allow_loopback,
                cancel_event=cancel_event,
                json=body_no_cfg,
                timeout=(12.0, read_timeout),
            )
        raw_b, ctype, payload, traces = self._check_and_unwrap_response(resp, protocol="gemini_native")
        # Surface explicit finishReason (`NO_IMAGE`, `SAFETY`, etc.) when no inline image part exists (IMG-10)
        if isinstance(payload, dict) and isinstance(payload.get("candidates"), list):
            has_img_part = False
            bad_finish = ""
            for cand in payload["candidates"]:
                if not isinstance(cand, dict):
                    continue
                fr = str(cand.get("finishReason") or "").strip().upper()
                if fr in ("IMAGE_SAFETY", "PROHIBITED_CONTENT", "NO_IMAGE", "SAFETY", "RECITATION", "BLOCKED"):
                    bad_finish = fr
                parts_list = ((cand.get("content") or {}).get("parts") if isinstance(cand.get("content"), dict) else None) or []
                for part in parts_list:
                    if isinstance(part, dict) and not part.get("thought") and (part.get("inlineData") or part.get("inline_data")):
                        has_img_part = True
                        break
            if not has_img_part and bad_finish:
                raise CloudAPIError(
                    self._safe_error(f"Gemini 未返回图片（finishReason: {bad_finish}）。"),
                    category="safety",
                    trace_ids=traces,
                )
        return raw_b, ctype, payload, dict(getattr(resp, "headers", {}) or {}), traces

    @staticmethod
    def _dashscope_valid_size(w: int, h: int) -> str:
        """Map canvas dimensions to full 8-ratio DashScope text2image sizes (IMG-11)."""
        return cip.map_dashscope_t2i_size(w, h)

    @staticmethod
    def _build_dashscope_poll_url(submit_url: str, task_id: str) -> str:
        """Build DashScope async task poll URL preserving proxy subpaths (e.g. `/dashscope/api/v1/tasks/{tid}`) (IMG-04)."""
        sp = urllib.parse.urlsplit(submit_url)
        path = sp.path.rstrip("/")
        if "/services/" in path:
            prefix = path.split("/services/", 1)[0].rstrip("/")
        else:
            prefix = re.sub(r"/tasks/.*$", "", path).rstrip("/")
            if not prefix:
                prefix = "/api/v1"
        poll_path = f"{prefix}/tasks/{urllib.parse.quote(task_id, safe='')}"
        return urllib.parse.urlunsplit((sp.scheme, sp.netloc, re.sub(r"/{2,}", "/", poll_path), "", ""))

    @staticmethod
    def _parse_strict_bool(value: Any) -> bool | None:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if value == 1:
                return True
            if value == 0:
                return False
            return None
        if isinstance(value, str):
            low = value.strip().lower()
            if low in ("true", "1", "yes", "on"):
                return True
            if low in ("false", "0", "no", "off"):
                return False
        return None

    @staticmethod
    def _map_dashscope_resolution_tier(w: int, h: int, tier: str) -> str:
        cw = max(1, int(w or 1024))
        ch = max(1, int(h or 1024))
        max_edge = 1024 if tier == "1K" else 2048
        if cw >= ch:
            out_w = max_edge
            out_h = max(512, min(max_edge, int(round((max_edge * ch / cw) / 16.0)) * 16))
        else:
            out_h = max_edge
            out_w = max(512, min(max_edge, int(round((max_edge * cw / ch) / 16.0)) * 16))
        return f"{out_w}*{out_h}"

    def _run_dashscope_image(
        self,
        base: str,
        api_key: str,
        task: CompiledTask,
        instruction: str,
        size_str: str,
        img_paths: list[Path] | None = None,
        *,
        allow_loopback: bool,
        cancel_event: threading.Event | None,
        progress_cb: ProgressCallback | None,
        exact_url: bool | None = None,
        warnings_out: list[str] | None = None,
    ) -> tuple[bytes, str, Any, dict[str, str], dict[str, str]]:
        eff_exact = self.exact_url if exact_url is None else bool(exact_url)
        refs = list(img_paths or [])
        route = cip.resolve_dashscope_route(self.model, has_refs=bool(refs))
        profile = self._wire_profile("dashscope_image", base)
        read_timeout = self._read_timeout_for(profile, is_submit=not route.is_sync)

        headers, qparams = cloud_http.build_auth_headers_and_params(
            api_key,
            auth_mode=self._effective_auth_mode("dashscope_image", base),
            model=self.model,
            extra_headers={"Content-Type": "application/json"},
        )
        headers = self._merged_custom_headers(headers, warnings_out)
        url = cloud_http.build_endpoint_url(base, route.endpoint_suffix, exact_url=eff_exact)

        if route.max_refs > 0 and len(refs) > route.max_refs and warnings_out is not None:
            warnings_out.append(f"阿里云百炼当前模型单次最多支持 {route.max_refs} 张参考图，已自动保留前 {route.max_refs} 张。")

        if route.body_family == "messages":
            content_items: list[dict[str, Any]] = []
            for p in refs[: route.max_refs]:
                content_items.append(
                    {"image": f"data:{_mime_from_bytes(p)};base64,{base64.b64encode(p.read_bytes()).decode('ascii')}"}
                )
            content_items.append({"text": instruction})
            params_obj: dict[str, Any] = {"size": size_str, "n": 1, "watermark": False}
            if route.supports_interleave and isinstance(self.custom_body, dict):
                if "enable_interleave" in self.custom_body:
                    parsed_interleave = self._parse_strict_bool(self.custom_body["enable_interleave"])
                    if parsed_interleave is not None:
                        params_obj["enable_interleave"] = parsed_interleave
                    elif warnings_out is not None:
                        warnings_out.append("自定义参数 enable_interleave 不是有效布尔值，已忽略。")
                res_tier = str(self.custom_body.get("imageResolution") or self.custom_body.get("image_resolution") or "").strip().upper()
                if res_tier in ("1K", "2K", "4K"):
                    params_obj["size"] = self._map_dashscope_resolution_tier(*task.canvas_size, res_tier)
                    if res_tier == "4K" and warnings_out is not None:
                        warnings_out.append("百炼 wan2.6-image 最高支持 2K 边长，已按画布比例自动映射为 2K 尺寸。")
            core_body: dict[str, Any] = {
                "model": self.model,
                "input": {"messages": [{"role": "user", "content": content_items}]},
                "parameters": params_obj,
            }
        elif route.body_family == "i2i":
            headers["X-DashScope-Async"] = "enable"
            ds_size = self._dashscope_valid_size(*task.canvas_size)
            data_uris = [
                f"data:{_mime_from_bytes(p)};base64,{base64.b64encode(p.read_bytes()).decode('ascii')}"
                for p in refs[: route.max_refs]
            ]
            inp_obj: dict[str, Any] = {"prompt": instruction}
            if len(data_uris) == 1:
                inp_obj["base_image_url"] = data_uris[0]
            elif data_uris:
                inp_obj["images"] = data_uris
                inp_obj["base_image_url"] = data_uris[0]
            core_body = {
                "model": self.model,
                "input": inp_obj,
                "parameters": {"size": ds_size, "n": 1, "watermark": False},
            }
        elif route.body_family == "mt_translate":
            headers["X-DashScope-Async"] = "enable"
            inp_mt: dict[str, Any] = {
                "source_lang": str(self.custom_body.get("source_lang") or "auto"),
                "target_lang": str(self.custom_body.get("target_lang") or "zh"),
            }
            if refs:
                inp_mt["image_url"] = f"data:{_mime_from_bytes(refs[0])};base64,{base64.b64encode(refs[0].read_bytes()).decode('ascii')}"
            core_body = {"model": self.model, "input": inp_mt}
        else:
            headers["X-DashScope-Async"] = "enable"
            clean_prompt = _compile_cloud_prompt_safe(
                task,
                protocol="dashscope_image",
                dropped_blank_canvas=True,
                supports_refs=False,
            )
            ds_size = self._dashscope_valid_size(*task.canvas_size)
            core_body = {
                "model": self.model,
                "input": {"prompt": clean_prompt},
                "parameters": {"size": ds_size, "n": 1},
            }

        consumed_ds_keys = {"enable_interleave", "image_resolution", "imageResolution", "source_lang", "target_lang"}
        ds_custom_body = (
            {k: v for k, v in self.custom_body.items() if k not in consumed_ds_keys}
            if isinstance(self.custom_body, dict)
            else {}
        )
        body = self._merged_custom_body(core_body, warnings_out, custom_body=ds_custom_body)
        resp = self._safe_send(
            "POST",
            url,
            headers=headers,
            params=qparams or None,
            allow_loopback=allow_loopback,
            cancel_event=cancel_event,
            json=body,
            timeout=(12.0, read_timeout),
        )
        raw_b, ctype, payload, traces = self._check_and_unwrap_response(resp, protocol="dashscope_image")
        tid = ""
        if isinstance(payload, dict):
            ds_out = payload.get("output") if isinstance(payload.get("output"), dict) else {}
            tid = str(ds_out.get("task_id") or payload.get("task_id") or "").strip()
        if tid:
            self._active_remote_task = {
                "protocol": "dashscope_image",
                "task_id": tid,
                "base": base,
                "active_key": api_key,
                "allow_loopback": allow_loopback,
                "cancelled": False,
            }
            if cancel_event and cancel_event.is_set():
                self.cancel_remote_task("dashscope_image", tid, base=base, api_key=api_key, allow_loopback=allow_loopback)
                raise InterruptedError("已取消云端生图任务")
            poll_url = self._build_dashscope_poll_url(url, tid)
            poll_hdrs = {k: v for k, v in headers.items() if k.lower() != "x-dashscope-async"}
            try:
                polled = self._poll_async_image(
                    poll_url,
                    poll_hdrs,
                    allow_loopback=allow_loopback,
                    cancel_event=cancel_event,
                    protocol="dashscope_image",
                    progress_cb=progress_cb,
                    params=qparams or None,
                )
            except CloudAPIError as exc:
                exc.billed_or_submitted = True
                raise
            except Exception as exc:
                if isinstance(exc, InterruptedError):
                    raise
                raise CloudAPIError(
                    self._safe_error(f"任务已提交（单号 {tid}），但查询结果失败（为避免重复扣费未重发）：{exc}"),
                    category="relay",
                    trace_ids={**traces, "task_id": tid},
                    billed_or_submitted=True,
                ) from exc
            return polled["bytes"], polled["ctype"], polled["payload"], polled["headers"], polled["traces"]
        return raw_b, ctype, payload, dict(getattr(resp, "headers", {}) or {}), traces

    def _run_bfl_or_fal(
        self,
        protocol: str,
        base: str,
        api_key: str,
        task: CompiledTask,
        instruction: str,
        img_paths: list[Path] | None = None,
        *,
        allow_loopback: bool,
        cancel_event: threading.Event | None,
        progress_cb: ProgressCallback | None,
        exact_url: bool | None = None,
        warnings_out: list[str] | None = None,
    ) -> tuple[bytes, str, Any, dict[str, str], dict[str, str]]:
        eff_exact = self.exact_url if exact_url is None else bool(exact_url)
        profile = self._wire_profile(protocol, base)
        submit_timeout = self._read_timeout_for(profile, is_submit=True)
        headers, qparams = cloud_http.build_auth_headers_and_params(
            api_key, auth_mode=self._effective_auth_mode(protocol, base), model=self.model
        )
        headers = self._merged_custom_headers(headers, warnings_out)
        refs = list(img_paths or [])
        low_m = self.model.lower()
        if protocol == "bfl_flux":
            clean_bfl_model = re.sub(r"^/?v1/", "", self.model.lstrip("/"), flags=re.IGNORECASE)
            url = cloud_http.build_endpoint_url(base, f"/v1/{clean_bfl_model}", exact_url=eff_exact)
            bw = max(256, min(1440, (int(task.canvas_size[0]) // 32) * 32))
            bh = max(256, min(1440, (int(task.canvas_size[1]) // 32) * 32))
            core_body: dict[str, Any] = {"prompt": instruction, "width": bw, "height": bh}
            if "kontext" in low_m and refs:
                if len(refs) > 4 and warnings_out is not None:
                    warnings_out.append("BFL Kontext 单次最多支持 4 张参考图，已自动保留前 4 张。")
                for idx, p in enumerate(refs[:4]):
                    key_name = "input_image" if idx == 0 else f"input_image_{idx + 1}"
                    core_body[key_name] = base64.b64encode(p.read_bytes()).decode("ascii")
            trusted_domains: tuple[str, ...] = ("bfl.ai",)
        else:
            url = cloud_http.build_endpoint_url(base, f"/{self.model.lstrip('/')}", exact_url=eff_exact)
            core_body = {
                "prompt": instruction,
                "image_size": {"width": int(task.canvas_size[0]), "height": int(task.canvas_size[1])},
            }
            if ("edit" in low_m or "kontext" in low_m) and refs:
                if len(refs) > 4 and warnings_out is not None:
                    warnings_out.append("Fal 接口单次最多支持 4 张参考图，已自动保留前 4 张。")
                data_uris = [
                    f"data:{_mime_from_bytes(p)};base64,{base64.b64encode(p.read_bytes()).decode('ascii')}"
                    for p in refs[:4]
                ]
                # Never send both `image_url` and `image_urls` together (IMG-07).
                if len(data_uris) == 1:
                    core_body["image_url"] = data_uris[0]
                else:
                    core_body["image_urls"] = data_uris
            trusted_domains = ("fal.run", "fal.ai")

        body = self._merged_custom_body(core_body, warnings_out)
        resp = self._safe_send(
            "POST",
            url,
            headers={**headers, "Content-Type": "application/json"},
            params=qparams or None,
            allow_loopback=allow_loopback,
            cancel_event=cancel_event,
            json=body,
            timeout=(12.0, submit_timeout),
        )
        raw_b, ctype, payload, traces = self._check_and_unwrap_response(resp, protocol=protocol)
        if isinstance(payload, dict):
            if protocol == "bfl_flux" and payload.get("polling_url"):
                poll_u = str(payload["polling_url"])
                if not self._is_trusted_callback_url(poll_u, url, trusted_domains):
                    raise CloudAPIError(
                        "BFL 返回了非同源或不受信的回调查询地址，出于密钥安全考虑已拦截。",
                        category="config",
                        trace_ids=traces,
                        billed_or_submitted=True,
                    )
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("已取消云端生图任务")
                try:
                    polled = self._poll_async_image(
                        poll_u,
                        headers,
                        allow_loopback=allow_loopback,
                        cancel_event=cancel_event,
                        protocol=protocol,
                        progress_cb=progress_cb,
                        params=qparams or None,
                    )
                except CloudAPIError as exc:
                    exc.billed_or_submitted = True
                    raise
                except Exception as exc:
                    if isinstance(exc, InterruptedError):
                        raise
                    raise CloudAPIError(
                        self._safe_error(f"异步生图已提交但轮询失败（未重发防重扣）：{exc}"),
                        category="relay",
                        trace_ids=traces,
                        billed_or_submitted=True,
                    ) from exc
                return polled["bytes"], polled["ctype"], polled["payload"], polled["headers"], polled["traces"]
            if protocol == "fal_queue" and payload.get("status_url"):
                status_u = str(payload["status_url"])
                if not self._is_trusted_callback_url(status_u, url, trusted_domains):
                    raise CloudAPIError(
                        "Fal 返回了非同源或不受信的状态查询地址，出于密钥安全考虑已拦截。",
                        category="config",
                        trace_ids=traces,
                        billed_or_submitted=True,
                    )
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("已取消云端生图任务")
                try:
                    self._poll_async_image(
                        status_u,
                        headers,
                        allow_loopback=allow_loopback,
                        cancel_event=cancel_event,
                        protocol=protocol,
                        progress_cb=progress_cb,
                        params=qparams or None,
                    )
                    res_url = str(payload.get("response_url") or "").strip()
                    if not res_url:
                        # Do NOT fall back to initial submit JSON ("未找到有效图片数据") (IMG-07)
                        raise CloudAPIError(
                            "Fal 任务已完成，但响应缺少结果拉取地址（response_url），请稍后到平台查看记录。",
                            category="relay",
                            trace_ids=traces,
                            billed_or_submitted=True,
                        )
                    if not self._is_trusted_callback_url(res_url, url, trusted_domains):
                        raise CloudAPIError(
                            "Fal 返回了非同源或不受信的结果拉取地址，出于密钥安全考虑已拦截。",
                            category="config",
                            trace_ids=traces,
                            billed_or_submitted=True,
                        )
                    r_fin = cloud_http.request_with_policy(
                        "GET",
                        res_url,
                        headers=headers,
                        params=qparams or None,
                        allow_loopback=allow_loopback,
                        allow_private_lan=self.allow_private_lan,
                        cancel_event=cancel_event,
                    ).response
                    rb2, ct2, pl2, tr2 = self._check_and_unwrap_response(r_fin, protocol=protocol)
                    return rb2, ct2, pl2, dict(getattr(r_fin, "headers", {}) or {}), tr2
                except CloudAPIError as exc:
                    exc.billed_or_submitted = True
                    raise
                except Exception as exc:
                    if isinstance(exc, InterruptedError):
                        raise
                    raise CloudAPIError(
                        self._safe_error(f"异步生图已提交但轮询/取图失败（未重发防重扣）：{exc}"),
                        category="relay",
                        trace_ids=traces,
                        billed_or_submitted=True,
                    ) from exc
        return raw_b, ctype, payload, dict(getattr(resp, "headers", {}) or {}), traces

    def _run_pollinations(
        self,
        base: str,
        api_key: str,
        task: CompiledTask,
        instruction: str,
        seed: int,
        *,
        allow_loopback: bool,
        cancel_event: threading.Event | None,
        exact_url: bool | None = None,
        warnings_out: list[str] | None = None,
    ) -> tuple[bytes, str, Any, dict[str, str], dict[str, str]]:
        eff_exact = self.exact_url if exact_url is None else bool(exact_url)
        profile = self._wire_profile("pollinations", base)
        read_timeout = self._read_timeout_for(profile)
        # Enforce encoded URL byte budget <= 1800 to avoid HTTP 414 on Chinese prompts
        raw_p = instruction
        enc_prompt = urllib.parse.quote(raw_p, safe="")
        while len(enc_prompt) > 1800 and len(raw_p) > 20:
            raw_p = raw_p[: max(20, int(len(raw_p) * 0.8))]
            enc_prompt = urllib.parse.quote(raw_p, safe="")
        w, h = task.canvas_size
        headers, qparams = cloud_http.build_auth_headers_and_params(
            api_key, auth_mode=self._effective_auth_mode("pollinations", base)
        )
        headers = self._merged_custom_headers(headers, warnings_out)
        sp = urllib.parse.urlsplit(base)
        existing_pairs = urllib.parse.parse_qsl(sp.query, keep_blank_values=True)
        existing_keys = {k.lower() for k, _ in existing_pairs}
        if eff_exact:
            final_path = sp.path or "/"
            url = urllib.parse.urlunsplit((sp.scheme, sp.netloc, final_path, sp.query, ""))
        else:
            clean_path = re.sub(r"/(?:prompt|image)(?:/.*)?$", "", sp.path.rstrip("/"), flags=re.IGNORECASE)
            path_prefix = "/image" if "gen.pollinations.ai" in (sp.hostname or "").lower() else "/prompt"
            final_path = re.sub(r"/{2,}", "/", f"{clean_path}{path_prefix}/{enc_prompt}")
            for dk, dv in (
                ("width", str(w)),
                ("height", str(h)),
                ("seed", str(seed)),
                ("model", self.model),
                ("nologo", "true"),
            ):
                if dk not in existing_keys:
                    existing_pairs.append((dk, dv))
            url = urllib.parse.urlunsplit((sp.scheme, sp.netloc, final_path, urllib.parse.urlencode(existing_pairs), ""))
        resp = cloud_http.request_with_policy(
            "GET",
            url,
            headers=headers,
            params=qparams or None,
            timeout=(12.0, read_timeout),
            allow_loopback=allow_loopback,
            allow_private_lan=self.allow_private_lan,
            cancel_event=cancel_event,
        ).response
        raw_b, ctype, payload, traces = self._check_and_unwrap_response(resp, protocol="pollinations")
        return raw_b, ctype, payload, dict(getattr(resp, "headers", {}) or {}), traces

    def _upload_comfyui_refs(
        self,
        root_base: str,
        headers: dict[str, str],
        qparams: dict[str, str],
        img_paths: list[Path],
        *,
        allow_loopback: bool,
        cancel_event: threading.Event | None,
    ) -> list[str]:
        """Upload reference images to ComfyUI `/upload/image` and return server-assigned names (CS-IMG-11)."""
        uploaded: list[str] = []
        up_url = cip.build_comfyui_url(root_base, "/upload/image", qparams or None)
        for p in img_paths[:4]:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消云端生图任务")
            with open(p, "rb") as fh:
                resp = self._safe_send(
                    "POST",
                    up_url,
                    headers=headers,
                    allow_loopback=allow_loopback,
                    cancel_event=cancel_event,
                    files={"image": (p.name, fh, _mime_from_bytes(p))},
                    data={"overwrite": "true"},
                    timeout=(10.0, 60.0),
                )
            if resp.status_code != 200:
                err_b = _extract_response_bytes(resp)
                err_txt = cloud_http.decode_bytes_with_charset(
                    err_b, str((resp.headers or {}).get("Content-Type") or "")
                )[:240]
                raise CloudAPIError(
                    self._safe_error(f"ComfyUI 上传参考图失败（HTTP {resp.status_code}）：{err_txt or '请检查节点或文件限制'}"),
                    category="auth" if resp.status_code in (401, 403) else "relay",
                    status_code=resp.status_code,
                    retryable=False,
                )
            raw_b = _extract_response_bytes(resp)
            txt = cloud_http.decode_bytes_with_charset(raw_b, str((resp.headers or {}).get("Content-Type") or ""))
            try:
                info = json.loads(txt) if txt else {}
            except ValueError:
                info = {}
            name = str(info.get("name") or "").strip()
            sub = str(info.get("subfolder") or "").strip().strip("/")
            if not name:
                raise CloudAPIError("ComfyUI 上传参考图成功但未返回文件名，已中止提交。", category="relay", retryable=False)
            uploaded.append(f"{sub}/{name}" if sub else name)
        return uploaded

    def _run_comfyui(
        self,
        base: str,
        api_key: str,
        task: CompiledTask,
        instruction: str,
        seed: int,
        *,
        allow_loopback: bool,
        cancel_event: threading.Event | None,
        progress_cb: ProgressCallback | None,
        img_paths: list[Path] | None = None,
        exact_url: bool | None = None,
        warnings_out: list[str] | None = None,
    ) -> tuple[bytes, str, Any, dict[str, str], dict[str, str]]:
        eff_exact = self.exact_url if exact_url is None else bool(exact_url)
        profile = self._wire_profile("comfyui", base)
        submit_timeout = self._read_timeout_for(profile, is_submit=True)
        headers, qparams = cloud_http.build_auth_headers_and_params(
            api_key, auth_mode=self._effective_auth_mode("comfyui", base)
        )
        headers = self._merged_custom_headers(headers, warnings_out)
        sp_root = urllib.parse.urlsplit(base.strip())
        root_base = urllib.parse.urlunsplit(
            (sp_root.scheme, sp_root.netloc, re.sub(r"/prompt/?$", "", sp_root.path.rstrip("/"), flags=re.IGNORECASE), sp_root.query, "")
        )
        custom_wf_raw = self.comfyui_workflow
        custom_wf: dict[str, Any] | None = None
        if isinstance(custom_wf_raw, str) and custom_wf_raw.strip():
            try:
                loaded_wf = json.loads(custom_wf_raw)
                if isinstance(loaded_wf, dict):
                    custom_wf = loaded_wf
                elif warnings_out is not None:
                    warnings_out.append("自定义 ComfyUI 工作流必须是 JSON 对象，已回退默认模板。")
            except ValueError:
                if warnings_out is not None:
                    warnings_out.append("自定义 ComfyUI 工作流 JSON 解析失败，已回退默认模板。")
        elif isinstance(custom_wf_raw, dict):
            custom_wf = custom_wf_raw

        object_info: dict[str, Any] = {}
        ckpt_name = self.model.strip()

        def _fetch_node_object_info(node_type: str) -> dict[str, Any]:
            quoted_nt = urllib.parse.quote(node_type, safe="")
            oi_url = cip.build_comfyui_url(root_base, f"/object_info/{quoted_nt}", qparams or None)
            oi_resp = cloud_http.request_with_policy(
                "GET",
                oi_url,
                headers=headers,
                allow_loopback=allow_loopback,
                allow_private_lan=self.allow_private_lan,
                max_retries=0,
                timeout=(5.0, 8.0),
                cancel_event=cancel_event,
            ).response
            if oi_resp.status_code == 200:
                oi_bytes = cloud_http.decode_response_content(oi_resp)
                oi_ctype = str((oi_resp.headers or {}).get("Content-Type") or "")
                oi_data = json.loads(cloud_http.decode_bytes_with_charset(oi_bytes, oi_ctype)) if oi_bytes else {}
                if isinstance(oi_data, dict):
                    return oi_data
            return {}

        # Fetch /object_info for UI-format workflow node types with list widgets (so KSampler seed/control align)
        if custom_wf is not None and isinstance(custom_wf.get("nodes"), list):
            needed_types: list[str] = []
            seen_types: set[str] = set()
            for nd in custom_wf.get("nodes") or []:
                if not isinstance(nd, dict):
                    continue
                raw_mode = nd.get("mode")
                try:
                    nd_mode = int(raw_mode) if raw_mode is not None and not isinstance(raw_mode, bool) else 0
                except (TypeError, ValueError):
                    nd_mode = 0
                if nd_mode in (2, 4):
                    continue
                ntype = str(nd.get("type") or "").strip()
                if not ntype or ntype in ("PrimitiveNode", "Note", "Reroute") or ntype in seen_types:
                    continue
                wvals = nd.get("widgets_values")
                if isinstance(wvals, list) and wvals:
                    seen_types.add(ntype)
                    needed_types.append(ntype)
            for ntype in needed_types[:24]:
                try:
                    oi_part = _fetch_node_object_info(ntype)
                    if oi_part:
                        object_info.update(oi_part)
                except Exception:
                    pass

        # Probe first installed checkpoint if user left default placeholder / empty name
        if custom_wf is None and (not ckpt_name or ckpt_name in ("default", "gpt-image-1", "auto")):
            try:
                oi_data = _fetch_node_object_info("CheckpointLoaderSimple")
                if oi_data:
                    object_info.update(oi_data)
                ckpts = (
                    ((oi_data.get("CheckpointLoaderSimple") or {}).get("input") or {})
                    .get("required", {})
                    .get("ckpt_name", [[]])[0]
                )
                if isinstance(ckpts, list) and ckpts:
                    ckpt_name = str(ckpts[0])
            except Exception:
                pass
        if not ckpt_name:
            ckpt_name = "v1-5-pruned-emaonly.safetensors"

        w = max(64, (int(task.canvas_size[0]) // 64) * 64)
        h = max(64, (int(task.canvas_size[1]) // 64) * 64)

        if custom_wf is not None:
            try:
                api_graph = cip.convert_comfyui_ui_to_api(custom_wf, object_info=object_info or None, seed=int(seed))
            except ValueError as exc:
                raise CloudAPIError(
                    f"自定义 ComfyUI 工作流格式无效：{exc}",
                    category="payload",
                ) from exc
            if not api_graph or not any(isinstance(n, dict) and n.get("class_type") for n in api_graph.values()):
                raise CloudAPIError(
                    "自定义 ComfyUI 工作流为空或缺少有效节点，请检查工作流 JSON 后重试。",
                    category="payload",
                )
            has_load_image = any(
                isinstance(n, dict) and str(n.get("class_type") or "") == "LoadImage"
                for n in api_graph.values()
            )
            uploaded_names: list[str] = []
            if has_load_image and img_paths:
                uploaded_names = self._upload_comfyui_refs(
                    root_base, headers, qparams, list(img_paths),
                    allow_loopback=allow_loopback, cancel_event=cancel_event,
                )
            patched_graph, _bound = cip.inject_comfyui_prompt_and_refs(
                api_graph, instruction, uploaded_names, seed=int(seed), width=w, height=h
            )
            prompt_graph = patched_graph
        else:
            prompt_graph = {
                "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt_name}},
                "2": {"class_type": "CLIPTextEncode", "inputs": {"text": instruction, "clip": ["1", 1]}},
                "3": {"class_type": "CLIPTextEncode", "inputs": {"text": "blurry, watermark, text, deformed", "clip": ["1", 1]}},
                "4": {"class_type": "EmptyLatentImage", "inputs": {"width": w, "height": h, "batch_size": 1}},
                "5": {
                    "class_type": "KSampler",
                    "inputs": {
                        "seed": int(seed),
                        "steps": 20,
                        "cfg": 7.0,
                        "sampler_name": "euler",
                        "scheduler": "normal",
                        "denoise": 1.0,
                        "model": ["1", 0],
                        "positive": ["2", 0],
                        "negative": ["3", 0],
                        "latent_image": ["4", 0],
                    },
                },
                "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
                "7": {"class_type": "SaveImage", "inputs": {"filename_prefix": "naiwa", "images": ["6", 0]}},
            }

        # Pre-assign client UUID4 `prompt_id` & `client_id` so timeouts/cancels can delete queued jobs (CS-IMG-07)
        client_prompt_id = str(uuid.uuid4())
        client_id = f"naiwa-{uuid.uuid4().hex[:12]}"
        workflow = {
            "prompt": prompt_graph,
            "prompt_id": client_prompt_id,
            "client_id": client_id,
        }
        self._active_remote_task = {
            "protocol": "comfyui",
            "task_id": client_prompt_id,
            "base": root_base,
            "active_key": api_key,
            "allow_loopback": allow_loopback,
            "cancelled": False,
        }
        p_url = base if eff_exact else cip.build_comfyui_url(root_base, "/prompt", qparams or None)
        p_extra_qparams: dict[str, str] | None = None
        if eff_exact and qparams:
            existing_qkeys = {k.lower() for k, _ in urllib.parse.parse_qsl(urllib.parse.urlsplit(p_url).query, keep_blank_values=True)}
            missing_q = {k: v for k, v in qparams.items() if k.lower() not in existing_qkeys}
            if missing_q:
                p_extra_qparams = missing_q
        try:
            resp = self._safe_send(
                "POST",
                p_url,
                headers={**headers, "Content-Type": "application/json"},
                params=p_extra_qparams,
                allow_loopback=allow_loopback,
                cancel_event=cancel_event,
                json=workflow,
                timeout=(12.0, submit_timeout),
            )
        except (requests.exceptions.Timeout, TimeoutError, InterruptedError):
            self.cancel_remote_task("comfyui", client_prompt_id, base=root_base, api_key=api_key, allow_loopback=allow_loopback)
            raise
        raw_b, ctype, payload, traces = self._check_and_unwrap_response(resp, protocol="comfyui", dialect="comfyui")
        prompt_id = str((payload or {}).get("prompt_id") or "").strip() if isinstance(payload, dict) else ""
        if not prompt_id:
            return raw_b, ctype, payload, dict(getattr(resp, "headers", {}) or {}), traces
        self._active_remote_task["task_id"] = prompt_id

        if cancel_event and cancel_event.is_set():
            self.cancel_remote_task("comfyui", prompt_id, base=root_base, api_key=api_key, allow_loopback=allow_loopback)
            raise InterruptedError("已取消云端生图任务")

        # Pure HTTP `/history/{prompt_id}` polling preserving base query parameters (IMG-07, IMG-09)
        hist_url = cip.build_comfyui_url(
            root_base, f"/history/{urllib.parse.quote(prompt_id, safe='')}", qparams or None
        )
        deadline = time.time() + 240.0
        while time.time() < deadline:
            if cancel_event and cancel_event.is_set():
                self.cancel_remote_task("comfyui", prompt_id, base=root_base, api_key=api_key, allow_loopback=allow_loopback)
                raise InterruptedError("已取消云端生图任务")
            try:
                h_resp = cloud_http.request_with_policy(
                    "GET",
                    hist_url,
                    headers=headers,
                    allow_loopback=allow_loopback,
                    allow_private_lan=self.allow_private_lan,
                    allow_404_grace_sec=10.0,
                    cancel_event=cancel_event,
                    deadline=deadline,
                ).response
                _, _, h_payload, h_traces = self._check_and_unwrap_response(h_resp, protocol="comfyui", dialect="comfyui")
            except InterruptedError:
                self.cancel_remote_task("comfyui", prompt_id, base=root_base, api_key=api_key, allow_loopback=allow_loopback)
                raise
            except CloudAPIError as exc:
                exc.billed_or_submitted = True
                raise
            except Exception as exc:
                raise CloudAPIError(
                    self._safe_error(f"ComfyUI 任务已提交（{prompt_id}），但查询结果失败（未重发）：{exc}"),
                    category="relay",
                    trace_ids={**traces, "prompt_id": prompt_id},
                    billed_or_submitted=True,
                ) from exc
            if isinstance(h_payload, dict) and prompt_id in h_payload:
                entry = h_payload[prompt_id] or {}
                status_obj = entry.get("status") if isinstance(entry.get("status"), dict) else {}
                if str(status_obj.get("status_str") or "").lower() == "error":
                    raise CloudAPIError(
                        self._safe_error(f"ComfyUI 工作流执行失败：{status_obj.get('messages') or '未知节点错误'}"),
                        category="relay",
                        trace_ids={**h_traces, "prompt_id": prompt_id},
                        billed_or_submitted=True,
                    )
                outputs = entry.get("outputs") or {}
                if isinstance(outputs, dict):
                    for node_out in outputs.values():
                        if not isinstance(node_out, dict):
                            continue
                        imgs = node_out.get("images")
                        if isinstance(imgs, list) and imgs and isinstance(imgs[0], dict) and isinstance(imgs[0].get("filename"), str) and imgs[0]["filename"].strip():
                            clean_fname = re.sub(r"[\x00-\x1f\x7f]+", "", imgs[0]["filename"]).strip()
                            if not clean_fname:
                                continue
                            raw_sub = imgs[0].get("subfolder")
                            raw_typ = imgs[0].get("type")
                            view_query: dict[str, str] = {
                                "filename": clean_fname,
                                "subfolder": re.sub(r"[\x00-\x1f\x7f]+", "", raw_sub).strip() if isinstance(raw_sub, str) else "",
                                "type": re.sub(r"[\x00-\x1f\x7f]+", "", raw_typ).strip() if isinstance(raw_typ, str) and raw_typ.strip() else "output",
                            }
                            if qparams:
                                view_query.update(qparams)
                            view_url = cip.build_comfyui_url(root_base, "/view", view_query)
                            v_bytes = self._download_cloud_image(
                                view_url,
                                allow_loopback,
                                cancel_event,
                                extra_headers=headers,
                                api_base=root_base,
                            )
                            v_magic = cloud_parsers.sniff_magic_bytes(v_bytes)
                            v_mime = f"image/{v_magic}" if v_magic in ("png", "jpeg", "webp", "gif", "avif", "bmp", "heic") else "application/octet-stream"
                            return v_bytes, v_mime, h_payload, dict(getattr(h_resp, "headers", {}) or {}), h_traces
                    # Fail promptly when workflow finished with empty outputs instead of waiting 240s (IMG-07)
                    if outputs or bool(status_obj.get("completed")):
                        raise CloudAPIError(
                            "ComfyUI 工作流已完成，但未产生任何图片输出，请检查 SaveImage/PreviewImage 节点连接。",
                            category="relay",
                            trace_ids={**h_traces, "prompt_id": prompt_id},
                            billed_or_submitted=True,
                        )
            if progress_cb:
                progress_cb(58, 100, "ComfyUI 工作流正在执行中…")
            if cancel_event is not None:
                if cancel_event.wait(timeout=1.5):
                    self.cancel_remote_task("comfyui", prompt_id, base=root_base, api_key=api_key, allow_loopback=allow_loopback)
                    raise InterruptedError("已取消云端生图任务")
            else:
                time.sleep(1.5)
        self.cancel_remote_task("comfyui", prompt_id, base=root_base, api_key=api_key, allow_loopback=allow_loopback)
        raise CloudAPIError("ComfyUI 轮询等待超时。", category="timeout", trace_ids=traces, billed_or_submitted=True)

    def generate_image(
        self,
        task: CompiledTask,
        output_path: Path,
        quality: str = "turbo",
        seed: int | None = None,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        proc_register: ProcRegisterCallback | None = None,
        preserve_full_ref: bool = False,
    ) -> GenerationResult:
        protocol_init = self._resolve_protocol()
        key_optional = cloud_http.is_cloud_key_optional(
            self.api_base, self.model, protocol_init, self.auth_mode
        )
        if not self.api_base or (not self.api_key and not key_optional):
            raise CloudAPIError(
                "云端接口尚未填写基础地址或访问密钥（API Key），请先在「设置 → 生图引擎」中配置。",
                category="config",
            )

        t0 = time.time()
        use_seed = seed if seed is not None else random.randint(100000, 999999999)
        # Serialize progress updates monotonically so heartbeat never regresses polling milestones
        prog_lock = threading.Lock()
        max_pct = [0]

        def _safe_progress(pct: int, tot: int, text: str) -> None:
            if progress_cb is None:
                return
            with prog_lock:
                if pct < max_pct[0]:
                    pct = max_pct[0]
                else:
                    max_pct[0] = pct
            progress_cb(pct, tot, text)

        if progress_cb:
            _safe_progress(20, 100, "正在准备参考图并请求云端生图接口…")

        # Heartbeat thread advances progress smoothly 20% -> 82% during long cloud wait (IMG-29)
        hb_stop = threading.Event()
        hb_thread: threading.Thread | None = None

        tmp_files: list[Path] = []
        bases: list[tuple[str, bool]] = [(self.api_base, self.exact_url)]
        if self.backup_base and self.backup_base != self.api_base:
            bases.append((self.backup_base, self.backup_exact_url))
        keys = cloud_http.split_key_pool(self.api_key, self.key_pool_mode) or [""]
        warnings: list[str] = []

        try:
            if progress_cb is not None:
                def _heartbeat() -> None:
                    while not hb_stop.wait(timeout=2.0):
                        if cancel_event and cancel_event.is_set():
                            return
                        elapsed = time.time() - t0
                        pct = min(82, 20 + int(62 * (1.0 - math.exp(-elapsed / 45.0))))
                        _safe_progress(pct, 100, f"云端正在绘制中（已等待 {int(elapsed)} 秒）…")

                hb_thread = threading.Thread(target=_heartbeat, name="naiwa-cloud-heartbeat", daemon=True)
                hb_thread.start()
            canvas_dir = self.tmp_dir or output_path.parent
            key_pool_state = cip.get_global_key_pool_state()
            self._active_remote_task = None
            prepared_sig: tuple[bool, bool, int | None, int | None, int | None] | None = None
            img_paths: list[Path] = []
            did_drop_blank = False
            blacklist = cloud_parsers.InputFingerprintBlacklist()

            def _prepare_for_target(
                target_proto: str,
                target_base: str,
                *,
                budget_override: int | None = None,
                max_edge_override: int | None = None,
                quality_override: int | None = None,
            ) -> tuple[list[Path], bool, str, bool]:
                nonlocal img_paths, did_drop_blank, blacklist, prepared_sig
                drop_blank_cur = (
                    not preserve_full_ref
                    and task.reference_strategy != "direct_style_embed"
                )
                is_json_b64_cur = target_proto in (
                    "openai_chat",
                    "gemini_native",
                    "dashscope_image",
                    "bfl_flux",
                    "fal_queue",
                ) or (
                    target_proto == "openai_generations"
                    and (
                        cip.is_siliconflow_host(target_base)
                        or cip.is_ark_or_seedream_generations(target_base, self.model)
                    )
                )
                new_sig = (drop_blank_cur, is_json_b64_cur, budget_override, max_edge_override, quality_override)
                if prepared_sig != new_sig or budget_override is not None or not img_paths:
                    old_tmp = list(tmp_files)
                    tmp_files.clear()
                    for otp in old_tmp:
                        if otp and otp.exists():
                            try:
                                otp.unlink(missing_ok=True)
                            except OSError:
                                pass
                    new_paths, new_tmp, new_dropped = _prepare_cloud_reference_inputs(
                        task,
                        canvas_dir,
                        drop_blank_canvas=drop_blank_cur,
                        preserve_full_ref=preserve_full_ref,
                        is_json_base64=is_json_b64_cur,
                        budget_bytes_override=budget_override,
                        max_edge_override=max_edge_override,
                        quality_override=quality_override,
                        allow_alpha=(target_proto != "gemini_native" or budget_override is None),
                    )
                    tmp_files.extend(new_tmp)
                    img_paths = new_paths
                    did_drop_blank = new_dropped
                    prepared_sig = new_sig

                has_wf_load_image = False
                if target_proto == "comfyui" and self.comfyui_workflow:
                    wf_obj = self.comfyui_workflow
                    if isinstance(wf_obj, str):
                        try:
                            wf_obj = json.loads(wf_obj)
                        except ValueError:
                            wf_obj = None
                    if isinstance(wf_obj, dict):
                        wf_str = json.dumps(wf_obj)
                        has_wf_load_image = '"LoadImage"' in wf_str
                supports_refs_cur = cip.resolve_image_request_supports_refs(
                    target_proto,
                    target_base,
                    self.model,
                    has_refs=bool(img_paths),
                    has_comfyui_load_image=has_wf_load_image,
                )
                instr_cur = _compile_cloud_prompt_safe(
                    task,
                    protocol=target_proto,
                    dropped_blank_canvas=did_drop_blank,
                    supports_refs=supports_refs_cur,
                )
                bl_cur = cloud_parsers.InputFingerprintBlacklist()
                bl_cur.add_prompt_urls(instr_cur)
                for p in img_paths:
                    try:
                        bl_cur.add_bytes(p.read_bytes())
                    except OSError:
                        pass
                blacklist = bl_cur
                return img_paths, did_drop_blank, instr_cur, supports_refs_cur

            img_paths, did_drop_blank, instruction, supports_refs_init = _prepare_for_target(
                protocol_init, self.api_base
            )
            if task.reference_images and not supports_refs_init:
                warnings.append("当前协议/模型不支持附带参考图，已自动切换为纯文字描述生成。")

            last_err: Exception | None = None
            raw_b = b""
            ctype = ""
            payload: Any = None
            resp_hdrs: dict[str, str] = {}
            traces: dict[str, str] = {}
            used_base = self.api_base
            used_proto = protocol_init
            allow_loopback_final = False
            pending_audit_open = False
            audit_terminal_written = False
            last_key_receipt: dict[str, Any] | None = None
            last_secret_tuple: tuple[str, ...] = self._collect_secret_values()

            def _write_cancelled_audit() -> None:
                nonlocal audit_terminal_written, pending_audit_open
                if pending_audit_open and not audit_terminal_written:
                    audit_terminal_written = True
                    pending_audit_open = False
                    cloud_http.append_cloud_audit_record(
                        self.data_dir,
                        {
                            "kind": "image",
                            "protocol": used_proto if "used_proto" in locals() else protocol_init,
                            "api_base": used_base if "used_base" in locals() else self.api_base,
                            "model": self.model,
                            "status": "cancelled",
                            "category": "cancelled",
                            "key_receipt": last_key_receipt if "last_key_receipt" in locals() else None,
                        },
                        extra_secrets=last_secret_tuple if "last_secret_tuple" in locals() else self._collect_secret_values(),
                    )

            for b_idx, (cur_base, cur_exact) in enumerate(bases):
                used_base = cur_base
                used_proto = self._resolve_protocol(cur_base)
                size_str = self._map_size(task, used_proto, base=cur_base)

                # IMG-16: Guard against leaking primary API key to an unrelated third-party backup domain.
                if b_idx > 0:
                    if self.backup_api_key:
                        raw_key_for_base = self.backup_api_key
                    elif _same_credential_domain(self.api_base, cur_base) or self.backup_share_key:
                        raw_key_for_base = self.api_key
                    else:
                        warnings.append(
                            "备用地址与主地址不属于同一平台域名且未配置独立备用密钥，为防止密钥泄露已跳过自动切换。"
                        )
                        if last_err is not None:
                            raise last_err
                        raise CloudAPIError(
                            "备用地址与主地址不属于同一域名且未配置独立备用密钥（cloud_backup_api_key）。",
                            category="config",
                        )
                else:
                    raw_key_for_base = self.api_key

                # IMG-06: Re-prepare reference images, prompt numbering & blacklist when protocol/budget differs!
                if b_idx > 0:
                    img_paths, did_drop_blank, instruction, supports_refs_cur = _prepare_for_target(
                        used_proto, cur_base
                    )
                    if task.reference_images and not supports_refs_cur:
                        warnings.append("备用线路不支持附带参考图，已自动切换为纯文字描述生成。")

                allow_loopback = _is_loopback_host(cur_base)
                allow_loopback_final = allow_loopback

                # Pre-proxy strict SSRF validation + Fake-IP proxy classification
                if _resolve_safe_public_ips is not _ORIG_RESOLVE_SAFE_PUBLIC_IPS:
                    _use_proxy, safe_cands, block_reason = cloud_http.resolve_request_targets(
                        cur_base,
                        allow_loopback=allow_loopback,
                        allow_private_lan=self.allow_private_lan,
                        ip_resolver=_resolve_safe_public_ips,
                    )
                else:
                    _use_proxy, safe_cands, block_reason = cloud_http.resolve_request_targets(
                        cur_base,
                        allow_loopback=allow_loopback,
                        allow_private_lan=self.allow_private_lan,
                        getaddrinfo_fn=socket.getaddrinfo,
                    )
                if not safe_cands:
                    is_dns_only = (
                        block_reason
                        and ("域名解析" in block_reason or "未返回可用解析" in block_reason)
                        and "安全校验" not in block_reason
                        and "拦截" not in block_reason
                    )
                    if is_dns_only and b_idx + 1 < len(bases):
                        last_err = CloudAPIError(block_reason, category="network")
                        warnings.append("主地址域名解析失败，已自动切换至备用地址。")
                        continue
                    raise CloudAPIError(
                        block_reason or "云端接口地址未通过安全校验（已拦截非法或内网地址）。",
                        category="config",
                    )

                base_keys = cloud_http.split_key_pool(raw_key_for_base, self.key_pool_mode) or [""]
                key_scope = key_pool_state.scope_hash(used_proto, cur_base)
                ordered_keys = key_pool_state.ordered_candidates(key_scope, base_keys)
                failover_base = False
                for pos_idx, (orig_k_idx, cur_key) in enumerate(ordered_keys):
                    rate_limit_retries = 0
                    payload_retries = 0
                    receipt = key_pool_state.build_receipt(orig_k_idx, cur_key).to_audit_dict()
                    last_key_receipt = receipt
                    last_secret_tuple = self._collect_secret_values(cur_key)
                    while True:
                        try:
                            # Pre-write pending billing intent before unbilled submit POST
                            pending_audit_open = True
                            audit_terminal_written = False
                            cloud_http.append_cloud_audit_record(
                                self.data_dir,
                                {
                                    "kind": "image",
                                    "phase": "pending",
                                    "protocol": used_proto,
                                    "api_base": used_base,
                                    "model": self.model,
                                    "key_receipt": receipt,
                                },
                                extra_secrets=last_secret_tuple,
                            )
                            if used_proto == "openai_generations":
                                raw_b, ctype, payload, resp_hdrs, traces = self._run_openai_generations(
                                    cur_base, cur_key, task, instruction, size_str, quality, img_paths,
                                    allow_loopback=allow_loopback, cancel_event=cancel_event,
                                    exact_url=cur_exact, warnings_out=warnings,
                                )
                            elif used_proto == "openai_chat":
                                raw_b, ctype, payload, resp_hdrs, traces = self._run_openai_chat(
                                    cur_base, cur_key, task, instruction, img_paths,
                                    allow_loopback=allow_loopback, cancel_event=cancel_event,
                                    exact_url=cur_exact, warnings_out=warnings,
                                )
                            elif used_proto == "gemini_native":
                                raw_b, ctype, payload, resp_hdrs, traces = self._run_gemini_native(
                                    cur_base, cur_key, task, instruction, img_paths,
                                    allow_loopback=allow_loopback, cancel_event=cancel_event,
                                    exact_url=cur_exact, warnings_out=warnings,
                                )
                            elif used_proto == "dashscope_image":
                                raw_b, ctype, payload, resp_hdrs, traces = self._run_dashscope_image(
                                    cur_base, cur_key, task, instruction, size_str, img_paths,
                                    allow_loopback=allow_loopback, cancel_event=cancel_event, progress_cb=_safe_progress,
                                    exact_url=cur_exact, warnings_out=warnings,
                                )
                            elif used_proto in ("bfl_flux", "fal_queue"):
                                raw_b, ctype, payload, resp_hdrs, traces = self._run_bfl_or_fal(
                                    used_proto, cur_base, cur_key, task, instruction, img_paths,
                                    allow_loopback=allow_loopback, cancel_event=cancel_event, progress_cb=_safe_progress,
                                    exact_url=cur_exact, warnings_out=warnings,
                                )
                            elif used_proto == "pollinations":
                                raw_b, ctype, payload, resp_hdrs, traces = self._run_pollinations(
                                    cur_base, cur_key, task, instruction, use_seed,
                                    allow_loopback=allow_loopback, cancel_event=cancel_event,
                                    exact_url=cur_exact, warnings_out=warnings,
                                )
                            elif used_proto == "comfyui":
                                raw_b, ctype, payload, resp_hdrs, traces = self._run_comfyui(
                                    cur_base, cur_key, task, instruction, use_seed,
                                    allow_loopback=allow_loopback, cancel_event=cancel_event, progress_cb=_safe_progress,
                                    img_paths=img_paths, exact_url=cur_exact, warnings_out=warnings,
                                )
                            else:
                                raw_b, ctype, payload, resp_hdrs, traces = self._run_openai_edits(
                                    cur_base, cur_key, task, instruction, size_str, quality, img_paths,
                                    allow_loopback=allow_loopback, cancel_event=cancel_event,
                                    exact_url=cur_exact, warnings_out=warnings,
                                )
                            key_pool_state.mark_success(key_scope, orig_k_idx, cur_key)
                            last_err = None
                            break
                        except InterruptedError:
                            raise
                        except (requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError) as net_exc:
                            if cancel_event and cancel_event.is_set():
                                raise InterruptedError("已取消云端生图任务") from net_exc
                            # Pre-connect / TCP failure (NOT ReadTimeout!) -> safe to failover to backup host
                            last_err = CloudAPIError(
                                self._safe_error(f"连接主地址失败：{net_exc}"),
                                category="network",
                            )
                            if b_idx + 1 < len(bases):
                                warnings.append("主地址无法建立连接，已自动切换至备用地址。")
                                failover_base = True
                                break
                            raise last_err from net_exc
                        except CloudAPIError as exc:
                            last_err = exc
                            # NEVER re-submit an already billed/submitted async task on polling/relay errors!
                            if getattr(exc, "billed_or_submitted", False):
                                raise
                            # CS-PROV-09: Update key cooldown table for auth / billing / rate-limit errors.
                            if exc.category in ("auth", "billing", "rate_limit"):
                                key_pool_state.mark_failure(
                                    key_scope, cur_key, exc.category, retry_after=exc.retry_after
                                )
                            # CS-PROV-12: Adaptive recompression retry on strictly unbilled 413 / image-too-large (max 2).
                            if (
                                cip.is_payload_too_large_error(exc.status_code, str(exc))
                                and payload_retries < len(cip.ADAPTIVE_RECOMPRESS_TIERS)
                                and img_paths
                            ):
                                tier_budget, tier_edge, tier_qual = cip.ADAPTIVE_RECOMPRESS_TIERS[payload_retries]
                                payload_retries += 1
                                img_paths, did_drop_blank, instruction, _ = _prepare_for_target(
                                    used_proto,
                                    cur_base,
                                    budget_override=tier_budget,
                                    max_edge_override=tier_edge,
                                    quality_override=tier_qual,
                                )
                                warnings.append(
                                    f"参考图请求体过大（HTTP {exc.status_code or 413}），已自动压缩至 ≤{tier_budget / 1_000_000:.1f} MB 重试（第 {payload_retries} 次）。"
                                )
                                continue
                            # Rotate keys on unbilled auth/billing/rate-limit errors; NEVER retry 410 or timeout!
                            if (
                                pos_idx + 1 < len(ordered_keys)
                                and (exc.status_code in (401, 402, 403, 429) or exc.category in ("auth", "billing", "rate_limit"))
                                and exc.category != "deprecated"
                            ):
                                break
                            # Single/last-key unbilled rate-limit backoff (CS-PROV-03 & IMG-13):
                            # Retry HTTP 429 or HTTP 200 inner rate_limit, NEVER retry billing/quota-exhausted 429!
                            if (
                                (exc.status_code == 429 or exc.category == "rate_limit")
                                and exc.category not in ("billing", "deprecated")
                                and rate_limit_retries < 2
                            ):
                                rate_limit_retries += 1
                                wait_s = min(10.0, exc.retry_after) if exc.retry_after is not None else float(rate_limit_retries)
                                if cancel_event is not None:
                                    if cancel_event.wait(timeout=wait_s):
                                        raise InterruptedError("已取消云端生图任务") from exc
                                else:
                                    time.sleep(wait_s)
                                continue
                            # CS-PROV-03: Failover to backup domain on unbilled status codes OR HTTP 200 inner auth/billing/rate_limit errors
                            if (
                                b_idx + 1 < len(bases)
                                and (
                                    exc.status_code in (401, 402, 403, 404, 429)
                                    or exc.category in ("auth", "billing", "rate_limit")
                                )
                                and exc.category != "deprecated"
                            ):
                                warnings.append(f"主地址返回 {exc.status_code or exc.category}，已自动切换至备用地址。")
                                failover_base = True
                                break
                            raise
                    if last_err is None or failover_base:
                        break
                if last_err is None:
                    break
            if last_err is not None:
                raise last_err

            hb_stop.set()
            if hb_thread is not None and hb_thread.is_alive():
                hb_thread.join(timeout=0.5)
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消云端生图任务")

            if progress_cb:
                progress_cb(85, 100, "正在校验并保存云端返回成图…")

            extracted = cloud_parsers.extract_media_candidates(
                raw_b,
                ctype,
                resp_hdrs,
                status_code=200,
                api_base=used_base,
                blacklist=blacklist,
                media_kind="image",
            )
            items = extracted.get("items") or []
            if not items:
                if extracted.get("errors"):
                    raise CloudAPIError(self._safe_error(f"云端返回错误：{extracted['errors'][0]}"), category="relay", trace_ids=traces)
                ext_warns = extracted.get("warnings") or []
                if ext_warns:
                    raise CloudAPIError(
                        self._safe_error(f"云端接口未返回有效图片数据：{'; '.join(str(w) for w in ext_warns[:3])}"),
                        category="relay",
                        trace_ids=traces,
                    )
                raise CloudAPIError("云端接口返回的响应中未找到有效图片数据。", category="relay", trace_ids=traces)

            raw_img = b""
            echo_skipped = 0
            last_dl_err: Exception | None = None
            for cand in items:
                try:
                    if cand.get("bytes"):
                        raw_img = bytes(cand["bytes"])
                    elif cand.get("b64"):
                        raw_img = cloud_parsers.decode_wild_base64(str(cand["b64"]))
                    elif cand.get("data_uri"):
                        raw_img = cloud_parsers.decode_wild_base64(str(cand["data_uri"]))
                    elif cand.get("url"):
                        cand_url = str(cand["url"])
                        if cand_url.strip().lower().startswith("data:"):
                            raw_img = cloud_parsers.decode_wild_base64(cand_url)
                        else:
                            raw_img = self._download_cloud_image(
                                cand_url,
                                allow_loopback_final,
                                cancel_event,
                                extra_headers=None,
                                api_base=used_base,
                            )
                    if raw_img and blacklist.is_blocked_bytes(raw_img):
                        echo_skipped += 1
                        warnings.append("检测到中转站回显了输入参考图，已自动跳过并尝试下一个候选结果。")
                        raw_img = b""
                        continue
                    if raw_img:
                        break
                except InterruptedError:
                    raise
                except Exception as dl_exc:
                    last_dl_err = dl_exc
                    continue

            if not raw_img:
                if echo_skipped > 0 and last_dl_err is None:
                    raise CloudAPIError(
                        "中转站仅回显了输入参考图，未返回新生成的图片。",
                        category="relay",
                        trace_ids=traces,
                    )
                raise CloudAPIError(
                    self._safe_error(f"云端返回图片提取或下载失败：{last_dl_err or '数据为空'}"),
                    category="network",
                    trace_ids=traces,
                )

            # IMG-14: Enforce safety finish-reason header blocks even on direct binary images
            hdrs_low_img = {str(k).lower(): str(v) for k, v in (resp_hdrs or {}).items()}
            for fr_key in ("finish-reason", "x-finish-reason"):
                fr_val = hdrs_low_img.get(fr_key, "").strip().upper()
                if fr_val in ("CONTENT_FILTERED", "SAFETY", "BLOCKED"):
                    raise CloudAPIError(
                        f"平台触发内容安全审核并拦截了图片结果（{fr_key}: {fr_val}）。",
                        category="safety",
                        trace_ids=traces,
                    )

            q_check = cloud_parsers.inspect_image_quality(
                raw_img,
                headers=resp_hdrs,
                payload=payload if isinstance(payload, dict) else None,
                requested_min_side=max(task.canvas_size) if "2k" in self.model.lower() else 0,
            )
            if not q_check["ok"]:
                raise CloudAPIError(q_check["reason"], category="safety", trace_ids=traces)
            warnings.extend(q_check.get("warnings") or [])

            fw, fh_px = _decode_safe_image_bytes(raw_img, output_path)
            if cancel_event and cancel_event.is_set():
                output_path.unlink(missing_ok=True)
                raise InterruptedError("已取消云端生图任务")

            audit_terminal_written = True
            pending_audit_open = False
            cloud_http.append_cloud_audit_record(
                self.data_dir,
                {
                    "kind": "image",
                    "protocol": used_proto,
                    "api_base": used_base,
                    "model": self.model,
                    "status": "completed",
                    "key_receipt": last_key_receipt,
                    "trace_ids": traces,
                    "warnings": warnings,
                },
                extra_secrets=last_secret_tuple,
            )

            if progress_cb:
                progress_cb(100, 100, "云端渲染完成")

            return GenerationResult(
                output_path=output_path,
                seed=use_seed,
                width=fw,
                height=fh_px,
                elapsed_sec=round(time.time() - t0, 1),
                channel_used="cloud_ref",
                reference_strategy=task.reference_strategy,
                warnings=warnings or None,
                trace_ids=traces or None,
            )
        except InterruptedError:
            if "_write_cancelled_audit" in locals():
                _write_cancelled_audit()
            raise
        except CloudAPIError as exc:
            audit_terminal_written = True
            pending_audit_open = False
            cloud_http.append_cloud_audit_record(
                self.data_dir,
                {
                    "kind": "image",
                    "protocol": used_proto if "used_proto" in locals() else protocol_init,
                    "api_base": used_base if "used_base" in locals() else self.api_base,
                    "model": self.model,
                    "status": "failed",
                    "category": exc.category,
                    "key_receipt": last_key_receipt if "last_key_receipt" in locals() else None,
                    "error": self._safe_error(str(exc)),
                    "trace_ids": exc.trace_ids,
                },
                extra_secrets=last_secret_tuple if "last_secret_tuple" in locals() else self._collect_secret_values(),
            )
            raise
        except (requests.exceptions.Timeout, TimeoutError) as exc:
            if cancel_event and cancel_event.is_set():
                if "_write_cancelled_audit" in locals():
                    _write_cancelled_audit()
                raise InterruptedError("已取消云端生图任务") from exc
            msg = self._safe_error("云端生图请求超时（结果未知，为避免重复扣费未自动重发，请先核对中转站调用记录）。")
            audit_terminal_written = True
            pending_audit_open = False
            cloud_http.append_cloud_audit_record(
                self.data_dir,
                {
                    "kind": "image",
                    "protocol": used_proto if "used_proto" in locals() else protocol_init,
                    "api_base": used_base if "used_base" in locals() else self.api_base,
                    "model": self.model,
                    "status": "timeout",
                    "category": "timeout",
                    "key_receipt": last_key_receipt if "last_key_receipt" in locals() else None,
                    "error": msg,
                },
                extra_secrets=last_secret_tuple if "last_secret_tuple" in locals() else self._collect_secret_values(),
            )
            raise CloudAPIError(msg, category="timeout") from exc
        except requests.RequestException as exc:
            if cancel_event and cancel_event.is_set():
                if "_write_cancelled_audit" in locals():
                    _write_cancelled_audit()
                raise InterruptedError("已取消云端生图任务") from exc
            msg = self._safe_error(f"连接云端生图接口失败：{exc}")
            audit_terminal_written = True
            pending_audit_open = False
            cloud_http.append_cloud_audit_record(
                self.data_dir,
                {
                    "kind": "image",
                    "protocol": used_proto if "used_proto" in locals() else protocol_init,
                    "api_base": used_base if "used_base" in locals() else self.api_base,
                    "model": self.model,
                    "status": "failed",
                    "category": "network",
                    "key_receipt": last_key_receipt if "last_key_receipt" in locals() else None,
                    "error": msg,
                },
                extra_secrets=last_secret_tuple if "last_secret_tuple" in locals() else self._collect_secret_values(),
            )
            raise CloudAPIError(msg, category="network") from exc
        except RuntimeError as exc:
            msg = self._safe_error(str(exc))
            audit_terminal_written = True
            pending_audit_open = False
            cloud_http.append_cloud_audit_record(
                self.data_dir,
                {
                    "kind": "image",
                    "protocol": used_proto if "used_proto" in locals() else protocol_init,
                    "api_base": used_base if "used_base" in locals() else self.api_base,
                    "model": self.model,
                    "status": "failed",
                    "category": "relay",
                    "key_receipt": last_key_receipt if "last_key_receipt" in locals() else None,
                    "error": msg,
                },
                extra_secrets=last_secret_tuple if "last_secret_tuple" in locals() else self._collect_secret_values(),
            )
            raise CloudAPIError(msg, category="relay") from exc
        except Exception as exc:
            msg = self._safe_error(f"云端生图处理异常：{exc}")
            audit_terminal_written = True
            pending_audit_open = False
            cloud_http.append_cloud_audit_record(
                self.data_dir,
                {
                    "kind": "image",
                    "protocol": used_proto if "used_proto" in locals() else protocol_init,
                    "api_base": used_base if "used_base" in locals() else self.api_base,
                    "model": self.model,
                    "status": "failed",
                    "category": "relay",
                    "key_receipt": last_key_receipt if "last_key_receipt" in locals() else None,
                    "error": msg,
                },
                extra_secrets=last_secret_tuple if "last_secret_tuple" in locals() else self._collect_secret_values(),
            )
            raise CloudAPIError(msg, category="relay") from exc
        finally:
            if pending_audit_open and not audit_terminal_written:
                if cancel_event and cancel_event.is_set() and "_write_cancelled_audit" in locals():
                    _write_cancelled_audit()
                else:
                    cloud_http.append_cloud_audit_record(
                        self.data_dir,
                        {
                            "kind": "image",
                            "protocol": used_proto if "used_proto" in locals() else protocol_init,
                            "api_base": used_base if "used_base" in locals() else self.api_base,
                            "model": self.model,
                            "status": "failed",
                            "category": "relay",
                            "error": "云端生图任务异常中断",
                        },
                        extra_secrets=last_secret_tuple if "last_secret_tuple" in locals() else self._collect_secret_values(),
                    )
            self._active_remote_task = None
            hb_stop.set()
            if hb_thread is not None and hb_thread.is_alive():
                hb_thread.join(timeout=0.5)
            for tp in tmp_files:
                if tp and tp.exists():
                    try:
                        tp.unlink(missing_ok=True)
                    except OSError:
                        pass

    def generate_custom_sheet(
        self,
        base_sheet_path: Path,
        prompt: str,
        output_path: Path,
        seed: int | None = None,
        cancel_event: threading.Event | None = None,
        proc_register: ProcRegisterCallback | None = None,
    ) -> Path:
        task = CompiledTask(
            target_char_ids=["custom"],
            label="自创角色三视图",
            reference_strategy="direct_style_embed",
            canvas_size=(1344, 768),
            canvas_color=(255, 255, 255),
            reference_images=[base_sheet_path],
            instruction=prompt,
        )
        self.generate_image(
            task=task,
            output_path=output_path,
            quality="turbo",
            seed=seed,
            cancel_event=cancel_event,
            proc_register=proc_register,
            preserve_full_ref=True,
        )
        return output_path
