"""Native frameless Windows desktop window launcher for Naiwa Studio V2 (pywebview + Edge WebView2)."""

from __future__ import annotations

import argparse
import errno
import hashlib
import inspect
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.parse
import uuid
import webbrowser
from pathlib import Path
from typing import Any, Callable

from app import win_native_frame
from app.fs_utils import (
    atomic_write_text,
    probe_dir_writable,
    replace_file_with_retry,
    unlink_file_with_retry,
)
from app.logging_setup import redact_text, scrub_home_dir
from app.process_registry import get_global_process_registry
from app.runtime_paths import (
    SingleInstanceLock,
    get_app_dir,
    get_app_state_root,
    get_default_data_dir,
    get_dotenv_candidates,
    get_resource_root,
    instance_mutex_name,
    is_frozen,
    is_portable_mode,
    read_storage_pointer,
    resolve_works_dir_info,
    safe_home_dir,
    sanitize_filename_stem,
    strip_path_quotes,
)
from app.server import NaiwaServer, create_server
from start import load_dotenv, resolve_port

PREFERRED_DESKTOP_PORT = 18765
INFLIGHT_PERSIST_GRACE_SEC = 3.0
DESKTOP_ERROR_LOG_MAX_BYTES = 1_000_000
_WINDOW_TITLE = "Naiwa Studio · 奶蛙创作工作台"
_CONFIRM_QUIT_DIALOG_TITLE = "确认退出 Naiwa Studio"
_MISSING_POINTER_DIALOG_TITLE = "找不到已配置的作品库目录 · Naiwa Studio"
_SW_SHOW = 5
_SW_RESTORE = 9

_PORT_BIND_ERRNOS = frozenset({errno.EADDRINUSE, errno.EADDRNOTAVAIL})
_PORT_BIND_WINERRORS = frozenset({10013, 10048, 10049})
_MANAGED_FOLDER_TARGETS: frozenset[str] = frozenset({"works", "models", "logs", "export"})
_MAX_EXPORT_ZIP_WORK_IDS = 100

_confirm_quit_cb: Callable[[dict[str, Any]], bool] | None = None
_missing_pointer_recovery_cb: Callable[[Path, Path], str] | None = None

# Backward-compatible aliases referencing shared SingleInstanceLock in app.runtime_paths (B-03)
_instance_mutex_name = instance_mutex_name
_SingleInstanceLock = SingleInstanceLock


def _is_port_bind_error(exc: BaseException) -> bool:
    """Return True only when an OSError represents a local socket bind conflict/permission error."""
    if not isinstance(exc, OSError):
        return False
    if getattr(exc, "errno", None) in _PORT_BIND_ERRNOS:
        return True
    if getattr(exc, "winerror", None) in _PORT_BIND_WINERRORS:
        return True
    return False


def _is_leaf_symlink_or_junction(path: Path) -> bool:
    """Return True if the leaf path itself is a symbolic link or Windows NTFS junction/reparse point."""
    try:
        if path.is_symlink():
            return True
        is_junc = getattr(os.path, "isjunction", None)
        if callable(is_junc) and is_junc(str(path)):
            return True
        st = os.lstat(str(path))
        if stat.S_ISLNK(st.st_mode):
            return True
        if os.name == "nt":
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
            if getattr(st, "st_file_attributes", 0) & reparse_flag:
                return True
    except OSError:
        return False
    return False


def _describe_save_os_error(exc: OSError) -> str:
    err_no = getattr(exc, "errno", None)
    winerr = getattr(exc, "winerror", None)
    if err_no == errno.ENOSPC or winerr in (39, 112):
        return "目标磁盘空间已满，无法保存文件，请清理空间或换用其他磁盘。"
    if isinstance(exc, PermissionError) or err_no in (errno.EACCES, errno.EPERM, errno.EROFS) or winerr in (5, 19, 32, 33):
        return "目标目录没有写入权限或文件正被占用，请更换保存位置或稍后重试。"
    if err_no == errno.ENAMETOOLONG or winerr in (123, 161, 206):
        return "目标文件路径无效或过长，请换用更短的文件名或目录。"
    return f"保存文件失败（{type(exc).__name__}），请检查目标磁盘与权限。"


def _resolve_mode_default_works_dir(
    repo_root: Path,
    *,
    state_root: Path,
    app_dir: Path,
) -> tuple[Path, str]:
    """Compute mode default works directory ignoring any `storage.json` pointer."""
    if is_frozen():
        if is_portable_mode(repo_root, app_dir=app_dir):
            return (app_dir / "studio_data").resolve(), "portable"
        local_app = strip_path_quotes(os.environ.get("LOCALAPPDATA", ""))
        if local_app:
            return (Path(local_app) / "NaiwaStudio" / "studio_data").resolve(), "default"
        home = safe_home_dir()
        if home is not None:
            return (home / "NaiwaStudio" / "studio_data").resolve(), "default"
        return (state_root / "studio_data").resolve(), "default"
    return (repo_root / "_local" / "studio_data").resolve(), "default"


def _prompt_missing_pointer_recovery(missing_dir: Path, fallback_dir: Path) -> str:
    """Ask the user how to recover when the configured `storage.json` works_dir is missing/unmounted.

    Returns one of `"retry"`, `"fallback"`, or `"exit"`. Never silently creates a brand-new folder.
    """
    cb = _missing_pointer_recovery_cb
    if callable(cb):
        try:
            choice = str(cb(missing_dir, fallback_dir) or "").strip().lower()
            if choice in ("retry", "fallback", "exit"):
                return choice
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("缺失目录恢复回调执行失败：%s", exc)
        return "exit"

    message = (
        f"找不到已配置的作品库目录：\n{missing_dir}\n\n"
        "该目录可能位于未连接的外置硬盘/U盘/网络共享中，或已被移动、删除。\n"
        "为防止误建空白目录或覆盖原有数据，应用已暂停启动。\n\n"
        "• 点击「是」：重新检查该目录（请先重新连接磁盘后再点）\n"
        f"• 点击「否」：本次改用默认目录启动（{fallback_dir}）\n"
        "• 点击「取消」：退出应用"
    )

    if os.name == "nt":
        try:
            import ctypes
            import ctypes.wintypes as wt

            user32 = ctypes.windll.user32
            user32.MessageBoxW.argtypes = [wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.UINT]
            user32.MessageBoxW.restype = ctypes.c_int
            # MB_YESNOCANCEL (0x03) | MB_ICONWARNING (0x30) | MB_SETFOREGROUND (0x10000) | MB_TOPMOST (0x40000)
            flags = 0x00000003 | 0x00000030 | 0x00010000 | 0x00040000
            res = int(user32.MessageBoxW(None, message, _MISSING_POINTER_DIALOG_TITLE, flags))
            if res == 6:  # IDYES
                return "retry"
            if res == 7:  # IDNO
                return "fallback"
            return "exit"  # IDCANCEL (2) or other
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("弹出缺失作品库恢复对话框失败：%s", exc)

    try:
        if sys.stderr is not None:
            print(message, file=sys.stderr, flush=True)
    except Exception:
        pass
    return "exit"


def _workspace_meta_path(works_dir: Path, *, state_root: Path | None = None) -> Path | None:
    if state_root is None:
        return None
    canonical = str(Path(works_dir).resolve()).lower().encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()[:16]
    return Path(state_root).resolve() / "runtime" / f"instance_{digest}.json"


