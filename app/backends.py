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
import io
import ipaddress
import logging
import mimetypes
import os
import platform
import random
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import requests
from PIL import Image, ImageOps

from app.presets_loader import PresetBundle
from app.prompt_compiler import CompiledTask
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
PORTRAIT_FRONT_REF_CHAR_IDS: frozenset[str] = frozenset({"naifen"})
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


def _composite_white_rgb(im: Image.Image) -> Image.Image:
    im = ImageOps.exif_transpose(im)
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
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
        im = _composite_white_rgb(raw)
        w, h = im.size
        if max(w, h) <= max_long_edge and raw.mode == "RGB" and orientation == 1:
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
    is_landscape_or_group = (task.canvas_size[0] >= task.canvas_size[1]) or (len(task.target_char_ids) >= 2)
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
        elif char_start_idx <= idx < char_start_idx + char_ref_count and (
            is_landscape_or_group or task.target_char_ids[idx - char_start_idx] in PORTRAIT_FRONT_REF_CHAR_IDS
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


def _release_comfyui_vram_if_running(endpoint: str) -> None:
    """Stop a live local ComfyUI server on `endpoint` before launching `sd-cli.exe` so VRAM is free."""
    clean_ep = (endpoint or "http://127.0.0.1:8188").strip() or "http://127.0.0.1:8188"
    if not _probe_comfyui(clean_ep):
        return
    try:
        parsed = urllib.parse.urlparse(clean_ep)
        port = int(parsed.port or 8188)
    except ValueError:
        port = 8188
    if platform.system() == "Windows":
        if not (1 <= port <= 65535):
            return
        pwsh = shutil.which("pwsh")
        if pwsh:
            port_re = rf"(?:--port(?:\s+|=)){port}(?:\s|$)"
            ps_cmd = (
                "Get-CimInstance Win32_Process | "
                f"Where-Object {{ $_.ProcessId -ne $PID -and $_.Name -like 'python*' -and $_.CommandLine -match 'ComfyUI' -and $_.CommandLine -match '{port_re}' }} | "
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

    rlist, _, _ = select.select([fd], [], [], 0.05)
    return 4096 if rlist else 0


def _terminate_subproc(proc: subprocess.Popen[Any]) -> None:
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
            attempt_t0 = time.time()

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
            if proc_register is not None:
                try:
                    proc_register(proc)
                except Exception:
                    pass

            stop_helpers = threading.Event()
            seen_explicit_step = threading.Event()
            prog_lock = threading.Lock()
            max_reported_pct = [0]
            step_base_pct = [0]
            collected_logs: list[str] = []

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

                rlist, _, _ = select.select([fd], [], [], 0.05)
                return 4096 if rlist else 0

            def _reader_loop() -> None:
                assert proc.stdout is not None
                fd = proc.stdout.fileno()
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                buf = ""
                try:
                    while True:
                        avail = _pipe_bytes_available(fd)
                        if avail is None:
                            break
                        if avail == 0:
                            if stop_helpers.is_set():
                                break
                            stop_helpers.wait(timeout=0.05)
                            continue
                        chunk = os.read(fd, min(4096, avail))
                        if not chunk:
                            break
                        text_chunk = decoder.decode(chunk, final=False)
                        buf += text_chunk
                        if len(buf) > 16384:
                            buf = buf[-8192:]
                        parts = re.split(r"[\r\n]+", buf)
                        buf = parts[-1]
                        for raw_line in parts[:-1]:
                            text_line = raw_line.strip()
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
                    buf += decoder.decode(b"", final=True)
                    if buf.strip():
                        collected_logs.append(buf.strip()[:400])

            reader_thread = threading.Thread(target=_reader_loop, daemon=True)
            reader_thread.start()

            hb_thread: threading.Thread | None = None
            if progress_cb is not None:
                def _heartbeat() -> None:
                    while not stop_helpers.wait(timeout=1.5):
                        if proc.poll() is not None or seen_explicit_step.is_set():
                            continue
                        elapsed = max(1, int(time.time() - attempt_t0))
                        # Asymptotic smooth progress capped at 88% when qil emits no step ticks
                        est_pct = min(88, max(3, int(88 * (1.0 - 1.0 / (1.0 + elapsed / (est_total_sec * 0.45))))))
                        phase = "正在装载模型与参考图" if elapsed < 12 else "本地千问正在渲染画面"
                        _emit_pct(est_pct, f"{phase}（已耗时 {elapsed} 秒）…")

                hb_thread = threading.Thread(target=_heartbeat, daemon=True)
                hb_thread.start()

            timed_out = False
            try:
                deadline = attempt_t0 + timeout_sec
                while True:
                    if cancel_event and cancel_event.is_set():
                        _terminate_proc()
                        break
                    if time.time() > deadline:
                        timed_out = True
                        _terminate_proc()
                        break
                    try:
                        proc.wait(timeout=0.4)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                stop_helpers.set()
                if hb_thread is not None:
                    hb_thread.join(timeout=1.0)
                # Drain reader briefly, then close stdout to prevent --keep-engine inherited-handle hang
                reader_thread.join(timeout=1.5)
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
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
    ) -> GenerationResult:
        qil = self._require_qil()
        use_seed = seed if seed is not None else random.randint(100000, 999999999)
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
            cmd = [str(qil), "edit", task.instruction]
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
        use_seed = seed if seed is not None else random.randint(100000, 999999999)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(qil), "edit", prompt,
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
    ) -> tuple[int, int]:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("已取消当前本地生图任务")

        output_path.unlink(missing_ok=True)
        attempt_t0 = time.time()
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
        if proc_register is not None:
            try:
                proc_register(proc)
            except Exception:
                pass

        stop_helpers = threading.Event()
        drain_done = threading.Event()
        seen_sampling_step = threading.Event()
        prog_lock = threading.Lock()
        max_reported_pct = [0]
        phase_state = ["loading"]
        phase_label = ["正在装载低显存模型与参考图"]
        last_reader_emit_t = [0.0]
        collected_logs: list[str] = []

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

        def _reader_loop() -> None:
            assert proc.stdout is not None
            fd = proc.stdout.fileno()
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            buf = ""
            try:
                while True:
                    avail = _pipe_bytes_available(fd)
                    if avail is None:
                        break
                    if avail == 0:
                        if stop_helpers.is_set():
                            break
                        stop_helpers.wait(timeout=0.05)
                        continue
                    chunk = os.read(fd, min(4096, avail))
                    if not chunk:
                        break
                    buf += decoder.decode(chunk, final=False)
                    if len(buf) > 16384:
                        buf = buf[-8192:]
                    parts = re.split(r"[\r\n]+", buf)
                    buf = parts[-1]
                    for raw_line in parts[:-1]:
                        text_line = raw_line.strip()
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
                                _advance_phase("encoding", "正在理解提示词与参考图特征")
                                _emit_pct(14, "正在理解提示词与参考图特征…", from_reader=True)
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
                buf += decoder.decode(b"", final=True)
                if buf.strip():
                    collected_logs.append(buf.strip()[:400])

        reader_thread = threading.Thread(target=_reader_loop, daemon=True)
        reader_thread.start()

        hb_thread: threading.Thread | None = None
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
                    elapsed = max(1, int(time.time() - attempt_t0))
                    # Pre-sampling heartbeat stays capped at <= 16% and never flips stage wording backwards
                    raw_est = max(3, int(16 * (1.0 - 1.0 / (1.0 + elapsed / max(8.0, est_total_sec * 0.12)))))
                    est_pct = min(16, max(cur_pct, raw_est))
                    _emit_pct(est_pct, f"{cur_label}（已耗时 {elapsed} 秒）…")

            hb_thread = threading.Thread(target=_heartbeat, daemon=True)
            hb_thread.start()

        timed_out = False
        try:
            deadline = attempt_t0 + timeout_sec
            while True:
                if cancel_event and cancel_event.is_set():
                    _terminate_subproc(proc)
                    break
                if time.time() > deadline:
                    timed_out = True
                    _terminate_subproc(proc)
                    break
                try:
                    proc.wait(timeout=0.4)
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            stop_helpers.set()
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)
            reader_thread.join(timeout=1.5)
            drain_done.set()
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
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
    ) -> GenerationResult:
        sdcpp, models = self._require_sdcpp_and_models()
        vram_budget = self._resolve_vram_budget_gb()
        est_input_images = (
            len(task.reference_images)
            if task.reference_strategy == "direct_style_embed"
            else 1 + len(task.reference_images)
        )
        preflight_err = check_sdcpp_vram_preflight(vram_budget, est_input_images, len(task.target_char_ids))
        if preflight_err:
            raise ValueError(preflight_err)

        dit_path, steps, sigmas = self._select_dit_and_schedule(models, quality)
        use_seed = seed if seed is not None else random.randint(100000, 999999999)
        t0 = time.time()

        _release_comfyui_vram_if_running(str(self.settings.get("local_endpoint") or "http://127.0.0.1:8188"))

        tmp_files: list[Path] = []
        try:
            image_inputs, tmp_files = _prepare_local_reference_inputs(
                task,
                self.tmp_dir,
                crop_user_style_ref=True,
            )
            width, height = int(task.canvas_size[0]), int(task.canvas_size[1])

            self.tmp_dir.mkdir(parents=True, exist_ok=True)
            prompt_file = self.tmp_dir / f"sd_prompt_{uuid.uuid4().hex[:8]}.txt"
            prompt_file.write_text(task.instruction, encoding="utf-8")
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
            )

            if progress_cb:
                progress_cb(2, 100, f"正在唤醒低显存兼容引擎（显存上限 {vram_budget:g} GB）…")

            est_sec = (130.0 if steps <= 8 else 320.0) * (1.25 if len(image_inputs) >= 4 else 1.0)
            w, h = self._run_sdcpp_command(
                sdcpp=sdcpp,
                cmd=cmd,
                output_path=output_path,
                est_total_sec=est_sec,
                timeout_sec=1200.0,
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
        sdcpp, models = self._require_sdcpp_and_models()
        dit_path, steps, sigmas = self._select_dit_and_schedule(models, "base")
        use_seed = seed if seed is not None else random.randint(100000, 999999999)
        _release_comfyui_vram_if_running(str(self.settings.get("local_endpoint") or "http://127.0.0.1:8188"))

        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_files: list[Path] = []
        prompt_file = self.tmp_dir / f"sd_cc_prompt_{uuid.uuid4().hex[:8]}.txt"
        prompt_file.write_text(prompt, encoding="utf-8")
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
    try:
        parsed = urllib.parse.urlparse(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False
    if not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
    except (OSError, ValueError):
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip_obj = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        ip_obj = getattr(ip_obj, "ipv4_mapped", None) or ip_obj
        if not ip_obj.is_loopback:
            return False
    return True


_NAT64_NET = ipaddress.IPv6Network("64:ff9b::/96")
_IPV4_TRANSLATED_NET = ipaddress.IPv6Network("::ffff:0:0:0/96")


def _resolve_safe_public_ips(url: str, allow_loopback: bool = False) -> list[str]:
    """Resolve DNS once and return validated global IPs (or loopback IPs only when explicitly allowed)."""
    try:
        parsed = urllib.parse.urlparse(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return []
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        return []
    host = parsed.hostname
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, ValueError):
        return []
    if not infos:
        return []
    validated: list[str] = []
    for info in infos:
        ip_str = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            return []
        ip_obj = getattr(ip_obj, "ipv4_mapped", None) or ip_obj
        if isinstance(ip_obj, ipaddress.IPv6Address) and (
            ip_obj in _NAT64_NET or ip_obj in _IPV4_TRANSLATED_NET
        ):
            return []
        if ip_obj.is_loopback:
            if not allow_loopback:
                return []
        elif (
            ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
            or ip_obj.is_link_local
            or ip_obj.is_private
            or not ip_obj.is_global
        ):
            return []
        if ip_str not in validated:
            validated.append(ip_str)
    return validated


def _is_safe_public_url(url: str, allow_loopback: bool = False) -> bool:
    return bool(_resolve_safe_public_ips(url, allow_loopback=allow_loopback))


class _PinnedIPAdapter(requests.adapters.HTTPAdapter):
    """HTTPAdapter that pins TLS SNI and certificate hostname verification to `orig_host`."""

    def __init__(self, orig_host: str, is_https: bool, **kwargs: Any) -> None:
        self._orig_host = orig_host
        self._is_https = is_https
        super().__init__(**kwargs)

    def init_poolmanager(self, connections: int, maxsize: int, block: bool = False, **pool_kwargs: Any) -> None:
        if self._is_https:
            pool_kwargs["assert_hostname"] = self._orig_host
            pool_kwargs["server_hostname"] = self._orig_host
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)


def _should_use_proxy(url: str) -> bool:
    try:
        proxies = requests.utils.get_environ_proxies(url)
        return bool(requests.utils.select_proxy(url, proxies))
    except Exception:
        return False


def _prepare_pinned_url_and_headers(
    url: str,
    pinned_ip: str,
    headers: dict[str, str] | None,
) -> tuple[str, str, bool, dict[str, str]]:
    parsed = urllib.parse.urlsplit(url)
    orig_host = parsed.hostname or ""
    orig_netloc = parsed.netloc
    is_https = parsed.scheme.lower() == "https"
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    pinned_netloc = f"{ip_host}:{parsed.port}" if parsed.port is not None else ip_host
    pinned_url = urllib.parse.urlunsplit((parsed.scheme, pinned_netloc, parsed.path, parsed.query, ""))
    merged_headers = dict(headers) if headers else {}
    merged_headers["Host"] = orig_netloc
    return pinned_url, orig_host, is_https, merged_headers


@contextlib.contextmanager
def _safe_http_stream(
    method: str,
    url: str,
    *,
    pinned_ip: str,
    headers: dict[str, str] | None = None,
    **kwargs: Any,
):
    """Send a single-hop request pinned to `pinned_ip` for direct connections (preserving proxies if configured)."""
    kwargs["allow_redirects"] = False
    if _should_use_proxy(url):
        # User-configured HTTP/HTTPS proxy performs its own DNS resolution; keep proxy support intact.
        with requests.request(method, url, headers=headers, stream=True, **kwargs) as resp:
            yield resp
        return
    pinned_url, orig_host, is_https, merged_headers = _prepare_pinned_url_and_headers(url, pinned_ip, headers)
    scheme_key = "https://" if is_https else "http://"
    with requests.Session() as sess:
        sess.trust_env = False
        sess.mount(scheme_key, _PinnedIPAdapter(orig_host, is_https=is_https))
        with sess.request(method, pinned_url, headers=merged_headers, stream=True, **kwargs) as resp:
            yield resp


def _safe_http_request(
    method: str,
    url: str,
    *,
    pinned_ip: str,
    headers: dict[str, str] | None = None,
    **kwargs: Any,
) -> requests.Response:
    """Send a buffered single-hop request pinned to `pinned_ip` for direct connections."""
    kwargs["allow_redirects"] = False
    if _should_use_proxy(url):
        return requests.request(method, url, headers=headers, **kwargs)
    pinned_url, orig_host, is_https, merged_headers = _prepare_pinned_url_and_headers(url, pinned_ip, headers)
    scheme_key = "https://" if is_https else "http://"
    with requests.Session() as sess:
        sess.trust_env = False
        sess.mount(scheme_key, _PinnedIPAdapter(orig_host, is_https=is_https))
        return sess.request(method, pinned_url, headers=merged_headers, **kwargs)


def _decode_safe_image_bytes(raw_bytes: bytes, output_path: Path) -> tuple[int, int]:
    if not raw_bytes or len(raw_bytes) > MAX_CLOUD_IMAGE_BYTES:
        raise RuntimeError("云端返回的图片体积异常或超过 30 MB 上限。")
    try:
        with Image.open(io.BytesIO(raw_bytes), formats=("PNG", "JPEG", "WEBP")) as probe:
            if probe.format not in {"PNG", "JPEG", "WEBP"}:
                raise RuntimeError("云端返回的图片格式不受支持。")
            if max(probe.size) > MAX_CLOUD_AXIS or probe.width * probe.height > MAX_CLOUD_PIXELS:
                raise RuntimeError("云端返回的图片分辨率超过安全上限。")
            probe.verify()
        with Image.open(io.BytesIO(raw_bytes), formats=("PNG", "JPEG", "WEBP")) as im:
            clean = _composite_white_rgb(im)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            clean.save(output_path, "PNG")
            return clean.size
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"云端返回的图片数据损坏无法解码：{exc}") from exc


