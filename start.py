"""One-command local launcher for Naiwa Studio."""

from __future__ import annotations

import argparse
import errno
import inspect
import logging
import os
import re
import sys
import threading
import webbrowser
from pathlib import Path
from typing import AbstractSet

from app.fs_utils import probe_dir_writable
from app.runtime_paths import (
    SingleInstanceLock,
    get_app_dir,
    get_app_state_root,
    get_default_data_dir,
    get_dotenv_candidates,
    get_resource_root,
    resolve_works_dir_info,
)
from app.server import create_server

_EXPORT_PREFIX_RE = re.compile(r"^export[ \t]+(.+)$")
_UNQUOTED_INLINE_COMMENT_RE = re.compile(r"[ \t]+#")
_WIN_PATH_PREFIX_RE = re.compile(r"^(?:[A-Za-z]:\\|\\\\)")
_SINGLE_QUOTE_TAIL_RE = re.compile(r"^[ \t]*(?:#.*)?$")
_PORT_BIND_ERRNOS = frozenset({errno.EADDRINUSE, errno.EADDRNOTAVAIL})
_PORT_BIND_WINERRORS = frozenset({10013, 10048, 10049})


def _parse_double_quoted_value(raw_inside: str) -> str:
    # Preserve Windows drive (`D:\NaiwaData\`, `D:\`) and UNC/extended (`\\server\share`, `\\?\C:\...`)
    # backslashes verbatim — Windows paths cannot contain literal `"`.
    if _WIN_PATH_PREFIX_RE.match(raw_inside):
        end = raw_inside.find('"')
        return raw_inside[:end] if end != -1 else raw_inside

    out: list[str] = []
    i = 0
    n = len(raw_inside)
    while i < n:
        ch = raw_inside[i]
        if ch == "\\" and i + 1 < n and raw_inside[i + 1] in ('"', "\\"):
            # Guard a stray trailing `\"` with no closing quote after it
            if raw_inside[i + 1] == '"' and '"' not in raw_inside[i + 2 :]:
                out.append("\\")
                break
            out.append(raw_inside[i + 1])
            i += 2
            continue
        if ch == '"':
            break
        out.append(ch)
        i += 1
    return "".join(out)


def _parse_single_quoted_value(val: str) -> str:
    # Handle embedded apostrophes (e.g. `'D:\Bob's Files\naiwa'`) by locating the closing quote
    # followed only by optional whitespace / `# comment`.
    pos = 1
    while True:
        idx = val.find("'", pos)
        if idx == -1:
            break
        if _SINGLE_QUOTE_TAIL_RE.match(val[idx + 1 :]):
            return val[1:idx]
        pos = idx + 1
    last_q = val.rfind("'")
    if last_q > 0:
        return val[1:last_q]
    return val[1:]


def _strip_unquoted_comment(raw: str) -> str:
    val = raw.strip()
    if not val:
        return ""
    if val[0] == '"':
        return _parse_double_quoted_value(val[1:])
    if val[0] == "'":
        return _parse_single_quoted_value(val)
    if val.startswith("#"):
        return ""

    # For unquoted Windows paths (e.g. `D:\Projects #1\naiwa` or `D:\Projects #1`),
    # only treat ` #` as an inline comment when `#` is followed by whitespace/EOL and no `\` follows.
    if _WIN_PATH_PREFIX_RE.match(val):
        for m in _UNQUOTED_INLINE_COMMENT_RE.finditer(val):
            after_hash = val[m.end() :]
            if "\\" in after_hash:
                continue
            if not after_hash or after_hash[0] in (" ", "\t"):
                return val[: m.start()].rstrip()
        return val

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
    # Check 4-byte UTF-32 BOMs BEFORE 2-byte UTF-16 BOMs so UTF-32-LE (`\xff\xfe\x00\x00`) is never misread as UTF-16.
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        encodings = ("utf-32",)
    elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ("utf-16",)
    elif raw.startswith(b"\xef\xbb\xbf"):
        encodings = ("utf-8-sig",)
    else:
        encodings = ("utf-8-sig", "gb18030")

    for enc in encodings:
        try:
            decoded = raw.decode(enc)
            if "\x00" in decoded:
                decoded = decoded.replace("\x00", "")
            return decoded
        except UnicodeDecodeError:
            continue
    _warn_startup(f"[警告] 无法按 UTF-8 / UTF-16 / UTF-32 / GB18030 解码环境变量文件 {dotenv_path.name}，已跳过。")
    return None


def parse_dotenv_text(text: str) -> dict[str, str]:
    """Parse `.env` text cleanly without modifying `os.environ`."""
    parsed: dict[str, str] = {}
    if "\x00" in text:
        text = text.replace("\x00", "")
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
        if not key or key.startswith("#") or "\x00" in key or any(ch.isspace() for ch in key):
            continue
        value = _strip_unquoted_comment(raw_value).replace("\x00", "")
        if not value:
            # Skip empty template placeholders (e.g., `NAIWA_CLOUD_API_BASE=`) so defaults remain intact
            continue
        parsed[key] = value
    return parsed


def load_dotenv(dotenv_path: Path, allowed_keys: AbstractSet[str] | None = None) -> None:
    """Parse `.env` safely (UTF-8/BOM/UTF-16/UTF-32/GB18030) without overwriting non-empty `os.environ`."""
    if not dotenv_path.is_file():
        return
    text = _read_dotenv_text(dotenv_path)
    if text is None:
        return
    for key, value in parse_dotenv_text(text).items():
        if allowed_keys is not None and key not in allowed_keys:
            continue
        if "\x00" in key or "\x00" in value:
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


