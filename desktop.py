"""Native frameless Windows desktop window launcher for Naiwa Studio V2 (pywebview + Edge WebView2)."""

from __future__ import annotations

import argparse
import hashlib
import inspect
import logging
import os
import subprocess
import sys
import threading
import time
import types
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any, Callable

from app import win_native_frame
from app.process_registry import get_global_process_registry
from app.runtime_paths import get_app_dir, get_default_data_dir, get_dotenv_candidates, get_resource_root, is_frozen
from app.server import NaiwaServer, create_server
from start import load_dotenv, resolve_port

PREFERRED_DESKTOP_PORT = 18765
INFLIGHT_PERSIST_GRACE_SEC = 3.0
_WINDOW_TITLE = "Naiwa Studio · 奶蛙创作工作台"
_CONFIRM_QUIT_DIALOG_TITLE = "确认退出 Naiwa Studio"
_ERROR_ALREADY_EXISTS = 183
_ERROR_ACCESS_DENIED = 5
_SW_SHOW = 5
_SW_RESTORE = 9
_confirm_quit_cb: Callable[[dict[str, Any]], bool] | None = None


def _instance_mutex_name(data_dir: Path) -> str:
    canonical = str(data_dir.resolve()).lower().encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return f"Local\\NaiwaStudio_{digest}"