def _write_instance_meta(
    works_dir: Path,
    *,
    state_root: Path | None,
    pid: int,
    hwnd: int = 0,
) -> Path | None:
    meta_path = _workspace_meta_path(works_dir, state_root=state_root)
    if meta_path is None:
        return None
    payload = {
        "pid": int(pid),
        "hwnd": int(hwnd),
        "works_dir": str(Path(works_dir).resolve()),
        "updated_at": time.time(),
    }
    try:
        atomic_write_text(meta_path, json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8", fsync=False)
        return meta_path
    except OSError:
        return None


def _read_instance_meta(works_dir: Path | None, *, state_root: Path | None = None) -> dict[str, Any]:
    if works_dir is None or state_root is None:
        return {}
    meta_path = _workspace_meta_path(works_dir, state_root=state_root)
    if meta_path is None:
        return {}
    try:
        if not meta_path.is_file():
            return {}
        data = json.loads(meta_path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _cleanup_instance_meta(works_dir: Path, *, state_root: Path | None, pid: int) -> None:
    meta_path = _workspace_meta_path(works_dir, state_root=state_root)
    if meta_path is None:
        return
    try:
        if not meta_path.is_file():
            return
        data = json.loads(meta_path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict) and int(data.get("pid") or 0) not in (0, int(pid)):
            return
    except (OSError, ValueError):
        pass
    unlink_file_with_retry(meta_path, retries=3, base_delay=0.02, missing_ok=True, ignore_errors=True)


def _find_window_hwnd_for_pid(user32: Any, target_pid: int, title: str) -> int:
    """Locate a top-level visible window belonging to `target_pid` matching the app title."""
    import ctypes
    import ctypes.wintypes as wt

    matches: list[int] = []
    fallback_pid_matches: list[int] = []

    enum_proc_type = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _callback(hwnd: int, _lparam: int) -> bool:
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            win_pid = wt.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if int(win_pid.value) != target_pid:
                return True
            length = int(user32.GetWindowTextLengthW(hwnd))
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                wtitle = buf.value
                if wtitle == title or wtitle.startswith("Naiwa Studio"):
                    matches.append(int(hwnd))
                    return False
            fallback_pid_matches.append(int(hwnd))
        except Exception:
            pass
        return True

    user32.EnumWindows.argtypes = [enum_proc_type, wt.LPARAM]
    user32.EnumWindows.restype = wt.BOOL
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsWindowVisible.restype = wt.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.GetWindowThreadProcessId.restype = wt.DWORD
    user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    cb = enum_proc_type(_callback)
    user32.EnumWindows(cb, 0)
    if matches:
        return matches[0]
    if fallback_pid_matches:
        return fallback_pid_matches[0]
    return 0


def _activate_existing_window(
    title: str = _WINDOW_TITLE,
    *,
    works_dir: Path | None = None,
    state_root: Path | None = None,
) -> bool:
    """Activate the existing desktop window for the target workspace (PID/HWND-aware, FindWindowW fallback)."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
        user32.FindWindowW.restype = wt.HWND
        user32.IsWindow.argtypes = [wt.HWND]
        user32.IsWindow.restype = wt.BOOL
        user32.IsIconic.argtypes = [wt.HWND]
        user32.IsIconic.restype = wt.BOOL
        user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wt.BOOL
        user32.SetForegroundWindow.argtypes = [wt.HWND]
        user32.SetForegroundWindow.restype = wt.BOOL
        user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        user32.GetWindowThreadProcessId.restype = wt.DWORD

        hwnd = 0
        meta = _read_instance_meta(works_dir, state_root=state_root)
        target_pid = int(meta.get("pid") or 0)
        target_hwnd = int(meta.get("hwnd") or 0)

        if target_hwnd > 0 and user32.IsWindow(target_hwnd):
            if target_pid > 0:
                win_pid = wt.DWORD(0)
                user32.GetWindowThreadProcessId(target_hwnd, ctypes.byref(win_pid))
                if int(win_pid.value) == target_pid:
                    hwnd = target_hwnd
            else:
                hwnd = target_hwnd

        if not hwnd and target_pid > 0:
            hwnd = _find_window_hwnd_for_pid(user32, target_pid, title)

        # Only fall back to title-based FindWindowW when no workspace-specific PID metadata exists,
        # preventing multi-workspace launches from activating a different workspace's window (B-30).
        if not hwnd and target_pid <= 0:
            hwnd = int(user32.FindWindowW(None, title) or 0)

        if not hwnd:
            return False
        user32.ShowWindow(hwnd, _SW_RESTORE if user32.IsIconic(hwnd) else _SW_SHOW)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception as exc:
        logging.getLogger("naiwa.desktop").warning("激活已有桌面窗口失败：%s", exc)
        return False


def _notify_already_running(
    *,
    works_dir: Path | None = None,
    state_root: Path | None = None,
) -> None:
    activated = _activate_existing_window(_WINDOW_TITLE, works_dir=works_dir, state_root=state_root)
    msg = "Naiwa Studio 已在运行，请切换到已打开的窗口。"
    if works_dir is not None:
        msg = f"当前作品库目录（{works_dir}）已有一份 Naiwa Studio 正在运行，请切换到已打开的窗口。"
    try:
        if sys.stderr is not None:
            print(msg, file=sys.stderr, flush=True)
    except Exception:
        pass
    if not activated and os.name == "nt":
        try:
            import ctypes
            import ctypes.wintypes as wt

            user32 = ctypes.windll.user32
            user32.MessageBoxW.argtypes = [wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.UINT]
            user32.MessageBoxW.restype = ctypes.c_int
            # MB_ICONINFORMATION (0x40) | MB_SETFOREGROUND (0x10000)
            user32.MessageBoxW(None, msg, "Naiwa Studio", 0x00000040 | 0x00010000)
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("弹出已在运行提示失败：%s", exc)


def _parse_count(value: Any) -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    try:
        return max(0, int(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def _first_count(mapping: dict[str, Any], *keys: str) -> tuple[bool, int]:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return True, _parse_count(mapping[key])
    return False, 0


def _count_live_procs(procs: Any) -> int:
    if not procs:
        return 0
    count = 0
    for proc in list(procs):
        if proc is None:
            continue
        poll_fn = getattr(proc, "poll", None)
        if callable(poll_fn):
            try:
                if poll_fn() is None:
                    count += 1
            except Exception:
                pass
        else:
            count += 1
    return count


def _count_video_from_jobs(jobs: Any) -> tuple[int, int]:
    if not isinstance(jobs, (list, tuple)):
        return 0, 0
    total = 0
    submitting = 0
    for job in jobs:
        if not isinstance(job, dict):
            continue
        status = str(job.get("status") or "").strip().lower()
        if status not in ("", "queued", "running", "submitting"):
            continue
        total += 1
        remote_id = str(job.get("remoteTaskId") or job.get("remote_task_id") or "").strip()
        if status in ("running", "submitting") and not remote_id:
            submitting += 1
    return total, submitting


def _build_active_tasks_summary(
    *,
    video: int = 0,
    video_submitting: int = 0,
    image: int = 0,
    transcode: int = 0,
    setup: int = 0,
    explicit_total: int | None = None,
    explicit_has_active: bool | None = None,
) -> dict[str, Any]:
    video = max(0, video)
    video_submitting = max(0, min(video_submitting, max(video, video_submitting)))
    if video_submitting > video:
        video = video_submitting
    image = max(0, image)
    transcode = max(0, transcode)
    setup = max(0, setup)

    component_sum = video + image + transcode + setup
    total = max(component_sum, max(0, explicit_total) if explicit_total is not None else 0)
    has_active = bool(explicit_has_active) if explicit_has_active is not None else (total > 0)
    if has_active and total == 0:
        total = 1

    details: list[str] = []
    if video > 0:
        if video_submitting > 0:
            details.append(f"视频 {video} 项（含 {video_submitting} 项正在提交扣费）")
        else:
            details.append(f"视频 {video} 项")
    if image > 0:
        details.append(f"生图 {image} 项")
    if transcode > 0:
        details.append(f"转码 {transcode} 项")
    if setup > 0:
        details.append(f"安装 {setup} 项")

    if has_active:
        message = f"当前有 {total} 项生成/处理任务正在进行中，直接退出可能中断保存"
        if details:
            message += f"（{'；'.join(details)}）"
        message += "。确定仍要退出吗？"
    else:
        message = ""

    return {
        "hasActive": has_active,
        "total": total,
        "video": video,
        "videoSubmitting": video_submitting,
        "image": image,
        "transcode": transcode,
        "setup": setup,
        "details": details,
        "message": message,
    }


def _extract_summary_counts(raw: dict[str, Any]) -> dict[str, Any]:
    has_video, video = _first_count(raw, "video", "videoCount", "video_count", "videoJobs", "video_jobs")
    has_sub, video_sub = _first_count(
        raw,
        "videoSubmitting",
        "video_submitting",
        "submittingVideo",
        "submitting_video",
        "submitting",
    )
    _, image = _first_count(raw, "image", "imageCount", "image_count", "imageJobs", "image_jobs")
    _, transcode = _first_count(
        raw,
        "transcode",
        "transcodeCount",
        "transcode_count",
        "transcodeJobs",
        "transcode_jobs",
        "previewProcs",
        "preview_procs",
    )
    _, setup = _first_count(raw, "setup", "setupCount", "setup_count", "setupRunning", "setup_running")
    has_total, total = _first_count(raw, "total", "totalActive", "total_active", "activeCount", "active_count", "count")

    has_active_raw: bool | None = None
    for key in ("hasActive", "has_active", "hasActiveTasks", "has_active_tasks"):
        if key in raw and raw[key] is not None:
            has_active_raw = bool(raw[key])
            break

    return {
        "video": video if has_video else 0,
        "video_submitting": video_sub if has_sub else 0,
        "image": image,
        "transcode": transcode,
        "setup": setup,
        "explicit_total": total if has_total else None,
        "explicit_has_active": has_active_raw,
    }


def _query_active_tasks_summary(server: Any) -> dict[str, Any]:
    """Inspect active image/video/transcode/setup tasks from server with safe compatibility fallbacks."""
    if server is None:
        return _build_active_tasks_summary()

    srv_summary_fn = getattr(server, "get_active_tasks_summary", None)
    if callable(srv_summary_fn):
        try:
            raw = srv_summary_fn()
            if isinstance(raw, dict):
                return _build_active_tasks_summary(**_extract_summary_counts(raw))
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("查询服务端活跃任务汇总失败，改为分项读取：%s", exc)

    video = 0
    video_sub = 0
    image = 0
    transcode = 0
    setup = 0
    extra_total = 0

    # Video jobs
    video_jobs = getattr(server, "video_jobs", None)
    vj_summary_fn = getattr(video_jobs, "get_active_tasks_summary", None)
    vj_handled = False
    if callable(vj_summary_fn):
        try:
            vraw = vj_summary_fn()
            if isinstance(vraw, dict):
                counts = _extract_summary_counts(vraw)
                video = counts["video"]
                video_sub = counts["video_submitting"]
                if video == 0 and counts["explicit_total"]:
                    video = counts["explicit_total"]
                elif video == 0 and counts["explicit_has_active"]:
                    video = 1
                vj_handled = True
        except Exception:
            pass
    if not vj_handled:
        vj_list_fn = getattr(video_jobs, "list_active_jobs", None)
        if callable(vj_list_fn):
            try:
                video, video_sub = _count_video_from_jobs(vj_list_fn())
            except Exception:
                pass

    # Image jobs
    jobs = getattr(server, "jobs", None)
    j_summary_fn = getattr(jobs, "get_active_tasks_summary", None)
    j_handled = False
    if callable(j_summary_fn):
        try:
            jraw = j_summary_fn()
            if isinstance(jraw, dict):
                counts = _extract_summary_counts(jraw)
                image = counts["image"]
                if image == 0 and counts["explicit_total"]:
                    image = counts["explicit_total"]
                elif image == 0 and counts["explicit_has_active"]:
                    image = 1
                j_handled = True
        except Exception:
            pass
    if not j_handled:
        j_list_fn = getattr(jobs, "list_active_jobs", None)
        if callable(j_list_fn):
            try:
                listed = j_list_fn()
                if isinstance(listed, (list, tuple)):
                    image = len(listed)
            except Exception:
                pass

    # Transcode / preview subprocesses
    preview_lock = getattr(server, "_preview_lock", None)
    preview_procs = getattr(server, "_preview_procs", None)
    if preview_procs is not None:
        try:
            if preview_lock is not None:
                with preview_lock:
                    snapshot = list(preview_procs)
            else:
                snapshot = list(preview_procs)
            transcode = _count_live_procs(snapshot)
        except Exception:
            pass
    try:
        reg_transcode = get_global_process_registry().active_count(kind="transcode")
        transcode = max(transcode, reg_transcode)
    except Exception:
        pass

    # Setup / installer runner
    setup_runner = getattr(server, "setup_runner", None)
    get_status_fn = getattr(setup_runner, "get_status", None)
    if callable(get_status_fn):
        try:
            st = get_status_fn()
            if isinstance(st, dict) and st.get("running"):
                setup = 1
        except Exception:
            pass

    # Storage active state compatibility fallback
    storage = getattr(server, "storage", None)
    st_summary_fn = getattr(storage, "get_active_tasks_summary", None)
    if callable(st_summary_fn):
        try:
            sraw = st_summary_fn()
            if isinstance(sraw, dict):
                scounts = _extract_summary_counts(sraw)
                video = max(video, scounts["video"])
                video_sub = max(video_sub, scounts["video_submitting"])
                image = max(image, scounts["image"])
                transcode = max(transcode, scounts["transcode"])
                setup = max(setup, scounts["setup"])
                if scounts["explicit_total"] is not None:
                    extra_total = max(extra_total, scounts["explicit_total"])
        except Exception:
            pass
    else:
        st_active_fn = getattr(storage, "list_active_tasks", None)
        if callable(st_active_fn):
            try:
                listed = st_active_fn()
                if isinstance(listed, (list, tuple)) and listed:
                    extra_total = max(extra_total, len(listed))
            except Exception:
                pass

    return _build_active_tasks_summary(
        video=video,
        video_submitting=video_sub,
        image=image,
        transcode=transcode,
        setup=setup,
        explicit_total=extra_total if extra_total > 0 else None,
    )


def _default_confirm_quit_dialog(
    summary: dict[str, Any],
    window: Any = None,
    *,
    on_dialog_state: Callable[[bool], None] | None = None,
) -> bool:
    """Show native quit confirmation dialog defaulting to 'No/Cancel' so Enter won't drop paid tasks."""
    message = str(summary.get("message") or "").strip()
    if not message:
        total = _parse_count(summary.get("total") or 1) or 1
        message = f"当前有 {total} 项生成/处理任务正在进行中，直接退出可能中断保存。确定仍要退出吗？"

    if os.name == "nt":
        try:
            import ctypes
            import ctypes.wintypes as wt

            user32 = ctypes.windll.user32
            user32.MessageBoxW.argtypes = [wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.UINT]
            user32.MessageBoxW.restype = ctypes.c_int
            # MB_YESNO (0x04) | MB_ICONWARNING (0x30) | MB_DEFBUTTON2 (0x100) | MB_SETFOREGROUND (0x10000) | MB_TOPMOST (0x40000)
            flags = 0x00000004 | 0x00000030 | 0x00000100 | 0x00010000 | 0x00040000

            def _show_modal(hwnd: int) -> int:
                if callable(on_dialog_state):
                    on_dialog_state(True)
                try:
                    return int(user32.MessageBoxW(hwnd or None, message, _CONFIRM_QUIT_DIALOG_TITLE, flags))
                finally:
                    if callable(on_dialog_state):
                        on_dialog_state(False)

            owner_hwnd = 0
            if window is not None and win_native_frame.get_winforms_instance(window) is not None:
                ran_on_ui, ui_res = win_native_frame.invoke_on_window_ui_thread(window, _show_modal)
                if ran_on_ui and ui_res is not None:
                    return int(ui_res) == 6  # IDYES
                owner_hwnd = win_native_frame.get_window_hwnd(window)
            result = _show_modal(owner_hwnd)
            return int(result) == 6  # IDYES
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("系统退出确认弹窗调用失败：%s", exc)

    dialog_fn = getattr(window, "create_confirmation_dialog", None)
    if callable(dialog_fn):
        try:
            return bool(dialog_fn(_CONFIRM_QUIT_DIALOG_TITLE, message))
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("桌面窗口退出确认弹窗调用失败：%s", exc)

    logging.getLogger("naiwa.desktop").warning("当前环境无可用原生确认弹窗，已阻止直接退出以保护进行中的任务：%s", message)
    return False


def _graceful_shutdown_server(
    server: Any,
    *,
    timeout: float = 3.0,
    persist_grace_sec: float = INFLIGHT_PERSIST_GRACE_SEC,
) -> None:
    """Allow in-flight video submit POSTs a brief persistence window, stop workers, then seal & kill subprocesses."""
    try:
        if server is not None:
            deadline = time.monotonic() + max(0.0, float(persist_grace_sec))
            while time.monotonic() < deadline:
                summary = _query_active_tasks_summary(server)
                if _parse_count(summary.get("videoSubmitting")) <= 0:
                    break
                time.sleep(0.05)

            shutdown_workers_fn = getattr(server, "shutdown_workers", None)
            if callable(shutdown_workers_fn):
                shutdown_workers_fn(timeout=max(0.2, float(timeout)))
    except Exception as exc:
        logging.getLogger("naiwa.desktop").warning("优雅停机等待过程中出现异常：%s", exc)
    finally:
        try:
            get_global_process_registry().seal_and_terminate_all(grace_sec=1.0)
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("封口并清理后台子进程失败：%s", exc)


def _sanitize_error_log_text(text: str) -> str:
    return scrub_home_dir(redact_text(str(text or "")))


def _write_desktop_error_log(
    log_root: Path,
    title: str,
    message: str,
    *,
    max_bytes: int = DESKTOP_ERROR_LOG_MAX_BYTES,
) -> Path | None:
    """Append a redacted, home-scrubbed line to `<log_root>/logs/desktop_error.log` with 1 MB rotation (W-12)."""
    try:
        logs_dir = Path(log_root).resolve() / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = logs_dir / "desktop_error.log"
        safe_title = _sanitize_error_log_text(title)
        safe_message = _sanitize_error_log_text(message)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        entry = f"[{stamp}] {safe_title}: {safe_message}\n"
        entry_bytes = len(entry.encode("utf-8"))
        limit = max(1, int(max_bytes))

        try:
            if log_path.is_file():
                cur_size = log_path.stat().st_size
                if cur_size > 0 and (cur_size >= limit or (cur_size + entry_bytes) > limit):
                    backup_path = logs_dir / "desktop_error.log.1"
                    replace_file_with_retry(log_path, backup_path, retries=5, base_delay=0.02)
        except OSError:
            pass

        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(entry)
        return log_path
    except OSError:
        return None


def _report_fatal_error(
    message: str,
    *,
    title: str = "Naiwa Studio 启动失败",
    state_dir: Path | None = None,
    data_dir: Path | None = None,
) -> None:
    """Emit startup errors to stderr, a redacted rotating log under `<state_dir>/logs/desktop_error.log`, and MessageBox."""
    redacted_msg = redact_text(str(message or ""))
    redacted_title = redact_text(str(title or "Naiwa Studio 启动失败"))
    try:
        if sys.stderr is not None:
            print(redacted_msg, file=sys.stderr, flush=True)
    except Exception:
        pass
    log_root = state_dir if state_dir is not None else data_dir
    if log_root is not None:
        _write_desktop_error_log(log_root, redacted_title, redacted_msg)
    try:
        logging.getLogger("naiwa.desktop").error("%s: %s", _sanitize_error_log_text(redacted_title), _sanitize_error_log_text(redacted_msg))
    except Exception:
        pass
    if os.name == "nt" and (is_frozen() or sys.stderr is None):
        try:
            import ctypes
            import ctypes.wintypes as wt

            user32 = ctypes.windll.user32
            user32.MessageBoxW.argtypes = [wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.UINT]
            user32.MessageBoxW.restype = ctypes.c_int
            user32.MessageBoxW(None, redacted_msg, redacted_title, 0x10)
        except Exception:
            pass


def _resolve_valid_initial_dir(initial_dir: Any) -> str:
    """Validate an optional initial directory hint for native file/folder dialogs (B-27)."""
    if not isinstance(initial_dir, str):
        return ""
    clean = strip_path_quotes(initial_dir)
    if not clean or "\x00" in clean:
        return ""
    try:
        p = Path(clean)
        if p.is_file():
            p = p.parent
        if p.is_dir():
            return str(p)
        if p.parent.is_dir():
            return str(p.parent)
    except OSError:
        return ""
    return ""


def _default_save_dialog_dir() -> str:
    home = safe_home_dir()
    if home is None:
        return ""
    for candidate in (home / "Downloads", home / "Desktop", home):
        try:
            if candidate.is_dir():
                return str(candidate)
        except OSError:
            continue
    return ""


def _validate_work_id(work_id: Any) -> str | None:
    if not isinstance(work_id, str):
        return None
    clean = work_id.strip()
    if not clean or len(clean) > 128:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        return None
    if "/" in clean or "\\" in clean or ".." in clean or "\x00" in clean:
        return None
    return clean


def _dedupe_dest_path(directory: Path, filename: str) -> Path:
    """Generate a non-clobbering destination path in `directory`, appending ` (1)`, ` (2)` if needed."""
    base = Path(filename)
    stem = base.stem or "naiwa_work"
    suffix = base.suffix
    candidate = directory / f"{stem}{suffix}"
    if not candidate.exists():
        return candidate
    for idx in range(1, 10_000):
        candidate = directory / f"{stem} ({idx}){suffix}"
        if not candidate.exists():
            return candidate
    return directory / f"{stem}_{uuid.uuid4().hex[:6]}{suffix}"


def _file_types_for_extension(ext: str) -> tuple[str, ...]:
    low = str(ext or "").strip().lstrip(".").lower()
    mapping = {
        "png": ("PNG 图片 (*.png)", "所有文件 (*.*)"),
        "jpg": ("JPEG 图片 (*.jpg;*.jpeg)", "所有文件 (*.*)"),
        "jpeg": ("JPEG 图片 (*.jpg;*.jpeg)", "所有文件 (*.*)"),
        "webp": ("WebP 图片 (*.webp)", "所有文件 (*.*)"),
        "gif": ("GIF 动图 (*.gif)", "所有文件 (*.*)"),
        "mp4": ("MP4 视频 (*.mp4)", "所有文件 (*.*)"),
        "webm": ("WebM 视频 (*.webm)", "所有文件 (*.*)"),
        "zip": ("ZIP 压缩包 (*.zip)", "所有文件 (*.*)"),
    }
    return mapping.get(low, ("所有文件 (*.*)",))


def _atomic_stream_copy_file(src: Path, dst: Path) -> None:
    """Stream-copy `src` to `dst` via sibling temp + fsync + Windows-lock retry replace (zero full-file buffering)."""
    src_resolved = Path(src).resolve()
    dst_path = Path(dst)
    dst_resolved = dst_path.resolve()
    if src_resolved == dst_resolved:
        return
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        prefix = f".{(dst_path.name[:24] if dst_path.name else 'export')}."
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(dst_path.parent),
            prefix=prefix,
            suffix=".tmp",
            delete=False,
        ) as wfh:
            tmp_path = Path(wfh.name)
            with src_resolved.open("rb") as rfh:
                shutil.copyfileobj(rfh, wfh, length=1024 * 1024)
            wfh.flush()
            os.fsync(wfh.fileno())
        replace_file_with_retry(tmp_path, dst_path, retries=8)
        tmp_path = None
    finally:
        if tmp_path is not None:
            unlink_file_with_retry(tmp_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)


def _build_restart_command(launch_argv: list[str] | tuple[str, ...] | None = None) -> list[str]:
    """Build command line for spawning a fresh desktop instance, preserving non-conflicting flags."""
    if is_frozen():
        cmd = [sys.executable]
    else:
        cmd = [sys.executable, str(Path(__file__).resolve())]

    raw_args = list(launch_argv) if launch_argv is not None else []
    i = 0
    n = len(raw_args)
    while i < n:
        tok = str(raw_args[i])
        if tok == "--debug":
            cmd.append("--debug")
            i += 1
            continue
        if tok == "--port" and i + 1 < n:
            cmd.extend(["--port", str(raw_args[i + 1])])
            i += 2
            continue
        if tok.startswith("--port="):
            cmd.append(tok)
            i += 1
            continue
        # Drop `--data-dir` so newly written `storage.json` pointer takes effect cleanly on restart.
        if tok == "--data-dir":
            i += 2
            continue
        if tok.startswith("--data-dir="):
            i += 1
            continue
        i += 1
    return cmd


def _spawn_detached_process(cmd: list[str], *, cwd: Path | None = None) -> Any:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if os.name == "nt":
        detached = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
        new_group = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
        kwargs["creationflags"] = detached | new_group
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)


