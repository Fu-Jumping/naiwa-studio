"""Unified resource, app-state, works-dir pointer, single-instance lock & safe export filename resolver."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.fs_utils import atomic_write_text

_log = logging.getLogger("naiwa.paths")

STORAGE_POINTER_FILENAME = "storage.json"
VALID_FOLDER_LAYOUTS = frozenset({"flat", "monthly"})
VALID_NAMING_PRESETS = frozenset({"id", "date_char_id", "date_char_style_title_id", "custom"})
_MAX_RECENT_WORKS_DIRS = 5

_ERROR_ALREADY_EXISTS = 183
_ERROR_ACCESS_DENIED = 5

_EXTENDED_LOCAL_PATH_RE = re.compile(r"^\\\\\?\\[A-Za-z]:(?:[\\/]|$)")
_EXTENDED_UNC_PATH_RE = re.compile(r"^(?:\\\\|//)\?[\\/]unc(?:[\\/]|$)", re.IGNORECASE)

_WIN_RESERVED_DEVICE_NAMES: frozenset[str] = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"com{i}" for i in range(0, 10)}
    | {f"lpt{i}" for i in range(0, 10)}
)
_ILLEGAL_FILENAME_CHARS = frozenset('<>:"/\\|?*#?%')
_ALLOWED_TEMPLATE_TOKENS = frozenset({"date", "time", "char", "style", "title", "caption", "id"})
_TEMPLATE_TOKEN_RE = re.compile(r"\{([^{}]*)\}")


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller-packaged executable."""
    return bool(getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None))


