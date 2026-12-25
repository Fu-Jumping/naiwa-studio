"""Hardware, local engine (`qil.exe doctor`), cloud connectivity & setup manager for Naiwa Studio."""

from __future__ import annotations

import codecs
import csv
import ctypes
import json
import os
import platform
import re
import shutil
import string
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import requests

from app.runtime_paths import get_app_dir, get_default_data_dir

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


def _has_junction_or_unc_ancestor(path: Path) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    cur = path
    for _ in range(64):
        s = str(cur)
        if s.startswith(("\\\\", "//")):
            return True
        try:
            if os.path.islink(s) or cur.is_symlink():
                return True
        except OSError:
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


def normalize_qil_path_input(raw_path: str | Path | None) -> str:
    """Trim whitespace and strip surrounding quotes copied via Windows 'Copy as path'."""
    s = str(raw_path or "").strip()
    while len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    return s


def describe_qil_path_error(raw_path: str | Path | None) -> str | None:
    """Return a clear plain-Chinese reason if `raw_path` is invalid, or None if safe & valid."""
    raw = normalize_qil_path_input(raw_path)
    if not raw:
        return None
    if "\x00" in raw:
        return "路径包含非法空字符"
    if raw.startswith(("\\\\", "//")):
        return "安全限制：不允许使用网络共享路径，请选择本机硬盘上的 qil.exe"
    try:
        p = Path(raw)
        if not p.is_absolute() or p.drive.startswith("\\\\"):
            return "请填写完整绝对路径（例如 D:\\qwen-image-local\\qil.exe）"
        if _has_junction_or_unc_ancestor(p):
            return "安全限制：路径不能经过目录联接或网络共享目录"
        if not p.exists():
            return "找不到该路径对应的文件，请确认位置是否正确"
        resolved = p.resolve(strict=True)
        resolved_str = str(resolved)
        if resolved_str.startswith(("\\\\", "//")) or resolved.drive.startswith("\\\\"):
            return "安全限制：目标文件位于网络路径，请选择本机硬盘上的 qil.exe"
        if resolved.drive:
            dtype = _win_drive_type(f"{resolved.drive}\\")
            if dtype == DRIVE_REMOTE:
                return "安全限制：不支持网络映射盘上的可执行文件，请移至本机固定硬盘"
        if resolved.is_dir():
            return "填写的是文件夹路径，请指定到具体的 qil.exe 文件"
        if not resolved.is_file():
            return "目标不是有效文件"
        if resolved.name.lower() not in ALLOWED_QIL_NAMES:
            return "出于安全限制，这里只能选择名为 qil.exe（或 qil）的本地千问程序"
        if platform.system() != "Windows" and not os.access(resolved, os.X_OK):
            return "该 qil 文件缺少可执行权限，请先执行 chmod +x"
        return None
    except OSError as exc:
        return f"无法访问该路径：{exc}"


def is_safe_qil_path(raw_path: str | Path) -> bool:
    clean = normalize_qil_path_input(raw_path)
    if not clean:
        return False
    return describe_qil_path_error(clean) is None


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
            if not Path(root).exists():
                continue
            candidates.append(f"{root}qwen-image-local\\qil.exe")
            candidates.append(f"{root}qwen-image-local\\out\\qil.exe")

    for raw in candidates:
        if is_safe_qil_path(raw):
            return Path(normalize_qil_path_input(raw)).resolve()
    return None


def _translate_doctor_problem(raw_problem: str) -> str:
    low = raw_problem.lower()
    if "no nvidia gpu" in low:
        return "未检测到 NVIDIA 独立显卡（本机无法运行本地千问模型，建议使用云端接口或演示模式）"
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
        return max(gpus, key=lambda g: (g["vram_gb"], g["free_vram_gb"]))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0}


def _detect_disk_recommendation(repo_root: Path) -> dict[str, Any]:
    drives: list[dict[str, Any]] = []
    if platform.system() == "Windows":
        letters = [c for c in string.ascii_uppercase if c != "C"] + ["C"]
        for letter in letters:
            root = f"{letter}:\\"
            dtype = _win_drive_type(root)
            if dtype is not None and dtype != DRIVE_FIXED:
                continue
            if not Path(root).exists():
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