class DesktopWindowAPI:
    """JS-to-Python bridge exposed as `window.pywebview.api` for native Aero Snap, window & storage controls."""

    def __init__(
        self,
        data_dir: Path,
        server: Any = None,
        *,
        state_dir: Path | None = None,
        instance_lock: Any = None,
        launch_argv: list[str] | tuple[str, ...] | None = None,
        confirm_quit_cb: Callable[[dict[str, Any]], bool] | None = None,
        persist_grace_sec: float = INFLIGHT_PERSIST_GRACE_SEC,
        shutdown_server_cb: Callable[[], None] | None = None,
        spawn_process_cb: Callable[[list[str]], Any] | None = None,
    ) -> None:
        self._window: Any = None
        self._server: Any = server
        self._fallback_works_dir = Path(data_dir).resolve()
        self._fallback_state_dir = Path(state_dir).resolve() if state_dir is not None else None
        self._instance_lock: Any = instance_lock
        self._launch_argv: list[str] = list(launch_argv) if launch_argv is not None else []
        self._maximized = False
        self._confirm_quit_cb = confirm_quit_cb
        self._persist_grace_sec = max(0.0, float(persist_grace_sec))
        self._shutdown_server_cb = shutdown_server_cb
        self._spawn_process_cb = spawn_process_cb
        self._close_lock = threading.Lock()
        self._close_confirmed = False
        self._close_in_flight = False
        self._close_done_event = threading.Event()
        self._close_flight_result: list[bool] = [False]
        self._form_closing_depth = 0
        self._form_closing_confirmed = False
        self._ui_confirm_dialog_depth = 0
        self._ui_confirm_dialog_threads: dict[int, int] = {}
        self._destroy_dispatched = False
        self._shutdown_done = False
        self._restart_dispatched = False

    def _current_works_dir(self) -> Path:
        storage = getattr(self._server, "storage", None)
        dyn = getattr(storage, "data_dir", None)
        if isinstance(dyn, (str, Path)) and str(dyn).strip():
            try:
                return Path(dyn).resolve()
            except OSError:
                pass
        return self._fallback_works_dir

    def _current_state_dir(self) -> Path:
        storage = getattr(self._server, "storage", None)
        dyn = getattr(storage, "state_dir", None)
        if isinstance(dyn, (str, Path)) and str(dyn).strip():
            try:
                return Path(dyn).resolve()
            except OSError:
                pass
        if self._fallback_state_dir is not None:
            return self._fallback_state_dir
        return self._current_works_dir()

    def _set_ui_confirm_dialog_state(self, active: bool) -> None:
        tid = threading.get_ident()
        with self._close_lock:
            if active:
                self._ui_confirm_dialog_depth += 1
                self._ui_confirm_dialog_threads[tid] = self._ui_confirm_dialog_threads.get(tid, 0) + 1
            else:
                self._ui_confirm_dialog_depth = max(0, self._ui_confirm_dialog_depth - 1)
                cnt = self._ui_confirm_dialog_threads.get(tid, 0) - 1
                if cnt > 0:
                    self._ui_confirm_dialog_threads[tid] = cnt
                else:
                    self._ui_confirm_dialog_threads.pop(tid, None)

    def attach(self, window: Any) -> None:
        self._window = window

    def attach_server(self, server: Any) -> None:
        self._server = server

    def get_active_tasks(self) -> dict[str, Any]:
        """Expose current active task counts & warning summary for frontend/tests."""
        return _query_active_tasks_summary(self._server)

    def _confirm_quit_if_needed(self) -> bool:
        summary = self.get_active_tasks()
        if not summary.get("hasActive"):
            return True
        callback = self._confirm_quit_cb if self._confirm_quit_cb is not None else _confirm_quit_cb
        if callable(callback):
            try:
                return bool(callback(summary))
            except Exception as exc:
                logging.getLogger("naiwa.desktop").warning("退出确认回调执行异常，已阻止退出：%s", exc)
                return False
        return _default_confirm_quit_dialog(
            summary,
            window=self._window,
            on_dialog_state=self._set_ui_confirm_dialog_state,
        )

    def _run_graceful_shutdown_once(self, *, timeout: float = 3.0) -> None:
        if self._server is None:
            return
        with self._close_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        _graceful_shutdown_server(
            self._server,
            timeout=timeout,
            persist_grace_sec=self._persist_grace_sec,
        )

    def _authorize_close(self, *, from_form_event: bool = False) -> bool:
        with self._close_lock:
            if self._close_confirmed:
                if from_form_event:
                    self._form_closing_confirmed = True
                return True
            if self._close_in_flight:
                if (
                    self._ui_confirm_dialog_depth > 0
                    and threading.get_ident() in self._ui_confirm_dialog_threads
                ):
                    return False
                wait_ev = self._close_done_event
                wait_res = self._close_flight_result
                is_owner = False
            else:
                self._close_in_flight = True
                wait_ev = threading.Event()
                wait_res = [False]
                self._close_done_event = wait_ev
                self._close_flight_result = wait_res
                is_owner = True
        if not is_owner:
            wait_ev.wait()
            allowed = bool(wait_res[0])
            if allowed and from_form_event:
                with self._close_lock:
                    self._form_closing_confirmed = True
            return allowed
        allowed = False
        try:
            allowed = self._confirm_quit_if_needed()
            if allowed:
                with self._close_lock:
                    self._close_confirmed = True
                    if from_form_event:
                        self._form_closing_confirmed = True
                self._run_graceful_shutdown_once()
            wait_res[0] = allowed
            return allowed
        finally:
            with self._close_lock:
                self._close_in_flight = False
                wait_ev.set()

    def _destroy_window_once(self) -> None:
        if self._window is None:
            return
        has_native_form = win_native_frame.get_winforms_instance(self._window) is not None
        with self._close_lock:
            if self._destroy_dispatched:
                return
            if has_native_form and (self._form_closing_depth > 0 or self._form_closing_confirmed):
                self._destroy_dispatched = True
                return
            self._destroy_dispatched = True
        if has_native_form and win_native_frame.is_window_disposing(self._window):
            return
        try:
            self._window.destroy()
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("关闭桌面窗口时出现异常：%s", exc)

    def handle_closing(self) -> bool:
        """pywebview `window.events.closing` hook; returning literal False cancels window close."""
        tid = threading.get_ident()
        with self._close_lock:
            if (
                self._close_in_flight
                and self._ui_confirm_dialog_depth > 0
                and tid in self._ui_confirm_dialog_threads
            ):
                return False
            self._form_closing_depth += 1
        try:
            return True if self._authorize_close(from_form_event=True) else False
        finally:
            with self._close_lock:
                self._form_closing_depth = max(0, self._form_closing_depth - 1)

    def _query_native_maximized(self) -> bool:
        """Query live Win32 IsZoomed / WinForms state so Aero Snap & Win+Arrow stays 100% in sync."""
        if self._window is None:
            return self._maximized
        zoomed = win_native_frame.query_native_maximized(self._window)
        if zoomed is not None:
            return zoomed
        return self._maximized

    def is_desktop(self) -> bool:
        return True

    def get_window_state(self) -> dict[str, Any]:
        self._maximized = self._query_native_maximized()
        return {
            "desktop": True,
            "nativeSnap": os.name == "nt",
            "dpiAwareness": win_native_frame.query_process_dpi_awareness(),
            "maximized": self._maximized,
            "dataDir": str(self._current_works_dir()),
            "stateDir": str(self._current_state_dir()),
            "canSaveAs": True,
            "canRevealWork": True,
            "canRestart": True,
        }

    def start_drag(self) -> bool:
        """Hand drag straight to Windows native HTCAPTION loop (enables full Aero Snap & Snap Layouts)."""
        if self._window is None:
            return False
        return win_native_frame.begin_native_drag(self._window)

    def start_resize(self, edge: Any = "") -> bool:
        """Hand top-edge / top-corner resize straight to Windows native resize loop."""
        if self._window is None or not isinstance(edge, str):
            return False
        return win_native_frame.begin_native_resize(self._window, edge)

    def minimize(self) -> bool:
        if self._window is None:
            return False
        try:
            self._window.minimize()
            return True
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("最小化桌面窗口失败：%s", exc)
            return False

    def toggle_maximize(self) -> dict[str, bool]:
        if self._window is None:
            return {"maximized": False}
        currently_max = self._query_native_maximized()
        try:
            if currently_max:
                self._window.restore()
                self._maximized = False
            else:
                self._window.maximize()
                self._maximized = True
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("切换桌面窗口最大化状态失败：%s", exc)
        return {"maximized": self._maximized}

    def close(self) -> bool:
        if self._window is None:
            return False
        if not self._authorize_close(from_form_event=False):
            return False
        self._destroy_window_once()
        return True

    def _resolve_managed_folder_path(self, target: str) -> tuple[Path | None, str]:
        if target == "works":
            return self._current_works_dir(), ""
        if target == "logs":
            return (self._current_state_dir() / "logs").resolve(), ""
        if target == "export":
            ptr = read_storage_pointer(self._current_state_dir())
            raw_export = strip_path_quotes(ptr.get("export_dir", ""))
            if not raw_export:
                return None, "尚未设置默认导出目录。"
            try:
                return Path(raw_export).resolve(), ""
            except OSError:
                return None, "默认导出目录路径无效。"
        if target == "models":
            storage = getattr(self._server, "storage", None)
            get_settings_fn = getattr(storage, "get_internal_settings", None)
            if callable(get_settings_fn):
                try:
                    settings = get_settings_fn() or {}
                    raw_models = strip_path_quotes(settings.get("local_sdcpp_models_dir", ""))
                    if raw_models:
                        return Path(raw_models).resolve(), ""
                except Exception:
                    pass
            env_models = strip_path_quotes(os.environ.get("NAIWA_SDCPP_MODELS_DIR", ""))
            if env_models:
                try:
                    return Path(env_models).resolve(), ""
                except OSError:
                    pass
            return None, "尚未配置本地模型目录。"
        return None, f"不支持的目录类型：{target}"

    def open_managed_folder(self, target: Any = "works") -> dict[str, Any]:
        """Open a strict allowlisted managed folder (`works`|`models`|`logs`|`export`) without creating missing dirs."""
        if not isinstance(target, str):
            return {"ok": False, "error": "不支持的目录类型。", "path": ""}
        clean_target = target.strip().lower()
        if clean_target not in _MANAGED_FOLDER_TARGETS:
            return {"ok": False, "error": f"不支持的目录类型：{clean_target or '(空)'}", "path": ""}

        # Delegate to server.open_managed_folder(target) when available (Wave 2 contract)
        server_open_fn = getattr(self._server, "open_managed_folder", None)
        if callable(server_open_fn):
            try:
                res = server_open_fn(clean_target)
                if isinstance(res, dict):
                    return {
                        "ok": bool(res.get("ok")),
                        "error": str(res.get("error") or ""),
                        "path": str(res.get("path") or ""),
                    }
                if isinstance(res, tuple) and len(res) >= 2:
                    ok = bool(res[0])
                    detail = str(res[1] or "")
                    if ok:
                        resolved_path = detail
                        if not resolved_path:
                            fallback_p, _ = self._resolve_managed_folder_path(clean_target)
                            resolved_path = str(fallback_p) if fallback_p is not None else ""
                        return {"ok": True, "error": "", "path": resolved_path}
                    fallback_p, _ = self._resolve_managed_folder_path(clean_target)
                    return {
                        "ok": False,
                        "error": detail or "无法打开目标文件夹。",
                        "path": str(res[2]) if len(res) >= 3 and res[2] else (str(fallback_p) if fallback_p is not None else ""),
                    }
            except Exception as exc:
                logging.getLogger("naiwa.desktop").warning("服务端打开目录失败：%s", exc)
                return {"ok": False, "error": f"无法打开目标文件夹：{exc}", "path": ""}

        folder_path, resolve_err = self._resolve_managed_folder_path(clean_target)
        if folder_path is None:
            return {"ok": False, "error": resolve_err or "目标目录未配置。", "path": ""}

        # Security & W-15 hardening: NEVER silently mkdir a missing/unmounted directory, reject leaf symlink/junction
        try:
            if _is_leaf_symlink_or_junction(folder_path):
                return {
                    "ok": False,
                    "error": f"出于安全限制，拒绝打开符号链接或目录联接：{folder_path}",
                    "path": str(folder_path),
                }
            if not folder_path.is_dir():
                return {
                    "ok": False,
                    "error": f"目录不存在或所在磁盘未连接：{folder_path}",
                    "path": str(folder_path),
                }
            if os.name == "nt":
                os.startfile(str(folder_path), "explore")  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder_path)])
            else:
                subprocess.Popen(["xdg-open", str(folder_path)])
            return {"ok": True, "error": "", "path": str(folder_path)}
        except OSError as exc:
            return {"ok": False, "error": f"无法打开目标文件夹：{exc}", "path": str(folder_path)}

    def open_data_folder(self, target: Any = "works") -> bool:
        """Open a managed directory in the OS file explorer, returning bool for backward compatibility."""
        return bool(self.open_managed_folder(target).get("ok"))

    def open_release_page(self, url: Any = "") -> bool:
        """Open an official Naiwa Studio GitHub Release page in the system browser."""
        if not isinstance(url, str):
            return False
        clean = url.strip()
        if not clean or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean):
            return False
        if "\\" in clean:
            return False
        decoded_full = urllib.parse.unquote(clean)
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded_full):
            return False
        parsed = urllib.parse.urlsplit(clean)
        if parsed.scheme != "https" or parsed.netloc != "github.com":
            return False
        decoded_path = urllib.parse.unquote(parsed.path)
        if (
            "\\" in decoded_path
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded_path)
            or any(seg in (".", "..") for seg in decoded_path.split("/"))
        ):
            return False
        if decoded_path != "/Fu-Jumping/naiwa-studio/releases" and not decoded_path.startswith(
            "/Fu-Jumping/naiwa-studio/releases/"
        ):
            return False
        try:
            return bool(webbrowser.open(clean, new=2))
        except Exception:
            return False

    def pick_qil_file(self, initial_dir: Any = "") -> str:
        """Open a native OS file picker so users can select qil.exe without typing Windows paths."""
        return self._pick_single_file(
            file_types=("本地千问程序 (*.exe)", "所有文件 (*.*)") if os.name == "nt" else ("所有文件 (*.*)",),
            initial_dir=initial_dir,
        )

    def pick_sdcpp_file(self, initial_dir: Any = "") -> str:
        """Open a native OS file picker so users can select sd-cli.exe without typing Windows paths."""
        return self._pick_single_file(
            file_types=("低显存生图程序 (*.exe)", "所有文件 (*.*)") if os.name == "nt" else ("所有文件 (*.*)",),
            initial_dir=initial_dir,
        )

    def pick_ffmpeg_file(self, initial_dir: Any = "") -> str:
        """Open a native OS file picker so users can select ffmpeg.exe without typing Windows paths."""
        return self._pick_single_file(
            file_types=("FFmpeg 动图工具 (*.exe)", "所有文件 (*.*)") if os.name == "nt" else ("所有文件 (*.*)",),
            initial_dir=initial_dir,
        )

    def _pick_single_file(self, file_types: tuple[str, ...], initial_dir: Any = "") -> str:
        if self._window is None:
            return ""
        try:
            import webview

            dialog_type = getattr(getattr(webview, "FileDialog", None), "OPEN", None)
            if dialog_type is None:
                dialog_type = getattr(webview, "OPEN_DIALOG", 10)
            valid_dir = _resolve_valid_initial_dir(initial_dir)
            kwargs: dict[str, Any] = {"allow_multiple": False, "file_types": file_types}
            if valid_dir:
                kwargs["directory"] = valid_dir
            selected = self._window.create_file_dialog(dialog_type, **kwargs)
            if isinstance(selected, (list, tuple)) and selected:
                return str(selected[0])
            if isinstance(selected, str):
                return selected
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("打开文件选择框失败：%s", exc)
        return ""

    def pick_folder(self, initial_dir: Any = "") -> str:
        """Open a native OS folder picker for selecting a works or model weights directory."""
        if self._window is None:
            return ""
        try:
            import webview

            dialog_type = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
            if dialog_type is None:
                dialog_type = getattr(webview, "FOLDER_DIALOG", 20)
            valid_dir = _resolve_valid_initial_dir(initial_dir)
            kwargs: dict[str, Any] = {"allow_multiple": False}
            if valid_dir:
                kwargs["directory"] = valid_dir
            selected = self._window.create_file_dialog(dialog_type, **kwargs)
            if isinstance(selected, (list, tuple)) and selected:
                return str(selected[0])
            if isinstance(selected, str):
                return selected
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("打开文件夹选择框失败：%s", exc)
        return ""

    def _pick_save_path(
        self,
        save_filename: str,
        *,
        initial_dir: str = "",
        file_types: tuple[str, ...] = ("所有文件 (*.*)",),
    ) -> tuple[bool, str, str]:
        """Show native Save-As dialog. Returns `(ok, chosen_path, error)` where `(False, "", "")` means cancelled."""
        if self._window is None:
            return False, "", "桌面窗口未就绪，无法打开另存为对话框。"
        try:
            import webview

            dialog_type = getattr(getattr(webview, "FileDialog", None), "SAVE", None)
            if dialog_type is None:
                dialog_type = getattr(webview, "SAVE_DIALOG", 30)
            valid_dir = _resolve_valid_initial_dir(initial_dir) or _default_save_dialog_dir()
            kwargs: dict[str, Any] = {
                "save_filename": save_filename,
                "file_types": file_types,
            }
            if valid_dir:
                kwargs["directory"] = valid_dir
            selected = self._window.create_file_dialog(dialog_type, **kwargs)
            chosen = ""
            if isinstance(selected, (list, tuple)) and selected:
                chosen = str(selected[0] or "").strip()
            elif isinstance(selected, str):
                chosen = selected.strip()
            if not chosen:
                return False, "", ""
            return True, chosen, ""
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("打开另存为对话框失败：%s", exc)
            return False, "", f"无法打开另存为对话框：{exc}"

    def _read_export_prefs(self) -> tuple[Path | None, bool]:
        """Read `(valid_export_dir_or_None, ask_save_as)` from `<state_dir>/storage.json`."""
        ptr = read_storage_pointer(self._current_state_dir())
        ask_save_as = bool(ptr.get("ask_save_as", False))
        raw_export = strip_path_quotes(ptr.get("export_dir", ""))
        if not raw_export:
            return None, ask_save_as
        try:
            p = Path(raw_export).resolve()
            if p.is_dir() and not _is_leaf_symlink_or_junction(p):
                return p, ask_save_as
        except OSError:
            pass
        return None, ask_save_as

    def restart_app(self) -> dict[str, Any]:
        """Release instance lock, shut down server cleanly, spawn fresh detached instance, and close window (P1)."""
        with self._close_lock:
            if self._restart_dispatched:
                return {"ok": True, "restarting": True, "cancelled": False, "error": ""}
            self._restart_dispatched = True

        if not self._authorize_close(from_form_event=False):
            with self._close_lock:
                self._restart_dispatched = False
            return {"ok": False, "restarting": False, "cancelled": True, "error": "已取消重启。"}

        # Shut down server & release single-instance lock BEFORE spawning the replacement process
        try:
            if callable(self._shutdown_server_cb):
                self._shutdown_server_cb()
            else:
                self._run_graceful_shutdown_once(timeout=3.0)
                close_fn = getattr(self._server, "server_close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("重启前停止服务出现异常：%s", exc)

        try:
            _cleanup_instance_meta(self._current_works_dir(), state_root=self._current_state_dir(), pid=os.getpid())
        except Exception:
            pass

        if self._instance_lock is not None:
            release_fn = getattr(self._instance_lock, "release", None)
            if callable(release_fn):
                try:
                    release_fn()
                except Exception as exc:
                    logging.getLogger("naiwa.desktop").warning("重启前释放单实例锁失败：%s", exc)

        cmd = _build_restart_command(self._launch_argv)
        try:
            if callable(self._spawn_process_cb):
                self._spawn_process_cb(cmd)
            else:
                _spawn_detached_process(cmd, cwd=get_app_dir())
        except Exception as exc:
            logging.getLogger("naiwa.desktop").error("重启拉起新进程失败：%s", exc)
            with self._close_lock:
                self._restart_dispatched = False
            return {"ok": False, "restarting": False, "cancelled": False, "error": f"启动新实例失败：{exc}"}

        self._destroy_window_once()
        return {"ok": True, "restarting": True, "cancelled": False, "error": "", "command": cmd}

    def reveal_work(self, work_id: Any = "", prefer_orig: Any = False) -> dict[str, Any]:
        """Reveal a work file in OS file explorer by strict `work_id` (NEVER accepts raw paths from JS) (P2)."""
        clean_id = _validate_work_id(work_id)
        if clean_id is None:
            return {"ok": False, "path": "", "error": "无效的作品 ID。"}

        storage = getattr(self._server, "storage", None)
        resolver = getattr(storage, "resolve_work_file_for_export", None)
        if not callable(resolver):
            return {"ok": False, "path": "", "error": "当前版本暂不支持定位作品文件。"}

        try:
            info = resolver(clean_id, prefer_orig=bool(prefer_orig))
        except (ValueError, KeyError, FileNotFoundError) as exc:
            return {"ok": False, "path": "", "error": str(exc) or "找不到对应的作品文件。"}
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("解析作品文件路径失败：%s", exc)
            return {"ok": False, "path": "", "error": "定位作品文件失败。"}

        raw_path = info.get("path") if isinstance(info, dict) else None
        if not isinstance(raw_path, (str, Path)) or not str(raw_path).strip():
            return {"ok": False, "path": "", "error": "找不到对应的作品文件。"}

        target = Path(raw_path)
        try:
            if _is_leaf_symlink_or_junction(target):
                return {"ok": False, "path": "", "error": "出于安全限制，拒绝定位符号链接文件。"}
            st = os.lstat(str(target))
            if not stat.S_ISREG(st.st_mode):
                return {"ok": False, "path": "", "error": "作品文件不存在或不是常规文件。"}
            resolved = target.resolve()
        except OSError:
            return {"ok": False, "path": "", "error": "作品文件不存在或已被移动。"}

        works_root = self._current_works_dir()
        state_root = self._current_state_dir()
        if not (resolved.is_relative_to(works_root) or resolved.is_relative_to(state_root)):
            return {"ok": False, "path": "", "error": "作品文件路径超出受管目录范围，已拒绝访问。"}

        resolved_str = str(resolved)
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in resolved_str):
            return {"ok": False, "path": "", "error": "作品文件路径包含非法控制字符。"}

        try:
            if os.name == "nt":
                subprocess.Popen(["explorer.exe", f"/select,{resolved_str}"])
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", resolved_str])
            else:
                subprocess.Popen(["xdg-open", str(resolved.parent)])
            return {"ok": True, "path": resolved_str, "error": ""}
        except OSError as exc:
            return {"ok": False, "path": resolved_str, "error": f"打开资源管理器失败：{exc}"}

    def save_work_as(self, work_id: Any = "", prefer_orig: Any = False) -> dict[str, Any]:
        """Save a single work directly in Python via native Save-As dialog or configured `export_dir` (P2)."""
        clean_id = _validate_work_id(work_id)
        if clean_id is None:
            return {"ok": False, "savedPath": "", "cancelled": False, "error": "无效的作品 ID。"}

        storage = getattr(self._server, "storage", None)
        resolver = getattr(storage, "resolve_work_file_for_export", None)
        if not callable(resolver):
            return {"ok": False, "savedPath": "", "cancelled": False, "error": "当前版本暂不支持原生另存为。"}

        try:
            info = resolver(clean_id, prefer_orig=bool(prefer_orig))
        except (ValueError, KeyError, FileNotFoundError) as exc:
            return {"ok": False, "savedPath": "", "cancelled": False, "error": str(exc) or "找不到对应的作品文件。"}
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("解析导出作品失败：%s", exc)
            return {"ok": False, "savedPath": "", "cancelled": False, "error": "无法读取要保存的作品文件。"}

        raw_path = info.get("path") if isinstance(info, dict) else None
        if not isinstance(raw_path, (str, Path)) or not str(raw_path).strip():
            return {"ok": False, "savedPath": "", "cancelled": False, "error": "找不到对应的作品文件。"}

        src_path = Path(raw_path)
        try:
            if _is_leaf_symlink_or_junction(src_path):
                return {"ok": False, "savedPath": "", "cancelled": False, "error": "出于安全限制，拒绝导出符号链接文件。"}
            st = os.lstat(str(src_path))
            if not stat.S_ISREG(st.st_mode):
                return {"ok": False, "savedPath": "", "cancelled": False, "error": "源作品文件不存在或不可读取。"}
            src_resolved = src_path.resolve()
        except OSError:
            return {"ok": False, "savedPath": "", "cancelled": False, "error": "源作品文件不存在或已被移除。"}

        works_root = self._current_works_dir()
        state_root = self._current_state_dir()
        if not (src_resolved.is_relative_to(works_root) or src_resolved.is_relative_to(state_root)):
            return {"ok": False, "savedPath": "", "cancelled": False, "error": "作品文件路径超出受管目录范围，已拒绝导出。"}

        raw_suggested = str(info.get("filename") or "").strip() if isinstance(info, dict) else ""
        if raw_suggested:
            sug_p = Path(raw_suggested)
            sug_stem = sanitize_filename_stem(sug_p.stem, max_len=64) or sanitize_filename_stem(src_resolved.stem, max_len=64) or "naiwa_work"
            sug_ext = sug_p.suffix or src_resolved.suffix
            suggested_name = f"{sug_stem}{sug_ext}"
        else:
            suggested_name = src_resolved.name

        export_dir, ask_save_as = self._read_export_prefs()
        if ask_save_as or export_dir is None:
            ok_pick, chosen, pick_err = self._pick_save_path(
                suggested_name,
                initial_dir=str(export_dir) if export_dir is not None else "",
                file_types=_file_types_for_extension(src_resolved.suffix),
            )
            if not ok_pick:
                if not pick_err:
                    return {"ok": False, "savedPath": "", "cancelled": True, "error": ""}
                return {"ok": False, "savedPath": "", "cancelled": False, "error": pick_err}
            dest_path = Path(chosen)
            if not dest_path.suffix and src_resolved.suffix:
                dest_path = dest_path.with_suffix(src_resolved.suffix)
        else:
            dest_path = _dedupe_dest_path(export_dir, suggested_name)

        try:
            if dest_path.exists():
                if dest_path.is_dir():
                    return {"ok": False, "savedPath": "", "cancelled": False, "error": "目标路径是一个文件夹，无法覆盖保存。"}
                if _is_leaf_symlink_or_junction(dest_path):
                    return {"ok": False, "savedPath": "", "cancelled": False, "error": "出于安全限制，拒绝覆盖符号链接目标。"}
            _atomic_stream_copy_file(src_resolved, dest_path)
            return {"ok": True, "savedPath": str(dest_path.resolve()), "cancelled": False, "error": ""}
        except OSError as exc:
            return {"ok": False, "savedPath": "", "cancelled": False, "error": _describe_save_os_error(exc)}

    def export_zip_as(self, work_ids: Any = None, default_name: Any = "") -> dict[str, Any]:
        """Stream a multi-work ZIP directly to disk in Python via Save-As or `export_dir` (eliminates JS Blob OOM, W-11)."""
        if not isinstance(work_ids, (list, tuple)):
            return {"ok": False, "savedPath": "", "cancelled": False, "error": "作品列表参数格式无效。"}
        if len(work_ids) < 1 or len(work_ids) > _MAX_EXPORT_ZIP_WORK_IDS:
            return {
                "ok": False,
                "savedPath": "",
                "cancelled": False,
                "error": f"单次打包导出仅支持 1 到 {_MAX_EXPORT_ZIP_WORK_IDS} 条作品。",
            }

        clean_ids: list[str] = []
        seen: set[str] = set()
        for raw_id in work_ids:
            cid = _validate_work_id(raw_id)
            if cid is None:
                return {"ok": False, "savedPath": "", "cancelled": False, "error": "作品列表中包含无效的作品 ID。"}
            if cid not in seen:
                seen.add(cid)
                clean_ids.append(cid)

        storage = getattr(self._server, "storage", None)
        stream_zip_fn = getattr(storage, "stream_works_zip_to_path", None)
        if not callable(stream_zip_fn):
            return {"ok": False, "savedPath": "", "cancelled": False, "error": "当前版本暂不支持原生流式打包导出。"}

        ts_default = f"naiwa-pack-{time.strftime('%Y%m%d-%H%M%S')}.zip"
        suggested_name = ts_default
        if isinstance(default_name, str) and default_name.strip():
            raw_base = Path(default_name.strip()).name
            if raw_base.lower().endswith(".zip"):
                raw_base = raw_base[:-4]
            safe_stem = sanitize_filename_stem(raw_base, max_len=60)
            if safe_stem:
                suggested_name = f"{safe_stem}.zip"

        export_dir, ask_save_as = self._read_export_prefs()
        if ask_save_as or export_dir is None:
            ok_pick, chosen, pick_err = self._pick_save_path(
                suggested_name,
                initial_dir=str(export_dir) if export_dir is not None else "",
                file_types=_file_types_for_extension("zip"),
            )
            if not ok_pick:
                if not pick_err:
                    return {"ok": False, "savedPath": "", "cancelled": True, "error": ""}
                return {"ok": False, "savedPath": "", "cancelled": False, "error": pick_err}
            dest_path = Path(chosen)
            if not dest_path.suffix:
                dest_path = dest_path.with_suffix(".zip")
        else:
            dest_path = _dedupe_dest_path(export_dir, suggested_name)

        try:
            if dest_path.exists():
                if dest_path.is_dir():
                    return {"ok": False, "savedPath": "", "cancelled": False, "error": "目标路径是一个文件夹，无法覆盖保存。"}
                if _is_leaf_symlink_or_junction(dest_path):
                    return {"ok": False, "savedPath": "", "cancelled": False, "error": "出于安全限制，拒绝覆盖符号链接目标。"}
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            zip_meta = stream_zip_fn(clean_ids, dest_path)
            out: dict[str, Any] = {
                "ok": True,
                "savedPath": str(dest_path.resolve()),
                "cancelled": False,
                "error": "",
            }
            if isinstance(zip_meta, dict):
                for key in (
                    "writtenCount",
                    "skippedCount",
                    "bytesSize",
                    "count",
                    "fileCount",
                    "totalBytes",
                    "bytes",
                    "skipped",
                ):
                    if key in zip_meta:
                        out[key] = zip_meta[key]
                if "writtenCount" not in out:
                    for alias in ("count", "fileCount"):
                        if alias in zip_meta:
                            out["writtenCount"] = int(zip_meta[alias])
                            break
                if "skippedCount" not in out and "skipped" in zip_meta:
                    out["skippedCount"] = int(zip_meta["skipped"])
                if "bytesSize" not in out:
                    for alias in ("totalBytes", "bytes"):
                        if alias in zip_meta:
                            out["bytesSize"] = int(zip_meta[alias])
                            break
            return out
        except ValueError as exc:
            return {"ok": False, "savedPath": "", "cancelled": False, "error": str(exc) or "导出参数无效。"}
        except OSError as exc:
            return {"ok": False, "savedPath": "", "cancelled": False, "error": _describe_save_os_error(exc)}
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("原生打包导出失败：%s", exc)
            return {"ok": False, "savedPath": "", "cancelled": False, "error": f"打包导出失败：{exc}"}