def _is_port_bind_error(exc: OSError) -> bool:
    if getattr(exc, "errno", None) in _PORT_BIND_ERRNOS:
        return True
    if getattr(exc, "winerror", None) in _PORT_BIND_WINERRORS:
        return True
    return False


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="启动 Naiwa Studio 本地桌面创作工作台")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="监听端口（未传时读取 NAIWA_PORT，否则默认 8765；传 0 由系统自动分配空闲端口）",
    )
    parser.add_argument(
        "--data-dir",
        type=str,
        default=None,
        help="指定作品库数据目录（优先于 NAIWA_DATA_DIR 与 storage.json 配置）",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="启动后不自动打开系统默认浏览器",
    )
    parser.add_argument(
        "--no-instance-lock",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    return parser.parse_args(argv)


def _create_server_compat(
    *,
    host: str,
    port: int,
    repo_root: Path,
    data_dir: Path,
    state_dir: Path,
):
    kwargs: dict[str, object] = {
        "host": host,
        "port": port,
        "repo_root": repo_root,
        "data_dir": data_dir,
    }
    target_fn = create_server
    side_eff = getattr(create_server, "side_effect", None)
    if callable(side_eff):
        target_fn = side_eff
    try:
        sig = inspect.signature(target_fn)
        if "state_dir" in sig.parameters:
            kwargs["state_dir"] = state_dir
    except (TypeError, ValueError):
        pass
    return create_server(**kwargs)  # type: ignore[arg-type]


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.port is not None and (args.port < 0 or args.port > 65535):
        print("端口号必须在 0 到 65535 之间。", file=sys.stderr, flush=True)
        return 2

    repo_root = get_resource_root(Path(__file__))
    app_dir = get_app_dir(repo_root)
    state_root = get_app_state_root(repo_root, app_dir=app_dir)

    # Load .env candidates BEFORE resolving works_dir so `%LOCALAPPDATA%\NaiwaStudio\.env` can set NAIWA_DATA_DIR.
    for env_path in get_dotenv_candidates(repo_root, state_root=state_root, app_dir=app_dir):
        load_dotenv(env_path)

    dir_info = resolve_works_dir_info(
        repo_root,
        cli_data_dir=args.data_dir,
        state_root=state_root,
        app_dir=app_dir,
    )
    works_dir: Path = dir_info["works_dir"]

    try:
        requested_port = resolve_port(args.port, default_port=8765)
    except ValueError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 2
    assert requested_port is not None

    if dir_info["source"] == "pointer" and dir_info["pointer_missing"]:
        print(
            f"无法打开已配置的作品库目录（目录不存在或所在磁盘未连接）：{works_dir}\n"
            "请检查外置硬盘/网盘是否已连接，或使用 --data-dir 指定新的作品库目录。",
            file=sys.stderr,
            flush=True,
        )
        return 1

    ok_state, state_err = probe_dir_writable(state_root, create=True)
    if not ok_state:
        print(
            f"应用配置与日志目录不可写入（{state_root}）：{state_err}",
            file=sys.stderr,
            flush=True,
        )
        return 1

    ok_works, works_err = probe_dir_writable(works_dir, create=(dir_info["source"] != "pointer"))
    if not ok_works:
        print(
            f"作品库数据目录不可写入（{works_dir}）：{works_err}",
            file=sys.stderr,
            flush=True,
        )
        return 1

    instance_lock: SingleInstanceLock | None = None
    if not args.no_instance_lock:
        instance_lock = SingleInstanceLock(works_dir)
        try:
            acquired = instance_lock.acquire()
        except OSError as exc:
            print(f"无法锁定作品库目录（{works_dir}）：{exc}", file=sys.stderr, flush=True)
            return 1
        if not acquired:
            print(
                f"已有另一份 Naiwa Studio 正在使用同一作品库目录（{works_dir}），"
                "请先关闭已打开的实例，或通过 --data-dir 使用其他作品库目录。",
                file=sys.stderr,
                flush=True,
            )
            return 1

    server = None
    timer: threading.Timer | None = None
    try:
        try:
            server = _create_server_compat(
                host="127.0.0.1",
                port=requested_port,
                repo_root=repo_root,
                data_dir=works_dir,
                state_dir=state_root,
            )
        except OSError as exc:
            if _is_port_bind_error(exc):
                print(
                    f"无法在 127.0.0.1:{requested_port} 启动服务（端口可能已被另一份 Naiwa Studio 或其他程序占用）：{exc}",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                print(
                    f"无法初始化作品库存储目录（{works_dir}），请检查磁盘空间与写入权限：{exc}",
                    file=sys.stderr,
                    flush=True,
                )
            return 1

        actual_port = server.server_address[1]
        url = f"http://127.0.0.1:{actual_port}"
        print(f"Naiwa Studio ready at {url}", flush=True)

        if not args.no_browser:
            timer = threading.Timer(0.3, _open_browser_safe, args=[url])
            timer.daemon = True
            timer.start()

        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    finally:
        if timer is not None:
            timer.cancel()
        if server is not None:
            try:
                server.shutdown_workers(timeout=3.0)
            except Exception:
                pass
            server.server_close()
        if instance_lock is not None:
            instance_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