class CloudRefBackend:
    """OpenAI-compatible multi-reference image edit backend (`/images/edits`)."""

    def __init__(self, settings: dict[str, Any], tmp_dir: Path | None = None) -> None:
        self.api_base = (settings.get("cloud_api_base") or "").strip().rstrip("/")
        self.api_key = (settings.get("cloud_api_key") or "").strip()
        self.model = (settings.get("cloud_model") or "gpt-image-1").strip()
        self.tmp_dir = tmp_dir

    def _safe_error(self, msg: str) -> str:
        if self.api_key and self.api_key in msg:
            msg = msg.replace(self.api_key, "***")
        return msg

    def _build_edits_url(self) -> str:
        parts = urllib.parse.urlsplit(self.api_base)
        path = parts.path.rstrip("/")
        if not path.endswith("/images/edits"):
            path = f"{path}/images/edits"
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))

    def _download_cloud_image(self, img_url: str, allow_loopback: bool, cancel_event: threading.Event | None) -> bytes:
        cur_url = img_url
        cur_allow_loopback = bool(allow_loopback)
        prev_scheme = urllib.parse.urlparse(cur_url).scheme.lower()
        for _ in range(3):
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消云端生图任务")
            cur_scheme = urllib.parse.urlparse(cur_url).scheme.lower()
            if prev_scheme == "https" and cur_scheme == "http":
                raise RuntimeError("云端图片下载地址发生 HTTPS 到 HTTP 降级重定向，已拦截。")
            cur_allow_loopback = cur_allow_loopback and _is_loopback_host(cur_url)
            safe_ips = _resolve_safe_public_ips(cur_url, allow_loopback=cur_allow_loopback)
            if not safe_ips:
                raise RuntimeError("云端返回的图片地址未通过安全校验（已拦截非法或内网地址）。")
            prev_scheme = cur_scheme
            with _safe_http_stream("GET", cur_url, pinned_ip=safe_ips[0], timeout=60) as resp:
                if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                    cur_url = urllib.parse.urljoin(cur_url, resp.headers["Location"])
                    continue
                resp.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_content(chunk_size=65536):
                    if cancel_event and cancel_event.is_set():
                        raise InterruptedError("已取消云端生图任务")
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_CLOUD_IMAGE_BYTES:
                        raise RuntimeError("云端返回图片超过 30 MB 大小上限。")
                    chunks.append(chunk)
                return b"".join(chunks)
        raise RuntimeError("云端图片下载地址重定向次数过多。")

    def generate_image(
        self,
        task: CompiledTask,
        output_path: Path,
        quality: str = "turbo",
        seed: int | None = None,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        proc_register: ProcRegisterCallback | None = None,
    ) -> GenerationResult:
        if not self.api_base or not self.api_key:
            raise RuntimeError("云端接口尚未填写基础地址或访问密钥（API Key），请先在「设置 → 生图引擎」中配置。")

        t0 = time.time()
        use_seed = seed if seed is not None else random.randint(100000, 999999999)
        if progress_cb:
            progress_cb(20, 100, "正在上传参考图并请求云端生图接口…")

        w, h = task.canvas_size
        is_gpt_image = self.model.lower().startswith("gpt-image")
        if is_gpt_image:
            size_str = "1024x1024" if w == h else ("1024x1536" if h > w else "1536x1024")
        else:
            size_str = f"{w}x{h}"

        url = self._build_edits_url()
        parsed_base = urllib.parse.urlparse(self.api_base)
        allow_loopback = parsed_base.hostname in ("127.0.0.1", "localhost", "::1")
        safe_ips = _resolve_safe_public_ips(url, allow_loopback=allow_loopback)
        if not safe_ips:
            raise RuntimeError("云端接口地址未通过安全校验（已拦截非法或内网地址）。")
        headers = {"Authorization": f"Bearer {self.api_key}"}

        tmp_canvas: Path | None = None
        image_inputs: list[Path] = []
        opened_files = []
        try:
            if task.reference_strategy == "direct_style_embed":
                image_inputs = list(task.reference_images)
            else:
                canvas_dir = self.tmp_dir or output_path.parent
                tmp_canvas = _create_blank_canvas(canvas_dir, task.canvas_size, task.canvas_color)
                image_inputs = [tmp_canvas, *task.reference_images]

            multipart_files = []
            for img_p in image_inputs:
                fh = open(img_p, "rb")
                opened_files.append(fh)
                field_name = "image[]" if len(image_inputs) > 1 else "image"
                mime = mimetypes.guess_type(img_p.name)[0] or "image/png"
                multipart_files.append((field_name, (img_p.name, fh, mime)))

            data: dict[str, str] = {
                "model": self.model,
                "prompt": task.instruction,
                "size": size_str,
                "n": "1",
            }
            if is_gpt_image:
                data["quality"] = "medium" if quality == "turbo" else "high"

            resp = _safe_http_request(
                "POST",
                url,
                pinned_ip=safe_ips[0],
                headers=headers,
                data=data,
                files=multipart_files,
                timeout=180,
            )
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消云端生图任务")

            if 300 <= resp.status_code < 400:
                raise RuntimeError(f"云端生图接口拒绝重定向响应（HTTP {resp.status_code}），请填写最终直连地址。")
            if resp.status_code >= 400:
                raise RuntimeError(self._safe_error(f"云端接口返回 HTTP {resp.status_code}：{resp.text[:240]}"))

            try:
                body = resp.json()
            except ValueError as exc:
                ctype = resp.headers.get("Content-Type", "unknown")
                raise RuntimeError(
                    self._safe_error(f"云端接口未返回有效 JSON（{ctype}）：{resp.text[:160]}")
                ) from exc

            if not isinstance(body, dict) or not isinstance(body.get("data"), list) or not body["data"]:
                raise RuntimeError("云端接口返回的 JSON 结构缺少 data 图片数组。")
            first = body["data"][0]
            if not isinstance(first, dict):
                raise RuntimeError("云端接口返回的图片项格式异常。")

            if progress_cb:
                progress_cb(85, 100, "正在保存云端返回成图…")

            if first.get("b64_json"):
                b64_str = str(first["b64_json"])
                if len(b64_str) > MAX_CLOUD_B64_CHARS:
                    raise RuntimeError("云端返回的 base64 图片数据超过安全上限。")
                try:
                    raw_img = base64.b64decode(b64_str, validate=True)
                except (ValueError, binascii.Error) as exc:
                    raise RuntimeError("云端返回的 base64 图片数据无效。") from exc
                fw, fh_px = _decode_safe_image_bytes(raw_img, output_path)
            elif first.get("url"):
                raw_img = self._download_cloud_image(str(first["url"]), allow_loopback, cancel_event)
                fw, fh_px = _decode_safe_image_bytes(raw_img, output_path)
            else:
                raise RuntimeError("云端接口响应中缺少图片数据（b64_json / url）。")

            if cancel_event and cancel_event.is_set():
                output_path.unlink(missing_ok=True)
                raise InterruptedError("已取消云端生图任务")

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
            )
        except InterruptedError:
            raise
        except requests.RequestException as exc:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消云端生图任务") from exc
            raise RuntimeError(self._safe_error(f"连接云端生图接口失败：{exc}")) from exc
        except RuntimeError as exc:
            raise RuntimeError(self._safe_error(str(exc))) from exc
        except Exception as exc:
            raise RuntimeError(self._safe_error(f"云端生图处理异常：{exc}")) from exc
        finally:
            for fh in opened_files:
                try:
                    fh.close()
                except OSError:
                    pass
            if tmp_canvas and tmp_canvas.exists():
                try:
                    tmp_canvas.unlink(missing_ok=True)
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
        )
        return output_path
