"""Native frameless Windows desktop window launcher for Naiwa Studio V2 (pywebview + Edge WebView2)."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from app.runtime_paths import get_default_data_dir, get_dotenv_candidates, get_resource_root
from app.server import NaiwaServer, create_server
from start import load_dotenv

PREFERRED_DESKTOP_PORT = 18765


class DesktopWindowAPI:
    """JS-to-Python bridge exposed as `window.pywebview.api` for native frameless window controls."""

    def __init__(self, data_dir: Path) -> None:
        self._window: Any = None
        self._data_dir = data_dir.resolve()
        self._maximized = False

    def attach(self, window: Any) -> None:
        self._window = window

    def _query_native_maximized(self) -> bool:
        """Query live WinForms FormWindowState when available so OS snap/restore stays accurate."""
        if self._window is None:
            return self._maximized
        try:
            import webview.platforms.winforms as wf  # type: ignore[import-untyped]

            inst = wf.BrowserView.instances.get(self._window.uid)
            if inst is not None:
                # System.Windows.Forms.FormWindowState.Maximized == 2
                return int(inst.WindowState) == 2
        except Exception:
            pass
        return self._maximized

    def is_desktop(self) -> bool:
        return True

    def get_window_state(self) -> dict[str, Any]:
        self._maximized = self._query_native_maximized()
        return {
            "desktop": True,
            "maximized": self._maximized,
            "dataDir": str(self._data_dir),
        }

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
        print("端口号必须在 0 到 65535 之间。", file=sys.stderr, flush=True)
        return 2

    try:
        import webview
    except ImportError:
        print(
            "未安装桌面窗口组件 pywebview。请先执行 pip install -r requirements-desktop.txt，或改用 start.py 浏览器模式。",
            file=sys.stderr,
            flush=True,
        )
        return 1

    repo_root = get_resource_root(Path(__file__))
    data_dir = get_default_data_dir(repo_root)
    data_dir.mkdir(parents=True, exist_ok=True)
    for env_path in get_dotenv_candidates(repo_root, data_dir):
        load_dotenv(env_path)

    server = _create_desktop_server(repo_root=repo_root, data_dir=data_dir, requested_port=args.port)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"

    server_thread = threading.Thread(target=server.serve_forever, name="naiwa-http-server", daemon=True)
    server_thread.start()

    # Configure pywebview: allow saving images/ZIPs, open external links in default browser,
    # and restrict frameless titlebar drag to direct drag-region targets so buttons never hijack clicks!
    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
    webview.settings["DRAG_REGION_SELECTOR"] = ".pywebview-drag-region"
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
        frameless=True,
        easy_drag=False,
        shadow=True,
        text_select=True,
        zoomable=False,
        background_color="#121417",
    )
    api.attach(window)

    ico_path = repo_root / "assets" / "naiwa_studio.ico"
    icon_arg = str(ico_path) if ico_path.is_file() else None
    storage_dir = data_dir / "webview_cache"
    storage_dir.mkdir(parents=True, exist_ok=True)

    try:
        webview.start(
            debug=args.debug,
            private_mode=False,
            storage_path=str(storage_dir),
            icon=icon_arg,
        )
    finally:
        try:
            server.jobs.cancel_all_pending()
        except Exception:
            pass
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
