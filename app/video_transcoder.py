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
import urllib.parse
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable

from app.process_registry import get_global_process_registry, terminate_process_tree
from app.runtime_paths import get_app_dir, get_default_data_dir

_log = logging.getLogger("naiwa.video_transcoder")

ALLOWED_FFMPEG_NAMES = frozenset({"ffmpeg", "ffmpeg.exe"})
MAX_CLIP_DURATION_SEC = 30.0
MAX_VIDEO_AXIS = 16384
MAX_VIDEO_PIXELS = 100_000_000
MAX_GIF_MAX_MB = 1024.0 * 1024.0
MAX_TIMESTAMP_SEC = 86400.0 * 365.0
DEFAULT_SUBPROCESS_TIMEOUT_SEC = 600.0
DEFAULT_IDLE_TIMEOUT_SEC = 60.0
MAX_PIPE_CAPTURE_BYTES = 64 * 1024
_PIPE_HEAD_RESERVE_BYTES = 8 * 1024
DEFAULT_MAX_HLS_KEYS = 16
DEFAULT_MAX_HLS_MAPS = 16
DEFAULT_MAX_HLS_PLAYLIST_LINES = 5000
DEFAULT_MAX_HLS_PLAYLIST_BYTES = 10 * 1024 * 1024

_DURATION_RE = re.compile(r"^\s*Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", re.MULTILINE)
_STREAM_HEADER_RE = re.compile(r"^\s*Stream\s+#\d+:\d+", re.IGNORECASE)
_STREAM_BOUNDARY_RE = re.compile(r"^(?:Input|Output|Chapter)\s+#", re.IGNORECASE)
_DISPLAY_MATRIX_ROT_RE = re.compile(
    r"display\s*matrix:\s*rotation\s+of\s+([+-]?\d+(?:\.\d+)?)\s*degrees?",
    re.IGNORECASE,
)
_VIDEO_STREAM_RE = re.compile(
    r"Stream\s+#\d+:\d+.*?Video:.*?[\s,]([1-9]\d{0,4})x([1-9]\d{0,4})(?=[\s,\[]|$)(?:[^\r\n]*?(\d+(?:\.\d+)?)\s*fps)?",
    re.IGNORECASE,
)
_VIDEO_CODEC_RE = re.compile(
    r"Stream\s+#\d+:\d+.*?Video:\s*([a-zA-Z0-9_]+)(?:\s*\([^)]*\))*,\s*([a-zA-Z0-9_]+)",
    re.IGNORECASE,
)
_AUDIO_STREAM_RE = re.compile(r"Stream\s+#\d+:\d+.*?Audio:\s*([a-zA-Z0-9_]+)?", re.IGNORECASE)
_INPUT_FMT_RE = re.compile(r"Input\s+#0,\s*([a-zA-Z0-9_,-]+)\s*,", re.IGNORECASE)
_FFMPEG_PROTOCOL_PREFIX_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]+:")
_PLAYLIST_CONTAINERS = frozenset({"hls", "applehttp", "concat"})
_HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
_HEX_COLOR_SHORT_RE = re.compile(r"^#?([0-9a-fA-F]{3})$")
_STILL_IMAGE_CONTAINERS = frozenset(
    {
        "png_pipe",
        "jpeg_pipe",
        "mjpeg",
        "webp_pipe",
        "bmp_pipe",
        "tiff_pipe",
        "ppm_pipe",
        "pgm_pipe",
        "pbm_pipe",
        "pam_pipe",
        "j2k_pipe",
        "psd_pipe",
        "qdraw_pipe",
        "pcx_pipe",
        "svg_pipe",
        "ico",
        "image2",
        "image2pipe",
    }
)
_ENCODER_CANDIDATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("libx264", ("-c:v", "libx264", "-preset", "veryfast", "-crf", "20")),
    ("h264_mf", ("-c:v", "h264_mf", "-b:v", "3M")),
    ("libopenh264", ("-c:v", "libopenh264", "-b:v", "3M")),
    ("mpeg4", ("-c:v", "mpeg4", "-q:v", "4")),
)
_WEBVIEW_H264_ENCODERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("libx264", ("-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p")),
    ("h264_mf", ("-c:v", "h264_mf", "-b:v", "4M", "-pix_fmt", "yuv420p")),
    ("libopenh264", ("-c:v", "libopenh264", "-b:v", "4M", "-pix_fmt", "yuv420p")),
)
_PROGRESS_ARGS: tuple[str, ...] = ("-progress", "pipe:1", "-stats_period", "1")
_HLS_SUPPORTED_MEDIA_URI_TAGS = frozenset({"#EXT-X-KEY", "#EXT-X-MAP"})
_HLS_CRYPTO_TAGS = frozenset({"#EXT-X-KEY", "#EXT-X-SESSION-KEY"})


def _creation_flags() -> int:
    if os.name == "nt":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def normalize_ffmpeg_path_input(raw: str | None) -> str:
    if not raw:
        return ""
    from app.setup_manager import normalize_qil_path_input

    return normalize_qil_path_input(str(raw))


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
    explicit_clean = normalize_ffmpeg_path_input(explicit_path) if explicit_path else ""
    if explicit_clean:
        if not is_safe_ffmpeg_path(explicit_clean):
            _log.warning("Configured FFmpeg path is invalid or missing, falling back to auto-detection: %s", explicit_clean)
        else:
            candidates.append(explicit_clean)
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


def _terminate_popen(
    proc: subprocess.Popen[bytes],
    *,
    grace_sec: float = 1.5,
    close_pipes: bool = True,
) -> None:
    try:
        terminate_process_tree(proc, grace_sec=grace_sec, close_pipes=close_pipes)
    except TypeError:
        terminate_process_tree(proc, grace_sec=grace_sec)


class _BoundedPipeBuffer:
    """Keep head + rolling tail strictly bounded so noisy subprocess output cannot exhaust memory."""

    def __init__(self, max_bytes: int = MAX_PIPE_CAPTURE_BYTES, head_bytes: int = _PIPE_HEAD_RESERVE_BYTES) -> None:
        self.max_bytes = max(256, int(max_bytes))
        self.head_bytes = max(0, min(self.max_bytes // 2, int(head_bytes)))
        self.tail_bytes = max(128, self.max_bytes - self.head_bytes)
        self._head = bytearray()
        self._tail = bytearray()
        self.total_seen = 0
        self.truncated = False
        self._lock = threading.Lock()

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            self.total_seen += len(chunk)
            if not self.truncated and len(self._head) < self.head_bytes:
                need = self.head_bytes - len(self._head)
                self._head.extend(chunk[:need])
                chunk = chunk[need:]
                if not chunk:
                    return
            if len(chunk) >= self.tail_bytes:
                self._tail = bytearray(chunk[-self.tail_bytes :])
                self.truncated = True
            else:
                self._tail.extend(chunk)
                if len(self._tail) > self.tail_bytes:
                    overflow = len(self._tail) - self.tail_bytes
                    del self._tail[:overflow]
                    self.truncated = True

    def getbytes(self) -> bytes:
        with self._lock:
            if not self.truncated:
                return bytes(self._head) + bytes(self._tail)
            marker = b"\n...[output truncated]...\n"
            budget = max(0, self.max_bytes - len(marker))
            head_keep = min(len(self._head), budget // 4)
            tail_keep = max(0, budget - head_keep)
            tail_part = bytes(self._tail[-tail_keep:]) if tail_keep > 0 else b""
            return bytes(self._head[:head_keep]) + marker + tail_part

    def getvalue(self) -> str:
        return self.getbytes().decode("utf-8", errors="replace")


def _parse_finite_float_param(
    value: Any,
    label: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
    strict_positive: bool = False,
) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label}必须是有效数字。")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}必须是有效数字。") from exc
    if not math.isfinite(num):
        raise ValueError(f"{label}不能为 NaN 或无穷大。")
    if strict_positive and num <= 0.0:
        raise ValueError(f"{label}必须大于 0。")
    if min_value is not None and num < min_value:
        if min_value == 0.0:
            raise ValueError(f"{label}不能小于 0。")
        raise ValueError(f"{label}不能小于 {min_value}。")
    if max_value is not None and num > max_value:
        raise ValueError(f"{label}超出允许上限（最大 {max_value:g}）。")
    return num


def _parse_finite_int_param(
    value: Any,
    label: str,
    *,
    min_value: int | None = None,
    strict_positive: bool = False,
) -> int:
    num = _parse_finite_float_param(
        value,
        label,
        min_value=float(min_value) if min_value is not None else None,
        strict_positive=strict_positive,
    )
    return int(num)


def _validate_gif_params(
    fps: Any,
    width: Any,
    max_mb: Any,
    start_sec: Any = None,
    end_sec: Any = None,
) -> tuple[int, int, float, float | None, float | None]:
    fps_f = _parse_finite_float_param(fps, "动图帧率", strict_positive=True)
    width_f = _parse_finite_float_param(width, "动图宽度", strict_positive=True)
    max_mb_f = _parse_finite_float_param(max_mb, "动图体积上限", min_value=0.0, max_value=MAX_GIF_MAX_MB)
    cur_fps = max(8, min(30, int(fps_f)))
    cur_width = max(200, min(1280, int(width_f)))
    start_f = (
        _parse_finite_float_param(start_sec, "开始秒数", min_value=0.0, max_value=MAX_TIMESTAMP_SEC)
        if start_sec is not None
        else None
    )
    end_f = (
        _parse_finite_float_param(end_sec, "结束秒数", min_value=0.0, max_value=MAX_TIMESTAMP_SEC)
        if end_sec is not None
        else None
    )
    if start_f is not None and end_f is not None:
        if end_f <= start_f:
            raise ValueError("结束秒数必须大于开始秒数。")
        if f"{end_f:.3f}" == f"{start_f:.3f}" or round(end_f, 3) <= round(start_f, 3):
            raise ValueError("结束秒数必须至少比开始秒数晚 0.001 秒。")
    return cur_fps, cur_width, max_mb_f, start_f, end_f


def _compute_wall_deadline(wall_timeout: float | None) -> tuple[float | None, float | None]:
    if wall_timeout is None:
        return None, None
    total = _parse_finite_float_param(wall_timeout, "FFmpeg 总超时时间", strict_positive=True)
    return time.monotonic() + total, total


def _remaining_wall_timeout(
    deadline: float | None,
    label: str,
    total_wall: float | None,
) -> float | None:
    if deadline is None:
        return None
    rem = deadline - time.monotonic()
    if rem <= 0.0:
        raise subprocess.TimeoutExpired(
            [label],
            total_wall if total_wall is not None else 0.0,
            output="",
            stderr=f"{label} 总超时时间已耗尽。",
        )
    return rem


def _replace_with_retry(src: Path, dst: Path) -> None:
    last_err: OSError | None = None
    for attempt in range(8):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if not (isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33)):
                raise
            last_err = exc
            time.sleep(0.015 * (attempt + 1))
    if last_err is not None:
        raise last_err