def safe_home_dir() -> Path | None:
    """Return the user's home directory, or None when `Path.home()` cannot be resolved."""
    try:
        home = Path.home()
        if str(home).strip():
            return home.resolve()
    except (RuntimeError, OSError):
        pass
    for env_key in ("USERPROFILE", "HOME"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            try:
                return Path(raw).resolve()
            except OSError:
                continue
    return None


def strip_path_quotes(raw: str | Path | None) -> str:
    """Trim whitespace and matching surrounding single/double quotes."""
    s = str(raw or "").strip()
    while len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    return s


def is_extended_local_path(raw: str) -> bool:
    """Return True for Windows local extended-length paths (`\\\\?\\C:\\...`), False for `\\\\?\\UNC\\...`."""
    s = strip_path_quotes(raw)
    if not s or _EXTENDED_UNC_PATH_RE.match(s):
        return False
    return bool(_EXTENDED_LOCAL_PATH_RE.match(s))


def is_unc_path(raw: str) -> bool:
    """Return True for network UNC paths (`\\\\server\\share`, `//server/share`, `\\\\?\\UNC\\...`)."""
    s = strip_path_quotes(raw)
    if not s:
        return False
    if _EXTENDED_UNC_PATH_RE.match(s):
        return True
    if is_extended_local_path(s):
        return False
    if s.startswith("\\\\"):
        return True
    if s.startswith("//") and not s.startswith("///"):
        return True
    return False


def get_resource_root(fallback_file: Path | None = None) -> Path:
    """Directory containing bundled read-only `presets/`, `assets/`, and `app/web/`."""
    if is_frozen():
        return Path(sys._MEIPASS).resolve()  # type: ignore[attr-defined]
    if fallback_file is not None:
        p = fallback_file.resolve()
        return p.parent if p.is_file() else p
    return Path(__file__).resolve().parent.parent


def get_app_dir(fallback_file: Path | None = None) -> Path:
    """Directory where the executable (frozen) or repository root (source) lives."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return get_resource_root(fallback_file)


def is_portable_mode(repo_root: Path | None = None, *, app_dir: Path | None = None) -> bool:
    """Return True when running as a frozen executable with `portable.flag` next to the exe."""
    if not is_frozen():
        return False
    eff_app_dir = (app_dir or get_app_dir(repo_root)).resolve()
    try:
        return (eff_app_dir / "portable.flag").is_file()
    except OSError:
        return False


def get_app_state_root(repo_root: Path | None = None, *, app_dir: Path | None = None) -> Path:
    """Return fixed local app-state root (`storage.json`, `settings.json`, `logs/`, `webview_cache/`, `tools/`)."""
    if is_frozen():
        eff_app_dir = (app_dir or get_app_dir(repo_root)).resolve()
        if is_portable_mode(repo_root, app_dir=eff_app_dir):
            return (eff_app_dir / "studio_local").resolve()
        local_app = strip_path_quotes(os.environ.get("LOCALAPPDATA", ""))
        if local_app:
            return (Path(local_app) / "NaiwaStudio").resolve()
        home = safe_home_dir()
        if home is not None:
            return (home / "AppData" / "Local" / "NaiwaStudio").resolve()
        base = (repo_root or get_resource_root()).resolve()
        return (base / "_local" / "NaiwaStudio").resolve()

    base = (repo_root or get_resource_root()).resolve()
    return (base / "_local" / "studio_state").resolve()


def get_storage_pointer_path(state_root: Path) -> Path:
    """Return the path to `<state_root>/storage.json`."""
    return Path(state_root).resolve() / STORAGE_POINTER_FILENAME


def _expand_user_safe(raw_path: str) -> Path:
    s = strip_path_quotes(raw_path)
    if s == "~" or s.startswith(("~/", "~\\")):
        home = safe_home_dir()
        if home is not None:
            rest = s[2:] if len(s) > 2 else ""
            return home / rest if rest else home
    return Path(s)


def _resolve_configured_path(raw: str, base_dir: Path) -> Path:
    p = _expand_user_safe(raw)
    if not p.is_absolute():
        return (base_dir / p).resolve()
    return p.resolve()


def _to_portable_relative_if_inside(raw_path: str, app_dir: Path) -> str:
    clean = strip_path_quotes(raw_path)
    if not clean:
        return ""
    if is_unc_path(clean):
        return clean
    try:
        p = _expand_user_safe(clean)
        if not p.is_absolute():
            return p.as_posix()
        resolved = p.resolve()
        app_resolved = app_dir.resolve()
        if resolved.is_relative_to(app_resolved):
            rel = resolved.relative_to(app_resolved)
            return rel.as_posix() if str(rel) not in ("", ".") else "."
        return str(resolved)
    except OSError:
        return clean


def _resolve_pointer_entry_on_load(raw_path: str, app_dir: Path) -> str:
    clean = strip_path_quotes(raw_path)
    if not clean:
        return ""
    if is_unc_path(clean):
        return clean
    try:
        p = _expand_user_safe(clean)
        if not p.is_absolute():
            return str((app_dir / p).resolve())
        if p.exists():
            return str(p.resolve())
        return str(p)
    except OSError:
        return clean


def read_storage_pointer(state_root: Path, *, app_dir: Path | None = None) -> dict[str, Any]:
    """Read and normalize `<state_root>/storage.json`, resolving portable relative paths against `app_dir`."""
    ptr_path = get_storage_pointer_path(state_root)
    try:
        if not ptr_path.is_file():
            return {}
        raw_text = ptr_path.read_text(encoding="utf-8-sig")
        data = json.loads(raw_text)
    except (OSError, ValueError) as exc:
        _log.warning("读取存储指针 %s 失败，已忽略：%s", ptr_path.name, exc)
        return {}

    if not isinstance(data, dict):
        return {}

    eff_app_dir = (app_dir or get_app_dir()).resolve()
    out: dict[str, Any] = {
        "schema_version": int(data.get("schema_version") or 1),
    }

    raw_works = data.get("works_dir")
    if isinstance(raw_works, str) and strip_path_quotes(raw_works):
        out["works_dir"] = _resolve_pointer_entry_on_load(raw_works, eff_app_dir)

    raw_recent = data.get("recent_works_dirs")
    if isinstance(raw_recent, list):
        recents: list[str] = []
        seen: set[str] = set()
        for entry in raw_recent:
            if not isinstance(entry, str):
                continue
            resolved_entry = _resolve_pointer_entry_on_load(entry, eff_app_dir)
            if not resolved_entry:
                continue
            key = resolved_entry.lower() if os.name == "nt" else resolved_entry
            if key in seen:
                continue
            seen.add(key)
            recents.append(resolved_entry)
            if len(recents) >= _MAX_RECENT_WORKS_DIRS:
                break
        out["recent_works_dirs"] = recents

    raw_export = data.get("export_dir")
    if isinstance(raw_export, str) and strip_path_quotes(raw_export):
        out["export_dir"] = _resolve_pointer_entry_on_load(raw_export, eff_app_dir)

    if isinstance(data.get("ask_save_as"), bool):
        out["ask_save_as"] = data["ask_save_as"]

    layout = data.get("folder_layout")
    if isinstance(layout, str) and layout in VALID_FOLDER_LAYOUTS:
        out["folder_layout"] = layout

    preset = data.get("naming_preset")
    if isinstance(preset, str) and preset in VALID_NAMING_PRESETS:
        out["naming_preset"] = preset

    custom_tpl = data.get("custom_naming_template")
    if isinstance(custom_tpl, str):
        out["custom_naming_template"] = custom_tpl.strip()[:120]

    updated_at = data.get("updated_at")
    if isinstance(updated_at, str) and updated_at.strip():
        out["updated_at"] = updated_at.strip()

    return out


def write_storage_pointer(
    state_root: Path,
    payload: dict[str, Any],
    *,
    app_dir: Path | None = None,
) -> Path:
    """Atomically write `<state_root>/storage.json`, converting in-app paths to relative in portable mode."""
    if not isinstance(payload, dict):
        raise ValueError("storage pointer payload must be a dict")

    eff_state_root = Path(state_root).resolve()
    eff_app_dir = (app_dir or get_app_dir()).resolve()
    portable = is_portable_mode(app_dir=eff_app_dir)

    def _encode_path_val(raw_val: Any) -> str:
        if not isinstance(raw_val, (str, Path)):
            return ""
        clean = strip_path_quotes(raw_val)
        if not clean:
            return ""
        return _to_portable_relative_if_inside(clean, eff_app_dir) if portable else clean

    out: dict[str, Any] = {
        "schema_version": 1,
    }

    if "works_dir" in payload:
        encoded_works = _encode_path_val(payload.get("works_dir"))
        if encoded_works:
            out["works_dir"] = encoded_works

    raw_recent = payload.get("recent_works_dirs")
    if isinstance(raw_recent, (list, tuple)):
        recents: list[str] = []
        seen: set[str] = set()
        for entry in raw_recent:
            enc = _encode_path_val(entry)
            if not enc:
                continue
            key = enc.lower() if os.name == "nt" else enc
            if key in seen:
                continue
            seen.add(key)
            recents.append(enc)
            if len(recents) >= _MAX_RECENT_WORKS_DIRS:
                break
        out["recent_works_dirs"] = recents

    if "export_dir" in payload:
        out["export_dir"] = _encode_path_val(payload.get("export_dir"))

    if "ask_save_as" in payload:
        out["ask_save_as"] = bool(payload.get("ask_save_as"))

    layout = payload.get("folder_layout")
    if isinstance(layout, str) and layout in VALID_FOLDER_LAYOUTS:
        out["folder_layout"] = layout
    elif "folder_layout" in payload:
        out["folder_layout"] = "flat"

    preset = payload.get("naming_preset")
    if isinstance(preset, str) and preset in VALID_NAMING_PRESETS:
        out["naming_preset"] = preset
    elif "naming_preset" in payload:
        out["naming_preset"] = "date_char_id"

    if "custom_naming_template" in payload:
        raw_tpl = payload.get("custom_naming_template")
        out["custom_naming_template"] = str(raw_tpl).strip()[:120] if isinstance(raw_tpl, str) else ""

    raw_updated = payload.get("updated_at")
    if isinstance(raw_updated, str) and raw_updated.strip():
        out["updated_at"] = raw_updated.strip()
    else:
        out["updated_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    ptr_path = get_storage_pointer_path(eff_state_root)
    serialized = json.dumps(out, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(ptr_path, serialized, encoding="utf-8", fsync=True)
    return ptr_path


def resolve_works_dir_info(
    repo_root: Path | None = None,
    *,
    cli_data_dir: str | None = None,
    state_root: Path | None = None,
    app_dir: Path | None = None,
) -> dict[str, Any]:
    """Resolve the active works directory using deterministic precedence:

    1. `cli_data_dir` (`--data-dir`)
    2. `NAIWA_DATA_DIR` environment variable
    3. `<state_root>/storage.json["works_dir"]`
    4. Mode default (portable `<exe_dir>/studio_data`, frozen `%LOCALAPPDATA%/NaiwaStudio/studio_data`,
       or source `<repo>/_local/studio_data`).
    """
    eff_repo = (repo_root or get_resource_root()).resolve()
    eff_app_dir = (app_dir or get_app_dir(eff_repo)).resolve()
    eff_state_root = (state_root or get_app_state_root(eff_repo, app_dir=eff_app_dir)).resolve()

    clean_cli = strip_path_quotes(cli_data_dir)
    if clean_cli:
        works_dir = _resolve_configured_path(clean_cli, eff_app_dir)
        return {
            "works_dir": works_dir,
            "state_root": eff_state_root,
            "source": "cli",
            "managed_by_env": True,
            "pointer_missing": False,
            "configured_raw": clean_cli,
        }

    clean_env = strip_path_quotes(os.environ.get("NAIWA_DATA_DIR", ""))
    if clean_env:
        works_dir = _resolve_configured_path(clean_env, eff_app_dir)
        return {
            "works_dir": works_dir,
            "state_root": eff_state_root,
            "source": "env",
            "managed_by_env": True,
            "pointer_missing": False,
            "configured_raw": clean_env,
        }

    pointer = read_storage_pointer(eff_state_root, app_dir=eff_app_dir)
    raw_ptr = strip_path_quotes(pointer.get("works_dir", ""))
    if raw_ptr:
        works_dir = _resolve_configured_path(raw_ptr, eff_app_dir)
        try:
            exists = works_dir.is_dir()
        except OSError:
            exists = False
        return {
            "works_dir": works_dir,
            "state_root": eff_state_root,
            "source": "pointer",
            "managed_by_env": False,
            "pointer_missing": not exists,
            "configured_raw": raw_ptr,
        }

    if is_frozen():
        if is_portable_mode(eff_repo, app_dir=eff_app_dir):
            works_dir = (eff_app_dir / "studio_data").resolve()
            source = "portable"
        else:
            local_app = strip_path_quotes(os.environ.get("LOCALAPPDATA", ""))
            if local_app:
                works_dir = (Path(local_app) / "NaiwaStudio" / "studio_data").resolve()
            else:
                home = safe_home_dir()
                if home is not None:
                    works_dir = (home / "NaiwaStudio" / "studio_data").resolve()
                else:
                    works_dir = (eff_state_root / "studio_data").resolve()
            source = "default"
    else:
        works_dir = (eff_repo / "_local" / "studio_data").resolve()
        source = "default"

    return {
        "works_dir": works_dir,
        "state_root": eff_state_root,
        "source": source,
        "managed_by_env": False,
        "pointer_missing": False,
        "configured_raw": "",
    }


def get_default_data_dir(
    repo_root: Path | None = None,
    *,
    state_root: Path | None = None,
    cli_data_dir: str | None = None,
) -> Path:
    """Return persistent writable user works directory."""
    info = resolve_works_dir_info(
        repo_root,
        cli_data_dir=cli_data_dir,
        state_root=state_root,
    )
    return info["works_dir"]


def get_dotenv_candidates(
    repo_root: Path | None = None,
    data_dir: Path | None = None,
    *,
    state_root: Path | None = None,
    app_dir: Path | None = None,
) -> list[Path]:
    """Ordered `.env` search paths (first existing values win without overriding real env vars).

    Strictly limited to `[app_dir / ".env"]` plus (when frozen and non-portable) `[state_root / ".env"]`.
    Never probes `data_dir.parent / ".env"` (`data_dir` is accepted only for backward call-signature compatibility).
    """
    _ = data_dir  # intentionally ignored (B-01 security fix)
    eff_app_dir = (app_dir or get_app_dir(repo_root)).resolve()
    candidates: list[Path] = [eff_app_dir / ".env"]
    if is_frozen() and not is_portable_mode(repo_root, app_dir=eff_app_dir):
        eff_state_root = (state_root or get_app_state_root(repo_root, app_dir=eff_app_dir)).resolve()
        state_env = eff_state_root / ".env"
        if state_env not in candidates:
            candidates.append(state_env)
    return candidates


def instance_mutex_name(data_dir: Path) -> str:
    """Compute canonical Win32 mutex name shared by `start.py` and `desktop.py` for a given works dir."""
    canonical = str(Path(data_dir).resolve()).lower().encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return f"Local\\NaiwaStudio_{digest}"


class SingleInstanceLock:
    """Per-data_dir single-instance lock (Win32 CreateMutexW on Windows, flock/msvcrt elsewhere)."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.name = instance_mutex_name(self.data_dir)
        self._win_handle: int = 0
        self._win_owned = False
        self._lock_fd: int | None = None
        self._acquired = False

    @property
    def is_acquired(self) -> bool:
        return self._acquired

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

    def __enter__(self) -> SingleInstanceLock:
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def _is_win_reserved_stem(stem: str) -> bool:
    base = stem.split(".", 1)[0].rstrip(" .").casefold()
    return base in _WIN_RESERVED_DEVICE_NAMES


def sanitize_filename_stem(raw: str, *, max_len: int = 64) -> str:
    """Sanitize a filename stem for safe cross-platform / Windows storage and export."""
    limit = max(1, int(max_len))
    norm = unicodedata.normalize("NFC", str(raw or ""))
    chars: list[str] = []
    for ch in norm:
        code = ord(ch)
        if code < 0x20 or code == 0x7F:
            continue
        if unicodedata.category(ch) == "Cf":
            continue
        if ch in _ILLEGAL_FILENAME_CHARS:
            chars.append("_")
            continue
        if ch.isspace():
            chars.append("_")
            continue
        chars.append(ch)
    cleaned = "".join(chars)
    cleaned = re.sub(r"_+", "_", cleaned)
    cleaned = cleaned.strip(" ._")
    if not cleaned:
        return ""
    if _is_win_reserved_stem(cleaned):
        cleaned = f"naiwa_{cleaned}"
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip(" ._")
    if cleaned and _is_win_reserved_stem(cleaned):
        prefix = "naiwa_"
        cleaned = f"{prefix}{cleaned[: max(1, limit - len(prefix))]}".rstrip(" ._")
    return cleaned


def _sanitize_variant_suffix(raw_suffix: str) -> str:
    clean = str(raw_suffix or "").strip()
    if not clean:
        return ""
    low = clean.lstrip("-_").lower()
    if low in ("orig", "cap"):
        return f"-{low}"
    san = sanitize_filename_stem(low, max_len=12)
    return f"-{san}" if san else ""


def build_work_export_filename(
    *,
    work_id: str,
    ext: str,
    preset: str = "date_char_id",
    custom_template: str = "",
    date_str: str = "",
    time_str: str = "",
    char_name: str = "",
    style_name: str = "",
    title: str = "",
    caption: str = "",
    variant_suffix: str = "",
) -> str:
    """Build a Windows-safe readable export filename using preset or allowlisted custom template."""
    raw_ext = str(ext or "").strip().lstrip(".").lower()
    clean_ext = re.sub(r"[^a-z0-9]", "", raw_ext)[:10] or "png"

    id_clean = re.sub(r"[^A-Za-z0-9_-]", "", str(work_id or "").strip())
    short_id = (id_clean[-8:] if len(id_clean) > 8 else id_clean) or "work"
    short_id = sanitize_filename_stem(short_id, max_len=16) or "work"

    suffix = _sanitize_variant_suffix(variant_suffix)
    token_values = {
        "date": sanitize_filename_stem(date_str, max_len=16),
        "time": sanitize_filename_stem(time_str, max_len=16),
        "char": sanitize_filename_stem(char_name, max_len=16),
        "style": sanitize_filename_stem(style_name, max_len=16),
        "title": sanitize_filename_stem(title, max_len=24),
        "caption": sanitize_filename_stem(caption, max_len=24),
        "id": short_id,
    }

    eff_preset = preset if preset in VALID_NAMING_PRESETS else "date_char_id"
    if eff_preset == "id":
        raw_stem = f"naiwa_{short_id}"
    elif eff_preset == "date_char_id":
        parts = [token_values["date"], token_values["char"], token_values["id"]]
        raw_stem = "_".join(p for p in parts if p)
    elif eff_preset == "date_char_style_title_id":
        parts = [
            token_values["date"],
            token_values["char"],
            token_values["style"],
            token_values["title"],
            token_values["id"],
        ]
        raw_stem = "_".join(p for p in parts if p)
    else:  # custom
        tpl = str(custom_template or "").strip()
        if not tpl:
            parts = [token_values["date"], token_values["char"], token_values["id"]]
            raw_stem = "_".join(p for p in parts if p)
        else:
            def _sub_token(match: re.Match[str]) -> str:
                key = match.group(1).strip().lower()
                return token_values[key] if key in _ALLOWED_TEMPLATE_TOKENS else ""

            raw_stem = _TEMPLATE_TOKEN_RE.sub(_sub_token, tpl)

    max_base = max(1, 64 - len(suffix))
    stem = sanitize_filename_stem(raw_stem, max_len=max_base)
    if not stem:
        stem = sanitize_filename_stem(f"naiwa_{short_id}", max_len=max_base) or "naiwa_work"
    return f"{stem}{suffix}.{clean_ext}"
