"""One-command Windows desktop packaging script for Naiwa Studio V2 (pywebview + PyInstaller)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageDraw

from app import APP_VERSION
from app import setup_manager as _setup_manager
from app.fs_utils import atomic_write_text, replace_file_with_retry, unlink_file_with_retry
from app.setup_manager import (
    ALLOWED_QIL_NAMES,
    ALLOWED_SDCPP_NAMES,
    SDCPP_WIN_VULKAN_ZIP_BYTES,
    SDCPP_WIN_VULKAN_ZIP_URL,
    _extract_sdcpp_zip_safe,
    find_qil_executable,
    find_sdcpp_executable,
    is_safe_qil_path,
    is_safe_sdcpp_path,
    normalize_qil_path_input,
    normalize_sdcpp_path_input,
)
from start import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent
ICON_SRC = REPO_ROOT / "assets" / "characters" / "xiaonaiwa" / "front.png"
ICON_OUT = REPO_ROOT / "assets" / "naiwa_studio.ico"
MANIFEST_PATH = REPO_ROOT / "app" / "naiwa_desktop.manifest"
DIST_APP_DIR = REPO_ROOT / "dist" / "NaiwaStudio"
PORTABLE_ZIP = REPO_ROOT / "dist" / f"NaiwaStudio-v{APP_VERSION}-Windows-Portable.zip"
THIRDPARTY_DIR = REPO_ROOT / "build" / "thirdparty"
QIL_RELEASE_ZIP_URL = "https://github.com/Mats2208/qwen-image-local/releases/download/v0.1.0/qil-0.1.0-windows-x64.zip"
QIL_RELEASE_ZIP_BYTES = 2_386_198
QIL_RELEASE_ZIP_SHA256 = ""
_BUILD_ENV_KEYS = frozenset({"NAIWA_QIL_PATH", "NAIWA_SDCPP_PATH"})
_REQUIRED_ICO_SIZES = frozenset({(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)})
_SDCPP_DLL_PREFIXES = (
    "sd",
    "stable-diffusion",
    "ggml",
    "vulkan",
    "cudart",
    "cublas",
    "curand",
    "cusolver",
    "cusparse",
    "cufft",
    "cudnn",
    "nvrtc",
    "hip",
    "amdhip",
    "rocblas",
    "omp",
    "libomp",
    "vcomp",
    "libgcc",
    "libstdc++",
    "libwinpthread",
    "msvcp",
    "vcruntime",
    "concrt",
    "libwebp",
    "libsharpyuv",
    "webm",
)
_RUNTIME_SHOWCASE_REF_RE = re.compile(r"assets/showcase/[A-Za-z0-9_.-]+")
_REQUIRED_HIDDEN_IMPORTS = (
    "start",
    "app.process_registry",
    "app.cloud_image_profiles",
    "socks",
    "urllib3.contrib.socks",
    "truststore",
    "brotli",
    "zstandard",
)


def _is_valid_ico_file(dst_ico: Path) -> bool:
    if not dst_ico.is_file():
        return False
    try:
        with Image.open(dst_ico) as im:
            if im.format != "ICO":
                return False
            sizes = set(im.info.get("sizes") or ())
            return _REQUIRED_ICO_SIZES.issubset(sizes)
    except OSError:
        return False


def _is_valid_existing_icon(src_png: Path, dst_ico: Path) -> bool:
    if not _is_valid_ico_file(dst_ico):
        return False
    try:
        if dst_ico.stat().st_mtime < src_png.stat().st_mtime:
            return False
        return True
    except OSError:
        return False


def ensure_app_icon(
    src_png: Path = ICON_SRC,
    dst_ico: Path = ICON_OUT,
    *,
    regenerate: bool = False,
) -> Path:
    """Return app .ico (read-only for Git-tracked assets/naiwa_studio.ico unless regenerate=True)."""
    if not src_png.is_file():
        raise FileNotFoundError(f"找不到应用图标源文件：{src_png}")

    target_ico = dst_ico
    is_tracked_icon = dst_ico.resolve() == ICON_OUT.resolve()
    if is_tracked_icon and not regenerate:
        # Never overwrite Git-tracked assets/naiwa_studio.ico in place on routine builds.
        if _is_valid_ico_file(dst_ico):
            return dst_ico
        # If tracked icon is missing/invalid and caller didn't pass --regenerate-icon, stage under build/.
        target_ico = REPO_ROOT / "build" / "naiwa_studio.ico"

    with Image.open(src_png) as raw:
        sq = raw.convert("RGBA").resize((256, 256), Image.Resampling.LANCZOS)

    # Apply subtle rounded-corner mask + warm studio border for sharp Windows taskbar appearance
    mask = Image.new("L", (256, 256), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle([6, 6, 249, 249], radius=52, fill=255)

    canvas = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    canvas.paste(sq, (0, 0), mask)
    border_draw = ImageDraw.Draw(canvas)
    border_draw.rounded_rectangle([6, 6, 249, 249], radius=52, outline=(242, 207, 91, 235), width=6)

    target_ico.parent.mkdir(parents=True, exist_ok=True)
    tmp_ico: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target_ico.parent),
            prefix=f".{target_ico.stem}_",
            suffix=".ico.tmp",
            delete=False,
        ) as fh:
            tmp_ico = Path(fh.name)
            canvas.save(
                fh,
                format="ICO",
                sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
            )
            fh.flush()
            os.fsync(fh.fileno())
        replace_file_with_retry(tmp_ico, target_ico, retries=8, base_delay=0.04)
        tmp_ico = None
    finally:
        if tmp_ico is not None:
            unlink_file_with_retry(tmp_ico, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
    return target_ico


def _write_license_notices(bundled_qil: bool, bundled_sdcpp: bool) -> None:
    """Copy repo LICENSE and root THIRD_PARTY_LICENSES.txt as the single source of truth."""
    DIST_APP_DIR.mkdir(parents=True, exist_ok=True)
    license_src = REPO_ROOT / "LICENSE"
    if license_src.is_file():
        shutil.copy2(license_src, DIST_APP_DIR / "LICENSE")

    root_notices = REPO_ROOT / "THIRD_PARTY_LICENSES.txt"
    if not root_notices.is_file():
        raise FileNotFoundError(f"找不到根目录第三方授权声明：{root_notices}")

    base_text = root_notices.read_text(encoding="utf-8").rstrip()
    bundled_items: list[str] = ["Phosphor Icons (app/web/vendor/phosphor/)"]
    if bundled_qil:
        bundled_items.append("qil.exe (qil/qil.exe, MIT — Mats2208/qwen-image-local)")
    if bundled_sdcpp:
        bundled_items.append("sd-cli.exe (sdcpp/sd-cli.exe, MIT — leejet/stable-diffusion.cpp & ggml)")

    footer_lines = [
        "",
        "",
        "Optional Binaries Included in This Windows Portable Build",
        "---------------------------------------------------------",
        *[f"- {item}" for item in bundled_items],
        "",
    ]
    if bundled_qil and "Mats2208/qwen-image-local" not in base_text:
        footer_lines.extend(
            [
                "qil.exe License: MIT License (https://github.com/Mats2208/qwen-image-local)",
                "Copyright (c) 2026 Mats2208",
                "",
            ]
        )
    if bundled_sdcpp and "leejet/stable-diffusion.cpp" not in base_text:
        footer_lines.extend(
            [
                "sd-cli.exe License: MIT License (https://github.com/leejet/stable-diffusion.cpp, https://github.com/ggml-org/ggml)",
                "Copyright (c) 2023 leejet / ggml authors",
                "",
            ]
        )
    atomic_write_text(
        DIST_APP_DIR / "THIRD_PARTY_LICENSES.txt",
        base_text + "\n".join(footer_lines),
        encoding="utf-8",
    )


def _is_allowed_sdcpp_dll(filename: str) -> bool:
    low = filename.lower()
    return low.endswith(".dll") and low.startswith(_SDCPP_DLL_PREFIXES)


def _host_binary_scan_enabled(allow_host_scan: bool) -> bool:
    if allow_host_scan:
        return True
    return str(os.environ.get("NAIWA_BUNDLE_HOST_BINARIES") or "").strip().lower() in ("1", "true", "yes")


def _bundle_qil_if_available(
    explicit_qil: str | None = None,
    skip_bundle: bool = False,
    *,
    allow_host_scan: bool = False,
) -> bool:
    """Optionally bundle MIT-licensed `qil.exe` (~5.2 MB) into `dist/NaiwaStudio/qil/qil.exe` for true 0-setup PCs."""
    if skip_bundle:
        return False
    if explicit_qil is not None:
        clean = normalize_qil_path_input(explicit_qil)
        if not clean or not is_safe_qil_path(clean):
            raise FileNotFoundError(f"显式指定的 qil.exe 无效或不存在：{explicit_qil}")
        qil_src: Path | None = Path(clean).resolve()
    elif _host_binary_scan_enabled(allow_host_scan):
        print(
            "Warning: Host binary auto-scan enabled for qil.exe; prefer --fetch-thirdparty or --qil-path for reproducible builds.",
            flush=True,
        )
        load_dotenv(REPO_ROOT / ".env", allowed_keys=_BUILD_ENV_KEYS)
        qil_src = find_qil_executable(None)
    else:
        print(
            "Notice: Skipping automatic host scan for qil.exe (pass --qil-path, --fetch-thirdparty, or --bundle-host-binaries to include).",
            flush=True,
        )
        return False
    if not qil_src or not qil_src.is_file():
        print("Notice: No local qil.exe found to bundle; packaged EXE will rely on user-provided qil.exe or Cloud API.", flush=True)
        return False

    qil_dst_dir = DIST_APP_DIR / "qil"
    qil_dst_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(qil_src, qil_dst_dir / "qil.exe")
    print(f"Bundled MIT qil.exe ({round(qil_src.stat().st_size / (1024 * 1024), 2)} MB) -> {qil_dst_dir / 'qil.exe'}", flush=True)
    return True


def _bundle_sdcpp_if_available(
    explicit_sdcpp: str | None = None,
    skip_bundle: bool = False,
    *,
    allow_host_scan: bool = False,
) -> bool:
    """Optionally bundle MIT-licensed `sd-cli.exe` (~33 MB Vulkan) into `dist/NaiwaStudio/sdcpp/`."""
    if skip_bundle:
        return False
    if explicit_sdcpp is not None:
        clean = normalize_sdcpp_path_input(explicit_sdcpp)
        if not clean or not is_safe_sdcpp_path(clean):
            raise FileNotFoundError(f"显式指定的 sd-cli.exe 无效或不存在：{explicit_sdcpp}")
        sdcpp_src: Path | None = Path(clean).resolve()
    elif _host_binary_scan_enabled(allow_host_scan):
        print(
            "Warning: Host binary auto-scan enabled for sd-cli.exe; prefer --fetch-thirdparty or --sdcpp-path for reproducible builds.",
            flush=True,
        )
        load_dotenv(REPO_ROOT / ".env", allowed_keys=_BUILD_ENV_KEYS)
        sdcpp_src = find_sdcpp_executable(None)
    else:
        print(
            "Notice: Skipping automatic host scan for sd-cli.exe (pass --sdcpp-path, --fetch-thirdparty, or --bundle-host-binaries to include).",
            flush=True,
        )
        return False
    if not sdcpp_src or not sdcpp_src.is_file():
        print("Notice: No local sd-cli.exe found to bundle; low-VRAM engine can be downloaded on demand inside Settings.", flush=True)
        return False

    dst_dir = DIST_APP_DIR / "sdcpp"
    dst_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(sdcpp_src, dst_dir / "sd-cli.exe")
    skipped_dlls: list[str] = []
    for dll in sorted(sdcpp_src.parent.glob("*.dll")):
        if not dll.is_file():
            continue
        if _is_allowed_sdcpp_dll(dll.name):
            shutil.copy2(dll, dst_dir / dll.name)
        else:
            skipped_dlls.append(dll.name)
    if skipped_dlls:
        print(f"Notice: Skipped unrelated DLL(s) next to sd-cli.exe: {', '.join(skipped_dlls)}", flush=True)
    print(f"Bundled MIT sd-cli.exe ({round(sdcpp_src.stat().st_size / (1024 * 1024), 2)} MB) -> {dst_dir / 'sd-cli.exe'}", flush=True)
    return True


def _stage_runtime_assets(repo_root: Path = REPO_ROOT, stage_dir: Path | None = None) -> Path:
    """Stage only runtime-required assets (excluding README-only banners, badges, previews, and extra showcase PNGs)."""
    assets_src = repo_root / "assets"
    target = stage_dir if stage_dir is not None else (repo_root / "build" / "runtime_assets")
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)

    for subdir in ("characters", "styles"):
        src_sub = assets_src / subdir
        if src_sub.is_dir():
            shutil.copytree(src_sub, target / subdir)

    needed_showcase: set[str] = set()
    for preset_name in ("variants.json", "styles.json"):
        preset_path = repo_root / "presets" / preset_name
        if not preset_path.is_file():
            continue
        data = json.loads(preset_path.read_text(encoding="utf-8"))
        for key in ("variants", "styles"):
            for item in data.get(key) or ():
                if not isinstance(item, dict):
                    continue
                for field in ("sample_image", "sheet_path", "thumb_path", "board_path"):
                    val = str(item.get(field) or "").replace("\\", "/").strip()
                    if val.startswith("assets/showcase/"):
                        needed_showcase.add(val)

    storage_py = repo_root / "app" / "storage.py"
    if storage_py.is_file():
        needed_showcase.update(_RUNTIME_SHOWCASE_REF_RE.findall(storage_py.read_text(encoding="utf-8")))

    showcase_dst = target / "showcase"
    showcase_dst.mkdir(parents=True, exist_ok=True)
    for rel in sorted(needed_showcase):
        src_file = repo_root / rel
        if src_file.is_file():
            shutil.copy2(src_file, showcase_dst / src_file.name)
    return target


def _validate_pyinstaller_add_data_paths(paths: list[Path], sep: str) -> None:
    if not sep:
        return
    for p in paths:
        if sep in str(p):
            raise ValueError(
                f"打包路径包含 PyInstaller 分隔符 {sep!r}，会导致 --add-data 参数解析错位，请将项目移至不含 {sep!r} 的目录后重试：{p}"
            )


def build_exe(
    bundle_qil_path: str | None = None,
    no_bundle_qil: bool = False,
    bundle_sdcpp_path: str | None = None,
    no_bundle_sdcpp: bool = False,
    *,
    regenerate_icon: bool = False,
    allow_host_scan: bool = False,
) -> Path:
    ico = ensure_app_icon(regenerate=regenerate_icon) if regenerate_icon else ensure_app_icon()
    runtime_assets_dir = _stage_runtime_assets()
    sep = os.pathsep
    _validate_pyinstaller_add_data_paths(
        [REPO_ROOT / "presets", runtime_assets_dir, REPO_ROOT / "app" / "web"],
        sep,
    )

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--specpath",
        str(REPO_ROOT / "build"),
        "--onedir",
        "--windowed",
        "--name",
        "NaiwaStudio",
        "--icon",
        str(ico),
        "--manifest",
        str(MANIFEST_PATH),
        "--add-data",
        f"{REPO_ROOT / 'presets'}{sep}presets",
        "--add-data",
        f"{runtime_assets_dir}{sep}assets",
        "--add-data",
        f"{REPO_ROOT / 'app' / 'web'}{sep}app/web",
        "--collect-all",
        "webview",
        "--collect-all",
        "clr_loader",
        "--collect-all",
        "pythonnet",
        *[item for mod in _REQUIRED_HIDDEN_IMPORTS for item in ("--hidden-import", mod)],
        "--exclude-module",
        "tkinter",
        "--exclude-module",
        "matplotlib",
        "--exclude-module",
        "numpy",
        "--exclude-module",
        "scipy",
        "--exclude-module",
        "pandas",
        "--exclude-module",
        "playwright",
        "--exclude-module",
        "pytest",
        str(REPO_ROOT / "desktop.py"),
    ]
    print("Running PyInstaller:", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=REPO_ROOT, check=True)

    exe_path = DIST_APP_DIR / "NaiwaStudio.exe"
    if not exe_path.is_file():
        raise RuntimeError(f"打包未生成目标程序：{exe_path}")

    if allow_host_scan:
        bundled_qil = _bundle_qil_if_available(
            explicit_qil=bundle_qil_path,
            skip_bundle=no_bundle_qil,
            allow_host_scan=True,
        )
        bundled_sdcpp = _bundle_sdcpp_if_available(
            explicit_sdcpp=bundle_sdcpp_path,
            skip_bundle=no_bundle_sdcpp,
            allow_host_scan=True,
        )
    else:
        bundled_qil = _bundle_qil_if_available(explicit_qil=bundle_qil_path, skip_bundle=no_bundle_qil)
        bundled_sdcpp = _bundle_sdcpp_if_available(explicit_sdcpp=bundle_sdcpp_path, skip_bundle=no_bundle_sdcpp)
    _write_license_notices(bundled_qil=bundled_qil, bundled_sdcpp=bundled_sdcpp)

    # Copy helpful quick-start note next to exe (plain Chinese, clean release wording)
    readme_txt = DIST_APP_DIR / "使用说明.txt"
    engine_lines: list[str] = []
    if bundled_qil:
        engine_lines.append(
            "   - 8 GB 及以上 NVIDIA 独显（驱动 580+）：已内置 qil\\qil.exe（MIT 开源），打开软件点「一键安装模型」即可自动下载运行环境与权重。"
        )
    else:
        engine_lines.append(
            "   - 8 GB 及以上 NVIDIA 独显：请在「设置 → 生图引擎」指定本机 qil.exe 路径。"
        )
    if bundled_sdcpp:
        engine_lines.append(
            "   - 4–6 GB 显存旧 N 卡 / AMD / Intel 显卡：已内置 sdcpp\\sd-cli.exe（MIT 开源），无需安装 Python/CUDA，打开软件即可下载权重运行。"
        )
    else:
        engine_lines.append(
            "   - 4–6 GB 显存旧 N 卡 / AMD / Intel 显卡：可在「设置 → 生图引擎 → 低显存兼容」一键下载 sd-cli.exe 与模型权重（约 13.3 GB）。"
        )
    engine_note = (
        "2. 本地离线免费生图（第三方授权见 THIRD_PARTY_LICENSES.txt，本项目主授权见 LICENSE）：\n"
        + "\n".join(engine_lines)
        + "\n   - 无独显或轻薄本可直接使用云端多图参考接口。\n"
        + "   - 云端视频 / 动图创作：可在「设置 → 生图引擎 → 视频接口配置」接入阿里云百炼、MiniMax、火山方舟或 OpenAI 兼容视频接口；\n"
        + "     如需自动转 GIF、长视频截片段转 GIF 或给视频加梗图文字，可在同一页面按需一键安装精简版 FFmpeg（LGPL-2.1+，不随便携包内置）。\n"
    )
    atomic_write_text(
        readme_txt,
        "Naiwa Studio（奶蛙创作工作台）Windows 独立桌面版\n"
        "==============================================\n\n"
        "1. 直接双击 NaiwaStudio.exe 即可打开独立桌面软件窗口（无需安装 Python）。\n"
        f"{engine_note}"
        "3. 你的作品、收藏与引擎设置默认保存在本机用户应用数据目录（%LOCALAPPDATA%\\NaiwaStudio\\studio_data），\n"
        "   升级或替换程序文件夹不会丢失作品。\n"
        "4. 如需绿色 U 盘便携模式（把作品存放在程序同级文件夹），在 NaiwaStudio.exe 旁边新建一个空文件\n"
        "   portable.flag 即可。\n"
        "5. 如需自动加载环境变量，可在 NaiwaStudio.exe 同级目录放置 .env 文件。\n",
        encoding="utf-8",
    )
    return exe_path


def _ensure_https_url(raw_url: str, *, base_url: str | None = None, reason: str = "下载地址") -> str:
    clean = str(raw_url or "").strip()
    if not clean:
        raise ValueError(f"拒绝空的{reason}")
    resolved = urllib.parse.urljoin(base_url, clean) if base_url else clean
    parsed = urllib.parse.urlsplit(resolved)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(f"拒绝非 HTTPS {reason}：{raw_url}")
    return resolved


def _get_location_header(headers: Any) -> str:
    if headers is None:
        return ""
    if hasattr(headers, "items"):
        for k, v in headers.items():
            if str(k).lower() == "location":
                return str(v or "").strip()
    elif hasattr(headers, "get"):
        return str(headers.get("Location") or headers.get("location") or "").strip()
    return ""


def _download_verified_zip(
    url: str,
    dest: Path,
    expected_bytes: int,
    label: str,
    *,
    expected_sha256: str | None = None,
) -> str:
    """Download a pinned HTTPS release zip, verify byte size & optional SHA-256, return lowercase SHA-256 hex."""
    _ensure_https_url(url, reason="下载地址")
    want_sha = str(expected_sha256 or "").strip().lower()
    if want_sha and not re.fullmatch(r"[0-9a-f]{64}", want_sha):
        raise ValueError(f"{label} 期望 SHA-256 格式无效：{expected_sha256!r}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_suffix(dest.suffix + ".part")
    h = hashlib.sha256()
    written = 0
    try:
        with requests.get(url, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            for hop in getattr(resp, "history", ()) or ():
                hop_url = str(getattr(hop, "url", "") or "").strip()
                if hop_url:
                    _ensure_https_url(hop_url, reason="重定向链中间地址")
                loc = _get_location_header(getattr(hop, "headers", None))
                if loc:
                    _ensure_https_url(loc, base_url=hop_url or url, reason="重定向目标地址")
            final_url = str(getattr(resp, "url", "") or "").strip()
            if final_url:
                _ensure_https_url(final_url, reason="重定向最终地址")
            with tmp_path.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > expected_bytes:
                        raise ValueError(f"{label} 下载体积超过预期：期望 {expected_bytes}，已接收 {written}")
                    fh.write(chunk)
                    h.update(chunk)
                fh.flush()
                os.fsync(fh.fileno())
        if written != expected_bytes:
            raise ValueError(f"{label} 下载字节数不一致：期望 {expected_bytes}，实际 {written}")
        digest = h.hexdigest().lower()
        if want_sha and digest != want_sha:
            raise ValueError(f"{label} SHA-256 校验失败：期望 {want_sha}，实际 {digest}")
        replace_file_with_retry(tmp_path, dest, retries=8, base_delay=0.04)
        print(f"Downloaded {label} ({written} bytes, sha256={digest})", flush=True)
        return digest
    finally:
        if tmp_path.exists():
            unlink_file_with_retry(tmp_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)


def fetch_thirdparty_binaries(base_dir: Path | None = None) -> tuple[Path, Path]:
    """Download pinned qil.exe and sd-cli.exe releases into `build/thirdparty/` and extract safely."""
    root = (base_dir or THIRDPARTY_DIR).resolve()
    qil_zip = root / "qil-0.1.0-windows-x64.zip"
    sd_zip = root / "sd-master-0a45f1e-bin-win-vulkan-x64.zip"
    qil_dir = root / "qil"
    sd_dir = root / "sdcpp"

    _download_verified_zip(
        QIL_RELEASE_ZIP_URL,
        qil_zip,
        QIL_RELEASE_ZIP_BYTES,
        "qil.exe",
        expected_sha256=QIL_RELEASE_ZIP_SHA256 or None,
    )
    qil_exe = _extract_sdcpp_zip_safe(
        qil_zip,
        qil_dir,
        allowed_exe_names=ALLOWED_QIL_NAMES,
        missing_label="qil.exe",
    )

    sd_sha = str(getattr(_setup_manager, "SDCPP_WIN_VULKAN_ZIP_SHA256", "") or "").strip() or None
    _download_verified_zip(
        SDCPP_WIN_VULKAN_ZIP_URL,
        sd_zip,
        SDCPP_WIN_VULKAN_ZIP_BYTES,
        "sd-cli.exe",
        expected_sha256=sd_sha,
    )
    sd_exe = _extract_sdcpp_zip_safe(
        sd_zip,
        sd_dir,
        allowed_exe_names=ALLOWED_SDCPP_NAMES,
        missing_label="sd-cli.exe",
    )
    return qil_exe, sd_exe


def _write_sha256_sidecar(file_path: Path) -> Path:
    h = hashlib.sha256()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    digest = h.hexdigest().lower()
    sha_path = Path(f"{file_path}.sha256")
    atomic_write_text(sha_path, f"{digest}  {file_path.name}\n", encoding="utf-8")
    return sha_path


def create_portable_zip() -> Path:
    if not DIST_APP_DIR.is_dir():
        raise FileNotFoundError(f"找不到打包输出目录：{DIST_APP_DIR}")
    PORTABLE_ZIP.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = PORTABLE_ZIP.with_suffix(PORTABLE_ZIP.suffix + ".part")
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for file_path in sorted(DIST_APP_DIR.rglob("*")):
                if file_path.is_file():
                    arcname = Path("NaiwaStudio") / file_path.relative_to(DIST_APP_DIR)
                    zf.write(file_path, arcname.as_posix())
        replace_file_with_retry(tmp_zip, PORTABLE_ZIP, retries=8, base_delay=0.04)
    finally:
        if tmp_zip.exists():
            unlink_file_with_retry(tmp_zip, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
    sha_path = _write_sha256_sidecar(PORTABLE_ZIP)
    print(f"SHA-256 sidecar ready: {sha_path}", flush=True)
    return PORTABLE_ZIP


def _dir_size_mb(path: Path) -> float:
    total = sum(p.stat().st_size for p in path.rglob("*") if p.is_file())
    return round(total / (1024 * 1024), 2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="一键打包 Naiwa Studio Windows 独立桌面程序与便携压缩包")
    parser.add_argument("--qil-path", type=str, default=None, help="可选：显式指定要随便携包附带的 qil.exe 路径")
    parser.add_argument("--no-bundle-qil", action="store_true", help="不随便携包附带 qil.exe")
    parser.add_argument("--sdcpp-path", type=str, default=None, help="可选：显式指定要随便携包附带的 sd-cli.exe 路径")
    parser.add_argument("--no-bundle-sdcpp", action="store_true", help="不随便携包附带 sd-cli.exe")
    parser.add_argument("--fetch-thirdparty", action="store_true", help="从固定上游 Release 下载并校验 qil.exe 与 sd-cli.exe")
    parser.add_argument(
        "--bundle-host-binaries",
        action="store_true",
        help="允许扫描构建机本机路径自动附带 qil.exe / sd-cli.exe（默认禁用以防误打包未校验二进制）",
    )
    parser.add_argument(
        "--regenerate-icon",
        action="store_true",
        help="显式重新生成受跟踪的 assets/naiwa_studio.ico 图标文件（默认只读复用）",
    )
    args = parser.parse_args(argv)

    qil_path = args.qil_path
    sdcpp_path = args.sdcpp_path
    if args.fetch_thirdparty:
        fetched_qil, fetched_sdcpp = fetch_thirdparty_binaries()
        if qil_path is None and not args.no_bundle_qil:
            qil_path = str(fetched_qil)
        if sdcpp_path is None and not args.no_bundle_sdcpp:
            sdcpp_path = str(fetched_sdcpp)

    exe_path = build_exe(
        bundle_qil_path=qil_path,
        no_bundle_qil=args.no_bundle_qil,
        bundle_sdcpp_path=sdcpp_path,
        no_bundle_sdcpp=args.no_bundle_sdcpp,
        regenerate_icon=args.regenerate_icon,
        allow_host_scan=args.bundle_host_binaries,
    )
    zip_path = create_portable_zip()
    print(f"EXE ready: {exe_path} (folder {_dir_size_mb(DIST_APP_DIR)} MB)", flush=True)
    print(f"Portable ZIP ready: {zip_path} ({round(zip_path.stat().st_size / (1024 * 1024), 2)} MB)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