def _run_ffmpeg(
    cmd: list[str],
    *,
    timeout: float = DEFAULT_SUBPROCESS_TIMEOUT_SEC,
    idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT_SEC,
    wall_timeout: float | None = None,
    cancel_event: threading.Event | None = None,
    proc_register: Callable[[subprocess.Popen[bytes] | None], None] | None = None,
    job_id: str = "",
) -> subprocess.CompletedProcess[str]:
    eff_wall_raw = wall_timeout if wall_timeout is not None else timeout
    eff_wall = max(0.1, _parse_finite_float_param(eff_wall_raw, "FFmpeg 总超时时间", strict_positive=True))
    eff_idle: float | None = None
    if idle_timeout is not None:
        parsed_idle = _parse_finite_float_param(idle_timeout, "FFmpeg 空闲超时时间", min_value=0.0)
        if parsed_idle > 0.0:
            eff_idle = max(0.1, parsed_idle)

    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("已取消 FFmpeg 转码")

    extra_kwargs: dict[str, Any] = {"start_new_session": True} if os.name != "nt" else {}
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_creation_flags(),
        **extra_kwargs,
    )
    registry = get_global_process_registry()
    if not registry.register(proc, kind="ffmpeg", job_id=job_id):
        _terminate_popen(proc)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass
        raise InterruptedError("服务正在关闭，已取消 FFmpeg 转码")

    stdout_buf = _BoundedPipeBuffer(MAX_PIPE_CAPTURE_BYTES)
    stderr_buf = _BoundedPipeBuffer(MAX_PIPE_CAPTURE_BYTES)
    last_activity = [time.monotonic()]

    def _drain(pipe: Any, sink: _BoundedPipeBuffer) -> None:
        if pipe is None:
            return
        read_fn = getattr(pipe, "read1", None) or pipe.read
        try:
            while True:
                chunk = read_fn(16384)
                if not chunk:
                    break
                last_activity[0] = time.monotonic()
                sink.append(chunk)
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_buf), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_buf), daemon=True)
    t_out_started = False
    t_err_started = False

    def _join_and_close_pipes(join_timeout: float) -> None:
        if t_out_started:
            t_out.join(timeout=join_timeout)
        if t_err_started:
            t_err.join(timeout=join_timeout)
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass
        if proc.stdout is not None and (not t_out_started or not t_out.is_alive()):
            try:
                proc.stdout.close()
            except Exception:
                pass
        if proc.stderr is not None and (not t_err_started or not t_err.is_alive()):
            try:
                proc.stderr.close()
            except Exception:
                pass

    wall_deadline = time.monotonic() + eff_wall
    try:
        t_out.start()
        t_out_started = True
        t_err.start()
        t_err_started = True
        if proc_register is not None:
            proc_register(proc)

        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                _terminate_popen(proc, close_pipes=False)
                _join_and_close_pipes(1.0)
                raise InterruptedError("已取消 FFmpeg 转码")
            now = time.monotonic()
            rem_wall = wall_deadline - now
            if rem_wall <= 0:
                _terminate_popen(proc, close_pipes=False)
                _join_and_close_pipes(1.0)
                raise subprocess.TimeoutExpired(
                    cmd,
                    eff_wall,
                    output=stdout_buf.getvalue(),
                    stderr=stderr_buf.getvalue(),
                )
            sleep_for = min(0.15, rem_wall)
            if eff_idle is not None:
                rem_idle = eff_idle - (now - last_activity[0])
                if rem_idle <= 0:
                    _terminate_popen(proc, close_pipes=False)
                    _join_and_close_pipes(1.0)
                    err_s = stderr_buf.getvalue().strip() or f"FFmpeg 空闲超过 {eff_idle:.1f} 秒无输出，已强制终止"
                    raise subprocess.TimeoutExpired(
                        cmd,
                        eff_idle,
                        output=stdout_buf.getvalue(),
                        stderr=err_s,
                    )
                sleep_for = min(sleep_for, rem_idle)
            if cancel_event is not None:
                cancel_event.wait(timeout=sleep_for)
            else:
                time.sleep(sleep_for)

        _join_and_close_pipes(2.0)
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("已取消 FFmpeg 转码")
        return subprocess.CompletedProcess(
            cmd,
            proc.returncode,
            stdout=stdout_buf.getvalue(),
            stderr=stderr_buf.getvalue(),
        )
    finally:
        if proc.poll() is None:
            _terminate_popen(proc, close_pipes=False)
        _join_and_close_pipes(1.0)
        registry.unregister(proc)
        if proc_register is not None:
            proc_register(None)


def _safe_local_ffmpeg_path(path: Path | str) -> str:
    """Resolve a local path to an absolute filesystem path so FFmpeg never parses `-` flags or protocol prefixes."""
    return str(Path(path).resolve())