class _SingleInstanceLock:
    """Per-data_dir single-instance lock (Win32 CreateMutexW on Windows, flock/msvcrt elsewhere)."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir.resolve()
        self.name = _instance_mutex_name(self.data_dir)
        self._win_handle: int = 0
        self._win_owned = False
        self._lock_fd: int | None = None
        self._acquired = False

    def acquire(self) -> bool:
        if self._acquired:
            return True
        if os.name == "nt":
            import ctypes
            import ctypes.wintypes as wt

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
            kernel32.CreateMutexW.restype = wt.HANDLE
            kernel32.CloseHandle.argtypes = [wt.HANDLE]
            kernel32.CloseHandle.restype = wt.BOOL
            ctypes.set_last_error(0)
            handle = kernel32.CreateMutexW(None, True, self.name)
            err = ctypes.get_last_error()
            if not handle:
                if err == _ERROR_ACCESS_DENIED:
                    return False
                raise OSError(err, f"CreateMutexW failed for {self.name}")
            if err == _ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(handle)
                return False
            self._win_handle = int(handle)
            self._win_owned = True
            self._acquired = True
            return True

        self.data_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.data_dir / ".naiwa_studio.instance.lock"
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except ImportError:
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            return False
        self._lock_fd = fd
        self._acquired = True
        return True

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        if os.name == "nt":
            if self._win_handle:
                import ctypes
                import ctypes.wintypes as wt

                handle = wt.HANDLE(self._win_handle)
                self._win_handle = 0
                was_owned = self._win_owned
                self._win_owned = False
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.ReleaseMutex.argtypes = [wt.HANDLE]
                kernel32.ReleaseMutex.restype = wt.BOOL
                kernel32.CloseHandle.argtypes = [wt.HANDLE]
                kernel32.CloseHandle.restype = wt.BOOL
                try:
                    if was_owned:
                        kernel32.ReleaseMutex(handle)
                except Exception:
                    pass
                finally:
                    try:
                        kernel32.CloseHandle(handle)
                    except Exception:
                        pass
            return

        if self._lock_fd is not None:
            fd = self._lock_fd
            self._lock_fd = None
            try:
                try:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
                except ImportError:
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def _activate_existing_window(title: str = _WINDOW_TITLE) -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
        user32.FindWindowW.restype = wt.HWND
        user32.IsIconic.argtypes = [wt.HWND]
        user32.IsIconic.restype = wt.BOOL
        user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wt.BOOL
        user32.SetForegroundWindow.argtypes = [wt.HWND]
        user32.SetForegroundWindow.restype = wt.BOOL

        hwnd = user32.FindWindowW(None, title)
        if not hwnd:
            return False
        user32.ShowWindow(hwnd, _SW_RESTORE if user32.IsIconic(hwnd) else _SW_SHOW)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception as exc:
        logging.getLogger("naiwa.desktop").warning("激活已有桌面窗口失败：%s", exc)
        return False


def _notify_already_running() -> None:
    activated = _activate_existing_window(_WINDOW_TITLE)
    msg = "Naiwa Studio 已在运行，请切换到已打开的窗口。"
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


def _is_safe_desktop_release_url(url: Any, *, allow_index: bool = True) -> bool:
    if not isinstance(url, str):
        return False
    clean = url.strip()
    if not clean or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        return False
    if "\\" in clean:
        return False
    try:
        parsed = urllib.parse.urlsplit(clean)
    except ValueError:
        return False
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
    ):
        return False
    decoded_full = clean
    for _ in range(5):
        unq = urllib.parse.unquote(decoded_full)
        if unq == decoded_full:
            break
        decoded_full = unq
    else:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded_full):
        return False
    decoded_path = parsed.path
    for _ in range(5):
        unq = urllib.parse.unquote(decoded_path)
        if unq == decoded_path:
            break
        decoded_path = unq
    else:
        return False
    if (
        "\\" in decoded_path
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded_path)
        or any(seg in (".", "..") for seg in parsed.path.split("/"))
        or any(seg in (".", "..") for seg in decoded_path.split("/"))
    ):
        return False
    prefix = "/Fu-Jumping/naiwa-studio/releases/"
    index_path = "/Fu-Jumping/naiwa-studio/releases"
    raw_ok = parsed.path.startswith(prefix) or (allow_index and parsed.path == index_path)
    dec_ok = decoded_path.startswith(prefix) or (allow_index and decoded_path == index_path)
    return raw_ok and dec_ok


def _call_shutdown_workers(server: Any, *, timeout: float, seal_registry: bool = True) -> None:
    shutdown_workers_fn = getattr(server, "shutdown_workers", None)
    if not callable(shutdown_workers_fn):
        return
    kwargs: dict[str, Any] = {"timeout": max(0.2, float(timeout))}
    if seal_registry:
        try:
            params = inspect.signature(shutdown_workers_fn).parameters
            if "seal_registry" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                kwargs["seal_registry"] = True
        except (TypeError, ValueError):
            pass
    shutdown_workers_fn(**kwargs)


def _query_active_tasks_summary_with_status(server: Any) -> tuple[dict[str, Any], bool]:
    """Inspect active image/video/transcode/setup tasks from server, returning `(summary, probe_failed)`."""
    if server is None:
        return _build_active_tasks_summary(), False

    log = logging.getLogger("naiwa.desktop")
    srv_summary_failed = False
    srv_summary_fn = getattr(server, "get_active_tasks_summary", None)
    if callable(srv_summary_fn):
        try:
            raw = srv_summary_fn()
            if isinstance(raw, dict):
                return _build_active_tasks_summary(**_extract_summary_counts(raw)), False
        except Exception as exc:
            srv_summary_failed = True
            log.warning("查询服务端活跃任务汇总失败，改为分项读取：%s", exc)

    video = 0
    video_sub = 0
    image = 0
    transcode = 0
    setup = 0
    extra_total = 0
    video_ok = False
    fallback_failed = False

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
                video_ok = True
        except Exception as exc:
            fallback_failed = True
            log.warning("查询视频任务汇总失败：%s", exc)
    if not vj_handled:
        vj_list_fn = getattr(video_jobs, "list_active_jobs", None)
        if callable(vj_list_fn):
            try:
                video, video_sub = _count_video_from_jobs(vj_list_fn())
                video_ok = True
            except Exception as exc:
                fallback_failed = True
                log.warning("查询活跃视频任务列表失败：%s", exc)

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
        except Exception as exc:
            fallback_failed = True
            log.warning("查询生图任务汇总失败：%s", exc)
    if not j_handled:
        j_list_fn = getattr(jobs, "list_active_jobs", None)
        if callable(j_list_fn):
            try:
                listed = j_list_fn()
                if isinstance(listed, (list, tuple)):
                    image = len(listed)
            except Exception as exc:
                fallback_failed = True
                log.warning("查询活跃生图任务列表失败：%s", exc)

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
        except Exception as exc:
            fallback_failed = True
            log.warning("查询预览转码进程失败：%s", exc)
    try:
        reg_transcode = get_global_process_registry().active_count(kind="transcode")
        transcode = max(transcode, reg_transcode)
    except Exception as exc:
        fallback_failed = True
        log.warning("查询全局转码进程注册表失败：%s", exc)

    # Setup / installer runner
    setup_runner = getattr(server, "setup_runner", None)
    get_status_fn = getattr(setup_runner, "get_status", None)
    if callable(get_status_fn):
        try:
            st = get_status_fn()
            if isinstance(st, dict) and st.get("running"):
                setup = 1
        except Exception as exc:
            fallback_failed = True
            log.warning("查询本地依赖安装状态失败：%s", exc)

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
        except Exception as exc:
            fallback_failed = True
            log.warning("查询存储层活跃任务汇总失败：%s", exc)
    else:
        st_active_fn = getattr(storage, "list_active_tasks", None)
        if callable(st_active_fn):
            try:
                listed = st_active_fn()
                if isinstance(listed, (list, tuple)) and listed:
                    extra_total = max(extra_total, len(listed))
            except Exception as exc:
                fallback_failed = True
                log.warning("查询存储层活跃任务列表失败：%s", exc)

    probe_failed = fallback_failed or (srv_summary_failed and not video_ok)
    return (
        _build_active_tasks_summary(
            video=video,
            video_submitting=video_sub,
            image=image,
            transcode=transcode,
            setup=setup,
            explicit_total=extra_total if extra_total > 0 else None,
        ),
        probe_failed,
    )


def _query_active_tasks_summary(server: Any) -> dict[str, Any]:
    """Inspect active image/video/transcode/setup tasks from server with safe compatibility fallbacks."""
    summary, _ = _query_active_tasks_summary_with_status(server)
    return summary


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
                summary, probe_failed = _query_active_tasks_summary_with_status(server)
                if not probe_failed and _parse_count(summary.get("videoSubmitting")) <= 0:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                time.sleep(min(0.15 if probe_failed else 0.05, remaining))

            _call_shutdown_workers(server, timeout=max(0.2, float(timeout)), seal_registry=True)
    except Exception as exc:
        logging.getLogger("naiwa.desktop").warning("优雅停机等待过程中出现异常：%s", exc)
    finally:
        try:
            get_global_process_registry().seal_and_terminate_all(grace_sec=1.0, close_pipes=False)
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("封口并清理后台子进程失败：%s", exc)


def _report_fatal_error(message: str, *, title: str = "Naiwa Studio 启动失败", data_dir: Path | None = None) -> None:
    """Emit startup errors to stderr, a persistent log file, and a Win32 MessageBox in windowed builds."""
    try:
        if sys.stderr is not None:
            print(message, file=sys.stderr, flush=True)
    except Exception:
        pass
    if data_dir is not None:
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            log_path = data_dir / "desktop_error.log"
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {title}: {message}\n")
        except OSError:
            pass
    try:
        logging.getLogger("naiwa.desktop").error("%s: %s", title, message)
    except Exception:
        pass
    if os.name == "nt" and (is_frozen() or sys.stderr is None):
        try:
            import ctypes
            import ctypes.wintypes as wt

            user32 = ctypes.windll.user32
            user32.MessageBoxW.argtypes = [wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.UINT]
            user32.MessageBoxW.restype = ctypes.c_int
            user32.MessageBoxW(None, message, title, 0x10)
        except Exception:
            pass


class DesktopWindowAPI:
    """JS-to-Python bridge exposed as `window.pywebview.api` for native Aero Snap & window controls."""

    def __init__(
        self,
        data_dir: Path,
        server: Any = None,
        *,
        confirm_quit_cb: Callable[[dict[str, Any]], bool] | None = None,
        persist_grace_sec: float = INFLIGHT_PERSIST_GRACE_SEC,
    ) -> None:
        self._window: Any = None
        self._server: Any = server
        self._data_dir = data_dir.resolve()
        self._maximized = False
        self._confirm_quit_cb = confirm_quit_cb
        self._persist_grace_sec = max(0.0, float(persist_grace_sec))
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
        self._shutdown_finished = threading.Event()
        self._shutdown_owner_tid: int | None = None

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
        tid = threading.get_ident()
        with self._close_lock:
            if self._shutdown_done:
                if self._shutdown_owner_tid == tid:
                    return
                wait_ev = self._shutdown_finished
                is_owner = False
            else:
                self._shutdown_done = True
                self._shutdown_owner_tid = tid
                self._shutdown_finished.clear()
                wait_ev = self._shutdown_finished
                is_owner = True
        if not is_owner:
            wait_ev.wait(timeout=max(1.0, float(timeout) + self._persist_grace_sec + 2.0))
            return
        try:
            _graceful_shutdown_server(
                self._server,
                timeout=timeout,
                persist_grace_sec=self._persist_grace_sec,
            )
        finally:
            wait_ev.set()

    def _authorize_close(self, *, from_form_event: bool = False) -> bool:
        with self._close_lock:
            if self._close_confirmed:
                if from_form_event:
                    self._form_closing_confirmed = True
                return True
            if self._close_in_flight:
                if from_form_event:
                    return False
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
            with self._close_lock:
                self._destroy_dispatched = False
            logging.getLogger("naiwa.desktop").warning("关闭桌面窗口时出现异常：%s", exc)

    def handle_closing(self) -> bool:
        """pywebview `window.events.closing` hook; returning literal False cancels window close."""
        with self._close_lock:
            if self._close_in_flight and not self._close_confirmed:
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
            "dataDir": str(self._data_dir),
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

    def open_data_folder(self) -> bool:
        """Open the persistent user creations/data directory in the OS file explorer."""
        target = self._data_dir
        try:
            target.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                _spawn_detached_reaped(["open", str(target)])
            else:
                _spawn_detached_reaped(["xdg-open", str(target)])
            return True
        except OSError:
            return False

    def open_release_page(self, url: Any = "") -> bool:
        """Open an official Naiwa Studio GitHub Release page in the system browser."""
        if not isinstance(url, str):
            return False
        clean = url.strip()
        if not _is_safe_desktop_release_url(clean, allow_index=True):
            return False
        try:
            return bool(webbrowser.open(clean, new=2))
        except Exception:
            return False

    def pick_qil_file(self) -> str:
        """Open a native OS file picker so users can select qil.exe without typing Windows paths."""
        return self._pick_single_file(
            file_types=("本地千问程序 (*.exe)", "所有文件 (*.*)") if os.name == "nt" else ("所有文件 (*.*)",),
        )

    def pick_sdcpp_file(self) -> str:
        """Open a native OS file picker so users can select sd-cli.exe without typing Windows paths."""
        return self._pick_single_file(
            file_types=("低显存生图程序 (*.exe)", "所有文件 (*.*)") if os.name == "nt" else ("所有文件 (*.*)",),
        )

    def pick_ffmpeg_file(self) -> str:
        """Open a native OS file picker so users can select ffmpeg.exe without typing Windows paths."""
        return self._pick_single_file(
            file_types=("FFmpeg 动图工具 (*.exe)", "所有文件 (*.*)") if os.name == "nt" else ("所有文件 (*.*)",),
        )

    def pick_lora_file(self) -> str:
        """Open a native OS file picker so users can import a `.safetensors` character LoRA patch."""
        return self._pick_single_file(
            file_types=("角色增强补丁 (*.safetensors)", "所有文件 (*.*)") if os.name == "nt" else ("角色增强补丁 (*.safetensors)", "所有文件 (*.*)"),
        )

    def _pick_single_file(self, file_types: tuple[str, ...]) -> str:
        if self._window is None:
            return ""
        try:
            import webview

            dialog_type = getattr(getattr(webview, "FileDialog", None), "OPEN", None)
            if dialog_type is None:
                dialog_type = getattr(webview, "OPEN_DIALOG", 10)
            selected = self._window.create_file_dialog(dialog_type, allow_multiple=False, file_types=file_types)
            if isinstance(selected, (list, tuple)) and selected:
                return str(selected[0])
            if isinstance(selected, str):
                return selected
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("打开文件选择框失败：%s", exc)
        return ""

    def pick_folder(self) -> str:
        """Open a native OS folder picker for selecting a model weights directory."""
        if self._window is None:
            return ""
        try:
            import webview

            dialog_type = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
            if dialog_type is None:
                dialog_type = getattr(webview, "FOLDER_DIALOG", 20)
            selected = self._window.create_file_dialog(dialog_type, allow_multiple=False)
            if isinstance(selected, (list, tuple)) and selected:
                return str(selected[0])
            if isinstance(selected, str):
                return selected
        except Exception as exc:
            logging.getLogger("naiwa.desktop").warning("打开文件夹选择框失败：%s", exc)
        return ""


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
        "open_release_page",
        "pick_qil_file",
        "pick_sdcpp_file",
        "pick_ffmpeg_file",
        "pick_lora_file",
        "pick_folder",
    }
)


class _LockedEmptyGlobals(dict):
    """Empty dict subclass whose attributes are inaccessible via getattr traversal."""

    def __getattribute__(self, name: str) -> Any:
        raise AttributeError(name)


def _spawn_detached_reaped(cmd: list[str]) -> None:
    """Spawn a POSIX helper process detached with DEVNULL stdio and reap it in a daemon thread."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    threading.Thread(target=proc.wait, name="naiwa-open-reaper", daemon=True).start()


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

    def open_data_folder() -> bool:
        return api.open_data_folder()

    def open_release_page(url: Any = "") -> bool:
        return api.open_release_page(url)

    def pick_qil_file() -> str:
        return api.pick_qil_file()

    def pick_sdcpp_file() -> str:
        return api.pick_sdcpp_file()

    def pick_ffmpeg_file() -> str:
        return api.pick_ffmpeg_file()

    def pick_lora_file() -> str:
        return api.pick_lora_file()

    def pick_folder() -> str:
        return api.pick_folder()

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
            open_release_page,
            pick_qil_file,
            pick_sdcpp_file,
            pick_ffmpeg_file,
            pick_lora_file,
            pick_folder,
        )
    )


