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

from app.setup_manager import find_qil_executable, find_sdcpp_executable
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


def _write_license_notices(bundled_qil: bool, bundled_sdcpp: bool) -> None:
    """Copy repo GNU AGPL-3.0 LICENSE and write required MIT notices for bundled third-party engines."""
    license_src = REPO_ROOT / "LICENSE"
    if license_src.is_file():
        shutil.copy2(license_src, DIST_APP_DIR / "LICENSE")

    sections: list[str] = [
        "Third-Party Components Bundled with Naiwa Studio Windows Portable Distribution\n"
        "==============================================================================\n"
    ]
    idx = 1
    sections.append(
        f"\n{idx}. Phosphor Icons (vendored in app/web/vendor/phosphor/)\n"
        "   Repository: https://github.com/phosphor-icons/web\n"
        "   License: MIT License\n\n"
        "   Copyright (c) 2020 Phosphor Icons\n\n"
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
        "   SOFTWARE.\n"
    )
    idx += 1
    if bundled_qil:
        sections.append(
            f"\n{idx}. qil.exe (from Mats2208/qwen-image-local)\n"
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
            "   SOFTWARE.\n"
        )
        idx += 1

    if bundled_sdcpp:
        sections.append(
            f"\n{idx}. sd-cli.exe (from leejet/stable-diffusion.cpp & ggml)\n"
            "   Repositories: https://github.com/leejet/stable-diffusion.cpp\n"
            "                 https://github.com/ggml-org/ggml\n"
            "   License: MIT License\n\n"
            "   Copyright (c) 2023 leejet / ggml authors\n\n"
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
            "   SOFTWARE.\n"
        )
        idx += 1

    sections.append(
        f"\n{idx}. Downloaded at user-initiated setup time (NOT bundled in this archive):\n"
        "   - Qwen-Image-2.1 model weights: Alibaba Qwen Research License (non-commercial).\n"
        "   - Optional ComfyUI runtime (used only by qil.exe): GNU General Public License v3.0 (GPL-3.0).\n"
    )
    (DIST_APP_DIR / "THIRD_PARTY_LICENSES.txt").write_text("".join(sections), encoding="utf-8")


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
    print(f"Bundled MIT qil.exe ({round(qil_src.stat().st_size / (1024 * 1024), 2)} MB) -> {qil_dst_dir / 'qil.exe'}", flush=True)
    return True


def _bundle_sdcpp_if_available(explicit_sdcpp: str | None = None, skip_bundle: bool = False) -> bool:
    """Optionally bundle MIT-licensed `sd-cli.exe` (~33 MB Vulkan) into `dist/NaiwaStudio/sdcpp/`."""
    if skip_bundle:
        return False
    load_dotenv(REPO_ROOT / ".env")
    sdcpp_src = find_sdcpp_executable(explicit_sdcpp)
    if not sdcpp_src or not sdcpp_src.is_file():
        print("Notice: No local sd-cli.exe found to bundle; low-VRAM engine can be downloaded on demand inside Settings.", flush=True)
        return False

    dst_dir = DIST_APP_DIR / "sdcpp"
    dst_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(sdcpp_src, dst_dir / "sd-cli.exe")
    for dll in sdcpp_src.parent.glob("*.dll"):
        if dll.is_file():
            shutil.copy2(dll, dst_dir / dll.name)
    print(f"Bundled MIT sd-cli.exe ({round(sdcpp_src.stat().st_size / (1024 * 1024), 2)} MB) -> {dst_dir / 'sd-cli.exe'}", flush=True)
    return True


def build_exe(
    bundle_qil_path: str | None = None,
    no_bundle_qil: bool = False,
    bundle_sdcpp_path: str | None = None,
    no_bundle_sdcpp: bool = False,
) -> Path:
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
        + "\n   - 无独显或轻薄本也可直接使用云端接口或演示模式。\n"
    )
    readme_txt.write_text(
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
    parser.add_argument("--sdcpp-path", type=str, default=None, help="可选：显式指定要随便携包附带的 sd-cli.exe 路径")
    parser.add_argument("--no-bundle-sdcpp", action="store_true", help="不随便携包附带 sd-cli.exe")
    args = parser.parse_args(argv)

    exe_path = build_exe(
        bundle_qil_path=args.qil_path,
        no_bundle_qil=args.no_bundle_qil,
        bundle_sdcpp_path=args.sdcpp_path,
        no_bundle_sdcpp=args.no_bundle_sdcpp,
    )
    zip_path = create_portable_zip()
    print(f"EXE ready: {exe_path} (folder {_dir_size_mb(DIST_APP_DIR)} MB)", flush=True)
    print(f"Portable ZIP ready: {zip_path} ({round(zip_path.stat().st_size / (1024 * 1024), 2)} MB)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