def _file_starts_with_playlist(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(64)
    except OSError:
        return False
    clean = head.lstrip(b"\xef\xbb\xbf \t\r\n")
    return clean.startswith(b"#EXTM3U") or clean.lower().startswith(b"ffconcat")


def _reject_playlist_file(path: Path) -> None:
    if _file_starts_with_playlist(path):
        raise RuntimeError(f"出于安全考虑，拒绝将播放列表脚本作为单视频文件处理：{path.name}")


def _atomic_tmp_path(dst_path: Path) -> Path:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    return dst_path.with_name(f".{dst_path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")


def _cleanup_quietly(path: Path | None) -> None:
    if path is None:
        return
    try:
        if _is_link_or_junction(path):
            return
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _normalize_pad_color(color: str) -> str:
    raw = (color or "").strip()
    if not raw:
        return "0xFFFFFF"
    match = _HEX_COLOR_RE.match(raw)
    if match:
        return f"0x{match.group(1).upper()}"
    short_match = _HEX_COLOR_SHORT_RE.match(raw)
    if short_match:
        s = short_match.group(1).upper()
        return f"0x{s[0]}{s[0]}{s[1]}{s[1]}{s[2]}{s[2]}"
    _log.warning("Invalid pad_color %r, falling back to 0xFFFFFF", raw)
    return "0xFFFFFF"


def _extract_stream_side_data_lines(stream_lines: list[str]) -> list[str]:
    """Return only indented lines belonging to `Side data:` sub-blocks (ignoring stream `Metadata:`)."""
    side_lines: list[str] = []
    side_indent: int | None = None
    for ln in stream_lines:
        stripped = ln.strip()
        if not stripped:
            continue
        indent = len(ln) - len(ln.lstrip(" \t"))
        if side_indent is None:
            if stripped.lower() == "side data:":
                side_indent = indent
        else:
            if indent <= side_indent:
                side_indent = indent if stripped.lower() == "side data:" else None
            else:
                side_lines.append(ln)
    return side_lines


def probe_video_info(
    mp4_path: Path,
    ffmpeg_path: str | Path | None = None,
    *,
    cancel_event: threading.Event | None = None,
    proc_register: Callable[[subprocess.Popen[bytes] | None], None] | None = None,
    idle_timeout: float | None = None,
    wall_timeout: float | None = None,
    job_id: str = "",
) -> dict[str, Any]:
    """Read width, height, duration_sec, fps, and has_audio via `ffmpeg -i` stderr."""
    src = Path(mp4_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到视频文件：{src}")
    _reject_playlist_file(src)
    exe = _require_ffmpeg(ffmpeg_path)
    eff_timeout = wall_timeout if wall_timeout is not None else 30.0
    res = _run_ffmpeg(
        [str(exe), "-hide_banner", "-protocol_whitelist", "file", "-i", _safe_local_ffmpeg_path(src)],
        timeout=eff_timeout,
        idle_timeout=idle_timeout if idle_timeout is not None else DEFAULT_IDLE_TIMEOUT_SEC,
        wall_timeout=wall_timeout,
        cancel_event=cancel_event,
        proc_register=proc_register,
        job_id=job_id,
    )
    output = f"{res.stdout}\n{res.stderr}"

    fmt_match = _INPUT_FMT_RE.search(output)
    container = (fmt_match.group(1) or "").lower() if fmt_match else ""
    container_tokens = {tok.strip().lower() for tok in container.split(",") if tok.strip()}
    if container_tokens and container_tokens.issubset(_STILL_IMAGE_CONTAINERS):
        raise RuntimeError(f"检测到静态图片格式（{container}），并非有效视频：{src.name}")
    if container_tokens and bool(container_tokens & _PLAYLIST_CONTAINERS):
        raise RuntimeError(f"出于安全考虑，拒绝将播放列表格式（{container}）作为单视频文件处理：{src.name}")

    duration_sec = 0.0
    dur_match = _DURATION_RE.search(output)
    if dur_match:
        hours, mins, secs = int(dur_match.group(1)), int(dur_match.group(2)), float(dur_match.group(3))
        duration_sec = round(hours * 3600 + mins * 60 + secs, 3)

    # Split stderr into per-stream blocks and pick the first non-`(attached pic)` video stream.
    # Never fall back to `(attached pic)` cover art so audio-only files with album art are rejected.
    stream_blocks: list[list[str]] = []
    cur_block: list[str] | None = None
    cur_hdr_indent = 0
    for raw_ln in output.splitlines():
        if _STREAM_HEADER_RE.match(raw_ln):
            cur_block = [raw_ln]
            cur_hdr_indent = len(raw_ln) - len(raw_ln.lstrip(" \t"))
            stream_blocks.append(cur_block)
        elif cur_block is not None:
            stripped = raw_ln.strip()
            if not stripped:
                cur_block = None
            else:
                indent = len(raw_ln) - len(raw_ln.lstrip(" \t"))
                if indent <= cur_hdr_indent or _STREAM_BOUNDARY_RE.match(stripped):
                    cur_block = None
                else:
                    cur_block.append(raw_ln)

    width = 0
    height = 0
    fps = 0.0
    video_codec = ""
    pix_fmt = ""
    has_audio = False
    audio_codec = ""
    for blk in stream_blocks:
        hdr = blk[0]
        if not has_audio:
            a_match = _AUDIO_STREAM_RE.search(hdr)
            if a_match:
                has_audio = True
                audio_codec = (a_match.group(1) or "").lower()
        if width > 0 and height > 0:
            continue
        hdr_low = hdr.lower()
        # Match FFmpeg `0:V:0` stream specifier: skip attached pictures and timed thumbnails.
        if "(attached pic)" in hdr_low or "(timed thumbnails)" in hdr_low:
            continue
        vid_match = _VIDEO_STREAM_RE.search(hdr)
        if not vid_match:
            continue
        width = int(vid_match.group(1))
        height = int(vid_match.group(2))
        if vid_match.group(3):
            fps = round(float(vid_match.group(3)), 3)
        codec_match = _VIDEO_CODEC_RE.search(hdr)
        if codec_match:
            video_codec = codec_match.group(1).lower()
            pix_fmt = codec_match.group(2).lower()
        # Only `Side data: displaymatrix / Display Matrix` triggers FFmpeg auto-rotation on decode;
        # plain MKV/WebM `Metadata: ROTATE` tags without displaymatrix are NOT auto-rotated by FFmpeg.
        side_data_text = "\n".join(_extract_stream_side_data_lines(blk[1:]))
        rot_match = _DISPLAY_MATRIX_ROT_RE.search(side_data_text)
        if rot_match:
            try:
                rot_deg = float(rot_match.group(1))
                if math.isfinite(rot_deg) and abs((rot_deg % 180.0) - 90.0) < 1.0:
                    width, height = height, width
            except ValueError:
                pass
    if width <= 0 or height <= 0:
        raise RuntimeError(f"无法读取视频画面尺寸：{src.name}")
    if width > MAX_VIDEO_AXIS or height > MAX_VIDEO_AXIS or (width * height) > MAX_VIDEO_PIXELS:
        raise RuntimeError(f"视频画面分辨率超出安全上限（{width}x{height}）：{src.name}")

    return {
        "width": width,
        "height": height,
        "duration_sec": duration_sec,
        "fps": fps,
        "has_audio": has_audio,
        "video_codec": video_codec,
        "pix_fmt": pix_fmt,
        "audio_codec": audio_codec,
        "container": container,
    }


_HLS_DELIM_CHARS = ", \t\r\n\x0b\x0c"
_HLS_LINE_SPLIT_RE = re.compile(r"\r\n|\r|\n")


def _split_hls_lines(text: str) -> list[str]:
    """Split HLS text strictly on CR/LF (matching FFmpeg `ff_get_chomp_line`, not VT/FF/NEL)."""
    return _HLS_LINE_SPLIT_RE.split(text or "")


def _parse_hls_attributes(line: str) -> tuple[str, list[tuple[str, str, str, str]]]:
    """Parse `#EXT-X-TAG:K=V,...` matching FFmpeg `ff_parse_key_value` grammar.

    Handles backslash escapes inside double-quoted strings, whitespace/comma attribute delimiters,
    adjacent attributes after closing quotes, and unquoted embedded quotes so no parser differential
    can hide `URI=` or `METHOD=` from validation/rewriting.
    """
    stripped = (line or "").strip()
    if ":" not in stripped:
        return stripped.upper(), []
    tag, rest = stripped.split(":", 1)
    attrs: list[tuple[str, str, str, str]] = []
    n = len(rest)
    i = 0
    while i < n:
        while i < n and rest[i] in _HLS_DELIM_CHARS:
            i += 1
        if i >= n:
            break
        eq_pos = rest.find("=", i)
        if eq_pos == -1:
            break
        key_chunk = rest[i:eq_pos]
        # If malformed non-k=v tokens preceded this attribute, isolate the trailing key token.
        last_delim = -1
        for dch in _HLS_DELIM_CHARS:
            pos = key_chunk.rfind(dch)
            if pos > last_delim:
                last_delim = pos
        if last_delim != -1:
            key_chunk = key_chunk[last_delim + 1 :]
        key_clean = key_chunk.strip()
        i = eq_pos + 1
        if i < n and rest[i] == '"':
            val_start = i
            i += 1
            unquoted_chars: list[str] = []
            closed = False
            while i < n:
                ch = rest[i]
                if ch == "\\":
                    if i + 1 >= n:
                        raise ValueError("HLS 播放列表包含未闭合的属性引号。")
                    unquoted_chars.append(rest[i + 1])
                    i += 2
                elif ch == '"':
                    i += 1
                    closed = True
                    break
                else:
                    unquoted_chars.append(ch)
                    i += 1
            if not closed:
                raise ValueError("HLS 播放列表包含未闭合的属性引号。")
            val_clean = rest[val_start:i]
            unquoted = "".join(unquoted_chars).strip()
        elif i < n and rest[i] == "'":
            end_sq = rest.find("'", i + 1)
            inner = rest[i + 1 : end_sq] if end_sq != -1 else ""
            after_ok = end_sq != -1 and (end_sq + 1 == n or rest[end_sq + 1] in _HLS_DELIM_CHARS)
            if after_ok and ("=" not in inner) and ('"' not in inner):
                val_clean = rest[i : end_sq + 1]
                unquoted = inner.strip()
                i = end_sq + 1
            else:
                # FFmpeg does not treat `'` as a quote; scan unquoted to delimiter so `'` cannot hide `URI=`.
                val_start = i
                while i < n and rest[i] not in _HLS_DELIM_CHARS:
                    i += 1
                val_clean = rest[val_start:i]
                unquoted = val_clean.strip()
        else:
            val_start = i
            while i < n and rest[i] not in _HLS_DELIM_CHARS:
                i += 1
            val_clean = rest[val_start:i]
            unquoted = val_clean.strip()
        if key_clean:
            attrs.append((key_clean, key_clean.upper(), val_clean, unquoted))
    return tag.strip().upper(), attrs


def _format_hls_tag(tag_raw: str, attrs: list[tuple[str, str, str, str]]) -> str:
    if not attrs:
        return tag_raw
    return f"{tag_raw}:" + ",".join(f"{k_raw}={v_raw}" for k_raw, _, v_raw, _ in attrs)


def _get_hls_attr(line: str, attr_name: str) -> str:
    """Return exact attribute value for `attr_name` (case-insensitive key match)."""
    target = attr_name.upper()
    try:
        _, attrs = _parse_hls_attributes(line)
    except ValueError:
        return ""
    for _, k_up, _, unquoted in attrs:
        if k_up == target:
            return unquoted
    return ""


def _parse_hls_attr_uri(line: str) -> str:
    """Extract exact `URI=` value from any `#EXT-X-*` directive without matching `*URI=`."""
    return _get_hls_attr(line, "URI")


def _replace_hls_attr_uri(line: str, local_name: str) -> str:
    """Rewrite the `URI=` attribute on an `#EXT-X-*` directive and drop duplicate `URI=` attributes."""
    tag_raw = line.split(":", 1)[0].strip() if ":" in line else line.strip()
    _, attrs = _parse_hls_attributes(line)
    new_attrs: list[tuple[str, str, str, str]] = []
    replaced = False
    for k_raw, k_up, v_raw, unquoted in attrs:
        if k_up == "URI":
            if not replaced:
                new_attrs.append((k_raw, k_up, f'"{local_name}"', local_name))
                replaced = True
            # Drop duplicate URI= attributes so secondary malicious targets cannot survive
            continue
        new_attrs.append((k_raw, k_up, v_raw, unquoted))
    return _format_hls_tag(tag_raw, new_attrs)


def _strip_hls_attr(line: str, attr_name: str) -> str:
    """Remove an exact attribute from an `#EXT-X-*` directive."""
    target = attr_name.upper()
    tag_raw = line.split(":", 1)[0].strip() if ":" in line else line.strip()
    _, attrs = _parse_hls_attributes(line)
    kept = [a for a in attrs if a[1] != target]
    return _format_hls_tag(tag_raw, kept)


def _validate_hls_remote_uri(abs_uri: str) -> str:
    """Strictly allow only http/https URIs when fetching remote HLS playlists/segments."""
    u = (abs_uri or "").strip()
    if not u or u.startswith(("\\\\", "//")) or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in u):
        raise ValueError("HLS 播放列表包含非法或不支持的地址。")
    parsed = urllib.parse.urlsplit(u)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"出于安全考虑，已拦截 HLS 中非 http/https 地址：{parsed.scheme or 'unknown'}")
    return u


def _is_link_or_junction(path: Path | os.PathLike[str] | str) -> bool:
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


def _has_symlink_or_junction_between(base_dir: Path, target_rel: str) -> bool:
    cur = base_dir
    for part in PurePosixPath(target_rel).parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if _is_link_or_junction(cur):
            return True
    return False


def _validate_local_hls_uri(uri_candidate: str, m3u8_dir: Path, parent_resolved: Path) -> Path:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in uri_candidate):
        raise ValueError("本地 HLS 播放列表包含非法控制字符，已拦截。")
    if uri_candidate != uri_candidate.strip() or "\ufeff" in uri_candidate:
        raise ValueError("本地 HLS 播放列表包含非法首尾空白或 BOM 字符，已拦截。")
    if "?" in uri_candidate or "#" in uri_candidate:
        raise ValueError("本地 HLS 播放列表包含查询参数或锚点引用，已拦截。")
    # Reject any scheme/protocol prefix (`file:`, `http:`, `crypto:`, `concat:`, etc.) and Windows drive letters (`C:`)
    if ":" in uri_candidate:
        raise ValueError("本地 HLS 播放列表包含远程、协议前缀或盘符路径引用，已拦截。")
    if uri_candidate.startswith(("/", "\\")):
        raise ValueError("本地 HLS 播放列表包含绝对或网络共享路径引用，已拦截。")
    if "\\" in uri_candidate:
        raise ValueError("本地 HLS 播放列表包含非法路径分隔符引用，已拦截。")
    if (
        ".." in PurePosixPath(uri_candidate).parts
        or ".." in PureWindowsPath(uri_candidate).parts
        or ".." in Path(uri_candidate).parts
    ):
        raise ValueError("本地 HLS 播放列表包含越权路径引用，已拦截。")
    if _has_symlink_or_junction_between(m3u8_dir, uri_candidate):
        raise ValueError("本地 HLS 播放列表包含符号链接或目录联接引用，已拦截。")
    resolved_target = (m3u8_dir / uri_candidate).resolve()
    try:
        resolved_target.relative_to(parent_resolved)
    except ValueError as exc:
        raise ValueError("本地 HLS 播放列表引用超出隔离临时目录，已拦截。") from exc
    return resolved_target


