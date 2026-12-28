"""Persistent local storage under `_local/studio_data/` (strictly gitignored).

Handles atomic JSON persistence (Windows-safe temp + fsync + retry), non-destructive
run replacement, orphan media cleanup, EXIF/alpha-safe uploads, and lock-free ZIP exports.
"""

from __future__ import annotations

import copy
import io
import ipaddress
import json
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.parse
import uuid
import zipfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageOps

from app.captioner import (
    VALID_CAPTION_STYLES,
    is_caption_active,
    normalize_caption_config,
    render_caption_overlay_assets,
    render_caption_preview,
    render_captioned_image,
)
from app.logging_setup import register_secret
from app.presets_loader import PresetBundle
from app.runtime_paths import get_default_data_dir

MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_IMAGE_PIXELS = 25_000_000  # 25 MP decompression bomb guard
MAX_IMAGE_AXIS = 10_000
ALLOWED_UPLOAD_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
ALLOWED_DATA_MEDIA_SUBDIRS = {"outputs", "captioned", "uploads", "custom_chars", "tmp"}
ALLOWED_MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".webm"}
ITEM_MEDIA_URL_KEYS = ("image", "captionedImage", "video", "gif", "poster", "captionedVideo", "captionedGif")


class WorkStateConflictError(RuntimeError):
    """Raised when a compare-and-swap media update detects the work changed concurrently."""

DEFAULT_CLOUD_API_BASE = "https://api.openai.com/v1"
DEFAULT_VIDEO_PROVIDER = "dashscope_wan"
DEFAULT_VIDEO_API_BASE = "https://dashscope.aliyuncs.com/api/v1"
DEFAULT_VIDEO_MODEL = "wan2.6-i2v-flash"
VALID_LOCAL_BACKEND_MODES = {"auto", "qil", "sdcpp"}
VALID_SDCPP_VRAM_OPTIONS = {"auto", "3.5", "4", "5", "6", "8"}

VALID_LAYOUTS = {"chat", "workbench"}
VALID_CREATION_TYPES = {"scene", "sticker"}
VALID_COLOR_SCHEMES = {"light dark", "dark", "light"}
VALID_SUBMIT_KEYS = {"enter", "ctrl-enter"}
VALID_QUEUE_MODES = {"queue", "replace"}
BOOL_SETTING_KEYS = {
    "keep_versions",
    "prevent_sleep",
    "auto_yield_light",
    "onboarding_done",
    "update_check_enabled",
    "cloud_exact_url",
    "allow_private_cloud_relay",
    "video_exact_url",
}
VALID_CLOUD_PROTOCOLS = {
    "auto",
    "openai_edits",
    "openai_generations",
    "openai_chat",
    "gemini_native",
    "dashscope_image",
    "bfl_flux",
    "fal_queue",
    "comfyui",
    "pollinations",
}
VALID_AUTH_MODES = {
    "auto",
    "bearer",
    "raw",
    "key",
    "token",
    "appcode",
    "x_api_key",
    "api_key",
    "apikey",
    "x_goog_api_key",
    "x_key",
    "mj_secret",
    "query_key",
    "kling_jwt",
    "pruna_model",
    "cashu",
    "none",
}
VALID_KEY_POOL_MODES = {"client_rotate", "raw_passthrough"}
VALID_VIDEO_DIALECTS = {
    "auto",
    "openai_videos",
    "newapi_video",
    "kling_video",
    "gemini_veo",
    "chat_video",
    "duomi_video",
    "grsai_video",
    "suchuang_video",
    "dashscope_wan",
    "minimax_video",
    "volc_seedance",
}
_SAFE_URL_QUERY_KEYS = frozenset({"api-version", "key"})
_DASHSCOPE_FAMILY_SUFFIX = ".maas.aliyuncs.com"
_DASHSCOPE_FAMILY_HOSTS = frozenset({"dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com"})

_LEGACY_ACTION_MIGRATION: dict[str, tuple[str, str]] = {
    "hold_hot_drink": ("blank_stare", "hot_drink"),
    "sip_milk_tea": ("none", "milk_tea"),
    "eat_noodles": ("none", "ramen_bowl"),
    "fishing_pole": ("none", "fishing_rod"),
    "wear_headphones": ("sleepy_doze", "headphones"),
    "overtime_laptop": ("tired_slump", "laptop_coffee"),
    "raincoat_snack": ("blank_stare", "raincoat"),
    "cool_sunglasses": ("hands_on_hips", "cool_sunglasses"),
    "hold_umbrella": ("none", "umbrella"),
    "hug_gift_box": ("none", "gift_box"),
    "doze_blanket": ("sleepy_doze", "soft_blanket"),
    "magnifying_clue": ("none", "magnifier"),
    "propeller_cap_blank": ("blank_stare", "propeller_cap"),
    "chef_hat_pan": ("none", "frying_pan"),
}


def _migrate_legacy_session(sess: Any) -> bool:
    """Idempotently migrate retired `solidBg` and compound `actionPresetId` fields on stored sessions."""
    if not isinstance(sess, dict):
        return False
    changed = False
    if "solidBg" in sess:
        legacy_solid = bool(sess.pop("solidBg", False))
        if "creationType" not in sess:
            sess["creationType"] = "sticker" if legacy_solid else "scene"
        changed = True
    if sess.get("creationType") not in VALID_CREATION_TYPES:
        sess["creationType"] = "scene"
        changed = True
    cur_action = str(sess.get("actionPresetId") or "none").strip() or "none"
    cur_outfit = str(sess.get("outfitPresetId") or "none").strip() or "none"
    if cur_action in _LEGACY_ACTION_MIGRATION:
        new_act, new_out = _LEGACY_ACTION_MIGRATION[cur_action]
        sess["actionPresetId"] = new_act
        if cur_outfit == "none":
            sess["outfitPresetId"] = new_out
        changed = True
    elif "outfitPresetId" not in sess:
        sess["outfitPresetId"] = "none"
        changed = True
    return changed


def _migrate_legacy_caption_item(item: Any) -> bool:
    """Idempotently migrate retired `ink_stamp` style references to `burst` on stored session items."""
    if not isinstance(item, dict):
        return False
    changed = False
    if isinstance(item.get("captionStyle"), str) and item["captionStyle"].strip() == "ink_stamp":
        item["captionStyle"] = "burst"
        changed = True
    cfg = item.get("captionConfig")
    if isinstance(cfg, dict):
        if isinstance(cfg.get("style"), str) and cfg["style"].strip() == "ink_stamp":
            cfg["style"] = "burst"
            changed = True
        extras = cfg.get("extraLayers")
        if isinstance(extras, list):
            for layer in extras:
                if isinstance(layer, dict) and isinstance(layer.get("style"), str) and layer["style"].strip() == "ink_stamp":
                    layer["style"] = "burst"
                    changed = True
    return changed


_DASHSCOPE_CN_WORKSPACE_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)?\.maas\.aliyuncs\.com$"
)


def _is_dashscope_cn_family_host(host: str) -> bool:
    low = (host or "").strip().lower().rstrip(".")
    return low == "dashscope.aliyuncs.com" or bool(_DASHSCOPE_CN_WORKSPACE_RE.match(low))


def _is_dashscope_intl_family_host(host: str) -> bool:
    low = (host or "").strip().lower().rstrip(".")
    return low == "dashscope-intl.aliyuncs.com"


def _same_cloud_credential_scope(old_base: str, new_base: str) -> bool:
    """Return True when changing URL stays on same host/port/scheme or same DashScope region family."""
    o = (old_base or "").strip().rstrip("/")
    n = (new_base or "").strip().rstrip("/")
    if not o or not n:
        return False
    if o == n:
        return True
    try:
        po = urllib.parse.urlsplit(o)
        pn = urllib.parse.urlsplit(n)
        oh = (po.hostname or "").strip().rstrip(".").lower()
        nh = (pn.hostname or "").strip().rstrip(".").lower()
        raw_op = po.port
        raw_np = pn.port
    except ValueError:
        return False
    if raw_op == 0 or raw_np == 0:
        return False
    oscheme = po.scheme.lower()
    nscheme = pn.scheme.lower()
    if not oh or not nh or oscheme != nscheme:
        return False
    op = raw_op if raw_op is not None else (443 if oscheme == "https" else 80)
    np = raw_np if raw_np is not None else (443 if nscheme == "https" else 80)
    if oh == nh and op == np:
        return True
    if oscheme == "https" and op == 443 and np == 443:
        if _is_dashscope_cn_family_host(oh) and _is_dashscope_cn_family_host(nh):
            return True
        if _is_dashscope_intl_family_host(oh) and _is_dashscope_intl_family_host(nh):
            return True
    return False


def _mask_url_secret_query(raw_url: str) -> str:
    """Redact `?key=...` / `?api_key=...` / `?token=...` values in URLs exposed via public settings."""
    clean = (raw_url or "").strip()
    if not clean or "?" not in clean:
        return clean
    try:
        parts = urllib.parse.urlsplit(clean)
        q_pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        return clean
    secret_keys = {"key", "api_key", "apikey", "token", "access_token", "sig", "signature"}
    changed = False
    masked_pairs: list[tuple[str, str]] = []
    for k, v in q_pairs:
        if k.lower() in secret_keys and v:
            masked_pairs.append((k, mask_secret(v)))
            changed = True
        else:
            masked_pairs.append((k, v))
    if not changed:
        return clean
    new_query = urllib.parse.urlencode(masked_pairs)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def _register_url_query_secrets(raw_url: str) -> None:
    clean = (raw_url or "").strip()
    if not clean or "?" not in clean:
        return
    try:
        parts = urllib.parse.urlsplit(clean)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=False):
            if k.lower() in ("key", "api_key", "apikey", "token", "access_token") and v:
                register_secret(v)
    except ValueError:
        return


def _validate_cloud_base_url(
    raw: str,
    *,
    allow_private_lan: bool = False,
    allow_query: bool = False,
) -> str:
    clean = (raw or "").strip()
    if not clean:
        return ""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in clean):
        raise ValueError("云端接口地址包含非法控制字符")
    if clean == "#":
        raise ValueError("云端接口地址不能为空（不能仅填一个 #）")
    if clean.endswith("#"):
        clean = clean[:-1]
    clean = clean.rstrip("/")
    if not clean:
        return ""
    if "://" in clean:
        sc, rest = clean.split("://", 1)
        clean = f"{sc.lower()}://{rest}"
    try:
        parsed = urllib.parse.urlparse(clean)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("云端接口地址格式或端口无效") from exc
    if port == 0:
        raise ValueError("云端接口地址不允许使用端口 0")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("云端接口地址不允许包含内嵌账号密码")
    if parsed.fragment:
        raise ValueError("云端接口地址请勿包含锚点片段（末尾单独 # 可表示原样直连）")
    if parsed.query:
        if not allow_query:
            raise ValueError("云端接口地址请勿包含查询参数或锚点")
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        bad_keys = [k for k in qs if k.lower() not in _SAFE_URL_QUERY_KEYS]
        if bad_keys:
            raise ValueError(f"云端接口地址含不支持的查询参数：{', '.join(bad_keys)}")
    if parsed.scheme == "https" and parsed.hostname:
        return clean
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        return clean
    if parsed.scheme == "http" and allow_private_lan and parsed.hostname:
        from app.cloud_http import is_private_lan_ip, is_valid_private_lan_hostname

        try:
            ip_obj = ipaddress.ip_address(parsed.hostname)
            if is_private_lan_ip(ip_obj):
                return clean
        except ValueError:
            if is_valid_private_lan_hostname(parsed.hostname):
                return clean
    raise ValueError("云端接口地址必须使用 https://（或本机 http://127.0.0.1 / localhost）")


def _validate_local_endpoint(raw: str) -> str:
    clean = (raw or "").strip().rstrip("/")
    if not clean:
        return ""
    from app.setup_manager import is_loopback_url

    if not is_loopback_url(clean):
        raise ValueError("本地服务地址仅允许指向本机回环地址（127.0.0.1 / localhost）")
    return clean


def mask_secret(secret: str) -> str:
    clean = (secret or "").strip()
    if not clean:
        return ""
    if len(clean) <= 12:
        return "****"
    return f"****{clean[-4:]}"


def _composite_to_white_rgb(im: Image.Image) -> Image.Image:
    im = ImageOps.exif_transpose(im)
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(bg, rgba).convert("RGB")
    return im.convert("RGB")


