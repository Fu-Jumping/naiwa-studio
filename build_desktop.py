"""One-command Windows desktop packaging script for Naiwa Studio V2 (pywebview + PyInstaller)."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw

from app.setup_manager import find_qil_executable
from start import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent
ICON_SRC = REPO_ROOT / "assets" / "characters" / "xiaonaiwa" / "front.png"
ICON_OUT = REPO_ROOT / "assets" / "naiwa_studio.ico"
MANIFEST_PATH = REPO_ROOT / "app" / "naiwa_desktop.manifest"
DIST_APP_DIR = REPO_ROOT / "dist" / "NaiwaStudio"
PORTABLE_ZIP = REPO_ROOT / "dist" / "NaiwaStudio-Windows-Portable.zip"


def ensure_app_icon(src_png: Path = ICON_SRC, dst_ico: Path = ICON_OUT) -> Path:
    """Build a crisp rounded-square multi-resolution Windows .ico from xiaonaiwa front portrait."""
    if not src_png.is_file():
        raise FileNotFoundError(f"找不到应用图标源文件：{src_png}")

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

    dst_ico.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(
        dst_ico,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    return dst_ico


def _bundle_qil_if_available(explicit_qil: str | None = None, skip_bundle: bool = False) -> bool:
    """Optionally bundle MIT-licensed `qil.exe` (~5.2 MB) into `dist/NaiwaStudio/qil/qil.exe` for true 0-setup PCs."""
    if skip_bundle:
        return False
    load_dotenv(REPO_ROOT / ".env")
    qil_src = find_qil_executable(explicit_qil)
    if not qil_src or not qil_src.is_file():
        print("Notice: No local qil.exe found to bundle; packaged EXE will rely on user-provided qil.exe or Cloud/Demo.", flush=True)
        return False

    qil_dst_dir = DIST_APP_DIR / "qil"
    qil_dst_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(qil_src, qil_dst_dir / "qil.exe")

    # Include full third-party license attribution as required by MIT License
    notices = DIST_APP_DIR / "THIRD_PARTY_LICENSES.txt"
    notices.write_text(
        "Third-Party Components Bundled with Naiwa Studio Windows Portable Distribution\n"
        "==============================================================================\n\n"
        "1. qil.exe (from Mats2208/qwen-image-local)\n"
        "   Repository: https://github.com/Mats2208/qwen-image-local\n"
        "   License: MIT License\n\n"
        "   Copyright (c) 2026 Mats2208\n\n"
        "   Permission is hereby granted, free of charge, to any person obtaining a copy\n"
        "   of this software and associated documentation files (the \"Software\"), to deal\n"
        "   in the Software without restriction, including without limitation the rights\n"
        "   to use, copy, modify, merge, publish, distribute, sublicense, and/or sell\n"
        "   copies of the Software, and to permit persons to whom the Software is\n"
        "   furnished to do so, subject to the following conditions:\n\n"
        "   The above copyright notice and this permission notice shall be included in all\n"
        "   copies or substantial portions of the Software.\n\n"
        "   THE SOFTWARE IS PROVIDED \"AS IS\", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR\n"
        "   IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,\n"
        "   FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE\n"
        "   AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER\n"
        "   LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,\n"
        "   OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE\n"
        "   SOFTWARE.\n\n"
        "2. Downloaded at user-initiated setup time (NOT bundled in this archive):\n"
        "   - Qwen-Image-2.1 model weights: Alibaba Qwen Research License (non-commercial).\n"
        "   - ComfyUI runtime: GNU General Public License v3.0 (GPL-3.0).\n",
        encoding="utf-8",
    )
    print(f"Bundled MIT qil.exe ({round(qil_src.stat().st_size / (1024 * 1024), 2)} MB) -> {qil_dst_dir / 'qil.exe'}", flush=True)
    return True


def build_exe(bundle_qil_path: str | None = None, no_bundle_qil: bool = False) -> Path:
    ico = ensure_app_icon()
    sep = os.pathsep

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
        f"{REPO_ROOT / 'assets'}{sep}assets",
        "--add-data",
        f"{REPO_ROOT / 'app' / 'web'}{sep}app/web",
        "--collect-all",
        "webview",
        "--collect-all",
        "clr_loader",
        "--collect-all",
        "pythonnet",
        "--hidden-import",
        "start",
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

    bundled_qil = _bundle_qil_if_available(explicit_qil=bundle_qil_path, skip_bundle=no_bundle_qil)

    # Copy helpful quick-start note next to exe (no _local references, plain Chinese)
    readme_txt = DIST_APP_DIR / "使用说明.txt"
    qil_note = (
        "2. 本便携包已内置本地千问启动程序（qil\\qil.exe，MIT 开源，见 THIRD_PARTY_LICENSES.txt）。\n"
        "   若你的电脑有 8 GB 及以上 NVIDIA 独显（驱动 580+），打开软件后点「配置向导」或\n"
        "   「设置 → 生图引擎 → 一键安装模型」即可自动下载运行环境与权重（支持国内镜像与断点续传），\n"
        "   无需手动安装 Python、CUDA 或 ComfyUI！无独显电脑也可直接用云端接口或演示模式。\n"
        if bundled_qil
        else "2. 如需使用本地免费生图，请在「设置 → 生图引擎」指定本机 qil.exe 路径；无独显可直接用云端接口或演示模式。\n"
    )
    readme_txt.write_text(
        "Naiwa Studio（奶蛙创作工作台）Windows 独立桌面版\n"
        "==============================================\n\n"
        "1. 直接双击 NaiwaStudio.exe 即可打开独立桌面软件窗口（无需安装 Python）。\n"
        f"{qil_note}"
        "3. 你的作品、收藏与引擎设置默认保存在本机用户应用数据目录（%LOCALAPPDATA%\\NaiwaStudio\\studio_data），\n"
        "   升级或替换程序文件夹不会丢失作品。\n"
        "4. 如需绿色 U 盘便携模式（把作品存放在程序同级文件夹），在 NaiwaStudio.exe 旁边新建一个空文件\n"
        "   portable.flag 即可。\n"
        "5. 如需自动加载环境变量，可在 NaiwaStudio.exe 同级目录放置 .env 文件。\n",
        encoding="utf-8",
    )
    return exe_path


def create_portable_zip() -> Path:
    if PORTABLE_ZIP.exists():
        PORTABLE_ZIP.unlink()
    with zipfile.ZipFile(PORTABLE_ZIP, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(DIST_APP_DIR.rglob("*")):
            if file_path.is_file():
                arcname = Path("NaiwaStudio") / file_path.relative_to(DIST_APP_DIR)
                zf.write(file_path, arcname.as_posix())
    return PORTABLE_ZIP


def _dir_size_mb(path: Path) -> float:
    total = sum(p.stat().st_size for p in path.rglob("*") if p.is_file())
    return round(total / (1024 * 1024), 2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="一键打包 Naiwa Studio Windows 独立桌面程序与便携压缩包")
    parser.add_argument("--qil-path", type=str, default=None, help="可选：显式指定要随便携包附带的 qil.exe 路径")
    parser.add_argument("--no-bundle-qil", action="store_true", help="不随便携包附带 qil.exe")
    args = parser.parse_args(argv)

    exe_path = build_exe(bundle_qil_path=args.qil_path, no_bundle_qil=args.no_bundle_qil)
    zip_path = create_portable_zip()
    print(f"EXE ready: {exe_path} (folder {_dir_size_mb(DIST_APP_DIR)} MB)", flush=True)
    print(f"Portable ZIP ready: {zip_path} ({round(zip_path.stat().st_size / (1024 * 1024), 2)} MB)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