_HLS_PLAYLIST_REF_TAGS: frozenset[str] = frozenset(
    {"#EXT-X-STREAM-INF", "#EXT-X-MEDIA", "#EXT-X-I-FRAME-STREAM-INF", "#EXT-X-RENDITION-REPORT"}
)


def _file_starts_with_extm3u(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(64)
    except OSError:
        return False
    return head.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"#EXTM3U")


def _validate_local_m3u8_safety(m3u8_path: Path, _visited: set[Path] | None = None, _root_dir: Path | None = None) -> bool:
    """Ensure local `.m3u8` only references plain relative filenames inside its root directory.

    Validates all `#EXT-X-*` attributes named `URI` as well as all non-comment URI lines.
    Strictly blocks non-`.m3u8` sub-playlists (e.g. `.m3u`/`.txt`) and recursively validates
    any referenced sub-playlist or file starting with `#EXTM3U`.
    Returns True when the playlist uses encryption (needs `crypto` in whitelist).
    """
    if _visited is None and _is_link_or_junction(m3u8_path):
        raise ValueError("本地 HLS 播放列表不能为符号链接或目录联接，已拦截。")
    m3u8_resolved = m3u8_path.resolve()
    m3u8_dir = m3u8_resolved.parent
    parent_resolved = _root_dir if _root_dir is not None else m3u8_dir
    visited = _visited if _visited is not None else set()
    if m3u8_resolved in visited:
        return False
    visited.add(m3u8_resolved)

    text = m3u8_resolved.read_text(encoding="utf-8-sig", errors="replace")
    uses_crypto = False
    expect_variant_uri = False
    for raw_line in _split_hls_lines(text):
        # Match FFmpeg ff_get_chomp_line(): strip ONLY trailing ASCII whitespace (read_text utf-8-sig
        # already removed the single legal byte-0 BOM). Leading spaces or inner BOMs before `#` are NOT comments.
        line = raw_line.rstrip(" \t\r\n\x0b\x0c")
        if not line:
            continue
        if line.startswith("#"):
            line_up = line.upper()
            if line_up.startswith("#EXT-X-DEFINE"):
                raise ValueError("本地 HLS 播放列表包含不支持的 EXT-X-DEFINE 指令，已拦截。")
            if line_up.startswith("#EXT-X-") and "{$" in line:
                raise ValueError("本地 HLS 播放列表包含不支持的变量替换语法，已拦截。")
            if line_up.startswith("#EXT-X-STREAM-INF"):
                expect_variant_uri = True
            # Only `#EXT-X-*` directives carry RFC 8216 attribute lists; skip `#EXTINF` titles and plain comments.
            if ":" not in line or not line_up.startswith("#EXT-X-"):
                continue
            try:
                tag_up, attrs = _parse_hls_attributes(line)
            except ValueError as exc:
                raise ValueError(f"本地 HLS 播放列表语法异常，已拦截：{exc}") from exc
            if sum(1 for _, k_up, _, _ in attrs if k_up == "URI") > 1:
                raise ValueError("本地 HLS 播放列表指令包含重复 URI 属性，已拦截。")
            if tag_up in _HLS_CRYPTO_TAGS:
                methods = [unquoted.upper() for _, k_up, _, unquoted in attrs if k_up == "METHOD"]
                if len(methods) > 1:
                    raise ValueError("本地 HLS 播放列表密钥指令包含重复 METHOD 属性，已拦截。")
                method = methods[0] if methods else ""
                if method != "NONE":
                    uses_crypto = True
            is_playlist_ref_tag = tag_up in _HLS_PLAYLIST_REF_TAGS
            for _, k_up, raw_val, unquoted in attrs:
                if k_up == "URI":
                    if "\\" in raw_val:
                        raise ValueError("本地 HLS 播放列表 URI 属性包含非法反斜杠转义，已拦截。")
                    if raw_val.startswith("'"):
                        raise ValueError("本地 HLS 播放列表 URI 属性不支持单引号包裹，已拦截。")
                    if len(raw_val) >= 2 and raw_val[0] == '"' and raw_val[-1] == '"':
                        raw_inner = raw_val[1:-1]
                        if (
                            raw_inner != raw_inner.strip()
                            or "\ufeff" in raw_inner
                            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_inner)
                        ):
                            raise ValueError("本地 HLS 播放列表 URI 属性包含非法首尾空白或控制字符，已拦截。")
                    if unquoted:
                        resolved = _validate_local_hls_uri(unquoted, m3u8_dir, parent_resolved)
                        is_m3u8_ext = resolved.suffix.lower() == ".m3u8"
                        looks_like_playlist = (
                            tag_up not in _HLS_CRYPTO_TAGS
                            and tag_up != "#EXT-X-MAP"
                            and resolved.is_file()
                            and _file_starts_with_extm3u(resolved)
                        )
                        if is_playlist_ref_tag or looks_like_playlist:
                            if resolved.is_file() and (is_m3u8_ext or looks_like_playlist):
                                if _validate_local_m3u8_safety(resolved, visited, parent_resolved):
                                    uses_crypto = True
                            if not is_m3u8_ext:
                                raise ValueError("本地 HLS 子播放列表仅允许 .m3u8 扩展名，已拦截。")
                        elif is_m3u8_ext and resolved.is_file():
                            if _validate_local_m3u8_safety(resolved, visited, parent_resolved):
                                uses_crypto = True
            continue

        if "{$" in line:
            raise ValueError("本地 HLS 播放列表包含不支持的变量替换语法，已拦截。")
        resolved = _validate_local_hls_uri(line, m3u8_dir, parent_resolved)
        is_m3u8_ext = resolved.suffix.lower() == ".m3u8"
        is_variant_ref = expect_variant_uri
        expect_variant_uri = False
        looks_like_playlist = resolved.is_file() and _file_starts_with_extm3u(resolved)
        if is_variant_ref or is_m3u8_ext or looks_like_playlist:
            if resolved.is_file() and (is_m3u8_ext or looks_like_playlist):
                if _validate_local_m3u8_safety(resolved, visited, parent_resolved):
                    uses_crypto = True
            if not is_m3u8_ext:
                raise ValueError("本地 HLS 子播放列表仅允许 .m3u8 扩展名，已拦截。")
    return uses_crypto


