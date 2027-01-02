"""Hardware, local engine (`qil.exe doctor`), cloud connectivity & setup manager for Naiwa Studio."""

from __future__ import annotations

import codecs
import csv
import ctypes
import hashlib
import inspect
import json
import logging
import math
import os
import platform
import re
import shutil
import string
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import requests

from app.process_registry import get_global_process_registry, terminate_process_tree
from app.runtime_paths import get_app_dir, get_default_data_dir

_log = logging.getLogger("naiwa.setup")
_INSTALL_BUSY_ERROR = "已有本地组件安装任务正在运行，请等待完成或先取消"

KNOWN_QIL_CANDIDATES: tuple[str, ...] = (
    r"C:\Program Files\qwen-image-local\qil.exe",
)

KNOWN_MODEL_DIRS: tuple[str, ...] = (
    r"D:\qwen-image-local\models",
    r"E:\qwen-image-local\models",
)

ALLOWED_QIL_NAMES = {"qil", "qil.exe"}
ALLOWED_SDCPP_NAMES = {"sd-cli", "sd-cli.exe"}
VALID_LOCAL_BACKEND_MODES = {"auto", "qil", "sdcpp"}
VALID_LOCAL_LORA_MODES = {"auto", "off"}
VALID_SDCPP_VRAM_OPTIONS = {"auto", "3.5", "4", "5", "6", "8"}
MAX_LORA_FILE_BYTES = 512 * 1024 * 1024  # 512 MB upper bound for character LoRA safetensors
_MAX_SAFETENSORS_HEADER_BYTES = 64 * 1024 * 1024
_UNSAFE_LORA_STEM_CHARS = frozenset(':/\\<>"|?*\r\n\t\x00')
DRIVE_FIXED = 3
DRIVE_REMOTE = 4

SDCPP_RELEASE_TAG = "master-1307-0a45f1e"
SDCPP_WIN_VULKAN_ZIP_URL = (
    "https://github.com/leejet/stable-diffusion.cpp/releases/download/"
    "master-1307-0a45f1e/sd-master-0a45f1e-bin-win-vulkan-x64.zip"
)
SDCPP_WIN_VULKAN_ZIP_BYTES = 32_977_078
# Optional verified SHA-256 pins (leave empty until upstream release digests are verified & pinned by maintainer)
SDCPP_WIN_VULKAN_ZIP_SHA256 = ""
FFMPEG_WIN_LGPL_ZIP_URL = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-lgpl.zip"
)
FFMPEG_WIN_LGPL_CHECKSUMS_URL = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/checksums.sha256"
)
FFMPEG_WIN_LGPL_ZIP_NAME = "ffmpeg-master-latest-win64-lgpl.zip"
FFMPEG_WIN_LGPL_ZIP_BYTES = 0
_MAX_FFMPEG_ZIP_ENTRIES = 2000
_MAX_FFMPEG_ZIP_FILE_BYTES = 250 * 1024 * 1024
_MAX_FFMPEG_ZIP_TOTAL_BYTES = 400 * 1024 * 1024
_MAX_FFMPEG_ZIP_RATIO = 40.0
HF_MIRROR_BASE = "https://hf-mirror.com"
HF_OFFICIAL_BASE = "https://huggingface.co"
SDCPP_MODEL_REPO = "Comfy-Org/Qwen-Image-2.1"
SDCPP_MODEL_FILES: dict[str, dict[str, Any]] = {
    "dit_turbo": {
        "rel": "diffusion_models/qwen_image_2.1_turbo_int8_convrot.safetensors",
        "filename": "qwen_image_2.1_turbo_int8_convrot.safetensors",
        "expected_bytes": 7_256_787_829,
        "label": "Turbo 8步主模型 (int8_convrot, 6.76 GB)",
    },
    "dit_base": {
        "rel": "diffusion_models/qwen_image_2.1_int8_convrot.safetensors",
        "filename": "qwen_image_2.1_int8_convrot.safetensors",
        "expected_bytes": 7_256_783_064,
        "label": "标准精绘主模型 (int8_convrot, 6.76 GB)",
    },
    "llm": {
        "rel": "text_encoders/qwen3vl_8b_w4a8.safetensors",
        "filename": "qwen3vl_8b_w4a8.safetensors",
        "expected_bytes": 6_312_105_364,
        "label": "视觉语言编码器 (Qwen3-VL w4a8, 5.88 GB)",
    },
    "vae": {
        "rel": "vae/qwen_image_2.1_vae_bf16.safetensors",
        "filename": "qwen_image_2.1_vae_bf16.safetensors",
        "expected_bytes": 675_509_688,
        "label": "图像解码器 (VAE bf16, 0.63 GB)",
    },
}

_VIRTUAL_GPU_TOKENS: tuple[str, ...] = (
    "microsoft basic",
    "rdpdd",
    "virtual",
    "parsec",
    "spacedesk",
    "citrix",
    "oray",
    "idd",
    "gameviewer",
    "sunshine",
    "vmware",
    "hyper-v",
)

_CHECKLIST_RE = re.compile(r"^\s*\[(x| )\]\s+(.+?)\s*$", re.IGNORECASE)

if os.name == "nt":
    import ctypes.wintypes as _wt

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _PEEK_NAMED_PIPE = _kernel32.PeekNamedPipe
    _PEEK_NAMED_PIPE.argtypes = [
        _wt.HANDLE,
        ctypes.c_void_p,
        _wt.DWORD,
        ctypes.POINTER(_wt.DWORD),
        ctypes.POINTER(_wt.DWORD),
        ctypes.POINTER(_wt.DWORD),
    ]
    _PEEK_NAMED_PIPE.restype = _wt.BOOL
else:
    _PEEK_NAMED_PIPE = None


def _win_drive_type(root: str) -> int | None:
    if platform.system() != "Windows":
        return None
    try:
        return int(ctypes.windll.kernel32.GetDriveTypeW(root))  # type: ignore[attr-defined]
    except Exception:
        return None


def _drive_root_exists(root: str) -> bool:
    try:
        return Path(root).exists()
    except OSError:
        return False


def _is_link_or_junction(path: Path) -> bool:
    s = str(path)
    try:
        if os.path.islink(s) or path.is_symlink():
            return True
    except OSError:
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        try:
            if isjunction(s):
                return True
        except OSError:
            return True
    return False


def _has_junction_or_unc_ancestor(path: Path) -> bool:
    cur = path
    for _ in range(64):
        s = str(cur)
        if s.startswith(("\\\\", "//")):
            return True
        if _is_link_or_junction(cur):
            return True
        if cur.parent == cur:
            return False
        cur = cur.parent
    return True


def normalize_qil_path_input(raw_path: str | Path | None) -> str:
    """Trim whitespace and strip surrounding quotes copied via Windows 'Copy as path'."""
    s = str(raw_path or "").strip()
    while len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    return s


def _describe_exe_path_error(
    raw_path: str | Path | None,
    allowed_names: set[str],
    label_zh: str,
    example_zh: str,
    exe_display: str,
) -> str | None:
    """Return a clear plain-Chinese reason if `raw_path` is invalid, or None if safe & valid."""
    raw = normalize_qil_path_input(raw_path)
    if not raw:
        return None
    if "\x00" in raw:
        return "路径包含非法空字符"
    if raw.startswith(("\\\\", "//")):
        return f"安全限制：不允许使用网络共享路径，请选择本机硬盘上的 {exe_display}"
    try:
        p = Path(raw)
        if not p.is_absolute() or p.drive.startswith("\\\\"):
            return f"请填写完整绝对路径（例如 {example_zh}）"
        if p.drive:
            dtype = _win_drive_type(f"{p.drive}\\")
            if dtype == DRIVE_REMOTE:
                return "安全限制：不支持网络映射盘上的可执行文件，请移至本机固定硬盘"
        if _has_junction_or_unc_ancestor(p):
            return "安全限制：路径不能经过目录联接或网络共享目录"
        if not p.exists():
            return "找不到该路径对应的文件，请确认位置是否正确"
        resolved = p.resolve(strict=True)
        resolved_str = str(resolved)
        if resolved_str.startswith(("\\\\", "//")) or resolved.drive.startswith("\\\\"):
            return f"安全限制：目标文件位于网络路径，请选择本机硬盘上的 {exe_display}"
        if resolved.drive:
            dtype = _win_drive_type(f"{resolved.drive}\\")
            if dtype == DRIVE_REMOTE:
                return "安全限制：不支持网络映射盘上的可执行文件，请移至本机固定硬盘"
        if resolved.is_dir():
            return f"填写的是文件夹路径，请指定到具体的 {exe_display} 文件"
        if not resolved.is_file():
            return "目标不是有效文件"
        if resolved.name.lower() not in allowed_names:
            stem = exe_display.replace(".exe", "")
            return f"出于安全限制，这里只能选择名为 {exe_display}（或 {stem}）的{label_zh}"
        if platform.system() != "Windows" and not os.access(resolved, os.X_OK):
            return f"该 {exe_display} 文件缺少可执行权限，请先执行 chmod +x"
        return None
    except OSError as exc:
        return f"无法访问该路径：{exc}"


def describe_qil_path_error(raw_path: str | Path | None) -> str | None:
    """Return a clear plain-Chinese reason if `raw_path` is invalid, or None if safe & valid."""
    return _describe_exe_path_error(
        raw_path,
        ALLOWED_QIL_NAMES,
        label_zh="本地千问程序",
        example_zh=r"D:\qwen-image-local\qil.exe",
        exe_display="qil.exe",
    )


def is_safe_qil_path(raw_path: str | Path) -> bool:
    clean = normalize_qil_path_input(raw_path)
    if not clean:
        return False
    return describe_qil_path_error(clean) is None


normalize_sdcpp_path_input = normalize_qil_path_input


def describe_sdcpp_path_error(raw_path: str | Path | None) -> str | None:
    """Return a clear plain-Chinese reason if `raw_path` is not a safe `sd-cli` executable."""
    return _describe_exe_path_error(
        raw_path,
        ALLOWED_SDCPP_NAMES,
        label_zh="低显存兼容生图程序",
        example_zh=r"D:\qwen-image-local\sdcpp\sd-cli.exe",
        exe_display="sd-cli.exe",
    )


def is_safe_sdcpp_path(raw_path: str | Path) -> bool:
    clean = normalize_sdcpp_path_input(raw_path)
    if not clean:
        return False
    return describe_sdcpp_path_error(clean) is None


def describe_models_dir_error(raw_dir: str | Path | None) -> str | None:
    clean = normalize_qil_path_input(raw_dir)
    if not clean:
        return None
    if not _is_safe_models_dir(clean):
        if _check_models_dir_safety(clean) == "not_dir":
            return "模型目录必须是文件夹路径，不能指向已有文件或位于文件下方"
        return "模型目录必须是本机固定硬盘上的绝对路径（不支持网络共享路径或目录联接）"
    return None


def _fdopen_safe(fd: int, mode: str, **kwargs: Any) -> Any:
    """Wrap `os.fdopen` and close the raw file descriptor if wrapping fails."""
    try:
        return os.fdopen(fd, mode, **kwargs)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def is_loopback_url(endpoint: str) -> bool:
    from app import cloud_http

    clean = (endpoint or "").strip()
    if not clean or "\x00" in clean:
        return False
    try:
        parsed = urllib.parse.urlparse(clean)
        _ = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme in ("http", "https")
        and cloud_http.is_loopback_host(clean)
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
    )