def test_cloud_connection(api_base: str, api_key: str, model: str = "gpt-image-1") -> dict[str, Any]:
    """Perform a zero-charge, SSRF-safe connectivity & auth check against an OpenAI-compatible API."""
    from app.backends import _is_safe_public_url
    from app.storage import _validate_cloud_base_url

    clean_base = _validate_cloud_base_url(api_base)
    clean_key = (api_key or "").strip()
    clean_model = (model or "gpt-image-1").strip()
    if not clean_base:
        raise ValueError("请先填写云端接口地址（例如 https://api.openai.com/v1）")
    if not clean_key:
        raise ValueError("请先填写云端 API Key（或先保存过密钥后再测试）")

    parsed = urllib.parse.urlsplit(clean_base)
    allow_loopback = parsed.hostname in ("127.0.0.1", "localhost", "::1")
    path = parsed.path.rstrip("/")
    if path.endswith("/images/edits"):
        models_path = path[: -len("/images/edits")] + "/models"
    elif path.endswith("/models"):
        models_path = path
    else:
        models_path = f"{path}/models"
    probe_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, models_path, "", ""))

    if not _is_safe_public_url(probe_url, allow_loopback=allow_loopback):
        raise ValueError("云端接口地址解析到受保护的内网或非法地址，已出于安全原因拦截")

    def _scrub(text: str) -> str:
        if len(clean_key) >= 8 and clean_key in text:
            return text.replace(clean_key, "***")
        return text

    t0 = time.time()
    try:
        resp = requests.get(
            probe_url,
            headers={"Authorization": f"Bearer {clean_key}", "Accept": "application/json"},
            timeout=8,
            allow_redirects=False,
        )
    except requests.exceptions.SSLError as exc:
        return {
            "ok": False,
            "status_code": 0,
            "latency_ms": int((time.time() - t0) * 1000),
            "model_found": False,
            "message": _scrub(f"安全证书校验失败（SSL 错误），请检查接口域名或本机网络代理：{exc}")[:200],
        }
    except requests.exceptions.Timeout:
        return {
            "ok": False,
            "status_code": 0,
            "latency_ms": int((time.time() - t0) * 1000),
            "model_found": False,
            "message": "连接超时（8 秒未响应），请检查接口地址是否可访问或网络代理是否开启",
        }
    except requests.exceptions.RequestException as exc:
        return {
            "ok": False,
            "status_code": 0,
            "latency_ms": int((time.time() - t0) * 1000),
            "model_found": False,
            "message": _scrub(f"无法连接到云端接口：{exc}")[:200],
        }

    latency_ms = int((time.time() - t0) * 1000)
    code = resp.status_code

    if 300 <= code < 400:
        return {
            "ok": False,
            "status_code": code,
            "latency_ms": latency_ms,
            "model_found": False,
            "message": f"接口返回重定向（HTTP {code}），出于安全考虑已拦截，请填写最终直连地址",
        }
    if code in (401, 403):
        return {
            "ok": False,
            "status_code": code,
            "latency_ms": latency_ms,
            "model_found": False,
            "message": f"服务器可连通，但 API Key 无效或权限不足（HTTP {code}），请核对密钥",
        }
    if code == 200:
        model_found = False
        model_count = 0
        try:
            body = resp.json()
            data_list = body.get("data") if isinstance(body, dict) else None
            if isinstance(data_list, list):
                model_count = len(data_list)
                ids = {str(m.get("id", "")).strip() for m in data_list if isinstance(m, dict)}
                model_found = clean_model in ids
        except ValueError:
            pass
        if model_found:
            msg = f"云端连通成功（{latency_ms} ms），密钥有效且已确认支持模型“{clean_model}”"
        elif model_count > 0:
            msg = f"云端连通成功（{latency_ms} ms，密钥有效，共返回 {model_count} 个模型；列表未列出“{clean_model}”，部分中转站仍可直接调用）"
        else:
            msg = f"云端连通成功（{latency_ms} ms），密钥验证通过"
        return {
            "ok": True,
            "status_code": code,
            "latency_ms": latency_ms,
            "model_found": model_found,
            "message": msg,
        }
    if code == 404:
        return {
            "ok": False,
            "status_code": code,
            "latency_ms": latency_ms,
            "model_found": False,
            "message": "服务器已连通，但 /models 地址返回 404（请检查 Base URL 是否漏写 /v1；若中转站仅开放生图接口，可直接点击生成验证）",
        }
    return {
        "ok": False,
        "status_code": code,
        "latency_ms": latency_ms,
        "model_found": False,
        "message": _scrub(f"云端返回异常状态 HTTP {code}：{resp.text[:140]}"),
    }