def download_hls_to_local_dir(
    m3u8_file: Path,
    base_url: str,
    dest_dir: Path,
    *,
    headers: dict[str, str] | None = None,
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
    cancel_event: threading.Event | None = None,
    max_total_bytes: int = 300 * 1024 * 1024,
    max_segments: int = 300,
    max_depth: int = 2,
    max_keys: int = DEFAULT_MAX_HLS_KEYS,
    max_maps: int = DEFAULT_MAX_HLS_MAPS,
    max_playlist_lines: int = DEFAULT_MAX_HLS_PLAYLIST_LINES,
    max_playlist_bytes: int = DEFAULT_MAX_HLS_PLAYLIST_BYTES,
    wall_timeout: float = DEFAULT_SUBPROCESS_TIMEOUT_SEC,
) -> tuple[Path, bool]:
    """Download remote HLS playlist & segments through safe Python HTTP into `dest_dir` and rewrite local.m3u8."""
    from app.cloud_media import download_media_safely

    eff_wall_timeout = max(0.1, _parse_finite_float_param(wall_timeout, "HLS 下载总超时时间", strict_positive=True))
    deadline = time.monotonic() + eff_wall_timeout
    dest = Path(dest_dir)
    dest_existed = dest.exists()
    dest.mkdir(parents=True, exist_ok=True)
    cur_playlist_path = Path(m3u8_file)
    origin_url = _validate_hls_remote_uri(base_url)
    origin_scheme = urllib.parse.urlsplit(origin_url).scheme.lower()
    cur_url = origin_url
    bytes_used = 0
    unique_segs = 0
    playlist_seg_lines = 0
    key_count = 0
    map_count = 0
    total_requests = 0
    max_total_requests = max(1, int(max_segments)) + max(0, int(max_keys)) + max(0, int(max_maps)) + max(0, int(max_depth)) + 1
    has_crypto = False
    created_files: list[Path] = []
    max_total_lines = max(100, int(max_playlist_lines) * 4)

    def _track_created_file(target: Path) -> None:
        if target not in created_files and not target.exists() and not _is_link_or_junction(target):
            created_files.append(target)

    def _resolve_hls_ref(ref: str, base_for_ref: str | None = None) -> str:
        joined = urllib.parse.urljoin(cur_url if base_for_ref is None else base_for_ref, ref)
        checked = _validate_hls_remote_uri(joined)
        if origin_scheme == "https" and urllib.parse.urlsplit(checked).scheme.lower() != "https":
            raise ValueError("出于安全考虑，已拦截 HLS 从 HTTPS 降级至 HTTP 的不安全跳转。")
        return checked

    def _fetch_bytes_capped(
        target_url: str,
        out_name: str,
        *,
        strict_magic: bool = False,
        skip_text_magic_check: bool = False,
        max_item_bytes: int | None = None,
    ) -> tuple[Path, str]:
        nonlocal bytes_used, total_requests
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("已取消 HLS 视频流下载")
        rem_wall = deadline - time.monotonic()
        if rem_wall <= 0:
            raise RuntimeError("HLS 视频流下载超过总时长上限，已中止下载。")
        total_requests += 1
        if total_requests > max_total_requests:
            raise RuntimeError(f"HLS 总请求数超过上限（{max_total_requests} 次），已中止下载。")
        remain = max_total_bytes - bytes_used
        if remain <= 0:
            raise RuntimeError("HLS 视频总下载体积超过 300 MB 安全上限。")
        eff_max = min(remain, max_item_bytes) if max_item_bytes is not None else remain
        out_path = dest / out_name
        _track_created_file(out_path)
        info = download_media_safely(
            target_url,
            out_path,
            media_kind="video",
            api_base=origin_url,
            allow_loopback=allow_loopback,
            allow_private_lan=allow_private_lan,
            headers=headers,
            max_bytes=eff_max,
            cancel_event=cancel_event,
            strict_magic=strict_magic,
            skip_text_magic_check=skip_text_magic_check,
            wall_timeout=rem_wall,
        )
        bytes_used += int(info.get("bytes_size") or 0)
        raw_final = str(info.get("final_url") or "").strip()
        final_url = target_url
        if raw_final:
            checked_final = _validate_hls_remote_uri(raw_final)
            if origin_scheme == "https" and urllib.parse.urlsplit(checked_final).scheme.lower() != "https":
                raise ValueError("出于安全考虑，已拦截 HLS 从 HTTPS 降级至 HTTP 的不安全跳转。")
            final_url = checked_final
        return out_path, final_url

    try:
        # Follow master playlist -> highest-bandwidth variant playlist (depth <= max_depth),
        # while preserving any matching `#EXT-X-MEDIA:TYPE=AUDIO` separate rendition URI.
        depth = 0
        selected_audio_url: str | None = None
        selected_variant_bw = 1000000
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("已取消 HLS 视频流下载")
            if cur_playlist_path.stat().st_size > max_playlist_bytes:
                raise RuntimeError("HLS 播放列表体积超过安全上限，已拒绝解析。")
            raw_text = cur_playlist_path.read_text(encoding="utf-8-sig", errors="replace")
            lines = _split_hls_lines(raw_text)
            if len(lines) > max_total_lines:
                raise RuntimeError(f"HLS 播放列表行数过多（超过 {max_total_lines} 行），已中止下载。")
            variants: list[tuple[int, str, str]] = []
            audio_groups: dict[str, list[tuple[int, str]]] = {}
            for raw_ln in lines:
                ln = raw_ln.lstrip("\ufeff").strip()
                if ln.upper().startswith("#EXT-X-MEDIA:"):
                    _, media_attrs = _parse_hls_attributes(ln)
                    media_uris = [unquoted for _, k_up, _, unquoted in media_attrs if k_up == "URI"]
                    if len(media_uris) > 1:
                        raise ValueError("HLS 播放列表媒体轨道指令包含重复 URI 属性，已拦截。")
                    m_type = next((unquoted.upper() for _, k_up, _, unquoted in media_attrs if k_up == "TYPE"), "")
                    m_group = next((unquoted for _, k_up, _, unquoted in media_attrs if k_up == "GROUP-ID"), "")
                    if m_type == "AUDIO" and m_group and media_uris and media_uris[0]:
                        m_def = next((unquoted.upper() for _, k_up, _, unquoted in media_attrs if k_up == "DEFAULT"), "")
                        m_auto = next((unquoted.upper() for _, k_up, _, unquoted in media_attrs if k_up == "AUTOSELECT"), "")
                        prio = 2 if m_def == "YES" else (1 if m_auto == "YES" else 0)
                        audio_groups.setdefault(m_group, []).append((prio, _resolve_hls_ref(media_uris[0], cur_url)))
            i = 0
            while i < len(lines):
                ln = lines[i].lstrip("\ufeff").strip()
                if ln.upper().startswith("#EXT-X-STREAM-INF"):
                    bw_str = _get_hls_attr(ln, "BANDWIDTH") or _get_hls_attr(ln, "AVERAGE-BANDWIDTH")
                    try:
                        bw = int(bw_str) if bw_str and bw_str.isdigit() else 0
                    except ValueError:
                        bw = 0
                    audio_gid = _get_hls_attr(ln, "AUDIO")
                    j = i + 1
                    while j < len(lines) and (not lines[j].lstrip("\ufeff").strip() or lines[j].lstrip("\ufeff").strip().startswith("#")):
                        j += 1
                    if j < len(lines):
                        variants.append((bw, lines[j].lstrip("\ufeff").strip(), audio_gid))
                        i = j
                i += 1
            if not variants:
                break
            if depth >= max_depth:
                raise RuntimeError("HLS 主播放列表嵌套层数过多，已拒绝解析。")
            variants.sort(key=lambda item: item[0], reverse=True)
            best_bw, best_variant_uri, best_audio_gid = variants[0]
            if best_bw > 0:
                selected_variant_bw = best_bw
            if best_audio_gid and best_audio_gid in audio_groups and selected_audio_url is None:
                cands = sorted(audio_groups[best_audio_gid], key=lambda item: item[0], reverse=True)
                selected_audio_url = cands[0][1]
            next_uri = _resolve_hls_ref(best_variant_uri, cur_url)
            depth += 1
            cur_playlist_path, cur_url = _fetch_bytes_capped(
                next_uri,
                f"playlist_{depth}.m3u8",
                strict_magic=False,
                max_item_bytes=max_playlist_bytes,
            )

        cached_uris: dict[str, str] = {}

        def _rewrite_media_playlist(media_lines: list[str], base_media_url: str, out_m3u8_name: str) -> Path:
            nonlocal has_crypto, key_count, map_count, playlist_seg_lines, unique_segs
            rewritten_lines: list[str] = []
            cur_seg_encrypted = False
            local_seg_count = 0
            for raw_line in media_lines:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("已取消 HLS 视频流下载")
                line = raw_line.lstrip("\ufeff").strip()
                if not line:
                    continue
                if line.startswith("#"):
                    if line.upper().startswith("#EXT-X-DEFINE"):
                        _log.warning("Skipping unsupported EXT-X-DEFINE tag in HLS media playlist")
                        continue
                    if ":" in line and line.upper().startswith("#EXT-X-"):
                        tag_up, attrs = _parse_hls_attributes(line)
                        uri_attrs = [unquoted for _, k_up, _, unquoted in attrs if k_up == "URI"]
                        if tag_up == "#EXT-X-KEY":
                            methods = [unquoted.upper() for _, k_up, _, unquoted in attrs if k_up == "METHOD"]
                            if len(methods) > 1:
                                raise ValueError("HLS 播放列表密钥指令包含重复 METHOD 属性，已拦截。")
                            if len(uri_attrs) > 1:
                                raise ValueError("HLS 播放列表密钥指令包含重复 URI 属性，已拦截。")
                            method = methods[0] if methods else ""
                            if method == "NONE":
                                cur_seg_encrypted = False
                                rewritten_lines.append(_strip_hls_attr(line, "URI"))
                                continue
                            if uri_attrs:
                                raw_uri = uri_attrs[0]
                                if not raw_uri:
                                    raise ValueError("HLS 播放列表密钥指令包含空的 URI 属性，已拦截。")
                                has_crypto = True
                                cur_seg_encrypted = True
                                abs_uri = _resolve_hls_ref(raw_uri, base_media_url)
                                if abs_uri not in cached_uris:
                                    key_count += 1
                                    if key_count > max_keys:
                                        raise RuntimeError(f"HLS 加密密钥数量超过上限（{max_keys} 个），已中止下载。")
                                    local_name = f"key_{key_count}.key"
                                    _fetch_bytes_capped(
                                        abs_uri,
                                        local_name,
                                        strict_magic=False,
                                        skip_text_magic_check=True,
                                        max_item_bytes=64 * 1024,
                                    )
                                    cached_uris[abs_uri] = local_name
                                line = _replace_hls_attr_uri(line, cached_uris[abs_uri])
                            elif method:
                                cur_seg_encrypted = True
                            rewritten_lines.append(line)
                            continue
                        if tag_up == "#EXT-X-MAP":
                            if len(uri_attrs) > 1:
                                raise ValueError("HLS 播放列表初始化片段指令包含重复 URI 属性，已拦截。")
                            if uri_attrs:
                                raw_uri = uri_attrs[0]
                                if not raw_uri:
                                    raise ValueError("HLS 播放列表初始化片段指令包含空的 URI 属性，已拦截。")
                                abs_uri = _resolve_hls_ref(raw_uri, base_media_url)
                                if abs_uri not in cached_uris:
                                    map_count += 1
                                    if map_count > max_maps:
                                        raise RuntimeError(f"HLS 初始化片段数量超过上限（{max_maps} 个），已中止下载。")
                                    local_name = f"init_{map_count}.mp4"
                                    _fetch_bytes_capped(
                                        abs_uri,
                                        local_name,
                                        strict_magic=False,
                                        skip_text_magic_check=cur_seg_encrypted,
                                    )
                                    cached_uris[abs_uri] = local_name
                                line = _replace_hls_attr_uri(line, cached_uris[abs_uri])
                            rewritten_lines.append(line)
                            continue
                        if tag_up not in _HLS_SUPPORTED_MEDIA_URI_TAGS and uri_attrs:
                            _log.warning("Skipping unsupported remote URI tag in HLS media playlist: %s", tag_up)
                            continue
                    rewritten_lines.append(line)
                    continue

                playlist_seg_lines += 1
                local_seg_count += 1
                if playlist_seg_lines > max_playlist_lines:
                    raise RuntimeError(f"HLS 播放列表分片条目过多（超过 {max_playlist_lines} 行），已中止下载。")
                abs_seg = _resolve_hls_ref(line, base_media_url)
                if abs_seg not in cached_uris:
                    unique_segs += 1
                    if unique_segs > max_segments:
                        raise RuntimeError(f"HLS 视频分片数量超过上限（{max_segments} 片），已中止下载。")
                    ext = Path(urllib.parse.urlsplit(abs_seg).path).suffix.lower()
                    if ext not in (".ts", ".m4s", ".mp4", ".aac", ".m4a"):
                        ext = ".ts"
                    local_seg = f"seg_{unique_segs:05d}{ext}"
                    # AES-encrypted segments are random ciphertext and may start with `{` or `[` bytes;
                    # skip text-magic sniffing while keeping HTTP Content-Type rejection intact.
                    _fetch_bytes_capped(
                        abs_seg,
                        local_seg,
                        strict_magic=False,
                        skip_text_magic_check=cur_seg_encrypted,
                    )
                    cached_uris[abs_seg] = local_seg
                rewritten_lines.append(cached_uris[abs_seg])

            if local_seg_count == 0:
                raise RuntimeError("HLS 播放列表中没有可下载的视频分片。")

            out_pl = dest / out_m3u8_name
            _track_created_file(out_pl)
            out_pl.write_text("\n".join(rewritten_lines) + "\n", encoding="utf-8")
            return out_pl

        if selected_audio_url is None:
            local_m3u8 = _rewrite_media_playlist(lines, cur_url, "local.m3u8")
            return local_m3u8, has_crypto

        _rewrite_media_playlist(lines, cur_url, "video.m3u8")
        audio_pl_path, audio_final_url = _fetch_bytes_capped(
            selected_audio_url,
            "audio_remote.m3u8",
            strict_magic=False,
            max_item_bytes=max_playlist_bytes,
        )
        if audio_pl_path.stat().st_size > max_playlist_bytes:
            raise RuntimeError("HLS 音频播放列表体积超过安全上限，已拒绝解析。")
        audio_lines = _split_hls_lines(audio_pl_path.read_text(encoding="utf-8-sig", errors="replace"))
        if len(audio_lines) > max_total_lines:
            raise RuntimeError(f"HLS 音频播放列表行数过多（超过 {max_total_lines} 行），已中止下载。")
        _rewrite_media_playlist(audio_lines, audio_final_url, "audio.m3u8")

        local_m3u8 = dest / "local.m3u8"
        _track_created_file(local_m3u8)
        local_m3u8.write_text(
            "#EXTM3U\n"
            "#EXT-X-VERSION:4\n"
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Audio",DEFAULT=YES,AUTOSELECT=YES,URI="audio.m3u8"\n'
            f'#EXT-X-STREAM-INF:BANDWIDTH={selected_variant_bw},AUDIO="aud"\n'
            "video.m3u8\n",
            encoding="utf-8",
        )
        return local_m3u8, has_crypto
    except BaseException:
        for created in reversed(created_files):
            _cleanup_quietly(created)
        if not dest_existed:
            try:
                dest.rmdir()
            except OSError:
                pass
        raise