def find_qil_executable(custom_path: str | None = None, app_dir: Path | None = None) -> Path | None:
    candidates: list[str] = []
    norm_custom = normalize_qil_path_input(custom_path)
    if norm_custom:
        candidates.append(norm_custom)
    env_qil = normalize_qil_path_input(os.environ.get("NAIWA_QIL_PATH", ""))
    if env_qil:
        candidates.append(env_qil)

    if platform.system() == "Windows":
        for name in ("qil.exe", "qil"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    else:
        found = shutil.which("qil")
        if found:
            candidates.append(found)

    # Check app sibling folders (handy for portable packages!)
    base_app_dir = (app_dir or get_app_dir()).resolve()
    for rel in ("qil.exe", "qil/qil.exe", "qwen-image-local/qil.exe", "qwen-image-local/out/qil.exe"):
        candidates.append(str(base_app_dir / rel))

    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(str(Path(local_app) / "qwen-image-local" / "qil.exe"))
    user_home = os.environ.get("USERPROFILE", "").strip()
    if user_home:
        candidates.append(str(Path(user_home) / "qwen-image-local" / "qil.exe"))
    candidates.extend(KNOWN_QIL_CANDIDATES)

    # Check standard fixed-drive top-level qwen-image-local installs (zero recursive crawl!)
    if platform.system() == "Windows":
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            dtype = _win_drive_type(root)
            if dtype is not None and dtype != DRIVE_FIXED:
                continue
            if not _drive_root_exists(root):
                continue
            candidates.append(f"{root}qwen-image-local\\qil.exe")
            candidates.append(f"{root}qwen-image-local\\out\\qil.exe")

    for raw in candidates:
        if is_safe_qil_path(raw):
            return Path(normalize_qil_path_input(raw)).resolve()
    return None


def find_sdcpp_executable(custom_path: str | None = None, app_dir: Path | None = None) -> Path | None:
    """Locate `sd-cli.exe` / `sd-cli` across explicit path, env, PATH, bundled app folder, and fixed drives."""
    candidates: list[str] = []
    norm_custom = normalize_sdcpp_path_input(custom_path)
    if norm_custom:
        candidates.append(norm_custom)
    env_sd = normalize_sdcpp_path_input(os.environ.get("NAIWA_SDCPP_PATH", ""))
    if env_sd:
        candidates.append(env_sd)

    if platform.system() == "Windows":
        for name in ("sd-cli.exe", "sd-cli"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    else:
        found = shutil.which("sd-cli")
        if found:
            candidates.append(found)

    base_app_dir = (app_dir or get_app_dir()).resolve()
    for rel in ("sdcpp/sd-cli.exe", "sd-cli.exe", "sdcpp/sd-cli", "sd-cli"):
        candidates.append(str(base_app_dir / rel))

    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(str(Path(local_app) / "NaiwaStudio" / "sdcpp" / "sd-cli.exe"))
        candidates.append(str(Path(local_app) / "qwen-image-local" / "sdcpp" / "sd-cli.exe"))
    user_home = os.environ.get("USERPROFILE", "").strip()
    if user_home:
        candidates.append(str(Path(user_home) / "qwen-image-local" / "sdcpp" / "sd-cli.exe"))

    if platform.system() == "Windows":
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            dtype = _win_drive_type(root)
            if dtype is not None and dtype != DRIVE_FIXED:
                continue
            if not _drive_root_exists(root):
                continue
            candidates.append(f"{root}qwen-image-local\\sdcpp\\sd-cli.exe")
            candidates.append(f"{root}naiwa-models\\sdcpp\\sd-cli.exe")

    for raw in candidates:
        if is_safe_sdcpp_path(raw):
            return Path(normalize_sdcpp_path_input(raw)).resolve()
    return None


def collect_sdcpp_model_search_dirs(
    custom_models_dir: str | None = None,
    qil_models_dir: str | None = None,
) -> list[Path]:
    """Build ordered, deduplicated list of existing local directories to search for Qwen-Image-2.1 weights."""
    raw_dirs: list[str] = []
    if custom_models_dir:
        raw_dirs.append(normalize_qil_path_input(custom_models_dir))
    env_dir = normalize_qil_path_input(os.environ.get("NAIWA_SDCPP_MODELS_DIR", ""))
    if env_dir:
        raw_dirs.append(env_dir)
    if qil_models_dir:
        raw_dirs.append(normalize_qil_path_input(qil_models_dir))
    raw_dirs.extend(KNOWN_MODEL_DIRS)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        raw_dirs.append(str(Path(local_app) / "NaiwaStudio" / "models"))
        raw_dirs.append(str(Path(local_app) / "qwen-image-local" / "models"))
    if platform.system() == "Windows":
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            dtype = _win_drive_type(root)
            if dtype is not None and dtype != DRIVE_FIXED:
                continue
            if not _drive_root_exists(root):
                continue
            raw_dirs.append(f"{root}qwen-image-local\\models")
            raw_dirs.append(f"{root}naiwa-models\\models")

    out: list[Path] = []
    seen: set[str] = set()
    for rd in raw_dirs:
        if not rd:
            continue
        try:
            p = Path(rd)
            if not p.is_dir():
                continue
            key = str(p.resolve()).lower()
            if key not in seen:
                seen.add(key)
                out.append(p.resolve())
        except OSError:
            continue
    return out


def _weight_file_complete(path: Path, spec: dict[str, Any]) -> bool:
    """Return True only when `path` is a regular file whose byte size matches `expected_bytes` (or >0 if unpinned)."""
    try:
        if not path.is_file():
            return False
        size = path.stat().st_size
    except OSError:
        return False
    exp = int(spec.get("expected_bytes") or 0)
    if exp > 0:
        return size == exp
    return size > 0


def _find_weight_in_dirs(search_dirs: list[Path], spec: dict[str, Any]) -> Path | None:
    rel = str(spec["rel"])
    fname = str(spec["filename"])
    for base in search_dirs:
        for cand in (base / rel, base / fname):
            try:
                if _weight_file_complete(cand, spec):
                    return cand.resolve()
            except OSError:
                continue
    return None


def inspect_sdcpp_models(search_dirs: list[Path | str]) -> dict[str, Any]:
    """Scan local folders for shared Qwen-Image-2.1 safetensors weights usable by `sd-cli.exe`."""
    dirs: list[Path] = []
    for d in search_dirs:
        if not d:
            continue
        try:
            p = Path(d)
            if p.is_dir():
                dirs.append(p.resolve())
        except OSError:
            continue

    found: dict[str, Path | None] = {
        key: _find_weight_in_dirs(dirs, spec) for key, spec in SDCPP_MODEL_FILES.items()
    }
    has_turbo = found["dit_turbo"] is not None
    has_base = found["dit_base"] is not None
    has_dit = has_turbo or has_base
    has_llm = found["llm"] is not None
    has_vae = found["vae"] is not None

    dit_item_label = (
        SDCPP_MODEL_FILES["dit_turbo"]["label"]
        if has_turbo or not has_base
        else SDCPP_MODEL_FILES["dit_base"]["label"]
    )
    checklist = [
        {"label": dit_item_label, "ok": has_dit},
        {"label": SDCPP_MODEL_FILES["llm"]["label"], "ok": has_llm},
        {"label": SDCPP_MODEL_FILES["vae"]["label"], "ok": has_vae},
    ]
    missing_items = [it["label"] for it in checklist if not it["ok"]]
    missing_bytes = 0
    if not has_dit:
        missing_bytes += int(SDCPP_MODEL_FILES["dit_turbo"]["expected_bytes"])
    if not has_llm:
        missing_bytes += int(SDCPP_MODEL_FILES["llm"]["expected_bytes"])
    if not has_vae:
        missing_bytes += int(SDCPP_MODEL_FILES["vae"]["expected_bytes"])

    primary_dir = ""
    for k in ("dit_turbo", "dit_base", "llm", "vae"):
        p = found[k]
        if p is not None:
            # Prefer parent of subfolder (e.g. models/diffusion_models/x -> models)
            if p.parent.name in ("diffusion_models", "text_encoders", "vae"):
                primary_dir = str(p.parent.parent)
            else:
                primary_dir = str(p.parent)
            break

    installed_count = sum(1 for it in checklist if it["ok"])
    ready = has_dit and has_llm and has_vae
    return {
        "ready": ready,
        "has_turbo": has_turbo,
        "has_base": has_base,
        "dit_turbo_path": str(found["dit_turbo"]) if found["dit_turbo"] else "",
        "dit_base_path": str(found["dit_base"]) if found["dit_base"] else "",
        "llm_path": str(found["llm"]) if found["llm"] else "",
        "vae_path": str(found["vae"]) if found["vae"] else "",
        "models_dir": primary_dir,
        "installed_count": installed_count,
        "total_count": 3,
        "missing_items": missing_items,
        "checklist": checklist,
        "download_text": f"{missing_bytes / (1024**3):.1f} GB" if missing_bytes > 0 else "",
    }


def _is_safe_lora_filename(name: str) -> bool:
    clean = str(name or "").strip()
    if not clean or len(clean.encode("utf-8")) > 180 or "/" in clean or "\\" in clean or ".." in clean:
        return False
    if any(ch in _UNSAFE_LORA_STEM_CHARS or ord(ch) < 0x20 for ch in clean):
        return False
    if _is_unsafe_win_filename(clean):
        return False
    if not clean.lower().endswith(".safetensors"):
        return False
    stem = clean[: -len(".safetensors")]
    return bool(stem.strip())


def sanitize_lora_filename(raw_name: str) -> str:
    """Produce a safe `.safetensors` filename with zero path separators or sd-cli `<lora:...>` delimiters."""
    base = re.split(r"[\\/]", str(raw_name or ""))[-1].strip()
    if not base.lower().endswith(".safetensors"):
        raise ValueError("补丁文件必须是 .safetensors 格式")
    stem = base[: -len(".safetensors")].strip()
    cleaned_chars = [
        "_" if (ch in _UNSAFE_LORA_STEM_CHARS or ord(ch) < 0x20) else ch
        for ch in stem
    ]
    safe_stem = "".join(cleaned_chars).strip(" .")[:140]
    while safe_stem and len(f"{safe_stem}.safetensors".encode("utf-8")) > 180:
        safe_stem = safe_stem[:-1].rstrip(" .")
    if not safe_stem or ".." in safe_stem:
        raise ValueError("补丁文件名不合法，请使用英文字母、数字、下划线或连字符命名")
    candidate = f"{safe_stem}.safetensors"
    if not _is_safe_lora_filename(candidate):
        raise ValueError("补丁文件名包含系统保留名称或非法字符，请重命名后重试")
    return candidate


def is_valid_safetensors_file(path: Path) -> bool:
    """Fast header validation confirming a real `.safetensors` archive (8-byte LE header length + JSON object)."""
    try:
        if _is_link_or_junction(path) or not path.is_file():
            return False
        st = path.stat()
        if st.st_size < 16 or st.st_size > MAX_LORA_FILE_BYTES:
            return False
        with path.open("rb") as fh:
            len_bytes = fh.read(8)
            if len(len_bytes) != 8:
                return False
            header_len = int.from_bytes(len_bytes, "little", signed=False)
            if header_len < 2 or header_len > _MAX_SAFETENSORS_HEADER_BYTES or (8 + header_len) > st.st_size:
                return False
            header_raw = fh.read(header_len)
            if len(header_raw) != header_len:
                return False
        parsed = json.loads(header_raw.decode("utf-8"))
        return isinstance(parsed, dict)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return False


def resolve_primary_loras_dir(
    models_dir: str | Path | None = None,
    data_dir: Path | None = None,
) -> Path:
    """Resolve the canonical `<models_dir>/loras` storage path, falling back to `<data_dir>/loras`."""
    clean_md = normalize_qil_path_input(models_dir)
    if clean_md and _is_safe_models_dir(clean_md):
        return Path(clean_md).resolve() / "loras"
    base_data = (data_dir or get_default_data_dir(get_app_dir())).resolve()
    return base_data / "loras"


def collect_lora_search_dirs(
    custom_models_dir: str | None = None,
    qil_models_dir: str | None = None,
    sdcpp_models_dir: str | None = None,
    data_dir: Path | None = None,
) -> list[Path]:
    """Build ordered, deduplicated list of existing `loras/` folders to scan for character LoRAs."""
    candidates: list[Path] = []
    for raw in (sdcpp_models_dir, custom_models_dir, qil_models_dir):
        clean = normalize_qil_path_input(raw)
        if clean and _is_safe_models_dir(clean):
            candidates.append(Path(clean) / "loras")
    for mdir in collect_sdcpp_model_search_dirs(
        custom_models_dir=custom_models_dir,
        qil_models_dir=qil_models_dir,
    ):
        candidates.append(mdir / "loras")
    if data_dir is not None:
        candidates.append(Path(data_dir) / "loras")

    out: list[Path] = []
    seen: set[str] = set()
    for cand in candidates:
        try:
            if _has_junction_or_unc_ancestor(cand) or _is_link_or_junction(cand) or not cand.is_dir():
                continue
            resolved = cand.resolve()
            key = str(resolved).lower()
            if key not in seen:
                seen.add(key)
                out.append(resolved)
        except OSError:
            continue
    return out


def _stem_matches_lora_prefix(stem: str, prefix: str) -> bool:
    """Boundary-aware prefix check so `naiwa` never false-matches `xiaonaiwa`."""
    s = str(stem or "").strip().lower()
    p = str(prefix or "").strip().lower()
    if not s or not p:
        return False
    return s == p or s.startswith(f"{p}-") or s.startswith(f"{p}_") or s.startswith(f"{p}.")


def _load_variants_for_lora_scan(repo_root: Path) -> list[dict[str, Any]]:
    for cand in (
        repo_root / "presets" / "variants.json",
        Path(__file__).resolve().parent.parent / "presets" / "variants.json",
    ):
        try:
            if cand.is_file():
                raw = json.loads(cand.read_text(encoding="utf-8"))
                items = raw.get("variants")
                if isinstance(items, list):
                    return [v for v in items if isinstance(v, dict)]
        except (OSError, ValueError):
            continue
    return []


def scan_installed_character_loras(
    variants: list[dict[str, Any]],
    search_dirs: list[Path | str],
) -> dict[str, dict[str, Any]]:
    """Scan `loras/` directories and map each supported built-in character ID to its best valid LoRA file."""
    dirs: list[Path] = []
    for d in search_dirs:
        if not d:
            continue
        try:
            p = Path(d)
            if not _is_link_or_junction(p) and not _has_junction_or_unc_ancestor(p) and p.is_dir():
                dirs.append(p.resolve())
        except OSError:
            continue
    if not dirs:
        return {}

    lora_variants: list[tuple[str, dict[str, Any], dict[str, Any], list[str]]] = []
    for v in variants:
        if not isinstance(v, dict):
            continue
        cid = str(v.get("id") or "").strip()
        lcfg = v.get("lora")
        if not cid or not isinstance(lcfg, dict):
            continue
        prefixes = [str(p).strip() for p in (lcfg.get("file_prefixes") or []) if isinstance(p, str) and p.strip()]
        if not prefixes:
            continue
        # Match longer / more specific prefixes first
        prefixes.sort(key=len, reverse=True)
        lora_variants.append((cid, v, lcfg, prefixes))
    if not lora_variants:
        return {}

    best_by_char: dict[str, tuple[tuple[int, int, float], dict[str, Any]]] = {}
    for dir_idx, ldir in enumerate(dirs):
        try:
            entries = sorted(ldir.iterdir(), key=lambda x: x.name.lower())
        except OSError:
            continue
        for entry in entries:
            if not _is_safe_lora_filename(entry.name):
                continue
            if _is_link_or_junction(entry):
                continue
            stem = entry.stem
            matched_variants: list[tuple[str, dict[str, Any], dict[str, Any], int]] = []
            for cid, v, lcfg, prefixes in lora_variants:
                matched_len = 0
                for pref in prefixes:
                    if _stem_matches_lora_prefix(stem, pref):
                        matched_len = len(pref)
                        break
                if matched_len > 0:
                    matched_variants.append((cid, v, lcfg, matched_len))
            if not matched_variants:
                continue
            if not is_valid_safetensors_file(entry):
                continue
            try:
                st = entry.stat()
                resolved = entry.resolve()
            except OSError:
                continue
            for cid, v, lcfg, matched_len in matched_variants:
                # Priority: earlier search dir -> longer prefix match -> newer mtime
                rank = (-dir_idx, matched_len, float(st.st_mtime))
                prev = best_by_char.get(cid)
                if prev is None or rank > prev[0]:
                    raw_weight = lcfg.get("default_weight", 0.8)
                    try:
                        if isinstance(raw_weight, bool):
                            raise ValueError("bool weight")
                        weight_val = float(raw_weight)
                        if not math.isfinite(weight_val) or weight_val <= 0.0 or weight_val > 2.0:
                            weight_val = 0.8
                    except (TypeError, ValueError):
                        weight_val = 0.8
                    best_by_char[cid] = (
                        rank,
                        {
                            "char_id": cid,
                            "char_name": str(v.get("name") or cid),
                            "path": str(resolved),
                            "filename": resolved.name,
                            "stem": resolved.stem,
                            "size_mb": round(st.st_size / (1024 * 1024), 1),
                            "trigger_word": str(lcfg.get("trigger_word") or "").strip(),
                            "weight": round(weight_val, 2),
                            "char_anchor": str(v.get("identity_anchor") or "").strip(),
                            "base_model": str(lcfg.get("base_model") or "Qwen-Image-2.1"),
                            "license_note": str(lcfg.get("license_note") or ""),
                        },
                    )
    return {cid: info for cid, (_, info) in best_by_char.items()}


def import_lora_from_local_path(src_path: str | Path, target_dir: Path) -> dict[str, Any]:
    """Safely validate and copy a local `.safetensors` LoRA file into `target_dir`."""
    raw = normalize_qil_path_input(src_path)
    if not raw or "\x00" in raw or raw.startswith(("\\\\", "//")):
        raise ValueError("请选择本机硬盘上的有效 .safetensors 补丁文件")
    src = Path(raw)
    if not src.is_absolute() or src.drive.startswith("\\\\") or _has_junction_or_unc_ancestor(src):
        raise ValueError("安全限制：不支持网络共享路径或目录联接中的补丁文件")
    if src.drive and _win_drive_type(f"{src.drive}\\") == DRIVE_REMOTE:
        raise ValueError("安全限制：不支持网络映射盘上的补丁文件，请先复制到本机硬盘")
    if not src.exists() or src.is_dir():
        raise ValueError("找不到指定的补丁文件，请确认路径是否正确")
    if not is_valid_safetensors_file(src):
        raise ValueError("该文件不是有效的 .safetensors 模型补丁（文件损坏、为空或格式不符）")
    safe_name = sanitize_lora_filename(src.name)

    if not _is_safe_models_dir(str(target_dir)):
        raise ValueError("目标增强包目录不安全或无效")
    target_dir.mkdir(parents=True, exist_ok=True)
    target_resolved = target_dir.resolve()
    dst = (target_resolved / safe_name).resolve()
    if not dst.is_relative_to(target_resolved):
        raise ValueError("目标补丁文件名越界")
    if _is_link_or_junction(target_resolved / safe_name):
        raise ValueError("安全限制：目标补丁路径不能是符号链接或目录联接")

    src_resolved = src.resolve()
    if str(src_resolved).startswith(("\\\\", "//")) or src_resolved.drive.startswith("\\\\"):
        raise ValueError("安全限制：不支持网络共享路径或目录联接中的补丁文件")
    if src_resolved.drive and _win_drive_type(f"{src_resolved.drive}\\") == DRIVE_REMOTE:
        raise ValueError("安全限制：不支持网络映射盘上的补丁文件，请先复制到本机硬盘")
    if src_resolved != dst:
        tmp_dst = target_resolved / f".{safe_name}.{os.getpid()}.{time.time_ns()}.part"
        try:
            fd = os.open(str(tmp_dst), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            with _fdopen_safe(fd, "wb") as out_fh, open(src_resolved, "rb") as in_fh:
                shutil.copyfileobj(in_fh, out_fh, length=1024 * 1024)
                out_fh.flush()
                os.fsync(out_fh.fileno())
            if not is_valid_safetensors_file(tmp_dst):
                raise ValueError("复制后的补丁文件校验失败，请重试")
            _replace_file_with_retry(tmp_dst, dst)
        finally:
            try:
                tmp_dst.unlink(missing_ok=True)
            except OSError:
                pass

    st = dst.stat()
    return {
        "filename": dst.name,
        "path": str(dst),
        "size_mb": round(st.st_size / (1024 * 1024), 1),
        "loras_dir": str(target_resolved),
    }


def import_lora_from_bytes(filename: str, raw_bytes: bytes, target_dir: Path) -> dict[str, Any]:
    """Safely validate and save uploaded `.safetensors` bytes into `target_dir`."""
    safe_name = sanitize_lora_filename(filename)
    if not raw_bytes or len(raw_bytes) < 16:
        raise ValueError("上传的补丁文件为空或过小")
    if len(raw_bytes) > MAX_LORA_FILE_BYTES:
        raise ValueError(f"补丁文件超过大小上限（最大 {MAX_LORA_FILE_BYTES // (1024 * 1024)} MB）")
    if not _is_safe_models_dir(str(target_dir)):
        raise ValueError("目标增强包目录不安全或无效")
    target_dir.mkdir(parents=True, exist_ok=True)
    target_resolved = target_dir.resolve()
    dst = (target_resolved / safe_name).resolve()
    if not dst.is_relative_to(target_resolved):
        raise ValueError("目标补丁文件名越界")
    if _is_link_or_junction(target_resolved / safe_name):
        raise ValueError("安全限制：目标补丁路径不能是符号链接或目录联接")

    tmp_dst = target_resolved / f".{safe_name}.{os.getpid()}.{time.time_ns()}.part"
    try:
        fd = os.open(str(tmp_dst), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with _fdopen_safe(fd, "wb") as fh:
            fh.write(raw_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        if not is_valid_safetensors_file(tmp_dst):
            raise ValueError("上传文件不是有效的 .safetensors 模型补丁（文件头部校验失败）")
        _replace_file_with_retry(tmp_dst, dst)
    finally:
        try:
            tmp_dst.unlink(missing_ok=True)
        except OSError:
            pass

    st = dst.stat()
    return {
        "filename": dst.name,
        "path": str(dst),
        "size_mb": round(st.st_size / (1024 * 1024), 1),
        "loras_dir": str(target_resolved),
    }


def import_lora_from_stream(
    filename: str,
    reader: Any,
    content_length: int,
    target_dir: Path,
) -> dict[str, Any]:
    """Stream-copy an uploaded `.safetensors` file in chunks straight to disk and validate its header."""
    safe_name = sanitize_lora_filename(filename)
    if content_length < 16:
        raise ValueError("上传的补丁文件为空或过小")
    if content_length > MAX_LORA_FILE_BYTES:
        raise ValueError(f"补丁文件超过大小上限（最大 {MAX_LORA_FILE_BYTES // (1024 * 1024)} MB）")
    if not _is_safe_models_dir(str(target_dir)):
        raise ValueError("目标增强包目录不安全或无效")
    target_dir.mkdir(parents=True, exist_ok=True)
    target_resolved = target_dir.resolve()
    dst = (target_resolved / safe_name).resolve()
    if not dst.is_relative_to(target_resolved):
        raise ValueError("目标补丁文件名越界")
    if _is_link_or_junction(target_resolved / safe_name):
        raise ValueError("安全限制：目标补丁路径不能是符号链接或目录联接")

    tmp_dst = target_resolved / f".{safe_name}.{os.getpid()}.{time.time_ns()}.part"
    remaining = int(content_length)
    written = 0
    try:
        fd = os.open(str(tmp_dst), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with _fdopen_safe(fd, "wb") as fh:
            while remaining > 0:
                chunk = reader.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                fh.write(chunk)
                written += len(chunk)
                remaining -= len(chunk)
            fh.flush()
            os.fsync(fh.fileno())
        if written < 16 or remaining > 0:
            raise ValueError("上传数据不完整，请重试")
        if not is_valid_safetensors_file(tmp_dst):
            raise ValueError("上传文件不是有效的 .safetensors 模型补丁（文件头部校验失败）")
        _replace_file_with_retry(tmp_dst, dst)
    finally:
        try:
            tmp_dst.unlink(missing_ok=True)
        except OSError:
            pass

    st = dst.stat()
    return {
        "filename": dst.name,
        "path": str(dst),
        "size_mb": round(st.st_size / (1024 * 1024), 1),
        "loras_dir": str(target_resolved),
    }


def _spawn_detached_reaped(cmd: list[str]) -> None:
    """Spawn a detached POSIX folder-opener with DEVNULL stdio and reap it in a daemon thread."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    threading.Thread(target=proc.wait, name="naiwa-open-reaper", daemon=True).start()


def open_local_folder(target_dir: Path) -> bool:
    """Create (if needed) and open a validated local folder in the OS file explorer."""
    if not _is_safe_models_dir(str(target_dir)):
        raise ValueError("目标目录路径不合法或位于受限制位置")
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved = target_dir.resolve()
    try:
        if os.name == "nt":
            os.startfile(str(resolved))  # type: ignore[attr-defined]
        elif platform.system() == "Darwin":
            _spawn_detached_reaped(["open", str(resolved)])
        else:
            _spawn_detached_reaped(["xdg-open", str(resolved)])
        return True
    except OSError:
        return False


def _translate_doctor_problem(raw_problem: str) -> str:
    low = raw_problem.lower()
    if "no nvidia gpu" in low:
        return "未检测到 NVIDIA 独立显卡（本机无法运行本地经典引擎，建议使用低显存兼容引擎或云端接口）"
    if "driver" in low and "too old" in low:
        return f"NVIDIA 显卡驱动版本过旧（本地 CUDA 13 需要 580 及以上驱动，请先到官网更新驱动）：{raw_problem}"
    if "vram" in low and "needs 8 gb" in low:
        return f"显卡显存不足 8 GB（最低需要 8 GB 显存，建议使用云端接口）：{raw_problem}"
    if "not enough disk space" in low:
        return f"目标磁盘剩余空间不足（请改选剩余 25 GB 以上的其他盘符）：{raw_problem}"
    return raw_problem


def _parse_qil_doctor_output(output: str, returncode: int) -> dict[str, Any]:
    """Parse `qil.exe doctor` output into structured readiness, problems, download estimate, and checklist."""
    checklist: list[dict[str, Any]] = []
    missing_items: list[str] = []
    problems: list[str] = []
    profile = ""
    models_dir = ""
    runtime_dir = ""
    download_text = ""
    driver_ok = True
    has_ready_line = False

    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_chk = _CHECKLIST_RE.match(raw_line)
        if m_chk:
            ok = m_chk.group(1).lower() == "x"
            label = m_chk.group(2).strip()
            checklist.append({"label": label, "ok": ok})
            if not ok:
                missing_items.append(label)
            continue
        if line.startswith("! "):
            prob = line[2:].strip()
            if prob:
                problems.append(_translate_doctor_problem(prob))
                if "driver" in prob.lower() and "too old" in prob.lower():
                    driver_ok = False
            continue
        low = line.lower()
        if low.startswith("gpu ") and "(too old)" in low:
            driver_ok = False
        if low.startswith("ready.") or low == "ready":
            has_ready_line = True
        elif "about " in low and "to download" in low:
            m_dl = re.search(r"about\s+([0-9.]+\s*[KMGT]?B)\s+to\s+download", line, re.IGNORECASE)
            if m_dl:
                download_text = m_dl.group(1)
        elif low.startswith("profile "):
            profile = line[len("profile "):].strip()
        elif low.startswith("models "):
            models_dir = line[len("models "):].strip()
        elif low.startswith("runtime "):
            runtime_dir = line[len("runtime "):].strip()

    installed_count = sum(1 for item in checklist if item["ok"])
    total_count = len(checklist)
    if total_count > 0:
        ready = (len(missing_items) == 0) and (returncode == 0 or has_ready_line)
    else:
        ready = has_ready_line and returncode == 0

    return {
        "checked": True,
        "ready": ready,
        "driver_ok": driver_ok,
        "profile": profile,
        "models_dir": models_dir,
        "runtime_dir": runtime_dir,
        "download_text": download_text,
        "problems": problems,
        "installed_count": installed_count,
        "total_count": total_count,
        "missing_items": missing_items,
        "checklist": checklist,
    }


def inspect_qil_doctor(qil_path: Path) -> dict[str, Any]:
    """Run fast `qil.exe doctor` (~0.15s) to verify runtime & model weights are genuinely ready."""
    try:
        kwargs: dict[str, Any] = {}
        if platform.system() == "Windows":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            [str(qil_path), "doctor"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            **kwargs,
        )
        combined = f"{res.stdout or ''}\n{res.stderr or ''}"
        return _parse_qil_doctor_output(combined, res.returncode)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "checked": False,
            "ready": False,
            "driver_ok": True,
            "profile": "",
            "models_dir": "",
            "runtime_dir": "",
            "download_text": "",
            "problems": [],
            "installed_count": 0,
            "total_count": 0,
            "missing_items": [],
            "checklist": [],
            "error": str(exc),
        }


def _parse_float_safe(raw: str) -> float:
    clean = (raw or "").strip().replace(",", ".")
    try:
        val = float(clean)
    except ValueError:
        return 0.0
    return val if (math.isfinite(val) and val >= 0.0) else 0.0


def _detect_system_ram_gb() -> float:
    """Return total physical system RAM in GiB (0.0 if unavailable)."""
    if platform.system() == "Windows":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                return round(float(stat.ullTotalPhys) / (1024**3), 1)
        except Exception:
            return 0.0
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_sz = os.sysconf("SC_PAGE_SIZE")
        if pages > 0 and page_sz > 0:
            return round((pages * page_sz) / (1024**3), 1)
    except (OSError, ValueError, AttributeError):
        pass
    return 0.0


def _parse_driver_major(driver_version: str | None) -> int | None:
    if not driver_version:
        return None
    m = re.match(r"^\s*(\d+)", str(driver_version))
    return int(m.group(1)) if m else None


def _detect_non_nvidia_gpus() -> list[dict[str, Any]]:
    """Detect AMD / Intel / other Vulkan-capable GPUs via Windows WMI (`Win32_VideoController`)."""
    if platform.system() != "Windows":
        return []
    shell_exe = shutil.which("pwsh") or shutil.which("powershell")
    if not shell_exe:
        win_dir = os.environ.get("WINDIR", r"C:\Windows")
        cand_ps = Path(win_dir) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if cand_ps.is_file():
            shell_exe = str(cand_ps)
    if not shell_exe:
        return []
    try:
        res = subprocess.run(
            [
                shell_exe,
                "-NoProfile",
                "-Command",
                "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false); "
                "Get-CimInstance Win32_VideoController | Select-Object Name,AdapterRAM,DriverVersion | ConvertTo-Json -Compress",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        raw_out = (res.stdout or "").lstrip("\ufeff").strip()
        if res.returncode != 0 or not raw_out:
            return []
        parsed = json.loads(raw_out)
        items = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []

    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or "").strip()
        if not name:
            continue
        low = name.lower()
        if any(tok in low for tok in _VIRTUAL_GPU_TOKENS):
            continue
        if "nvidia" in low:
            vendor = "nvidia"
        elif "amd" in low or "radeon" in low:
            vendor = "amd"
        elif "intel" in low or "arc" in low or "iris" in low or "uhd" in low:
            vendor = "intel"
        else:
            vendor = "other"
        raw_ram = item.get("AdapterRAM")
        ram_bytes = (
            int(raw_ram)
            if isinstance(raw_ram, (int, float))
            and not isinstance(raw_ram, bool)
            and math.isfinite(raw_ram)
            and raw_ram > 0
            else 0
        )
        vram_gb = round(ram_bytes / (1024**3), 1) if ram_bytes > 0 else 0.0
        # WMI AdapterRAM is a 32-bit unsigned int capped near 4.0 GiB (commonly 0xFFF00000 or 0xFFFFFFFF)
        vram_capped = ram_bytes >= 0xFFE00000
        intel_igpu_name = (
            any(tok in low for tok in ("uhd", "hd graphics", "raptorlake", "alderlake", "tigerlake", "meteorlake"))
            or ("iris" in low and "arc" not in low)
        )
        entry_igpu = (
            (vendor == "intel" and intel_igpu_name)
            or (0.0 < vram_gb <= 2.0 and not vram_capped)
        )
        out.append(
            {
                "detected": True,
                "vendor": vendor,
                "name": name,
                "vram_gb": vram_gb,
                "free_vram_gb": 0.0,
                "driver_version": str(item.get("DriverVersion") or "").strip() or None,
                "vram_capped_4gb": vram_capped,
                "vulkan_capable": vendor in ("nvidia", "amd", "intel"),
                "entry_igpu": entry_igpu,
            }
        )
    return out


def compute_recommended_sdcpp_vram_gb(
    gpu: dict[str, Any] | None,
    override: str = "auto",
    system_ram_gb: float = 0.0,
) -> float:
    """Compute a safe `--max-vram` budget in GiB for `sd-cli.exe` across NVIDIA / AMD / Intel GPUs."""
    raw = str(override or "auto").strip()
    if raw in VALID_SDCPP_VRAM_OPTIONS and raw != "auto":
        return float(raw)
    if not gpu or not gpu.get("detected"):
        return 3.5
    vendor = str(gpu.get("vendor") or "nvidia").lower()
    vram = float(gpu.get("vram_gb") or 0.0)
    free_vram = float(gpu.get("free_vram_gb") or 0.0)
    if vendor == "nvidia":
        if vram >= 7.5:
            cap = 5.5
            return max(3.5, min(cap, round(free_vram - 0.3, 1))) if free_vram > 0 else cap
        if vram >= 5.5:
            cap = 4.5
            return max(3.5, min(cap, round(free_vram - 0.3, 1))) if free_vram > 0 else cap
        if vram >= 3.5:
            cap = 3.5
            return max(3.0, min(cap, round(free_vram - 0.3, 1))) if free_vram > 0 else cap
        return 3.5
    if gpu.get("entry_igpu") or (vendor in ("intel", "amd") and 0.0 < float(system_ram_gb or 0.0) < 14.0):
        return 3.5
    if vendor in ("amd", "intel"):
        return 4.0
    return 3.5


def resolve_effective_local_engine(
    local_backend_mode: str,
    qil_eligible: bool,
    qil_found: bool,
    qil_ready: bool,
    sdcpp_eligible: bool,
    sdcpp_found: bool,
    sdcpp_ready: bool,
) -> tuple[str, str]:
    """Return `(effective_local_engine, preferred_install_engine)` from `auto|qil|sdcpp`."""
    mode = str(local_backend_mode or "auto").strip()
    if mode == "qil":
        return "qil", "qil"
    if mode == "sdcpp":
        return "sdcpp", "sdcpp"
    if qil_ready:
        return "qil", "qil"
    if sdcpp_ready:
        return "sdcpp", "sdcpp"
    if qil_eligible and qil_found:
        return "qil", "qil"
    if sdcpp_eligible and sdcpp_found:
        return "sdcpp", "sdcpp"
    if qil_eligible:
        return "qil", "qil"
    if sdcpp_eligible:
        return "sdcpp", "sdcpp"
    return "none", "none"


def _detect_gpu() -> dict[str, Any]:
    smi = shutil.which("nvidia-smi")
    if not smi and platform.system() == "Windows":
        win_dir = os.environ.get("WINDIR", r"C:\Windows")
        for cand in (
            Path(win_dir) / "System32" / "nvidia-smi.exe",
            Path(r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"),
        ):
            if cand.is_file():
                smi = str(cand)
                break
    if not smi:
        return {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0, "driver_version": None, "vendor": None}

    try:
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        env["LANG"] = "C"
        kwargs: dict[str, Any] = {}
        if platform.system() == "Windows":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            [
                smi,
                "--query-gpu=name,memory.total,memory.free,driver_version",
                "--format=csv,noheader,nounits",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
            env=env,
            **kwargs,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0, "driver_version": None, "vendor": None}

        gpus: list[dict[str, Any]] = []
        for row in csv.reader(res.stdout.strip().splitlines()):
            if len(row) < 2:
                continue
            driver_ver: str | None = None
            if len(row) >= 4:
                driver_ver = row[-1].strip() or None
                free_mb = _parse_float_safe(row[-2])
                total_mb = _parse_float_safe(row[-3])
                name = ",".join(row[:-3]).strip() or "NVIDIA GPU"
            elif len(row) == 3:
                free_mb = _parse_float_safe(row[-1])
                total_mb = _parse_float_safe(row[-2])
                name = row[0].strip() or "NVIDIA GPU"
            else:
                free_mb = 0.0
                total_mb = _parse_float_safe(row[-1])
                name = row[0].strip() or "NVIDIA GPU"
            gpus.append(
                {
                    "detected": True,
                    "vendor": "nvidia",
                    "name": name,
                    "vram_gb": round(total_mb / 1024.0, 1),
                    "free_vram_gb": round(free_mb / 1024.0, 1),
                    "driver_version": driver_ver,
                }
            )
        if not gpus:
            return {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0, "driver_version": None, "vendor": None}
        return max(gpus, key=lambda g: (g["vram_gb"], g["free_vram_gb"]))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0, "driver_version": None, "vendor": None}


def _detect_disk_recommendation(repo_root: Path) -> dict[str, Any]:
    drives: list[dict[str, Any]] = []
    if platform.system() == "Windows":
        letters = [c for c in string.ascii_uppercase if c != "C"] + ["C"]
        for letter in letters:
            root = f"{letter}:\\"
            dtype = _win_drive_type(root)
            if dtype is not None and dtype != DRIVE_FIXED:
                continue
            if not _drive_root_exists(root):
                continue
            try:
                usage = shutil.disk_usage(root)
                drives.append(
                    {
                        "drive": root,
                        "free_gb": round(usage.free / (1024**3), 1),
                        "is_system": letter == "C",
                    }
                )
            except OSError:
                continue
    else:
        try:
            usage = shutil.disk_usage(repo_root)
            drives.append({"drive": str(repo_root), "free_gb": round(usage.free / (1024**3), 1), "is_system": True})
        except OSError:
            pass

    non_sys = [d for d in drives if not d["is_system"]]
    best = max(non_sys, key=lambda d: d["free_gb"]) if non_sys else (drives[0] if drives else {"drive": str(repo_root), "free_gb": 0.0})
    return {"drives": drives, "recommended_drive": best["drive"], "recommended_free_gb": best["free_gb"]}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def _probe_comfyui(endpoint: str) -> bool:
    if not is_loopback_url(endpoint):
        return False
    url = endpoint.rstrip("/") + "/system_stats"
    try:
        from app import cloud_http

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
        req = urllib.request.Request(url, method="GET")
        with opener.open(req, timeout=0.35) as resp:
            if resp.status != 200:
                return False
            ct = resp.headers.get("Content-Type", "") if getattr(resp, "headers", None) else ""
            raw = resp.read(32768)
            data = json.loads(cloud_http.decode_bytes_with_charset(raw, ct))
            return isinstance(data, dict) and "system" in data
    except Exception:
        return False


_PROTOCOL_LABELS_ZH: dict[str, str] = {
    "openai_edits": "OpenAI 图片编辑接口",
    "openai_generations": "OpenAI 图片生成接口",
    "openai_chat": "OpenAI 对话出图接口",
    "gemini_native": "Gemini 原生接口",
    "dashscope_image": "阿里云百炼生图接口",
    "bfl_flux": "BFL Flux 接口",
    "fal_queue": "Fal 队列接口",
    "comfyui": "本地 ComfyUI 接口",
    "pollinations": "Pollinations 接口",
}
_ALLOWED_LICENSE_NAMES = frozenset({
    "license",
    "license.txt",
    "license.md",
    "license.rst",
    "copying",
    "copying.txt",
    "notice",
    "notice.txt",
})
_IMG_MODEL_RE = re.compile(
    r"(wanx|-image\b|\bimage-|_image\b|\bi2i\b|\bt2i\b|imageedit|text-to-image|nano-banana|"
    r"gpt-image|dall-e|qwen-image|qwen-mt-image|z-image|kolors|ideogram|recraft|imagen|"
    r"seedream|jimeng|cogview|\bflux\b|sdxl|sd3|midjourney|\bmj\b|playground|hidream|image)",
    re.IGNORECASE,
)
_VID_MODEL_RE = re.compile(
    r"(video|\bsora\b|\bveo\b|\bkling\b|\bwan\b|\bwan\d|hailuo|minimax-h3|seedance|"
    r"\bluma\b|runway|\bvidu\b|pixverse|\bpika\b|hunyuan-video|cogvideo|\bi2v\b|\bt2v\b|\br2v\b|\bs2v\b)",
    re.IGNORECASE,
)
_DASHSCOPE_IMG_EXPLICIT_PROBE_OK = frozenset({"tasknotfound", "invalidtaskid", "invalidparameter.taskid"})
_DASHSCOPE_IMG_BROAD_PROBE_OK = frozenset({"resourcenotfound", "invalidparameter"})
_DASHSCOPE_IMG_PROBE_OK = _DASHSCOPE_IMG_EXPLICIT_PROBE_OK | _DASHSCOPE_IMG_BROAD_PROBE_OK
_DASHSCOPE_ROUTE_MISMATCH_TOKENS = ("route", "endpoint", "does not exist", "no such route", "url not found")
_DASHSCOPE_TASK_ID_RE = re.compile(r"\btask(?:_?id)?\b", re.IGNORECASE)
_HTML_SNIPPET_RE = re.compile(r"<!doctype|<html\b|<head\b|<body\b|<script\b|<style\b", re.IGNORECASE)
_PROBE_AUTH_ERR_TOKENS = (
    "invalid api key",
    "invalid api-key",
    "invalid_api_key",
    "invalid key",
    "invalid token",
    "unauthorized",
    "forbidden",
    "authentication",
    "not authenticated",
    "permission denied",
    "access denied",
    "arrearage",
    "insufficient",
    "missing api key",
    "missing api-key",
    "api key required",
    "api-key required",
)
_MAX_MODEL_LIST_BYTES = 8 * 1024 * 1024
_MAX_PROBE_BYTES = 2 * 1024 * 1024


def _classify_model_buckets(model_ids: list[str]) -> dict[str, list[str]]:
    buckets: dict[str, list[str]] = {"image": [], "video": [], "chat": []}
    seen: set[str] = set()
    for mid in model_ids:
        if not isinstance(mid, str):
            continue
        clean = mid.strip()
        if not clean or clean in seen:
            continue
        seen.add(clean)
        # Check explicit image keywords BEFORE video regex so e.g. wan2.6-image/wanx2.1-t2i classify as image (CS-PROV-07)
        if _IMG_MODEL_RE.search(clean):
            buckets["image"].append(clean)
        elif _VID_MODEL_RE.search(clean):
            buckets["video"].append(clean)
        else:
            buckets["chat"].append(clean)
    return buckets


def _extract_model_ids_strict(parsed_body: Any) -> tuple[list[str], int]:
    """Extract deduplicated non-empty string model IDs without coercing malformed entries."""
    raw_items: list[Any] | None = None
    if isinstance(parsed_body, dict):
        if isinstance(parsed_body.get("data"), list):
            raw_items = parsed_body["data"]
        elif isinstance(parsed_body.get("models"), list):
            raw_items = parsed_body["models"]
    elif isinstance(parsed_body, list):
        raw_items = parsed_body

    if raw_items is None:
        return [], 0

    out: list[str] = []
    seen: set[str] = set()
    skipped = 0
    for entry in raw_items:
        raw_id: Any = None
        if isinstance(entry, str):
            raw_id = entry
        elif isinstance(entry, dict):
            if "id" in entry and entry.get("id") is not None:
                raw_id = entry.get("id")
            elif "name" in entry and entry.get("name") is not None:
                raw_id = entry.get("name")
        if not isinstance(raw_id, str):
            skipped += 1
            continue
        clean = raw_id.strip().removeprefix("models/").strip()
        if not clean:
            skipped += 1
            continue
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out, skipped


def _extract_url_query_secrets(*urls: str) -> tuple[list[str], bool]:
    """Return `(secret_values, has_credential_query_key)` across given URLs."""
    from app import cloud_http

    return cloud_http.extract_url_query_secrets(*urls)


def _extract_nested_msg_from_json(parsed: Any) -> str:
    if isinstance(parsed, dict):
        for k in ("error", "detail", "message", "msg"):
            val = parsed.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, dict):
                sub = _extract_nested_msg_from_json(val)
                if sub:
                    return sub
    return ""


def _clean_upstream_snippet(raw_text: str, *, max_len: int = 120) -> str:
    text = (raw_text or "").strip()
    if not text:
        return "上游未返回详细说明"
    if _HTML_SNIPPET_RE.search(text):
        return "上游返回了网页错误页面，请检查接口地址是否正确"
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if parsed is not None:
        nested = _extract_nested_msg_from_json(parsed)
        if nested:
            text = nested
    collapsed = re.sub(r"\s+", " ", text).strip()
    if _HTML_SNIPPET_RE.search(collapsed):
        return "上游返回了网页错误页面，请检查接口地址是否正确"
    return collapsed[:max_len]


_BFL_ID_WORD_RE = re.compile(r"\b(?:task|request|job)?_?id\b", re.IGNORECASE)
_WIN_RESERVED_DEVICE_NAMES: frozenset[str] = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"com{i}" for i in range(0, 10)}
    | {f"lpt{i}" for i in range(0, 10)}
)
_WIN_ILLEGAL_NAME_CHARS = set('<>:"/\\|?*')


def _is_unsafe_win_filename(name: str) -> bool:
    if not name or name.endswith((" ", ".")):
        return True
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch in _WIN_ILLEGAL_NAME_CHARS for ch in name):
        return True
    stem = name.split(".", 1)[0].rstrip(" .").casefold()
    return stem in _WIN_RESERVED_DEVICE_NAMES


def _evaluate_bfl_fal_probe_response(eff_proto: str, code: int, parsed_body: dict[str, Any]) -> tuple[bool, str, str]:
    """Return `(ok, error_category, message_zh)` eliminating false positives on generic 400/404/422 JSON."""
    label_zh = _PROTOCOL_LABELS_ZH.get(eff_proto, "云端接口")
    parts: list[str] = []
    for k in ("detail", "error", "message", "msg", "status", "code", "type"):
        v = parsed_body.get(k)
        if isinstance(v, str) and v.strip():
            parts.append(v.strip())
        elif isinstance(v, dict):
            sub = _extract_nested_msg_from_json(v)
            if sub:
                parts.append(sub)
    combined = " ".join(parts).lower()

    if any(tok in combined for tok in _PROBE_AUTH_ERR_TOKENS):
        return False, "auth", f"服务器可连通，但密钥无效或权限不足（HTTP {code}），请核对密钥"

    if eff_proto == "bfl_flux":
        if code == 404:
            if any(ph in combined for ph in ("task not found", "request not found", "result not found", "job not found", "id not found")):
                return True, "", f"{label_zh} 连通成功，密钥鉴权已通过。"
            return False, "payload", f"{label_zh} 地址返回 404（未找到任务查询接口），请检查 Base URL 是否正确"
        if code in (400, 422):
            if any(ph in combined for ph in ("task", "uuid", "invalid id", "request id", "get_result")) or _BFL_ID_WORD_RE.search(combined):
                if "not found" not in combined and "route" not in combined:
                    return True, "", f"{label_zh} 连通成功，密钥鉴权已通过。"
            return False, "payload", f"{label_zh} 返回异常参数错误（HTTP {code}），请确认接口地址是否指向官方兼容端点"
    else:  # fal_queue
        if code == 404:
            if ("request" in combined and "not found" in combined) or ("queue" in combined and "not found" in combined):
                return True, "", f"{label_zh} 连通成功，密钥鉴权已通过。"
            return False, "payload", f"{label_zh} 地址返回 404（未找到队列接口），请检查 Base URL 与模型路径是否正确"
        if code in (400, 422):
            if any(ph in combined for ph in ("request_id", "request id", "invalid request", "uuid", "status")):
                if "not found" not in combined and "route" not in combined:
                    return True, "", f"{label_zh} 连通成功，密钥鉴权已通过。"
            return False, "payload", f"{label_zh} 返回异常参数错误（HTTP {code}），请确认接口地址是否指向官方兼容端点"

    return False, "payload", f"{label_zh} 返回未识别的响应（HTTP {code}），无法确认地址与密钥是否有效"


def _evaluate_dashscope_image_probe_response(code: int, parsed_body: dict[str, Any]) -> tuple[bool, str, str]:
    """Return `(ok, error_category, message_zh)` for DashScope 400/404 probe responses."""
    label_zh = _PROTOCOL_LABELS_ZH.get("dashscope_image", "阿里云百炼生图接口")
    dcode = str(parsed_body.get("code") or "").strip().lower()
    rejected_codes = (
        "invalidapikey",
        "accessdenied",
        "unauthorized",
        "arrearage",
        "accountarrearage",
        "invalidaccesskey",
    )
    parts: list[str] = []
    nested_codes: list[str] = []
    for k in ("detail", "error", "message", "msg", "status", "code", "type"):
        v = parsed_body.get(k)
        if isinstance(v, str) and v.strip():
            parts.append(v.strip())
        elif isinstance(v, dict):
            sub = _extract_nested_msg_from_json(v)
            if sub:
                parts.append(sub)
            nc = v.get("code")
            if isinstance(nc, str) and nc.strip():
                nested_codes.append(nc.strip().lower())
                parts.append(nc.strip())
    combined = " ".join(parts).lower()

    if (
        dcode in rejected_codes
        or any(nc in rejected_codes for nc in nested_codes)
        or any(tok in combined for tok in _PROBE_AUTH_ERR_TOKENS)
    ):
        return False, "auth", f"服务器可连通，但密钥无效或权限不足（HTTP {code}），请核对密钥"

    if dcode in _DASHSCOPE_IMG_EXPLICIT_PROBE_OK:
        return True, "", "百炼生图接口连通成功，密钥有效。"

    if dcode in _DASHSCOPE_IMG_BROAD_PROBE_OK:
        has_route_mismatch = any(ph in combined for ph in _DASHSCOPE_ROUTE_MISMATCH_TOKENS)
        has_task_indicator = bool(_DASHSCOPE_TASK_ID_RE.search(combined)) or ("任务" in combined)
        if not has_route_mismatch and has_task_indicator:
            return True, "", "百炼生图接口连通成功，密钥有效。"

    if code == 404:
        return False, "payload", f"{label_zh} 地址返回 404（未找到任务查询接口），请检查 Base URL 是否正确"
    return False, "payload", f"{label_zh} 返回异常参数错误（HTTP {code}），请确认接口地址与密钥是否正确"


def _decode_probe_response_text(resp: Any, *, max_bytes: int) -> tuple[str | None, str | None]:
    """Decode compressed response with charset detection; returns `(text, limit_error_zh)`."""
    from app import cloud_http

    try:
        decoded_bytes = cloud_http.decode_response_content(
            resp,
            max_decompressed_bytes=max_bytes,
            wall_timeout=30.0,
        )
    except RuntimeError as exc:
        msg_low = str(exc).lower()
        if any(tok in msg_low for tok in ("上限", "过大", "炸弹", "limit", "exceed", "max", "decompressed", "size")):
            return None, f"模型列表响应体积过大（解压后超过 {max_bytes // (1024 * 1024)} MB 上限），已安全中止解析；可直接手填模型名使用。"
        return None, f"模型列表响应解压失败：{str(exc)[:120]}"
    except Exception:
        return None, "模型列表响应读取失败，请检查网络连接或代理设置。"
    ct = ""
    hdrs = getattr(resp, "headers", None)
    if isinstance(hdrs, dict) or hasattr(hdrs, "get"):
        ct = str(hdrs.get("Content-Type") or hdrs.get("content-type") or "")
    if not decoded_bytes:
        return "", None
    return cloud_http.decode_bytes_with_charset(decoded_bytes[:max_bytes], ct), None


_FAL_MODEL_SEG_RE = re.compile(r"^[A-Za-z0-9._:-]+$")


def _build_cloud_probe_url(clean_base: str, clean_model: str, eff_proto: str, is_exact: bool) -> str:
    from app import cloud_http

    parsed = urllib.parse.urlsplit(clean_base)
    if eff_proto == "comfyui":
        new_path = re.sub(r"/prompt/?$", "", parsed.path, flags=re.IGNORECASE)
        base_no_prompt = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, new_path, parsed.query, ""))
        return cloud_http.build_endpoint_url(base_no_prompt, "/system_stats", exact_url=is_exact)
    if eff_proto == "gemini_native":
        return cloud_http.build_endpoint_url(clean_base, "/v1beta/models", exact_url=is_exact)
    if eff_proto == "dashscope_image":
        return cloud_http.build_endpoint_url(
            clean_base,
            "/api/v1/tasks/00000000-0000-0000-0000-000000000000",
            exact_url=is_exact,
        )
    if eff_proto == "bfl_flux":
        return cloud_http.build_endpoint_url(clean_base, "/v1/get_result", exact_url=is_exact)
    if eff_proto == "fal_queue":
        if "/" in clean_model:
            if any(ch in clean_model or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in ("\\", "?", "#")) or any(
                ch.isspace() for ch in clean_model
            ):
                raise ValueError("Fal 模型路径包含非法字符")
            fal_model_path = clean_model.strip("/")
            segs = fal_model_path.split("/")
            if not segs or any(not seg or seg in (".", "..") or not _FAL_MODEL_SEG_RE.fullmatch(seg) for seg in segs):
                raise ValueError("Fal 模型路径包含非法片段或越界字符")
        else:
            fal_model_path = "fal-ai/flux/dev"
        return cloud_http.build_endpoint_url(
            clean_base,
            f"/{fal_model_path}/requests/00000000-0000-0000-0000-000000000000/status",
            exact_url=is_exact,
        )
    if eff_proto == "pollinations":
        return cloud_http.build_endpoint_url(clean_base, "/models", exact_url=is_exact)
    path = parsed.path.rstrip("/")
    for trim_suf in ("/images/edits", "/images/generations", "/chat/completions"):
        if path.lower().endswith(trim_suf):
            path = path[: -len(trim_suf)]
            break
    if path.lower().endswith("/models") or is_exact:
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))
    base_for_models = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))
    return cloud_http.build_endpoint_url(base_for_models, "/v1/models", exact_url=False)


def _merge_sanitized_custom_headers(base_headers: dict[str, str], custom_headers: dict[str, str] | None) -> dict[str, str]:
    if not custom_headers or not isinstance(custom_headers, dict):
        return base_headers
    try:
        from app import cloud_image_profiles

        cleaned, _ = cloud_image_profiles.sanitize_custom_headers(custom_headers)
    except Exception:
        cleaned = {}
    out = dict(base_headers)
    existing_lower = {k.lower() for k in out}
    for k, v in cleaned.items():
        if k.lower() not in existing_lower:
            out[k] = v
            existing_lower.add(k.lower())
    return out


_MAX_GEMINI_MODEL_IDS = 2000


def _paginate_gemini_models(
    probe_url: str,
    first_body: dict[str, Any],
    *,
    req_kwargs: dict[str, Any],
    allow_loopback: bool,
    allow_private_lan: bool,
    max_pages: int,
    max_bytes: int,
    safe_http_fn: Any,
) -> tuple[list[str], int, bool]:
    """Follow Gemini `nextPageToken` pages safely with token-cycle, total-ID, and page-cap guards."""
    from app import cloud_http

    all_ids, skipped_total = _extract_model_ids_strict(first_body)
    seen_ids = set(all_ids)
    next_tok_raw = first_body.get("nextPageToken")
    next_tok = next_tok_raw.strip() if isinstance(next_tok_raw, str) else ""
    seen_tokens: set[str] = set()
    truncated = False
    page_num = 1

    while next_tok:
        if page_num >= max(1, int(max_pages)) or next_tok in seen_tokens or len(all_ids) >= _MAX_GEMINI_MODEL_IDS:
            truncated = True
            break
        seen_tokens.add(next_tok)
        page_num += 1
        try:
            _up, ips, _br = cloud_http.resolve_request_targets(
                probe_url,
                allow_loopback=allow_loopback,
                allow_private_lan=allow_private_lan,
            )
        except Exception:
            truncated = True
            break
        if not ips:
            truncated = True
            break
        page_kwargs = dict(req_kwargs)
        page_params = dict(page_kwargs.get("params") or {})
        page_params["pageToken"] = next_tok
        page_kwargs["params"] = page_params
        try:
            resp_p = safe_http_fn(
                "GET",
                probe_url,
                pinned_ip=ips[0],
                allow_loopback=allow_loopback,
                allow_private_lan=allow_private_lan,
                **page_kwargs,
            )
        except Exception:
            truncated = True
            break
        if resp_p.status_code != 200:
            truncated = True
            break
        txt_p, lim_err = _decode_probe_response_text(resp_p, max_bytes=max_bytes)
        if lim_err or txt_p is None:
            truncated = True
            break
        try:
            body_p = json.loads(txt_p) if txt_p else None
        except ValueError:
            truncated = True
            break
        if not isinstance(body_p, dict):
            truncated = True
            break
        page_ids, page_skipped = _extract_model_ids_strict(body_p)
        skipped_total += page_skipped
        for mid in page_ids:
            if mid not in seen_ids:
                if len(all_ids) >= _MAX_GEMINI_MODEL_IDS:
                    truncated = True
                    break
                seen_ids.add(mid)
                all_ids.append(mid)
        if truncated:
            break
        raw_next = body_p.get("nextPageToken")
        next_tok = raw_next.strip() if isinstance(raw_next, str) else ""

    return all_ids, skipped_total, truncated


def _single_key_cloud_probe(
    *,
    clean_base: str,
    probe_url: str,
    clean_model: str,
    eff_proto: str,
    raw_auth: str,
    key_optional: bool,
    has_query_key: bool,
    probe_key: str,
    all_secrets: tuple[str, ...],
    safe_ips: list[str],
    allow_loopback: bool,
    allow_private_lan: bool,
    is_exact: bool,
    custom_headers: dict[str, str] | None,
    max_bytes: int,
    max_pages: int,
    no_store: bool = False,
) -> dict[str, Any]:
    from app import cloud_http
    from app.backends import _safe_http_request
    from app.logging_setup import redact_text

    def _scrub(text: str) -> str:
        secrets_tuple = tuple(dict.fromkeys([*all_secrets, probe_key]))
        out = redact_text(str(text or ""), extra_secrets=secrets_tuple)
        for sec in secrets_tuple:
            if sec and len(sec) >= 4:
                if sec in out:
                    out = out.replace(sec, "***")
                enc_sec = urllib.parse.quote(sec, safe="")
                if enc_sec != sec and enc_sec in out:
                    out = out.replace(enc_sec, "***")
        return out

    label_zh = _PROTOCOL_LABELS_ZH.get(eff_proto, "云端接口")
    req_auth_mode = cloud_http.resolve_default_auth_mode(eff_proto, clean_base, raw_auth, model=clean_model)
    if (key_optional or has_query_key) and not probe_key and raw_auth in ("", "auto"):
        req_auth_mode = "none"
    # Never duplicate ?key= when clean_base already carries a query key
    if has_query_key and req_auth_mode == "query_key":
        if probe_key:
            p_sp = urllib.parse.urlsplit(probe_url)
            p_pairs = urllib.parse.parse_qsl(p_sp.query, keep_blank_values=True)
            new_pairs: list[tuple[str, str]] = []
            replaced = False
            for pk, pv in p_pairs:
                if pk.lower() in cloud_http.QUERY_CREDENTIAL_KEYS:
                    if not replaced:
                        new_pairs.append((pk, probe_key))
                        replaced = True
                else:
                    new_pairs.append((pk, pv))
            if not replaced:
                new_pairs.append(("key", probe_key))
            probe_url = urllib.parse.urlunsplit(
                (p_sp.scheme, p_sp.netloc, p_sp.path, urllib.parse.urlencode(new_pairs), p_sp.fragment)
            )
        req_auth_mode = "none"

    base_extra: dict[str, str] = {"Accept": "application/json"}
    if no_store:
        base_extra["Cache-Control"] = "no-store"
    hdrs, qparams = cloud_http.build_auth_headers_and_params(
        probe_key,
        auth_mode=req_auth_mode,
        model=clean_model,
        extra_headers=base_extra,
    )
    hdrs = _merge_sanitized_custom_headers(hdrs, custom_headers)
    if eff_proto == "bfl_flux":
        qparams = dict(qparams or {})
        qparams["id"] = "00000000-0000-0000-0000-000000000000"
    hdrs.setdefault("User-Agent", cloud_http.DEFAULT_USER_AGENT)

    t0 = time.time()
    try:
        req_kwargs: dict[str, Any] = {"headers": hdrs, "timeout": (8.0, 12.0)}
        if qparams:
            req_kwargs["params"] = qparams
        resp = _safe_http_request(
            "GET",
            probe_url,
            pinned_ip=safe_ips[0],
            allow_loopback=allow_loopback,
            allow_private_lan=allow_private_lan,
            **req_kwargs,
        )
    except requests.exceptions.SSLError as exc:
        return {
            "ok": False,
            "status_code": 0,
            "latency_ms": int((time.time() - t0) * 1000),
            "model_found": False,
            "models": [],
            "model_count": 0,
            "model_buckets": {"image": [], "video": [], "chat": []},
            "skipped_count": 0,
            "truncated": False,
            "error_category": "network",
            "protocol": eff_proto,
            "protocol_label": label_zh,
            "message": _scrub(cloud_http._translate_request_exception(exc, probe_url))[:220],
        }
    except requests.exceptions.Timeout:
        return {
            "ok": False,
            "status_code": 0,
            "latency_ms": int((time.time() - t0) * 1000),
            "model_found": False,
            "models": [],
            "model_count": 0,
            "model_buckets": {"image": [], "video": [], "chat": []},
            "skipped_count": 0,
            "truncated": False,
            "error_category": "timeout",
            "protocol": eff_proto,
            "protocol_label": label_zh,
            "message": "连接超时（12 秒未响应），请检查接口地址是否可访问或网络代理是否开启",
        }
    except requests.exceptions.RequestException as exc:
        return {
            "ok": False,
            "status_code": 0,
            "latency_ms": int((time.time() - t0) * 1000),
            "model_found": False,
            "models": [],
            "model_count": 0,
            "model_buckets": {"image": [], "video": [], "chat": []},
            "skipped_count": 0,
            "truncated": False,
            "error_category": "network",
            "protocol": eff_proto,
            "protocol_label": label_zh,
            "message": _scrub(cloud_http._translate_request_exception(exc, probe_url))[:220],
        }
    except (RuntimeError, ValueError) as exc:
        return {
            "ok": False,
            "status_code": 0,
            "latency_ms": int((time.time() - t0) * 1000),
            "model_found": False,
            "models": [],
            "model_count": 0,
            "model_buckets": {"image": [], "video": [], "chat": []},
            "skipped_count": 0,
            "truncated": False,
            "error_category": "network",
            "protocol": eff_proto,
            "protocol_label": label_zh,
            "message": _scrub(str(exc) or "云端请求被安全策略拦截或地址无效")[:220],
        }

    latency_ms = int((time.time() - t0) * 1000)
    code = resp.status_code
    raw_headers = dict(resp.headers) if getattr(resp, "headers", None) else {}
    raw_text, limit_err = _decode_probe_response_text(resp, max_bytes=max_bytes)
    if limit_err:
        return {
            "ok": False,
            "status_code": code,
            "latency_ms": latency_ms,
            "model_found": False,
            "models": [],
            "model_count": 0,
            "model_buckets": {"image": [], "video": [], "chat": []},
            "skipped_count": 0,
            "truncated": True,
            "error_category": "payload",
            "protocol": eff_proto,
            "protocol_label": label_zh,
            "message": _scrub(limit_err),
        }
    assert raw_text is not None

    if 300 <= code < 400:
        return {
            "ok": False,
            "status_code": code,
            "latency_ms": latency_ms,
            "model_found": False,
            "models": [],
            "model_count": 0,
            "model_buckets": {"image": [], "video": [], "chat": []},
            "skipped_count": 0,
            "truncated": False,
            "error_category": "network",
            "protocol": eff_proto,
            "protocol_label": label_zh,
            "message": f"接口返回重定向（HTTP {code}），出于安全考虑已拦截，请填写最终直连地址",
        }
    if code in (401, 403):
        return {
            "ok": False,
            "status_code": code,
            "latency_ms": latency_ms,
            "model_found": False,
            "models": [],
            "model_count": 0,
            "model_buckets": {"image": [], "video": [], "chat": []},
            "skipped_count": 0,
            "truncated": False,
            "error_category": "auth",
            "protocol": eff_proto,
            "protocol_label": label_zh,
            "message": _scrub(f"服务器可连通，但 API Key 无效或权限不足（HTTP {code}），请核对密钥"),
        }

    parsed_body: Any = None
    try:
        parsed_body = json.loads(raw_text) if raw_text else None
    except ValueError:
        parsed_body = None
    trace_ids = cloud_http.extract_trace_ids(raw_headers, parsed_body)

    if eff_proto == "comfyui" and code == 200:
        if not isinstance(parsed_body, dict) or not isinstance(parsed_body.get("system"), dict):
            return {
                "ok": False,
                "status_code": 200,
                "latency_ms": latency_ms,
                "model_found": False,
                "models": [],
                "model_count": 0,
                "model_buckets": {"image": [], "video": [], "chat": []},
                "skipped_count": 0,
                "truncated": False,
                "error_category": "network",
                "protocol": eff_proto,
                "protocol_label": label_zh,
                "trace_ids": trace_ids,
                "message": "目标地址返回了 HTTP 200，但不包含 ComfyUI system_stats 结构，请确认端口和地址是否正确。",
            }

    if eff_proto in ("bfl_flux", "fal_queue") and code in (400, 404, 422) and isinstance(parsed_body, dict):
        ok_bf, cat_bf, msg_bf = _evaluate_bfl_fal_probe_response(eff_proto, code, parsed_body)
        return {
            "ok": ok_bf,
            "status_code": code,
            "latency_ms": latency_ms,
            "model_found": False,
            "models": [],
            "model_count": 0,
            "model_buckets": {"image": [], "video": [], "chat": []},
            "skipped_count": 0,
            "truncated": False,
            "error_category": cat_bf,
            "protocol": eff_proto,
            "protocol_label": label_zh,
            "trace_ids": trace_ids,
            "message": _scrub(msg_bf.replace("连通成功", f"连通成功（{latency_ms} ms）") if ok_bf else msg_bf),
        }

    if eff_proto == "dashscope_image" and code in (400, 404) and isinstance(parsed_body, dict):
        ok_ds, cat_ds, msg_ds = _evaluate_dashscope_image_probe_response(code, parsed_body)
        return {
            "ok": ok_ds,
            "status_code": code,
            "latency_ms": latency_ms,
            "model_found": False,
            "models": [],
            "model_count": 0,
            "model_buckets": {"image": [], "video": [], "chat": []},
            "skipped_count": 0,
            "truncated": False,
            "error_category": cat_ds,
            "protocol": eff_proto,
            "protocol_label": label_zh,
            "trace_ids": trace_ids,
            "message": _scrub(msg_ds.replace("连通成功", f"连通成功（{latency_ms} ms）") if ok_ds else msg_ds),
        }

    if code == 200:
        embedded = cloud_http.detect_embedded_error(code, raw_headers, raw_text, parsed_body)
        if embedded:
            return {
                "ok": False,
                "status_code": 200,
                "latency_ms": latency_ms,
                "model_found": False,
                "models": [],
                "model_count": 0,
                "model_buckets": {"image": [], "video": [], "chat": []},
                "skipped_count": 0,
                "truncated": False,
                "error_category": str(embedded.get("category") or "relay"),
                "protocol": eff_proto,
                "protocol_label": label_zh,
                "trace_ids": trace_ids,
                "message": _scrub(embedded.get("message") or "接口返回了网页或隐藏错误内容，未通过连通检查"),
            }
        if eff_proto != "comfyui" and parsed_body is None:
            return {
                "ok": False,
                "status_code": 200,
                "latency_ms": latency_ms,
                "model_found": False,
                "models": [],
                "model_count": 0,
                "model_buckets": {"image": [], "video": [], "chat": []},
                "skipped_count": 0,
                "truncated": False,
                "error_category": "network",
                "protocol": eff_proto,
                "protocol_label": label_zh,
                "trace_ids": trace_ids,
                "message": "接口返回了非 JSON 文本或网页内容（HTTP 200），请检查 Base URL 是否漏写 /v1 或填写了后台页面地址",
            }
        truncated = False
        if eff_proto == "gemini_native" and isinstance(parsed_body, dict) and parsed_body.get("nextPageToken"):
            model_ids, skipped_count, truncated = _paginate_gemini_models(
                probe_url,
                parsed_body,
                req_kwargs=req_kwargs,
                allow_loopback=allow_loopback,
                allow_private_lan=allow_private_lan,
                max_pages=max_pages,
                max_bytes=max_bytes,
                safe_http_fn=_safe_http_request,
            )
        else:
            model_ids, skipped_count = _extract_model_ids_strict(parsed_body)
        model_count = len(model_ids)
        model_buckets = _classify_model_buckets(model_ids)
        norm_clean_model = clean_model.removeprefix("models/")
        model_found = bool(clean_model) and (
            norm_clean_model in model_ids or clean_model in model_ids or f"models/{norm_clean_model}" in model_ids
        )
        bucket_note = ""
        if model_count > 0:
            bucket_note = f"（生图 {len(model_buckets['image'])} / 视频 {len(model_buckets['video'])} / 对话 {len(model_buckets['chat'])}）"
        if eff_proto == "comfyui":
            msg = f"ComfyUI 服务连通成功（{latency_ms} ms）"
        elif clean_model and model_found:
            msg = f"云端连通成功（{latency_ms} ms），密钥有效且已确认支持模型“{clean_model}”{bucket_note}"
        elif model_count > 0:
            if clean_model:
                msg = f"云端连通成功（{latency_ms} ms，密钥有效，共返回 {model_count} 个模型{bucket_note}；列表未列出“{clean_model}”，部分中转站仍可直接调用）"
            else:
                msg = f"云端连通成功（{latency_ms} ms，密钥有效，共返回 {model_count} 个模型{bucket_note}）"
        else:
            msg = f"云端连通成功（{latency_ms} ms），密钥验证通过"
        return {
            "ok": True,
            "status_code": code,
            "latency_ms": latency_ms,
            "model_found": model_found,
            "models": model_ids,
            "model_count": model_count,
            "model_buckets": model_buckets,
            "skipped_count": skipped_count,
            "truncated": truncated,
            "protocol": eff_proto,
            "protocol_label": label_zh,
            "trace_ids": trace_ids,
            "message": msg,
        }

    if code == 404:
        if not is_exact and eff_proto in ("openai_edits", "openai_generations", "openai_chat") and probe_url.rstrip("/").lower().endswith("/v1/models"):
            alt_url = probe_url.rstrip("/")[: -len("/v1/models")] + "/models"
            try:
                _up2, ips2, _br2 = cloud_http.resolve_request_targets(
                    alt_url,
                    allow_loopback=allow_loopback,
                    allow_private_lan=allow_private_lan,
                )
                if ips2:
                    resp2 = _safe_http_request(
                        "GET",
                        alt_url,
                        pinned_ip=ips2[0],
                        allow_loopback=allow_loopback,
                        allow_private_lan=allow_private_lan,
                        **req_kwargs,
                    )
                    if resp2.status_code == 200:
                        txt2, lim_err2 = _decode_probe_response_text(resp2, max_bytes=max_bytes)
                        if lim_err2:
                            return {
                                "ok": False,
                                "status_code": 200,
                                "latency_ms": int((time.time() - t0) * 1000),
                                "model_found": False,
                                "models": [],
                                "model_count": 0,
                                "model_buckets": {"image": [], "video": [], "chat": []},
                                "skipped_count": 0,
                                "truncated": True,
                                "error_category": "payload",
                                "protocol": eff_proto,
                                "protocol_label": label_zh,
                                "message": _scrub(lim_err2),
                            }
                        hdrs2 = dict(resp2.headers or {})
                        ct2 = next(
                            (str(hv) for hk, hv in hdrs2.items() if str(hk).lower() == "content-type"),
                            "",
                        ).lower()
                        try:
                            body2 = json.loads(txt2) if txt2 else None
                        except ValueError:
                            if "text/html" in ct2 or _HTML_SNIPPET_RE.search(txt2 or ""):
                                return {
                                    "ok": False,
                                    "status_code": 200,
                                    "latency_ms": int((time.time() - t0) * 1000),
                                    "model_found": False,
                                    "models": [],
                                    "model_count": 0,
                                    "model_buckets": {"image": [], "video": [], "chat": []},
                                    "skipped_count": 0,
                                    "truncated": False,
                                    "error_category": "payload",
                                    "protocol": eff_proto,
                                    "protocol_label": label_zh,
                                    "trace_ids": cloud_http.extract_trace_ids(hdrs2, None),
                                    "message": "回落访问 /models 返回了网页（HTML）而非 JSON 模型列表，请检查 Base URL 是否正确（通常应以 /v1 结尾）。",
                                }
                            body2 = None
                        emb2 = cloud_http.detect_embedded_error(200, hdrs2, txt2 or "", body2)
                        if emb2:
                            return {
                                "ok": False,
                                "status_code": 200,
                                "latency_ms": int((time.time() - t0) * 1000),
                                "model_found": False,
                                "models": [],
                                "model_count": 0,
                                "model_buckets": {"image": [], "video": [], "chat": []},
                                "skipped_count": 0,
                                "truncated": False,
                                "error_category": str(emb2.get("category") or "relay"),
                                "protocol": eff_proto,
                                "protocol_label": label_zh,
                                "trace_ids": cloud_http.extract_trace_ids(hdrs2, body2),
                                "message": _scrub(emb2.get("message") or "回落访问 /models 返回了隐藏错误内容，未通过连通检查"),
                            }
                        if body2 is None:
                            return {
                                "ok": False,
                                "status_code": 200,
                                "latency_ms": int((time.time() - t0) * 1000),
                                "model_found": False,
                                "models": [],
                                "model_count": 0,
                                "model_buckets": {"image": [], "video": [], "chat": []},
                                "skipped_count": 0,
                                "truncated": False,
                                "error_category": "payload",
                                "protocol": eff_proto,
                                "protocol_label": label_zh,
                                "trace_ids": cloud_http.extract_trace_ids(hdrs2, None),
                                "message": "回落访问 /models 返回了非 JSON 内容（HTTP 200），请检查 Base URL 是否正确（通常应以 /v1 结尾）。",
                            }
                        m_ids2, sk2 = _extract_model_ids_strict(body2)
                        b2 = _classify_model_buckets(m_ids2)
                        norm_m = clean_model.removeprefix("models/")
                        mf2 = bool(clean_model) and (
                            norm_m in m_ids2 or clean_model in m_ids2 or f"models/{norm_m}" in m_ids2
                        )
                        return {
                            "ok": True,
                            "status_code": 200,
                            "latency_ms": int((time.time() - t0) * 1000),
                            "model_found": mf2,
                            "models": m_ids2,
                            "model_count": len(m_ids2),
                            "model_buckets": b2,
                            "skipped_count": sk2,
                            "truncated": False,
                            "protocol": eff_proto,
                            "protocol_label": label_zh,
                            "trace_ids": cloud_http.extract_trace_ids(hdrs2, body2),
                            "message": f"云端连通成功（{int((time.time() - t0) * 1000)} ms，经 /models 确认），密钥有效。",
                        }
            except Exception as exc:
                _log.debug("fallback /models probe failed (%s): %s", type(exc).__name__, _scrub(str(exc)))
        return {
            "ok": False,
            "status_code": code,
            "latency_ms": latency_ms,
            "model_found": False,
            "models": [],
            "model_count": 0,
            "model_buckets": {"image": [], "video": [], "chat": []},
            "skipped_count": 0,
            "truncated": False,
            "error_category": "payload",
            "protocol": eff_proto,
            "protocol_label": label_zh,
            "trace_ids": trace_ids,
            "message": "服务器已连通，但 /models 地址返回 404（请检查 Base URL 是否漏写 /v1；若中转站仅开放生图接口，可直接点击生成验证）",
        }
    return {
        "ok": False,
        "status_code": code,
        "latency_ms": latency_ms,
        "model_found": False,
        "models": [],
        "model_count": 0,
        "model_buckets": {"image": [], "video": [], "chat": []},
        "skipped_count": 0,
        "truncated": False,
        "error_category": "relay",
        "protocol": eff_proto,
        "protocol_label": label_zh,
        "trace_ids": trace_ids,
        "message": _scrub(f"云端返回异常状态 HTTP {code}：{_clean_upstream_snippet(raw_text)}"),
    }


def list_cloud_models(
    api_base: str,
    api_key: str,
    *,
    protocol: str = "auto",
    auth_mode: str = "auto",
    key_pool_mode: str = "client_rotate",
    exact_url: bool = False,
    allow_private_lan: bool = False,
    custom_headers: dict[str, str] | None = None,
    max_pages: int = 8,
    mode: str = "image",
) -> dict[str, Any]:
    """Read-only, zero-charge model catalog fetch with pagination, strict parsing & SSRF protection."""
    from app import cloud_http
    from app.logging_setup import register_secret
    from app.storage import _validate_cloud_base_url

    zero_charge_notice = "仅拉取只读模型清单或无副作用元信息，不会发起真实生图或生视频扣费请求。"
    req_mode = (mode or "image").strip().lower()
    raw_proto = (protocol or "auto").strip().lower()
    raw_auth = (auth_mode or "auto").strip().lower()
    raw_base = (api_base or "").strip()
    is_exact = bool(exact_url) or raw_base.endswith("#")
    clean_base = _validate_cloud_base_url(raw_base, allow_private_lan=allow_private_lan, allow_query=True)
    clean_key = (api_key or "").strip()
    if not clean_base:
        raise ValueError("请先填写云端接口地址（例如 https://api.openai.com/v1）")
    if any(ch in clean_key for ch in ("\r", "\n", "\x00")):
        raise ValueError("云端 API Key 包含非法控制字符")

    query_secrets, has_query_key = _extract_url_query_secrets(raw_base, clean_base)
    for qs in query_secrets:
        register_secret(qs)

    eff_proto = cloud_http.resolve_cloud_image_protocol(clean_base, "", raw_proto)
    label_zh = _PROTOCOL_LABELS_ZH.get(eff_proto, "云端接口")
    if req_mode == "video":
        if eff_proto == "dashscope_image":
            label_zh = "阿里云百炼视频接口"
        elif eff_proto in ("openai_edits", "openai_generations", "openai_chat"):
            label_zh = "云端视频兼容接口"
        elif eff_proto == "gemini_native":
            label_zh = "Gemini 原生接口"
        elif eff_proto in ("bfl_flux", "fal_queue", "pollinations"):
            label_zh = "云端视频接口"
    if eff_proto in ("dashscope_image", "bfl_flux", "fal_queue", "comfyui"):
        return {
            "ok": True,
            "status_code": 0,
            "latency_ms": 0,
            "protocol": eff_proto,
            "protocol_label": label_zh,
            "supported": False,
            "models": [],
            "model_count": 0,
            "model_buckets": {"image": [], "video": [], "chat": []},
            "skipped_count": 0,
            "truncated": False,
            "error_category": "",
            "trace_ids": {},
            "message": f"{label_zh} 未提供免费的统一模型列表接口；为避免误扣费，请直接从下拉预设选择或手动填写模型名。",
            "zero_charge_notice": zero_charge_notice,
        }

    key_optional = cloud_http.is_cloud_key_optional(clean_base, "", eff_proto, raw_auth)
    if not clean_key and not key_optional and not has_query_key:
        raise ValueError("请先填写云端 API Key（或先保存过密钥后再拉取模型列表）")

    key_pool = cloud_http.split_key_pool(clean_key, key_pool_mode)
    probe_key = key_pool[0] if key_pool else clean_key
    probe_url = _build_cloud_probe_url(clean_base, "", eff_proto, is_exact)
    allow_loopback = cloud_http.is_loopback_host(clean_base)

    _use_proxy, safe_ips, block_reason = cloud_http.resolve_request_targets(
        probe_url,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
    )
    if not safe_ips:
        raise ValueError(block_reason or "云端接口地址解析到受保护的内网或非法地址，已出于安全原因拦截")

    probe_secrets, _ = _extract_url_query_secrets(probe_url)
    all_secrets = tuple(dict.fromkeys([clean_key, probe_key, *key_pool, *query_secrets, *probe_secrets]))
    res = _single_key_cloud_probe(
        clean_base=clean_base,
        probe_url=probe_url,
        clean_model="",
        eff_proto=eff_proto,
        raw_auth=raw_auth,
        key_optional=key_optional,
        has_query_key=has_query_key,
        probe_key=probe_key,
        all_secrets=all_secrets,
        safe_ips=safe_ips,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
        is_exact=is_exact,
        custom_headers=custom_headers,
        max_bytes=_MAX_MODEL_LIST_BYTES,
        max_pages=max_pages,
        no_store=True,
    )
    return {
        "ok": bool(res.get("ok")),
        "status_code": int(res.get("status_code") or 0),
        "latency_ms": int(res.get("latency_ms") or 0),
        "protocol": eff_proto,
        "protocol_label": label_zh,
        "supported": True,
        "models": list(res.get("models") or []),
        "model_count": int(res.get("model_count") or 0),
        "model_buckets": dict(res.get("model_buckets") or {"image": [], "video": [], "chat": []}),
        "skipped_count": int(res.get("skipped_count") or 0),
        "truncated": bool(res.get("truncated")),
        "error_category": str(res.get("error_category") or ""),
        "trace_ids": dict(res.get("trace_ids") or {}),
        "message": str(res.get("message") or ""),
        "zero_charge_notice": zero_charge_notice,
    }


def test_cloud_connection(
    api_base: str,
    api_key: str,
    model: str = "gpt-image-1",
    *,
    protocol: str = "auto",
    auth_mode: str = "auto",
    key_pool_mode: str = "client_rotate",
    exact_url: bool = False,
    allow_private_lan: bool = False,
    check_all_keys: bool = False,
    custom_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Perform a zero-charge, zero-false-positive, SSRF-safe connectivity & auth check."""
    from app import cloud_http
    from app.logging_setup import register_secret
    from app.storage import _validate_cloud_base_url, mask_secret

    raw_proto = (protocol or "auto").strip().lower()
    raw_auth = (auth_mode or "auto").strip().lower()
    raw_base = (api_base or "").strip()
    is_exact = bool(exact_url) or raw_base.endswith("#")
    clean_base = _validate_cloud_base_url(
        raw_base,
        allow_private_lan=allow_private_lan,
        allow_query=True,
    )
    clean_key = (api_key or "").strip()
    clean_model = (model or "").strip()
    if not clean_base:
        raise ValueError("请先填写云端接口地址（例如 https://api.openai.com/v1）")

    query_secrets, has_query_key = _extract_url_query_secrets(raw_base, clean_base)
    for qs in query_secrets:
        register_secret(qs)

    eff_proto = cloud_http.resolve_cloud_image_protocol(clean_base, clean_model, raw_proto)
    key_optional = cloud_http.is_cloud_key_optional(clean_base, clean_model, eff_proto, raw_auth)
    if not clean_key and not key_optional and not has_query_key:
        raise ValueError("请先填写云端 API Key（或先保存过密钥后再测试）")
    if any(ch in clean_key for ch in ("\r", "\n", "\x00")):
        raise ValueError("云端 API Key 包含非法控制字符")

    key_pool = cloud_http.split_key_pool(clean_key, key_pool_mode)
    probe_url = _build_cloud_probe_url(clean_base, clean_model, eff_proto, is_exact)
    allow_loopback = cloud_http.is_loopback_host(clean_base)

    _use_proxy, safe_ips, block_reason = cloud_http.resolve_request_targets(
        probe_url,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
    )
    if not safe_ips:
        raise ValueError(block_reason or "云端接口地址解析到受保护的内网或非法地址，已出于安全原因拦截")

    probe_secrets, _ = _extract_url_query_secrets(probe_url)
    all_secrets = tuple(dict.fromkeys([clean_key, *key_pool, *query_secrets, *probe_secrets]))

    keys_to_probe = (key_pool[:20] if (check_all_keys and len(key_pool) > 1) else ([key_pool[0]] if key_pool else [clean_key]))

    def _probe_idx(item: tuple[int, str]) -> dict[str, Any]:
        idx, k = item
        r = _single_key_cloud_probe(
            clean_base=clean_base,
            probe_url=probe_url,
            clean_model=clean_model,
            eff_proto=eff_proto,
            raw_auth=raw_auth,
            key_optional=key_optional,
            has_query_key=has_query_key,
            probe_key=k,
            all_secrets=all_secrets,
            safe_ips=safe_ips,
            allow_loopback=allow_loopback,
            allow_private_lan=allow_private_lan,
            is_exact=is_exact,
            custom_headers=custom_headers,
            max_bytes=_MAX_PROBE_BYTES,
            max_pages=8,
            no_store=True,
        )
        return {
            "index": idx,
            "masked": mask_secret(k) if k else ("URL?key" if has_query_key else "免密钥"),
            "result": r,
        }

    if len(keys_to_probe) > 1:
        with ThreadPoolExecutor(max_workers=min(3, len(keys_to_probe))) as ex:
            items = list(ex.map(_probe_idx, enumerate(keys_to_probe)))
    else:
        items = [_probe_idx((0, keys_to_probe[0]))]

    key_results: list[dict[str, Any]] = []
    primary_res: dict[str, Any] | None = None
    ok_count = 0
    for it in items:
        r = it["result"]
        if r.get("ok"):
            ok_count += 1
            if primary_res is None:
                primary_res = r
        key_results.append(
            {
                "index": it["index"],
                "masked": it["masked"],
                "ok": bool(r.get("ok")),
                "status_code": int(r.get("status_code") or 0),
                "latency_ms": int(r.get("latency_ms") or 0),
                "error_category": str(r.get("error_category") or ""),
                "message": str(r.get("message") or ""),
            }
        )
    if primary_res is None:
        primary_res = items[0]["result"]

    out = dict(primary_res)
    out.pop("models", None)
    total_keys = len(key_pool) if key_pool else (1 if (clean_key or has_query_key) else 0)
    out["key_count"] = total_keys
    out["key_results"] = key_results
    if len(keys_to_probe) > 1:
        cap_note = (
            f"（共填写 {total_keys} 把，受安全上限限制仅检测前 {len(keys_to_probe)} 把）"
            if (check_all_keys and total_keys > len(keys_to_probe))
            else ""
        )
        out["message"] = f"共检测 {len(keys_to_probe)} 把密钥，其中 {ok_count} 把可用。{cap_note}" + (
            f"（{primary_res.get('message', '')}）" if ok_count > 0 else f"（首条错误：{primary_res.get('message', '')}）"
        )
        out["ok"] = ok_count > 0
    elif len(key_pool) > 1 and not check_all_keys:
        out["message"] = f"{out.get('message', '')}（共填写 {len(key_pool)} 把密钥，本次仅检测第 1 把；可开启逐把检测排查其余密钥）"
    return out


def _check_models_dir_safety(raw_dir: str) -> str:
    clean = normalize_qil_path_input(raw_dir)
    if not clean or "\x00" in clean or clean.startswith(("\\\\", "//")):
        return "unsafe"
    p = Path(clean)
    if not p.is_absolute() or p.drive.startswith("\\\\"):
        return "unsafe"
    if _has_junction_or_unc_ancestor(p):
        return "unsafe"
    if p.drive:
        dtype = _win_drive_type(f"{p.drive}\\")
        if dtype == DRIVE_REMOTE:
            return "unsafe"
    # Resolve the deepest existing ancestor to block symlinks/reparse points leading to UNC or DRIVE_REMOTE
    cur = p
    for _ in range(64):
        try:
            if cur.exists():
                resolved = cur.resolve(strict=True)
                resolved_str = str(resolved)
                if resolved_str.startswith(("\\\\", "//")) or resolved.drive.startswith("\\\\"):
                    return "unsafe"
                if resolved.drive:
                    dtype = _win_drive_type(f"{resolved.drive}\\")
                    if dtype == DRIVE_REMOTE:
                        return "unsafe"
                if not resolved.is_dir():
                    return "not_dir"
                return "ok"
        except OSError:
            return "unsafe"
        if cur.parent == cur:
            break
        cur = cur.parent
    return "unsafe"


def _is_safe_models_dir(raw_dir: str) -> bool:
    return _check_models_dir_safety(raw_dir) == "ok"


_SETUP_STEP_LABELS = {
    "uv": "下载便携 Python 管理器 (uv)",
    "comfy": "下载 ComfyUI 核心引擎",
    "python": "安装独立 Python 3.12 环境",
    "deps": "安装 PyTorch CUDA 13 加速库",
}


def _friendly_setup_step(step_id: str, detail: str) -> str:
    if step_id in _SETUP_STEP_LABELS:
        base = _SETUP_STEP_LABELS[step_id]
        return f"{base}（{detail}）" if detail else base
    if step_id.startswith("model:"):
        fname = step_id[len("model:"):]
        return f"下载模型权重 {fname}" + (f"（{detail}）" if detail else "")
    return f"{step_id} {detail}".strip()


_MODEL_SCAN_SUBDIRS: tuple[str, ...] = ("diffusion_models", "text_encoders", "vae")


def _measure_models_downloaded_gb(models_dir: Path) -> float:
    total = 0
    try:
        if _is_link_or_junction(models_dir) or not models_dir.is_dir():
            return 0.0
    except OSError:
        return 0.0
    scan_dirs: list[Path] = [models_dir]
    for sub_name in _MODEL_SCAN_SUBDIRS:
        sub = models_dir / sub_name
        try:
            if not _is_link_or_junction(sub) and sub.is_dir():
                scan_dirs.append(sub)
        except OSError:
            continue
    for sdir in scan_dirs:
        try:
            for p in sdir.iterdir():
                if _is_link_or_junction(p):
                    continue
                if p.suffix.lower() not in (".safetensors", ".part"):
                    continue
                try:
                    if p.is_file():
                        total += p.stat().st_size
                except OSError:
                    pass
        except OSError:
            pass
    return round(total / (1024**3), 2)


_MAX_SDCPP_ZIP_ENTRIES = 200
_MAX_SDCPP_ZIP_FILE_BYTES = 256 * 1024 * 1024
_MAX_SDCPP_ZIP_TOTAL_BYTES = 512 * 1024 * 1024
_MAX_SDCPP_ZIP_RATIO = 100.0
_MAX_UNKNOWN_DOWNLOAD_BYTES = 512 * 1024 * 1024
_MAX_HTTP_INT_DIGITS = 20
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)


def _replace_file_with_retry(src: Path, dst: Path, *, attempts: int = 8) -> None:
    last_err: OSError | None = None
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if not (isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33)):
                raise
            last_err = exc
            time.sleep(0.02 * (attempt + 1))
    if last_err is not None:
        raise last_err


class _NonRetryableDownloadError(RuntimeError):
    """Raised when retrying a download cannot succeed (permanent 4xx, SSRF block, size/hash violation)."""


def _sha256_file(path: Path, *, cancel_event: threading.Event | None = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("已取消下载校验")
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _mkdtemp_near(preferred_parent: Path, fallback_dir: Path, prefix: str) -> Path:
    try:
        return Path(tempfile.mkdtemp(prefix=prefix, dir=str(preferred_parent)))
    except PermissionError:
        return Path(tempfile.mkdtemp(prefix=prefix, dir=str(fallback_dir)))


def _norm_zip_entry_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).rstrip(" .").casefold()


def _unlink_file_with_retry(path: Path, *, attempts: int = 8) -> None:
    last_err: OSError | None = None
    for attempt in range(attempts):
        try:
            path.unlink(missing_ok=True)
            return
        except OSError as exc:
            if not (isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33)):
                raise
            last_err = exc
            time.sleep(0.02 * (attempt + 1))
    if last_err is not None:
        raise last_err


def _commit_staged_files_atomic(
    staged_files: list[Path],
    dst_resolved: Path,
    staging_resolved: Path,
    *,
    exe_staged_name: str,
    cancel_event: threading.Event | None = None,
    cancel_msg: str = "已取消解压",
) -> None:
    """Move staged files into `dst_resolved` with executable-last ordering and rollback on failure/cancel."""
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError(cancel_msg)
    ordered = [f for f in staged_files if f.name != exe_staged_name] + [
        f for f in staged_files if f.name == exe_staged_name
    ]
    backup_dir = _mkdtemp_near(staging_resolved.parent, dst_resolved, ".rollback_bak_")
    replaced_backups: list[tuple[Path, Path]] = []
    created_targets: list[Path] = []
    try:
        try:
            for idx, src_file in enumerate(ordered):
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError(cancel_msg)
                dst_file = dst_resolved / src_file.name
                if _has_junction_or_unc_ancestor(dst_file):
                    raise ValueError(f"目标路径包含不安全的符号链接或目录联接：{dst_file.name}")
                if dst_file.is_dir():
                    raise ValueError(f"目标路径已被同名文件夹占用：{dst_file.name}")
                if dst_file.exists():
                    bak_file = backup_dir / f"{idx}_{src_file.name}.bak"
                    shutil.copy2(dst_file, bak_file)
                    _replace_file_with_retry(src_file, dst_file)
                    replaced_backups.append((dst_file, bak_file))
                else:
                    _replace_file_with_retry(src_file, dst_file)
                    created_targets.append(dst_file)
        except BaseException:
            for dst_file in reversed(created_targets):
                try:
                    _unlink_file_with_retry(dst_file)
                except OSError as exc:
                    _log.error("rollback failed for %s: %s", dst_file, exc)
            for dst_file, bak_file in reversed(replaced_backups):
                try:
                    if bak_file.is_file():
                        _replace_file_with_retry(bak_file, dst_file)
                except OSError as exc:
                    _log.error("rollback failed for %s: %s", dst_file, exc)
            raise
    finally:
        shutil.rmtree(backup_dir, ignore_errors=True)


def _extract_sdcpp_zip_safe(
    zip_path: Path,
    dst_dir: Path,
    *,
    allowed_exe_names: set[str] | None = None,
    missing_label: str = "sd-cli.exe",
    cancel_event: threading.Event | None = None,
) -> Path:
    """Safely extract a binary archive via staging dir with Zip Slip, Zip-bomb, symlink, cancel & rollback guards."""
    raw_target_names = allowed_exe_names if allowed_exe_names is not None else ALLOWED_SDCPP_NAMES
    target_names = {_norm_zip_entry_key(n) for n in raw_target_names}
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("已取消引擎解压")
    if _has_junction_or_unc_ancestor(dst_dir):
        raise ValueError("安全限制：解压目标目录不能经过符号链接、目录联接或网络共享路径")
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_resolved = dst_dir.resolve()
    staging_dir = _mkdtemp_near(dst_resolved.parent, dst_resolved, ".sdcpp_extract_")
    staging_resolved = staging_dir.resolve()
    exe_staged_name: str | None = None
    try:
        seen_names: set[str] = set()
        entry_count = 0
        total_written = 0
        staged_files: list[Path] = []
        with zipfile.ZipFile(zip_path, "r") as zf:
            # Pre-scan central directory to catch duplicates & Unicode NFC/NFD collisions before writing (CS-NET-06)
            valid_entries: list[tuple[zipfile.ZipInfo, str]] = []
            for info in zf.infolist():
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("已取消引擎解压")
                entry_count += 1
                if entry_count > _MAX_SDCPP_ZIP_ENTRIES:
                    raise ValueError(f"压缩包文件数量超过安全上限（{_MAX_SDCPP_ZIP_ENTRIES}）")
                member_name = info.filename.replace("\\", "/")
                if info.is_dir() or member_name.endswith("/"):
                    continue
                if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    continue
                if (
                    not member_name
                    or member_name.startswith("/")
                    or "\x00" in member_name
                    or ":" in member_name
                    or ".." in member_name.split("/")
                ):
                    raise ValueError(f"压缩包包含不安全路径：{info.filename}")
                if info.file_size > _MAX_SDCPP_ZIP_FILE_BYTES:
                    raise ValueError(f"压缩包单个文件超出大小上限：{info.filename}")
                if info.compress_size > 0 and info.file_size > 1024 * 1024:
                    if (info.file_size / float(info.compress_size)) > _MAX_SDCPP_ZIP_RATIO:
                        raise ValueError(f"压缩包压缩比异常（疑似炸弹文件）：{info.filename}")
                flat_name = Path(member_name).name
                if not flat_name or "\x00" in flat_name or flat_name in (".", "..") or _is_unsafe_win_filename(flat_name):
                    raise ValueError(f"压缩包包含非法文件名：{info.filename}")
                norm_key = _norm_zip_entry_key(flat_name)
                if norm_key in seen_names:
                    raise ValueError(f"压缩包内存在同名或 Unicode 规范化冲突文件：{flat_name}")
                seen_names.add(norm_key)
                valid_entries.append((info, flat_name))

            for info, flat_name in valid_entries:
                target = (staging_resolved / flat_name).resolve()
                if not target.is_relative_to(staging_resolved):
                    raise ValueError(f"压缩包路径越界：{info.filename}")
                file_written = 0
                with zf.open(info, "r") as src_fh, open(target, "wb") as out_fh:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise InterruptedError("已取消引擎解压")
                        chunk = src_fh.read(65536)
                        if not chunk:
                            break
                        file_written += len(chunk)
                        total_written += len(chunk)
                        if file_written > _MAX_SDCPP_ZIP_FILE_BYTES or total_written > _MAX_SDCPP_ZIP_TOTAL_BYTES:
                            raise ValueError("压缩包解压体积超过安全上限")
                        if info.compress_size > 0 and file_written > 1024 * 1024:
                            if (file_written / float(info.compress_size)) > _MAX_SDCPP_ZIP_RATIO:
                                raise ValueError(f"压缩包实际解压比异常（疑似炸弹文件）：{info.filename}")
                        out_fh.write(chunk)
                staged_files.append(target)
                norm_flat = _norm_zip_entry_key(flat_name)
                if norm_flat in target_names:
                    is_win = platform.system() == "Windows"
                    if not is_win:
                        target.chmod(target.stat().st_mode | 0o755)
                    if exe_staged_name is None or (
                        is_win
                        and norm_flat.endswith(".exe")
                        and not _norm_zip_entry_key(exe_staged_name).endswith(".exe")
                    ) or (
                        not is_win
                        and not norm_flat.endswith(".exe")
                        and _norm_zip_entry_key(exe_staged_name).endswith(".exe")
                    ):
                        exe_staged_name = flat_name

        if exe_staged_name is None:
            raise RuntimeError(f"解压后的压缩包中未找到 {missing_label} 程序文件")

        _commit_staged_files_atomic(
            staged_files,
            dst_resolved,
            staging_resolved,
            exe_staged_name=exe_staged_name,
            cancel_event=cancel_event,
            cancel_msg="已取消引擎解压",
        )
        exe_final = (dst_resolved / exe_staged_name).resolve()
        if not exe_final.is_file():
            raise RuntimeError(f"解压后的压缩包中未找到 {missing_label} 程序文件")
        return exe_final
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def _build_sdcpp_model_url(spec: dict[str, Any], source: str) -> str:
    base = HF_MIRROR_BASE if source == "mirror" else HF_OFFICIAL_BASE
    return f"{base.rstrip('/')}/{SDCPP_MODEL_REPO}/resolve/main/{spec['rel']}"


def describe_ffmpeg_path_error(raw: str | Path | None) -> str | None:
    """Return a plain-Chinese validation error for a user-supplied FFmpeg path, or None if valid."""
    from app.video_transcoder import ALLOWED_FFMPEG_NAMES

    return _describe_exe_path_error(
        raw,
        set(ALLOWED_FFMPEG_NAMES),
        label_zh="FFmpeg 动图工具",
        example_zh=r"D:\tools\ffmpeg\ffmpeg.exe",
        exe_display="ffmpeg.exe",
    )


def _extract_ffmpeg_zip_safe(
    zip_path: Path,
    dst_dir: Path,
    *,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Safely extract ffmpeg executable (+ sibling DLL/LICENSE files) with Zip Slip, bomb, cancel & rollback guards."""
    from app.video_transcoder import ALLOWED_FFMPEG_NAMES

    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("已取消 FFmpeg 解压")
    if _has_junction_or_unc_ancestor(dst_dir):
        raise ValueError("安全限制：FFmpeg 解压目标目录不能经过符号链接、目录联接或网络共享路径")
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_resolved = dst_dir.resolve()
    staging_dir = _mkdtemp_near(dst_resolved.parent, dst_resolved, ".ffmpeg_extract_")
    staging_resolved = staging_dir.resolve()
    norm_allowed_ffmpeg = {_norm_zip_entry_key(n) for n in ALLOWED_FFMPEG_NAMES}
    exe_staged_name: str | None = None
    try:
        seen_names: set[str] = set()
        entry_count = 0
        total_written = 0
        staged_files: list[Path] = []
        with zipfile.ZipFile(zip_path, "r") as zf:
            # Pre-scan central directory for collisions, NFC/NFD overlaps, and disallowed paths (CS-NET-06, SRV-11)
            valid_entries: list[tuple[zipfile.ZipInfo, str, str]] = []
            for info in zf.infolist():
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("已取消 FFmpeg 解压")
                entry_count += 1
                if entry_count > _MAX_FFMPEG_ZIP_ENTRIES:
                    raise ValueError(f"FFmpeg 压缩包文件数量超过安全上限（{_MAX_FFMPEG_ZIP_ENTRIES}）")
                member_name = info.filename.replace("\\", "/")
                if info.is_dir() or member_name.endswith("/"):
                    continue
                if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    continue
                if (
                    not member_name
                    or member_name.startswith("/")
                    or "\x00" in member_name
                    or ":" in member_name
                    or ".." in member_name.split("/")
                ):
                    raise ValueError(f"FFmpeg 压缩包包含不安全路径：{info.filename}")
                if info.file_size > _MAX_FFMPEG_ZIP_FILE_BYTES:
                    raise ValueError(f"FFmpeg 压缩包单个文件超出大小上限：{info.filename}")
                if info.compress_size > 0 and info.file_size > 1024 * 1024:
                    if (info.file_size / float(info.compress_size)) > _MAX_FFMPEG_ZIP_RATIO:
                        raise ValueError(f"FFmpeg 压缩包压缩比异常：{info.filename}")

                flat_name = Path(member_name).name
                if not flat_name or "\x00" in flat_name or flat_name in (".", "..") or _is_unsafe_win_filename(flat_name):
                    raise ValueError(f"FFmpeg 压缩包包含非法文件名：{info.filename}")
                norm_key = _norm_zip_entry_key(flat_name)
                is_license = norm_key in _ALLOWED_LICENSE_NAMES
                is_wanted = norm_key in norm_allowed_ffmpeg or norm_key.endswith(".dll") or is_license
                if not is_wanted:
                    continue
                if norm_key in seen_names:
                    if is_license:
                        continue
                    raise ValueError(f"FFmpeg 压缩包内存在同名或 Unicode 规范化冲突文件：{flat_name}")
                seen_names.add(norm_key)
                valid_entries.append((info, flat_name, norm_key))

            for info, flat_name, norm_key in valid_entries:
                target = (staging_resolved / flat_name).resolve()
                if not target.is_relative_to(staging_resolved):
                    raise ValueError(f"FFmpeg 压缩包路径越界：{info.filename}")
                file_written = 0
                with zf.open(info, "r") as src_fh, open(target, "wb") as out_fh:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise InterruptedError("已取消 FFmpeg 解压")
                        chunk = src_fh.read(65536)
                        if not chunk:
                            break
                        file_written += len(chunk)
                        total_written += len(chunk)
                        if file_written > _MAX_FFMPEG_ZIP_FILE_BYTES or total_written > _MAX_FFMPEG_ZIP_TOTAL_BYTES:
                            raise ValueError("FFmpeg 压缩包解压体积超过安全上限")
                        if info.compress_size > 0 and file_written > 1024 * 1024:
                            if (file_written / float(info.compress_size)) > _MAX_FFMPEG_ZIP_RATIO:
                                raise ValueError(f"FFmpeg 压缩包实际解压比异常：{info.filename}")
                        out_fh.write(chunk)
                staged_files.append(target)
                if norm_key in norm_allowed_ffmpeg:
                    is_win = platform.system() == "Windows"
                    if not is_win:
                        target.chmod(target.stat().st_mode | 0o755)
                    if exe_staged_name is None or (
                        is_win
                        and norm_key.endswith(".exe")
                        and not _norm_zip_entry_key(exe_staged_name).endswith(".exe")
                    ) or (
                        not is_win
                        and not norm_key.endswith(".exe")
                        and _norm_zip_entry_key(exe_staged_name).endswith(".exe")
                    ):
                        exe_staged_name = flat_name

        if exe_staged_name is None:
            raise RuntimeError("解压后的 FFmpeg 压缩包中未找到 ffmpeg.exe 程序文件")

        _commit_staged_files_atomic(
            staged_files,
            dst_resolved,
            staging_resolved,
            exe_staged_name=exe_staged_name,
            cancel_event=cancel_event,
            cancel_msg="已取消 FFmpeg 解压",
        )
        exe_final = (dst_resolved / exe_staged_name).resolve()
        if not exe_final.is_file():
            raise RuntimeError("解压后的 FFmpeg 压缩包中未找到 ffmpeg.exe 程序文件")
        return exe_final
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def _build_subprocess_proxy_env(base_env: dict[str, str], probe_url: str = HF_OFFICIAL_BASE) -> dict[str, str]:
    """Propagate Windows registry/PAC proxy settings into child installer env if unset (CS-NET-09)."""
    out = dict(base_env)
    lower_keys = {k.lower() for k, v in out.items() if str(v or "").strip()}
    has_explicit_proxy = bool(lower_keys & {"http_proxy", "https_proxy", "all_proxy", "socks_proxy"})
    if not has_explicit_proxy:
        try:
            from app import cloud_http

            resolved = cloud_http.resolve_proxy_config(probe_url)
            http_px = str(resolved.get("http") or "").strip()
            https_px = str(resolved.get("https") or "").strip()
            if http_px:
                out["HTTP_PROXY"] = http_px
                out["http_proxy"] = http_px
            if https_px:
                out["HTTPS_PROXY"] = https_px
                out["https_proxy"] = https_px
        except Exception:
            pass
    if any(out.get(k) for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")):
        cur_no = str(out.get("NO_PROXY") or out.get("no_proxy") or "").strip()
        parts = [p.strip() for p in re.split(r"[,;\s]+", cur_no) if p.strip()]
        low_parts = {p.lower() for p in parts}
        for local_tok in ("localhost", "127.0.0.1", "::1"):
            if local_tok not in low_parts:
                parts.append(local_tok)
        joined = ",".join(parts)
        out["NO_PROXY"] = joined
        out["no_proxy"] = joined
    return out


class LocalSetupRunner:
    """Background resumable local engine installer supporting both `qil.exe setup` and pure-Python `sd-cli` downloads."""

    def __init__(self, on_complete: Callable[[dict[str, Any]], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._sealed = False
        self._finalizing = False
        self._thread: threading.Thread | None = None
        self._active_proc: subprocess.Popen[bytes] | None = None
        self._on_complete = on_complete
        self._state: dict[str, Any] = {
            "running": False,
            "engine": "qil",
            "status": "idle",  # idle | running | completed | failed | cancelled
            "stageText": "",
            "lastLine": "",
            "progressPct": 0,
            "stepsDone": 0,
            "stepsTotal": 7,
            "downloadedGb": 0.0,
            "runtimeDir": "",
            "modelsDir": "",
            "qilPath": "",
            "sdcppPath": "",
            "ffmpegPath": "",
            "source": "mirror",
            "speed": "turbo",
            "error": None,
            "startedAt": 0.0,
            "finishedAt": 0.0,
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def _notify_complete(self, status_snapshot: dict[str, Any] | None = None) -> None:
        cb = self._on_complete
        if not callable(cb):
            return
        try:
            payload = dict(status_snapshot) if status_snapshot is not None else self.get_status()
            cb(payload)
        except Exception as exc:
            _log.exception("setup on_complete callback failed: %s", exc)

    @staticmethod
    def _terminate_proc(
        proc: subprocess.Popen[bytes],
        *,
        grace_sec: float = 1.5,
        close_pipes: bool = True,
    ) -> None:
        if not close_pipes and "close_pipes" in inspect.signature(terminate_process_tree).parameters:
            terminate_process_tree(proc, grace_sec=grace_sec, close_pipes=False)  # type: ignore[call-arg]
            return
        terminate_process_tree(proc, grace_sec=grace_sec)

    def cancel(self) -> bool:
        proc: subprocess.Popen[bytes] | None = None
        with self._lock:
            if not self._state["running"] or self._finalizing:
                return False
            self._cancel.set()
            self._state["stageText"] = "正在取消模型安装…"
            proc = self._active_proc
        if proc is not None:
            try:
                self._terminate_proc(proc, close_pipes=False)
            except OSError:
                pass
        return True

    def shutdown(self, timeout: float = 3.0) -> None:
        with self._lock:
            self._sealed = True
            self._cancel.set()
            proc = self._active_proc
            th = self._thread
        if proc is not None:
            try:
                self._terminate_proc(proc, grace_sec=min(1.5, max(0.2, timeout)), close_pipes=False)
            except OSError:
                pass
        if th is not None and th.is_alive():
            th.join(timeout=timeout)

    def start(
        self,
        qil_path: Path,
        models_dir: str,
        runtime_dir: str | None = None,
        source: str = "mirror",
        speed: str = "turbo",
    ) -> dict[str, Any]:
        if source not in ("mirror", "official"):
            raise ValueError("下载源仅支持 mirror（国内镜像）或 official（官方源）")
        if speed not in ("turbo", "base"):
            speed = "turbo"
        clean_models = normalize_qil_path_input(models_dir)
        if not _is_safe_models_dir(clean_models):
            raise ValueError("模型保存目录必须是本机固定硬盘上的绝对路径（不支持网络共享路径）")
        clean_runtime = normalize_qil_path_input(runtime_dir) if runtime_dir else ""
        if clean_runtime and not _is_safe_models_dir(clean_runtime):
            raise ValueError("运行环境保存目录必须是本机固定硬盘上的绝对路径（不支持网络共享路径）")

        th = threading.Thread(
            target=self._run,
            args=(qil_path, clean_models, clean_runtime, source, speed),
            name="naiwa-local-setup",
            daemon=True,
        )
        with self._lock:
            if self._sealed:
                raise RuntimeError("软件正在关闭，已拒绝启动新的本地安装任务")
            if self._state["running"]:
                raise ValueError(_INSTALL_BUSY_ERROR)
            self._cancel.clear()
            self._finalizing = False
            self._state = {
                "running": True,
                "engine": "qil",
                "status": "running",
                "stageText": "正在启动一键安装（自动配置运行环境与模型权重，支持断点续传）…",
                "lastLine": "",
                "progressPct": 3,
                "stepsDone": 0,
                "stepsTotal": 7,
                "downloadedGb": _measure_models_downloaded_gb(Path(clean_models)),
                "runtimeDir": clean_runtime,
                "modelsDir": clean_models,
                "qilPath": str(qil_path),
                "sdcppPath": "",
                "ffmpegPath": "",
                "source": source,
                "speed": speed,
                "error": None,
                "startedAt": time.time(),
                "finishedAt": 0.0,
            }
            self._thread = th
            try:
                th.start()
            except Exception as exc:
                self._state.update(
                    running=False,
                    status="failed",
                    error=str(exc)[:260],
                    finishedAt=time.time(),
                )
                self._thread = None
                raise
        return self.get_status()

    def _run(
        self,
        qil_path: Path,
        models_dir: str,
        runtime_dir: str,
        source: str,
        speed: str,
    ) -> None:
        cmd = [
            str(qil_path),
            "setup",
            "--models-dir",
            models_dir,
            "--source",
            source,
            "--speed",
            speed,
        ]
        if runtime_dir:
            cmd.extend(["--runtime-dir", runtime_dir])
        env = _build_subprocess_proxy_env(
            dict(os.environ),
            probe_url=(HF_MIRROR_BASE if source == "mirror" else HF_OFFICIAL_BASE),
        )
        env["QIL_VERBOSE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        kwargs: dict[str, Any] = {}
        if platform.system() == "Windows":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        elif os.name != "nt":
            kwargs["start_new_session"] = True
        proc: subprocess.Popen[bytes] | None = None
        reader: threading.Thread | None = None
        reader_fd: int | None = None
        stop_reader = threading.Event()
        lines_lock = threading.Lock()
        last_lines: list[str] = []
        done_steps: set[str] = set()
        models_path = Path(models_dir)
        registry = get_global_process_registry()
        _log.info("qil setup started source=%s speed=%s", source, speed)
        try:
            models_path.mkdir(parents=True, exist_ok=True)
            if runtime_dir:
                Path(runtime_dir).mkdir(parents=True, exist_ok=True)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                **kwargs,
            )
            registered_ok = registry.register(proc, kind="setup", job_id="qil_setup")
            with self._lock:
                self._active_proc = proc
                is_sealed_now = self._sealed
            aborted_early = not registered_ok or is_sealed_now or self._cancel.is_set()
            if aborted_early:
                self._cancel.set()
                self._terminate_proc(proc, close_pipes=False)
            assert proc.stdout is not None

            def _read_stream(fd: int) -> None:
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                buf = ""

                def _consume_line(raw_ln: str) -> None:
                    clean = raw_ln.strip()
                    if not clean:
                        return
                    with lines_lock:
                        last_lines.append(clean[:220])
                        if len(last_lines) > 40:
                            del last_lines[:15]
                    # Parse qil-cli step markers: `… <id> <detail>`, `✓ <id>`, `· <id> already ...`
                    if clean.startswith(("✓ ", "· ", "… ")):
                        mark = clean[0]
                        rest = clean[2:].strip().split(" ", 1)
                        step_id = rest[0]
                        detail = rest[1].strip() if len(rest) > 1 else ""
                        with lines_lock:
                            if mark in ("✓", "·") and step_id != "ready.":
                                done_steps.add(step_id)
                            steps_count = len(done_steps)
                        friendly = _friendly_setup_step(step_id, detail)
                        pct = min(96, max(5, int((steps_count / 7.0) * 92) + (4 if mark == "…" else 0)))
                        with self._lock:
                            self._state["stepsDone"] = min(7, steps_count)
                            self._state["progressPct"] = max(self._state["progressPct"], pct)
                            self._state["lastLine"] = clean[:180]
                            self._state["stageText"] = (
                                f"已完成：{friendly}" if mark in ("✓", "·") else f"正在进行：{friendly}"
                            )
                    else:
                        with self._lock:
                            self._state["lastLine"] = clean[:180]

                try:
                    while True:
                        if os.name == "nt":
                            import ctypes.wintypes as wt
                            import msvcrt

                            try:
                                handle = msvcrt.get_osfhandle(fd)
                            except (OSError, ValueError):
                                break
                            assert _PEEK_NAMED_PIPE is not None
                            avail = wt.DWORD(0)
                            if not _PEEK_NAMED_PIPE(wt.HANDLE(handle), None, 0, None, ctypes.byref(avail), None):
                                break
                            if avail.value == 0:
                                if stop_reader.is_set():
                                    break
                                stop_reader.wait(0.08)
                                continue
                            chunk = os.read(fd, min(4096, int(avail.value)))
                        else:
                            import select

                            rlist, _, _ = select.select([fd], [], [], 0.08)
                            if not rlist:
                                if stop_reader.is_set():
                                    break
                                continue
                            chunk = os.read(fd, 4096)
                        if not chunk:
                            buf += decoder.decode(b"", final=True)
                            break
                        buf += decoder.decode(chunk, final=False)
                        if len(buf) > 16384:
                            buf = buf[-8192:]
                        parts = re.split(r"[\r\n]+", buf)
                        buf = parts[-1]
                        for ln in parts[:-1]:
                            _consume_line(ln)
                    if buf.strip():
                        _consume_line(buf)
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

            if not aborted_early:
                try:
                    reader_fd = os.dup(proc.stdout.fileno())
                except (OSError, ValueError):
                    reader_fd = None
                if reader_fd is not None:
                    reader = threading.Thread(target=_read_stream, args=(reader_fd,), daemon=True)
                    try:
                        reader.start()
                        reader_fd = None
                    except Exception:
                        try:
                            os.close(reader_fd)
                        except OSError:
                            pass
                        reader_fd = None
                        reader = None
                        raise

            last_disk_tick = 0.0
            while not aborted_early:
                if self._cancel.is_set():
                    self._terminate_proc(proc, close_pipes=False)
                    break
                now_t = time.time()
                if now_t - last_disk_tick >= 3.0:
                    last_disk_tick = now_t
                    dl_gb = _measure_models_downloaded_gb(models_path)
                    with self._lock:
                        self._state["downloadedGb"] = dl_gb
                        if dl_gb > 0 and self._state["stepsDone"] >= 4:
                            # Smoothly advance 55%..96% based on ~13.6 GB compact weight footprint
                            w_pct = min(96, 55 + int(min(1.0, dl_gb / 13.6) * 41))
                            self._state["progressPct"] = max(self._state["progressPct"], w_pct)
                try:
                    proc.wait(timeout=0.4)
                    break
                except subprocess.TimeoutExpired:
                    continue

            stop_reader.set()
            if reader is not None:
                reader.join(timeout=1.5)
            if reader is None or not reader.is_alive():
                try:
                    proc.stdout.close()
                except OSError:
                    pass

            if self._cancel.is_set():
                _log.info("qil setup cancelled")
                with self._lock:
                    self._state.update(
                        running=False,
                        status="cancelled",
                        stageText="已取消模型安装（下次点击会自动断点续传）",
                        finishedAt=time.time(),
                    )
            elif proc.returncode == 0:
                _log.info("qil setup completed")
                done_dl_gb = _measure_models_downloaded_gb(models_path)
                done_update = {
                    "running": False,
                    "engine": "qil",
                    "status": "completed",
                    "progressPct": 100,
                    "stepsDone": 7,
                    "downloadedGb": done_dl_gb,
                    "modelsDir": str(models_path),
                    "runtimeDir": runtime_dir,
                    "qilPath": str(qil_path),
                    "sdcppPath": "",
                    "ffmpegPath": "",
                    "stageText": "本地运行环境与模型权重安装完成！",
                    "finishedAt": time.time(),
                }
                with self._lock:
                    self._finalizing = True
                    completed_snapshot = {**self._state, **done_update}
                try:
                    self._notify_complete(completed_snapshot)
                finally:
                    with self._lock:
                        self._state.update(done_update)
                        self._finalizing = False
            else:
                with lines_lock:
                    tail = " | ".join(last_lines[-3:]) or f"exit={proc.returncode}"
                _log.error("qil setup failed rc=%s tail=%s", proc.returncode, tail[:260])
                with self._lock:
                    self._state.update(
                        running=False,
                        status="failed",
                        stageText="本地模型安装中断（支持断点续传，检查网络或代理后可重试）",
                        error=tail[:260],
                        finishedAt=time.time(),
                    )
        except Exception as exc:
            _log.exception("qil setup exception: %s", exc)
            with self._lock:
                self._state.update(
                    running=False,
                    status="failed",
                    stageText="本地模型安装异常",
                    error=str(exc)[:260],
                    finishedAt=time.time(),
                )
        finally:
            stop_reader.set()
            if reader_fd is not None:
                try:
                    os.close(reader_fd)
                except OSError:
                    pass
                reader_fd = None
            if proc is not None:
                if proc.poll() is None:
                    try:
                        self._terminate_proc(proc, close_pipes=False)
                    except OSError:
                        pass
                if reader is not None and reader.is_alive():
                    reader.join(timeout=1.5)
                registry.unregister(proc)
                if proc.stdout is not None and (reader is None or not reader.is_alive()):
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
            elif reader is not None and reader.is_alive():
                reader.join(timeout=1.5)
            with self._lock:
                if self._active_proc is proc:
                    self._active_proc = None

    def start_sdcpp(
        self,
        install_dir: str,
        models_dir: str | None = None,
        sdcpp_dir: str | None = None,
        source: str = "mirror",
        speed: str = "turbo",
        existing_sdcpp: Path | None = None,
        existing_models: dict[str, Any] | None = None,
        zip_url_override: str | None = None,
        zip_expected_bytes: int | None = None,
        model_url_builder: Any | None = None,
    ) -> dict[str, Any]:
        """Start pure-Python resumable installation of `sd-cli.exe` + shared Qwen-Image-2.1 safetensors weights."""
        if source not in ("mirror", "official"):
            raise ValueError("下载源仅支持 mirror（国内镜像）或 official（官方源）")
        if speed not in ("turbo", "base"):
            speed = "turbo"
        clean_base = normalize_qil_path_input(install_dir)
        if not _is_safe_models_dir(clean_base):
            raise ValueError("安装目录必须是本机固定硬盘上的绝对路径（不支持网络共享路径）")
        base_path = Path(clean_base)
        clean_models = normalize_qil_path_input(models_dir) if models_dir else str(base_path / "models")
        if not _is_safe_models_dir(clean_models):
            raise ValueError("模型保存目录必须是本机固定硬盘上的绝对路径（不支持网络共享路径）")
        clean_sdcpp_dir = normalize_qil_path_input(sdcpp_dir) if sdcpp_dir else str(base_path / "sdcpp")
        if not _is_safe_models_dir(clean_sdcpp_dir):
            raise ValueError("引擎保存目录必须是本机固定硬盘上的绝对路径（不支持网络共享路径）")
        if existing_sdcpp is None and platform.system() != "Windows" and not zip_url_override:
            raise ValueError("当前一键下载低显存引擎仅内置 Windows Vulkan 版本；macOS/Linux 请先手动安装 sd-cli 后指定路径")

        dit_key = "dit_turbo" if speed == "turbo" else "dit_base"
        model_keys = [dit_key, "llm", "vae"]
        existing_map = existing_models or {}
        tasks: list[tuple[str, str, Path, int]] = []  # (kind, label, dest_path, expected_bytes)
        if existing_sdcpp is None:
            tasks.append(("zip", "低显存兼容引擎 (sd-cli.exe, 33 MB)", Path(clean_sdcpp_dir) / "sd-cli-win-vulkan.zip", zip_expected_bytes if zip_expected_bytes is not None else SDCPP_WIN_VULKAN_ZIP_BYTES))

        for mk in model_keys:
            spec = SDCPP_MODEL_FILES[mk]
            already_path = str(existing_map.get(f"{mk}_path") or "").strip()
            dest = Path(clean_models) / str(spec["rel"])
            if already_path and _weight_file_complete(Path(already_path), spec):
                continue
            if _weight_file_complete(dest, spec):
                continue
            tasks.append((mk, str(spec["label"]), dest, int(spec["expected_bytes"])))

        total_steps = max(1, len(tasks))
        th = threading.Thread(
            target=self._run_sdcpp,
            args=(
                tasks,
                Path(clean_models),
                Path(clean_sdcpp_dir),
                source,
                existing_sdcpp,
                zip_url_override,
                model_url_builder,
            ),
            name="naiwa-sdcpp-setup",
            daemon=True,
        )
        with self._lock:
            if self._sealed:
                raise RuntimeError("软件正在关闭，已拒绝启动新的本地安装任务")
            if self._state["running"]:
                raise ValueError(_INSTALL_BUSY_ERROR)
            self._cancel.clear()
            self._finalizing = False
            self._state = {
                "running": True,
                "engine": "sdcpp",
                "status": "running",
                "stageText": "正在准备下载低显存兼容引擎与模型权重（支持断点续传）…",
                "lastLine": "",
                "progressPct": 2,
                "stepsDone": 0,
                "stepsTotal": total_steps,
                "downloadedGb": _measure_models_downloaded_gb(Path(clean_models)),
                "runtimeDir": clean_sdcpp_dir,
                "modelsDir": clean_models,
                "qilPath": "",
                "sdcppPath": str(existing_sdcpp) if existing_sdcpp else "",
                "ffmpegPath": "",
                "source": source,
                "speed": speed,
                "error": None,
                "startedAt": time.time(),
                "finishedAt": 0.0,
            }
            self._thread = th
            try:
                th.start()
            except Exception as exc:
                self._state.update(
                    running=False,
                    status="failed",
                    error=str(exc)[:260],
                    finishedAt=time.time(),
                )
                self._thread = None
                raise
        return self.get_status()

    def _download_file_resumable(
        self,
        url: str,
        dest_path: Path,
        expected_bytes: int,
        label: str,
        base_pct: float,
        span_pct: float,
        models_dir: Path,
        expected_sha256: str | None = None,
    ) -> None:
        from app import cloud_http
        from app.backends import _is_loopback_host, _safe_http_stream

        if _has_junction_or_unc_ancestor(dest_path.parent):
            raise _NonRetryableDownloadError("安全限制：下载目标目录不能经过符号链接、目录联接或网络共享路径")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = dest_path.with_suffix(dest_path.suffix + ".part")
        validator_path = part_path.with_suffix(part_path.suffix + ".validator")
        for leaf in (dest_path, part_path, validator_path):
            if _is_link_or_junction(leaf):
                raise _NonRetryableDownloadError(f"安全限制：下载目标文件不能是符号链接或目录联接：{leaf.name}")
        max_attempts = 6
        last_err: Exception | None = None
        pin_sha256 = (expected_sha256 or "").strip().lower()
        allow_loopback_origin = cloud_http.is_loopback_host(url)

        def _read_validator() -> str:
            try:
                if not _is_link_or_junction(validator_path) and validator_path.is_file():
                    return validator_path.read_text(encoding="utf-8").strip()
            except OSError:
                pass
            return ""

        def _write_validator(resp_obj: Any) -> None:
            if _is_link_or_junction(validator_path):
                raise _NonRetryableDownloadError("安全限制：校验缓存文件不能是符号链接或目录联接")
            etag = str(resp_obj.headers.get("ETag") or "").strip()
            last_mod = str(resp_obj.headers.get("Last-Modified") or "").strip()
            token = etag if (etag and not etag.startswith("W/")) else last_mod
            if token:
                try:
                    validator_path.unlink(missing_ok=True)
                    vfd = os.open(str(validator_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with _fdopen_safe(vfd, "w", encoding="utf-8") as vfh:
                        vfh.write(token)
                except OSError:
                    pass
            else:
                try:
                    validator_path.unlink(missing_ok=True)
                except OSError:
                    pass

        def _clear_part_and_validator() -> None:
            for lf in (part_path, validator_path):
                try:
                    if not _is_link_or_junction(lf):
                        lf.unlink(missing_ok=True)
                except OSError:
                    pass

        def _parse_content_length(raw_val: str | None) -> int:
            tok = (raw_val or "").strip()
            if not tok or len(tok) > _MAX_HTTP_INT_DIGITS or not (tok.isascii() and tok.isdigit()):
                return 0
            return int(tok)

        def _verify_sha256_or_unlink(target: Path) -> None:
            if not pin_sha256:
                return
            actual_hash = _sha256_file(target, cancel_event=self._cancel)
            if actual_hash != pin_sha256:
                target.unlink(missing_ok=True)
                validator_path.unlink(missing_ok=True)
                raise _NonRetryableDownloadError(f"文件 SHA-256 校验失败（{dest_path.name}），已移除损坏或被篡改的文件")

        def _open_checked_stream(cur_start_url: str, req_headers: dict[str, str]):
            cur_url = cur_start_url
            cur_allow_loopback = allow_loopback_origin
            prev_scheme = urllib.parse.urlparse(cur_url).scheme.lower()
            for _ in range(5):
                if self._cancel.is_set():
                    raise InterruptedError("已取消下载")
                cur_scheme = urllib.parse.urlparse(cur_url).scheme.lower()
                if prev_scheme == "https" and cur_scheme == "http":
                    raise _NonRetryableDownloadError("下载地址发生 HTTPS 到 HTTP 降级重定向，已拦截")
                cur_allow_loopback = cur_allow_loopback and _is_loopback_host(cur_url)
                _use_proxy, safe_ips, block_reason = cloud_http.resolve_request_targets(
                    cur_url,
                    allow_loopback=cur_allow_loopback,
                    allow_private_lan=False,
                )
                if not safe_ips:
                    raise _NonRetryableDownloadError(block_reason or "下载地址未通过安全校验（已拦截非法或内网地址）")
                prev_scheme = cur_scheme
                cm = _safe_http_stream(
                    "GET",
                    cur_url,
                    pinned_ip=safe_ips[0],
                    headers=req_headers,
                    allow_loopback=cur_allow_loopback,
                    cancel_event=self._cancel,
                    timeout=(15, 60),
                )
                resp = cm.__enter__()
                try:
                    if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                        next_url = urllib.parse.urljoin(cur_url, resp.headers["Location"])
                        cm.__exit__(None, None, None)
                        cur_url = next_url
                        continue
                    return cm, resp
                except BaseException:
                    cm.__exit__(*sys.exc_info())
                    raise
            raise _NonRetryableDownloadError("下载地址重定向次数过多")

        for attempt in range(max_attempts):
            if self._cancel.is_set():
                raise InterruptedError("已取消下载")
            for leaf in (dest_path, part_path, validator_path):
                if _is_link_or_junction(leaf):
                    raise _NonRetryableDownloadError(f"安全限制：下载目标文件不能是符号链接或目录联接：{leaf.name}")
            existing_size = part_path.stat().st_size if part_path.is_file() else 0
            saved_validator = _read_validator() if existing_size > 0 else ""
            if existing_size > 0 and expected_bytes > 0 and existing_size > expected_bytes:
                _clear_part_and_validator()
                existing_size = 0
                saved_validator = ""
            if existing_size > 0 and expected_bytes <= 0 and not saved_validator:
                _clear_part_and_validator()
                existing_size = 0
            headers = {"User-Agent": "NaiwaStudio/2.0", "Accept-Encoding": "identity"}
            if existing_size > 0:
                headers["Range"] = f"bytes={existing_size}-"
                # When expected_bytes > 0 and no strong validator exists, allow resume
                # because exact final byte count (plus optional SHA-256) is verified before commit.
                if saved_validator:
                    headers["If-Range"] = saved_validator

            cm = None
            try:
                cm, resp = _open_checked_stream(url, headers)
                if resp.status_code == 416 and existing_size > 0:
                    if expected_bytes <= 0 or existing_size != expected_bytes:
                        _clear_part_and_validator()
                        last_err = RuntimeError("续传范围无效 (HTTP 416)")
                        continue
                    cr_416 = (resp.headers.get("Content-Range") or "").strip()
                    if not re.fullmatch(rf"bytes\s+\*/{expected_bytes}", cr_416, re.IGNORECASE):
                        _clear_part_and_validator()
                        last_err = RuntimeError("续传响应 Content-Range 总大小校验失败 (HTTP 416)")
                        continue
                    _verify_sha256_or_unlink(part_path)
                    _replace_file_with_retry(part_path, dest_path)
                    validator_path.unlink(missing_ok=True)
                    return

                max_allowed_bytes = expected_bytes if expected_bytes > 0 else _MAX_UNKNOWN_DOWNLOAD_BYTES
                if resp.status_code == 206:
                    if existing_size <= 0:
                        raise RuntimeError("未发送续传请求却收到 HTTP 206 响应（Content-Range 异常）")
                    content_range = (resp.headers.get("Content-Range") or "").strip()
                    m_cr = _CONTENT_RANGE_RE.fullmatch(content_range)
                    if not m_cr:
                        _clear_part_and_validator()
                        raise RuntimeError("续传响应 Content-Range 偏移不一致，已重置临时文件并重试")
                    cr_start_raw, cr_end_raw, cr_total_raw = m_cr.group(1), m_cr.group(2), m_cr.group(3)
                    if (
                        len(cr_start_raw) > _MAX_HTTP_INT_DIGITS
                        or len(cr_end_raw) > _MAX_HTTP_INT_DIGITS
                        or (cr_total_raw != "*" and len(cr_total_raw) > _MAX_HTTP_INT_DIGITS)
                        or not (
                            cr_start_raw.isascii()
                            and cr_end_raw.isascii()
                            and (cr_total_raw == "*" or cr_total_raw.isascii())
                        )
                    ):
                        _clear_part_and_validator()
                        raise RuntimeError("续传响应 Content-Range 数值超长无效，已重置临时文件并重试")
                    if int(cr_start_raw) != existing_size:
                        _clear_part_and_validator()
                        raise RuntimeError("续传响应 Content-Range 偏移不一致，已重置临时文件并重试")
                    cr_end = int(cr_end_raw)
                    cr_total = int(cr_total_raw) if cr_total_raw != "*" else 0
                    if cr_end < existing_size or (cr_total > 0 and cr_end >= cr_total):
                        _clear_part_and_validator()
                        raise RuntimeError("续传响应 Content-Range 范围无效，已重置临时文件并重试")
                    if expected_bytes > 0 and cr_total > 0 and cr_total != expected_bytes:
                        _clear_part_and_validator()
                        raise RuntimeError("续传响应总大小与预期不一致，已重置临时文件并重试")
                    if cr_total > max_allowed_bytes or (cr_end + 1) > max_allowed_bytes:
                        _clear_part_and_validator()
                        decl = cr_total if cr_total > max_allowed_bytes else (cr_end + 1)
                        raise _NonRetryableDownloadError(f"下载体积超出安全上限（声明 {decl} 字节，上限 {max_allowed_bytes} 字节）")
                    if saved_validator:
                        resp_etag = str(resp.headers.get("ETag") or "").strip()
                        resp_last_mod = str(resp.headers.get("Last-Modified") or "").strip()
                        saved_is_etag = saved_validator.startswith('"')
                        if saved_is_etag and resp_etag.startswith("W/"):
                            _clear_part_and_validator()
                            raise RuntimeError("续传响应返回弱 ETag，无法安全续传，已重置临时文件并重试")
                        strong_etag = resp_etag if (resp_etag and not resp_etag.startswith("W/")) else ""
                        resp_validator = strong_etag if saved_is_etag else resp_last_mod
                        if resp_validator and resp_validator != saved_validator:
                            _clear_part_and_validator()
                            raise RuntimeError("续传响应校验标记与本地分片不一致，已重置临时文件并重试")
                    mode = "ab"
                    received = existing_size
                    content_len = _parse_content_length(resp.headers.get("Content-Length"))
                    cr_span = cr_end - existing_size + 1
                    if content_len > 0 and content_len != cr_span:
                        _clear_part_and_validator()
                        raise RuntimeError("续传响应 Content-Length 与 Content-Range 范围不一致，已重置临时文件并重试")
                    if cr_total > 0:
                        total_bytes = cr_total
                    elif content_len > 0:
                        total_bytes = existing_size + content_len
                    else:
                        total_bytes = max(expected_bytes, cr_end + 1)
                    if not saved_validator:
                        _write_validator(resp)
                elif resp.status_code == 200:
                    _clear_part_and_validator()
                    existing_size = 0
                    mode = "wb"
                    received = 0
                    content_len = _parse_content_length(resp.headers.get("Content-Length"))
                    if content_len > max_allowed_bytes:
                        raise _NonRetryableDownloadError(f"下载体积超出安全上限（声明 {content_len} 字节，上限 {max_allowed_bytes} 字节）")
                    if expected_bytes > 0 and content_len > 0 and content_len != expected_bytes:
                        raise RuntimeError(f"响应文件大小与预期不一致（声明 {content_len} 字节，期望 {expected_bytes} 字节）")
                    total_bytes = content_len if content_len > 0 else expected_bytes
                elif 400 <= resp.status_code < 500 and resp.status_code not in (408, 429):
                    raise _NonRetryableDownloadError(f"下载服务返回不可重试错误 HTTP {resp.status_code}")
                else:
                    raise RuntimeError(f"下载服务返回 HTTP {resp.status_code}")

                if self._cancel.is_set():
                    raise InterruptedError("已取消下载")

                if _is_link_or_junction(part_path):
                    raise _NonRetryableDownloadError("安全限制：下载临时文件不能是符号链接或目录联接")
                subtract_existing = False
                if existing_size > 0:
                    try:
                        if not _is_link_or_junction(models_dir) and not _is_link_or_junction(part_path.parent):
                            models_resolved = models_dir.resolve()
                            scanned_dirs = {models_resolved, *(models_resolved / sub for sub in _MODEL_SCAN_SUBDIRS)}
                            subtract_existing = part_path.parent.resolve() in scanned_dirs
                    except OSError:
                        subtract_existing = False
                baseline_gb = max(
                    0.0,
                    _measure_models_downloaded_gb(models_dir) - ((existing_size / (1024**3)) if subtract_existing else 0.0),
                )
                last_tick = 0.0
                oversized = False
                if mode == "wb":
                    part_path.unlink(missing_ok=True)
                    try:
                        pfd = os.open(str(part_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
                    except BaseException:
                        _clear_part_and_validator()
                        raise
                    try:
                        fh_ctx = os.fdopen(pfd, "wb")
                    except BaseException:
                        try:
                            os.close(pfd)
                        except OSError:
                            pass
                        _clear_part_and_validator()
                        raise
                    try:
                        _write_validator(resp)
                    except BaseException:
                        fh_ctx.close()
                        _clear_part_and_validator()
                        raise
                else:
                    fh_ctx = open(part_path, "ab")
                with fh_ctx as fh:
                    for chunk in resp.iter_content(chunk_size=262_144):
                        if self._cancel.is_set():
                            raise InterruptedError("已取消下载")
                        if not chunk:
                            continue
                        received += len(chunk)
                        if received > max_allowed_bytes:
                            oversized = True
                            break
                        fh.write(chunk)
                        now_t = time.time()
                        if now_t - last_tick >= 0.25:
                            last_tick = now_t
                            frac = min(1.0, received / total_bytes) if total_bytes > 0 else 0.0
                            pct = min(98, int(base_pct + span_pct * frac))
                            got_mb = received / (1024 * 1024)
                            tot_txt = f" / {total_bytes / (1024 * 1024):.0f} MB" if total_bytes > 0 else ""
                            with self._lock:
                                self._state["progressPct"] = max(self._state["progressPct"], pct)
                                self._state["downloadedGb"] = round(baseline_gb + (received / (1024**3)), 2)
                                self._state["stageText"] = f"正在下载 {label}（{got_mb:.1f} MB{tot_txt}）…"
                                self._state["lastLine"] = f"download {dest_path.name} {got_mb:.1f}MB"
                    if not oversized:
                        fh.flush()
                        os.fsync(fh.fileno())

                if oversized:
                    _clear_part_and_validator()
                    raise _NonRetryableDownloadError(f"下载体积超出安全上限（已收 {received} 字节，上限 {max_allowed_bytes} 字节）")

                actual_size = part_path.stat().st_size if part_path.is_file() else 0
                if expected_bytes > 0 and actual_size != expected_bytes:
                    raise RuntimeError(f"文件大小校验不一致（已收 {actual_size} 字节，期望 {expected_bytes} 字节）")
                if total_bytes > 0 and actual_size < total_bytes:
                    raise RuntimeError(f"下载未完成（已收 {actual_size} 字节，期望 {total_bytes} 字节）")
                _verify_sha256_or_unlink(part_path)
                if _is_link_or_junction(dest_path):
                    raise _NonRetryableDownloadError("安全限制：下载目标文件不能是符号链接或目录联接")
                _replace_file_with_retry(part_path, dest_path)
                validator_path.unlink(missing_ok=True)
                return
            except (InterruptedError, _NonRetryableDownloadError):
                raise
            except Exception as exc:
                last_err = exc
                if attempt + 1 >= max_attempts:
                    break
                with self._lock:
                    self._state["stageText"] = f"网络波动，正在断点续传重试 {label}（第 {attempt + 2}/{max_attempts} 次）…"
                if self._cancel.wait(timeout=min(4.0, 0.5 * (2**attempt))):
                    raise InterruptedError("已取消下载")
            finally:
                if cm is not None:
                    cm.__exit__(None, None, None)

        raise RuntimeError(f"下载 {label} 失败：{last_err}")

    def _run_sdcpp(
        self,
        tasks: list[tuple[str, str, Path, int]],
        models_path: Path,
        sdcpp_dir: Path,
        source: str,
        existing_sdcpp: Path | None,
        zip_url_override: str | None,
        model_url_builder: Any | None,
    ) -> None:
        final_sdcpp_exe = existing_sdcpp
        _log.info("sdcpp setup started source=%s tasks=%d", source, len(tasks))
        try:
            models_path.mkdir(parents=True, exist_ok=True)
            sdcpp_dir.mkdir(parents=True, exist_ok=True)

            total_bytes_all = sum(max(1, exp) for _, _, _, exp in tasks) or 1
            done_bytes_before = 0
            total_steps = max(1, len(tasks))

            for idx, (kind, label, dest_path, expected_bytes) in enumerate(tasks):
                if self._cancel.is_set():
                    raise InterruptedError("已取消安装")
                base_pct = 2.0 + 96.0 * (done_bytes_before / total_bytes_all)
                span_pct = 96.0 * (max(1, expected_bytes) / total_bytes_all)
                if kind == "zip":
                    url = zip_url_override or SDCPP_WIN_VULKAN_ZIP_URL
                    self._download_file_resumable(
                        url,
                        dest_path,
                        expected_bytes,
                        label,
                        base_pct,
                        span_pct,
                        models_path,
                        expected_sha256=(SDCPP_WIN_VULKAN_ZIP_SHA256 if not zip_url_override else None),
                    )
                    with self._lock:
                        self._state["stageText"] = "正在解压低显存兼容引擎 (sd-cli.exe)…"
                    try:
                        final_sdcpp_exe = _extract_sdcpp_zip_safe(dest_path, sdcpp_dir, cancel_event=self._cancel)
                    finally:
                        dest_path.unlink(missing_ok=True)
                else:
                    spec = SDCPP_MODEL_FILES[kind]
                    url = model_url_builder(spec, source) if callable(model_url_builder) else _build_sdcpp_model_url(spec, source)
                    self._download_file_resumable(
                        url,
                        dest_path,
                        expected_bytes,
                        label,
                        base_pct,
                        span_pct,
                        models_path,
                        expected_sha256=spec.get("sha256"),
                    )

                done_bytes_before += max(1, expected_bytes)
                with self._lock:
                    self._state["stepsDone"] = idx + 1
                    self._state["stepsTotal"] = total_steps
                    self._state["progressPct"] = max(self._state["progressPct"], min(99, int(2.0 + 96.0 * (done_bytes_before / total_bytes_all))))
                    self._state["downloadedGb"] = _measure_models_downloaded_gb(models_path)
                    if final_sdcpp_exe is not None:
                        self._state["sdcppPath"] = str(final_sdcpp_exe)

            _log.info("sdcpp setup completed steps=%d", total_steps)
            done_dl_gb = _measure_models_downloaded_gb(models_path)
            done_update = {
                "running": False,
                "engine": "sdcpp",
                "status": "completed",
                "progressPct": 100,
                "stepsDone": total_steps,
                "stepsTotal": total_steps,
                "downloadedGb": done_dl_gb,
                "modelsDir": str(models_path),
                "runtimeDir": str(sdcpp_dir),
                "qilPath": "",
                "sdcppPath": str(final_sdcpp_exe) if final_sdcpp_exe else "",
                "ffmpegPath": "",
                "stageText": "低显存兼容引擎与模型权重安装完成！",
                "finishedAt": time.time(),
            }
            with self._lock:
                self._finalizing = True
                completed_snapshot = {**self._state, **done_update}
            try:
                self._notify_complete(completed_snapshot)
            finally:
                with self._lock:
                    self._state.update(done_update)
                    self._finalizing = False
        except InterruptedError:
            _log.info("sdcpp setup cancelled")
            with self._lock:
                self._state.update(
                    running=False,
                    status="cancelled",
                    stageText="已取消模型安装（下次点击会自动断点续传）",
                    finishedAt=time.time(),
                )
        except Exception as exc:
            _log.exception("sdcpp setup failed: %s", exc)
            with self._lock:
                self._state.update(
                    running=False,
                    status="failed",
                    stageText="低显存引擎或模型安装中断（支持断点续传，检查网络后可重试）",
                    error=str(exc)[:260],
                    finishedAt=time.time(),
                )

    def start_ffmpeg(
        self,
        install_dir: str | None = None,
        *,
        data_dir: Path | None = None,
        zip_url_override: str | None = None,
        expected_sha256: str | None = None,
        checksums_url_override: str | None = None,
    ) -> dict[str, Any]:
        """Download and safely extract the LGPL-2.1+ Windows FFmpeg build on demand."""
        from app.video_transcoder import normalize_ffmpeg_path_input

        default_dir = (data_dir or get_default_data_dir()) / "tools" / "ffmpeg"
        clean_dir = normalize_ffmpeg_path_input(install_dir) if install_dir else str(default_dir)
        if not _is_safe_models_dir(clean_dir):
            raise ValueError("FFmpeg 安装目录必须是本机固定硬盘上的绝对路径（不支持网络共享路径）")
        if platform.system() != "Windows" and not zip_url_override:
            raise ValueError("当前一键下载 FFmpeg 仅内置 Windows 版本；macOS/Linux 请先使用系统包管理器安装 ffmpeg 后自动探测")

        zip_url = (zip_url_override or FFMPEG_WIN_LGPL_ZIP_URL).strip()
        target_dir = Path(clean_dir)
        th = threading.Thread(
            target=self._run_ffmpeg,
            args=(target_dir, zip_url, bool(zip_url_override), expected_sha256, checksums_url_override),
            name="naiwa-ffmpeg-setup",
            daemon=True,
        )
        with self._lock:
            if self._sealed:
                raise RuntimeError("软件正在关闭，已拒绝启动新的本地安装任务")
            if self._state["running"]:
                raise ValueError(_INSTALL_BUSY_ERROR)
            self._cancel.clear()
            self._finalizing = False
            self._state = {
                "running": True,
                "engine": "ffmpeg",
                "status": "running",
                "stageText": "正在准备下载精简版 FFmpeg（LGPL 许可，用于动图转换与视频加字）…",
                "lastLine": "",
                "progressPct": 5,
                "stepsDone": 0,
                "stepsTotal": 1,
                "downloadedGb": 0.0,
                "runtimeDir": clean_dir,
                "modelsDir": "",
                "qilPath": "",
                "sdcppPath": "",
                "ffmpegPath": "",
                "source": "official",
                "speed": "turbo",
                "error": None,
                "startedAt": time.time(),
                "finishedAt": 0.0,
            }
            self._thread = th
            try:
                th.start()
            except Exception as exc:
                self._state.update(
                    running=False,
                    status="failed",
                    error=str(exc)[:260],
                    finishedAt=time.time(),
                )
                self._thread = None
                raise
        return self.get_status()

    def _fetch_ffmpeg_checksum_sha256(self, checksums_url: str = FFMPEG_WIN_LGPL_CHECKSUMS_URL) -> str | None:
        from app import cloud_http
        from app.backends import _is_loopback_host, _safe_http_stream

        cur_url = checksums_url
        allow_loopback_origin = cloud_http.is_loopback_host(cur_url)
        prev_scheme = urllib.parse.urlparse(cur_url).scheme.lower()
        try:
            for _ in range(5):
                if self._cancel.is_set():
                    raise InterruptedError("已取消下载")
                cur_scheme = urllib.parse.urlparse(cur_url).scheme.lower()
                if prev_scheme == "https" and cur_scheme == "http":
                    return None
                cur_allow_loopback = allow_loopback_origin and _is_loopback_host(cur_url)
                _use_proxy, safe_ips, _br = cloud_http.resolve_request_targets(
                    cur_url,
                    allow_loopback=cur_allow_loopback,
                    allow_private_lan=False,
                )
                if not safe_ips:
                    return None
                prev_scheme = cur_scheme
                with _safe_http_stream(
                    "GET",
                    cur_url,
                    pinned_ip=safe_ips[0],
                    headers={"User-Agent": "NaiwaStudio/2.0"},
                    allow_loopback=cur_allow_loopback,
                    cancel_event=self._cancel,
                    timeout=(5, 10),
                ) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                        cur_url = urllib.parse.urljoin(cur_url, resp.headers["Location"])
                        continue
                    if resp.status_code != 200:
                        return None
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in resp.iter_content(chunk_size=16384):
                        if self._cancel.is_set():
                            raise InterruptedError("已取消下载")
                        total += len(chunk)
                        if total > 512 * 1024:
                            return None
                        chunks.append(chunk)
                    ct = resp.headers.get("Content-Type", "") if getattr(resp, "headers", None) else ""
                    body = cloud_http.decode_bytes_with_charset(b"".join(chunks), ct)
                    for line in body.splitlines():
                        parts = line.strip().split()
                        if len(parts) >= 2:
                            fname = parts[1].lstrip("*")
                            if fname.startswith("./"):
                                fname = fname[2:]
                            if fname == FFMPEG_WIN_LGPL_ZIP_NAME:
                                cand = parts[0].strip().lower()
                                if re.fullmatch(r"[0-9a-f]{64}", cand):
                                    return cand
                    return None
        except InterruptedError:
            raise
        except Exception as exc:
            _log.warning("ffmpeg checksum fetch failed: %s", exc)
        return None

    def _run_ffmpeg(
        self,
        target_dir: Path,
        zip_url: str,
        used_override: bool = False,
        expected_sha256_override: str | None = None,
        checksums_url_override: str | None = None,
    ) -> None:
        zip_path = target_dir / "ffmpeg-lgpl-download.zip"
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            expected_sha256: str | None = (expected_sha256_override or "").strip().lower() or None
            require_checksum = (not used_override and zip_url == FFMPEG_WIN_LGPL_ZIP_URL) or bool(checksums_url_override)
            if not expected_sha256 and require_checksum:
                expected_sha256 = self._fetch_ffmpeg_checksum_sha256(checksums_url_override or FFMPEG_WIN_LGPL_CHECKSUMS_URL)
                if not expected_sha256:
                    raise RuntimeError(
                        "未能获取官方 FFmpeg 的安全校验指纹（checksums.sha256），"
                        "为防止安装损坏或被篡改的文件，已中止下载与安装。请检查网络或代理后重试，也可手动指定本地 ffmpeg.exe。"
                    )
            self._download_file_resumable(
                zip_url,
                zip_path,
                expected_bytes=FFMPEG_WIN_LGPL_ZIP_BYTES,
                label="FFmpeg 动图工具",
                base_pct=8,
                span_pct=78,
                models_dir=target_dir,
                expected_sha256=expected_sha256,
            )
            if self._cancel.is_set():
                raise InterruptedError("已取消 FFmpeg 安装")
            with self._lock:
                self._state["stageText"] = "正在校验并解压 FFmpeg 可执行文件…"
                self._state["progressPct"] = 90
            exe_path = _extract_ffmpeg_zip_safe(zip_path, target_dir, cancel_event=self._cancel)
            zip_path.unlink(missing_ok=True)
            if self._cancel.is_set():
                raise InterruptedError("已取消 FFmpeg 安装")
            done_update = {
                "running": False,
                "engine": "ffmpeg",
                "status": "completed",
                "progressPct": 100,
                "stepsDone": 1,
                "stepsTotal": 1,
                "modelsDir": "",
                "runtimeDir": str(target_dir),
                "qilPath": "",
                "sdcppPath": "",
                "ffmpegPath": str(exe_path),
                "stageText": "FFmpeg 安装完成！现在可以使用动图转换、片段裁切与视频加字。",
                "finishedAt": time.time(),
            }
            with self._lock:
                self._finalizing = True
                completed_snapshot = {**self._state, **done_update}
            try:
                self._notify_complete(completed_snapshot)
            finally:
                with self._lock:
                    self._state.update(done_update)
                    self._finalizing = False
        except InterruptedError:
            zip_path.unlink(missing_ok=True)
            with self._lock:
                self._state.update(
                    running=False,
                    status="cancelled",
                    stageText="已取消 FFmpeg 下载",
                    finishedAt=time.time(),
                )
        except Exception as exc:
            _log.exception("ffmpeg setup failed: %s", exc)
            zip_path.unlink(missing_ok=True)
            with self._lock:
                self._state.update(
                    running=False,
                    status="failed",
                    stageText="FFmpeg 下载或解压失败，请检查网络后重试",
                    error=str(exc)[:260],
                    finishedAt=time.time(),
                )


def inspect_environment(
    repo_root: Path,
    settings: dict[str, Any] | None = None,
    data_dir: Path | None = None,
    app_dir: Path | None = None,
) -> dict[str, Any]:
    cfg = settings or {}
    local_backend_mode = str(cfg.get("local_backend_mode") or "auto").strip()
    if local_backend_mode not in VALID_LOCAL_BACKEND_MODES:
        local_backend_mode = "auto"
    local_lora_mode = str(cfg.get("local_lora_mode") or "auto").strip()
    if local_lora_mode not in VALID_LOCAL_LORA_MODES:
        local_lora_mode = "auto"
    vram_override = str(cfg.get("local_sdcpp_vram_gb") or "auto").strip()
    if vram_override not in VALID_SDCPP_VRAM_OPTIONS:
        vram_override = "auto"

    gpu = _detect_gpu()
    system_ram_gb = _detect_system_ram_gb()
    primary_gpu: dict[str, Any]
    if gpu.get("detected"):
        primary_gpu = {
            **gpu,
            "vendor": gpu.get("vendor") or "nvidia",
            "driver_version": gpu.get("driver_version"),
            "vulkan_capable": True,
        }
    else:
        other_gpus = _detect_non_nvidia_gpus()
        if other_gpus:
            preferred = max(other_gpus, key=lambda g: (1 if g.get("vulkan_capable") else 0, g.get("vram_gb") or 0.0))
            primary_gpu = preferred
        else:
            primary_gpu = {
                "detected": False,
                "vendor": None,
                "name": None,
                "vram_gb": 0.0,
                "free_vram_gb": 0.0,
                "driver_version": None,
                "vulkan_capable": False,
            }

    disk = _detect_disk_recommendation(repo_root)
    qil_path = find_qil_executable(cfg.get("local_qil_path"), app_dir=app_dir)
    qil_found = qil_path is not None

    qil_doctor: dict[str, Any] | None = inspect_qil_doctor(qil_path) if qil_path is not None else None
    qil_models_ready = bool(qil_doctor and qil_doctor.get("ready"))
    doctor_driver_ok = bool(qil_doctor.get("driver_ok", True)) if qil_doctor else True
    nv_driver_major = _parse_driver_major(gpu.get("driver_version"))
    nvidia_driver_ok = doctor_driver_ok and (nv_driver_major is None or nv_driver_major >= 580)

    sdcpp_path = find_sdcpp_executable(cfg.get("local_sdcpp_path"), app_dir=app_dir)
    sdcpp_found = sdcpp_path is not None

    qil_models_dir = str(qil_doctor.get("models_dir") or "").strip() if qil_doctor else ""
    sdcpp_search_dirs = collect_sdcpp_model_search_dirs(
        custom_models_dir=str(cfg.get("local_sdcpp_models_dir") or "").strip() or None,
        qil_models_dir=qil_models_dir or None,
    )
    sdcpp_models = inspect_sdcpp_models(sdcpp_search_dirs)
    sdcpp_models_ready = bool(sdcpp_models.get("ready"))

    model_dirs_found: list[str] = []
    seen_dirs: set[str] = set()

    def _add_model_dir(d: str) -> None:
        if not d:
            return
        try:
            p = Path(d)
            if p.is_dir():
                key = str(p.resolve()).lower()
                if key not in seen_dirs:
                    seen_dirs.add(key)
                    model_dirs_found.append(str(p.resolve()))
        except OSError:
            pass

    if qil_models_dir:
        _add_model_dir(qil_models_dir)
    if sdcpp_models.get("models_dir"):
        _add_model_dir(str(sdcpp_models["models_dir"]))
    for d in KNOWN_MODEL_DIRS:
        _add_model_dir(d)
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        _add_model_dir(str(Path(local_app) / "qwen-image-local"))
        _add_model_dir(str(Path(local_app) / "NaiwaStudio" / "models"))

    local_endpoint = (
        str(cfg.get("local_endpoint") or "").strip()
        or os.environ.get("NAIWA_LOCAL_ENDPOINT", "").strip()
        or "http://127.0.0.1:8188"
    )
    comfy_online = _probe_comfyui(local_endpoint) if local_endpoint else False

    qil_eligible = bool(gpu["detected"] and gpu["vram_gb"] >= 7.5 and nvidia_driver_ok)
    qil_ready = bool(qil_found and qil_models_ready and nvidia_driver_ok)
    sdcpp_eligible = bool(primary_gpu.get("vulkan_capable"))
    sdcpp_ready = bool(sdcpp_found and sdcpp_models_ready)
    sdcpp_low_ram_warning = bool(sdcpp_eligible and 0.0 < system_ram_gb < 14.0)
    sdcpp_entry_igpu_warning = bool(primary_gpu.get("entry_igpu"))
    nvidia_driver_too_old = bool(gpu.get("detected") and not nvidia_driver_ok)
    sdcpp_recommended_vram_gb = compute_recommended_sdcpp_vram_gb(
        primary_gpu,
        vram_override,
        system_ram_gb=system_ram_gb,
    )

    effective_local_engine, preferred_install_engine = resolve_effective_local_engine(
        local_backend_mode=local_backend_mode,
        qil_eligible=qil_eligible,
        qil_found=qil_found,
        qil_ready=qil_ready,
        sdcpp_eligible=sdcpp_eligible,
        sdcpp_found=sdcpp_found,
        sdcpp_ready=sdcpp_ready,
    )
    old_nv_driver_fallback = bool(
        gpu.get("detected")
        and float(gpu.get("vram_gb") or 0.0) >= 7.5
        and not nvidia_driver_ok
        and effective_local_engine == "sdcpp"
    )

    if effective_local_engine == "sdcpp":
        local_ready = sdcpp_ready
        models_ready = sdcpp_models_ready
    elif effective_local_engine == "qil":
        local_ready = qil_ready
        models_ready = qil_models_ready
    else:
        local_ready = False
        models_ready = False

    from app.cloud_http import is_cloud_key_optional, is_video_key_optional

    can_run_local = bool(qil_eligible or sdcpp_eligible)
    cloud_configured = bool(
        str(cfg.get("cloud_api_base") or "").strip()
        and (
            str(cfg.get("cloud_api_key") or "").strip()
            or is_cloud_key_optional(
                str(cfg.get("cloud_api_base") or ""),
                str(cfg.get("cloud_model") or ""),
                str(cfg.get("cloud_protocol") or "auto"),
                str(cfg.get("cloud_auth_mode") or "auto"),
            )
        )
    )

    ram_note = f" · 内存 {system_ram_gb} GB" if system_ram_gb > 0 else ""
    if primary_gpu.get("detected"):
        vram_part = (
            f"{primary_gpu['vram_gb']} GB 显存"
            if primary_gpu.get("vram_gb") and not primary_gpu.get("vram_capped_4gb")
            else "Vulkan 兼容显卡"
        )
        gpu_summary = f"{primary_gpu['name']} · {vram_part}{ram_note}"
    else:
        gpu_summary = f"未检测到可用独立或集成显卡{ram_note}"

    # Recommend the best route across the two real generation channels: local_qwen vs cloud_ref
    if sdcpp_entry_igpu_warning and local_backend_mode != "sdcpp":
        recommended_channel = "cloud_ref"
        low_ram_tip = "（且当前内存低于 16 GB，会进一步拖慢速度）" if sdcpp_low_ram_warning else ""
        igpu_note = (
            f"检测到入门级集成显卡（{gpu_summary}），实测纯核显本地生图极慢且容易超时{low_ram_tip}，"
            "强烈建议使用云端接口；如需实验本地运行，也可在高级设置手动切换低显存兼容引擎。"
        )
        if local_ready and effective_local_engine == "sdcpp":
            local_status_text = f"低显存兼容引擎已安装（上限 {sdcpp_recommended_vram_gb} GB），但{igpu_note}"
        else:
            local_status_text = igpu_note
    elif old_nv_driver_fallback:
        drv_txt = str(gpu.get("driver_version") or "未知")
        fallback_reason = (
            f"检测到 NVIDIA 显卡驱动版本过旧（{drv_txt}，经典引擎需 580+），"
            "已自动切换低显存兼容引擎（升级驱动可启用更快引擎）"
        )
        if local_ready:
            recommended_channel = "local_qwen"
            local_status_text = (
                f"{fallback_reason} · 当前已就绪（上限 {sdcpp_recommended_vram_gb} GB，"
                f"{sdcpp_models['installed_count']}/3 项权重就绪）"
            )
        else:
            recommended_channel = "cloud_ref" if cloud_configured else "local_qwen"
            missing_n = len(sdcpp_models.get("missing_items") or [])
            if not sdcpp_found:
                local_status_text = f"{fallback_reason}；尚未安装引擎程序，可点击下方「一键安装」"
            elif not sdcpp_models_ready:
                local_status_text = f"{fallback_reason}；尚缺 {missing_n} 项模型权重，可点击下方「一键安装」补齐"
            else:
                local_status_text = fallback_reason
    elif local_ready:
        recommended_channel = "local_qwen"
        if effective_local_engine == "sdcpp":
            local_status_text = (
                f"低显存兼容引擎已就绪（sd.cpp · 上限 {sdcpp_recommended_vram_gb} GB）：{gpu_summary}"
                f"（{sdcpp_models['installed_count']}/3 项权重就绪）"
            )
        else:
            chk_note = (
                f"（{qil_doctor['installed_count']}/{qil_doctor['total_count']} 项组件就绪）"
                if qil_doctor and qil_doctor.get("total_count")
                else ""
            )
            local_status_text = (
                f"本地千问引擎已就绪：{gpu['name']} · {gpu['vram_gb']} GB（可用 {gpu['free_vram_gb']} GB）{chk_note}"
                if gpu["detected"]
                else f"本地千问引擎已就绪{chk_note}"
            )
    elif preferred_install_engine == "sdcpp":
        recommended_channel = "cloud_ref" if cloud_configured else "local_qwen"
        missing_n = len(sdcpp_models.get("missing_items") or [])
        low_ram_tip = "（提示：本机内存低于 16 GB，出图可能偏慢）" if sdcpp_low_ram_warning else ""
        if not sdcpp_found:
            local_status_text = (
                f"检测到 {gpu_summary}，可使用低显存兼容引擎（sd.cpp）本地运行；"
                f"尚未安装引擎程序，可点击下方「一键安装」{low_ram_tip}"
            )
        elif not sdcpp_models_ready:
            local_status_text = (
                f"已找到低显存兼容引擎 (sd-cli.exe)，尚缺 {missing_n} 项模型权重，"
                f"可点击下方「一键安装」补齐{low_ram_tip}"
            )
        else:
            local_status_text = f"低显存兼容引擎待检查：{gpu_summary}"
    elif qil_found and not qil_models_ready:
        recommended_channel = "cloud_ref" if cloud_configured else "local_qwen"
        missing_n = len((qil_doctor or {}).get("missing_items") or [])
        local_status_text = (
            f"已找到 qil.exe，但尚有 {missing_n} 项运行环境或模型权重未下载，可点击下方「一键安装模型」补齐"
            if missing_n > 0
            else "已找到 qil.exe，但体检未显示就绪，请点击「一键安装模型」或检查运行环境"
        )
    elif qil_eligible:
        recommended_channel = "cloud_ref" if cloud_configured else "local_qwen"
        local_status_text = (
            f"检测到 {gpu['name']}（{gpu['vram_gb']} GB 显存），硬件满足本地运行条件；"
            "尚未定位到 qil.exe，可填写路径、浏览选择，或切换至「低显存兼容 (sd.cpp)」"
        )
    elif cloud_configured:
        recommended_channel = "cloud_ref"
        local_status_text = "未检测到兼容本地生图显卡，推荐直接使用已配置的云端接口"
    else:
        recommended_channel = "cloud_ref"
        local_status_text = "未检测到兼容本地生图显卡，建议在「设置 → 生图引擎」配置云端多图参考接口后使用"

    base_app_dir = (app_dir or get_app_dir()).resolve()
    qil_bundled = bool(qil_path is not None and qil_path.is_relative_to(base_app_dir))
    sdcpp_bundled = bool(sdcpp_path is not None and sdcpp_path.is_relative_to(base_app_dir))

    rec_base_dir = (
        str(Path(disk["recommended_drive"]) / "qwen-image-local")
        if platform.system() == "Windows"
        else str(Path.home() / "qwen-image-local")
    )
    def _is_dir_safe(raw_path: str) -> bool:
        if not raw_path:
            return False
        try:
            return Path(raw_path).is_dir()
        except OSError:
            return False

    if effective_local_engine == "sdcpp" and sdcpp_models.get("models_dir"):
        rec_models_dir = str(sdcpp_models["models_dir"])
    elif _is_dir_safe(qil_models_dir):
        rec_models_dir = qil_models_dir
    else:
        rec_models_dir = str(Path(rec_base_dir) / "models")
    qil_runtime_dir = str(qil_doctor.get("runtime_dir") or "").strip() if qil_doctor else ""
    rec_runtime_dir = (
        qil_runtime_dir
        if _is_dir_safe(qil_runtime_dir)
        else str(Path(rec_base_dir) / "runtime")
    )

    from app.video_transcoder import find_ffmpeg_executable

    ffmpeg_exe = find_ffmpeg_executable(
        str(cfg.get("ffmpeg_path") or "").strip() or None,
        data_dir=data_dir,
        app_dir=app_dir,
    )
    video_configured = bool(
        str(cfg.get("video_api_base") or "").strip()
        and (
            str(cfg.get("video_api_key") or "").strip()
            or is_video_key_optional(
                str(cfg.get("video_auth_mode") or "auto"),
                str(cfg.get("video_api_base") or ""),
            )
        )
    )

    effective_data_dir = (data_dir or get_default_data_dir(repo_root)).resolve()
    primary_models_for_loras = (
        str(sdcpp_models.get("models_dir") or "").strip()
        or str(cfg.get("local_sdcpp_models_dir") or "").strip()
        or qil_models_dir
        or (rec_models_dir if _is_dir_safe(rec_models_dir) else "")
    )
    primary_loras_dir = resolve_primary_loras_dir(primary_models_for_loras or None, data_dir=effective_data_dir)
    lora_search_dirs = collect_lora_search_dirs(
        custom_models_dir=str(cfg.get("local_sdcpp_models_dir") or "").strip() or None,
        qil_models_dir=qil_models_dir or None,
        sdcpp_models_dir=str(sdcpp_models.get("models_dir") or "").strip() or None,
        data_dir=effective_data_dir,
    )
    variants_for_lora = _load_variants_for_lora_scan(repo_root)
    installed_loras = scan_installed_character_loras(variants_for_lora, lora_search_dirs)
    lora_engine_ready = bool(sdcpp_ready and local_backend_mode != "qil")

    return {
        "os": f"{platform.system()} {platform.release()}",
        "gpu": gpu,
        "primary_gpu": primary_gpu,
        "system_ram_gb": system_ram_gb,
        "disk": disk,
        "can_run_local": can_run_local,
        "local_backend_mode": local_backend_mode,
        "local_lora_mode": local_lora_mode,
        "effective_local_engine": effective_local_engine,
        "preferred_install_engine": preferred_install_engine,
        "qil_found": qil_found,
        "qil_bundled": qil_bundled,
        "qil_eligible": qil_eligible,
        "qil_ready": qil_ready,
        "sdcpp_found": sdcpp_found,
        "sdcpp_bundled": sdcpp_bundled,
        "sdcpp_path": str(sdcpp_path) if sdcpp_path else None,
        "sdcpp_models": sdcpp_models,
        "sdcpp_models_ready": sdcpp_models_ready,
        "sdcpp_eligible": sdcpp_eligible,
        "sdcpp_ready": sdcpp_ready,
        "sdcpp_recommended_vram_gb": sdcpp_recommended_vram_gb,
        "sdcpp_low_ram_warning": sdcpp_low_ram_warning,
        "sdcpp_entry_igpu_warning": sdcpp_entry_igpu_warning,
        "nvidia_driver_too_old": nvidia_driver_too_old,
        "old_nv_driver_fallback": old_nv_driver_fallback,
        "loras_dir": str(primary_loras_dir),
        "lora_search_dirs": [str(d) for d in lora_search_dirs],
        "installed_loras": installed_loras,
        "lora_ready_count": len(installed_loras),
        "lora_total_variants": len(variants_for_lora),
        "lora_engine_ready": lora_engine_ready,
        "models_ready": models_ready,
        "local_ready": local_ready,
        "qil_path": str(qil_path) if qil_path else None,
        "qil_doctor": qil_doctor,
        "recommended_install_dir": rec_base_dir,
        "recommended_runtime_dir": rec_runtime_dir,
        "recommended_models_dir": rec_models_dir,
        "comfyui_online": comfy_online,
        "model_dirs_found": model_dirs_found,
        "cloud_configured": cloud_configured,
        "video_configured": video_configured,
        "video_provider": str(cfg.get("video_provider") or ""),
        "video_model": str(cfg.get("video_model") or ""),
        "ffmpeg_found": ffmpeg_exe is not None,
        "ffmpeg_path": str(ffmpeg_exe) if ffmpeg_exe else None,
        "recommended_channel": recommended_channel,
        "local_status_text": local_status_text,
        "data_dir": str(effective_data_dir),
    }
