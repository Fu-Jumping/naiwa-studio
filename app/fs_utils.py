"""Windows-lock resilient atomic filesystem helpers for Naiwa Studio."""

from __future__ import annotations

import errno
import logging
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path

_log = logging.getLogger("naiwa.fs")

_WIN_RETRYABLE_ERRORS = frozenset({5, 32, 33})
_WIN_EXDEV = 17
_WIN_DISK_FULL_ERRORS = frozenset({39, 112})
_WIN_PERMISSION_ERRORS = frozenset({5, 19, 32, 33})
_WIN_MISSING_OR_NET_ERRORS = frozenset({2, 3, 15, 21, 53, 55, 64, 67, 1200, 1203, 1231, 1232})
_WIN_INVALID_NAME_ERRORS = frozenset({123, 161, 206})


def _is_retryable_win_lock(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    winerr = getattr(exc, "winerror", None)
    return winerr in _WIN_RETRYABLE_ERRORS


def _is_exdev_error(exc: OSError) -> bool:
    if getattr(exc, "errno", None) == errno.EXDEV:
        return True
    if getattr(exc, "winerror", None) == _WIN_EXDEV:
        return True
    return False


def _short_tmp_prefix(dst: Path) -> str:
    stem = dst.name[:32] if dst.name else "file"
    return f".{stem}."


def replace_file_with_retry(
    src: Path,
    dst: Path,
    *,
    retries: int = 8,
    base_delay: float = 0.04,
) -> None:
    """Atomically replace `dst` with `src`, retrying transient Windows lock errors."""
    src_path = Path(src)
    dst_path = Path(dst)
    attempts = max(1, int(retries))
    delay = max(0.0, float(base_delay))
    last_err: OSError | None = None
    for attempt in range(attempts):
        try:
            os.replace(src_path, dst_path)
            return
        except OSError as exc:
            if not _is_retryable_win_lock(exc):
                raise
            last_err = exc
            if attempt + 1 < attempts and delay > 0.0:
                time.sleep(delay * (attempt + 1))
    if last_err is not None:
        raise last_err


def unlink_file_with_retry(
    path: Path,
    *,
    retries: int = 6,
    base_delay: float = 0.03,
    missing_ok: bool = True,
    ignore_errors: bool = False,
) -> bool:
    """Delete a file with retries for transient Windows lock errors.

    Returns True if the file was deleted or already absent; returns False only when
    `ignore_errors=True` and deletion still fails after retries.
    """
    target = Path(path)
    attempts = max(1, int(retries))
    delay = max(0.0, float(base_delay))
    last_err: OSError | None = None
    for attempt in range(attempts):
        try:
            target.unlink()
            return True
        except FileNotFoundError:
            if missing_ok:
                return True
            if ignore_errors:
                return False
            raise
        except OSError as exc:
            if not _is_retryable_win_lock(exc):
                if ignore_errors:
                    _log.warning("删除文件失败（已忽略）%s: %s", target.name, exc)
                    return False
                raise
            last_err = exc
            if attempt + 1 < attempts and delay > 0.0:
                time.sleep(delay * (attempt + 1))
    if ignore_errors:
        _log.warning("文件可能正被占用，重试删除失败（已忽略）%s: %s", target.name, last_err)
        return False
    assert last_err is not None
    raise last_err


def cross_drive_atomic_move(
    src: Path,
    dst: Path,
    *,
    retries: int = 8,
) -> None:
    """Move `src` to `dst` atomically, falling back to same-volume copy+replace on EXDEV."""
    src_path = Path(src)
    dst_path = Path(dst)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        replace_file_with_retry(src_path, dst_path, retries=retries)
        return
    except OSError as exc:
        if not _is_exdev_error(exc):
            raise

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(dst_path.parent),
            prefix=_short_tmp_prefix(dst_path),
            suffix=".tmp",
            delete=False,
        ) as wfh:
            tmp_path = Path(wfh.name)
            with src_path.open("rb") as rfh:
                shutil.copyfileobj(rfh, wfh, length=1024 * 1024)
            wfh.flush()
            os.fsync(wfh.fileno())
        replace_file_with_retry(tmp_path, dst_path, retries=retries)
        tmp_path = None
    finally:
        if tmp_path is not None:
            unlink_file_with_retry(tmp_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)

    # Target is already atomically committed; never fail the whole move if source unlink is locked.
    unlink_file_with_retry(src_path, retries=min(max(1, retries), 6), base_delay=0.03, missing_ok=True, ignore_errors=True)