def _validate_local_m3u8_safety_resolved(
    m3u8_path: Path,
    *,
    allowed_root: Path | None = None,
) -> tuple[bool, Path]:
    """Validate local `.m3u8` without symlink/junction root hijack and return `(uses_crypto, resolved_path)`."""
    if _is_link_or_junction(m3u8_path):
        raise ValueError("本地 HLS 播放列表不能为符号链接或目录联接，已拦截。")
    m3u8_resolved = m3u8_path.resolve()
    if allowed_root is not None:
        if _is_link_or_junction(allowed_root):
            raise ValueError("本地 HLS 隔离目录不能为符号链接或目录联接，已拦截。")
        root_resolved = allowed_root.resolve()
        try:
            rel_resolved = m3u8_resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise ValueError("本地 HLS 播放列表超出隔离目录范围，已拦截。") from exc
        if _has_symlink_or_junction_between(root_resolved, rel_resolved.as_posix()):
            raise ValueError("本地 HLS 播放列表路径包含符号链接或目录联接，已拦截。")
        try:
            abs_src = Path(os.path.abspath(str(m3u8_path)))
            abs_root = Path(os.path.abspath(str(allowed_root)))
            rel_raw = abs_src.relative_to(abs_root)
        except ValueError:
            rel_raw = None
        if rel_raw is not None and _has_symlink_or_junction_between(abs_root, rel_raw.as_posix()):
            raise ValueError("本地 HLS 播放列表路径包含符号链接或目录联接，已拦截。")
        uses_crypto = _validate_local_m3u8_safety(m3u8_resolved, _root_dir=root_resolved)
        return uses_crypto, m3u8_resolved
    if _is_link_or_junction(m3u8_path.parent):
        raise ValueError("本地 HLS 播放列表所在目录不能为符号链接或目录联接，已拦截。")
    uses_crypto = _validate_local_m3u8_safety(m3u8_resolved, _root_dir=m3u8_resolved.parent)
    return uses_crypto, m3u8_resolved


def remux_hls_to_mp4(
    m3u8_source: Path | str,
    dst_mp4: Path,
    *,
    ffmpeg_path: str | Path | None = None,
    allowed_root: Path | None = None,
    cancel_event: threading.Event | None = None,
    proc_register: Callable[[subprocess.Popen[bytes] | None], None] | None = None,
    idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT_SEC,
    wall_timeout: float | None = None,
    job_id: str = "",
) -> Path:
    """Remux a strictly LOCAL `.m3u8` playlist (downloaded via Python) into faststart MP4 atomically."""
    src_str = str(m3u8_source or "").strip()
    if not src_str:
        raise ValueError("HLS 播放列表地址不能为空。")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in src_str):
        raise ValueError("HLS 播放列表地址包含非法控制字符。")
    if (
        "://" in src_str
        or _FFMPEG_PROTOCOL_PREFIX_RE.match(src_str)
        or src_str.startswith(("\\\\", "//", "/\\", "\\/"))
    ):
        raise ValueError("出于安全考虑，FFmpeg 禁止直接拉取远端、网络共享或协议 URL 的 HLS 播放列表。")
    src_path = Path(src_str)
    if _is_link_or_junction(src_path):
        raise ValueError("本地 HLS 播放列表不能为符号链接或目录联接，已拦截。")
    if not src_path.is_file():
        raise FileNotFoundError(f"找不到本地 HLS 播放列表文件：{src_path}")
    uses_crypto, m3u8_resolved = _validate_local_m3u8_safety_resolved(src_path, allowed_root=allowed_root)
    whitelist = "file,crypto" if uses_crypto else "file"

    wall_deadline, wall_total = _compute_wall_deadline(wall_timeout)
    dst = Path(dst_mp4)
    exe = _require_ffmpeg(ffmpeg_path)
    tmp_out = _atomic_tmp_path(dst)
    try:
        base_cmd = [
            str(exe),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            *_PROGRESS_ARGS,
            "-protocol_whitelist",
            whitelist,
            "-allowed_extensions",
            "ts,m4s,mp4,aac,m4a,key,m3u8",
            "-i",
            str(m3u8_resolved),
            "-c",
            "copy",
        ]
        cmd_with_bsf = [*base_cmd, "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", "-f", "mp4", _safe_local_ffmpeg_path(tmp_out)]
        res = _run_ffmpeg(
            cmd_with_bsf,
            idle_timeout=idle_timeout,
            wall_timeout=_remaining_wall_timeout(wall_deadline, "remux_hls_to_mp4", wall_total),
            cancel_event=cancel_event,
            proc_register=proc_register,
            job_id=job_id,
        )
        if res.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
            _cleanup_quietly(tmp_out)
            cmd_no_bsf = [*base_cmd, "-movflags", "+faststart", "-f", "mp4", _safe_local_ffmpeg_path(tmp_out)]
            res2 = _run_ffmpeg(
                cmd_no_bsf,
                idle_timeout=idle_timeout,
                wall_timeout=_remaining_wall_timeout(wall_deadline, "remux_hls_to_mp4", wall_total),
                cancel_event=cancel_event,
                proc_register=proc_register,
                job_id=job_id,
            )
            if res2.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
                err_txt = (res2.stderr or res.stderr or "").strip() or f"退出码 {res2.returncode}"
                raise RuntimeError(f"HLS 视频流合并为 MP4 失败：{err_txt}")
        _replace_with_retry(tmp_out, dst)
        return dst
    except Exception:
        _cleanup_quietly(tmp_out)
        raise


