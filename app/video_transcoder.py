"""Local FFmpeg detection, probing, GIF transcoding, clipping & caption burning helpers."""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from app.runtime_paths import get_app_dir, get_default_data_dir

_log = logging.getLogger("naiwa.video_transcoder")

ALLOWED_FFMPEG_NAMES = frozenset({"ffmpeg", "ffmpeg.exe"})
MAX_CLIP_DURATION_SEC = 30.0
DEFAULT_SUBPROCESS_TIMEOUT_SEC = 180.0

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VIDEO_STREAM_RE = re.compile(
    r"Stream\s+#\d+:\d+.*?Video:.*?(\d{2,5})x(\d{2,5})(?:[^\r\n]*?(\d+(?:\.\d+)?)\s*fps)?",
    re.IGNORECASE,
)
_AUDIO_STREAM_RE = re.compile(r"Stream\s+#\d+:\d+.*?Audio:", re.IGNORECASE)
_HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
_ENCODER_CANDIDATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("libx264", ("-c:v", "libx264", "-preset", "veryfast", "-crf", "20")),
    ("h264_mf", ("-c:v", "h264_mf", "-b:v", "3M")),
    ("libopenh264", ("-c:v", "libopenh264", "-b:v", "3M")),
    ("mpeg4", ("-c:v", "mpeg4", "-q:v", "4")),
)


def _creation_flags() -> int:
    if os.name == "nt":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def normalize_ffmpeg_path_input(raw: str | None) -> str:
    if not raw:
        return ""
    return str(raw).strip().strip('"').strip("'")


def is_safe_ffmpeg_path(raw: str | None) -> bool:
    clean = normalize_ffmpeg_path_input(raw)
    if not clean:
        return False
    from app.setup_manager import describe_ffmpeg_path_error

    return describe_ffmpeg_path_error(clean) is None


def find_ffmpeg_executable(
    explicit_path: str | None = None,
    *,
    data_dir: Path | None = None,
    app_dir: Path | None = None,
) -> Path | None:
    """Locate a valid local ffmpeg binary in priority order."""
    exe_names = ("ffmpeg.exe", "ffmpeg") if os.name == "nt" else ("ffmpeg", "ffmpeg.exe")
    candidates: list[str] = []
    if explicit_path:
        candidates.append(normalize_ffmpeg_path_input(explicit_path))
    env_path = os.environ.get("NAIWA_FFMPEG_PATH")
    if env_path:
        candidates.append(normalize_ffmpeg_path_input(env_path))

    try:
        base_data = Path(data_dir) if data_dir is not None else get_default_data_dir()
        for exe_name in exe_names:
            candidates.append(str(base_data / "tools" / "ffmpeg" / exe_name))
    except Exception:
        pass
    try:
        base_app = Path(app_dir) if app_dir is not None else get_app_dir()
        for exe_name in exe_names:
            candidates.append(str(base_app / "ffmpeg" / exe_name))
    except Exception:
        pass

    which_ffmpeg = shutil.which("ffmpeg")
    if which_ffmpeg:
        candidates.append(which_ffmpeg)

    seen: set[str] = set()
    for raw in candidates:
        if not raw or raw in seen:
            continue
        seen.add(raw)
        if is_safe_ffmpeg_path(raw):
            return Path(raw).resolve()
    return None


def _require_ffmpeg(
    ffmpeg_path: str | Path | None = None,
    *,
    data_dir: Path | None = None,
    app_dir: Path | None = None,
) -> Path:
    explicit = str(ffmpeg_path) if ffmpeg_path is not None else None
    exe = find_ffmpeg_executable(explicit, data_dir=data_dir, app_dir=app_dir)
    if exe is None:
        raise RuntimeError("未检测到本地 FFmpeg 工具，请先在「设置」中配置或下载 FFmpeg 后再执行动图转换或加字。")
    return exe