_JS_BRIDGE_ALLOWED_METHODS: frozenset[str] = frozenset(
    {
        "is_desktop",
        "get_window_state",
        "get_active_tasks",
        "start_drag",
        "start_resize",
        "minimize",
        "toggle_maximize",
        "close",
        "open_data_folder",
        "open_managed_folder",
        "open_release_page",
        "pick_qil_file",
        "pick_sdcpp_file",
        "pick_ffmpeg_file",
        "pick_folder",
        "restart_app",
        "reveal_work",
        "save_work_as",
        "export_zip_as",
    }
)


class _LockedEmptyGlobals(dict):
    """Empty dict subclass whose attributes are inaccessible via getattr traversal."""

    def __getattribute__(self, name: str) -> Any:
        raise AttributeError(name)


def _isolate_bridge_method(fn: Callable[..., Any]) -> types.FunctionType:
    """Rebind a bridge method against an empty, attribute-locked globals & builtins namespace."""
    locked_globals = _LockedEmptyGlobals()
    dict.__setitem__(locked_globals, "__builtins__", _LockedEmptyGlobals())
    return types.FunctionType(
        fn.__code__,
        locked_globals,
        fn.__name__,
        fn.__defaults__,
        fn.__closure__,
    )


def _create_js_bridge(api: DesktopWindowAPI) -> Any:
    """Return a minimal closure-backed facade exposing ONLY allowlisted methods to `window.pywebview.api`.

    Prevents WebView JS from calling internal lifecycle hooks (`attach`, `attach_server`, `handle_closing`),
    traversing private attributes (`_server`, `_window`, `_fallback_works_dir`), or reaching `desktop.__dict__` /
    `builtins.__dict__` via pywebview's dotted `getattr` resolution (`js_bridge_call`).
    """

    def is_desktop(self: Any) -> bool:
        return api.is_desktop()

    def get_window_state(self: Any) -> dict[str, Any]:
        return api.get_window_state()

    def get_active_tasks(self: Any) -> dict[str, Any]:
        return api.get_active_tasks()

    def start_drag(self: Any) -> bool:
        return api.start_drag()

    def start_resize(self: Any, edge: Any = "") -> bool:
        return api.start_resize(edge)

    def minimize(self: Any) -> bool:
        return api.minimize()

    def toggle_maximize(self: Any) -> dict[str, bool]:
        return api.toggle_maximize()

    def close(self: Any) -> bool:
        return api.close()

    def open_data_folder(self: Any, target: Any = "works") -> bool:
        return api.open_data_folder(target)

    def open_managed_folder(self: Any, target: Any = "works") -> dict[str, Any]:
        return api.open_managed_folder(target)

    def open_release_page(self: Any, url: Any = "") -> bool:
        return api.open_release_page(url)

    def pick_qil_file(self: Any, initial_dir: Any = "") -> str:
        return api.pick_qil_file(initial_dir)

    def pick_sdcpp_file(self: Any, initial_dir: Any = "") -> str:
        return api.pick_sdcpp_file(initial_dir)

    def pick_ffmpeg_file(self: Any, initial_dir: Any = "") -> str:
        return api.pick_ffmpeg_file(initial_dir)

    def pick_folder(self: Any, initial_dir: Any = "") -> str:
        return api.pick_folder(initial_dir)

    def restart_app(self: Any) -> dict[str, Any]:
        return api.restart_app()

    def reveal_work(self: Any, work_id: Any = "", prefer_orig: Any = False) -> dict[str, Any]:
        return api.reveal_work(work_id, prefer_orig)

    def save_work_as(self: Any, work_id: Any = "", prefer_orig: Any = False) -> dict[str, Any]:
        return api.save_work_as(work_id, prefer_orig)

    def export_zip_as(self: Any, work_ids: Any = None, default_name: Any = "") -> dict[str, Any]:
        return api.export_zip_as(work_ids, default_name)

    def _bridge_dir(self: Any) -> list[str]:
        return sorted(_JS_BRIDGE_ALLOWED_METHODS)

    def _bridge_getattribute(self: Any, name: str) -> Any:
        if name in _JS_BRIDGE_ALLOWED_METHODS:
            return object.__getattribute__(self, name)
        raise AttributeError(name)

    namespace: dict[str, Any] = {
        "__slots__": (),
        "__dir__": _bridge_dir,
        "__getattribute__": _bridge_getattribute,
    }
    for fn in (
        is_desktop,
        get_window_state,
        get_active_tasks,
        start_drag,
        start_resize,
        minimize,
        toggle_maximize,
        close,
        open_data_folder,
        open_managed_folder,
        open_release_page,
        pick_qil_file,
        pick_sdcpp_file,
        pick_ffmpeg_file,
        pick_folder,
        restart_app,
        reveal_work,
        save_work_as,
        export_zip_as,
    ):
        namespace[fn.__name__] = _isolate_bridge_method(fn)

    bridge_cls = type("_DesktopJSBridge", (), namespace)
    return bridge_cls()