def crop_square_front_thumb(sheet_path: Path, out_thumb: Path) -> Path:
    """Crop the left front view from a studio 3-view sheet into a crisp 512x512 square (C-speed Pillow)."""
    out_thumb.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(sheet_path) as raw:
        im = _composite_to_white_rgb(raw)
    w, h = im.size
    left_w = max(1, int(w * 0.365))
    left_crop = im.crop((0, 0, left_w, h))
    cw, ch = left_crop.size

    # Estimate studio backdrop color from left-crop corners (handles off-white like (246, 244, 247))
    corners = [
        left_crop.getpixel((0, 0)),
        left_crop.getpixel((cw - 1, 0)),
        left_crop.getpixel((0, ch - 1)),
        left_crop.getpixel((cw - 1, ch - 1)),
    ]
    bg_rgb = tuple(int(sum(c[i] for c in corners) / 4) for i in range(3))
    bg_img = Image.new("RGB", left_crop.size, bg_rgb)
    diff = ImageChops.difference(left_crop, bg_img).convert("L")
    # Foreground pixels differ noticeably (> 16) from the estimated studio background
    mask = diff.point(lambda v: 255 if v > 16 else 0)
    bbox = mask.getbbox()

    if not bbox or (bbox[2] - bbox[0]) < 8 or (bbox[3] - bbox[1]) < 8:
        # Fallback: center square of left third (never middle 45-deg view!)
        side = min(cw, ch)
        cx, cy = cw // 2, ch // 2
        left_crop.crop((cx - side // 2, cy - side // 2, cx + side // 2, cy + side // 2)).resize(
            (512, 512), Image.Resampling.LANCZOS
        ).save(out_thumb, "PNG")
        return out_thumb

    min_x, min_y, max_x, max_y = bbox
    bw = max_x - min_x
    bh = max_y - min_y
    side = max(64, int(max(bw, bh) * 1.18))
    tight = left_crop.crop(bbox)
    canvas = Image.new("RGB", (side, side), bg_rgb)
    canvas.paste(tight, ((side - bw) // 2, (side - bh) // 2))
    canvas.resize((512, 512), Image.Resampling.LANCZOS).save(out_thumb, "PNG")
    return out_thumb


class StudioStorage:
    def __init__(self, repo_root: Path, presets: PresetBundle, data_dir: Path | None = None) -> None:
        self.repo_root = repo_root.resolve()
        self.presets = presets
        self.data_dir = (data_dir or get_default_data_dir(self.repo_root)).resolve()
        self.outputs_dir = self.data_dir / "outputs"
        self.captioned_dir = self.data_dir / "captioned"
        self.uploads_dir = self.data_dir / "uploads"
        self.custom_chars_dir = self.data_dir / "custom_chars"
        self.tmp_dir = self.data_dir / "tmp"
        for d in (self.data_dir, self.outputs_dir, self.captioned_dir, self.uploads_dir, self.custom_chars_dir, self.tmp_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._sessions_file = self.data_dir / "sessions.json"
        self._custom_chars_file = self.data_dir / "custom_characters.json"
        self._settings_file = self.data_dir / "settings.json"
        self._cloud_video_jobs_file = self.data_dir / "cloud_video_jobs.json"
        self._lock = threading.RLock()

        self._settings = self._load_or_init_settings()
        self._custom_chars = self._load_or_init_custom_chars()
        self._sessions = self._load_or_init_sessions()
        self._cloud_video_jobs = self._load_cloud_video_jobs()
        self._prune_stale_tmp_files()
        self._prune_stale_upload_files()

    def _prune_stale_tmp_files(self, max_age_sec: float = 24 * 3600) -> None:
        now = time.time()
        try:
            for p in self.tmp_dir.iterdir():
                if p.is_file():
                    try:
                        if (now - p.stat().st_mtime) > max_age_sec:
                            p.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError:
            pass

    def _prune_stale_upload_files(self, max_age_sec: float = 24 * 3600) -> None:
        now = time.time()
        with self._lock:
            active_refs = self._collect_referenced_data_urls_locked()
        try:
            for p in self.uploads_dir.iterdir():
                if p.is_file():
                    rel_url = f"data/uploads/{p.name}"
                    if rel_url in active_refs:
                        continue
                    try:
                        if (now - p.stat().st_mtime) > max_age_sec:
                            p.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError:
            pass

    def _atomic_write_json(self, path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(path.parent),
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(serialized)
                fh.flush()
                os.fsync(fh.fileno())

            last_err: OSError | None = None
            for attempt in range(8):
                try:
                    os.replace(tmp_path, path)
                    tmp_path = None
                    return
                except PermissionError as exc:
                    last_err = exc
                    time.sleep(0.015 * (attempt + 1))
            if last_err is not None:
                raise last_err
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _sanitize_settings_dict(self, raw: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
        out = dict(base)
        valid_channels = {c["id"] for c in self.presets.channels}
        valid_qualities = {q["id"] for q in self.presets.quality_presets}
        if raw.get("layout") in VALID_LAYOUTS:
            out["layout"] = raw["layout"]
        if raw.get("color_scheme") in VALID_COLOR_SCHEMES:
            out["color_scheme"] = raw["color_scheme"]
        if raw.get("submit_key") in VALID_SUBMIT_KEYS:
            out["submit_key"] = raw["submit_key"]
        if raw.get("queue_mode") in VALID_QUEUE_MODES:
            out["queue_mode"] = raw["queue_mode"]
        if raw.get("channel") in valid_channels:
            out["channel"] = raw["channel"]
        if isinstance(raw.get("quality"), str) and raw["quality"] in valid_qualities:
            out["quality"] = raw["quality"]
        if isinstance(raw.get("local_backend_mode"), str) and raw["local_backend_mode"] in VALID_LOCAL_BACKEND_MODES:
            out["local_backend_mode"] = raw["local_backend_mode"]
        if str(raw.get("local_sdcpp_vram_gb") or "").strip() in VALID_SDCPP_VRAM_OPTIONS:
            out["local_sdcpp_vram_gb"] = str(raw["local_sdcpp_vram_gb"]).strip()
        if str(raw.get("cloud_protocol") or "").strip() in VALID_CLOUD_PROTOCOLS:
            out["cloud_protocol"] = str(raw["cloud_protocol"]).strip()
        if str(raw.get("cloud_auth_mode") or "").strip() in VALID_AUTH_MODES:
            out["cloud_auth_mode"] = str(raw["cloud_auth_mode"]).strip()
        if str(raw.get("cloud_key_pool_mode") or "").strip() in VALID_KEY_POOL_MODES:
            out["cloud_key_pool_mode"] = str(raw["cloud_key_pool_mode"]).strip()
        if str(raw.get("video_dialect") or "").strip() in VALID_VIDEO_DIALECTS:
            out["video_dialect"] = str(raw["video_dialect"]).strip()
        if str(raw.get("video_auth_mode") or "").strip() in VALID_AUTH_MODES:
            out["video_auth_mode"] = str(raw["video_auth_mode"]).strip()
        if str(raw.get("video_key_pool_mode") or "").strip() in VALID_KEY_POOL_MODES:
            out["video_key_pool_mode"] = str(raw["video_key_pool_mode"]).strip()
        for bk in BOOL_SETTING_KEYS:
            if isinstance(raw.get(bk), bool):
                out[bk] = raw[bk]
        for sk in (
            "local_qil_path",
            "local_sdcpp_path",
            "local_sdcpp_models_dir",
            "local_endpoint",
            "cloud_api_base",
            "cloud_backup_base",
            "cloud_model",
            "cloud_api_key",
            "video_provider",
            "video_api_base",
            "video_backup_base",
            "video_model",
            "video_api_key",
            "ffmpeg_path",
        ):
            if isinstance(raw.get(sk), str):
                out[sk] = raw[sk].strip()
        allow_lan = bool(out.get("allow_private_cloud_relay"))
        try:
            out["local_endpoint"] = _validate_local_endpoint(str(out.get("local_endpoint") or ""))
        except ValueError:
            out["local_endpoint"] = base.get("local_endpoint", "http://127.0.0.1:8188")
        try:
            out["cloud_api_base"] = _validate_cloud_base_url(
                str(out.get("cloud_api_base") or ""),
                allow_private_lan=allow_lan,
                allow_query=True,
            )
        except ValueError:
            out["cloud_api_base"] = base.get("cloud_api_base", DEFAULT_CLOUD_API_BASE)
            out["cloud_api_key"] = ""
        try:
            out["cloud_backup_base"] = _validate_cloud_base_url(
                str(out.get("cloud_backup_base") or ""),
                allow_private_lan=allow_lan,
                allow_query=True,
            )
        except ValueError:
            out["cloud_backup_base"] = ""
        if not out.get("cloud_model"):
            out["cloud_model"] = "gpt-image-1"
        valid_video_providers = {
            str(p.get("id") or "") for p in (self.presets.video_models.get("providers") or []) if p.get("id")
        } or {DEFAULT_VIDEO_PROVIDER}
        if out.get("video_provider") not in valid_video_providers:
            out["video_provider"] = base.get("video_provider", DEFAULT_VIDEO_PROVIDER)
        try:
            out["video_api_base"] = _validate_cloud_base_url(
                str(out.get("video_api_base") or ""),
                allow_private_lan=allow_lan,
                allow_query=True,
            )
        except ValueError:
            out["video_api_base"] = base.get("video_api_base", DEFAULT_VIDEO_API_BASE)
            out["video_api_key"] = ""
        try:
            out["video_backup_base"] = _validate_cloud_base_url(
                str(out.get("video_backup_base") or ""),
                allow_private_lan=allow_lan,
                allow_query=True,
            )
        except ValueError:
            out["video_backup_base"] = ""
        if not out.get("video_model"):
            out["video_model"] = base.get("video_model", DEFAULT_VIDEO_MODEL)
        return out

    def _load_or_init_settings(self) -> dict[str, Any]:
        raw_local_ep = os.environ.get("NAIWA_LOCAL_ENDPOINT", "").strip()
        try:
            env_local_ep = _validate_local_endpoint(raw_local_ep) or "http://127.0.0.1:8188"
        except ValueError:
            env_local_ep = "http://127.0.0.1:8188"
        raw_cloud_base = os.environ.get("NAIWA_CLOUD_API_BASE", "").strip()
        try:
            env_cloud_base = _validate_cloud_base_url(raw_cloud_base, allow_query=True) or DEFAULT_CLOUD_API_BASE
        except ValueError:
            env_cloud_base = DEFAULT_CLOUD_API_BASE
        env_cloud_model = os.environ.get("NAIWA_CLOUD_MODEL", "").strip() or "gpt-image-1"
        video_defaults = self.presets.video_models.get("defaults") or {}
        valid_video_providers = {
            str(p.get("id") or "") for p in (self.presets.video_models.get("providers") or []) if p.get("id")
        } or {DEFAULT_VIDEO_PROVIDER}
        raw_video_provider = os.environ.get("NAIWA_VIDEO_PROVIDER", "").strip()
        env_video_provider = (
            raw_video_provider
            if raw_video_provider in valid_video_providers
            else str(video_defaults.get("provider") or DEFAULT_VIDEO_PROVIDER)
        )
        default_provider_obj = self.presets.get_video_provider(env_video_provider, strict=False)
        default_provider_base = str(default_provider_obj.get("default_api_base") or DEFAULT_VIDEO_API_BASE)
        default_provider_model = str(default_provider_obj.get("default_model") or DEFAULT_VIDEO_MODEL)
        raw_video_base = os.environ.get("NAIWA_VIDEO_API_BASE", "").strip()
        try:
            env_video_base = _validate_cloud_base_url(raw_video_base, allow_query=True) or default_provider_base
        except ValueError:
            env_video_base = default_provider_base
        env_video_model = os.environ.get("NAIWA_VIDEO_MODEL", "").strip() or default_provider_model
        defaults = {
            "layout": "chat",
            "color_scheme": "light dark",
            "submit_key": "enter",
            "queue_mode": "queue",
            "keep_versions": True,
            "prevent_sleep": True,
            "auto_yield_light": True,
            "update_check_enabled": True,
            "channel": self.presets.defaults.get("channel", "local_qwen"),
            "quality": self.presets.defaults.get("quality", "turbo"),
            "local_backend_mode": "auto",
            "local_qil_path": "",
            "local_sdcpp_path": "",
            "local_sdcpp_models_dir": "",
            "local_sdcpp_vram_gb": "auto",
            "local_endpoint": env_local_ep,
            "cloud_api_base": env_cloud_base,
            "cloud_backup_base": "",
            "cloud_model": env_cloud_model,
            "cloud_protocol": "auto",
            "cloud_auth_mode": "auto",
            "cloud_key_pool_mode": "client_rotate",
            "cloud_exact_url": False,
            "allow_private_cloud_relay": False,
            "cloud_api_key": "",
            "video_provider": env_video_provider,
            "video_api_base": env_video_base,
            "video_backup_base": "",
            "video_model": env_video_model,
            "video_dialect": "auto",
            "video_auth_mode": "auto",
            "video_key_pool_mode": "client_rotate",
            "video_exact_url": False,
            "video_api_key": "",
            "ffmpeg_path": "",
            "onboarding_done": False,
        }
        if self._settings_file.is_file():
            try:
                saved = json.loads(self._settings_file.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    loaded = self._sanitize_settings_dict(saved, defaults)
                    for ukey in ("cloud_api_base", "cloud_backup_base", "video_api_base", "video_backup_base"):
                        _register_url_query_secrets(str(loaded.get(ukey) or ""))
                    return loaded
            except (OSError, json.JSONDecodeError):
                pass
        return defaults

    def _load_or_init_custom_chars(self) -> list[dict[str, Any]]:
        if self._custom_chars_file.is_file():
            try:
                saved = json.loads(self._custom_chars_file.read_text(encoding="utf-8"))
                if isinstance(saved, list):
                    return saved
            except (OSError, json.JSONDecodeError):
                pass
        return []

    def _seed_default_sessions(self) -> list[dict[str, Any]]:
        now = int(time.time())
        return [
            {
                "id": "s_rainy",
                "title": "雨夜便利店 · 大奶蛙",
                "creationType": "scene",
                "charIds": ["naiwa"],
                "genMode": "single",
                "genCount": 1,
                "styleMode": "world",
                "worldId": "amber_noir_film",
                "customStyleText": "",
                "styleRefUrl": "",
                "ratio": "3:4",
                "scenePresetId": "rainy_store",
                "actionPresetId": "blank_stare",
                "outfitPresetId": "hot_drink",
                "scene": "深夜下着细雨的街角便利店屋檐下，暖琥珀色橱窗灯光倒映在湿漉漉的柏油路面上",
                "activeRunIndex": 0,
                "runs": [
                    {
                        "id": "r_rainy_1",
                        "kind": "single",
                        "createdAt": now - 3600,
                        "items": [
                            {
                                "id": "w_seed_101",
                                "charId": "naiwa",
                                "label": "大奶蛙",
                                "image": "assets/showcase/rainy_store_naiwa.png",
                                "starred": True,
                                "captionStyle": "none",
                                "captionText": "",
                                "captionedImage": "",
                            }
                        ],
                    },
                    {
                        "id": "r_rainy_2",
                        "kind": "multi",
                        "createdAt": now - 3300,
                        "items": [
                            {"id": "w_seed_102a", "charId": "naiwa", "label": "方案 #1", "image": "assets/showcase/rainy_store_naiwa.png", "starred": True, "captionStyle": "none", "captionText": "", "captionedImage": ""},
                            {"id": "w_seed_102b", "charId": "naiwa", "label": "方案 #2", "image": "assets/showcase/cyber_naiwa.png", "starred": False, "captionStyle": "none", "captionText": "", "captionedImage": ""},
                            {"id": "w_seed_102c", "charId": "naiwa", "label": "方案 #3", "image": "assets/showcase/oil_pond_naiwa.png", "starred": False, "captionStyle": "none", "captionText": "", "captionedImage": ""},
                            {"id": "w_seed_102d", "charId": "naiwa", "label": "方案 #4", "image": "assets/showcase/ramen_ukiyoe_naiwa.png", "starred": False, "captionStyle": "none", "captionText": "", "captionedImage": ""},
                        ],
                    },
                ],
            },
            {
                "id": "s_art_set",
                "title": "艺术流派巡礼 · 5 位角色",
                "creationType": "scene",
                "charIds": ["naiwa", "xiaonaiwa", "naidan", "naishu", "naimao"],
                "genMode": "batch",
                "genCount": 1,
                "styleMode": "world",
                "worldId": "impressionist_oil",
                "customStyleText": "",
                "styleRefUrl": "",
                "ratio": "3:4",
                "scenePresetId": "pond_fishing",
                "actionPresetId": "none",
                "outfitPresetId": "fishing_rod",
                "scene": "开满粉色睡莲的宁静池塘与古朴小木桥，斑驳阳光透过垂柳洒在水面上波光粼粼",
                "activeRunIndex": 0,
                "runs": [
                    {
                        "id": "r_art_1",
                        "kind": "batch",
                        "createdAt": now - 2400,
                        "items": [
                            {"id": "w_seed_201", "charId": "naiwa", "label": "大奶蛙", "image": "assets/showcase/oil_pond_naiwa.png", "starred": True, "captionStyle": "none", "captionText": "", "captionedImage": ""},
                            {"id": "w_seed_202", "charId": "xiaonaiwa", "label": "小奶蛙", "image": "assets/showcase/azure_xiaonaiwa.png", "starred": True, "captionStyle": "none", "captionText": "", "captionedImage": ""},
                            {"id": "w_seed_203", "charId": "naidan", "label": "奶蛋", "image": "assets/showcase/felt_naidan.png", "starred": True, "captionStyle": "none", "captionText": "", "captionedImage": ""},
                            {"id": "w_seed_204", "charId": "naishu", "label": "奶鼠", "image": "assets/showcase/shuimo_naishu.png", "starred": False, "captionStyle": "none", "captionText": "", "captionedImage": ""},
                            {"id": "w_seed_205", "charId": "naimao", "label": "奶猫", "image": "assets/showcase/ukiyoe_naimao.png", "starred": False, "captionStyle": "none", "captionText": "", "captionedImage": ""},
                        ],
                    }
                ],
            },
            {
                "id": "s_multi_4",
                "title": "晴空与手作 · 4 张方案对比",
                "creationType": "scene",
                "charIds": ["xiaonaiwa"],
                "genMode": "single",
                "genCount": 4,
                "styleMode": "world",
                "worldId": "azure_horizon",
                "customStyleText": "",
                "styleRefUrl": "",
                "ratio": "3:4",
                "scenePresetId": "azure_lake",
                "actionPresetId": "sleepy_doze",
                "outfitPresetId": "headphones",
                "scene": "清透高调的晴空白云倒映在平静的浅水湖面上，远处微风轻拂水面泛起细碎涟漪",
                "activeRunIndex": 0,
                "runs": [
                    {
                        "id": "r_multi_1",
                        "kind": "multi",
                        "createdAt": now - 1800,
                        "items": [
                            {"id": "w_seed_301", "charId": "xiaonaiwa", "label": "方案 #1", "image": "assets/showcase/azure_xiaonaiwa.png", "starred": True, "captionStyle": "none", "captionText": "", "captionedImage": ""},
                            {"id": "w_seed_302", "charId": "xiaonaiwa", "label": "方案 #2", "image": "assets/showcase/office_xiaonaiwa.png", "starred": False, "captionStyle": "none", "captionText": "", "captionedImage": ""},
                            {"id": "w_seed_303", "charId": "naidan", "label": "方案 #3", "image": "assets/showcase/felt_naidan.png", "starred": False, "captionStyle": "none", "captionText": "", "captionedImage": ""},
                            {"id": "w_seed_304", "charId": "naigou", "label": "方案 #4", "image": "assets/showcase/riso_naigou.png", "starred": False, "captionStyle": "none", "captionText": "", "captionedImage": ""},
                        ],
                    }
                ],
            },
            {
                "id": "s_picnic",
                "title": "柔雾晨光野餐 · 多人同框",
                "creationType": "scene",
                "charIds": ["naiwa", "naifen"],
                "genMode": "group",
                "genCount": 1,
                "styleMode": "world",
                "worldId": "pastel_mist",
                "customStyleText": "",
                "styleRefUrl": "",
                "ratio": "3:4",
                "scenePresetId": "pastel_picnic",
                "actionPresetId": "none",
                "outfitPresetId": "none",
                "scene": "清晨柔和薄雾与斜射金光笼罩的开阔草地，地面铺着温柔浅色的格子野餐布，两位角色开心碰杯喝草莓牛奶",
                "activeRunIndex": 0,
                "runs": [
                    {
                        "id": "r_picnic_1",
                        "kind": "single",
                        "createdAt": now - 1200,
                        "items": [
                            {"id": "w_seed_401", "charId": "naiwa", "charIds": ["naiwa", "naifen"], "label": "大奶蛙 + 奶粉", "image": "assets/showcase/picnic_group.png", "starred": True, "captionStyle": "none", "captionText": "", "captionedImage": ""}
                        ],
                    }
                ],
            },
            {
                "id": "s_sticker_naiwa",
                "title": "纯白表情包 · 大奶蛙",
                "creationType": "sticker",
                "charIds": ["naiwa"],
                "genMode": "single",
                "genCount": 1,
                "styleMode": "world",
                "worldId": "amber_noir_film",
                "customStyleText": "",
                "styleRefUrl": "",
                "ratio": "1:1",
                "scenePresetId": "free",
                "actionPresetId": "wave_hello",
                "outfitPresetId": "cool_sunglasses",
                "scene": "",
                "activeRunIndex": 0,
                "runs": [
                    {
                        "id": "r_sticker_1",
                        "kind": "single",
                        "createdAt": now - 600,
                        "items": [
                            {"id": "w_seed_501", "charId": "naiwa", "label": "大奶蛙", "image": "assets/characters/naiwa/front.png", "starred": False, "captionStyle": "none", "captionText": "", "captionedImage": ""}
                        ],
                    }
                ],
            },
        ]

    def _load_or_init_sessions(self) -> list[dict[str, Any]]:
        if self._sessions_file.is_file():
            try:
                saved = json.loads(self._sessions_file.read_text(encoding="utf-8"))
                if isinstance(saved, list) and len(saved) > 0:
                    migrated = False
                    for sess in saved:
                        if not isinstance(sess, dict):
                            continue
                        if _migrate_legacy_session(sess):
                            migrated = True
                        for run in sess.get("runs") or []:
                            if not isinstance(run, dict):
                                continue
                            for item in run.get("items") or []:
                                if _migrate_legacy_caption_item(item):
                                    migrated = True
                    if migrated:
                        try:
                            self._atomic_write_json(self._sessions_file, saved)
                        except OSError:
                            pass
                    return saved
            except OSError:
                # Never overwrite existing sessions.json on transient read/permission errors
                return self._seed_default_sessions()
            except json.JSONDecodeError:
                pass
        seeded = self._seed_default_sessions()
        self._atomic_write_json(self._sessions_file, seeded)
        return seeded

    def _collect_referenced_data_urls_locked(self) -> set[str]:
        refs: set[str] = set()
        for sess in self._sessions:
            if sess.get("styleRefUrl"):
                refs.add(str(sess["styleRefUrl"]).lstrip("/"))
            for run in sess.get("runs") or []:
                for item in run.get("items") or []:
                    for k in ITEM_MEDIA_URL_KEYS:
                        if item.get(k):
                            refs.add(str(item[k]).lstrip("/"))
        for ch in self._custom_chars:
            for k in ("sheet_path", "thumb_path", "sample_image"):
                if ch.get(k):
                    refs.add(str(ch[k]).lstrip("/"))
        return refs

    def _safe_unlink_data_urls_locked(self, urls: list[str]) -> None:
        if not urls:
            return
        active_refs = self._collect_referenced_data_urls_locked()
        for raw_url in set(urls):
            clean = str(raw_url or "").strip().lstrip("/")
            if not clean.startswith("data/") or clean in active_refs:
                continue
            target = self.resolve_media_url(clean)
            if target is not None and target.is_relative_to(self.data_dir):
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
                if (
                    target.parent == self.outputs_dir.resolve()
                    and target.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
                ):
                    try:
                        target.with_suffix(".json").unlink(missing_ok=True)
                    except OSError:
                        pass

    # ---- Settings ----
    def get_internal_settings(self) -> dict[str, Any]:
        with self._lock:
            eff = dict(self._settings)
            # Only fall back to env API key when cur_base matches normalized env_base scope
            env_base = os.environ.get("NAIWA_CLOUD_API_BASE", "").strip()
            expected_env_base = env_base or DEFAULT_CLOUD_API_BASE
            cur_base = str(eff.get("cloud_api_base") or "").strip()
            try:
                norm_exp_c = _validate_cloud_base_url(expected_env_base, allow_private_lan=True, allow_query=True)
                norm_cur_c = _validate_cloud_base_url(cur_base, allow_private_lan=True, allow_query=True)
            except ValueError:
                norm_exp_c, norm_cur_c = expected_env_base.rstrip("/"), cur_base.rstrip("/")
            if not eff.get("cloud_api_key") and norm_cur_c.lower() == norm_exp_c.lower():
                eff["cloud_api_key"] = os.environ.get("NAIWA_CLOUD_API_KEY", "").strip()
            if not eff.get("local_qil_path"):
                eff["local_qil_path"] = os.environ.get("NAIWA_QIL_PATH", "").strip()
            if not eff.get("local_sdcpp_path"):
                eff["local_sdcpp_path"] = os.environ.get("NAIWA_SDCPP_PATH", "").strip()
            if not eff.get("local_sdcpp_models_dir"):
                eff["local_sdcpp_models_dir"] = os.environ.get("NAIWA_SDCPP_MODELS_DIR", "").strip()
            env_video_base = os.environ.get("NAIWA_VIDEO_API_BASE", "").strip()
            env_video_provider = os.environ.get("NAIWA_VIDEO_PROVIDER", "").strip() or DEFAULT_VIDEO_PROVIDER
            expected_env_video_base = env_video_base or str(
                self.presets.get_video_provider(env_video_provider, strict=False).get("default_api_base")
                or DEFAULT_VIDEO_API_BASE
            )
            cur_video_base = str(eff.get("video_api_base") or "").strip()
            try:
                norm_exp_v = _validate_cloud_base_url(expected_env_video_base, allow_private_lan=True, allow_query=True)
                norm_cur_v = _validate_cloud_base_url(cur_video_base, allow_private_lan=True, allow_query=True)
            except ValueError:
                norm_exp_v, norm_cur_v = expected_env_video_base.rstrip("/"), cur_video_base.rstrip("/")
            if not eff.get("video_api_key") and norm_cur_v.lower() == norm_exp_v.lower():
                eff["video_api_key"] = os.environ.get("NAIWA_VIDEO_API_KEY", "").strip()
            if not eff.get("ffmpeg_path"):
                eff["ffmpeg_path"] = os.environ.get("NAIWA_FFMPEG_PATH", "").strip()
            return eff

    def get_public_settings(self) -> dict[str, Any]:
        with self._lock:
            pub = self.get_internal_settings()
            raw_key = str(pub.pop("cloud_api_key", "") or "")
            pub["cloud_api_key_masked"] = mask_secret(raw_key)
            pub["cloud_api_key_set"] = bool(raw_key.strip())
            pub["cloud_api_key_from_env"] = bool(raw_key.strip() and not str(self._settings.get("cloud_api_key") or "").strip())
            raw_vkey = str(pub.pop("video_api_key", "") or "")
            pub["video_api_key_masked"] = mask_secret(raw_vkey)
            pub["video_api_key_set"] = bool(raw_vkey.strip())
            pub["video_api_key_from_env"] = bool(raw_vkey.strip() and not str(self._settings.get("video_api_key") or "").strip())
            # Also expose raw persisted paths separately from env fallback
            pub["saved_local_qil_path"] = str(self._settings.get("local_qil_path") or "")
            pub["saved_local_sdcpp_path"] = str(self._settings.get("local_sdcpp_path") or "")
            pub["saved_local_sdcpp_models_dir"] = str(self._settings.get("local_sdcpp_models_dir") or "")
            pub["saved_ffmpeg_path"] = str(self._settings.get("ffmpeg_path") or "")
            for ukey in ("cloud_api_base", "cloud_backup_base", "video_api_base", "video_backup_base"):
                pub[ukey] = _mask_url_secret_query(str(pub.get(ukey) or ""))
            return pub

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        valid_channels = {c["id"] for c in self.presets.channels}
        valid_qualities = {q["id"] for q in self.presets.quality_presets}
        valid_video_providers = {
            str(p.get("id") or "") for p in (self.presets.video_models.get("providers") or []) if p.get("id")
        } or {DEFAULT_VIDEO_PROVIDER}
        allowed = {
            "layout", "color_scheme", "submit_key", "queue_mode", "keep_versions",
            "prevent_sleep", "auto_yield_light", "channel", "quality",
            "local_backend_mode", "local_qil_path", "local_sdcpp_path", "local_sdcpp_models_dir",
            "local_sdcpp_vram_gb", "local_endpoint",
            "cloud_api_base", "cloud_backup_base", "cloud_model",
            "cloud_protocol", "cloud_auth_mode", "cloud_key_pool_mode", "cloud_exact_url",
            "allow_private_cloud_relay", "cloud_api_key", "clear_cloud_api_key",
            "video_provider", "video_api_base", "video_backup_base", "video_model",
            "video_dialect", "video_auth_mode", "video_key_pool_mode", "video_exact_url",
            "video_api_key", "clear_video_api_key",
            "ffmpeg_path", "onboarding_done", "update_check_enabled",
        }
        with self._lock:
            # Validate EVERYTHING on an isolated copy before committing to memory or disk
            cand = dict(self._settings)
            new_key = patch.get("cloud_api_key")
            has_fresh_key = isinstance(new_key, str) and bool(new_key.strip()) and not new_key.strip().startswith("****")
            new_vkey = patch.get("video_api_key")
            has_fresh_vkey = isinstance(new_vkey, str) and bool(new_vkey.strip()) and not new_vkey.strip().startswith("****")

            if "allow_private_cloud_relay" in patch:
                if not isinstance(patch["allow_private_cloud_relay"], bool):
                    raise ValueError("设置项 allow_private_cloud_relay 必须是布尔开关")
                cand["allow_private_cloud_relay"] = patch["allow_private_cloud_relay"]
            eff_allow_lan = bool(cand.get("allow_private_cloud_relay"))
            forced_cloud_exact = False
            forced_video_exact = False

            if "cloud_api_base" in patch:
                if not isinstance(patch["cloud_api_base"], str):
                    raise ValueError("云端接口地址必须是字符串")
                raw_cb = patch["cloud_api_base"]
                if raw_cb.strip().endswith("#") and raw_cb.strip() != "#":
                    forced_cloud_exact = True
                    cand["cloud_exact_url"] = True
                validated_base = _validate_cloud_base_url(
                    raw_cb,
                    allow_private_lan=eff_allow_lan,
                    allow_query=True,
                )
                prev_cb = str(cand.get("cloud_api_base", ""))
                if validated_base != prev_cb and not _same_cloud_credential_scope(prev_cb, validated_base):
                    if not has_fresh_key:
                        cand["cloud_api_key"] = ""
                    if "cloud_backup_base" not in patch:
                        cand["cloud_backup_base"] = ""
                cand["cloud_api_base"] = validated_base

            if "cloud_backup_base" in patch:
                if not isinstance(patch["cloud_backup_base"], str):
                    raise ValueError("云端备用接口地址必须是字符串")
                cand["cloud_backup_base"] = _validate_cloud_base_url(
                    patch["cloud_backup_base"],
                    allow_private_lan=eff_allow_lan,
                    allow_query=True,
                )

            if patch.get("clear_cloud_api_key") is True:
                if has_fresh_key:
                    raise ValueError("不能同时清空并设置新的云端 API Key")
                cand["cloud_api_key"] = ""

            if "video_api_base" in patch:
                if not isinstance(patch["video_api_base"], str):
                    raise ValueError("视频接口地址必须是字符串")
                raw_vb = patch["video_api_base"]
                if raw_vb.strip().endswith("#") and raw_vb.strip() != "#":
                    forced_video_exact = True
                    cand["video_exact_url"] = True
                validated_vbase = _validate_cloud_base_url(
                    raw_vb,
                    allow_private_lan=eff_allow_lan,
                    allow_query=True,
                )
                prev_vb = str(cand.get("video_api_base", ""))
                if validated_vbase != prev_vb and not _same_cloud_credential_scope(prev_vb, validated_vbase):
                    if not has_fresh_vkey:
                        cand["video_api_key"] = ""
                    if "video_backup_base" not in patch:
                        cand["video_backup_base"] = ""
                cand["video_api_base"] = validated_vbase

            if "video_backup_base" in patch:
                if not isinstance(patch["video_backup_base"], str):
                    raise ValueError("视频备用接口地址必须是字符串")
                cand["video_backup_base"] = _validate_cloud_base_url(
                    patch["video_backup_base"],
                    allow_private_lan=eff_allow_lan,
                    allow_query=True,
                )

            # Turning OFF allow_private_cloud_relay must immediately validate all saved URLs
            if "allow_private_cloud_relay" in patch and not eff_allow_lan:
                for ukey, ulabel in (
                    ("cloud_api_base", "云端生图主地址"),
                    ("cloud_backup_base", "云端生图备用地址"),
                    ("video_api_base", "云端视频主地址"),
                    ("video_backup_base", "云端视频备用地址"),
                ):
                    existing_u = str(cand.get(ukey) or "").strip()
                    if existing_u:
                        try:
                            _validate_cloud_base_url(existing_u, allow_private_lan=False, allow_query=True)
                        except ValueError as exc:
                            raise ValueError(
                                f"当前「{ulabel}」仍指向局域网地址，请先修改或清空该地址后再关闭「允许连接局域网中转」开关。"
                            ) from exc

            if patch.get("clear_video_api_key") is True:
                if has_fresh_vkey:
                    raise ValueError("不能同时清空并设置新的视频 API Key")
                cand["video_api_key"] = ""

            if "ffmpeg_path" in patch:
                if not isinstance(patch["ffmpeg_path"], str):
                    raise ValueError("FFmpeg 程序路径必须是字符串")
                from app.setup_manager import describe_ffmpeg_path_error
                from app.video_transcoder import normalize_ffmpeg_path_input

                fpath = normalize_ffmpeg_path_input(patch["ffmpeg_path"])
                if fpath:
                    err_msg = describe_ffmpeg_path_error(fpath)
                    if err_msg:
                        raise ValueError(err_msg)
                cand["ffmpeg_path"] = fpath

            if "local_qil_path" in patch:
                if not isinstance(patch["local_qil_path"], str):
                    raise ValueError("本地千问程序路径必须是字符串")
                from app.setup_manager import describe_qil_path_error, normalize_qil_path_input

                qpath = normalize_qil_path_input(patch["local_qil_path"])
                if qpath:
                    err_msg = describe_qil_path_error(qpath)
                    if err_msg:
                        raise ValueError(err_msg)
                cand["local_qil_path"] = qpath

            if "local_sdcpp_path" in patch:
                if not isinstance(patch["local_sdcpp_path"], str):
                    raise ValueError("低显存兼容引擎路径必须是字符串")
                from app.setup_manager import describe_sdcpp_path_error, normalize_sdcpp_path_input

                spath = normalize_sdcpp_path_input(patch["local_sdcpp_path"])
                if spath:
                    err_msg = describe_sdcpp_path_error(spath)
                    if err_msg:
                        raise ValueError(err_msg)
                cand["local_sdcpp_path"] = spath

            if "local_sdcpp_models_dir" in patch:
                if not isinstance(patch["local_sdcpp_models_dir"], str):
                    raise ValueError("低显存模型目录必须是字符串")
                from app.setup_manager import describe_models_dir_error, normalize_qil_path_input

                mdir = normalize_qil_path_input(patch["local_sdcpp_models_dir"])
                if mdir:
                    err_msg = describe_models_dir_error(mdir)
                    if err_msg:
                        raise ValueError(err_msg)
                cand["local_sdcpp_models_dir"] = mdir

            if "local_endpoint" in patch:
                if not isinstance(patch["local_endpoint"], str):
                    raise ValueError("本地服务地址必须是字符串")
                cand["local_endpoint"] = _validate_local_endpoint(patch["local_endpoint"])

            for k, v in patch.items():
                if k not in allowed or k in (
                    "cloud_api_base",
                    "cloud_backup_base",
                    "video_api_base",
                    "video_backup_base",
                    "ffmpeg_path",
                    "local_qil_path",
                    "local_sdcpp_path",
                    "local_sdcpp_models_dir",
                    "local_endpoint",
                    "clear_cloud_api_key",
                    "clear_video_api_key",
                    "allow_private_cloud_relay",
                ):
                    continue
                if k == "cloud_api_key":
                    if not isinstance(v, str):
                        raise ValueError("API Key 必须是字符串")
                    from app.cloud_import import sanitize_api_key

                    if v.strip().startswith("****"):
                        continue
                    # Empty string preserves existing key unless clear_cloud_api_key=True was explicitly sent
                    if not v.strip():
                        continue
                    cleaned_k = sanitize_api_key(v)["key"]
                    if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in cleaned_k):
                        raise ValueError("API Key 包含非法或非英文字符，请检查是否误粘了中文提示")
                    cand["cloud_api_key"] = cleaned_k
                elif k == "video_api_key":
                    if not isinstance(v, str):
                        raise ValueError("视频 API Key 必须是字符串")
                    from app.cloud_import import sanitize_api_key

                    if v.strip().startswith("****"):
                        continue
                    if not v.strip():
                        continue
                    cleaned_vk = sanitize_api_key(v)["key"]
                    if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in cleaned_vk):
                        raise ValueError("视频 API Key 包含非法或非英文字符，请检查是否误粘了中文提示")
                    cand["video_api_key"] = cleaned_vk
                elif k == "cloud_protocol":
                    if not isinstance(v, str) or v.strip() not in VALID_CLOUD_PROTOCOLS:
                        raise ValueError("无效的云端生图接口协议")
                    cand["cloud_protocol"] = v.strip()
                elif k == "cloud_auth_mode":
                    if not isinstance(v, str) or v.strip() not in VALID_AUTH_MODES:
                        raise ValueError("无效的云端鉴权方式")
                    cand["cloud_auth_mode"] = v.strip()
                elif k == "cloud_key_pool_mode":
                    if not isinstance(v, str) or v.strip() not in VALID_KEY_POOL_MODES:
                        raise ValueError("无效的多密钥处理模式")
                    cand["cloud_key_pool_mode"] = v.strip()
                elif k == "video_dialect":
                    if not isinstance(v, str) or v.strip() not in VALID_VIDEO_DIALECTS:
                        raise ValueError("无效的视频接口方言")
                    cand["video_dialect"] = v.strip()
                elif k == "video_auth_mode":
                    if not isinstance(v, str) or v.strip() not in VALID_AUTH_MODES:
                        raise ValueError("无效的视频鉴权方式")
                    cand["video_auth_mode"] = v.strip()
                elif k == "video_key_pool_mode":
                    if not isinstance(v, str) or v.strip() not in VALID_KEY_POOL_MODES:
                        raise ValueError("无效的视频多密钥处理模式")
                    cand["video_key_pool_mode"] = v.strip()
                elif k == "video_provider":
                    if not isinstance(v, str) or v.strip() not in valid_video_providers:
                        raise ValueError("无效的视频接口平台")
                    cand["video_provider"] = v.strip()
                elif k == "video_model":
                    if not isinstance(v, str) or not v.strip() or len(v.strip()) > 120:
                        raise ValueError("视频模型名称不能为空且不超过 120 字")
                    cand["video_model"] = v.strip()
                elif k == "layout":
                    if not isinstance(v, str) or v not in VALID_LAYOUTS:
                        raise ValueError("无效的界面布局选项")
                    cand[k] = v
                elif k == "color_scheme":
                    if not isinstance(v, str) or v not in VALID_COLOR_SCHEMES:
                        raise ValueError("无效的外观主题选项")
                    cand[k] = v
                elif k == "submit_key":
                    if not isinstance(v, str) or v not in VALID_SUBMIT_KEYS:
                        raise ValueError("无效的发送快捷键选项")
                    cand[k] = v
                elif k == "queue_mode":
                    if not isinstance(v, str) or v not in VALID_QUEUE_MODES:
                        raise ValueError("无效的连续生成行为选项")
                    cand[k] = v
                elif k == "channel":
                    if not isinstance(v, str) or v not in valid_channels:
                        raise ValueError("无效的生图引擎通道")
                    cand[k] = v
                elif k == "quality":
                    if not isinstance(v, str) or v not in valid_qualities:
                        raise ValueError("无效的生成质量档位")
                    cand[k] = v
                elif k == "local_backend_mode":
                    if not isinstance(v, str) or v not in VALID_LOCAL_BACKEND_MODES:
                        raise ValueError("无效的本地运行引擎选项")
                    cand[k] = v
                elif k == "local_sdcpp_vram_gb":
                    sval = str(v).strip()
                    if sval not in VALID_SDCPP_VRAM_OPTIONS:
                        raise ValueError("无效的显存上限选项")
                    cand[k] = sval
                elif k == "cloud_model":
                    if not isinstance(v, str) or not v.strip() or len(v.strip()) > 120:
                        raise ValueError("模型名称不能为空且不超过 120 字")
                    cand[k] = v.strip()
                elif k in BOOL_SETTING_KEYS:
                    if not isinstance(v, bool):
                        raise ValueError(f"设置项 {k} 必须是布尔开关")
                    if k == "cloud_exact_url" and forced_cloud_exact:
                        cand[k] = True
                    elif k == "video_exact_url" and forced_video_exact:
                        cand[k] = True
                    else:
                        cand[k] = v

            self._atomic_write_json(self._settings_file, cand)
            self._settings = cand
            if cand.get("cloud_api_key"):
                register_secret(str(cand["cloud_api_key"]))
            if cand.get("video_api_key"):
                register_secret(str(cand["video_api_key"]))
            for ukey in ("cloud_api_base", "cloud_backup_base", "video_api_base", "video_backup_base"):
                _register_url_query_secrets(str(cand.get(ukey) or ""))
            return self.get_public_settings()

    # ---- Persisted Cloud Video Jobs (crash/restart resume) ----
    def _load_cloud_video_jobs(self) -> list[dict[str, Any]]:
        if self._cloud_video_jobs_file.is_file():
            try:
                saved = json.loads(self._cloud_video_jobs_file.read_text(encoding="utf-8"))
                if isinstance(saved, list):
                    return [x for x in saved if isinstance(x, dict)]
            except (OSError, json.JSONDecodeError):
                pass
        return []

    def list_cloud_video_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._cloud_video_jobs)

    def save_cloud_video_job(self, record: dict[str, Any]) -> None:
        if not isinstance(record, dict) or not record.get("job_id"):
            return
        with self._lock:
            jid = str(record["job_id"])
            next_list = [r for r in self._cloud_video_jobs if str(r.get("job_id")) != jid]
            next_list.append(copy.deepcopy(record))
            self._atomic_write_json(self._cloud_video_jobs_file, next_list)
            self._cloud_video_jobs = next_list

    def update_cloud_video_job(self, job_id: str, patch: dict[str, Any]) -> None:
        with self._lock:
            jid = str(job_id)
            next_list = copy.deepcopy(self._cloud_video_jobs)
            found = False
            for r in next_list:
                if str(r.get("job_id")) == jid:
                    r.update(copy.deepcopy(patch))
                    found = True
                    break
            if not found:
                return
            self._atomic_write_json(self._cloud_video_jobs_file, next_list)
            self._cloud_video_jobs = next_list

    def remove_cloud_video_job(self, job_id: str) -> None:
        with self._lock:
            jid = str(job_id)
            next_list = [r for r in self._cloud_video_jobs if str(r.get("job_id")) != jid]
            if len(next_list) == len(self._cloud_video_jobs):
                return
            self._atomic_write_json(self._cloud_video_jobs_file, next_list)
            self._cloud_video_jobs = next_list

    # ---- Custom Characters ----
    def list_custom_characters(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(c) for c in self._custom_chars]

    def save_custom_character(
        self,
        name: str,
        trait: str,
        base_char_id: str,
        preview_sheet_path: Path,
    ) -> dict[str, Any]:
        # Validate base_char_id BEFORE creating files so invalid ID leaves zero orphan directories
        base_char = self.presets.get_variant(base_char_id, strict=True)
        cid = f"custom_{uuid.uuid4().hex[:10]}"
        cdir = self.custom_chars_dir / cid
        cdir.mkdir(parents=True, exist_ok=True)
        try:
            sheet_dst = cdir / "sheet.png"
            thumb_dst = cdir / "front.png"
            with Image.open(preview_sheet_path) as im:
                _composite_to_white_rgb(im).save(sheet_dst, "PNG")
            crop_square_front_thumb(sheet_dst, thumb_dst)

            anatomy = base_char.get("anatomy", "biped")
            generic_hints = {
                "armless": "严格保持无手臂光滑圆润体态",
                "quadruped": "保持四足圆润体态",
                "biped": "保持自然可爱的双足圆润比例",
            }
            record = {
                "id": cid,
                "name": name,
                "en_name": cid,
                "anatomy": anatomy,
                "sheet_path": f"data/custom_chars/{cid}/sheet.png",
                "thumb_path": f"data/custom_chars/{cid}/front.png",
                "sample_image": f"data/custom_chars/{cid}/front.png",
                "identity_anchor": f"名为{name}的自创奶家族角色，融合{trait}特征",
                "anatomy_hint": generic_hints.get(anatomy, "保持自然可爱的圆润比例"),
                "default_style": base_char.get("default_style", "amber_noir_film"),
                "is_custom": True,
            }
            with self._lock:
                next_list = [*self._custom_chars, record]
                self._atomic_write_json(self._custom_chars_file, next_list)
                self._custom_chars = next_list
        except Exception:
            shutil.rmtree(cdir, ignore_errors=True)
            raise
        # Clean up consumed preview file in tmp_dir
        try:
            if preview_sheet_path.resolve().is_relative_to(self.tmp_dir):
                preview_sheet_path.unlink(missing_ok=True)
        except OSError:
            pass
        return record

    def delete_custom_character(self, char_id: str) -> bool:
        with self._lock:
            idx = next((i for i, c in enumerate(self._custom_chars) if c["id"] == char_id), -1)
            if idx < 0:
                return False
            next_list = [c for c in self._custom_chars if c["id"] != char_id]
            self._atomic_write_json(self._custom_chars_file, next_list)
            self._custom_chars = next_list
            cdir = (self.custom_chars_dir / char_id).resolve()
            if cdir.is_relative_to(self.custom_chars_dir) and cdir.is_dir():
                import shutil

                shutil.rmtree(cdir, ignore_errors=True)
            return True

    # ---- Uploads ----
    def save_uploaded_style_ref(self, filename: str, raw_bytes: bytes) -> dict[str, Any]:
        if not raw_bytes or len(raw_bytes) > MAX_UPLOAD_BYTES:
            raise ValueError("图片大小需在 1 B 到 15 MB 之间。")
        ext = Path(filename or "ref.png").suffix.lower()
        if ext not in ALLOWED_UPLOAD_EXTS:
            raise ValueError("仅支持 PNG、JPG、JPEG、WebP 图片格式。")
        try:
            with Image.open(io.BytesIO(raw_bytes), formats=("PNG", "JPEG", "WEBP")) as probe:
                if probe.format not in {"PNG", "JPEG", "WEBP"}:
                    raise ValueError("仅支持 PNG、JPG、WebP 图片格式。")
                if max(probe.size) > MAX_IMAGE_AXIS or probe.width * probe.height > MAX_IMAGE_PIXELS:
                    raise ValueError("图片像素尺寸过大（上限 2500 万像素 / 单边 10000 像素）。")
                probe.verify()
            with Image.open(io.BytesIO(raw_bytes), formats=("PNG", "JPEG", "WEBP")) as img:
                clean = _composite_to_white_rgb(img)
                if max(clean.size) > 2048:
                    clean.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
                uid = f"ref_{uuid.uuid4().hex[:12]}.png"
                dst = self.uploads_dir / uid
                clean.save(dst, "PNG")
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"无法读取上传图片文件：{exc}") from exc

        return {
            "url": f"data/uploads/{uid}",
            "name": Path(filename).name[:60],
        }

    def resolve_media_url(self, url_path: str) -> Path | None:
        """Strictly resolve ONLY safe media images under `assets/` or allowed `data/<media_subdir>/`."""
        clean = urllib.parse.unquote(url_path or "").strip().lstrip("/").replace("\\", "/")
        parts = clean.split("/")
        if not clean or ".." in parts or "\x00" in clean:
            return None
        try:
            if clean.startswith("assets/"):
                p = (self.repo_root / clean).resolve()
                if (
                    p.is_relative_to((self.repo_root / "assets").resolve())
                    and p.suffix.lower() in ALLOWED_MEDIA_EXTS
                    and p.is_file()
                ):
                    return p
            elif clean.startswith("data/") and len(parts) >= 3 and parts[1] in ALLOWED_DATA_MEDIA_SUBDIRS:
                rel = clean[len("data/"):]
                p = (self.data_dir / rel).resolve()
                if (
                    p.is_relative_to(self.data_dir)
                    and p.suffix.lower() in ALLOWED_MEDIA_EXTS
                    and p.is_file()
                ):
                    return p
        except (ValueError, OSError):
            return None
        return None

    # ---- Sessions & Works ----
    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            return json.loads(json.dumps(self._sessions))

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            for s in self._sessions:
                if s["id"] == session_id:
                    return copy.deepcopy(s)
            return None

    def get_run_index(self, session_id: str | None, run_id: str | None) -> int | None:
        if not session_id or not run_id:
            return None
        with self._lock:
            sess = self.get_session(session_id)
            if not sess:
                return None
            for i, r in enumerate(sess.get("runs") or []):
                if r.get("id") == run_id:
                    return i
            return None

    def create_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_cids = payload.get("charIds")
        if raw_cids is None:
            char_ids = [self.presets.defaults["char_id"]]
        elif isinstance(raw_cids, list) and all(isinstance(x, str) and x.strip() for x in raw_cids) and raw_cids:
            if len(raw_cids) > 8:
                raise ValueError("单次最多选择 8 位角色")
            char_ids = [x.strip() for x in raw_cids]
        else:
            raise ValueError("charIds 必须是非空字符串列表")

        raw_creation_type = payload.get("creationType")
        if raw_creation_type is None:
            creation_type = "scene"
        elif isinstance(raw_creation_type, str) and raw_creation_type.strip() in VALID_CREATION_TYPES:
            creation_type = raw_creation_type.strip()
        else:
            raise ValueError("creationType 必须是 'scene' 或 'sticker'")

        raw_outfit_id = payload.get("outfitPresetId")
        if raw_outfit_id is None:
            outfit_preset_id = "none"
        elif isinstance(raw_outfit_id, str):
            outfit_preset_id = raw_outfit_id.strip()[:40] or "none"
            self.presets.get_outfit(outfit_preset_id, strict=True)
        else:
            raise ValueError("outfitPresetId 必须是字符串")

        raw_action_id = payload.get("actionPresetId")
        if raw_action_id is None:
            action_preset_id = "none"
        elif isinstance(raw_action_id, str):
            action_preset_id = raw_action_id.strip()[:40] or "none"
            self.presets.get_action(action_preset_id, strict=True)
        else:
            raise ValueError("actionPresetId 必须是字符串")

        raw_cnt = payload.get("genCount", 1)
        if raw_cnt is None:
            gen_count = 1
        elif isinstance(raw_cnt, bool) or not isinstance(raw_cnt, int) or raw_cnt not in self.presets.generation_counts:
            raise ValueError("genCount 必须为 1、2 或 4")
        else:
            gen_count = raw_cnt

        gen_mode = str(payload.get("genMode") or "single")
        if gen_mode not in ("single", "batch", "group"):
            gen_mode = "single"
        style_mode = str(payload.get("styleMode") or "world")
        if style_mode not in ("world", "custom", "ref"):
            style_mode = "world"
        ratio = str(payload.get("ratio") or ("1:1" if creation_type == "sticker" else self.presets.defaults["ratio"]))
        self.presets.get_ratio(ratio, strict=True)
        world_id = str(payload.get("worldId") or self.presets.defaults["style_id"])
        self.presets.get_style(world_id, strict=True)

        with self._lock:
            ch = self.presets.get_variant(char_ids[0], self._custom_chars, strict=False)
            sid = f"s_{uuid.uuid4().hex[:10]}"
            style_ref_url = str(payload.get("styleRefUrl") or "")
            if style_ref_url and not self.resolve_media_url(style_ref_url):
                style_ref_url = ""
            sess = {
                "id": sid,
                "title": str(payload.get("title") or f"新创作 · {ch['name']}")[:40],
                "creationType": creation_type,
                "charIds": list(char_ids),
                "genMode": gen_mode,
                "genCount": gen_count,
                "styleMode": style_mode,
                "worldId": world_id,
                "customStyleText": str(payload.get("customStyleText") or "")[:300],
                "styleRefUrl": style_ref_url,
                "ratio": ratio,
                "scenePresetId": "free" if creation_type == "sticker" else str(payload.get("scenePresetId") or "free")[:40],
                "actionPresetId": action_preset_id,
                "outfitPresetId": outfit_preset_id,
                "scene": str(payload.get("scene") or "")[:1000],
                "activeRunIndex": 0,
                "runs": [],
            }
            next_sessions = [sess, *self._sessions]
            self._atomic_write_json(self._sessions_file, next_sessions)
            self._sessions = next_sessions
            return json.loads(json.dumps(sess))

    def begin_run_in_session(
        self,
        session_id: str | None,
        run_meta: dict[str, Any],
        keep_versions: bool = True,
        target_replace_run_id: str | None = None,
    ) -> tuple[str, str, int, str | None]:
        """Append a fresh run cleanly. When `keep_versions=False`, defer replacing the old run until image #1 lands."""
        with self._lock:
            existing_sess = self.get_session(session_id) if session_id else (self._sessions[0] if self._sessions else None)
            if existing_sess is None:
                created = self.create_session(run_meta)
                target_sid = created["id"]
            else:
                target_sid = existing_sess["id"]

            cand_sessions = copy.deepcopy(self._sessions)
            sess = next((s for s in cand_sessions if s["id"] == target_sid), None)
            assert sess is not None

            meta = dict(run_meta)
            if meta.get("styleRefUrl") and not self.resolve_media_url(str(meta["styleRefUrl"])):
                meta["styleRefUrl"] = ""

            run_param_keys = (
                "creationType", "charIds", "genMode", "genCount", "styleMode", "worldId",
                "customStyleText", "styleRefUrl", "ratio", "scenePresetId",
                "actionPresetId", "outfitPresetId", "scene",
            )
            for k in run_param_keys:
                if k in meta:
                    # Preserve multi-character session roster when generating video for a single work (VID-L4)
                    if k == "charIds" and meta.get("kind") == "video" and len(sess.get("charIds") or []) > 1:
                        continue
                    sess[k] = meta[k]

            if str(sess.get("title") or "").startswith("新创作"):
                ch = self.presets.get_variant((meta.get("charIds") or ["naiwa"])[0], self._custom_chars)
                scene_str = str(meta.get("scene") or "").strip()
                if scene_str:
                    sess["title"] = f"{scene_str[:12]} · {ch['name']}"
                elif meta.get("creationType") == "sticker":
                    act_id = str(meta.get("actionPresetId") or "none")
                    out_id = str(meta.get("outfitPresetId") or "none")
                    parts = []
                    if act_id != "none":
                        parts.append(str(self.presets.get_action(act_id).get("label") or ""))
                    if out_id != "none":
                        parts.append(str(self.presets.get_outfit(out_id).get("label") or ""))
                    prefix = "·".join(p for p in parts if p) or "纯白表情包"
                    sess["title"] = f"{prefix[:14]} · {ch['name']}"

            replace_run_id: str | None = None
            runs = sess["runs"]
            if not keep_versions and runs:
                start_idx: int | None = None
                if target_replace_run_id:
                    start_idx = next((i for i, r in enumerate(runs) if r["id"] == target_replace_run_id), None)
                if start_idx is None:
                    start_idx = max(0, min(int(sess.get("activeRunIndex", 0)), len(runs) - 1))
                if runs[start_idx].get("items"):
                    replace_run_id = runs[start_idx]["id"]
                else:
                    for i in range(start_idx - 1, -1, -1):
                        if runs[i].get("items"):
                            replace_run_id = runs[i]["id"]
                            break
                    if replace_run_id is None:
                        for i in range(len(runs) - 1, -1, -1):
                            if runs[i].get("items"):
                                replace_run_id = runs[i]["id"]
                                break

            run_id = f"r_{uuid.uuid4().hex[:10]}"
            new_run: dict[str, Any] = {
                "id": run_id,
                "kind": meta.get("kind", "single"),
                "createdAt": int(time.time()),
                "items": [],
            }
            if meta.get("kind") != "video":
                new_run["params"] = {k: copy.deepcopy(meta[k]) for k in run_param_keys if k in meta}
            sess["runs"].append(new_run)
            sess["activeRunIndex"] = len(sess["runs"]) - 1
            self._atomic_write_json(self._sessions_file, cand_sessions)
            self._sessions = cand_sessions
            return sess["id"], run_id, sess["activeRunIndex"], replace_run_id

    def append_item_to_run(
        self,
        session_id: str,
        run_id: str,
        item: dict[str, Any],
        replace_run_id: str | None = None,
    ) -> bool:
        """Append generated item to run; atomically retire `replace_run_id` when the first item lands."""
        with self._lock:
            cand_sessions = copy.deepcopy(self._sessions)
            sess = next((s for s in cand_sessions if s["id"] == session_id), None)
            if not sess:
                return False
            run = next((r for r in sess["runs"] if r["id"] == run_id), None)
            if not run:
                return False
            was_empty = len(run["items"]) == 0
            run["items"].append(item)

            stale_urls: list[str] = []
            if was_empty and replace_run_id and replace_run_id != run_id:
                old_idx = next((i for i, r in enumerate(sess["runs"]) if r["id"] == replace_run_id), -1)
                if old_idx >= 0 and len(sess["runs"]) > 1:
                    old_run = sess["runs"].pop(old_idx)
                    for old_it in old_run.get("items") or []:
                        for k in ITEM_MEDIA_URL_KEYS:
                            if old_it.get(k):
                                stale_urls.append(str(old_it[k]))
                    new_idx = next((i for i, r in enumerate(sess["runs"]) if r["id"] == run_id), len(sess["runs"]) - 1)
                    sess["activeRunIndex"] = new_idx

            self._atomic_write_json(self._sessions_file, cand_sessions)
            self._sessions = cand_sessions
            self._safe_unlink_data_urls_locked(stale_urls)
            return True

    def discard_empty_run(self, session_id: str | None, run_id: str | None) -> bool:
        """Remove a run that failed or was cancelled before producing any image (never leaves an undeletable 0-item session)."""
        if not session_id or not run_id:
            return False
        with self._lock:
            cand_sessions = copy.deepcopy(self._sessions)
            si = next((i for i, s in enumerate(cand_sessions) if s["id"] == session_id), -1)
            if si < 0:
                return False
            sess = cand_sessions[si]
            idx = next((i for i, r in enumerate(sess["runs"]) if r["id"] == run_id and not r.get("items")), -1)
            if idx < 0:
                return False
            if len(sess["runs"]) > 1:
                sess["runs"].pop(idx)
                active = int(sess.get("activeRunIndex", 0))
                if idx < active:
                    active -= 1
                sess["activeRunIndex"] = max(0, min(active, len(sess["runs"]) - 1))
            else:
                # Fresh/empty session whose first run failed or was cancelled cleanly returns to empty canvas
                sess["runs"].pop(idx)
                sess["activeRunIndex"] = 0
            self._atomic_write_json(self._sessions_file, cand_sessions)
            self._sessions = cand_sessions
            return True

    def replace_work_image(
        self,
        work_id: str,
        new_image_url: str,
        extra_fields: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            cand_sessions = copy.deepcopy(self._sessions)
            for sess in cand_sessions:
                for run in sess["runs"]:
                    for item in run["items"]:
                        if item["id"] == work_id:
                            stale_urls = [str(item.get("image") or ""), str(item.get("captionedImage") or "")]
                            item["image"] = new_image_url
                            item["captionedImage"] = ""
                            if extra_fields:
                                for k in ("seed", "elapsedSec", "channel", "strategy", "charIds"):
                                    if k in extra_fields and extra_fields[k] is not None:
                                        item[k] = extra_fields[k]
                                if "autoScene" in extra_fields:
                                    # A reroll recompiles the scene, so drop a stale auto label when it no longer applies
                                    if isinstance(extra_fields["autoScene"], dict):
                                        item["autoScene"] = copy.deepcopy(extra_fields["autoScene"])
                                    else:
                                        item.pop("autoScene", None)
                            new_cap_path: Path | None = None
                            _migrate_legacy_caption_item(item)
                            raw_cfg = item.get("captionConfig")
                            prev_style = str(item.get("captionStyle", "none"))
                            prev_text = str(item.get("captionText", ""))
                            if isinstance(raw_cfg, dict):
                                eff_text = str(raw_cfg.get("text") or "") if "text" in raw_cfg else prev_text
                                prev_norm = normalize_caption_config(prev_style, eff_text, raw_cfg)
                            else:
                                prev_norm = normalize_caption_config(prev_style, prev_text, None)
                            if is_caption_active(prev_norm):
                                new_cap_path = self._render_caption_locked(item)
                            try:
                                self._atomic_write_json(self._sessions_file, cand_sessions)
                            except Exception:
                                if new_cap_path is not None:
                                    new_cap_path.unlink(missing_ok=True)
                                raise
                            self._sessions = cand_sessions
                            self._safe_unlink_data_urls_locked(stale_urls)
                            return copy.deepcopy(item)
            return None

    def find_work(self, work_id: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
        with self._lock:
            for sess in self._sessions:
                for run in sess["runs"]:
                    for item in run["items"]:
                        if item["id"] == work_id:
                            return copy.deepcopy(sess), copy.deepcopy(run), copy.deepcopy(item)
            return None

    def toggle_work_star(self, work_id: str, starred: bool | None = None) -> dict[str, Any] | None:
        with self._lock:
            cand_sessions = copy.deepcopy(self._sessions)
            for sess in cand_sessions:
                for run in sess["runs"]:
                    for item in run["items"]:
                        if item["id"] == work_id:
                            item["starred"] = (not item.get("starred", False)) if starred is None else bool(starred)
                            self._atomic_write_json(self._sessions_file, cand_sessions)
                            self._sessions = cand_sessions
                            return dict(item)
            return None

    def batch_star_works(self, work_ids: list[str], starred: bool) -> int:
        id_set = set(work_ids)
        changed = 0
        with self._lock:
            cand_sessions = copy.deepcopy(self._sessions)
            for sess in cand_sessions:
                for run in sess["runs"]:
                    for item in run["items"]:
                        if item["id"] in id_set:
                            item["starred"] = bool(starred)
                            changed += 1
            if changed:
                self._atomic_write_json(self._sessions_file, cand_sessions)
                self._sessions = cand_sessions
        return changed

    def _render_caption_locked(self, item: dict[str, Any]) -> Path | None:
        """Render caption PNG onto disk for a candidate item copy; returns created Path (if any) without deleting old files prematurely."""
        _migrate_legacy_caption_item(item)
        raw_cfg = item.get("captionConfig")
        style = str(item.get("captionStyle", "none"))
        text = str(item.get("captionText", ""))
        if isinstance(raw_cfg, dict):
            eff_text = str(raw_cfg.get("text") or "") if "text" in raw_cfg else text
            norm = normalize_caption_config(style, eff_text, raw_cfg)
        else:
            norm = normalize_caption_config(style, text, None)
        if not is_caption_active(norm):
            item["captionStyle"] = "none"
            item["captionText"] = ""
            item["captionConfig"] = None
            item["captionedImage"] = ""
            return None
        src = self.resolve_media_url(item["image"])
        if not src:
            item["captionedImage"] = ""
            return None
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(item["id"]))[:32] or "work"
        fname = f"cap_{safe_id}_{uuid.uuid4().hex[:6]}.png"
        dst = self.captioned_dir / fname
        try:
            render_captioned_image(src, dst, norm["style"], norm["text"], config=norm)
        except Exception:
            dst.unlink(missing_ok=True)
            raise
        item["captionStyle"] = norm["style"]
        item["captionText"] = norm["text"] or (
            norm["subText"]
            if norm["style"] == "meme_duet"
            else (norm["extraLayers"][0]["text"] if norm["extraLayers"] else "")
        )
        item["captionConfig"] = copy.deepcopy(norm)
        item["captionedImage"] = f"data/captioned/{fname}"
        return dst

    def render_initial_caption_for_new_item(self, item: dict[str, Any], norm_cfg: dict[str, Any]) -> Path | None:
        """Render initial post-generation caption for a new item without modifying `_sessions`."""
        norm = normalize_caption_config(
            str(norm_cfg.get("style") or "none"),
            str(norm_cfg.get("text") or ""),
            norm_cfg,
        )
        if not is_caption_active(norm):
            item["captionStyle"] = "none"
            item["captionText"] = ""
            item["captionConfig"] = None
            item["captionedImage"] = ""
            return None
        item["captionStyle"] = norm["style"]
        item["captionText"] = norm["text"]
        item["captionConfig"] = copy.deepcopy(norm)
        return self._render_caption_locked(item)

    def _render_video_caption_files(
        self,
        work_id: str,
        src_mp4: Path,
        norm: dict[str, Any],
        *,
        generate_gif: bool,
        ffmpeg_path: str | None,
        clip_window: dict[str, Any] | None = None,
    ) -> tuple[Path, Path | None, Path]:
        from app.video_transcoder import (
            burn_caption_onto_video,
            clip_mp4_to_gif,
            extract_poster_png,
            find_ffmpeg_executable,
            probe_video_info,
            transcode_mp4_to_gif,
        )

        ffmpeg_exe = find_ffmpeg_executable(
            str(ffmpeg_path or "").strip() or None,
            data_dir=self.data_dir,
        )
        if ffmpeg_exe is None:
            raise ValueError("给视频或动图逐帧加字需要本地 FFmpeg 工具，请先在「设置」中一键安装 FFmpeg")

        info = probe_video_info(src_mp4, ffmpeg_path=ffmpeg_exe)
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(work_id))[:32] or "work"
        uid = uuid.uuid4().hex[:6]
        tmp_overlay = self.tmp_dir / f"vcap_ov_{safe_id}_{uid}.png"
        dst_mp4 = self.captioned_dir / f"cap_{safe_id}_{uid}.mp4"
        dst_gif = (self.captioned_dir / f"cap_{safe_id}_{uid}.gif") if generate_gif else None
        dst_poster = self.captioned_dir / f"cap_{safe_id}_{uid}.png"

        try:
            assets = render_caption_overlay_assets(
                int(info["width"]),
                int(info["height"]),
                norm["style"],
                norm["text"],
                config=norm,
                dst_overlay_png=tmp_overlay,
            )
            if not assets["active"]:
                raise ValueError("配字内容为空，无法生成带字视频")
            burn_caption_onto_video(
                src_mp4,
                tmp_overlay,
                dst_mp4,
                ffmpeg_path=ffmpeg_exe,
                pad_top=int(assets["pad_top"]),
                pad_bottom=int(assets["pad_bottom"]),
                pad_left=int(assets["pad_left"]),
                pad_right=int(assets["pad_right"]),
                pad_color=str(assets["pad_color"]),
                dst_gif=(dst_gif if (dst_gif is not None and not isinstance(clip_window, dict)) else None),
            )
            if dst_gif is not None and isinstance(clip_window, dict):
                reclipped = False
                try:
                    c_start = clip_window.get("startSec")
                    c_end = clip_window.get("endSec")
                    c_fps = clip_window.get("fps", 12)
                    c_width = clip_window.get("width", 480)
                    out_info = probe_video_info(dst_mp4, ffmpeg_path=ffmpeg_exe)
                    dur = float(out_info.get("duration_sec") or 0.0)
                    if (
                        isinstance(c_start, (int, float))
                        and not isinstance(c_start, bool)
                        and isinstance(c_end, (int, float))
                        and not isinstance(c_end, bool)
                    ):
                        sf, ef = float(c_start), float(c_end)
                        if sf >= 0 and ef > sf and (dur <= 0 or sf < dur):
                            clip_end = min(ef, dur) if dur > 0 else ef
                            if clip_end > sf:
                                clip_mp4_to_gif(
                                    dst_mp4,
                                    dst_gif,
                                    start_sec=sf,
                                    end_sec=clip_end,
                                    ffmpeg_path=ffmpeg_exe,
                                    fps=int(c_fps) if isinstance(c_fps, (int, float)) and not isinstance(c_fps, bool) else 12,
                                    width=int(c_width) if isinstance(c_width, (int, float)) and not isinstance(c_width, bool) else 480,
                                )
                                reclipped = True
                except Exception:
                    dst_gif.unlink(missing_ok=True)
                    reclipped = False
                if not reclipped:
                    transcode_mp4_to_gif(dst_mp4, dst_gif, ffmpeg_path=ffmpeg_exe)
            extract_poster_png(dst_mp4, dst_poster, ffmpeg_path=ffmpeg_exe, timestamp_sec=0.0)
            return dst_mp4, dst_gif, dst_poster
        except Exception:
            dst_mp4.unlink(missing_ok=True)
            if dst_gif is not None:
                dst_gif.unlink(missing_ok=True)
            dst_poster.unlink(missing_ok=True)
            raise
        finally:
            tmp_overlay.unlink(missing_ok=True)

    def apply_work_caption(
        self,
        work_id: str,
        style: str,
        text: str,
        caption_config: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        norm = normalize_caption_config(style, text, caption_config)
        active = is_caption_active(norm)
        # Phase 1: snapshot metadata under lock
        with self._lock:
            found = self.find_work(work_id)
            if not found:
                return None
            _, _, snap_item = found
            is_video = snap_item.get("mediaType") == "video" or bool(snap_item.get("video"))
            snap_image = str(snap_item.get("image") or "")
            snap_video = str(snap_item.get("video") or "")
            has_gif = bool(snap_item.get("gif") or snap_item.get("captionedGif"))
            raw_clip_win = snap_item.get("gifClipWindow")
            clip_win = (
                copy.deepcopy(raw_clip_win)
                if (has_gif and isinstance(raw_clip_win, dict))
                else None
            )
            ffmpeg_path = str(self.get_internal_settings().get("ffmpeg_path") or "").strip() or None
            src_path: Path | None = None
            if active:
                if is_video:
                    src_path = self.resolve_media_url(snap_video)
                    if not src_path:
                        raise ValueError("作品原视频文件不存在或已被移除，无法合成配字")
                else:
                    src_path = self.resolve_media_url(snap_image)
                    if not src_path:
                        raise ValueError("作品原图文件不存在或已被移除，无法合成配字")

        # Phase 2: render outside _lock so HTTP reads & job polling never stall
        new_cap_path: Path | None = None
        new_cap_url = ""
        new_cap_video_path: Path | None = None
        new_cap_video_url = ""
        new_cap_gif_path: Path | None = None
        new_cap_gif_url = ""
        if active:
            assert src_path is not None
            if is_video:
                new_cap_video_path, new_cap_gif_path, new_cap_path = self._render_video_caption_files(
                    work_id,
                    src_path,
                    norm,
                    generate_gif=has_gif,
                    ffmpeg_path=ffmpeg_path,
                    clip_window=clip_win,
                )
                new_cap_video_url = f"data/captioned/{new_cap_video_path.name}"
                new_cap_gif_url = f"data/captioned/{new_cap_gif_path.name}" if new_cap_gif_path is not None else ""
                new_cap_url = f"data/captioned/{new_cap_path.name}"
            else:
                safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(work_id))[:32] or "work"
                fname = f"cap_{safe_id}_{uuid.uuid4().hex[:6]}.png"
                dst = self.captioned_dir / fname
                try:
                    render_captioned_image(src_path, dst, norm["style"], norm["text"], config=norm)
                except Exception:
                    dst.unlink(missing_ok=True)
                    raise
                new_cap_path = dst
                new_cap_url = f"data/captioned/{fname}"

        def _cleanup_new() -> None:
            for p in (new_cap_path, new_cap_video_path, new_cap_gif_path):
                if p is not None:
                    p.unlink(missing_ok=True)

        # Phase 3: verify source URL unchanged and commit atomically under lock
        with self._lock:
            cand_sessions = copy.deepcopy(self._sessions)
            target_item: dict[str, Any] | None = None
            for sess in cand_sessions:
                for run in sess["runs"]:
                    for item in run["items"]:
                        if item["id"] == work_id:
                            target_item = item
                            break
                    if target_item is not None:
                        break
                if target_item is not None:
                    break
            if target_item is None:
                _cleanup_new()
                return None
            if is_video and str(target_item.get("video") or "") != snap_video:
                _cleanup_new()
                raise ValueError("作品原视频刚刚已更新，请重新预览后再应用配字")
            if not is_video and str(target_item.get("image") or "") != snap_image:
                _cleanup_new()
                raise ValueError("作品原图刚刚已更新，请重新预览后再应用配字")

            old_caps = [
                str(target_item.get(k) or "")
                for k in ("captionedImage", "captionedVideo", "captionedGif")
                if target_item.get(k)
            ]
            if not active:
                target_item["captionStyle"] = "none"
                target_item["captionText"] = ""
                target_item["captionConfig"] = None
                target_item["captionedImage"] = ""
                if is_video or "captionedVideo" in target_item:
                    target_item["captionedVideo"] = ""
                if is_video or "captionedGif" in target_item:
                    target_item["captionedGif"] = ""
            else:
                target_item["captionStyle"] = norm["style"]
                target_item["captionText"] = norm["text"] or (
                    norm["subText"]
                    if norm["style"] == "meme_duet"
                    else (norm["extraLayers"][0]["text"] if norm["extraLayers"] else "")
                )
                target_item["captionConfig"] = copy.deepcopy(norm)
                target_item["captionedImage"] = new_cap_url
                if is_video:
                    target_item["captionedVideo"] = new_cap_video_url
                    target_item["captionedGif"] = new_cap_gif_url
            try:
                self._atomic_write_json(self._sessions_file, cand_sessions)
            except Exception:
                _cleanup_new()
                raise
            self._sessions = cand_sessions
            if old_caps:
                self._safe_unlink_data_urls_locked(old_caps)
            return copy.deepcopy(target_item)

    def batch_apply_work_caption(
        self,
        work_ids: list[str],
        style: str,
        text: str,
        caption_config: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        norm = normalize_caption_config(style, text, caption_config)
        unique_ids = list(dict.fromkeys(str(w).strip() for w in work_ids if str(w).strip()))
        if len(unique_ids) > 100:
            raise ValueError("单次批量配字最多支持 100 张作品")
        if not unique_ids:
            return []
        active = is_caption_active(norm)

        # Phase 1: snapshot valid targets under lock (skip works whose source file is missing)
        snapshots: list[tuple[str, bool, str, Path | None, bool, str | None, dict[str, Any] | None]] = []
        with self._lock:
            target_set = set(unique_ids)
            items_by_id: dict[str, dict[str, Any]] = {}
            ffmpeg_path = str(self.get_internal_settings().get("ffmpeg_path") or "").strip() or None
            for sess in self._sessions:
                for run in sess["runs"]:
                    for item in run["items"]:
                        if item["id"] in target_set:
                            items_by_id[item["id"]] = item
            for wid in unique_ids:
                it = items_by_id.get(wid)
                if it is None:
                    continue
                is_video = it.get("mediaType") == "video" or bool(it.get("video"))
                snap_key = str(it.get("video") or "") if is_video else str(it.get("image") or "")
                has_gif = bool(it.get("gif") or it.get("captionedGif"))
                raw_clip_win = it.get("gifClipWindow")
                clip_win = (
                    copy.deepcopy(raw_clip_win)
                    if (has_gif and isinstance(raw_clip_win, dict))
                    else None
                )
                if not active:
                    snapshots.append((wid, is_video, snap_key, None, has_gif, ffmpeg_path, None))
                else:
                    src = self.resolve_media_url(snap_key)
                    if src is None:
                        continue
                    snapshots.append((wid, is_video, snap_key, src, has_gif, ffmpeg_path, clip_win))

        if not snapshots:
            return []

        # Phase 2: render outside _lock so concurrent reads/polls stay responsive
        created_paths: list[Path] = []
        rendered_map: dict[str, tuple[bool, str, list[Path], dict[str, str]]] = {}
        try:
            for wid, is_video, snap_key, src, has_gif, ff_path, clip_win in snapshots:
                if not active:
                    rendered_map[wid] = (is_video, snap_key, [], {"image": "", "video": "", "gif": ""})
                    continue
                assert src is not None
                if is_video:
                    dst_mp4, dst_gif, dst_poster = self._render_video_caption_files(
                        wid,
                        src,
                        norm,
                        generate_gif=has_gif,
                        ffmpeg_path=ff_path,
                        clip_window=clip_win,
                    )
                    item_paths = [dst_mp4, dst_poster, *([dst_gif] if dst_gif is not None else [])]
                    created_paths.extend(item_paths)
                    rendered_map[wid] = (
                        True,
                        snap_key,
                        item_paths,
                        {
                            "image": f"data/captioned/{dst_poster.name}",
                            "video": f"data/captioned/{dst_mp4.name}",
                            "gif": f"data/captioned/{dst_gif.name}" if dst_gif is not None else "",
                        },
                    )
                else:
                    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(wid))[:32] or "work"
                    fname = f"cap_{safe_id}_{uuid.uuid4().hex[:6]}.png"
                    dst = self.captioned_dir / fname
                    try:
                        render_captioned_image(src, dst, norm["style"], norm["text"], config=norm)
                    except Exception:
                        dst.unlink(missing_ok=True)
                        raise
                    created_paths.append(dst)
                    rendered_map[wid] = (False, snap_key, [dst], {"image": f"data/captioned/{fname}", "video": "", "gif": ""})
        except Exception:
            for cp in created_paths:
                try:
                    cp.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

        # Phase 3: commit atomically under lock for items still present & unchanged
        unused_paths: list[Path] = []
        old_caps: list[str] = []
        updated_items: list[dict[str, Any]] = []
        with self._lock:
            cand_sessions = copy.deepcopy(self._sessions)
            target_set = set(rendered_map.keys())
            items_by_id = {}
            for sess in cand_sessions:
                for run in sess["runs"]:
                    for item in run["items"]:
                        if item["id"] in target_set:
                            items_by_id[item["id"]] = item

            caption_display_text = norm["text"] or (
                norm["subText"]
                if norm["style"] == "meme_duet"
                else (norm["extraLayers"][0]["text"] if norm["extraLayers"] else "")
            )
            for wid, (is_video, snap_key, item_paths, urls) in rendered_map.items():
                target_item = items_by_id.get(wid)
                cur_key = str(target_item.get("video") or "") if (target_item and is_video) else (str(target_item.get("image") or "") if target_item else "")
                if target_item is None or cur_key != snap_key:
                    unused_paths.extend(item_paths)
                    continue
                for ck in ("captionedImage", "captionedVideo", "captionedGif"):
                    old_val = str(target_item.get(ck) or "")
                    if old_val:
                        old_caps.append(old_val)
                if not active:
                    target_item["captionStyle"] = "none"
                    target_item["captionText"] = ""
                    target_item["captionConfig"] = None
                    target_item["captionedImage"] = ""
                    if is_video or "captionedVideo" in target_item:
                        target_item["captionedVideo"] = ""
                    if is_video or "captionedGif" in target_item:
                        target_item["captionedGif"] = ""
                else:
                    target_item["captionStyle"] = norm["style"]
                    target_item["captionText"] = caption_display_text
                    target_item["captionConfig"] = copy.deepcopy(norm)
                    target_item["captionedImage"] = urls["image"]
                    if is_video:
                        target_item["captionedVideo"] = urls["video"]
                        target_item["captionedGif"] = urls["gif"]
                updated_items.append(copy.deepcopy(target_item))

            if updated_items:
                try:
                    self._atomic_write_json(self._sessions_file, cand_sessions)
                except Exception:
                    for cp in created_paths:
                        try:
                            cp.unlink(missing_ok=True)
                        except OSError:
                            pass
                    raise
                self._sessions = cand_sessions
                self._safe_unlink_data_urls_locked(old_caps)

        for up in unused_paths:
            try:
                up.unlink(missing_ok=True)
            except OSError:
                pass
        return updated_items

    def preview_work_caption(
        self,
        work_id: str,
        style: str,
        text: str,
        caption_config: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        norm = normalize_caption_config(style, text, caption_config)
        with self._lock:
            found = self.find_work(work_id)
            if not found:
                return None
            _, _, item = found
            is_video = item.get("mediaType") == "video" or bool(item.get("video"))
            src_url = str(item.get("poster") or item.get("image") or "")
            src = self.resolve_media_url(src_url)
            if not src:
                if is_video:
                    raise ValueError("该纯文生视频尚未生成封面帧，请先在「设置」中安装 FFmpeg 后再预览配字")
                return None
        return render_caption_preview(src, norm["style"], norm["text"], config=norm, max_side=960)

    def delete_works(self, work_ids: list[str]) -> tuple[int, list[str]]:
        """Delete works safely without disturbing active generating runs; returns `(removed_count, removed_run_ids)`."""
        id_set = set(work_ids)
        removed = 0
        removed_run_ids: list[str] = []
        stale_urls: list[str] = []
        with self._lock:
            cand_sessions = copy.deepcopy(self._sessions)
            for si in range(len(cand_sessions) - 1, -1, -1):
                sess = cand_sessions[si]
                for ri in range(len(sess["runs"]) - 1, -1, -1):
                    run = sess["runs"][ri]
                    before = len(run["items"])
                    kept_items: list[dict[str, Any]] = []
                    for it in run["items"]:
                        if it["id"] in id_set:
                            removed += 1
                            for k in ITEM_MEDIA_URL_KEYS:
                                if it.get(k):
                                    stale_urls.append(str(it[k]))
                        else:
                            kept_items.append(it)
                    run["items"] = kept_items

                    # CRITICAL: Only clean up a run if items were ACTUALLY removed from it
                    # (never touch an active generating run that legitimately starts with items=[])
                    if len(kept_items) < before and not kept_items:
                        if len(sess["runs"]) > 1:
                            removed_run_ids.append(run["id"])
                            sess["runs"].pop(ri)
                            active = int(sess.get("activeRunIndex", 0))
                            if ri < active:
                                active -= 1
                            sess["activeRunIndex"] = max(0, min(active, len(sess["runs"]) - 1))
                        elif len(cand_sessions) > 1:
                            removed_run_ids.append(run["id"])
                            cand_sessions.pop(si)
                            break
                        else:
                            # Last remaining session cleanly becomes an empty creation canvas
                            removed_run_ids.append(run["id"])
                            sess["runs"].pop(ri)
                            sess["activeRunIndex"] = 0
            if removed:
                self._atomic_write_json(self._sessions_file, cand_sessions)
                self._sessions = cand_sessions
                self._safe_unlink_data_urls_locked(stale_urls)
        return removed, removed_run_ids

    def delete_run(self, session_id: str, run_id: str) -> str:
        """Delete a run; returns `'deleted'`, `'not_found'`, or `'last_run'`."""
        stale_urls: list[str] = []
        with self._lock:
            cand_sessions = copy.deepcopy(self._sessions)
            sess = next((s for s in cand_sessions if s["id"] == session_id), None)
            if not sess:
                return "not_found"
            idx = next((i for i, r in enumerate(sess["runs"]) if r["id"] == run_id), -1)
            if idx < 0:
                return "not_found"
            if len(sess["runs"]) <= 1:
                return "last_run"
            old_run = sess["runs"].pop(idx)
            for it in old_run.get("items") or []:
                for k in ITEM_MEDIA_URL_KEYS:
                    if it.get(k):
                        stale_urls.append(str(it[k]))
            active = int(sess.get("activeRunIndex", 0))
            if idx < active:
                active -= 1
            active = max(0, min(active, len(sess["runs"]) - 1))
            sess["activeRunIndex"] = active
            cur_run = sess["runs"][active]
            cur_params = cur_run.get("params")
            if cur_run.get("kind") != "video" and isinstance(cur_params, dict):
                for k in (
                    "creationType", "charIds", "genMode", "genCount", "styleMode", "worldId",
                    "customStyleText", "styleRefUrl", "ratio", "scenePresetId",
                    "actionPresetId", "outfitPresetId", "scene",
                ):
                    if k in cur_params:
                        sess[k] = copy.deepcopy(cur_params[k])
            self._atomic_write_json(self._sessions_file, cand_sessions)
            self._sessions = cand_sessions
            self._safe_unlink_data_urls_locked(stale_urls)
            return "deleted"

    def update_work_media_fields(
        self,
        work_id: str,
        updates: dict[str, Any],
        *,
        expected_fields: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """Atomically update media URL fields (and optional `gifClipWindow`) with compare-and-swap."""
        url_keys = {"gif", "poster", "video", "captionedVideo", "captionedGif", "image"}
        allowed_keys = url_keys | {"gifClipWindow"}
        clean_updates: dict[str, Any] = {}
        for k, v in (updates or {}).items():
            if k not in allowed_keys:
                continue
            if k == "gifClipWindow":
                clean_updates[k] = copy.deepcopy(v) if isinstance(v, dict) else None
            else:
                clean_updates[k] = str(v or "")
        if not clean_updates:
            found = self.find_work(work_id)
            return found[2] if found else None
        stale_urls: list[str] = []
        with self._lock:
            cand_sessions = copy.deepcopy(self._sessions)
            for sess in cand_sessions:
                for run in sess["runs"]:
                    for item in run["items"]:
                        if item["id"] == work_id:
                            if expected_fields:
                                for ek, ev in expected_fields.items():
                                    if str(item.get(ek) or "") != str(ev or ""):
                                        raise WorkStateConflictError("作品画面或配字状态刚刚已变化，请刷新后重试截取动图")
                            for k, new_val in clean_updates.items():
                                if k in url_keys:
                                    old_val = str(item.get(k) or "")
                                    if old_val and old_val != new_val:
                                        stale_urls.append(old_val)
                                item[k] = new_val
                            self._atomic_write_json(self._sessions_file, cand_sessions)
                            self._sessions = cand_sessions
                            self._safe_unlink_data_urls_locked(stale_urls)
                            return copy.deepcopy(item)
            return None

    def _collect_works_zip_entries(self, work_ids: list[str]) -> list[tuple[Path, str]]:
        safe_re = re.compile(r"[^\w\u4e00-\u9fff-]+")
        unique_ids = list(dict.fromkeys(str(w) for w in work_ids))
        if len(unique_ids) > 100:
            raise ValueError("单次打包导出最多支持 100 张作品")
        entries: list[tuple[Path, str]] = []

        # Snapshot valid media paths under lock, then perform disk I/O & zip outside lock
        with self._lock:
            idx = 0
            for wid in unique_ids:
                found = self.find_work(wid)
                if not found:
                    continue
                _, _, item = found
                ch = self.presets.get_variant(item.get("charId", "naiwa"), self._custom_chars)
                slug = safe_re.sub("_", f"{ch['name']}_{item.get('label', '')}").strip("_") or "naiwa"
                tail = safe_re.sub("", wid[-6:]) or str(idx + 1)
                is_video = item.get("mediaType") == "video" or bool(item.get("video"))
                if is_video:
                    mp4_path = None
                    used_cap_mp4 = False
                    if item.get("captionedVideo"):
                        mp4_path = self.resolve_media_url(str(item["captionedVideo"]))
                        used_cap_mp4 = mp4_path is not None
                    if mp4_path is None and item.get("video"):
                        mp4_path = self.resolve_media_url(str(item["video"]))
                    gif_path = None
                    if item.get("captionedGif"):
                        gif_path = self.resolve_media_url(str(item["captionedGif"]))
                    if gif_path is None and not used_cap_mp4 and item.get("gif"):
                        gif_path = self.resolve_media_url(str(item["gif"]))
                    if mp4_path is None and gif_path is None:
                        continue
                    idx += 1
                    if mp4_path is not None:
                        ext = mp4_path.suffix.lower() or ".mp4"
                        entries.append((mp4_path, f"{idx:02d}_{slug}_{tail}{ext}"))
                    if gif_path is not None:
                        entries.append((gif_path, f"{idx:02d}_{slug}_{tail}.gif"))
                else:
                    path = None
                    if item.get("captionedImage"):
                        path = self.resolve_media_url(str(item["captionedImage"]))
                    if path is None and item.get("image"):
                        path = self.resolve_media_url(str(item["image"]))
                    if path is None:
                        continue
                    idx += 1
                    ext = path.suffix.lower() or ".png"
                    arcname = f"{idx:02d}_{slug}_{tail}{ext}"
                    entries.append((path, arcname))

        if not entries:
            raise ValueError("未找到可导出的有效作品")
        return entries

    def build_works_zip_file(self, work_ids: list[str]) -> Path:
        entries = self._collect_works_zip_entries(work_ids)
        tmp_path: Path | None = None
        written_count = 0
        try:
            with tempfile.NamedTemporaryFile(
                dir=str(self.tmp_dir),
                prefix="naiwa_export_",
                suffix=".zip",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED) as zf:
                for path, arcname in entries:
                    if path.is_file():
                        zf.write(path, arcname=arcname)
                        written_count += 1
            if written_count == 0:
                raise ValueError("导出过程中作品文件已被移除，未找到可导出的有效作品")
            return tmp_path
        except Exception:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise

    def build_works_zip(self, work_ids: list[str]) -> bytes:
        tmp_zip = self.build_works_zip_file(work_ids)
        try:
            return tmp_zip.read_bytes()
        finally:
            tmp_zip.unlink(missing_ok=True)
