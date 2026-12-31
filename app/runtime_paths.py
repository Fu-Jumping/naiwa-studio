"""Unified resource & persistent user-data path resolver for source and PyInstaller `.exe` modes."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller-packaged executable."""
    return bool(getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None))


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


def get_default_data_dir(repo_root: Path | None = None) -> Path:
    """Return persistent writable user data directory.

    - Explicit `NAIWA_DATA_DIR` environment variable always takes precedence.
    - In frozen `.exe` mode:
      * If `portable.flag` sits next to `NaiwaStudio.exe`, store data alongside the exe (`studio_data/`).
      * Otherwise store in Windows `%LOCALAPPDATA%\\NaiwaStudio\\studio_data` (or `~/NaiwaStudio/studio_data`)
        so upgrading the executable never loses user creations or settings.
    - In source repository mode: `<repo_root>/_local/studio_data` (strictly git-ignored).
    """
    env_dir = os.environ.get("NAIWA_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()

    if is_frozen():
        exe_dir = get_app_dir()
        if (exe_dir / "portable.flag").is_file():
            return (exe_dir / "studio_data").resolve()
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            return (Path(local_app) / "NaiwaStudio" / "studio_data").resolve()
        return (Path.home() / "NaiwaStudio" / "studio_data").resolve()

    base = (repo_root or get_resource_root()).resolve()
    return (base / "_local" / "studio_data").resolve()


def get_dotenv_candidates(repo_root: Path | None = None, data_dir: Path | None = None) -> list[Path]:
    """Ordered `.env` search paths (first existing values win without overriding real env vars)."""
    candidates: list[Path] = []
    app_dir = get_app_dir(repo_root)
    candidates.append(app_dir / ".env")
    if is_frozen():
        dd = (data_dir or get_default_data_dir(repo_root)).resolve()
        parent_env = dd.parent / ".env"
        if parent_env not in candidates:
            candidates.append(parent_env)
    return candidates
