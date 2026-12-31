"""One-command local launcher for Naiwa Studio."""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
import threading
import webbrowser
from pathlib import Path
from typing import AbstractSet

from app.runtime_paths import get_app_dir, get_default_data_dir, get_dotenv_candidates, get_resource_root
from app.server import create_server

_EXPORT_PREFIX_RE = re.compile(r"^export[ \t]+(.+)$")
_UNQUOTED_INLINE_COMMENT_RE = re.compile(r"[ \t]+#")


def _parse_double_quoted_value(raw_inside: str) -> str:
    out: list[str] = []
    i = 0
    n = len(raw_inside)
    while i < n:
        ch = raw_inside[i]
        if ch == "\\" and i + 1 < n and raw_inside[i + 1] in ('"', "\\"):
            out.append(raw_inside[i + 1])
            i += 2
            continue
        if ch == '"':
            break
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_unquoted_comment(raw: str) -> str:
    val = raw.strip()
    if not val:
        return ""
    if val[0] == '"':
        return _parse_double_quoted_value(val[1:])
    if val[0] == "'":
        end = val.find("'", 1)
        if end != -1:
            return val[1:end]
        return val[1:]
    if val.startswith("#"):
        return ""
    # Strip unquoted inline comment (` # ...` or `\t# ...`)
    m = _UNQUOTED_INLINE_COMMENT_RE.search(val)
    if m is not None:
        val = val[: m.start()].rstrip()
    return val


def _warn_startup(message: str) -> None:
    logging.getLogger("naiwa.startup").warning("%s", message)
    try:
        if sys.stderr is not None:
            print(message, file=sys.stderr, flush=True)
    except Exception:
        pass


def _open_browser_safe(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception as exc:
        _warn_startup(f"[警告] 自动打开浏览器失败（可手动访问 {url}）：{type(exc).__name__}")


def _read_dotenv_text(dotenv_path: Path) -> str | None:
    try:
        raw = dotenv_path.read_bytes()
    except OSError as exc:
        _warn_startup(f"[警告] 无法读取环境变量文件 {dotenv_path.name}：{type(exc).__name__}")
        return None

    encodings: tuple[str, ...]
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ("utf-16",)
    elif raw.startswith(b"\xef\xbb\xbf"):
        encodings = ("utf-8-sig",)
    else:
        encodings = ("utf-8-sig", "gb18030")

    for enc in encodings:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    _warn_startup(f"[警告] 无法按 UTF-8 / UTF-16 / GB18030 解码环境变量文件 {dotenv_path.name}，已跳过。")
    return None


def parse_dotenv_text(text: str) -> dict[str, str]:
    """Parse `.env` text cleanly without modifying `os.environ`."""
    parsed: dict[str, str] = {}
    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        exp_match = _EXPORT_PREFIX_RE.match(line)
        if exp_match is not None:
            line = exp_match.group(1).strip()
        if "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not key or key.startswith("#") or any(ch.isspace() for ch in key):
            continue
        value = _strip_unquoted_comment(raw_value)
        if not value:
            # Skip empty template placeholders (e.g., `NAIWA_CLOUD_API_BASE=`) so defaults remain intact
            continue
        parsed[key] = value
    return parsed


def load_dotenv(dotenv_path: Path, allowed_keys: AbstractSet[str] | None = None) -> None:
    """Parse `.env` safely (UTF-8/BOM/UTF-16/GB18030) without overwriting non-empty `os.environ`."""
    if not dotenv_path.is_file():
        return
    text = _read_dotenv_text(dotenv_path)
    if text is None:
        return
    for key, value in parse_dotenv_text(text).items():
        if allowed_keys is not None and key not in allowed_keys:
            continue
        if key not in os.environ or not os.environ[key].strip():
            os.environ[key] = value


def resolve_port(cli_port: int | None, default_port: int | None) -> int | None:
    """Resolve listening port from explicit CLI flag, then `NAIWA_PORT`, then default."""
    if cli_port is not None:
        if cli_port < 0 or cli_port > 65535:
            raise ValueError("端口号必须在 0 到 65535 之间。")
        return cli_port
    raw_env = os.environ.get("NAIWA_PORT", "").strip()
    if not raw_env:
        return default_port
    try:
        port = int(raw_env)
    except ValueError as exc:
        raise ValueError(f"环境变量 NAIWA_PORT 不是有效数字：{raw_env}") from exc
    if port < 0 or port > 65535:
        raise ValueError(f"环境变量 NAIWA_PORT 必须在 0 到 65535 之间：{port}")
    return port


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="启动 Naiwa Studio 本地桌面创作工作台")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="监听端口（未传时读取 NAIWA_PORT，否则默认 8765；传 0 由系统自动分配空闲端口）",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="启动后不自动打开系统默认浏览器",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.port is not None and (args.port < 0 or args.port > 65535):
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
        requested_port = resolve_port(args.port, default_port=8765)
    except ValueError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 2
    assert requested_port is not None

    try:
        server = create_server(host="127.0.0.1", port=requested_port, repo_root=repo_root, data_dir=data_dir)
    except OSError as exc:
        print(
            f"无法在 127.0.0.1:{requested_port} 启动服务（端口可能已被另一份 Naiwa Studio 或其他程序占用）：{exc}",
            file=sys.stderr,
            flush=True,
        )
        return 1

    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}"
    print(f"Naiwa Studio ready at {url}", flush=True)

    timer: threading.Timer | None = None
    if not args.no_browser:
        timer = threading.Timer(0.3, _open_browser_safe, args=[url])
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