class _LockedEmptyJSAPI:
    """Completely empty `js_api` object rejecting all attribute lookups via dotted `getattr` traversal."""

    __slots__ = ()

    def __dir__(self) -> list[str]:
        return []

    def __getattribute__(self, name: str) -> Any:
        raise AttributeError(name)


def _create_js_bridge_functions(api: DesktopWindowAPI) -> tuple[Callable[..., Any], ...]:
    """Return isolated plain functions for `window.expose(...)` (exact dict dispatch, zero dotted traversal)."""

    def is_desktop() -> bool:
        return api.is_desktop()

    def get_window_state() -> dict[str, Any]:
        return api.get_window_state()

    def get_active_tasks() -> dict[str, Any]:
        return api.get_active_tasks()

    def start_drag() -> bool:
        return api.start_drag()

    def start_resize(edge: Any = "") -> bool:
        return api.start_resize(edge)

    def minimize() -> bool:
        return api.minimize()

    def toggle_maximize() -> dict[str, bool]:
        return api.toggle_maximize()

    def close() -> bool:
        return api.close()

    def open_data_folder(target: Any = "works") -> bool:
        return api.open_data_folder(target)

    def open_managed_folder(target: Any = "works") -> dict[str, Any]:
        return api.open_managed_folder(target)

    def open_release_page(url: Any = "") -> bool:
        return api.open_release_page(url)

    def pick_qil_file(initial_dir: Any = "") -> str:
        return api.pick_qil_file(initial_dir)

    def pick_sdcpp_file(initial_dir: Any = "") -> str:
        return api.pick_sdcpp_file(initial_dir)

    def pick_ffmpeg_file(initial_dir: Any = "") -> str:
        return api.pick_ffmpeg_file(initial_dir)

    def pick_folder(initial_dir: Any = "") -> str:
        return api.pick_folder(initial_dir)

    def restart_app() -> dict[str, Any]:
        return api.restart_app()

    def reveal_work(work_id: Any = "", prefer_orig: Any = False) -> dict[str, Any]:
        return api.reveal_work(work_id, prefer_orig)

    def save_work_as(work_id: Any = "", prefer_orig: Any = False) -> dict[str, Any]:
        return api.save_work_as(work_id, prefer_orig)

    def export_zip_as(work_ids: Any = None, default_name: Any = "") -> dict[str, Any]:
        return api.export_zip_as(work_ids, default_name)

    return tuple(
        _isolate_bridge_method(fn)
        for fn in (
            is_desktop,
            get_window_state,
            get_active_tasks,
            start_drag,
            start_resize,
            minimize,
            toggle_maximize,
            close,
            open_data_folder,
            open_managed_folder,
            open_release_page,
            pick_qil_file,
            pick_sdcpp_file,
            pick_ffmpeg_file,
            pick_folder,
            restart_app,
            reveal_work,
            save_work_as,
            export_zip_as,
        )
    )


