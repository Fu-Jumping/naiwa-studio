"""One-command local launcher for Naiwa Studio."""

from __future__ import annotations

import argparse
import os
import sys
import threading
import webbrowser
from pathlib import Path

from app.runtime_paths import get_app_dir, get_default_data_dir, get_dotenv_candidates, get_resource_root
from app.server import create_server


def _strip_unquoted_comment(raw: str) -> str:
    val = raw.strip()
    if not val:
        return ""
    if val[0] in ('"', "'"):
        quote = val[0]
        end = val.find(quote, 1)
        if end != -1:
            return val[1:end]
        return val[1:]
    # Strip unquoted inline comment (` # ...`)
    idx = val.find(" #")
    if idx != -1:
        val = val[:idx].rstrip()
    return val


def load_dotenv(dotenv_path: Path) -> None:
    """Parse `.env` cleanly (UTF-8 BOM / GB18030 safe) without overwriting `os.environ` or injecting empty values."""
    if not dotenv_path.is_file():
        return
    text: str | None = None
    for enc in ("utf-8-sig", "gb18030"):
        try:
            text = dotenv_path.read_text(encoding=enc)
            break
        except (OSError, UnicodeDecodeError):
            continue
    if text is None:
        return

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not key or key.startswith("#"):
            continue
        value = _strip_unquoted_comment(raw_value)
        if not value:
            # Skip empty template placeholders (e.g., `NAIWA_CLOUD_API_BASE=`) so defaults remain intact
            continue
        if key not in os.environ or not os.environ[key].strip():
            os.environ[key] = value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="启动 Naiwa Studio 本地桌面创作工作台")
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="监听端口（默认 8765；传 0 由系统自动分配空闲端口）",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="启动后不自动打开系统默认浏览器",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.port < 0 or args.port > 65535:
        print("端口号必须在 0 到 65535 之间。", file=sys.stderr, flush=True)
        return 2

    repo_root = get_resource_root(Path(__file__))
    app_env = get_app_dir(repo_root) / ".env"
    load_dotenv(app_env)
    data_dir = get_default_data_dir(repo_root)
    for env_path in get_dotenv_candidates(repo_root, data_dir):
        if env_path != app_env:
            load_dotenv(env_path)

    try:
        server = create_server(host="127.0.0.1", port=args.port, repo_root=repo_root, data_dir=data_dir)
    except OSError as exc:
        print(
            f"无法在 127.0.0.1:{args.port} 启动服务（端口可能已被另一份 Naiwa Studio 或其他程序占用）：{exc}",
            file=sys.stderr,
            flush=True,
        )
        return 1

    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}"
    print(f"Naiwa Studio ready at {url}", flush=True)

    timer: threading.Timer | None = None
    if not args.no_browser:
        timer = threading.Timer(0.3, webbrowser.open, args=[url])
        timer.daemon = True
        timer.start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if timer is not None:
            timer.cancel()
        try:
            server.shutdown_workers(timeout=3.0)
        except Exception:
            pass
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