def _expose_js_bridge(window: Any, api: DesktopWindowAPI) -> bool:
    """Register the 15 isolated allowlisted API functions on `window` via exact-match `window.expose()`."""
    expose_fn = getattr(window, "expose", None)
    if callable(expose_fn):
        expose_fn(*_create_js_bridge_functions(api))
        return True
    return False


def _create_desktop_server(repo_root: Path, data_dir: Path, requested_port: int | None) -> NaiwaServer:
    """Bind on requested port, or try preferred desktop port and fall back cleanly to an ephemeral port."""
    if requested_port is not None:
        return create_server(host="127.0.0.1", port=requested_port, repo_root=repo_root, data_dir=data_dir)
    try:
        return create_server(host="127.0.0.1", port=PREFERRED_DESKTOP_PORT, repo_root=repo_root, data_dir=data_dir)
    except OSError:
        return create_server(host="127.0.0.1", port=0, repo_root=repo_root, data_dir=data_dir)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="启动 Naiwa Studio 原生桌面窗口版")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="可选监听端口（默认优先使用 18765，被占用时自动分配空闲端口）",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="开启桌面窗口开发者调试工具",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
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
    app_env = get_app_dir(repo_root) / ".env"
    load_dotenv(app_env)
    data_dir = get_default_data_dir(repo_root)
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _report_fatal_error(f"无法创建或写入数据目录：{data_dir}\n原因：{exc}")
        return 1
    for env_path in get_dotenv_candidates(repo_root, data_dir):
        if env_path != app_env:
            load_dotenv(env_path)

    try:
        requested_port = resolve_port(args.port, default_port=None)
    except ValueError as exc:
        _report_fatal_error(str(exc), data_dir=data_dir)
        return 2

    instance_lock = _SingleInstanceLock(data_dir)
    try:
        acquired = instance_lock.acquire()
    except OSError as exc:
        _report_fatal_error(f"无法创建单实例互斥锁：{exc}", data_dir=data_dir)
        return 1
    if not acquired:
        _notify_already_running()
        return 0

    try:
        try:
            server = _create_desktop_server(repo_root=repo_root, data_dir=data_dir, requested_port=requested_port)
        except OSError as exc:
            target_port = requested_port if requested_port is not None else PREFERRED_DESKTOP_PORT
            _report_fatal_error(
                f"无法在 127.0.0.1:{target_port} 启动本地服务（端口可能已被占用）：{exc}",
                data_dir=data_dir,
            )
            return 1
        except Exception as exc:
            _report_fatal_error(f"本地服务初始化失败：{exc}", data_dir=data_dir)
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
            _report_fatal_error(f"本地服务线程未能正常启动{detail}", data_dir=data_dir)
            try:
                _call_shutdown_workers(server, timeout=2.0, seal_registry=True)
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
            return 1

        api = DesktopWindowAPI(data_dir=data_dir, server=server)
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
            if not _expose_js_bridge(window, api):
                raise RuntimeError("当前 pywebview 版本缺少 window.expose，无法安全绑定桌面窗口接口")
            api.attach(window)
            events = getattr(window, "events", None)
            if events is not None and hasattr(events, "closing"):
                events.closing += api.handle_closing

            if use_win_native_snap:
                window.events.before_show += lambda: win_native_frame.install_native_frameless_snap(window)
                window.events.shown += lambda: win_native_frame.install_native_frameless_snap(window)

            ico_path = repo_root / "assets" / "naiwa_studio.ico"
            icon_arg = str(ico_path) if ico_path.is_file() else None
            storage_dir = data_dir / "webview_cache"
            storage_dir.mkdir(parents=True, exist_ok=True)

            webview.start(
                debug=args.debug,
                private_mode=False,
                storage_path=str(storage_dir),
                icon=icon_arg,
            )
        except Exception as exc:
            _report_fatal_error(f"桌面窗口运行出错：{exc}", title="Naiwa Studio 运行异常", data_dir=data_dir)
            exit_code = 1
        finally:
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
        return exit_code
    finally:
        instance_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