def atomic_write_bytes(
    dst: Path,
    data: bytes,
    *,
    fsync: bool = True,
    retries: int = 8,
) -> None:
    """Atomically write raw bytes to `dst` via a unique sibling temp file + retry replace."""
    dst_path = Path(dst)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(dst_path.parent),
            prefix=_short_tmp_prefix(dst_path),
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(data)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
        replace_file_with_retry(tmp_path, dst_path, retries=retries)
        tmp_path = None
    finally:
        if tmp_path is not None:
            unlink_file_with_retry(tmp_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)


def atomic_write_text(
    dst: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    fsync: bool = True,
    retries: int = 8,
) -> None:
    """Atomically write text to `dst` via a unique sibling temp file + retry replace."""
    payload = text.encode(encoding)
    atomic_write_bytes(dst, payload, fsync=fsync, retries=retries)


def _describe_probe_error(exc: OSError) -> str:
    err_no = getattr(exc, "errno", None)
    winerr = getattr(exc, "winerror", None)
    if err_no == errno.ENOSPC or winerr in _WIN_DISK_FULL_ERRORS:
        return "所在磁盘空间已满，无法写入文件，请先清理空间或更换其他磁盘。"
    if isinstance(exc, PermissionError) or err_no in (errno.EACCES, errno.EPERM, errno.EROFS) or winerr in _WIN_PERMISSION_ERRORS:
        return "目标目录没有写入权限（可能是只读目录或被系统安全防护拦截），请检查权限或更换目录。"
    if err_no in (errno.ENAMETOOLONG,) or winerr in _WIN_INVALID_NAME_ERRORS:
        return "目标路径格式无效或路径过长，请换用更短的本地目录路径。"
    if (
        isinstance(exc, FileNotFoundError)
        or err_no in (errno.ENOENT, errno.ENODEV, errno.ENXIO, errno.EHOSTUNREACH, errno.ENETUNREACH)
        or winerr in _WIN_MISSING_OR_NET_ERRORS
    ):
        return "目标目录不存在、所在磁盘未挂载或网络共享不可访问，请检查路径与连接状态。"
    return f"无法写入目标目录（{type(exc).__name__}），请检查磁盘状态与写入权限。"


def probe_dir_writable(path: Path, *, create: bool = False) -> tuple[bool, str]:
    """Verify a directory is actually writable by creating, fsyncing, and unlinking a temp probe file."""
    raw = str(path)
    if not raw.strip() or "\x00" in raw:
        return False, "目标路径无效。"

    target = Path(path)
    try:
        if target.exists():
            if not target.is_dir():
                return False, "目标路径已存在同名文件，无法作为目录使用。"
        else:
            if not create:
                anchor = target.anchor
                if anchor and not Path(anchor).exists():
                    return False, "目标路径所在磁盘未连接或网络共享不可访问，请检查盘符或连接状态。"
                return False, "目标目录不存在或已被移动，请重新确认目录位置。"
            target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, _describe_probe_error(exc)

    probe_file = target / f".naiwa_write_probe_{uuid.uuid4().hex}.tmp"
    created = False
    try:
        fd = os.open(str(probe_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        created = True
        with os.fdopen(fd, "wb") as fh:
            fh.write(b"naiwa-probe")
            fh.flush()
            os.fsync(fh.fileno())
        unlink_file_with_retry(probe_file, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=False)
        created = False
        return True, ""
    except OSError as exc:
        if created:
            unlink_file_with_retry(probe_file, retries=3, base_delay=0.02, missing_ok=True, ignore_errors=True)
        return False, _describe_probe_error(exc)


def get_windows_short_path(path: Path) -> str:
    """Return Windows 8.3 short path for an existing path when available, else the original string."""
    raw = str(path)
    if os.name != "nt" or not raw:
        return raw
    try:
        if not Path(path).exists():
            return raw
    except OSError:
        return raw
    try:
        import ctypes
        import ctypes.wintypes as wt

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_short = kernel32.GetShortPathNameW
        get_short.argtypes = [wt.LPCWSTR, wt.LPWSTR, wt.DWORD]
        get_short.restype = wt.DWORD

        needed = int(get_short(raw, None, 0))
        if needed <= 0:
            return raw
        buf = ctypes.create_unicode_buffer(needed + 1)
        written = int(get_short(raw, buf, len(buf)))
        if written > 0 and buf.value:
            return buf.value
    except Exception:
        pass
    return raw