def ensure_webview_playable_mp4(
    src_mp4: Path,
    *,
    ffmpeg_path: str | Path | None = None,
    cancel_event: threading.Event | None = None,
    proc_register: Callable[[subprocess.Popen[bytes] | None], None] | None = None,
    idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT_SEC,
    wall_timeout: float | None = None,
    job_id: str = "",
) -> tuple[bool, list[str]]:
    """Whitelist-ensure WebView playability: MP4 container + H.264 `yuv420p` + even dims + AAC/MP3 audio."""
    src = Path(src_mp4)
    if not src.is_file():
        raise FileNotFoundError(f"找不到视频文件：{src}")
    wall_deadline, wall_total = _compute_wall_deadline(wall_timeout)
    exe = _require_ffmpeg(ffmpeg_path)
    info = probe_video_info(
        src,
        ffmpeg_path=exe,
        cancel_event=cancel_event,
        proc_register=proc_register,
        idle_timeout=idle_timeout,
        wall_timeout=_remaining_wall_timeout(wall_deadline, "ensure_webview_playable_mp4", wall_total),
        job_id=job_id,
    )
    codec = str(info.get("video_codec") or "").lower()
    pix = str(info.get("pix_fmt") or "").lower()
    acodec = str(info.get("audio_codec") or "").lower()
    container = str(info.get("container") or "").lower()
    w = int(info.get("width") or 0)
    h = int(info.get("height") or 0)
    container_tokens = {tok.strip().lower() for tok in container.split(",") if tok.strip()}
    is_mp4_ok = bool(container_tokens & {"mp4", "mov", "m4a"})
    is_video_ok = codec == "h264" and pix == "yuv420p" and (w % 2 == 0) and (h % 2 == 0) and is_mp4_ok
    is_audio_ok = (not info.get("has_audio")) or (not acodec) or acodec in ("aac", "mp3")
    if is_video_ok and is_audio_ok:
        return False, []

    tmp_out = _atomic_tmp_path(src)
    src_safe = _safe_local_ffmpeg_path(src)
    tmp_out_safe = _safe_local_ffmpeg_path(tmp_out)
    try:
        # Fast audio-only remux when video stream is already WebView-safe H.264 yuv420p even MP4
        if is_video_ok and not is_audio_ok:
            cmd_a = [
                str(exe), "-y", "-hide_banner", "-loglevel", "error", *_PROGRESS_ARGS,
                "-protocol_whitelist", "file", "-i", src_safe,
                "-map", "0:V:0", "-c:v", "copy", "-map", "0:a?", "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart", "-f", "mp4", tmp_out_safe,
            ]
            res_a = _run_ffmpeg(
                cmd_a,
                idle_timeout=idle_timeout,
                wall_timeout=_remaining_wall_timeout(wall_deadline, "ensure_webview_playable_mp4", wall_total),
                cancel_event=cancel_event,
                proc_register=proc_register,
                job_id=job_id,
            )
            if res_a.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
                _replace_with_retry(tmp_out, src)
                return True, [f"已将音频编码（{acodec}）自动转为通用 AAC，避免浏览器播放静音。"]

        # Always scale odd dimensions to even (>= 2px so 1px edges never evaluate to 0)
        vf_even = "scale=max(2\\,trunc(iw/2)*2):max(2\\,trunc(ih/2)*2)"
        for encoder_name, encoder_args in _WEBVIEW_H264_ENCODERS:
            _cleanup_quietly(tmp_out)
            cmd = [
                str(exe),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                *_PROGRESS_ARGS,
                "-protocol_whitelist",
                "file",
                "-i",
                src_safe,
                "-map",
                "0:V:0",
                "-vf",
                vf_even,
                *encoder_args,
            ]
            if info.get("has_audio"):
                cmd.extend(["-map", "0:a?", "-c:a", "aac", "-b:a", "128k"])
            cmd.extend(["-movflags", "+faststart", "-f", "mp4", tmp_out_safe])
            res = _run_ffmpeg(
                cmd,
                idle_timeout=idle_timeout,
                wall_timeout=_remaining_wall_timeout(wall_deadline, "ensure_webview_playable_mp4", wall_total),
                cancel_event=cancel_event,
                proc_register=proc_register,
                job_id=job_id,
            )
            if res.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
                _replace_with_retry(tmp_out, src)
                _log.info("Transcoded %s (%s/%s/%s) to H.264 yuv420p via %s", src.name, codec, pix, acodec, encoder_name)
                return True, [f"已将高规格编码（{codec or '未知'}/{pix or '未知'}）自动转为通用 H.264，避免浏览器黑屏。"]
        _cleanup_quietly(tmp_out)
        return False, [
            f"视频编码为 {codec or '未知'}/{pix or '未知'}，当前 FFmpeg 缺少 H.264 编码器，部分浏览器可能黑屏但可下载后用播放器观看。"
        ]
    except Exception:
        _cleanup_quietly(tmp_out)
        raise


def ensure_audio_track(
    src_mp4: Path,
    *,
    ffmpeg_path: str | Path | None = None,
    cancel_event: threading.Event | None = None,
    proc_register: Callable[[subprocess.Popen[bytes] | None], None] | None = None,
    idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT_SEC,
    wall_timeout: float | None = None,
    job_id: str = "",
) -> bool:
    """Inject a silent AAC track via `anullsrc` when a video lacks audio (prevents concat/platform failures)."""
    src = Path(src_mp4)
    if not src.is_file():
        raise FileNotFoundError(f"找不到视频文件：{src}")
    wall_deadline, wall_total = _compute_wall_deadline(wall_timeout)
    exe = _require_ffmpeg(ffmpeg_path)
    info = probe_video_info(
        src,
        ffmpeg_path=exe,
        cancel_event=cancel_event,
        proc_register=proc_register,
        idle_timeout=idle_timeout,
        wall_timeout=_remaining_wall_timeout(wall_deadline, "ensure_audio_track", wall_total),
        job_id=job_id,
    )
    if info.get("has_audio"):
        return False
    tmp_out = _atomic_tmp_path(src)
    try:
        cmd = [
            str(exe), "-y", "-hide_banner", "-loglevel", "error", *_PROGRESS_ARGS,
            "-protocol_whitelist", "file", "-i", _safe_local_ffmpeg_path(src),
            "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-map", "0:V:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "aac", "-shortest",
            "-movflags", "+faststart", "-f", "mp4", _safe_local_ffmpeg_path(tmp_out),
        ]
        res = _run_ffmpeg(
            cmd,
            idle_timeout=idle_timeout,
            wall_timeout=_remaining_wall_timeout(wall_deadline, "ensure_audio_track", wall_total),
            cancel_event=cancel_event,
            proc_register=proc_register,
            job_id=job_id,
        )
        if res.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
            raise RuntimeError(f"补齐静音音轨失败：{(res.stderr or '').strip() or f'退出码 {res.returncode}'}")
        _replace_with_retry(tmp_out, src)
        return True
    except Exception:
        _cleanup_quietly(tmp_out)
        raise


