"""Hardware, local engine & first-run environment inspector for Naiwa Studio."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import urllib.request
from pathlib import Path
from typing import Any


KNOWN_QIL_CANDIDATES: tuple[str, ...] = (
    r"C:\Program Files\qwen-image-local\qil.exe",
)

KNOWN_MODEL_DIRS: tuple[str, ...] = (
    r"D:\qwen-image-local\models",
    r"E:\qwen-image-local\models",
)


ALLOWED_QIL_NAMES = {"qil", "qil.exe"}


def is_safe_qil_path(raw_path: str | Path) -> bool:
    raw = str(raw_path or "").strip()
    if not raw or raw.startswith(("\\\\", "//")):
        return False
    try:
        p = Path(raw)
        if not p.is_absolute() or p.drive.startswith("\\\\") or p.is_symlink():
            return False
        resolved = p.resolve(strict=True)
        return resolved.is_file() and resolved.name.lower() in ALLOWED_QIL_NAMES
    except OSError:
        return False


def is_loopback_url(endpoint: str) -> bool:
    import urllib.parse
    clean = (endpoint or "").strip()
    if not clean:
        return False
    parsed = urllib.parse.urlparse(clean)
    return parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost", "::1")


def find_qil_executable(custom_path: str | None = None) -> Path | None:
    candidates: list[str] = []
    if custom_path:
        candidates.append(custom_path)
    env_qil = os.environ.get("NAIWA_QIL_PATH", "").strip()
    if env_qil:
        candidates.append(env_qil)
    which_qil = shutil.which("qil") or shutil.which("qil.exe")
    if which_qil:
        candidates.append(which_qil)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(str(Path(local_app) / "qwen-image-local" / "qil.exe"))
    candidates.extend(KNOWN_QIL_CANDIDATES)

    for raw in candidates:
        if is_safe_qil_path(raw):
            return Path(raw).resolve()
    return None


def _detect_gpu() -> dict[str, Any]:
    smi = shutil.which("nvidia-smi")
    if not smi:
        return {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0}
    try:
        res = subprocess.run(
            [
                smi,
                "--query-gpu=name,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0}
        first = res.stdout.strip().splitlines()[0]
        parts = [x.strip() for x in first.split(",")]
        name = parts[0] if parts else "NVIDIA GPU"
        total_mb = float(parts[1]) if len(parts) > 1 else 0.0
        free_mb = float(parts[2]) if len(parts) > 2 else 0.0
        return {
            "detected": True,
            "name": name,
            "vram_gb": round(total_mb / 1024.0, 1),
            "free_vram_gb": round(free_mb / 1024.0, 1),
        }
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0}


def _detect_disk_recommendation(repo_root: Path) -> dict[str, Any]:
    drives: list[dict[str, Any]] = []
    if platform.system() == "Windows":
        for letter in ("D", "E", "F", "G", "C"):
            root = Path(f"{letter}:\\")
            if root.exists():
                try:
                    usage = shutil.disk_usage(root)
                    drives.append(
                        {
                            "drive": f"{letter}:\\",
                            "free_gb": round(usage.free / (1024**3), 1),
                            "is_system": letter == "C",
                        }
                    )
                except OSError:
                    continue
    else:
        usage = shutil.disk_usage(repo_root)
        drives.append({"drive": str(repo_root), "free_gb": round(usage.free / (1024**3), 1), "is_system": True})

    non_sys = [d for d in drives if not d["is_system"]]
    best = max(non_sys, key=lambda d: d["free_gb"]) if non_sys else (drives[0] if drives else {"drive": str(repo_root), "free_gb": 0.0})
    return {"drives": drives, "recommended_drive": best["drive"], "recommended_free_gb": best["free_gb"]}


def _probe_comfyui(endpoint: str) -> bool:
    if not is_loopback_url(endpoint):
        return False
    url = endpoint.rstrip("/") + "/system_stats"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=0.8) as resp:
            return resp.status == 200
    except Exception:
        return False


def inspect_environment(repo_root: Path, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = settings or {}
    gpu = _detect_gpu()
    disk = _detect_disk_recommendation(repo_root)
    qil_path = find_qil_executable(cfg.get("local_qil_path"))

    model_dirs_found: list[str] = []
    local_app = os.environ.get("LOCALAPPDATA", "")
    extra_dirs = list(KNOWN_MODEL_DIRS)
    if local_app:
        extra_dirs.append(str(Path(local_app) / "qwen-image-local"))
    for d in extra_dirs:
        if Path(d).is_dir():
            model_dirs_found.append(d)

    local_endpoint = (cfg.get("local_endpoint") or os.environ.get("NAIWA_LOCAL_ENDPOINT") or "http://127.0.0.1:8188").strip()
    comfy_online = _probe_comfyui(local_endpoint) if local_endpoint else False

    local_ready = qil_path is not None
    cloud_configured = bool(
        (cfg.get("cloud_api_key") or os.environ.get("NAIWA_CLOUD_API_KEY") or "").strip()
        and (cfg.get("cloud_api_base") or os.environ.get("NAIWA_CLOUD_API_BASE") or "").strip()
    )

    if local_ready:
        recommended_channel = "local_qwen"
        local_status_text = (
            f"已检测到本机千问生图引擎（{gpu['name'] or 'NVIDIA GPU'} · {gpu['vram_gb']} GB），可直接复用免重复下载"
            if gpu["detected"]
            else "已检测到本机千问生图引擎，可直接复用"
        )
    elif gpu["detected"] and gpu["vram_gb"] >= 7.5:
        recommended_channel = "local_qwen"
        local_status_text = f"检测到 {gpu['name']}（{gpu['vram_gb']} GB 显存），满足本地 8G 紧凑档运行条件"
    elif cloud_configured:
        recommended_channel = "cloud_ref"
        local_status_text = "未检测到 8 GB 以上独立显卡，推荐使用已配置的云端多图参考接口"
    else:
        recommended_channel = "demo"
        local_status_text = "未检测到本地生图引擎，可先体验演示模式或配置云端接口密钥"

    return {
        "os": f"{platform.system()} {platform.release()}",
        "gpu": gpu,
        "disk": disk,
        "local_ready": local_ready,
        "qil_path": str(qil_path) if qil_path else None,
        "comfyui_online": comfy_online,
        "model_dirs_found": model_dirs_found,
        "cloud_configured": cloud_configured,
        "recommended_channel": recommended_channel,
        "local_status_text": local_status_text,
        "data_dir": str((repo_root / "_local" / "studio_data").resolve()),
    }