def _terminate_popen(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                pass


def _run_ffmpeg(
    cmd: list[str],
    *,
    timeout: float = DEFAULT_SUBPROCESS_TIMEOUT_SEC,
    cancel_event: threading.Event | None = None,
    proc_register: Callable[[subprocess.Popen[bytes] | None], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("已取消 FFmpeg 转码")

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_creation_flags(),
    )
    if proc_register is not None:
        proc_register(proc)

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []

    def _drain(pipe: Any, sink: list[bytes]) -> None:
        if pipe is None:
            return
        try:
            while True:
                chunk = pipe.read(65536)
                if not chunk:
                    break
                sink.append(chunk)
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + max(0.1, float(timeout))
    try:
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                _terminate_popen(proc)
                t_out.join(timeout=1.0)
                t_err.join(timeout=1.0)
                raise InterruptedError("已取消 FFmpeg 转码")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_popen(proc)
                t_out.join(timeout=1.0)
                t_err.join(timeout=1.0)
                out_s = b"".join(stdout_chunks).decode("utf-8", errors="replace")
                err_s = b"".join(stderr_chunks).decode("utf-8", errors="replace")
                raise subprocess.TimeoutExpired(cmd, timeout, output=out_s, stderr=err_s)
            sleep_for = min(0.15, remaining)
            if cancel_event is not None:
                cancel_event.wait(timeout=sleep_for)
            else:
                time.sleep(sleep_for)

        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("已取消 FFmpeg 转码")
        return subprocess.CompletedProcess(
            cmd,
            proc.returncode,
            stdout=b"".join(stdout_chunks).decode("utf-8", errors="replace"),
            stderr=b"".join(stderr_chunks).decode("utf-8", errors="replace"),
        )
    finally:
        if proc_register is not None:
            proc_register(None)


def _atomic_tmp_path(dst_path: Path) -> Path:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    return dst_path.with_name(f".{dst_path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")


def _cleanup_quietly(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _normalize_pad_color(color: str) -> str:
    match = _HEX_COLOR_RE.match((color or "").strip())
    if not match:
        return "0xFFFFFF"
    return f"0x{match.group(1).upper()}"


def probe_video_info(
    mp4_path: Path,
    ffmpeg_path: str | Path | None = None,
    *,
    cancel_event: threading.Event | None = None,
    proc_register: Callable[[subprocess.Popen[bytes] | None], None] | None = None,
) -> dict[str, Any]:
    """Read width, height, duration_sec, fps, and has_audio via `ffmpeg -i` stderr."""
    src = Path(mp4_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到视频文件：{src}")
    exe = _require_ffmpeg(ffmpeg_path)
    res = _run_ffmpeg(
        [str(exe), "-hide_banner", "-i", str(src)],
        timeout=30.0,
        cancel_event=cancel_event,
        proc_register=proc_register,
    )
    output = f"{res.stdout}\n{res.stderr}"

    duration_sec = 0.0
    dur_match = _DURATION_RE.search(output)
    if dur_match:
        hours, mins, secs = int(dur_match.group(1)), int(dur_match.group(2)), float(dur_match.group(3))
        duration_sec = round(hours * 3600 + mins * 60 + secs, 3)

    width = 0
    height = 0
    fps = 0.0
    vid_match = _VIDEO_STREAM_RE.search(output)
    if vid_match:
        width = int(vid_match.group(1))
        height = int(vid_match.group(2))
        if vid_match.group(3):
            fps = round(float(vid_match.group(3)), 3)

    has_audio = bool(_AUDIO_STREAM_RE.search(output))
    if width <= 0 or height <= 0:
        raise RuntimeError(f"无法读取视频画面尺寸：{src.name}")

    return {
        "width": width,
        "height": height,
        "duration_sec": duration_sec,
        "fps": fps,
        "has_audio": has_audio,
    }


def extract_poster_png(
    mp4_path: Path,
    dst_png: Path,
    *,
    ffmpeg_path: str | Path | None = None,
    timestamp_sec: float = 0.0,
    cancel_event: threading.Event | None = None,
    proc_register: Callable[[subprocess.Popen[bytes] | None], None] | None = None,
) -> Path:
    """Extract one PNG poster frame from a video file using atomic replacement."""
    src = Path(mp4_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到视频文件：{src}")
    dst = Path(dst_png)
    exe = _require_ffmpeg(ffmpeg_path)
    ts = max(0.0, float(timestamp_sec))
    tmp_out = _atomic_tmp_path(dst)
    try:
        cmd = [
            str(exe),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{ts:.3f}",
            "-i",
            str(src),
            "-frames:v",
            "1",
            "-f",
            "image2",
            str(tmp_out),
        ]
        res = _run_ffmpeg(cmd, timeout=60.0, cancel_event=cancel_event, proc_register=proc_register)
        if res.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
            raise RuntimeError(f"提取视频封面帧失败：{res.stderr.strip() or f'退出码 {res.returncode}'}")
        os.replace(tmp_out, dst)
        return dst
    except Exception:
        _cleanup_quietly(tmp_out)
        raise


def _run_two_pass_gif(
    exe: Path,
    src: Path,
    dst: Path,
    *,
    fps: int,
    width: int,
    start_sec: float | None,
    end_sec: float | None,
    cancel_event: threading.Event | None = None,
    proc_register: Callable[[subprocess.Popen[bytes] | None], None] | None = None,
) -> None:
    trim_args: list[str] = []
    if start_sec is not None:
        trim_args.extend(["-ss", f"{float(start_sec):.3f}"])
    if end_sec is not None:
        trim_args.extend(["-to", f"{float(end_sec):.3f}"])

    scale_filter = f"fps={int(fps)},scale=min({int(width)}\\,iw):-1:flags=lanczos"
    with tempfile.TemporaryDirectory(prefix="naiwa_pal_") as pal_dir:
        palette_path = Path(pal_dir) / "palette.png"
        cmd_pass1 = [
            str(exe),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            *trim_args,
            "-i",
            str(src),
            "-vf",
            f"{scale_filter},palettegen=stats_mode=diff",
            "-frames:v",
            "1",
            "-f",
            "image2",
            str(palette_path),
        ]
        res1 = _run_ffmpeg(cmd_pass1, cancel_event=cancel_event, proc_register=proc_register)
        if res1.returncode != 0:
            raise RuntimeError(f"生成动图调色板失败：{res1.stderr.strip() or f'退出码 {res1.returncode}'}")
        if not palette_path.is_file() or palette_path.stat().st_size == 0:
            raise RuntimeError("所选时间范围内未读取到有效画面帧，请检查开始与结束秒数")

        cmd_pass2 = [
            str(exe),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            *trim_args,
            "-i",
            str(src),
            "-i",
            str(palette_path),
            "-lavfi",
            f"{scale_filter} [x]; [x][1:v] paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle",
            "-loop",
            "0",
            "-f",
            "gif",
            str(dst),
        ]
        res2 = _run_ffmpeg(cmd_pass2, cancel_event=cancel_event, proc_register=proc_register)
        if res2.returncode != 0:
            raise RuntimeError(f"转换循环动图失败：{res2.stderr.strip() or f'退出码 {res2.returncode}'}")
        if not dst.is_file() or dst.stat().st_size == 0:
            raise RuntimeError("所选时间范围内未读取到有效画面帧，请检查开始与结束秒数")


def transcode_mp4_to_gif(
    mp4_path: Path,
    dst_gif: Path,
    *,
    ffmpeg_path: str | Path | None = None,
    fps: int = 12,
    width: int = 480,
    max_mb: float = 0.0,
    start_sec: float | None = None,
    end_sec: float | None = None,
    cancel_event: threading.Event | None = None,
    proc_register: Callable[[subprocess.Popen[bytes] | None], None] | None = None,
) -> Path:
    """Convert an MP4 (or sub-range) to a looping animated GIF via 2-pass palettegen/paletteuse."""
    src = Path(mp4_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到视频文件：{src}")
    dst = Path(dst_gif)
    exe = _require_ffmpeg(ffmpeg_path)

    cur_fps = max(8, min(30, int(fps)))
    cur_width = max(200, min(1280, int(width)))
    target_bytes = int(float(max_mb) * 1024 * 1024) if max_mb and float(max_mb) > 0 else 0

    tmp_out = _atomic_tmp_path(dst)
    try:
        for attempt in range(4):
            _run_two_pass_gif(
                exe,
                src,
                tmp_out,
                fps=cur_fps,
                width=cur_width,
                start_sec=start_sec,
                end_sec=end_sec,
                cancel_event=cancel_event,
                proc_register=proc_register,
            )
            if target_bytes <= 0 or tmp_out.stat().st_size <= target_bytes or attempt == 3:
                break
            next_width = max(200, int(cur_width * 0.78))
            next_fps = max(8, cur_fps - 2)
            if next_width == cur_width and next_fps == cur_fps:
                break
            cur_width = next_width
            cur_fps = next_fps
            _log.info("GIF exceeds %.2f MB; retrying shrink pass %d (%dpx, %dfps)", max_mb, attempt + 1, cur_width, cur_fps)
        os.replace(tmp_out, dst)
        return dst
    except Exception:
        _cleanup_quietly(tmp_out)
        raise


def clip_mp4_to_gif(
    mp4_path: Path,
    dst_gif: Path,
    *,
    start_sec: float,
    end_sec: float,
    ffmpeg_path: str | Path | None = None,
    fps: int = 12,
    width: int = 480,
    max_mb: float = 0.0,
    cancel_event: threading.Event | None = None,
    proc_register: Callable[[subprocess.Popen[bytes] | None], None] | None = None,
) -> Path:
    """Slice a validated [start_sec, end_sec] window from a video and export a looping GIF."""
    start_f = float(start_sec)
    end_f = float(end_sec)
    if not (math.isfinite(start_f) and math.isfinite(end_f)):
        raise ValueError("截取起止时间必须是有效数字。")
    if start_f < 0:
        raise ValueError("开始秒数不能小于 0。")
    if end_f <= start_f:
        raise ValueError("结束秒数必须大于开始秒数。")
    if (end_f - start_f) > MAX_CLIP_DURATION_SEC:
        raise ValueError(f"单次截取动图最长支持 {int(MAX_CLIP_DURATION_SEC)} 秒，请缩短截取范围。")

    exe = _require_ffmpeg(ffmpeg_path)
    src = Path(mp4_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到视频文件：{src}")
    info = probe_video_info(src, ffmpeg_path=exe, cancel_event=cancel_event, proc_register=proc_register)
    dur = float(info.get("duration_sec") or 0.0)
    if dur > 0 and start_f >= dur:
        raise ValueError(f"开始秒数（{start_f:.1f} 秒）已超出视频总时长（{dur:.1f} 秒）")

    return transcode_mp4_to_gif(
        src,
        dst_gif,
        ffmpeg_path=exe,
        fps=fps,
        width=width,
        max_mb=max_mb,
        start_sec=start_f,
        end_sec=end_f,
        cancel_event=cancel_event,
        proc_register=proc_register,
    )


def burn_caption_onto_video(
    src_mp4: Path,
    overlay_png: Path,
    dst_mp4: Path,
    *,
    ffmpeg_path: str | Path | None = None,
    pad_top: int = 0,
    pad_bottom: int = 0,
    pad_left: int = 0,
    pad_right: int = 0,
    pad_color: str = "#FFFFFF",
    dst_gif: Path | None = None,
    gif_fps: int = 12,
    gif_width: int = 480,
    gif_max_mb: float = 0.0,
    cancel_event: threading.Event | None = None,
    proc_register: Callable[[subprocess.Popen[bytes] | None], None] | None = None,
) -> dict[str, Path]:
    """Composite a transparent RGBA caption PNG onto an MP4 (with optional frame padding & GIF export)."""
    src = Path(src_mp4)
    overlay = Path(overlay_png)
    dst = Path(dst_mp4)
    if not src.is_file():
        raise FileNotFoundError(f"找不到源视频文件：{src}")
    if not overlay.is_file():
        raise FileNotFoundError(f"找不到配字图层文件：{overlay}")

    exe = _require_ffmpeg(ffmpeg_path)
    info = probe_video_info(src, ffmpeg_path=exe, cancel_event=cancel_event, proc_register=proc_register)
    pt = max(0, int(pad_top))
    pb = max(0, int(pad_bottom))
    pl = max(0, int(pad_left))
    pr = max(0, int(pad_right))

    out_w = info["width"] + pl + pr
    out_h = info["height"] + pt + pb
    if out_w % 2 != 0:
        pr += 1
        out_w += 1
    if out_h % 2 != 0:
        pb += 1
        out_h += 1

    from PIL import Image

    with Image.open(overlay) as ov_im:
        ov_w, ov_h = ov_im.size
    if ov_w <= out_w and ov_h <= out_h:
        ov_filter = f"[1:v]format=rgba,pad={out_w}:{out_h}:0:0:color=0x00000000[ov];"
    else:
        ov_filter = f"[1:v]scale={out_w}:{out_h}[ov];"

    color_expr = _normalize_pad_color(pad_color)
    filter_complex = (
        f"[0:v]pad={out_w}:{out_h}:{pl}:{pt}:color={color_expr}[bg];"
        f"{ov_filter}"
        f"[bg][ov]overlay=0:0:format=auto,format=yuv420p[outv]"
    )

    tmp_mp4 = _atomic_tmp_path(dst)
    last_err = ""
    try:
        for encoder_name, encoder_args in _ENCODER_CANDIDATES:
            _cleanup_quietly(tmp_mp4)
            cmd = [
                str(exe),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(src),
                "-i",
                str(overlay),
                "-filter_complex",
                filter_complex,
                "-map",
                "[outv]",
            ]
            if info.get("has_audio"):
                cmd.extend(["-map", "0:a?", "-c:a", "copy"])
            cmd.extend(
                [
                    *encoder_args,
                    "-movflags",
                    "+faststart",
                    "-f",
                    "mp4",
                    str(tmp_mp4),
                ]
            )
            res = _run_ffmpeg(cmd, cancel_event=cancel_event, proc_register=proc_register)
            if res.returncode == 0 and tmp_mp4.is_file() and tmp_mp4.stat().st_size > 0:
                os.replace(tmp_mp4, dst)
                last_err = ""
                break
            last_err = f"[{encoder_name}] {res.stderr.strip() or f'退出码 {res.returncode}'}"
        else:
            raise RuntimeError(f"视频配字压制失败（所有可用编码器均未成功）：{last_err}")

        outputs: dict[str, Path] = {"mp4": dst}
        if dst_gif is not None:
            gif_out = transcode_mp4_to_gif(
                dst,
                Path(dst_gif),
                ffmpeg_path=exe,
                fps=gif_fps,
                width=gif_width,
                max_mb=gif_max_mb,
                cancel_event=cancel_event,
                proc_register=proc_register,
            )
            outputs["gif"] = gif_out
        return outputs
    except Exception:
        _cleanup_quietly(tmp_mp4)
        raise