def _expose_js_bridge(window: Any, api: DesktopWindowAPI) -> bool:
    """Register the isolated allowlisted API functions on `window` via exact-match `window.expose()`."""
    expose_fn = getattr(window, "expose", None)
    if callable(expose_fn):
        expose_fn(*_create_js_bridge_functions(api))
        return True
    return False


def _create_server_compat(
    *,
    host: str,
    port: int,
    repo_root: Path,
    data_dir: Path,
    state_dir: Path | None = None,
    managed_by_env: bool = False,
    works_dir_source: str = "default",
) -> NaiwaServer:
    """Invoke `create_server` passing Wave 2 two-root kwargs only when supported by the target callable."""
    kwargs: dict[str, Any] = {
        "host": host,
        "port": port,
        "repo_root": repo_root,
        "data_dir": data_dir,
    }
    optional_kwargs: dict[str, Any] = {
        "managed_by_env": bool(managed_by_env),
        "works_dir_source": str(works_dir_source or "default"),
    }
    if state_dir is not None:
        optional_kwargs["state_dir"] = state_dir

    target_fn: Any = create_server
    side_eff = getattr(create_server, "side_effect", None)
    if callable(side_eff):
        target_fn = side_eff
    try:
        sig = inspect.signature(target_fn)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        for key, val in optional_kwargs.items():
            if has_var_kw or key in sig.parameters:
                kwargs[key] = val
    except (TypeError, ValueError):
        pass
    return create_server(**kwargs)