def extract_poster_png(
    mp4_path: Path,
    dst_png: Path,
    *,
    ffmpeg_path: str | Path | None = None,
    timestamp_sec: float = 0.0,
    cancel_event: threading.Event | None = None,
    proc_register: Callable[[subprocess.Popen[bytes] | None], None] | None = None,
    idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT_SEC,
    wall_timeout: float | None = None,
    job_id: str = "",
) -> Path:
    """Extract one PNG poster frame from a video file using atomic replacement."""
    src = Path(mp4_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到视频文件：{src}")
    _reject_playlist_file(src)
    ts = _parse_finite_float_param(timestamp_sec, "抽帧时间点", min_value=0.0, max_value=MAX_TIMESTAMP_SEC)
    dst = Path(dst_png)
    exe = _require_ffmpeg(ffmpeg_path)
    tmp_out = _atomic_tmp_path(dst)
    try:
        # Explicitly select PNG encoder (`-c:v png -pix_fmt rgb24 -update 1`) so `.tmp` output never
        # falls back to MJPEG (which fails on limited-range YUV in FFmpeg 9 and emits JPEG bytes).
        cmd = [
            str(exe),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-protocol_whitelist",
            "file",
            "-ss",
            f"{ts:.3f}",
            "-i",
            _safe_local_ffmpeg_path(src),
            "-map",
            "0:V:0",
            "-an",
            "-sn",
            "-dn",
            "-frames:v",
            "1",
            "-c:v",
            "png",
            "-pix_fmt",
            "rgb24",
            "-update",
            "1",
            "-f",
            "image2",
            _safe_local_ffmpeg_path(tmp_out),
        ]
        eff_timeout = wall_timeout if wall_timeout is not None else 60.0
        res = _run_ffmpeg(
            cmd,
            timeout=eff_timeout,
            idle_timeout=idle_timeout,
            wall_timeout=wall_timeout,
            cancel_event=cancel_event,
            proc_register=proc_register,
            job_id=job_id,
        )
        if res.returncode != 0:
            raise RuntimeError(f"提取视频封面帧失败：{res.stderr.strip() or f'退出码 {res.returncode}'}")
        if not tmp_out.is_file() or tmp_out.stat().st_size == 0:
            raise RuntimeError("在指定时间点未提取到有效画面帧（可能已超出视频总时长）。")
        _replace_with_retry(tmp_out, dst)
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
    idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT_SEC,
    wall_timeout: float | None = None,
    job_id: str = "",
) -> None:
    eff_fps, eff_width, _, eff_start, eff_end = _validate_gif_params(fps, width, 0.0, start_sec, end_sec)
    wall_deadline, wall_total = _compute_wall_deadline(wall_timeout)
    trim_args: list[str] = []
    if eff_start is not None:
        trim_args.extend(["-ss", f"{eff_start:.3f}"])
    if eff_end is not None:
        trim_args.extend(["-to", f"{eff_end:.3f}"])

    _reject_playlist_file(src)
    src_safe = _safe_local_ffmpeg_path(src)
    dst_safe = _safe_local_ffmpeg_path(dst)
    # Clamp scaled height >= 1 so extreme aspect-ratio videos never compute 0px height in FFmpeg scale.
    scale_filter = f"fps={eff_fps},scale=min({eff_width}\\,iw):max(1\\,trunc(ow/a+0.5)):flags=lanczos"
    with tempfile.TemporaryDirectory(prefix="naiwa_pal_") as pal_dir:
        palette_path = Path(pal_dir) / "palette.png"
        palette_safe = _safe_local_ffmpeg_path(palette_path)
        cmd_pass1 = [
            str(exe),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            *_PROGRESS_ARGS,
            "-protocol_whitelist",
            "file",
            *trim_args,
            "-i",
            src_safe,
            "-map",
            "0:V:0",
            "-vf",
            f"{scale_filter},palettegen=stats_mode=diff",
            "-frames:v",
            "1",
            "-c:v",
            "png",
            "-update",
            "1",
            "-f",
            "image2",
            palette_safe,
        ]
        res1 = _run_ffmpeg(
            cmd_pass1,
            idle_timeout=idle_timeout,
            wall_timeout=_remaining_wall_timeout(wall_deadline, "_run_two_pass_gif", wall_total),
            cancel_event=cancel_event,
            proc_register=proc_register,
            job_id=job_id,
        )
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
            *_PROGRESS_ARGS,
            "-protocol_whitelist",
            "file",
            *trim_args,
            "-i",
            src_safe,
            "-protocol_whitelist",
            "file",
            "-i",
            palette_safe,
            "-lavfi",
            f"[0:V:0]{scale_filter} [x]; [x][1:v] paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle",
            "-loop",
            "0",
            "-f",
            "gif",
            dst_safe,
        ]
        res2 = _run_ffmpeg(
            cmd_pass2,
            idle_timeout=idle_timeout,
            wall_timeout=_remaining_wall_timeout(wall_deadline, "_run_two_pass_gif", wall_total),
            cancel_event=cancel_event,
            proc_register=proc_register,
            job_id=job_id,
        )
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
    idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT_SEC,
    wall_timeout: float | None = None,
    job_id: str = "",
) -> Path:
    """Convert an MP4 (or sub-range) to a looping animated GIF via 2-pass palettegen/paletteuse."""
    cur_fps, cur_width, max_mb_f, start_f, end_f = _validate_gif_params(fps, width, max_mb, start_sec, end_sec)
    src = Path(mp4_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到视频文件：{src}")
    wall_deadline, wall_total = _compute_wall_deadline(wall_timeout)
    dst = Path(dst_gif)
    exe = _require_ffmpeg(ffmpeg_path)
    target_bytes = int(max_mb_f * 1024 * 1024) if max_mb_f > 0 else 0

    tmp_out = _atomic_tmp_path(dst)
    try:
        for attempt in range(4):
            _cleanup_quietly(tmp_out)
            _run_two_pass_gif(
                exe,
                src,
                tmp_out,
                fps=cur_fps,
                width=cur_width,
                start_sec=start_f,
                end_sec=end_f,
                cancel_event=cancel_event,
                proc_register=proc_register,
                idle_timeout=idle_timeout,
                wall_timeout=_remaining_wall_timeout(wall_deadline, "transcode_mp4_to_gif", wall_total),
                job_id=job_id,
            )
            if target_bytes <= 0 or tmp_out.stat().st_size <= target_bytes or attempt == 3:
                break
            next_width = max(200, int(cur_width * 0.78))
            next_fps = max(8, cur_fps - 2)
            if next_width == cur_width and next_fps == cur_fps:
                break
            cur_width = next_width
            cur_fps = next_fps
            _log.info("GIF exceeds %.2f MB; retrying shrink pass %d (%dpx, %dfps)", max_mb_f, attempt + 1, cur_width, cur_fps)
        _replace_with_retry(tmp_out, dst)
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
    idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT_SEC,
    wall_timeout: float | None = None,
    job_id: str = "",
) -> Path:
    """Slice a validated [start_sec, end_sec] window from a video and export a looping GIF."""
    eff_fps, eff_width, max_mb_f, start_f, end_f = _validate_gif_params(fps, width, max_mb, start_sec, end_sec)
    if start_f is None or end_f is None:
        raise ValueError("截取动图必须同时提供开始秒数和结束秒数。")
    if (end_f - start_f) > MAX_CLIP_DURATION_SEC:
        raise ValueError(f"单次截取动图最长支持 {int(MAX_CLIP_DURATION_SEC)} 秒，请缩短截取范围。")

    wall_deadline, wall_total = _compute_wall_deadline(wall_timeout)
    exe = _require_ffmpeg(ffmpeg_path)
    src = Path(mp4_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到视频文件：{src}")
    info = probe_video_info(
        src,
        ffmpeg_path=exe,
        cancel_event=cancel_event,
        proc_register=proc_register,
        idle_timeout=idle_timeout,
        wall_timeout=_remaining_wall_timeout(wall_deadline, "clip_mp4_to_gif", wall_total),
        job_id=job_id,
    )
    dur = float(info.get("duration_sec") or 0.0)
    if dur > 0 and start_f >= dur:
        raise ValueError(f"开始秒数（{start_f:.1f} 秒）已超出视频总时长（{dur:.1f} 秒）")

    return transcode_mp4_to_gif(
        src,
        dst_gif,
        ffmpeg_path=exe,
        fps=eff_fps,
        width=eff_width,
        max_mb=max_mb_f,
        start_sec=start_f,
        end_sec=end_f,
        cancel_event=cancel_event,
        proc_register=proc_register,
        idle_timeout=idle_timeout,
        wall_timeout=_remaining_wall_timeout(wall_deadline, "clip_mp4_to_gif", wall_total),
        job_id=job_id,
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
    idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT_SEC,
    wall_timeout: float | None = None,
    job_id: str = "",
) -> dict[str, Path]:
    """Composite a transparent RGBA caption PNG onto an MP4 (with optional frame padding & GIF export)."""
    pt = _parse_finite_int_param(pad_top, "上边框宽度", min_value=0)
    pb = _parse_finite_int_param(pad_bottom, "下边框宽度", min_value=0)
    pl = _parse_finite_int_param(pad_left, "左边框宽度", min_value=0)
    pr = _parse_finite_int_param(pad_right, "右边框宽度", min_value=0)
    eff_gif_fps, eff_gif_width, eff_gif_max_mb = gif_fps, gif_width, gif_max_mb
    if dst_gif is not None:
        eff_gif_fps, eff_gif_width, eff_gif_max_mb, _, _ = _validate_gif_params(gif_fps, gif_width, gif_max_mb)

    src = Path(src_mp4)
    overlay = Path(overlay_png)
    dst = Path(dst_mp4)
    gif_dst = Path(dst_gif) if dst_gif is not None else None
    if gif_dst is not None:
        same_target = False
        try:
            if dst.exists() and gif_dst.exists() and os.path.samefile(dst, gif_dst):
                same_target = True
        except OSError:
            pass
        if not same_target:
            try:
                same_target = dst.resolve() == gif_dst.resolve()
            except OSError:
                same_target = os.path.normcase(os.path.abspath(str(dst))) == os.path.normcase(
                    os.path.abspath(str(gif_dst))
                )
        if same_target:
            raise ValueError("输出动图路径不能与输出视频路径相同。")
    if not src.is_file():
        raise FileNotFoundError(f"找不到源视频文件：{src}")
    if not overlay.is_file():
        raise FileNotFoundError(f"找不到配字图层文件：{overlay}")

    wall_deadline, wall_total = _compute_wall_deadline(wall_timeout)
    exe = _require_ffmpeg(ffmpeg_path)
    info = probe_video_info(
        src,
        ffmpeg_path=exe,
        cancel_event=cancel_event,
        proc_register=proc_register,
        idle_timeout=idle_timeout,
        wall_timeout=_remaining_wall_timeout(wall_deadline, "burn_caption_onto_video", wall_total),
        job_id=job_id,
    )

    out_w = info["width"] + pl + pr
    out_h = info["height"] + pt + pb
    if out_w % 2 != 0:
        pr += 1
        out_w += 1
    if out_h % 2 != 0:
        pb += 1
        out_h += 1
    if out_w > MAX_VIDEO_AXIS or out_h > MAX_VIDEO_AXIS or (out_w * out_h) > MAX_VIDEO_PIXELS:
        raise ValueError(f"配字压制输出尺寸超出安全上限（{out_w}x{out_h}），请减小边框宽度。")

    from PIL import Image

    with Image.open(overlay) as ov_im:
        ov_w, ov_h = ov_im.size
    if ov_w <= 0 or ov_h <= 0:
        raise ValueError("配字图层尺寸无效。")
    if ov_w <= out_w and ov_h <= out_h:
        ov_filter = f"[1:v]format=rgba,pad={out_w}:{out_h}:0:0:color=0x00000000[ov];"
    else:
        ov_filter = f"[1:v]scale={out_w}:{out_h},format=rgba[ov];"

    color_expr = _normalize_pad_color(pad_color)
    filter_complex = (
        f"[0:V:0]pad={out_w}:{out_h}:{pl}:{pt}:color={color_expr}[bg];"
        f"{ov_filter}"
        f"[bg][ov]overlay=0:0:format=auto,format=yuv420p[outv]"
    )

    audio_codec = str(info.get("audio_codec") or "").lower()
    tmp_mp4 = _atomic_tmp_path(dst)
    src_safe = _safe_local_ffmpeg_path(src)
    overlay_safe = _safe_local_ffmpeg_path(overlay)
    tmp_mp4_safe = _safe_local_ffmpeg_path(tmp_mp4)
    tmp_gif: Path | None = None
    dst_backup: Path | None = None
    dst_existed = False
    mp4_committed = False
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
                *_PROGRESS_ARGS,
                "-protocol_whitelist",
                "file",
                "-i",
                src_safe,
                "-protocol_whitelist",
                "file",
                "-i",
                overlay_safe,
                "-filter_complex",
                filter_complex,
                "-map",
                "[outv]",
            ]
            if info.get("has_audio"):
                if audio_codec in ("aac", "mp3"):
                    cmd.extend(["-map", "0:a?", "-c:a", "copy"])
                else:
                    cmd.extend(["-map", "0:a?", "-c:a", "aac", "-b:a", "128k"])
            cmd.extend(
                [
                    *encoder_args,
                    "-movflags",
                    "+faststart",
                    "-f",
                    "mp4",
                    tmp_mp4_safe,
                ]
            )
            res = _run_ffmpeg(
                cmd,
                idle_timeout=idle_timeout,
                wall_timeout=_remaining_wall_timeout(wall_deadline, "burn_caption_onto_video", wall_total),
                cancel_event=cancel_event,
                proc_register=proc_register,
                job_id=job_id,
            )
            if res.returncode == 0 and tmp_mp4.is_file() and tmp_mp4.stat().st_size > 0:
                last_err = ""
                break
            last_err = f"[{encoder_name}] {res.stderr.strip() or f'退出码 {res.returncode}'}"
        else:
            raise RuntimeError(f"视频配字压制失败（所有可用编码器均未成功）：{last_err}")

        if gif_dst is not None:
            tmp_gif = _atomic_tmp_path(gif_dst)
            transcode_mp4_to_gif(
                tmp_mp4,
                tmp_gif,
                ffmpeg_path=exe,
                fps=eff_gif_fps,
                width=eff_gif_width,
                max_mb=eff_gif_max_mb,
                cancel_event=cancel_event,
                proc_register=proc_register,
                idle_timeout=idle_timeout,
                wall_timeout=_remaining_wall_timeout(wall_deadline, "burn_caption_onto_video", wall_total),
                job_id=job_id,
            )

        if gif_dst is not None and tmp_gif is not None:
            dst_existed = dst.is_file()
            if dst_existed:
                dst_backup = _atomic_tmp_path(dst)
                shutil.copy2(dst, dst_backup)
        _replace_with_retry(tmp_mp4, dst)
        mp4_committed = True
        outputs: dict[str, Path] = {"mp4": dst}
        if gif_dst is not None and tmp_gif is not None:
            _replace_with_retry(tmp_gif, gif_dst)
            outputs["gif"] = gif_dst
        _cleanup_quietly(dst_backup)
        return outputs
    except Exception:
        if mp4_committed and gif_dst is not None:
            try:
                if dst_existed and dst_backup is not None and dst_backup.is_file():
                    _replace_with_retry(dst_backup, dst)
                elif not dst_existed:
                    _cleanup_quietly(dst)
            except OSError as rb_exc:
                _log.warning("Failed to roll back %s after GIF replace failure: %s", dst, rb_exc)
        _cleanup_quietly(tmp_mp4)
        _cleanup_quietly(tmp_gif)
        _cleanup_quietly(dst_backup)
        raise
