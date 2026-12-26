"""Real multi-reference image generation backends for Naiwa Studio V2.

Supports three production channels:
1. `local_qwen`: Local Qwen-Image-2.1 via `qil.exe edit` with Blank-Canvas-First support,
   non-blocking stdout reader thread, hard deadline + instant cancel, 8 GB VRAM aux-ref scaling,
   capped monotonic progress, and 1-time transient cold-start retry.
2. `cloud_ref`: Cloud multi-image edit API (OpenAI `/images/edits` multipart upload) with
   URL normalization, SSRF/size/pixel-bomb download guards, and zero API key leakage.
3. `demo`: Fast offline Pillow preview synthesizer using border flood-fill sprite extraction
   (zero belly holes, zero neighbor-body cuts), clamped group layout, and dark/light backdrops.
"""

from __future__ import annotations

import base64
import binascii
import codecs
import contextlib
import io
import ipaddress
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
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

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
FRONT_REF_PREFERRED_CHAR_IDS: frozenset[str] = frozenset({"naigou"})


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


def _find_front_split_x(rgb: Image.Image) -> int:
    """Find the vertical white valley separating view #1 from view #2 in a 3-view sheet."""
    w, h = rgb.size
    small_w = min(w, 344)
    scale = small_w / max(1, w)
    small_h = max(16, int(h * scale))
    sm = rgb.resize((small_w, small_h), Image.Resampling.BILINEAR)
    px = sm.load()
    y0, y1 = int(small_h * 0.10), int(small_h * 0.74)
    x_start, x_end = int(small_w * 0.24), int(small_w * 0.44)

    # Measure max non-white darkness along each column in the upper/body band
    col_scores: list[tuple[int, int]] = []
    for x in range(x_start, min(small_w, x_end)):
        non_white = 0
        for y in range(y0, y1):
            r, g, b = px[x, y]
            if r < 235 or g < 235 or b < 235:
                non_white += 1
        col_scores.append((non_white, x))
    if not col_scores:
        return int(w * 0.34)
    min_score = min(s for s, _ in col_scores)
    # Pick midpoint of the widest clean valley near min_score
    valleys = [x for s, x in col_scores if s <= min_score + 1]
    best_x = valleys[len(valleys) // 2] if valleys else int(small_w * 0.34)
    return max(1, min(w, int(best_x / scale)))


def _extract_front_sprite(sheet_path: Path) -> Image.Image:
    """Extract clean front character sprite using border flood-fill (ZERO belly holes, ZERO neighbor cuts)."""
    # Prefer sibling front.png when available (already cleanly cropped 512x512 square!)
    sibling_front = sheet_path.parent / "front.png"
    src = sibling_front if (sheet_path.name == "sheet.png" and sibling_front.is_file()) else sheet_path

    with Image.open(src) as raw:
        rgb = _composite_white_rgb(raw)

    if src == sheet_path and rgb.width > int(rgb.height * 1.25):
        split_x = _find_front_split_x(rgb)
        rgb = rgb.crop((0, 0, split_x, rgb.height))

    # Downscale modestly before flood-fill for instant <15ms speed
    if max(rgb.size) > 512:
        rgb.thumbnail((512, 512), Image.Resampling.LANCZOS)

    w, h = rgb.size
    rgba = rgb.convert("RGBA")
    px = rgba.load()

    # Estimate studio background RGB from corners
    corners = [px[0, 0][:3], px[w - 1, 0][:3], px[0, h - 1][:3], px[w - 1, h - 1][:3]]
    bg_r = sum(c[0] for c in corners) // 4
    bg_g = sum(c[1] for c in corners) // 4
    bg_b = sum(c[2] for c in corners) // 4

    def _is_backdrop(r: int, g: int, b: int) -> bool:
        # Close to estimated white/off-white backdrop OR soft neutral studio floor shadow
        if abs(r - bg_r) <= 18 and abs(g - bg_g) <= 18 and abs(b - bg_b) <= 18:
            return True
        sat = max(r, g, b) - min(r, g, b)
        lum = (r + g + b) // 3
        return sat <= 14 and lum >= 224

    visited = bytearray(w * h)
    q: deque[tuple[int, int]] = deque()
    for x in range(w):
        for y in (0, h - 1):
            r, g, b, _ = px[x, y]
            if _is_backdrop(r, g, b):
                idx = y * w + x
                if not visited[idx]:
                    visited[idx] = 1
                    q.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            r, g, b, _ = px[x, y]
            if _is_backdrop(r, g, b):
                idx = y * w + x
                if not visited[idx]:
                    visited[idx] = 1
                    q.append((x, y))

    while q:
        cx, cy = q.popleft()
        px[cx, cy] = (0, 0, 0, 0)
        for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
            if 0 <= nx < w and 0 <= ny < h:
                nidx = ny * w + nx
                if not visited[nidx]:
                    r, g, b, _ = px[nx, ny]
                    if _is_backdrop(r, g, b):
                        visited[nidx] = 1
                        q.append((nx, ny))

    bbox = rgba.getbbox()
    return rgba.crop(bbox) if bbox else rgba


def _verify_output_png(path: Path) -> tuple[int, int] | None:
    if not path.is_file() or path.stat().st_size <= 0:
        return None
    try:
        with Image.open(path) as im:
            im.load()
            return im.size
    except Exception:
        return None


def _prepare_local_reference_inputs(task: CompiledTask, tmp_dir: Path) -> tuple[list[Path], list[Path]]:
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
    # Tune auxiliary reference cap tightly for 8 GB / 4 GB VRAM stability
    aux_cap = 384 if n_imgs >= 5 else (448 if n_imgs == 4 else (512 if n_imgs == 3 else 640))
    board_swatch_cap = 320 if n_imgs >= 5 else 384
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
        elif idx == style_board_idx and task.style_ref_is_board:
            swatch = _prepare_style_texture_swatch(tmp_dir, img_p, task.canvas_size, board_swatch_cap)
            tmp_files.append(swatch)
            image_inputs.append(swatch)
        elif is_landscape_or_group and char_start_idx <= idx < char_start_idx + char_ref_count:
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
                "未在本机检测到本地千问生图程序（qil.exe）。请在「设置 → 生图引擎」指定程序路径，或切换至「云端接口 / 演示模式」。"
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
        seen_explicit_step = threading.Event()
        seen_sampling_step = threading.Event()
        prog_lock = threading.Lock()
        max_reported_pct = [0]
        collected_logs: list[str] = []

        def _emit_pct(pct: int, text: str, force: bool = False) -> None:
            if progress_cb is None:
                return
            clamped = max(0, min(100, int(pct)))
            with prog_lock:
                if not force and drain_done.is_set():
                    return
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
                        m_sd = SDCPP_STEP_RE.search(text_line)
                        m_step = STEP_RE.search(text_line)
                        if m_sd:
                            cur, tot = int(m_sd.group(1)), max(1, int(m_sd.group(2)))
                            if cur <= tot and 2 <= tot <= 100:
                                is_vae = "vae" in low or "decod" in low
                                if tot >= 32:
                                    if seen_sampling_step.is_set() or is_vae:
                                        seen_explicit_step.set()
                                        mapped = 88 + int(10 * (cur / tot))
                                        _emit_pct(mapped, f"正在解码高清画面（{cur}/{tot}）…")
                                    else:
                                        mapped = 6 + int(8 * (cur / tot))
                                        _emit_pct(mapped, f"正在装载模型权重（{cur}/{tot}）…")
                                else:
                                    seen_sampling_step.set()
                                    seen_explicit_step.set()
                                    mapped = 18 + int(70 * (cur / tot))
                                    _emit_pct(mapped, f"低显存兼容引擎渲染中（第 {cur}/{tot} 步）…")
                        elif m_step:
                            g1 = m_step.group(1) or m_step.group(3)
                            g2 = m_step.group(2) or m_step.group(4)
                            cur, tot = int(g1), max(1, int(g2))
                            if cur <= tot and 2 <= tot <= 100:
                                seen_sampling_step.set()
                                seen_explicit_step.set()
                                mapped = 18 + int(70 * (cur / tot))
                                _emit_pct(mapped, f"低显存兼容引擎渲染中（第 {cur}/{tot} 步）…")
                        elif "qwen3vl" in low or "encoding condition" in low:
                            _emit_pct(10, "正在理解提示词与参考图特征…")
                        elif "decoding" in low and "latent" in low:
                            _emit_pct(90, "正在解码高清画面…")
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
                    if stop_helpers.is_set() or proc.poll() is not None or seen_explicit_step.is_set():
                        continue
                    elapsed = max(1, int(time.time() - attempt_t0))
                    est_pct = min(84, max(3, int(84 * (1.0 - 1.0 / (1.0 + elapsed / (est_total_sec * 0.45))))))
                    phase = "正在装载低显存模型与参考图" if elapsed < 15 else "低显存兼容引擎正在计算画面"
                    _emit_pct(est_pct, f"{phase}（已耗时 {elapsed} 秒）…")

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
            _emit_pct(100, "渲染完成", force=True)
            return verified_size

        output_path.unlink(missing_ok=True)
        last_tail = self._sanitize_error_tail(collected_logs, sdcpp, rc)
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
        dit_path, steps, sigmas = self._select_dit_and_schedule(models, quality)
        use_seed = seed if seed is not None else random.randint(100000, 999999999)
        t0 = time.time()

        _release_comfyui_vram_if_running(str(self.settings.get("local_endpoint") or "http://127.0.0.1:8188"))

        tmp_files: list[Path] = []
        try:
            image_inputs, tmp_files = _prepare_local_reference_inputs(task, self.tmp_dir)
            if task.reference_strategy == "direct_style_embed" and image_inputs:
                with Image.open(image_inputs[0]) as ref_im:
                    rw, rh = ref_im.size
                width = max(256, (rw // 16) * 16)
                height = max(256, (rh // 16) * 16)
            else:
                width, height = int(task.canvas_size[0]), int(task.canvas_size[1])

            self.tmp_dir.mkdir(parents=True, exist_ok=True)
            prompt_file = self.tmp_dir / f"sd_prompt_{uuid.uuid4().hex[:8]}.txt"
            prompt_file.write_text(task.instruction, encoding="utf-8")
            tmp_files.append(prompt_file)

            output_path.parent.mkdir(parents=True, exist_ok=True)
            vram_budget = self._resolve_vram_budget_gb()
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
        dit_path, steps, sigmas = self._select_dit_and_schedule(models, "turbo")
        use_seed = seed if seed is not None else random.randint(100000, 999999999)
        _release_comfyui_vram_if_running(str(self.settings.get("local_endpoint") or "http://127.0.0.1:8188"))

        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        prompt_file = self.tmp_dir / f"sd_cc_prompt_{uuid.uuid4().hex[:8]}.txt"
        prompt_file.write_text(prompt, encoding="utf-8")
        try:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            vram_budget = self._resolve_vram_budget_gb()
            cmd = self._build_sdcpp_cmd(
                sdcpp=sdcpp,
                dit_path=dit_path,
                llm_path=str(models["llm_path"]),
                vae_path=str(models["vae_path"]),
                image_inputs=[base_sheet_path],
                prompt_file=prompt_file,
                output_path=output_path,
                width=1344,
                height=768,
                steps=steps,
                sigmas=sigmas,
                seed=use_seed,
                vram_budget_gb=vram_budget,
            )
            self._run_sdcpp_command(
                sdcpp=sdcpp,
                cmd=cmd,
                output_path=output_path,
                est_total_sec=150.0,
                timeout_sec=600.0,
                cancel_event=cancel_event,
                proc_register=proc_register,
            )
        except Exception:
            output_path.unlink(missing_ok=True)
            raise
        finally:
            prompt_file.unlink(missing_ok=True)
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
        if ip_obj.is_loopback:
            if not allow_loopback:
                return []
        elif not ip_obj.is_global:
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


class DemoBackend:
    """Fast zero-dependency Pillow preview synthesizer for offline testing & GPU-less demos."""

    def __init__(self, presets: PresetBundle) -> None:
        self.presets = presets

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
        t0 = time.time()
        use_seed = seed if seed is not None else random.randint(100000, 999999999)
        rng = random.Random(use_seed)
        w, h = task.canvas_size

        if progress_cb:
            progress_cb(30, 100, "演示模式：准备目标画幅与角色参考图…")
        time.sleep(0.12)
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("已取消生成")

        # Build background cleanly honoring solid white & dark night canvas_color
        if task.reference_strategy == "solid_white_canvas":
            bg = Image.new("RGB", (w, h), (255, 255, 255))
            char_paths = task.reference_images[: len(task.target_char_ids)]
        elif task.reference_strategy == "direct_style_embed":
            style_path = task.reference_images[0]
            char_paths = task.reference_images[1:]
            bg = self._fit_bg(style_path, (w, h), rng)
        elif task.reference_strategy == "blank_canvas_first" and len(task.reference_images) >= 2:
            style_path = task.reference_images[-1]
            char_paths = task.reference_images[:-1]
            bg = self._fit_bg(style_path, (w, h), rng).filter(ImageFilter.GaussianBlur(radius=3))
        else:
            is_dark_canvas = sum(task.canvas_color) < 240
            bg = self._make_gradient((w, h), rng, dark=is_dark_canvas)
            char_paths = task.reference_images[: len(task.target_char_ids)]

        if progress_cb:
            progress_cb(70, 100, "演示模式：合成角色与风格氛围…")
        time.sleep(0.12)
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("已取消生成")

        canvas = bg.convert("RGBA")
        char_paths = char_paths[:4]
        n_chars = max(1, len(char_paths))
        target_h = int(h * (0.58 if n_chars == 1 else 0.44))
        max_slot_w = max(32, int((w * 0.86) / n_chars))
        total_w = 0
        sprites: list[Image.Image] = []
        for cp in char_paths:
            sp = _extract_front_sprite(cp)
            scale = target_h / max(1, sp.height)
            new_w = max(32, int(sp.width * scale))
            new_h = max(32, int(sp.height * scale))
            if new_w > max_slot_w:
                cap_scale = max_slot_w / new_w
                new_w = max(32, int(new_w * cap_scale))
                new_h = max(32, int(new_h * cap_scale))
            sp_resized = sp.resize((new_w, new_h), Image.Resampling.LANCZOS)
            if rng.random() > 0.55 and n_chars == 1:
                sp_resized = sp_resized.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
            sprites.append(sp_resized)
            total_w += new_w

        gap = int(w * 0.025) if n_chars > 1 else 0
        span = total_w + gap * (len(sprites) - 1)
        max_jitter = min(int(w * 0.04), max(0, (w - span - 24) // 2))
        jitter = rng.randint(-max_jitter, max_jitter) if max_jitter > 0 else 0
        start_x = (w - span) // 2 + jitter
        cur_x = max(12, min(start_x, max(12, w - span - 12)))
        base_y = int(h * 0.86)

        draw_shadow = task.reference_strategy != "solid_white_canvas"
        for sp in sprites:
            px = cur_x
            py = max(12, base_y - sp.height)
            if draw_shadow:
                sh_rx = int(sp.width * 0.14)
                sh_ry = max(4, int(sp.height * 0.032))
                blur_r = max(4, int(sp.height * 0.022))
                shadow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
                sdraw = ImageDraw.Draw(shadow)
                sdraw.ellipse(
                    [px + sh_rx, py + sp.height - sh_ry, px + sp.width - sh_rx, py + sp.height + sh_ry],
                    fill=(15, 20, 30, 56),
                )
                shadow = shadow.filter(ImageFilter.GaussianBlur(radius=blur_r))
                canvas = Image.alpha_composite(canvas, shadow)
            canvas.alpha_composite(sp, (px, py))
            cur_x += sp.width + gap

        output_path.parent.mkdir(parents=True, exist_ok=True)
        canvas.convert("RGB").save(output_path, "PNG")

        if progress_cb:
            progress_cb(100, 100, "演示预览完成")

        return GenerationResult(
            output_path=output_path,
            seed=use_seed,
            width=w,
            height=h,
            elapsed_sec=round(time.time() - t0, 1),
            channel_used="demo",
            reference_strategy=task.reference_strategy,
        )

    def _fit_bg(self, path: Path, size: tuple[int, int], rng: random.Random) -> Image.Image:
        w, h = size
        with Image.open(path) as raw:
            im = _composite_white_rgb(raw)
        src_w, src_h = im.size
        target_ratio = w / h
        src_ratio = src_w / src_h
        if src_ratio > target_ratio:
            new_w = int(src_h * target_ratio)
            max_dx = max(0, src_w - new_w)
            dx = rng.randint(0, max_dx) if max_dx > 0 else 0
            im = im.crop((dx, 0, dx + new_w, src_h))
        else:
            new_h = int(src_w / target_ratio)
            max_dy = max(0, src_h - new_h)
            dy = rng.randint(0, max_dy) if max_dy > 0 else 0
            im = im.crop((0, dy, src_w, dy + new_h))
        im = im.resize((w, h), Image.Resampling.LANCZOS)
        return ImageEnhance.Brightness(im).enhance(rng.uniform(0.92, 1.08))

    def _make_gradient(self, size: tuple[int, int], rng: random.Random, dark: bool = False) -> Image.Image:
        w, h = size
        dark_palettes = [
            ((16, 22, 36), (48, 38, 66)),
            ((14, 24, 34), (32, 52, 74)),
        ]
        light_palettes = [
            ((232, 239, 250), (249, 236, 214)),
            ((224, 240, 232), (244, 232, 210)),
            ((240, 228, 242), (218, 234, 248)),
        ]
        c1, c2 = rng.choice(dark_palettes if dark else light_palettes)
        img = Image.new("RGB", (w, h), c1)
        draw = ImageDraw.Draw(img)
        for y in range(h):
            t = y / max(1, h - 1)
            col = tuple(int(c1[i] * (1 - t) + c2[i] * t) for i in range(3))
            draw.line([(0, y), (w, y)], fill=col)
        return img