def _create_desktop_server(
    repo_root: Path,
    data_dir: Path,
    requested_port: int | None,
    *,
    state_dir: Path | None = None,
    managed_by_env: bool = False,
    works_dir_source: str = "default",
) -> NaiwaServer:
    """Bind on requested port, or try preferred desktop port and fall back cleanly on bind errors only (B-04)."""
    if requested_port is not None:
        return _create_server_compat(
            host="127.0.0.1",
            port=requested_port,
            repo_root=repo_root,
            data_dir=data_dir,
            state_dir=state_dir,
            managed_by_env=managed_by_env,
            works_dir_source=works_dir_source,
        )
    try:
        return _create_server_compat(
            host="127.0.0.1",
            port=PREFERRED_DESKTOP_PORT,
            repo_root=repo_root,
            data_dir=data_dir,
            state_dir=state_dir,
            managed_by_env=managed_by_env,
            works_dir_source=works_dir_source,
        )
    except OSError as exc:
        if not _is_port_bind_error(exc):
            raise
        return _create_server_compat(
            host="127.0.0.1",
            port=0,
            repo_root=repo_root,
            data_dir=data_dir,
            state_dir=state_dir,
            managed_by_env=managed_by_env,
            works_dir_source=works_dir_source,
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="启动 Naiwa Studio 原生桌面窗口版")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="可选监听端口（默认优先使用 18765，被占用时自动分配空闲端口）",
    )
    parser.add_argument(
        "--data-dir",
        type=str,
        default=None,
        help="指定作品库数据目录（优先于 NAIWA_DATA_DIR 与 storage.json 配置）",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="开启桌面窗口开发者调试工具",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    args = parse_args(effective_argv)
    if args.port is not None and (args.port < 0 or args.port > 65535):
        _report_fatal_error("端口号必须在 0 到 65535 之间。")
        return 2

    # Enable true Per-Monitor V2 DPI awareness BEFORE importing pywebview / WinForms / WebView2
    # so dragging across 1080p <-> 2K/4K monitors renders crisp native pixels instead of DWM blur!
    win_native_frame.enable_per_monitor_dpi_awareness()

    try:
        import webview
    except ImportError:
        _report_fatal_error(
            "未安装桌面窗口组件 pywebview。请先执行 pip install -r requirements-desktop.txt，或改用 start.py 浏览器模式。"
        )
        return 1

    win_native_frame.configure_dotnet_dpi_scaling()

    repo_root = get_resource_root(Path(__file__))
    app_dir = get_app_dir(repo_root)
    state_root = get_app_state_root(repo_root, app_dir=app_dir)

    # Load .env candidates BEFORE resolving works_dir so `%LOCALAPPDATA%\NaiwaStudio\.env` can set NAIWA_DATA_DIR (B-01).
    for env_path in get_dotenv_candidates(repo_root, state_root=state_root, app_dir=app_dir):
        load_dotenv(env_path)

    try:
        requested_port = resolve_port(args.port, default_port=None)
    except ValueError as exc:
        _report_fatal_error(str(exc), state_dir=state_root)
        return 2

    works_info = resolve_works_dir_info(
        repo_root,
        cli_data_dir=args.data_dir,
        state_root=state_root,
        app_dir=app_dir,
    )

    # Missing/unmounted pointer recovery: NEVER silently create a brand-new empty folder!
    if works_info.get("source") == "pointer" and works_info.get("pointer_missing"):
        fallback_dir, fallback_source = _resolve_mode_default_works_dir(
            repo_root,
            state_root=state_root,
            app_dir=app_dir,
        )
        while True:
            missing_path = Path(works_info["works_dir"])
            choice = _prompt_missing_pointer_recovery(missing_path, fallback_dir)
            if choice == "retry":
                try:
                    exists_now = missing_path.is_dir()
                except OSError:
                    exists_now = False
                if exists_now:
                    works_info = dict(works_info)
                    works_info["pointer_missing"] = False
                    break
                continue
            if choice == "fallback":
                works_info = dict(works_info)
                works_info["works_dir"] = fallback_dir
                works_info["source"] = fallback_source
                works_info["pointer_missing"] = False
                break
            return 1

    works_dir = Path(works_info["works_dir"]).resolve()
    works_source = str(works_info.get("source") or "default")
    managed_by_env = bool(works_info.get("managed_by_env", False))

    # Explicit writability probe BEFORE create_server so storage/permission errors are never blamed on ports (B-04).
    ok_state, state_err = probe_dir_writable(state_root, create=True)
    if not ok_state:
        _report_fatal_error(
            f"应用配置与日志目录不可写入：{state_root}\n原因：{state_err}",
            title="Naiwa Studio 目录权限错误",
            state_dir=None,
        )
        return 1

    ok_works, works_err = probe_dir_writable(works_dir, create=(works_source != "pointer"))
    if not ok_works:
        _report_fatal_error(
            f"作品库数据目录不可写入：{works_dir}\n原因：{works_err}",
            title="Naiwa Studio 存储目录错误",
            state_dir=state_root,
        )
        return 1

    instance_lock = SingleInstanceLock(works_dir)
    try:
        acquired = instance_lock.acquire()
    except OSError as exc:
        _report_fatal_error(f"无法创建单实例互斥锁：{exc}", state_dir=state_root)
        return 1
    if not acquired:
        _notify_already_running(works_dir=works_dir, state_root=state_root)
        return 0

    my_pid = os.getpid()
    _write_instance_meta(works_dir, state_root=state_root, pid=my_pid, hwnd=0)

    try:
        try:
            server = _create_desktop_server(
                repo_root=repo_root,
                data_dir=works_dir,
                requested_port=requested_port,
                state_dir=state_root,
                managed_by_env=managed_by_env,
                works_dir_source=works_source,
            )
        except OSError as exc:
            if _is_port_bind_error(exc):
                target_port = requested_port if requested_port is not None else PREFERRED_DESKTOP_PORT
                _report_fatal_error(
                    f"无法在 127.0.0.1:{target_port} 启动本地服务（端口可能已被占用）：{exc}",
                    state_dir=state_root,
                )
            else:
                _report_fatal_error(
                    f"无法初始化作品库存储目录（{works_dir}），请检查磁盘空间与写入权限：{exc}",
                    title="Naiwa Studio 存储初始化失败",
                    state_dir=state_root,
                )
            return 1
        except Exception as exc:
            _report_fatal_error(f"本地服务初始化失败：{exc}", state_dir=state_root)
            return 1

        actual_port = server.server_address[1]
        url = f"http://127.0.0.1:{actual_port}/"

        server_started = threading.Event()
        server_errors: list[BaseException] = []

        def _serve() -> None:
            server_started.set()
            try:
                server.serve_forever()
            except BaseException as exc:
                server_errors.append(exc)

        server_thread = threading.Thread(target=_serve, name="naiwa-http-server", daemon=True)
        server_thread.start()
        started = server_started.wait(timeout=2.0)
        if started:
            server_thread.join(timeout=0.05)
        if not started or not server_thread.is_alive():
            detail = f"：{server_errors[0]}" if server_errors else "（启动超时）"
            _report_fatal_error(f"本地服务线程未能正常启动{detail}", state_dir=state_root)
            try:
                server.shutdown_workers(timeout=2.0)
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
            return 1

        server_closed_lock = threading.Lock()
        server_closed_flag = [False]

        def _shutdown_http_server_once() -> None:
            with server_closed_lock:
                if server_closed_flag[0]:
                    return
                server_closed_flag[0] = True
            api._run_graceful_shutdown_once(timeout=3.0)
            if server_started.is_set() and server_thread.is_alive():
                def _shutdown_loop() -> None:
                    try:
                        server.shutdown()
                    except Exception:
                        pass

                stopper = threading.Thread(target=_shutdown_loop, name="naiwa-http-shutdown", daemon=True)
                stopper.start()
                stopper.join(timeout=3.0)
                server_thread.join(timeout=2.0)
            try:
                server.server_close()
            except Exception:
                pass

        api = DesktopWindowAPI(
            data_dir=works_dir,
            server=server,
            state_dir=state_root,
            instance_lock=instance_lock,
            launch_argv=effective_argv,
            shutdown_server_cb=_shutdown_http_server_once,
        )
        exit_code = 0
        try:
            # On Windows, use real Win32 WS_THICKFRAME + WM_NCCALCSIZE frameless hook so native Aero Snap
            # (drag to edge half/quarter snap, top maximize, Win+Arrow, Snap Layouts) works 100% natively!
            use_win_native_snap = os.name == "nt"
            webview.settings["ALLOW_DOWNLOADS"] = True
            webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
            webview.settings["DRAG_REGION_SELECTOR"] = (
                ".__naiwa_native_win32_drag__" if use_win_native_snap else ".pywebview-drag-region"
            )
            webview.settings["DRAG_REGION_DIRECT_TARGET_ONLY"] = True

            window = webview.create_window(
                title=_WINDOW_TITLE,
                url=url,
                js_api=_LockedEmptyJSAPI(),
                width=1380,
                height=880,
                min_size=(820, 620),
                resizable=True,
                frameless=not use_win_native_snap,
                easy_drag=False,
                shadow=True,
                text_select=True,
                zoomable=False,
                background_color="#121417",
            )
            _expose_js_bridge(window, api)
            api.attach(window)
            events = getattr(window, "events", None)
            if events is not None and hasattr(events, "closing"):
                events.closing += api.handle_closing

            def _record_hwnd_on_shown() -> None:
                try:
                    hwnd = int(win_native_frame.get_window_hwnd(window) or 0)
                    if hwnd > 0:
                        _write_instance_meta(works_dir, state_root=state_root, pid=my_pid, hwnd=hwnd)
                except Exception:
                    pass

            if use_win_native_snap:
                window.events.before_show += lambda: (
                    win_native_frame.install_native_frameless_snap(window),
                    _record_hwnd_on_shown(),
                )
                window.events.shown += lambda: (
                    win_native_frame.install_native_frameless_snap(window),
                    _record_hwnd_on_shown(),
                )
            elif events is not None and hasattr(events, "shown"):
                events.shown += _record_hwnd_on_shown

            ico_path = repo_root / "assets" / "naiwa_studio.ico"
            if not ico_path.is_file():
                app_ico = app_dir / "assets" / "naiwa_studio.ico"
                if app_ico.is_file():
                    ico_path = app_ico
            icon_arg = str(ico_path) if ico_path.is_file() else None

            # Decouple Edge WebView2 cache from works_dir into fixed local state_root (B-12)
            storage_dir = state_root / "webview_cache"
            storage_dir.mkdir(parents=True, exist_ok=True)

            webview.start(
                debug=args.debug,
                private_mode=False,
                storage_path=str(storage_dir),
                icon=icon_arg,
            )
        except Exception as exc:
            _report_fatal_error(f"桌面窗口运行出错：{exc}", title="Naiwa Studio 运行异常", state_dir=state_root)
            exit_code = 1
        finally:
            _shutdown_http_server_once()
        return exit_code
    finally:
        _cleanup_instance_meta(works_dir, state_root=state_root, pid=my_pid)
        instance_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
