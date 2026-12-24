"""One-command local launcher for Naiwa Studio."""

from __future__ import annotations

import argparse
import os
import sys
import threading
import webbrowser
from pathlib import Path

from app.server import create_server


def load_dotenv(dotenv_path: Path) -> None:
    """Parse `.env` with Python stdlib without overwriting existing `os.environ` keys."""
    if not dotenv_path.is_file():
        return
    try:
        lines = dotenv_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and (
            (value[0] == '"' and value[-1] == '"')
            or (value[0] == "'" and value[-1] == "'")
        ):
            value = value[1:-1]
        if key not in os.environ:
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

    repo_root = Path(__file__).resolve().parent
    load_dotenv(repo_root / ".env")

    try:
        server = create_server(host="127.0.0.1", port=args.port, repo_root=repo_root)
    except OSError as exc:
        print(
            f"无法在 127.0.0.1:{args.port} 启动服务（端口可能被占用）：{exc}",
            file=sys.stderr,
            flush=True,
        )
        return 1

    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}"
    print(f"Naiwa Studio ready at {url}", flush=True)

    if not args.no_browser:
        timer = threading.Timer(0.3, webbrowser.open, args=[url])
        timer.daemon = True
        timer.start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
