"""Hardware, local engine & first-run environment inspector for Naiwa Studio."""

from __future__ import annotations

import csv
import ctypes
import json
import os
import platform
import shutil
import string
import subprocess
import urllib.parse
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
DRIVE_FIXED = 3
DRIVE_REMOTE = 4


def _win_drive_type(root: str) -> int | None:
    if platform.system() != "Windows":
        return None
    try:
        return int(ctypes.windll.kernel32.GetDriveTypeW(root))  # type: ignore[attr-defined]
    except Exception:
        return None


def _has_junction_or_unc_ancestor(path: Path) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    cur = path
    for _ in range(64):
        s = str(cur)
        if s.startswith(("\\\\", "//")):
            return True
        if isjunction is not None:
            try:
                if isjunction(s):
                    return True
            except OSError:
                return True
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


def is_safe_qil_path(raw_path: str | Path) -> bool:
    raw = str(raw_path or "").strip()
    if not raw or "\x00" in raw or raw.startswith(("\\\\", "//")):
        return False
    try:
        p = Path(raw)
        if not p.is_absolute() or p.drive.startswith("\\\\"):
            return False
        if _has_junction_or_unc_ancestor(p):
            return False
        resolved = p.resolve(strict=True)
        resolved_str = str(resolved)
        if resolved_str.startswith(("\\\\", "//")) or resolved.drive.startswith("\\\\"):
            return False
        if resolved.drive:
            dtype = _win_drive_type(f"{resolved.drive}\\")
            if dtype == DRIVE_REMOTE:
                return False
        if not (resolved.is_file() and resolved.name.lower() in ALLOWED_QIL_NAMES):
            return False
        if platform.system() != "Windows" and not os.access(resolved, os.X_OK):
            return False
        return True
    except OSError:
        return False


def is_loopback_url(endpoint: str) -> bool:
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
        and parsed.hostname in ("127.0.0.1", "localhost", "::1")
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
    )


def find_qil_executable(custom_path: str | None = None) -> Path | None:
    candidates: list[str] = []
    if custom_path:
        candidates.append(custom_path)
    env_qil = os.environ.get("NAIWA_QIL_PATH", "").strip()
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

    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(str(Path(local_app) / "qwen-image-local" / "qil.exe"))
    candidates.extend(KNOWN_QIL_CANDIDATES)

    for raw in candidates:
        if is_safe_qil_path(raw):
            return Path(raw).resolve()
    return None


def _parse_float_safe(raw: str) -> float:
    clean = (raw or "").strip().replace(",", ".")
    try:
        return float(clean)
    except ValueError:
        return 0.0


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
        return {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0}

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
                "--query-gpu=name,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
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
            return {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0}

        gpus: list[dict[str, Any]] = []
        for row in csv.reader(res.stdout.strip().splitlines()):
            if len(row) < 2:
                continue
            # Parse from right so GPU names containing commas still parse cleanly
            free_mb = _parse_float_safe(row[-1]) if len(row) >= 3 else 0.0
            total_mb = _parse_float_safe(row[-2]) if len(row) >= 3 else _parse_float_safe(row[-1])
            name = ",".join(row[:-2] if len(row) >= 3 else row[:-1]).strip() or "NVIDIA GPU"
            gpus.append(
                {
                    "detected": True,
                    "name": name,
                    "vram_gb": round(total_mb / 1024.0, 1),
                    "free_vram_gb": round(free_mb / 1024.0, 1),
                }
            )
        if not gpus:
            return {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0}
        # Pick highest-VRAM GPU on multi-GPU systems
        best = max(gpus, key=lambda g: (g["vram_gb"], g["free_vram_gb"]))
        return best
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0}


def _detect_disk_recommendation(repo_root: Path) -> dict[str, Any]:
    drives: list[dict[str, Any]] = []
    if platform.system() == "Windows":
        letters = [c for c in string.ascii_uppercase if c != "C"] + ["C"]
        for letter in letters:
            root = f"{letter}:\\"
            if not Path(root).exists():
                continue
            dtype = _win_drive_type(root)
            if dtype is not None and dtype != DRIVE_FIXED:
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
        usage = shutil.disk_usage(repo_root)
        drives.append({"drive": str(repo_root), "free_gb": round(usage.free / (1024**3), 1), "is_system": True})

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
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
        req = urllib.request.Request(url, method="GET")
        with opener.open(req, timeout=0.35) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read(32768).decode("utf-8", errors="replace"))
            return isinstance(data, dict) and "system" in data
    except Exception:
        return False


def inspect_environment(
    repo_root: Path,
    settings: dict[str, Any] | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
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

    local_endpoint = (
        str(cfg.get("local_endpoint") or "").strip()
        or os.environ.get("NAIWA_LOCAL_ENDPOINT", "").strip()
        or "http://127.0.0.1:8188"
    )
    comfy_online = _probe_comfyui(local_endpoint) if local_endpoint else False

    local_ready = qil_path is not None
    # Trust ONLY resolved settings passed in (no raw os.environ bypass on changed cloud_api_base!)
    cloud_configured = bool(
        str(cfg.get("cloud_api_key") or "").strip()
        and str(cfg.get("cloud_api_base") or "").strip()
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
        local_status_text = f"检测到 {gpu['name']}（{gpu['vram_gb']} GB 显存），满足本地 8G 紧凑档运行条件（请先安装或指定 qil.exe）"
    elif cloud_configured:
        recommended_channel = "cloud_ref"
        local_status_text = "未检测到 8 GB 以上独立显卡，推荐使用已配置的云端多图参考接口"
    else:
        recommended_channel = "demo"
        local_status_text = "未检测到本地生图引擎，可先体验演示模式或配置云端接口密钥"

    from app.runtime_paths import get_default_data_dir

    effective_data_dir = (data_dir or get_default_data_dir(repo_root)).resolve()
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
        "data_dir": str(effective_data_dir),
    }
