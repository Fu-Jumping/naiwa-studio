"""One-command Windows desktop packaging script for Naiwa Studio V2 (pywebview + PyInstaller)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parent
ICON_SRC = REPO_ROOT / "assets" / "characters" / "xiaonaiwa" / "front.png"
ICON_OUT = REPO_ROOT / "assets" / "naiwa_studio.ico"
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


def build_exe() -> Path:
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

    # Copy helpful quick-start note next to exe (no _local references, plain Chinese)
    readme_txt = DIST_APP_DIR / "使用说明.txt"
    readme_txt.write_text(
        "Naiwa Studio（奶蛙创作工作台）Windows 独立桌面版\n"
        "==============================================\n\n"
        "1. 直接双击 NaiwaStudio.exe 即可打开独立桌面软件窗口（无需安装 Python）。\n"
        "2. 你的作品、收藏与引擎设置默认保存在本机用户应用数据目录（%LOCALAPPDATA%\\NaiwaStudio\\studio_data），\n"
        "   升级或替换程序文件夹不会丢失作品。\n"
        "3. 如需绿色 U 盘便携模式（把作品存放在程序同级文件夹），在 NaiwaStudio.exe 旁边新建一个空文件\n"
        "   portable.flag 即可。\n"
        "4. 如需自动加载环境变量，可在 NaiwaStudio.exe 同级目录放置 .env 文件。\n",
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


def main() -> int:
    exe_path = build_exe()
    zip_path = create_portable_zip()
    print(f"EXE ready: {exe_path} (folder {_dir_size_mb(DIST_APP_DIR)} MB)", flush=True)
    print(f"Portable ZIP ready: {zip_path} ({round(zip_path.stat().st_size / (1024 * 1024), 2)} MB)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