def _is_safe_models_dir(raw_dir: str) -> bool:
    clean = normalize_qil_path_input(raw_dir)
    if not clean or "\x00" in clean or clean.startswith(("\\\\", "//")):
        return False
    p = Path(clean)
    if not p.is_absolute() or p.drive.startswith("\\\\"):
        return False
    if _has_junction_or_unc_ancestor(p):
        return False
    if p.drive:
        dtype = _win_drive_type(f"{p.drive}\\")
        if dtype == DRIVE_REMOTE:
            return False
    # Resolve the deepest existing ancestor to block symlinks/reparse points leading to UNC or DRIVE_REMOTE
    cur = p
    for _ in range(64):
        try:
            if cur.exists():
                resolved = cur.resolve(strict=True)
                resolved_str = str(resolved)
                if resolved_str.startswith(("\\\\", "//")) or resolved.drive.startswith("\\\\"):
                    return False
                if resolved.drive:
                    dtype = _win_drive_type(f"{resolved.drive}\\")
                    if dtype == DRIVE_REMOTE:
                        return False
                break
        except OSError:
            return False
        if cur.parent == cur:
            break
        cur = cur.parent
    return True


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


def _measure_models_downloaded_gb(models_dir: Path) -> float:
    total = 0
    if not models_dir.is_dir():
        return 0.0
    try:
        for p in models_dir.rglob("*"):
            if p.is_file() and p.suffix.lower() in (".safetensors", ".part"):
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return round(total / (1024**3), 2)


