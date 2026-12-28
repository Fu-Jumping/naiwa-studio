"""Local FFmpeg detection, probing, GIF transcoding, clipping & caption burning helpers."""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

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
    p = Path(clean)
    if p.name.lower() not in ALLOWED_FFMPEG_NAMES:
        return False
    try:
        resolved = p.resolve()
        return resolved.is_file()
    except OSError:
        return False


def find_ffmpeg_executable(explicit_path: str | None = None) -> Path | None:
    """Locate a valid local ffmpeg binary in priority order."""
    candidates: list[str] = []
    if explicit_path:
        candidates.append(normalize_ffmpeg_path_input(explicit_path))
    env_path = os.environ.get("NAIWA_FFMPEG_PATH")
    if env_path:
        candidates.append(normalize_ffmpeg_path_input(env_path))

    try:
        data_tool = get_default_data_dir() / "tools" / "ffmpeg" / "ffmpeg.exe"
        candidates.append(str(data_tool))
    except Exception:
        pass
    try:
        app_tool = get_app_dir() / "ffmpeg" / "ffmpeg.exe"
        candidates.append(str(app_tool))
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


def _require_ffmpeg(ffmpeg_path: str | Path | None = None) -> Path:
    explicit = str(ffmpeg_path) if ffmpeg_path is not None else None
    exe = find_ffmpeg_executable(explicit)
    if exe is None:
        raise RuntimeError("未检测到本地 FFmpeg 工具，请先在「设置」中配置或下载 FFmpeg 后再执行动图转换或加字。")
    return exe


def _run_ffmpeg(cmd: list[str], *, timeout: float = DEFAULT_SUBPROCESS_TIMEOUT_SEC) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        creationflags=_creation_flags(),
    )


def _atomic_tmp_path(dst_path: Path) -> Path:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    return dst_path.with_name(f".{dst_path.name}.{os.getpid()}.tmp")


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


def probe_video_info(mp4_path: Path, ffmpeg_path: str | Path | None = None) -> dict[str, Any]:
    """Read width, height, duration_sec, fps, and has_audio via `ffmpeg -i` stderr."""
    src = Path(mp4_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到视频文件：{src}")
    exe = _require_ffmpeg(ffmpeg_path)
    res = _run_ffmpeg([str(exe), "-hide_banner", "-i", str(src)], timeout=30.0)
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
        res = _run_ffmpeg(cmd, timeout=60.0)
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
        res1 = _run_ffmpeg(cmd_pass1)
        if res1.returncode != 0 or not palette_path.is_file() or palette_path.stat().st_size == 0:
            raise RuntimeError(f"生成动图调色板失败：{res1.stderr.strip() or f'退出码 {res1.returncode}'}")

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
        res2 = _run_ffmpeg(cmd_pass2)
        if res2.returncode != 0 or not dst.is_file() or dst.stat().st_size == 0:
            raise RuntimeError(f"转换循环动图失败：{res2.stderr.strip() or f'退出码 {res2.returncode}'}")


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

    return transcode_mp4_to_gif(
        mp4_path,
        dst_gif,
        ffmpeg_path=ffmpeg_path,
        fps=fps,
        width=width,
        max_mb=max_mb,
        start_sec=start_f,
        end_sec=end_f,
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
    info = probe_video_info(src, ffmpeg_path=exe)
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

    color_expr = _normalize_pad_color(pad_color)
    filter_complex = (
        f"[0:v]pad={out_w}:{out_h}:{pl}:{pt}:color={color_expr}[bg];"
        f"[1:v]scale={out_w}:{out_h}[ov];"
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
            res = _run_ffmpeg(cmd)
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
            )
            outputs["gif"] = gif_out
        return outputs
    except Exception:
        _cleanup_quietly(tmp_mp4)
        raise
