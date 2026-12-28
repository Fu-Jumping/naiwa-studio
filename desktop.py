"""Native frameless Windows desktop window launcher for Naiwa Studio V2 (pywebview + Edge WebView2)."""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from app import win_native_frame
from app.runtime_paths import get_app_dir, get_default_data_dir, get_dotenv_candidates, get_resource_root, is_frozen
from app.server import NaiwaServer, create_server
from start import load_dotenv, resolve_port

PREFERRED_DESKTOP_PORT = 18765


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

            ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)
        except Exception:
            pass


class DesktopWindowAPI:
    """JS-to-Python bridge exposed as `window.pywebview.api` for native Aero Snap & window controls."""

    def __init__(self, data_dir: Path) -> None:
        self._window: Any = None
        self._data_dir = data_dir.resolve()
        self._maximized = False

    def attach(self, window: Any) -> None:
        self._window = window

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

    def start_resize(self, edge: str) -> bool:
        """Hand top-edge / top-corner resize straight to Windows native resize loop."""
        if self._window is None:
            return False
        return win_native_frame.begin_native_resize(self._window, str(edge or ""))

    def minimize(self) -> bool:
        if self._window is None:
            return False
        self._window.minimize()
        return True

    def toggle_maximize(self) -> dict[str, bool]:
        if self._window is None:
            return {"maximized": False}
        currently_max = self._query_native_maximized()
        if currently_max:
            self._window.restore()
            self._maximized = False
        else:
            self._window.maximize()
            self._maximized = True
        return {"maximized": self._maximized}

    def close(self) -> bool:
        if self._window is None:
            return False
        self._window.destroy()
        return True

    def open_data_folder(self) -> bool:
        """Open the persistent user creations/data directory in the OS file explorer."""
        target = self._data_dir
        target.mkdir(parents=True, exist_ok=True)
        try:
            if os.name == "nt":
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
            return True
        except OSError:
            return False

    def open_release_page(self, url: str) -> bool:
        """Open an official Naiwa Studio GitHub Release page in the system browser."""
        clean = str(url or "").strip()
        if not clean.startswith("https://github.com/Fu-Jumping/naiwa-studio/releases"):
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
            print(f"打开文件选择框失败：{exc}", file=sys.stderr, flush=True)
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
            print(f"打开文件夹选择框失败：{exc}", file=sys.stderr, flush=True)
        return ""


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
            server.shutdown_workers(timeout=2.0)
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        return 1

    # On Windows, use real Win32 WS_THICKFRAME + WM_NCCALCSIZE frameless hook so native Aero Snap
    # (drag to edge half/quarter snap, top maximize, Win+Arrow, Snap Layouts) works 100% natively!
    use_win_native_snap = os.name == "nt"
    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
    webview.settings["DRAG_REGION_SELECTOR"] = (
        ".__naiwa_native_win32_drag__" if use_win_native_snap else ".pywebview-drag-region"
    )
    webview.settings["DRAG_REGION_DIRECT_TARGET_ONLY"] = True

    api = DesktopWindowAPI(data_dir=data_dir)
    window = webview.create_window(
        title="Naiwa Studio · 奶蛙创作工作台",
        url=url,
        js_api=api,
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
    api.attach(window)

    if use_win_native_snap:
        window.events.before_show += lambda: win_native_frame.install_native_frameless_snap(window)
        window.events.shown += lambda: win_native_frame.install_native_frameless_snap(window)

    ico_path = repo_root / "assets" / "naiwa_studio.ico"
    icon_arg = str(ico_path) if ico_path.is_file() else None
    storage_dir = data_dir / "webview_cache"
    storage_dir.mkdir(parents=True, exist_ok=True)

    exit_code = 0
    try:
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
        try:
            server.shutdown_workers(timeout=3.0)
        except Exception:
            pass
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


if __name__ == "__main__":
    raise SystemExit(main())