class LocalSetupRunner:
    """Background resumable `qil.exe setup` manager with live step percentage, disk tracking & cancel."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_proc: subprocess.Popen[bytes] | None = None
        self._state: dict[str, Any] = {
            "running": False,
            "status": "idle",  # idle | running | completed | failed | cancelled
            "stageText": "",
            "lastLine": "",
            "progressPct": 0,
            "stepsDone": 0,
            "stepsTotal": 7,
            "downloadedGb": 0.0,
            "runtimeDir": "",
            "modelsDir": "",
            "source": "mirror",
            "speed": "turbo",
            "error": None,
            "startedAt": 0.0,
            "finishedAt": 0.0,
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass

    def cancel(self) -> bool:
        proc: subprocess.Popen[bytes] | None = None
        with self._lock:
            if not self._state["running"]:
                return False
            self._cancel.set()
            self._state["stageText"] = "正在取消模型安装…"
            proc = self._active_proc
        if proc is not None:
            try:
                self._terminate_proc(proc)
            except OSError:
                pass
        return True

    def shutdown(self, timeout: float = 3.0) -> None:
        self._cancel.set()
        with self._lock:
            proc = self._active_proc
            th = self._thread
        if proc is not None:
            try:
                self._terminate_proc(proc)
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

        with self._lock:
            if self._state["running"]:
                raise ValueError("已有本地模型安装任务正在运行，请等待完成或先取消")
            self._cancel.clear()
            self._state = {
                "running": True,
                "status": "running",
                "stageText": "正在启动一键安装（自动配置运行环境与模型权重，支持断点续传）…",
                "lastLine": "",
                "progressPct": 3,
                "stepsDone": 0,
                "stepsTotal": 7,
                "downloadedGb": _measure_models_downloaded_gb(Path(clean_models)),
                "runtimeDir": clean_runtime,
                "modelsDir": clean_models,
                "source": source,
                "speed": speed,
                "error": None,
                "startedAt": time.time(),
                "finishedAt": 0.0,
            }

        th = threading.Thread(
            target=self._run,
            args=(qil_path, clean_models, clean_runtime, source, speed),
            name="naiwa-local-setup",
            daemon=True,
        )
        with self._lock:
            self._thread = th
        th.start()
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
        env = dict(os.environ)
        env["QIL_VERBOSE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        kwargs: dict[str, Any] = {}
        if platform.system() == "Windows":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc: subprocess.Popen[bytes] | None = None
        last_lines: list[str] = []
        done_steps: set[str] = set()
        models_path = Path(models_dir)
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
            with self._lock:
                self._active_proc = proc
            if self._cancel.is_set():
                self._terminate_proc(proc)
            assert proc.stdout is not None
            stop_reader = threading.Event()

            def _read_stream() -> None:
                assert proc is not None and proc.stdout is not None
                fd = proc.stdout.fileno()
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                buf = ""

                def _consume_line(raw_ln: str) -> None:
                    clean = raw_ln.strip()
                    if not clean:
                        return
                    last_lines.append(clean[:220])
                    if len(last_lines) > 40:
                        del last_lines[:15]
                    # Parse qil-cli step markers: `… <id> <detail>`, `✓ <id>`, `· <id> already ...`
                    if clean.startswith(("✓ ", "· ", "… ")):
                        mark = clean[0]
                        rest = clean[2:].strip().split(" ", 1)
                        step_id = rest[0]
                        detail = rest[1].strip() if len(rest) > 1 else ""
                        if mark in ("✓", "·") and step_id != "ready.":
                            done_steps.add(step_id)
                        friendly = _friendly_setup_step(step_id, detail)
                        pct = min(96, max(5, int((len(done_steps) / 7.0) * 92) + (4 if mark == "…" else 0)))
                        with self._lock:
                            self._state["stepsDone"] = min(7, len(done_steps))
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
                            except OSError:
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
                except OSError:
                    pass

            reader = threading.Thread(target=_read_stream, daemon=True)
            reader.start()

            last_disk_tick = 0.0
            while True:
                if self._cancel.is_set():
                    self._terminate_proc(proc)
                    break
                now_t = time.time()
                if now_t - last_disk_tick >= 1.2:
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
            reader.join(timeout=1.5)
            try:
                proc.stdout.close()
            except OSError:
                pass

            if self._cancel.is_set():
                with self._lock:
                    self._state.update(
                        running=False,
                        status="cancelled",
                        stageText="已取消模型安装（下次点击会自动断点续传）",
                        finishedAt=time.time(),
                    )
            elif proc.returncode == 0:
                with self._lock:
                    self._state.update(
                        running=False,
                        status="completed",
                        progressPct=100,
                        stepsDone=7,
                        downloadedGb=_measure_models_downloaded_gb(models_path),
                        stageText="本地运行环境与模型权重安装完成！",
                        finishedAt=time.time(),
                    )
            else:
                tail = " | ".join(last_lines[-3:]) or f"exit={proc.returncode}"
                with self._lock:
                    self._state.update(
                        running=False,
                        status="failed",
                        stageText="本地模型安装中断（支持断点续传，检查网络或代理后可重试）",
                        error=tail[:260],
                        finishedAt=time.time(),
                    )
        except Exception as exc:
            with self._lock:
                self._state.update(
                    running=False,
                    status="failed",
                    stageText="本地模型安装异常",
                    error=str(exc)[:260],
                    finishedAt=time.time(),
                )
        finally:
            with self._lock:
                self._active_proc = None


def inspect_environment(
    repo_root: Path,
    settings: dict[str, Any] | None = None,
    data_dir: Path | None = None,
    app_dir: Path | None = None,
) -> dict[str, Any]:
    cfg = settings or {}
    gpu = _detect_gpu()
    disk = _detect_disk_recommendation(repo_root)
    qil_path = find_qil_executable(cfg.get("local_qil_path"), app_dir=app_dir)
    qil_found = qil_path is not None

    qil_doctor: dict[str, Any] | None = inspect_qil_doctor(qil_path) if qil_path is not None else None
    models_ready = bool(qil_doctor and qil_doctor.get("ready"))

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

    if qil_doctor and qil_doctor.get("models_dir"):
        _add_model_dir(str(qil_doctor["models_dir"]))
    for d in KNOWN_MODEL_DIRS:
        _add_model_dir(d)
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        _add_model_dir(str(Path(local_app) / "qwen-image-local"))

    local_endpoint = (
        str(cfg.get("local_endpoint") or "").strip()
        or os.environ.get("NAIWA_LOCAL_ENDPOINT", "").strip()
        or "http://127.0.0.1:8188"
    )
    comfy_online = _probe_comfyui(local_endpoint) if local_endpoint else False

    # Genuine readiness: qil.exe MUST exist AND `qil doctor` confirms runtime + weights are installed!
    local_ready = qil_found and models_ready
    can_run_local = bool(gpu["detected"] and gpu["vram_gb"] >= 7.5)
    cloud_configured = bool(
        str(cfg.get("cloud_api_key") or "").strip()
        and str(cfg.get("cloud_api_base") or "").strip()
    )

    # recommended_channel MUST always be an immediately usable channel (never strand a new user!)
    if local_ready:
        recommended_channel = "local_qwen"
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
    elif qil_found and not models_ready:
        recommended_channel = "cloud_ref" if cloud_configured else "demo"
        missing_n = len((qil_doctor or {}).get("missing_items") or [])
        local_status_text = (
            f"已找到 qil.exe，但尚有 {missing_n} 项运行环境或模型权重未下载，可点击下方「一键安装模型」补齐"
            if missing_n > 0
            else "已找到 qil.exe，但体检未显示就绪，请点击「一键安装模型」或检查运行环境"
        )
    elif can_run_local:
        recommended_channel = "cloud_ref" if cloud_configured else "demo"
        local_status_text = (
            f"检测到 {gpu['name']}（{gpu['vram_gb']} GB 显存），硬件满足本地运行条件；"
            "尚未定位到 qil.exe，可填写路径、浏览选择，或先用演示模式 / 云端接口"
        )
    elif cloud_configured:
        recommended_channel = "cloud_ref"
        local_status_text = "未检测到 8 GB 以上 NVIDIA 独立显卡，推荐直接使用已配置的云端接口"
    else:
        recommended_channel = "demo"
        local_status_text = "未检测到 8 GB 以上 NVIDIA 独立显卡，建议先用演示模式体验，或填写云端接口密钥"

    base_app_dir = (app_dir or get_app_dir()).resolve()
    qil_bundled = bool(qil_path is not None and qil_path.is_relative_to(base_app_dir))

    rec_base_dir = (
        f"{disk['recommended_drive']}qwen-image-local"
        if platform.system() == "Windows"
        else str(Path.home() / "qwen-image-local")
    )
    rec_models_dir = (
        str(qil_doctor["models_dir"])
        if qil_doctor and qil_doctor.get("models_dir") and Path(str(qil_doctor["models_dir"])).is_dir()
        else str(Path(rec_base_dir) / "models")
    )
    rec_runtime_dir = (
        str(qil_doctor["runtime_dir"])
        if qil_doctor and qil_doctor.get("runtime_dir") and Path(str(qil_doctor["runtime_dir"])).is_dir()
        else str(Path(rec_base_dir) / "runtime")
    )

    effective_data_dir = (data_dir or get_default_data_dir(repo_root)).resolve()
    return {
        "os": f"{platform.system()} {platform.release()}",
        "gpu": gpu,
        "disk": disk,
        "can_run_local": can_run_local,
        "qil_found": qil_found,
        "qil_bundled": qil_bundled,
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
        "recommended_channel": recommended_channel,
        "local_status_text": local_status_text,
        "data_dir": str(effective_data_dir),
    }
