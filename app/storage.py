"""Persistent local storage under `_local/studio_data/` (strictly gitignored).

Handles atomic JSON persistence (Windows-safe temp + fsync + retry), non-destructive
run replacement, orphan media cleanup, EXIF/alpha-safe uploads, and lock-free ZIP exports.
"""

from __future__ import annotations

import copy
import datetime as _dt
import errno
import io
import ipaddress
import json
import logging
import math
import mimetypes
import os
import re
import shutil
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageChops, ImageOps, UnidentifiedImageError

from app.captioner import (
    VALID_CAPTION_STYLES,
    is_caption_active,
    normalize_caption_config,
    render_caption_overlay_assets,
    render_caption_preview,
    render_captioned_image,
)
from app.fs_utils import (
    atomic_write_bytes,
    probe_dir_writable,
    replace_file_with_retry,
    unlink_file_with_retry,
)
from app.logging_setup import register_secret
from app.presets_loader import PresetBundle
from app.runtime_paths import (
    VALID_FOLDER_LAYOUTS,
    VALID_NAMING_PRESETS,
    build_work_export_filename,
    get_app_dir,
    get_app_state_root,
    get_default_data_dir,
    get_storage_pointer_path,
    is_extended_local_path,
    is_portable_mode,
    is_unc_path,
    read_storage_pointer,
    strip_path_quotes,
    write_storage_pointer,
)
from app.video_backends import VALID_VIDEO_DIALECTS

_log = logging.getLogger("naiwa.storage")

MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_IMAGE_PIXELS = 25_000_000  # 25 MP decompression bomb guard
MAX_IMAGE_AXIS = 10_000
ALLOWED_UPLOAD_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
ALLOWED_DATA_MEDIA_SUBDIRS = {"outputs", "captioned", "uploads", "custom_chars", "tmp"}
ALLOWED_MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".webm"}
ITEM_MEDIA_URL_KEYS = ("image", "captionedImage", "video", "gif", "poster", "captionedVideo", "captionedGif")
TRASH_RETENTION_SEC = 7 * 24 * 3600  # 7 days soft-delete grace window
_MAX_TRASH_PURGE_BATCH = 100
_ORPHAN_SWEEP_COUNT_FLOOR = 20
_ORPHAN_SWEEP_RATIO_LIMIT = 0.50
_MAX_CORRUPT_BACKUPS_PER_FILE = 5
_MIN_WRITE_HEADROOM_BYTES = 2 * 1024 * 1024
_ZIP_WRITE_HEADROOM_BYTES = 20 * 1024 * 1024
_SAFE_CUSTOM_CHAR_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_EXPORT_MIME_MAP: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}
_CUSTOM_HEADERS_MAX_COUNT = 32
_CUSTOM_HEADERS_MAX_KEY_LEN = 128
_CUSTOM_HEADERS_MAX_VAL_LEN = 4096
_CUSTOM_BODY_MAX_KEYS = 32
_CUSTOM_BODY_MAX_BYTES = 16 * 1024
_CUSTOM_BODY_MAX_DEPTH = 6
_PROTECTED_CUSTOM_BODY_KEYS = frozenset({
    "model",
    "prompt",
    "image",
    "images",
    "image_url",
    "callback_url",
    "messages",
    "contents",
    "input",
    "first_frame",
    "last_frame",
    "ref_images",
})
_URL_SECRET_QUERY_KEYS = frozenset({"key", "api_key", "apikey", "token", "access_token", "sig", "signature"})
_JSON_MISSING = object()
_JSON_CORRUPT = object()
_JSON_READ_ERROR = object()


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
    "cloud_backup_exact_url",
    "allow_private_cloud_relay",
    "video_exact_url",
    "video_backup_exact_url",
    "composer_deck_collapsed",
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


def _safe_finite_float(raw: Any, default: float = 0.0) -> float:
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return val if math.isfinite(val) else default


def _is_masked_secret_placeholder(val: str) -> bool:
    clean = (val or "").strip()
    return clean == "***" or clean.startswith("****")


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
    changed = False
    masked_pairs: list[tuple[str, str]] = []
    for k, v in q_pairs:
        if k.lower() in _URL_SECRET_QUERY_KEYS and v:
            masked_pairs.append((k, mask_secret(v)))
            changed = True
        else:
            masked_pairs.append((k, v))
    if not changed:
        return clean
    new_query = urllib.parse.urlencode(masked_pairs)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def _extract_url_query_secrets(raw_url: str) -> list[str]:
    clean = (raw_url or "").strip()
    if not clean or "?" not in clean:
        return []
    out: list[str] = []
    try:
        parts = urllib.parse.urlsplit(clean)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=False):
            if k.lower() in _URL_SECRET_QUERY_KEYS and v and not _is_masked_secret_placeholder(v):
                out.append(v)
    except ValueError:
        return []
    return out


def _register_url_query_secrets(raw_url: str) -> None:
    for sec in _extract_url_query_secrets(raw_url):
        register_secret(sec)


def _restore_masked_url_query_secrets(new_url: str, old_url: str) -> str:
    """Preserve real query secrets when a round-tripped same-scope URL contains `***` or `****...`."""
    clean_new = (new_url or "").strip()
    if not clean_new or "?" not in clean_new:
        return clean_new
    try:
        new_parts = urllib.parse.urlsplit(clean_new)
        new_pairs = urllib.parse.parse_qsl(new_parts.query, keep_blank_values=True)
    except ValueError:
        return clean_new
    has_masked = any(k.lower() in _URL_SECRET_QUERY_KEYS and _is_masked_secret_placeholder(v) for k, v in new_pairs)
    if not has_masked:
        return clean_new
    old_map: dict[str, list[str]] = {}
    same_scope = bool(old_url) and _same_cloud_credential_scope(old_url, clean_new)
    if same_scope:
        try:
            old_parts = urllib.parse.urlsplit(old_url)
            for ok, ov in urllib.parse.parse_qsl(old_parts.query, keep_blank_values=False):
                if ok.lower() in _URL_SECRET_QUERY_KEYS and ov and not _is_masked_secret_placeholder(ov):
                    old_map.setdefault(ok.lower(), []).append(ov)
        except ValueError:
            old_map = {}
    restored_pairs: list[tuple[str, str]] = []
    used_idx: dict[str, int] = {}
    for k, v in new_pairs:
        kl = k.lower()
        if kl in _URL_SECRET_QUERY_KEYS and _is_masked_secret_placeholder(v):
            bucket = old_map.get(kl) or []
            pos = used_idx.get(kl, 0)
            if same_scope and bucket:
                real_val = bucket[pos] if pos < len(bucket) else bucket[0]
                used_idx[kl] = pos + 1
                restored_pairs.append((k, real_val))
            else:
                raise ValueError("接口地址变更后请重新填写查询参数中的真实密钥，不能保留脱敏占位符 ***")
        else:
            restored_pairs.append((k, v))
    new_query = urllib.parse.urlencode(restored_pairs)
    return urllib.parse.urlunsplit((new_parts.scheme, new_parts.netloc, new_parts.path, new_query, new_parts.fragment))


def _normalize_ref_url(raw: str) -> str:
    clean = urllib.parse.unquote(str(raw or "")).strip().lstrip("/").replace("\\", "/")
    if os.name == "nt":
        clean = clean.lower()
    return clean


def _is_link_or_junction(path: Path | os.PathLike[str] | str) -> bool:
    """Return True if `path` is a symlink or a Windows NTFS directory junction (unprivileged reparse point)."""
    s = os.fspath(path)
    try:
        if os.path.islink(s):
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


def _unlink_link_or_junction(path: Path) -> None:
    """Remove a symlink or Windows NTFS junction itself without touching its target."""
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        try:
            if isjunction(os.fspath(path)):
                path.rmdir()
                return
        except OSError:
            pass
    path.unlink(missing_ok=True)


def _check_json_depth(obj: Any, *, max_depth: int, cur_depth: int = 0) -> None:
    if cur_depth > max_depth:
        raise ValueError(f"附加参数嵌套层级过深（上限 {max_depth} 层）")
    if isinstance(obj, dict):
        for v in obj.values():
            _check_json_depth(v, max_depth=max_depth, cur_depth=cur_depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _check_json_depth(v, max_depth=max_depth, cur_depth=cur_depth + 1)
    elif isinstance(obj, float) and not math.isfinite(obj):
        raise ValueError("附加参数包含非法数值（NaN 或 Infinity）")


def _sanitize_custom_headers_setting(raw: Any, *, strict: bool) -> dict[str, str]:
    if raw is None or raw == {}:
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("自定义请求头必须是键值对对象")
        return {}
    if len(raw) > _CUSTOM_HEADERS_MAX_COUNT:
        if strict:
            raise ValueError(f"自定义请求头数量超过上限（最多 {_CUSTOM_HEADERS_MAX_COUNT} 项）")
        items = list(raw.items())[:_CUSTOM_HEADERS_MAX_COUNT]
        raw = dict(items)
    from app import cloud_http, cloud_image_profiles

    out: dict[str, str] = {}
    for raw_k, raw_v in raw.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str):
            if strict:
                raise ValueError("自定义请求头的键和值都必须是文本字符串")
            continue
        k = raw_k.strip()
        v = raw_v.strip()
        if not k or len(k) > _CUSTOM_HEADERS_MAX_KEY_LEN or len(v) > _CUSTOM_HEADERS_MAX_VAL_LEN:
            if strict:
                raise ValueError(f"自定义请求头名称或内容长度超出限制：{k[:40]}")
            continue
        if k.lower() in cloud_http.SENSITIVE_HEADERS_LOWER:
            if strict:
                raise ValueError(f"为保护安全，不允许在自定义请求头中覆盖受保护头：{k}")
            continue
        cleaned_one, warns = cloud_image_profiles.sanitize_custom_headers({k: v})
        if warns or not cleaned_one:
            if strict:
                raise ValueError(warns[0] if warns else f"已拒绝非法自定义请求头：{k[:40]}")
            continue
        out.update(cleaned_one)
    return out


def _sanitize_custom_body_setting(raw: Any, *, strict: bool) -> dict[str, Any]:
    if raw is None or raw == {}:
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("附加请求参数必须是键值对对象")
        return {}
    if len(raw) > _CUSTOM_BODY_MAX_KEYS:
        if strict:
            raise ValueError(f"附加请求参数数量超过上限（最多 {_CUSTOM_BODY_MAX_KEYS} 项）")
        raw = dict(list(raw.items())[:_CUSTOM_BODY_MAX_KEYS])
    out: dict[str, Any] = {}
    for raw_k, val in raw.items():
        if not isinstance(raw_k, str):
            if strict:
                raise ValueError("附加请求参数的键名必须是文本字符串")
            continue
        k = raw_k.strip()
        if not k or len(k) > 120 or "\x00" in k:
            if strict:
                raise ValueError(f"附加请求参数键名无效：{k[:40]}")
            continue
        if k.lower() in _PROTECTED_CUSTOM_BODY_KEYS:
            if strict:
                raise ValueError(f"为保证生成稳定，不允许通过附加参数覆盖核心字段：{k}")
            continue
        try:
            _check_json_depth(val, max_depth=_CUSTOM_BODY_MAX_DEPTH)
        except ValueError:
            if strict:
                raise
            continue
        out[k] = copy.deepcopy(val)
    try:
        encoded = json.dumps(out, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        if strict:
            raise ValueError("附加请求参数包含无法保存的数据类型或非法数值") from exc
        return {}
    if len(encoded) > _CUSTOM_BODY_MAX_BYTES:
        if strict:
            raise ValueError(f"附加请求参数总大小超过上限（{_CUSTOM_BODY_MAX_BYTES // 1024} KB）")
        return {}
    return out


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
    orig_trns = im.info.get("transparency")
    im = ImageOps.exif_transpose(im)
    if orig_trns is not None and "transparency" not in im.info:
        im.info["transparency"] = orig_trns
    trns = im.info.get("transparency")
    if im.mode.startswith("I;16"):
        i_im = im.convert("I")
        l_im = i_im.point(lambda p: p * (1.0 / 256.0)).convert("L")
        l_im.info.pop("transparency", None)
        trns_val: int | None = None
        if isinstance(trns, int) and not isinstance(trns, bool):
            trns_val = trns
        elif isinstance(trns, (bytes, bytearray)) and len(trns) == 2:
            trns_val = int.from_bytes(trns, "little" if im.mode.endswith("L") else "big")
        if trns_val is not None:
            data = i_im.get_flattened_data() if hasattr(i_im, "get_flattened_data") else i_im.getdata()
            alpha = Image.frombytes("L", i_im.size, bytes(0 if v == trns_val else 255 for v in data))
            rgba = l_im.convert("RGBA")
            rgba.putalpha(alpha)
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            return Image.alpha_composite(bg, rgba).convert("RGB")
        return l_im.convert("RGB")
    if im.mode in ("I", "F"):
        from app.captioner import _convert_int_image_to_rgba

        safe_im = im.copy()
        if isinstance(trns, (bool, bytes, bytearray)) or im.mode == "F":
            safe_im.info.pop("transparency", None)
        return _convert_int_image_to_rgba(safe_im).convert("RGB")
    if im.mode == "La":
        rgba = im.convert("LA").convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(bg, rgba).convert("RGB")
    if im.mode == "P" and "transparency" in im.info:
        p_trns = im.info.get("transparency")
        if isinstance(p_trns, bool) or not isinstance(p_trns, (int, bytes, bytearray)):
            im = im.copy()
            im.info.pop("transparency", None)
    if (
        im.mode in ("RGBA", "LA", "PA", "RGBa")
        or "transparency" in im.info
        or bool(getattr(im, "has_transparency_data", False))
    ):
        rgba = im.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(bg, rgba).convert("RGB")
    return im.convert("RGB")


def _is_valid_custom_char_id(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    clean = raw.strip()
    if not clean or clean in (".", ".."):
        return False
    return bool(_SAFE_CUSTOM_CHAR_ID_RE.fullmatch(clean))


def _sanitize_display_filename(raw_name: Any, *, max_len: int = 60) -> str:
    if not isinstance(raw_name, str):
        return ""
    tail = raw_name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(
        ch for ch in tail
        if ord(ch) >= 0x20 and ord(ch) != 0x7F and unicodedata.category(ch) != "Cf"
    )
    return cleaned.strip()[: max(1, int(max_len))]


def _nearest_existing_dir(path: Path) -> Path | None:
    cur = Path(path)
    for _ in range(64):
        try:
            if cur.exists():
                return cur if cur.is_dir() else cur.parent
        except OSError:
            return None
        if cur.parent == cur:
            return None
        cur = cur.parent
    return None


def _check_disk_space_available(
    target_dir: Path,
    required_bytes: int,
    *,
    message: str = "磁盘空间不足，无法写入文件，请先清理空间或更换作品库目录",
) -> None:
    if required_bytes <= 0:
        return
    probe = _nearest_existing_dir(target_dir)
    if probe is None:
        return
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return
    if usage.free < required_bytes:
        raise OSError(errno.ENOSPC, message)


def _save_pil_png_atomic(im: Image.Image, dst: Path) -> None:
    """Atomically write a Pillow image as PNG via sibling temp file + fsync + retry replace."""
    dst_path = Path(dst)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(dst_path.parent),
            prefix=f".{dst_path.name[:28]}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            im.save(fh, format="PNG")
            fh.flush()
            os.fsync(fh.fileno())
        replace_file_with_retry(tmp_path, dst_path, retries=8, base_delay=0.04)
        tmp_path = None
    finally:
        if tmp_path is not None:
            unlink_file_with_retry(tmp_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)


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
        cropped_img = left_crop.crop((cx - side // 2, cy - side // 2, cx + side // 2, cy + side // 2)).resize(
            (512, 512), Image.Resampling.LANCZOS
        )
        _save_pil_png_atomic(cropped_img, out_thumb)
        return out_thumb

    min_x, min_y, max_x, max_y = bbox
    bw = max_x - min_x
    bh = max_y - min_y
    side = max(64, int(max(bw, bh) * 1.18))
    tight = left_crop.crop(bbox)
    canvas = Image.new("RGB", (side, side), bg_rgb)
    canvas.paste(tight, ((side - bw) // 2, (side - bh) // 2))
    _save_pil_png_atomic(canvas.resize((512, 512), Image.Resampling.LANCZOS), out_thumb)
    return out_thumb


class StudioStorage:
    def __init__(
        self,
        repo_root: Path,
        presets: PresetBundle,
        data_dir: Path | None = None,
        *,
        state_dir: Path | None = None,
        skip_startup_prune: bool = False,
        seed_demo: bool = True,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.presets = presets
        if data_dir is not None and state_dir is None:
            # Backwards-compat: isolated tests passing only `data_dir` stay 100% self-contained.
            self.data_dir = Path(data_dir).resolve()
            self.state_dir = self.data_dir
        elif data_dir is None and state_dir is None:
            self.state_dir = get_app_state_root(self.repo_root)
            self.data_dir = get_default_data_dir(self.repo_root, state_root=self.state_dir)
        elif data_dir is None and state_dir is not None:
            self.state_dir = Path(state_dir).resolve()
            self.data_dir = get_default_data_dir(self.repo_root, state_root=self.state_dir)
        else:
            assert data_dir is not None and state_dir is not None
            self.state_dir = Path(state_dir).resolve()
            self.data_dir = Path(data_dir).resolve()

        # Works root (`self.data_dir`)
        self.outputs_dir = self.data_dir / "outputs"
        self.captioned_dir = self.data_dir / "captioned"
        self.uploads_dir = self.data_dir / "uploads"
        self.custom_chars_dir = self.data_dir / "custom_chars"
        # App state root (`self.state_dir`)
        self.logs_dir = self.state_dir / "logs"
        self.tmp_dir = self.state_dir / "tmp"
        self.tools_dir = self.state_dir / "tools"
        self.media_roots: dict[str, Path] = {
            "outputs": self.outputs_dir,
            "captioned": self.captioned_dir,
            "uploads": self.uploads_dir,
            "custom_chars": self.custom_chars_dir,
            "tmp": self.tmp_dir,
        }

        self._sessions_file = self.data_dir / "sessions.json"
        self._custom_chars_file = self.data_dir / "custom_characters.json"
        self._settings_file = self.state_dir / "settings.json"
        self._storage_pointer_file = get_storage_pointer_path(self.state_dir)
        self._cloud_video_jobs_file = self.data_dir / "cloud_video_jobs.json"
        self._cloud_video_jobs_quarantine_file = self.data_dir / "cloud_video_jobs_quarantine.json"
        self._trash_file = self.data_dir / "trash.json"
        self._lock = threading.RLock()
        self._extra_referenced_urls_provider: Callable[[], set[str]] | None = None
        self._readonly_files: set[Path] = set()
        self._corrupt_files: set[Path] = set()

        for d in (
            self.state_dir,
            self.tmp_dir,
            self.data_dir,
            self.outputs_dir,
            self.captioned_dir,
            self.uploads_dir,
            self.custom_chars_dir,
        ):
            try:
                d.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                _log.warning("Failed to ensure storage directory %s: %s", d.name, exc)
                if d == self.state_dir or d.is_relative_to(self.state_dir):
                    self._readonly_files.add(self._settings_file)
                if d == self.data_dir or d.is_relative_to(self.data_dir):
                    self._readonly_files.add(self._sessions_file)

        self._migrate_legacy_settings_if_needed()
        self._settings = self._load_or_init_settings()
        self._custom_chars = self._load_or_init_custom_chars()
        self._sessions = self._load_or_init_sessions(seed_demo=seed_demo)
        self._cloud_video_jobs = self._load_cloud_video_jobs()
        self._trash = self._load_or_init_trash()
        if not skip_startup_prune:
            self._reconcile_trash_with_sessions()
            self.prune_expired_trash()
            self._prune_stale_tmp_files()
            self._prune_stale_upload_files()
            self._prune_stale_orphan_outputs()
            self._prune_stale_orphan_custom_chars()

    def _migrate_legacy_settings_if_needed(self) -> None:
        """One-time upgrade migration: copy legacy `<data_dir>/settings.json` into `<state_dir>/settings.json`."""
        if self.state_dir == self.data_dir:
            return
        legacy_settings = self.data_dir / "settings.json"
        target_settings = self._settings_file
        try:
            if target_settings.exists() or not legacy_settings.is_file() or _is_link_or_junction(legacy_settings):
                return
            raw_bytes = legacy_settings.read_bytes()
            if not raw_bytes.strip():
                return
            atomic_write_bytes(target_settings, raw_bytes, fsync=True)
            _log.info("Migrated legacy settings.json into app state directory")
        except OSError as exc:
            _log.warning("Failed to migrate legacy settings.json: %s", exc)

    def get_storage_health(self) -> dict[str, Any]:
        with self._lock:
            ro = sorted({p.name for p in self._readonly_files})
            corrupt = sorted({p.name for p in self._corrupt_files})
            return {
                "ok": not ro and not corrupt,
                "readonlyFiles": ro,
                "corruptFiles": corrupt,
            }

    def get_folder_layout(self) -> str:
        ptr = read_storage_pointer(self.state_dir)
        layout = str(ptr.get("folder_layout") or "flat").strip()
        return layout if layout in VALID_FOLDER_LAYOUTS else "flat"

    def allocate_media_path(self, subdir: str, filename: str) -> tuple[Path, str]:
        """Allocate target file path & relative `data/<subdir>/...` URL honoring `flat` vs `monthly` layout."""
        base = self.media_roots[subdir]
        if subdir in ("outputs", "captioned") and self.get_folder_layout() == "monthly":
            ym = _dt.datetime.now().strftime("%Y-%m")
            target_dir = base / ym
            target_dir.mkdir(parents=True, exist_ok=True)
            return target_dir / filename, f"data/{subdir}/{ym}/{filename}"
        base.mkdir(parents=True, exist_ok=True)
        return base / filename, f"data/{subdir}/{filename}"

    def _prune_old_corrupt_backups(self, path: Path) -> None:
        try:
            baks = [
                p for p in path.parent.glob(f"{path.name}.corrupt.*.bak")
                if p.is_file() and not _is_link_or_junction(p)
            ]
        except OSError:
            return
        if len(baks) <= _MAX_CORRUPT_BACKUPS_PER_FILE:
            return
        def _bak_key(p: Path) -> tuple[float, str]:
            try:
                return (p.lstat().st_mtime, p.name)
            except OSError:
                return (0.0, p.name)

        baks.sort(key=_bak_key, reverse=True)
        for stale in baks[_MAX_CORRUPT_BACKUPS_PER_FILE:]:
            unlink_file_with_retry(stale, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)

    def _backup_corrupt_file(self, path: Path, exc: BaseException | str) -> Path | None:
        ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup_path = path.parent / f"{path.name}.corrupt.{ts}-{uuid.uuid4().hex[:4]}.bak"
        try:
            shutil.copy2(path, backup_path)
            _log.error(
                "Corrupt JSON file %s backed up to %s (%s)",
                path.name,
                backup_path.name,
                type(exc).__name__ if isinstance(exc, BaseException) else str(exc),
            )
            self._prune_old_corrupt_backups(path)
            return backup_path
        except OSError as bak_exc:
            _log.error("Failed to back up corrupt file %s: %s", path.name, bak_exc)
            self._readonly_files.add(path)
            return None

    def _read_json_file_safe(self, path: Path, *, expected_type: type, label: str) -> tuple[bool, Any]:
        if not path.is_file():
            return False, _JSON_MISSING
        raw_text: str | None = None
        last_os_err: OSError | None = None
        for attempt in range(4):
            try:
                raw_text = path.read_text(encoding="utf-8-sig", errors="strict")
                last_os_err = None
                break
            except UnicodeDecodeError as exc:
                self._corrupt_files.add(path)
                self._backup_corrupt_file(path, exc)
                return False, _JSON_CORRUPT
            except OSError as exc:
                last_os_err = exc
                if not (isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33)):
                    break
                if attempt < 3:
                    time.sleep(0.015 * (attempt + 1))
        if last_os_err is not None or raw_text is None:
            self._readonly_files.add(path)
            _log.error("Read error on %s (%s); enabling read-only protection: %s", label, path.name, last_os_err)
            return False, _JSON_READ_ERROR
        try:
            parsed = json.loads(raw_text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._corrupt_files.add(path)
            self._backup_corrupt_file(path, exc)
            return False, _JSON_CORRUPT
        if not isinstance(parsed, expected_type):
            self._corrupt_files.add(path)
            self._backup_corrupt_file(path, f"unexpected_type:{type(parsed).__name__}")
            return False, _JSON_CORRUPT
        return True, parsed

    def _dir_newest_mtime_lstat(self, root: Path) -> float:
        try:
            newest = root.lstat().st_mtime
        except OSError:
            return time.time()
        if _is_link_or_junction(root):
            return newest
        stack: list[Path] = [root]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if st.st_mtime > newest:
                            newest = st.st_mtime
                        if not _is_link_or_junction(entry.path) and entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
            except OSError:
                continue
        return newest

    def _remove_dir_no_follow(self, target_dir: Path) -> None:
        if _is_link_or_junction(target_dir):
            try:
                _unlink_link_or_junction(target_dir)
            except OSError:
                pass
            return
        try:
            with os.scandir(target_dir) as it:
                for entry in it:
                    p = Path(entry.path)
                    try:
                        if _is_link_or_junction(p):
                            _unlink_link_or_junction(p)
                        elif not entry.is_dir(follow_symlinks=False):
                            unlink_file_with_retry(p, retries=6, base_delay=0.03, missing_ok=True, ignore_errors=True)
                        else:
                            self._remove_dir_no_follow(p)
                    except OSError:
                        pass
            for attempt in range(4):
                try:
                    target_dir.rmdir()
                    break
                except OSError as exc:
                    if not (isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33, 145)):
                        break
                    if attempt < 3:
                        time.sleep(0.03 * (attempt + 1))
        except OSError:
            pass

    def _iter_media_files_no_follow(self, root: Path) -> list[Path]:
        """Recursively collect regular files under `root`, strictly skipping symlinks and junctions."""
        out: list[Path] = []
        if _is_link_or_junction(root) or not root.is_dir():
            return out
        stack: list[Path] = [root]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        p = Path(entry.path)
                        if _is_link_or_junction(p):
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(p)
                            elif entry.is_file(follow_symlinks=False):
                                out.append(p)
                        except OSError:
                            continue
            except OSError:
                continue
        return out

    def _prune_stale_tmp_files(self, max_age_sec: float = 24 * 3600) -> int:
        now = time.time()
        removed = 0
        try:
            if _is_link_or_junction(self.tmp_dir) or not self.tmp_dir.is_dir():
                return 0
            for p in self.tmp_dir.iterdir():
                try:
                    st = p.lstat()
                except OSError:
                    continue
                if _is_link_or_junction(p):
                    if (now - st.st_mtime) > max_age_sec:
                        try:
                            _unlink_link_or_junction(p)
                            removed += 1
                        except OSError:
                            pass
                elif p.is_file():
                    if (now - st.st_mtime) > max_age_sec:
                        if unlink_file_with_retry(p, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True):
                            removed += 1
                elif p.is_dir():
                    if (now - self._dir_newest_mtime_lstat(p)) > max_age_sec:
                        self._remove_dir_no_follow(p)
                        removed += 1
        except OSError:
            pass
        return removed

    def _prune_stale_upload_files(self, max_age_sec: float = 24 * 3600) -> int:
        if self._readonly_files or self._corrupt_files:
            return 0
        now = time.time()
        removed = 0
        with self._lock:
            active_refs = self._collect_referenced_data_urls_locked()
            active_resolved = self._collect_referenced_resolved_paths_locked(active_refs)
        try:
            if _is_link_or_junction(self.uploads_dir) or not self.uploads_dir.is_dir():
                return 0
            for p in self.uploads_dir.iterdir():
                try:
                    st = p.lstat()
                except OSError:
                    continue
                if _is_link_or_junction(p) or not p.is_file():
                    continue
                rel_url = _normalize_ref_url(f"data/uploads/{p.name}")
                if rel_url in active_refs:
                    continue
                try:
                    if p.resolve() in active_resolved:
                        continue
                except OSError:
                    continue
                if (now - st.st_mtime) > max_age_sec:
                    if unlink_file_with_retry(p, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True):
                        removed += 1
        except OSError:
            pass
        return removed

    def _prune_stale_orphan_outputs(self, max_age_sec: float = 24 * 3600) -> int:
        """Protected recursive sweep for stale unreferenced files under `outputs/` and `captioned/`."""
        if self._readonly_files or self._corrupt_files:
            return 0
        with self._lock:
            try:
                active_refs = self._collect_referenced_data_urls_locked(fail_closed_on_provider_error=True)
            except Exception:
                return 0
            active_resolved = self._collect_referenced_resolved_paths_locked(active_refs)
        now = time.time()
        removed = 0
        for subdir_name, subdir_path in (("outputs", self.outputs_dir), ("captioned", self.captioned_dir)):
            try:
                if _is_link_or_junction(subdir_path) or not subdir_path.is_dir():
                    continue
                subdir_root = subdir_path.resolve()
                all_scanned = self._iter_media_files_no_follow(subdir_root)
                all_files: list[tuple[Path, os.stat_result]] = []
                candidates: list[tuple[Path, str]] = []
                json_sidecars: list[Path] = []
                for p in all_scanned:
                    try:
                        st = p.lstat()
                    except OSError:
                        continue
                    if _is_link_or_junction(p):
                        continue
                    suf = p.suffix.lower()
                    if subdir_name == "outputs" and suf == ".json":
                        json_sidecars.append(p)
                        continue
                    if suf not in ALLOWED_MEDIA_EXTS:
                        continue
                    all_files.append((p, st))
                    try:
                        rel_posix = p.relative_to(subdir_root).as_posix()
                    except ValueError:
                        continue
                    rel_url = _normalize_ref_url(f"data/{subdir_name}/{rel_posix}")
                    if rel_url in active_refs:
                        continue
                    try:
                        if p.resolve() in active_resolved:
                            continue
                    except OSError:
                        continue
                    if (now - st.st_mtime) > max_age_sec:
                        candidates.append((p, rel_posix))
                if candidates:
                    if (
                        len(candidates) > _ORPHAN_SWEEP_COUNT_FLOOR
                        and len(all_files) > 0
                        and (len(candidates) / float(len(all_files))) > _ORPHAN_SWEEP_RATIO_LIMIT
                    ):
                        _log.warning(
                            "Skipping orphan sweep on %s: %d/%d files look stale (>50%% safety guard)",
                            subdir_name,
                            len(candidates),
                            len(all_files),
                        )
                    else:
                        for cp, rel_posix in candidates:
                            try:
                                # Re-verify under lock before unlinking
                                with self._lock:
                                    live_refs = self._collect_referenced_data_urls_locked(fail_closed_on_provider_error=True)
                                    rel_check = _normalize_ref_url(f"data/{subdir_name}/{rel_posix}")
                                    if rel_check in live_refs:
                                        continue
                                    if _is_link_or_junction(cp):
                                        continue
                                    deleted = unlink_file_with_retry(
                                        cp,
                                        retries=6,
                                        base_delay=0.03,
                                        missing_ok=True,
                                        ignore_errors=True,
                                    )
                                    if not deleted:
                                        continue
                                    removed += 1
                                    if (
                                        subdir_name == "outputs"
                                        and cp.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
                                    ):
                                        sidecar = cp.with_suffix(".json")
                                        if not _is_link_or_junction(sidecar):
                                            unlink_file_with_retry(
                                                sidecar,
                                                retries=4,
                                                base_delay=0.02,
                                                missing_ok=True,
                                                ignore_errors=True,
                                            )
                            except Exception:
                                pass

                # Sweep orphaned `.json` sidecars in outputs/ whose companion image no longer exists (B-17)
                if subdir_name == "outputs" and json_sidecars:
                    for sc in json_sidecars:
                        try:
                            if _is_link_or_junction(sc) or not sc.is_file():
                                continue
                            st_sc = sc.lstat()
                            if (now - st_sc.st_mtime) <= max_age_sec:
                                continue
                            has_companion = any(
                                sc.with_suffix(img_ext).exists()
                                for img_ext in (".png", ".jpg", ".jpeg", ".webp")
                            )
                            if not has_companion:
                                if unlink_file_with_retry(
                                    sc,
                                    retries=4,
                                    base_delay=0.02,
                                    missing_ok=True,
                                    ignore_errors=True,
                                ):
                                    removed += 1
                        except OSError:
                            continue
            except OSError:
                continue
        return removed

    def _prune_stale_orphan_custom_chars(self, max_age_sec: float = 24 * 3600) -> int:
        """Sweep unreferenced custom_chars/<cid>/ directories older than grace window (B-05)."""
        if self._readonly_files or self._corrupt_files:
            return 0
        now = time.time()
        removed = 0
        with self._lock:
            try:
                active_refs = self._collect_referenced_data_urls_locked(fail_closed_on_provider_error=True)
            except Exception:
                return 0
            known_cids = {str(c.get("id") or "").strip() for c in self._custom_chars if isinstance(c, dict)}
        ref_cids: set[str] = set()
        for u in active_refs:
            parts = u.split("/")
            if len(parts) >= 3 and parts[0] == "data" and parts[1] == "custom_chars":
                ref_cids.add(parts[2])
        try:
            if _is_link_or_junction(self.custom_chars_dir) or not self.custom_chars_dir.is_dir():
                return 0
            for entry in self.custom_chars_dir.iterdir():
                if _is_link_or_junction(entry) or not entry.is_dir():
                    continue
                ename = entry.name
                ename_norm = ename.lower() if os.name == "nt" else ename
                if ename in known_cids or ename_norm in ref_cids:
                    continue
                if (now - self._dir_newest_mtime_lstat(entry)) <= max_age_sec:
                    continue
                with self._lock:
                    live_cids = {str(c.get("id") or "").strip() for c in self._custom_chars if isinstance(c, dict)}
                    if ename in live_cids:
                        continue
                    try:
                        live_refs = self._collect_referenced_data_urls_locked(fail_closed_on_provider_error=True)
                    except Exception:
                        continue
                    if any(
                        len(u.split("/")) >= 3 and u.split("/")[0] == "data" and u.split("/")[1] == "custom_chars" and u.split("/")[2] == ename_norm
                        for u in live_refs
                    ):
                        continue
                    self._remove_dir_no_follow(entry)
                    removed += 1
        except OSError:
            pass
        return removed

    def run_periodic_cleanup(self) -> dict[str, int]:
        """Run periodic maintenance (trash expiry, stale tmp/uploads, orphan outputs/sidecars/custom_chars)."""
        return {
            "expiredTrash": self.prune_expired_trash(),
            "staleTmp": self._prune_stale_tmp_files(),
            "staleUploads": self._prune_stale_upload_files(),
            "orphanOutputs": self._prune_stale_orphan_outputs(),
            "orphanCustomChars": self._prune_stale_orphan_custom_chars(),
        }

    def cleanup_tmp(self) -> dict[str, int]:
        """Clear non-active temporary files from `self.tmp_dir` immediately and return counts & freed bytes."""
        removed_count = 0
        freed_bytes = 0
        with self._lock:
            try:
                active_refs = self._collect_referenced_data_urls_locked(fail_closed_on_provider_error=True)
            except Exception:
                active_refs = set()
        try:
            if _is_link_or_junction(self.tmp_dir) or not self.tmp_dir.is_dir():
                return {"removedCount": 0, "freedBytes": 0}
            for p in list(self.tmp_dir.iterdir()):
                rel_url = _normalize_ref_url(f"data/tmp/{p.name}")
                if rel_url in active_refs:
                    continue
                if _is_link_or_junction(p):
                    try:
                        _unlink_link_or_junction(p)
                        removed_count += 1
                    except OSError:
                        pass
                elif p.is_file():
                    try:
                        sz = p.lstat().st_size
                    except OSError:
                        sz = 0
                    if unlink_file_with_retry(p, retries=2, base_delay=0.02, missing_ok=True, ignore_errors=True):
                        removed_count += 1
                        freed_bytes += sz
                elif p.is_dir():
                    dir_sz = self._dir_size_no_follow(p)
                    self._remove_dir_no_follow(p)
                    if not p.exists():
                        removed_count += 1
                        freed_bytes += dir_sz
        except OSError:
            pass
        return {"removedCount": removed_count, "freedBytes": freed_bytes}

    def empty_trash(self) -> dict[str, int]:
        """Permanently purge all trash items and return removed item count & freed bytes."""
        with self._lock:
            if not self._trash:
                return {"removedCount": 0, "freedBytes": 0}
            removed_count = len(self._trash)
            media_urls: list[str] = []
            for entry in self._trash:
                if not isinstance(entry, dict):
                    continue
                raw_mu = entry.get("mediaUrls")
                if isinstance(raw_mu, list):
                    media_urls.extend(str(u) for u in raw_mu if isinstance(u, str) and u.strip())
                raw_items = entry.get("items")
                if isinstance(raw_items, list):
                    media_urls.extend(self._collect_item_media_urls(raw_items))
            self._atomic_write_json(self._trash_file, [])
            self._trash = []
            freed_bytes = self._safe_unlink_data_urls_locked(media_urls)
            return {"removedCount": removed_count, "freedBytes": freed_bytes}

    def _read_bytes_with_retry(self, path: Path) -> bytes:
        last_err: OSError | None = None
        for attempt in range(6):
            try:
                return path.read_bytes()
            except OSError as exc:
                if not (isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33)):
                    raise
                last_err = exc
                if attempt < 5:
                    time.sleep(0.02 * (attempt + 1))
        assert last_err is not None
        raise last_err

    def _reload_sessions_and_trash_from_disk_locked(self) -> None:
        """Reload disk state when a pair-write rollback also failed, avoiding silent memory/disk divergence."""
        ok_s, loaded_s = self._read_json_file_safe(self._sessions_file, expected_type=list, label="sessions")
        if ok_s and isinstance(loaded_s, list):
            self._sessions = loaded_s
        ok_t, loaded_t = self._read_json_file_safe(self._trash_file, expected_type=list, label="trash")
        if ok_t and isinstance(loaded_t, list):
            self._trash = loaded_t

    def _atomic_write_pair_locked(
        self,
        first_path: Path,
        first_payload: Any,
        second_path: Path,
        second_payload: Any,
    ) -> None:
        """Write two JSON files with upfront space/read-only checks, locked-read retry & rollback."""
        for p in (first_path, second_path):
            if p in self._readonly_files:
                raise OSError(
                    f"文件 {p.name} 启动读取失败，已开启只读保护拒绝覆盖，请先检查文件权限或磁盘状态。"
                )
        first_bytes = json.dumps(first_payload, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
        second_bytes = json.dumps(second_payload, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
        needed_bytes = len(first_bytes) + len(second_bytes) + _MIN_WRITE_HEADROOM_BYTES
        _check_disk_space_available(
            first_path.parent,
            needed_bytes,
            message="磁盘空间不足，无法保存修改，请清理空间或更换作品库目录",
        )
        if second_path.parent != first_path.parent:
            _check_disk_space_available(
                second_path.parent,
                len(second_bytes) + _MIN_WRITE_HEADROOM_BYTES,
                message="磁盘空间不足，无法保存修改，请清理空间或更换作品库目录",
            )

        first_existed = first_path.is_file()
        first_backup: bytes | None = self._read_bytes_with_retry(first_path) if first_existed else None
        self._atomic_write_json(first_path, first_payload)
        try:
            self._atomic_write_json(second_path, second_payload)
        except Exception:
            try:
                if first_existed and first_backup is not None:
                    atomic_write_bytes(first_path, first_backup, fsync=True, retries=8)
                else:
                    unlink_file_with_retry(first_path, retries=6, base_delay=0.03, missing_ok=True, ignore_errors=False)
            except OSError as rb_exc:
                _log.error(
                    "Failed to roll back %s after pair write error (%s); reloading disk state to prevent divergence",
                    first_path.name,
                    rb_exc,
                )
                self._reload_sessions_and_trash_from_disk_locked()
            raise

    @staticmethod
    def _item_primary_media_identity(it: dict[str, Any]) -> str:
        for k in ("video", "image"):
            val = str(it.get(k) or "").strip()
            if val:
                return _normalize_ref_url(val)
        return ""

    def _reconcile_trash_with_sessions(self) -> None:
        """Drop duplicate trash entries whose work ID or media URL already exists live in sessions (B-29)."""
        if self._readonly_files or self._corrupt_files:
            return
        with self._lock:
            if not self._trash:
                return
            live_items_by_id: dict[str, list[dict[str, Any]]] = {}
            live_data_media_urls: set[str] = set()
            live_runs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
            for sess in self._sessions:
                if not isinstance(sess, dict):
                    continue
                sess_id = str(sess.get("id") or "")
                for run in sess.get("runs") or []:
                    if not isinstance(run, dict):
                        continue
                    run_id = str(run.get("id") or "")
                    if sess_id and run_id:
                        live_runs_by_key[(sess_id, run_id)] = run
                    for it in run.get("items") or []:
                        if not isinstance(it, dict):
                            continue
                        if it.get("id"):
                            live_items_by_id.setdefault(str(it["id"]), []).append(it)
                        pm = self._item_primary_media_identity(it)
                        if pm.startswith("data/"):
                            live_data_media_urls.add(pm)

            def _item_matches_live(it: dict[str, Any], pool_by_id: dict[str, list[dict[str, Any]]], pool_media: set[str]) -> bool:
                wid = str(it.get("id") or "").strip()
                pm = self._item_primary_media_identity(it)
                if wid and wid in pool_by_id:
                    for live_it in pool_by_id[wid]:
                        live_pm = self._item_primary_media_identity(live_it)
                        if (not pm and not live_pm) or (pm and pm == live_pm):
                            return True
                if pm.startswith("data/") and pm in pool_media:
                    return True
                return False

            kept: list[dict[str, Any]] = []
            dropped = 0
            for entry in self._trash:
                kind = str(entry.get("kind") or "work")
                if kind == "run":
                    run_id = str(entry.get("runId") or "")
                    sess_id = str(entry.get("sessionId") or "")
                    live_run = live_runs_by_key.get((sess_id, run_id))
                    items = [it for it in (entry.get("items") or []) if isinstance(it, dict)]
                    live_run_items = (
                        [li for li in (live_run.get("items") or []) if isinstance(li, dict)]
                        if live_run is not None
                        else []
                    )
                    run_by_id: dict[str, list[dict[str, Any]]] = {}
                    run_media: set[str] = set()
                    for li in live_run_items:
                        if li.get("id"):
                            run_by_id.setdefault(str(li["id"]), []).append(li)
                        lpm = self._item_primary_media_identity(li)
                        if lpm.startswith("data/"):
                            run_media.add(lpm)
                    if live_run is not None and (
                        (not items and not live_run_items)
                        or (items and all(_item_matches_live(it, run_by_id, run_media) for it in items))
                    ):
                        dropped += 1
                        continue
                    kept.append(entry)
                    continue
                if kind != "work":
                    kept.append(entry)
                    continue
                items = [it for it in (entry.get("items") or []) if isinstance(it, dict)]
                if items and all(_item_matches_live(it, live_items_by_id, live_data_media_urls) for it in items):
                    dropped += 1
                    continue
                kept.append(entry)
            if dropped:
                _log.warning("Reconciled %d duplicate trash entry/entries already present in sessions.json", dropped)
                try:
                    self._atomic_write_json(self._trash_file, kept)
                    self._trash = kept
                except OSError as exc:
                    _log.warning("Failed to persist reconciled trash.json: %s", exc)

    @staticmethod
    def _replace_with_retry(src: Path, dst: Path) -> None:
        replace_file_with_retry(src, dst, retries=8, base_delay=0.015)

    def _atomic_write_json(self, path: Path, payload: Any) -> None:
        if path in self._readonly_files:
            raise OSError(
                f"文件 {path.name} 启动读取失败，已开启只读保护拒绝覆盖，请先检查文件权限或磁盘状态。"
            )
        serialized = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
        atomic_write_bytes(path, serialized.encode("utf-8"), fsync=True, retries=8)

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
            "local_qil_runtime_dir",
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
            "video_backup_api_key",
            "ffmpeg_path",
            "dismissed_update_tag",
        ):
            if isinstance(raw.get(sk), str):
                out[sk] = raw[sk].strip()
        if out.get("dismissed_update_tag"):
            out["dismissed_update_tag"] = "".join(
                ch for ch in str(out["dismissed_update_tag"]) if ord(ch) >= 0x20 and ord(ch) != 0x7F
            )[:64]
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
            out["video_backup_api_key"] = ""
        if not out.get("video_model"):
            out["video_model"] = base.get("video_model", DEFAULT_VIDEO_MODEL)
        for hk in ("cloud_custom_headers", "video_custom_headers"):
            if hk in raw:
                out[hk] = _sanitize_custom_headers_setting(raw.get(hk), strict=False)
        for bk in ("cloud_custom_body", "video_custom_body"):
            if bk in raw:
                out[bk] = _sanitize_custom_body_setting(raw.get(bk), strict=False)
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
            "local_qil_runtime_dir": "",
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
            "cloud_backup_exact_url": False,
            "allow_private_cloud_relay": False,
            "cloud_api_key": "",
            "cloud_custom_headers": {},
            "cloud_custom_body": {},
            "video_provider": env_video_provider,
            "video_api_base": env_video_base,
            "video_backup_base": "",
            "video_model": env_video_model,
            "video_dialect": "auto",
            "video_auth_mode": "auto",
            "video_key_pool_mode": "client_rotate",
            "video_exact_url": False,
            "video_backup_exact_url": False,
            "video_api_key": "",
            "video_backup_api_key": "",
            "video_custom_headers": {},
            "video_custom_body": {},
            "ffmpeg_path": "",
            "onboarding_done": False,
            "composer_deck_collapsed": False,
            "dismissed_update_tag": "",
        }
        # Always register query secrets and env API keys even before settings.json exists (SRV-03)
        for ukey in ("cloud_api_base", "cloud_backup_base", "video_api_base", "video_backup_base"):
            _register_url_query_secrets(str(defaults.get(ukey) or ""))
        for env_k in ("NAIWA_CLOUD_API_KEY", "NAIWA_VIDEO_API_KEY"):
            env_secret = os.environ.get(env_k, "").strip()
            if env_secret:
                register_secret(env_secret)
        ok, saved = self._read_json_file_safe(self._settings_file, expected_type=dict, label="settings")
        if ok:
            loaded = self._sanitize_settings_dict(saved, defaults)
            for ukey in ("cloud_api_base", "cloud_backup_base", "video_api_base", "video_backup_base"):
                _register_url_query_secrets(str(loaded.get(ukey) or ""))
            for skey in ("cloud_api_key", "video_api_key", "video_backup_api_key"):
                if loaded.get(skey):
                    register_secret(str(loaded[skey]))
            return loaded
        return defaults

    def _persist_sanitized_partial_corrupt(self, path: Path, cleaned_payload: Any, reason: str) -> None:
        """Back up partial-corrupt JSON once and rewrite clean data so restarts don't loop .bak files (B-22)."""
        self._backup_corrupt_file(path, reason)
        if path in self._readonly_files:
            self._corrupt_files.add(path)
            return
        try:
            self._atomic_write_json(path, cleaned_payload)
            self._corrupt_files.discard(path)
        except OSError as exc:
            _log.warning("Failed to persist sanitized %s after backup: %s", path.name, exc)
            self._corrupt_files.add(path)
            self._readonly_files.add(path)

    def _load_or_init_custom_chars(self) -> list[dict[str, Any]]:
        ok, saved = self._read_json_file_safe(self._custom_chars_file, expected_type=list, label="custom_characters")
        if ok:
            valid: list[dict[str, Any]] = []
            had_corrupt = False
            for c in saved:
                if (
                    isinstance(c, dict)
                    and _is_valid_custom_char_id(c.get("id"))
                    and isinstance(c.get("name"), str)
                    and c["name"].strip()
                ):
                    c = dict(c)
                    c["id"] = c["id"].strip()
                    valid.append(c)
                else:
                    had_corrupt = True
            if had_corrupt:
                self._persist_sanitized_partial_corrupt(
                    self._custom_chars_file,
                    valid,
                    "malformed_custom_char_entries",
                )
            return valid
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

    def _load_or_init_sessions(self, *, seed_demo: bool = True) -> list[dict[str, Any]]:
        ok, saved = self._read_json_file_safe(self._sessions_file, expected_type=list, label="sessions")
        if ok:
            # Respect explicit empty array `[]` instead of overwriting with demo sessions (CS-VID-03)
            migrated = False
            had_corrupt = False
            cleaned_sessions: list[dict[str, Any]] = []
            for sess in saved:
                if not isinstance(sess, dict) or not isinstance(sess.get("id"), str) or not sess["id"].strip():
                    had_corrupt = True
                    continue
                if _migrate_legacy_session(sess):
                    migrated = True
                raw_runs = sess.get("runs")
                if not isinstance(raw_runs, list):
                    had_corrupt = True
                    raw_runs = []
                    sess["runs"] = []
                cleaned_runs: list[dict[str, Any]] = []
                for run in raw_runs:
                    if not isinstance(run, dict) or not isinstance(run.get("id"), str) or not run["id"].strip():
                        had_corrupt = True
                        continue
                    raw_items = run.get("items")
                    if not isinstance(raw_items, list):
                        had_corrupt = True
                        raw_items = []
                    cleaned_items: list[dict[str, Any]] = []
                    for item in raw_items:
                        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
                            had_corrupt = True
                            continue
                        if _migrate_legacy_caption_item(item):
                            migrated = True
                        cleaned_items.append(item)
                    run["items"] = cleaned_items
                    cleaned_runs.append(run)
                sess["runs"] = cleaned_runs
                raw_idx = sess.get("activeRunIndex", 0)
                if raw_idx is None:
                    sess["activeRunIndex"] = 0
                elif isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
                    sess["activeRunIndex"] = 0
                    had_corrupt = True
                elif cleaned_runs:
                    sess["activeRunIndex"] = max(0, min(raw_idx, len(cleaned_runs) - 1))
                else:
                    sess["activeRunIndex"] = 0
                cleaned_sessions.append(sess)
            if had_corrupt:
                self._persist_sanitized_partial_corrupt(
                    self._sessions_file,
                    cleaned_sessions,
                    "malformed_session_entries",
                )
            elif migrated:
                try:
                    self._atomic_write_json(self._sessions_file, cleaned_sessions)
                except OSError:
                    pass
            return cleaned_sessions
        if saved in (_JSON_READ_ERROR, _JSON_CORRUPT):
            # Never overwrite an unreadable or backed-up corrupt sessions.json with demo seeds
            return []
        if not seed_demo:
            return []
        seeded = self._seed_default_sessions()
        try:
            self._atomic_write_json(self._sessions_file, seeded)
        except OSError as exc:
            _log.warning("Failed to persist initial seeded sessions.json (read-only fallback): %s", exc)
            self._readonly_files.add(self._sessions_file)
        return seeded

    def _load_or_init_trash(self) -> list[dict[str, Any]]:
        ok, saved = self._read_json_file_safe(self._trash_file, expected_type=list, label="trash")
        if ok:
            valid: list[dict[str, Any]] = []
            had_corrupt = False
            for entry in saved:
                if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not entry["id"].strip():
                    had_corrupt = True
                    continue
                raw_items = entry.get("items")
                if raw_items is None:
                    entry["items"] = []
                elif not isinstance(raw_items, list):
                    entry["items"] = []
                    had_corrupt = True
                else:
                    clean_items = [it for it in raw_items if isinstance(it, dict)]
                    if len(clean_items) != len(raw_items):
                        had_corrupt = True
                    entry["items"] = clean_items
                raw_media = entry.get("mediaUrls")
                if raw_media is None:
                    entry["mediaUrls"] = []
                elif not isinstance(raw_media, list):
                    entry["mediaUrls"] = []
                    had_corrupt = True
                else:
                    clean_media = [u for u in raw_media if isinstance(u, str) and u.strip()]
                    if len(clean_media) != len(raw_media):
                        had_corrupt = True
                    entry["mediaUrls"] = clean_media
                valid.append(entry)
            if had_corrupt:
                self._persist_sanitized_partial_corrupt(
                    self._trash_file,
                    valid,
                    "malformed_trash_entries",
                )
            return valid
        return []

    def _iter_video_job_media_urls(self, job: dict[str, Any]) -> list[str]:
        urls: list[str] = []
        for k in (
            "source_img_url",
            "sourceImgUrl",
            "first_frame_url",
            "last_frame_url",
            "image",
            "video",
            "poster",
            "gif",
        ):
            val = job.get(k)
            if isinstance(val, str) and val.strip():
                urls.append(val)
        local_mp4 = job.get("local_mp4_path")
        if isinstance(local_mp4, str) and local_mp4.strip():
            clean_mp4 = local_mp4.strip().replace("\\", "/").lstrip("/")
            if clean_mp4.startswith("data/"):
                urls.append(clean_mp4)
            else:
                urls.append(f"data/outputs/{clean_mp4}")
        for lk in ("ref_img_urls", "ref_images"):
            lv = job.get(lk)
            if isinstance(lv, list):
                for entry in lv:
                    if isinstance(entry, str) and entry.strip():
                        urls.append(entry)
        return urls

    def set_extra_referenced_urls_provider(self, provider: Callable[[], set[str]] | None) -> None:
        self._extra_referenced_urls_provider = provider

    def _collect_referenced_data_urls_locked(self, *, fail_closed_on_provider_error: bool = False) -> set[str]:
        refs: set[str] = set()

        def _add(raw_u: Any) -> None:
            if isinstance(raw_u, str) and raw_u.strip():
                refs.add(_normalize_ref_url(raw_u))

        for sess in self._sessions:
            _add(sess.get("styleRefUrl"))
            for run in sess.get("runs") or []:
                if not isinstance(run, dict):
                    continue
                r_params = run.get("params")
                if isinstance(r_params, dict):
                    _add(r_params.get("styleRefUrl"))
                for item in run.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    for k in ITEM_MEDIA_URL_KEYS:
                        _add(item.get(k))
        for ch in self._custom_chars:
            if not isinstance(ch, dict):
                continue
            for k in ("sheet_path", "thumb_path", "sample_image"):
                _add(ch.get(k))
        for vjob in self._cloud_video_jobs:
            if isinstance(vjob, dict):
                for vu in self._iter_video_job_media_urls(vjob):
                    _add(vu)
        for entry in self._trash:
            if not isinstance(entry, dict):
                continue
            raw_mu = entry.get("mediaUrls")
            if isinstance(raw_mu, list):
                for mu in raw_mu:
                    _add(mu)
            ssnap = entry.get("sessionSnapshot")
            if isinstance(ssnap, dict):
                _add(ssnap.get("styleRefUrl"))
            rsnap = entry.get("runSnapshot")
            if isinstance(rsnap, dict) and isinstance(rsnap.get("params"), dict):
                _add(rsnap["params"].get("styleRefUrl"))
            raw_items = entry.get("items")
            if isinstance(raw_items, list):
                for item in raw_items:
                    if isinstance(item, dict):
                        for k in ITEM_MEDIA_URL_KEYS:
                            _add(item.get(k))
        provider = self._extra_referenced_urls_provider
        if callable(provider):
            try:
                for eu in provider() or ():
                    _add(eu)
            except Exception as exc:
                _log.warning("extra_referenced_urls_provider failed: %s", exc)
                if fail_closed_on_provider_error:
                    raise
        return refs

    def _collect_referenced_resolved_paths_locked(self, active_refs: set[str] | None = None) -> set[Path]:
        resolved: set[Path] = set()
        refs = active_refs if active_refs is not None else self._collect_referenced_data_urls_locked()
        for norm_u in refs:
            if not norm_u.startswith("data/"):
                continue
            p = self.resolve_media_url(norm_u)
            if p is not None:
                try:
                    resolved.add(p.resolve())
                except OSError:
                    pass
        return resolved

    def _raw_data_path_no_follow(self, raw_url: str) -> Path | None:
        clean = urllib.parse.unquote(str(raw_url or "")).strip().replace("\\", "/").lstrip("/")
        parts = clean.split("/")
        if (
            not clean
            or ".." in parts
            or "\x00" in clean
            or ":" in clean
            or not clean.startswith("data/")
            or len(parts) < 3
            or parts[1] not in self.media_roots
        ):
            return None
        subdir_raw = self.media_roots[parts[1]]
        if _is_link_or_junction(subdir_raw):
            return None
        try:
            subdir_root = subdir_raw.resolve()
        except OSError:
            return None
        rel_parts = parts[2:]
        cur = subdir_root
        for seg in rel_parts[:-1]:
            if not seg or seg == ".":
                continue
            cur = cur / seg
            if _is_link_or_junction(cur):
                return None
        candidate = cur / rel_parts[-1]
        if candidate.suffix.lower() not in ALLOWED_MEDIA_EXTS:
            return None
        try:
            # Ensure parent chain stays lexically under media_roots[subdir]
            abs_parent = candidate.parent.resolve()
            if not abs_parent.is_relative_to(subdir_root):
                return None
        except OSError:
            return None
        return candidate

    def _safe_unlink_data_urls_locked(self, urls: list[str]) -> int:
        if not urls:
            return 0
        try:
            active_refs = self._collect_referenced_data_urls_locked(fail_closed_on_provider_error=True)
        except Exception:
            _log.warning("Skipping media unlink because active-job reference provider raised an error")
            return 0
        active_resolved = self._collect_referenced_resolved_paths_locked(active_refs)
        outputs_root = self.outputs_dir.resolve()
        freed_bytes = 0
        for raw_url in set(urls):
            clean = _normalize_ref_url(raw_url)
            if not clean.startswith("data/") or clean in active_refs:
                continue
            parts = clean.split("/")
            if len(parts) < 3 or parts[1] not in self.media_roots:
                continue
            try:
                subdir_root = self.media_roots[parts[1]].resolve()
            except OSError:
                continue
            raw_target = self._raw_data_path_no_follow(raw_url)
            if raw_target is None:
                continue
            try:
                st = raw_target.lstat()
            except OSError:
                continue
            # Never follow symlinks or NTFS junctions when unlinking; remove only the link itself (CS-VID-05)
            if _is_link_or_junction(raw_target):
                try:
                    _unlink_link_or_junction(raw_target)
                except OSError:
                    pass
                continue
            try:
                resolved = raw_target.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(subdir_root) or resolved in active_resolved:
                continue
            deleted = unlink_file_with_retry(
                raw_target,
                retries=6,
                base_delay=0.03,
                missing_ok=True,
                ignore_errors=True,
            )
            if not deleted:
                # Never delete companion .json sidecar if primary media unlink failed (B-05)
                continue
            freed_bytes += int(st.st_size)
            if (
                resolved.is_relative_to(outputs_root)
                and raw_target.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
            ):
                sidecar = raw_target.with_suffix(".json")
                try:
                    if sidecar.exists() and not _is_link_or_junction(sidecar):
                        sc_sz = sidecar.lstat().st_size
                        if unlink_file_with_retry(
                            sidecar,
                            retries=4,
                            base_delay=0.02,
                            missing_ok=True,
                            ignore_errors=True,
                        ):
                            freed_bytes += int(sc_sz)
                except OSError:
                    pass
        return freed_bytes

    def _reanchor_managed_ffmpeg_path(self, raw_path: str) -> str:
        """Resolve portable/managed FFmpeg paths cleanly when works_dir moves or USB changes drive letter (B-20)."""
        clean = strip_path_quotes(raw_path)
        if not clean:
            return ""
        is_win_abs = len(clean) >= 3 and clean[0].isalpha() and clean[1] == ":" and clean[2] in ("\\", "/")
        p = Path(clean)
        if not p.is_absolute() and not is_win_abs:
            cand = (self.state_dir / p).resolve()
            if cand.is_file():
                return str(cand)
            cand_legacy = (self.data_dir / p).resolve()
            if cand_legacy.is_file():
                return str(cand_legacy)
        else:
            try:
                if p.is_file():
                    return clean
            except OSError:
                pass
        # Auto-reanchor managed `<old_root>/tools/ffmpeg/<exe>` into current `state_dir/tools/ffmpeg/`
        segs = [seg for seg in clean.replace("\\", "/").split("/") if seg]
        segs_low = [seg.lower() for seg in segs]
        if len(segs_low) >= 3 and segs_low[-3] == "tools" and segs_low[-2] == "ffmpeg":
            exe_name = segs[-1]
            exe_candidates = [exe_name]
            if exe_name.lower() == "ffmpeg.exe":
                exe_candidates.append("ffmpeg")
            elif exe_name.lower() == "ffmpeg":
                exe_candidates.append("ffmpeg.exe")
            for root in (self.state_dir, self.data_dir):
                for cname in exe_candidates:
                    cand = root / "tools" / "ffmpeg" / cname
                    try:
                        if cand.is_file():
                            return str(cand.resolve())
                    except OSError:
                        continue
        return clean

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
            if not eff.get("cloud_api_key") and _same_cloud_credential_scope(norm_exp_c, norm_cur_c):
                eff["cloud_api_key"] = os.environ.get("NAIWA_CLOUD_API_KEY", "").strip()
            if not eff.get("local_qil_path"):
                eff["local_qil_path"] = os.environ.get("NAIWA_QIL_PATH", "").strip()
            if not eff.get("local_sdcpp_path"):
                eff["local_sdcpp_path"] = os.environ.get("NAIWA_SDCPP_PATH", "").strip()
            if not eff.get("local_sdcpp_models_dir"):
                eff["local_sdcpp_models_dir"] = os.environ.get("NAIWA_SDCPP_MODELS_DIR", "").strip()
            if not eff.get("local_sdcpp_backend"):
                eff["local_sdcpp_backend"] = os.environ.get("NAIWA_SDCPP_BACKEND", "").strip()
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
            if not eff.get("video_api_key") and _same_cloud_credential_scope(norm_exp_v, norm_cur_v):
                eff["video_api_key"] = os.environ.get("NAIWA_VIDEO_API_KEY", "").strip()
            if eff.get("ffmpeg_path"):
                eff["ffmpeg_path"] = self._reanchor_managed_ffmpeg_path(str(eff["ffmpeg_path"]))
            else:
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
            raw_vbkey = str(pub.pop("video_backup_api_key", "") or "")
            pub["video_backup_api_key_masked"] = mask_secret(raw_vbkey)
            pub["video_backup_api_key_set"] = bool(raw_vbkey.strip())
            # Expose raw persisted paths separately from env fallback AND explicit *_from_env flags (W-14)
            saved_qil = str(self._settings.get("local_qil_path") or "")
            saved_sdcpp = str(self._settings.get("local_sdcpp_path") or "")
            saved_models = str(self._settings.get("local_sdcpp_models_dir") or "")
            saved_ff = self._reanchor_managed_ffmpeg_path(str(self._settings.get("ffmpeg_path") or ""))
            pub["saved_local_qil_path"] = saved_qil
            pub["saved_local_qil_runtime_dir"] = str(self._settings.get("local_qil_runtime_dir") or "")
            pub["saved_local_sdcpp_path"] = saved_sdcpp
            pub["saved_local_sdcpp_models_dir"] = saved_models
            pub["saved_ffmpeg_path"] = saved_ff
            pub["local_qil_path_from_env"] = bool(str(pub.get("local_qil_path") or "").strip() and not saved_qil.strip())
            pub["local_sdcpp_path_from_env"] = bool(str(pub.get("local_sdcpp_path") or "").strip() and not saved_sdcpp.strip())
            pub["local_sdcpp_models_dir_from_env"] = bool(
                str(pub.get("local_sdcpp_models_dir") or "").strip() and not saved_models.strip()
            )
            pub["ffmpeg_path_from_env"] = bool(str(pub.get("ffmpeg_path") or "").strip() and not saved_ff.strip())
            for ukey in ("cloud_api_base", "cloud_backup_base", "video_api_base", "video_backup_base"):
                pub[ukey] = _mask_url_secret_query(str(pub.get(ukey) or ""))
            for dk in ("cloud_custom_headers", "cloud_custom_body", "video_custom_headers", "video_custom_body"):
                pub[dk] = copy.deepcopy(pub.get(dk) if isinstance(pub.get(dk), dict) else {})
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
            "local_backend_mode", "local_qil_path", "local_qil_runtime_dir",
            "local_sdcpp_path", "local_sdcpp_models_dir",
            "local_sdcpp_vram_gb", "local_endpoint",
            "cloud_api_base", "cloud_backup_base", "cloud_model",
            "cloud_protocol", "cloud_auth_mode", "cloud_key_pool_mode",
            "cloud_exact_url", "cloud_backup_exact_url",
            "cloud_custom_headers", "cloud_custom_body",
            "allow_private_cloud_relay", "cloud_api_key", "clear_cloud_api_key",
            "video_provider", "video_api_base", "video_backup_base", "video_model",
            "video_dialect", "video_auth_mode", "video_key_pool_mode",
            "video_exact_url", "video_backup_exact_url",
            "video_custom_headers", "video_custom_body",
            "video_api_key", "clear_video_api_key",
            "video_backup_api_key", "clear_video_backup_api_key",
            "ffmpeg_path", "onboarding_done", "update_check_enabled",
            "composer_deck_collapsed", "dismissed_update_tag",
        }
        with self._lock:
            from app.cloud_import import sanitize_api_key

            def _is_fresh_key(raw_val: Any) -> bool:
                if not isinstance(raw_val, str) or not raw_val.strip() or _is_masked_secret_placeholder(raw_val):
                    return False
                cleaned_val = sanitize_api_key(raw_val)["key"]
                return bool(cleaned_val) and not _is_masked_secret_placeholder(cleaned_val)

            # Validate EVERYTHING on an isolated copy before committing to memory or disk
            cand = dict(self._settings)
            new_key = patch.get("cloud_api_key")
            has_fresh_key = _is_fresh_key(new_key)
            new_vkey = patch.get("video_api_key")
            has_fresh_vkey = _is_fresh_key(new_vkey)
            new_vbkey = patch.get("video_backup_api_key")
            has_fresh_vbkey = _is_fresh_key(new_vbkey)

            if "allow_private_cloud_relay" in patch:
                if not isinstance(patch["allow_private_cloud_relay"], bool):
                    raise ValueError("设置项 allow_private_cloud_relay 必须是布尔开关")
                cand["allow_private_cloud_relay"] = patch["allow_private_cloud_relay"]
            eff_allow_lan = bool(cand.get("allow_private_cloud_relay"))
            forced_cloud_exact = False
            forced_cloud_backup_exact = False
            forced_video_exact = False
            forced_video_backup_exact = False
            cloud_scope_changed = False
            video_scope_changed = False
            prev_cloud_backup = str(self._settings.get("cloud_backup_base") or "")
            prev_video_backup = str(self._settings.get("video_backup_base") or "")
            prev_cloud_headers = copy.deepcopy(self._settings.get("cloud_custom_headers") or {})
            prev_video_headers = copy.deepcopy(self._settings.get("video_custom_headers") or {})

            if "cloud_api_base" in patch:
                if not isinstance(patch["cloud_api_base"], str):
                    raise ValueError("云端接口地址必须是字符串")
                raw_cb = patch["cloud_api_base"]
                has_sharp_cb = raw_cb.strip().endswith("#") and raw_cb.strip() != "#"
                if has_sharp_cb:
                    forced_cloud_exact = True
                    cand["cloud_exact_url"] = True
                validated_base = _validate_cloud_base_url(
                    raw_cb,
                    allow_private_lan=eff_allow_lan,
                    allow_query=True,
                )
                prev_cb = str(cand.get("cloud_api_base", ""))
                validated_base = _restore_masked_url_query_secrets(validated_base, prev_cb)
                # CS-PROV-01: clear sticky exact_url when switching to a non-# URL unless explicitly set True
                if not has_sharp_cb and validated_base != prev_cb and patch.get("cloud_exact_url") is not True:
                    cand["cloud_exact_url"] = False
                if validated_base != prev_cb and not _same_cloud_credential_scope(prev_cb, validated_base):
                    cloud_scope_changed = True
                    if not has_fresh_key:
                        cand["cloud_api_key"] = ""
                    if "cloud_backup_base" not in patch:
                        cand["cloud_backup_base"] = ""
                        cand["cloud_backup_exact_url"] = False
                    if "cloud_custom_headers" not in patch:
                        cand["cloud_custom_headers"] = {}
                cand["cloud_api_base"] = validated_base

            if "cloud_backup_base" in patch:
                if not isinstance(patch["cloud_backup_base"], str):
                    raise ValueError("云端备用接口地址必须是字符串")
                raw_cb_bk = patch["cloud_backup_base"]
                has_sharp_cb_bk = raw_cb_bk.strip().endswith("#") and raw_cb_bk.strip() != "#"
                validated_bk = _validate_cloud_base_url(
                    raw_cb_bk,
                    allow_private_lan=eff_allow_lan,
                    allow_query=True,
                )
                if validated_bk:
                    validated_bk = _restore_masked_url_query_secrets(validated_bk, prev_cloud_backup)
                # UI-01: backend guard clears stale backup URL echoed back on primary host switch
                if (
                    cloud_scope_changed
                    and prev_cloud_backup
                    and validated_bk
                    and (
                        validated_bk == prev_cloud_backup
                        or _mask_url_secret_query(validated_bk) == _mask_url_secret_query(prev_cloud_backup)
                    )
                ):
                    cand["cloud_backup_base"] = ""
                    cand["cloud_backup_exact_url"] = False
                else:
                    if has_sharp_cb_bk:
                        forced_cloud_backup_exact = True
                        cand["cloud_backup_exact_url"] = True
                    elif (
                        (not validated_bk or validated_bk != prev_cloud_backup)
                        and patch.get("cloud_backup_exact_url") is not True
                    ):
                        cand["cloud_backup_exact_url"] = False
                    cand["cloud_backup_base"] = validated_bk

            if patch.get("clear_cloud_api_key") is True:
                if has_fresh_key:
                    raise ValueError("不能同时清空并设置新的云端 API Key")
                cand["cloud_api_key"] = ""

            if "video_api_base" in patch:
                if not isinstance(patch["video_api_base"], str):
                    raise ValueError("视频接口地址必须是字符串")
                raw_vb = patch["video_api_base"]
                has_sharp_vb = raw_vb.strip().endswith("#") and raw_vb.strip() != "#"
                if has_sharp_vb:
                    forced_video_exact = True
                    cand["video_exact_url"] = True
                validated_vbase = _validate_cloud_base_url(
                    raw_vb,
                    allow_private_lan=eff_allow_lan,
                    allow_query=True,
                )
                prev_vb = str(cand.get("video_api_base", ""))
                validated_vbase = _restore_masked_url_query_secrets(validated_vbase, prev_vb)
                if not has_sharp_vb and validated_vbase != prev_vb and patch.get("video_exact_url") is not True:
                    cand["video_exact_url"] = False
                if validated_vbase != prev_vb and not _same_cloud_credential_scope(prev_vb, validated_vbase):
                    video_scope_changed = True
                    if not has_fresh_vkey:
                        cand["video_api_key"] = ""
                    if "video_backup_base" not in patch:
                        cand["video_backup_base"] = ""
                        cand["video_backup_exact_url"] = False
                        if not has_fresh_vbkey:
                            cand["video_backup_api_key"] = ""
                    if "video_custom_headers" not in patch:
                        cand["video_custom_headers"] = {}
                cand["video_api_base"] = validated_vbase

            if "video_backup_base" in patch:
                if not isinstance(patch["video_backup_base"], str):
                    raise ValueError("视频备用接口地址必须是字符串")
                raw_vb_bk = patch["video_backup_base"]
                has_sharp_vb_bk = raw_vb_bk.strip().endswith("#") and raw_vb_bk.strip() != "#"
                validated_vb_bk = _validate_cloud_base_url(
                    raw_vb_bk,
                    allow_private_lan=eff_allow_lan,
                    allow_query=True,
                )
                if validated_vb_bk:
                    validated_vb_bk = _restore_masked_url_query_secrets(validated_vb_bk, prev_video_backup)
                if (
                    video_scope_changed
                    and prev_video_backup
                    and validated_vb_bk
                    and (
                        validated_vb_bk == prev_video_backup
                        or _mask_url_secret_query(validated_vb_bk) == _mask_url_secret_query(prev_video_backup)
                    )
                ):
                    cand["video_backup_base"] = ""
                    cand["video_backup_exact_url"] = False
                    if not has_fresh_vbkey:
                        cand["video_backup_api_key"] = ""
                else:
                    if has_sharp_vb_bk:
                        forced_video_backup_exact = True
                        cand["video_backup_exact_url"] = True
                    elif (
                        (not validated_vb_bk or validated_vb_bk != prev_video_backup)
                        and patch.get("video_backup_exact_url") is not True
                    ):
                        cand["video_backup_exact_url"] = False
                    if (
                        validated_vb_bk != prev_video_backup
                        and not _same_cloud_credential_scope(prev_video_backup, validated_vb_bk)
                        and not has_fresh_vbkey
                    ):
                        cand["video_backup_api_key"] = ""
                    cand["video_backup_base"] = validated_vb_bk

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

            if patch.get("clear_video_backup_api_key") is True:
                if has_fresh_vbkey:
                    raise ValueError("不能同时清空并设置新的备用视频 API Key")
                cand["video_backup_api_key"] = ""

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
                    try:
                        resolved_ff = Path(fpath).resolve()
                        managed_ff_dir = (self.state_dir / "tools" / "ffmpeg").resolve()
                        if is_portable_mode() and resolved_ff.is_relative_to(managed_ff_dir):
                            fpath = resolved_ff.relative_to(self.state_dir.resolve()).as_posix()
                    except OSError:
                        pass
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

            if "local_qil_runtime_dir" in patch:
                if not isinstance(patch["local_qil_runtime_dir"], str):
                    raise ValueError("本地千问运行环境目录必须是字符串")
                from app.setup_manager import describe_models_dir_error, normalize_qil_path_input

                rdir = normalize_qil_path_input(patch["local_qil_runtime_dir"])
                if rdir:
                    err_msg = describe_models_dir_error(rdir)
                    if err_msg:
                        raise ValueError(err_msg)
                cand["local_qil_runtime_dir"] = rdir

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

            if "dismissed_update_tag" in patch:
                if not isinstance(patch["dismissed_update_tag"], str):
                    raise ValueError("已忽略更新版本号必须是字符串")
                clean_tag = "".join(
                    ch for ch in patch["dismissed_update_tag"].strip() if ord(ch) >= 0x20 and ord(ch) != 0x7F
                )[:64]
                cand["dismissed_update_tag"] = clean_tag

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
                    "local_qil_runtime_dir",
                    "local_sdcpp_path",
                    "local_sdcpp_models_dir",
                    "dismissed_update_tag",
                    "local_endpoint",
                    "clear_cloud_api_key",
                    "clear_video_api_key",
                    "clear_video_backup_api_key",
                    "allow_private_cloud_relay",
                ):
                    continue
                if k == "cloud_api_key":
                    if not isinstance(v, str):
                        raise ValueError("API Key 必须是字符串")
                    from app.cloud_import import sanitize_api_key

                    if _is_masked_secret_placeholder(v):
                        continue
                    # Empty string preserves existing key unless clear_cloud_api_key=True was explicitly sent
                    if not v.strip():
                        continue
                    san_k = sanitize_api_key(v)
                    cleaned_k = san_k["key"]
                    if not san_k["valid"]:
                        raise ValueError("API Key 包含非法、空格或非英文字符，请检查是否误粘了中文提示或多余空格")
                    if not cleaned_k or _is_masked_secret_placeholder(cleaned_k):
                        continue
                    if len(cleaned_k) > 4096:
                        raise ValueError("API Key 长度超出安全上限（4096 字符）")
                    cand["cloud_api_key"] = cleaned_k
                elif k == "video_api_key":
                    if not isinstance(v, str):
                        raise ValueError("视频 API Key 必须是字符串")
                    from app.cloud_import import sanitize_api_key

                    if _is_masked_secret_placeholder(v):
                        continue
                    if not v.strip():
                        continue
                    san_vk = sanitize_api_key(v)
                    cleaned_vk = san_vk["key"]
                    if not san_vk["valid"]:
                        raise ValueError("视频 API Key 包含非法、空格或非英文字符，请检查是否误粘了中文提示或多余空格")
                    if not cleaned_vk or _is_masked_secret_placeholder(cleaned_vk):
                        continue
                    if len(cleaned_vk) > 4096:
                        raise ValueError("视频 API Key 长度超出安全上限（4096 字符）")
                    cand["video_api_key"] = cleaned_vk
                elif k == "video_backup_api_key":
                    if not isinstance(v, str):
                        raise ValueError("备用视频 API Key 必须是字符串")
                    from app.cloud_import import sanitize_api_key

                    if _is_masked_secret_placeholder(v):
                        continue
                    if not v.strip():
                        continue
                    san_vbk = sanitize_api_key(v)
                    cleaned_vbk = san_vbk["key"]
                    if not san_vbk["valid"]:
                        raise ValueError("备用视频 API Key 包含非法、空格或非英文字符，请检查是否误粘了中文提示或多余空格")
                    if not cleaned_vbk or _is_masked_secret_placeholder(cleaned_vbk):
                        continue
                    if len(cleaned_vbk) > 4096:
                        raise ValueError("备用视频 API Key 长度超出安全上限（4096 字符）")
                    cand["video_backup_api_key"] = cleaned_vbk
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
                elif k in ("cloud_custom_headers", "video_custom_headers"):
                    cleaned_hdrs = _sanitize_custom_headers_setting(v, strict=True)
                    if k == "cloud_custom_headers" and cloud_scope_changed and prev_cloud_headers and cleaned_hdrs == prev_cloud_headers:
                        cand[k] = {}
                    elif k == "video_custom_headers" and video_scope_changed and prev_video_headers and cleaned_hdrs == prev_video_headers:
                        cand[k] = {}
                    else:
                        cand[k] = cleaned_hdrs
                elif k in ("cloud_custom_body", "video_custom_body"):
                    cand[k] = _sanitize_custom_body_setting(v, strict=True)
                elif k in BOOL_SETTING_KEYS:
                    if not isinstance(v, bool):
                        raise ValueError(f"设置项 {k} 必须是布尔开关")
                    if k == "cloud_exact_url" and forced_cloud_exact:
                        cand[k] = True
                    elif k == "cloud_backup_exact_url" and forced_cloud_backup_exact:
                        cand[k] = True
                    elif k == "video_exact_url" and forced_video_exact:
                        cand[k] = True
                    elif k == "video_backup_exact_url" and forced_video_backup_exact:
                        cand[k] = True
                    elif (
                        (k == "cloud_backup_exact_url" and cloud_scope_changed and not cand.get("cloud_backup_base"))
                        or (k == "video_backup_exact_url" and video_scope_changed and not cand.get("video_backup_base"))
                    ):
                        cand[k] = False
                    else:
                        cand[k] = v

            self._atomic_write_json(self._settings_file, cand)
            self._settings = cand
            if cand.get("cloud_api_key"):
                register_secret(str(cand["cloud_api_key"]))
            if cand.get("video_api_key"):
                register_secret(str(cand["video_api_key"]))
            if cand.get("video_backup_api_key"):
                register_secret(str(cand["video_backup_api_key"]))
            for ukey in ("cloud_api_base", "cloud_backup_base", "video_api_base", "video_backup_base"):
                _register_url_query_secrets(str(cand.get(ukey) or ""))
            return self.get_public_settings()

    # ---- Persisted Cloud Video Jobs (crash/restart resume) ----
    def _quarantine_video_job_records(self, bad_records: list[Any]) -> None:
        if not bad_records:
            return
        try:
            existing: list[Any] = []
            if self._cloud_video_jobs_quarantine_file.is_file():
                ok, loaded = self._read_json_file_safe(
                    self._cloud_video_jobs_quarantine_file,
                    expected_type=list,
                    label="cloud_video_jobs_quarantine",
                )
                if ok:
                    existing = loaded
            ts = time.time()
            for br in bad_records:
                existing.append({"quarantined_at": ts, "record": br})
            self._atomic_write_json(self._cloud_video_jobs_quarantine_file, existing[-200:])
        except (OSError, ValueError) as exc:
            _log.warning("Failed to quarantine malformed cloud video job records: %s", exc)

    def _load_cloud_video_jobs(self) -> list[dict[str, Any]]:
        ok, saved = self._read_json_file_safe(
            self._cloud_video_jobs_file,
            expected_type=list,
            label="cloud_video_jobs",
        )
        if not ok:
            return []
        valid: list[dict[str, Any]] = []
        bad: list[Any] = []
        seen_tids: set[tuple[str, str, str]] = set()
        for entry in saved:
            if not isinstance(entry, dict) or not str(entry.get("job_id") or "").strip():
                bad.append(entry)
                continue
            tid = str(entry.get("task_id") or entry.get("remote_task_id") or "").strip()
            if tid:
                tkey = (
                    str(entry.get("provider") or "").strip().lower(),
                    str(entry.get("api_base") or "").strip().rstrip("/").lower(),
                    tid,
                )
                if tkey in seen_tids:
                    _log.warning("Skipping duplicate cloud video recovery entry for task_id=%s", tid)
                    continue
                seen_tids.add(tkey)
            valid.append(entry)
        if bad:
            _log.warning("Quarantining %d malformed record(s) from cloud_video_jobs.json", len(bad))
            self._quarantine_video_job_records(bad)
            try:
                self._atomic_write_json(self._cloud_video_jobs_file, valid)
            except OSError as exc:
                _log.warning("Failed to rewrite cleaned cloud_video_jobs.json: %s", exc)
        return valid

    def list_cloud_video_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._cloud_video_jobs)

    def save_cloud_video_job(self, record: dict[str, Any]) -> None:
        if not isinstance(record, dict) or not record.get("job_id"):
            return
        with self._lock:
            jid = str(record["job_id"])
            tid = str(record.get("task_id") or record.get("remote_task_id") or "").strip()
            prov = str(record.get("provider") or "").strip().lower()
            base = str(record.get("api_base") or "").strip().rstrip("/").lower()
            next_list: list[dict[str, Any]] = []
            for r in self._cloud_video_jobs:
                if str(r.get("job_id")) == jid:
                    continue
                if tid:
                    r_tid = str(r.get("task_id") or r.get("remote_task_id") or "").strip()
                    r_prov = str(r.get("provider") or "").strip().lower()
                    r_base = str(r.get("api_base") or "").strip().rstrip("/").lower()
                    if r_tid == tid and r_prov == prov and r_base == base:
                        continue
                next_list.append(r)
            next_list.append(copy.deepcopy(record))
            try:
                self._atomic_write_json(self._cloud_video_jobs_file, next_list)
            except (OSError, ValueError) as exc:
                if tid and tid not in str(exc):
                    raise type(exc)(f"{exc}（远端任务编号：{tid}）") from exc
                raise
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

    def ensure_custom_character_name_available(self, name: str) -> None:
        clean_raw = str(name or "").strip()
        clean_key = clean_raw.casefold()
        for v in self.presets.variants:
            if str(v.get("name") or "").strip().casefold() == clean_key:
                raise ValueError(f"角色名「{clean_raw}」与内置角色重名，请换一个名字")
        with self._lock:
            for c in self._custom_chars:
                if str(c.get("name") or "").strip().casefold() == clean_key:
                    raise ValueError(f"角色名「{clean_raw}」已存在，请换一个名字")

    def save_custom_character(
        self,
        name: str,
        trait: str,
        base_char_id: str,
        preview_sheet_path: Path,
    ) -> dict[str, Any]:
        # Validate base_char_id and name uniqueness BEFORE creating files so invalid inputs leave zero orphan directories
        base_char = self.presets.get_variant(base_char_id, strict=True)
        self.ensure_custom_character_name_available(name)
        cid = f"custom_{uuid.uuid4().hex[:10]}"
        cdir = self.custom_chars_dir / cid
        cdir.mkdir(parents=True, exist_ok=True)
        try:
            sheet_dst = cdir / "sheet.png"
            thumb_dst = cdir / "front.png"
            try:
                with Image.open(preview_sheet_path) as im:
                    img_rgb = _composite_to_white_rgb(im)
            except (UnidentifiedImageError, Image.DecompressionBombError) as img_exc:
                raise ValueError("角色三视图预览文件已损坏或不是有效图片，请重新生成预览") from img_exc
            _check_disk_space_available(
                cdir,
                _MIN_WRITE_HEADROOM_BYTES,
                message="磁盘空间不足，无法保存自创角色，请清理空间或更换作品库目录",
            )
            _save_pil_png_atomic(img_rgb, sheet_dst)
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
                self.ensure_custom_character_name_available(name)
                next_list = [*self._custom_chars, record]
                self._atomic_write_json(self._custom_chars_file, next_list)
                self._custom_chars = next_list
        except Exception:
            self._remove_dir_no_follow(cdir)
            raise
        # Clean up consumed preview file in tmp_dir
        try:
            if preview_sheet_path.resolve().is_relative_to(self.tmp_dir.resolve()):
                unlink_file_with_retry(
                    preview_sheet_path,
                    retries=6,
                    base_delay=0.03,
                    missing_ok=True,
                    ignore_errors=True,
                )
        except OSError:
            pass
        return record

    def delete_custom_character(self, char_id: str) -> bool:
        if not _is_valid_custom_char_id(char_id):
            return False
        cid_clean = char_id.strip()
        with self._lock:
            idx = next((i for i, c in enumerate(self._custom_chars) if c["id"] == cid_clean), -1)
            if idx < 0:
                return False
            deleted_name = str(self._custom_chars[idx].get("name") or "").strip()
            next_list = [c for c in self._custom_chars if c["id"] != cid_clean]
            self._atomic_write_json(self._custom_chars_file, next_list)
            self._custom_chars = next_list

            # Preserve `charName` snapshot on existing works/trash referencing this deleted custom char (B-21)
            if deleted_name:
                sess_changed = False
                cand_sessions = copy.deepcopy(self._sessions)
                for sess in cand_sessions:
                    for run in sess.get("runs") or []:
                        for it in run.get("items") or []:
                            if isinstance(it, dict) and str(it.get("charId") or "") == cid_clean and not str(it.get("charName") or "").strip():
                                it["charName"] = deleted_name
                                sess_changed = True
                if sess_changed:
                    try:
                        self._atomic_write_json(self._sessions_file, cand_sessions)
                        self._sessions = cand_sessions
                    except OSError as exc:
                        _log.warning("Failed to stamp charName snapshot onto sessions.json: %s", exc)
                trash_changed = False
                cand_trash = copy.deepcopy(self._trash)
                for entry in cand_trash:
                    if not isinstance(entry, dict):
                        continue
                    for it in entry.get("items") or []:
                        if isinstance(it, dict) and str(it.get("charId") or "") == cid_clean and not str(it.get("charName") or "").strip():
                            it["charName"] = deleted_name
                            trash_changed = True
                if trash_changed:
                    try:
                        self._atomic_write_json(self._trash_file, cand_trash)
                        self._trash = cand_trash
                    except OSError as exc:
                        _log.warning("Failed to stamp charName snapshot onto trash.json: %s", exc)

            raw_cdir = self.custom_chars_dir / cid_clean
            if _is_link_or_junction(raw_cdir):
                try:
                    _unlink_link_or_junction(raw_cdir)
                except OSError:
                    pass
            else:
                chars_root = self.custom_chars_dir.resolve()
                cdir = raw_cdir.resolve()
                if cdir != chars_root and cdir.is_relative_to(chars_root) and cdir.is_dir():
                    self._remove_dir_no_follow(cdir)
            return True

    # ---- Uploads ----
    def save_uploaded_style_ref(self, filename: str, raw_bytes: bytes) -> dict[str, Any]:
        if not raw_bytes or len(raw_bytes) > MAX_UPLOAD_BYTES:
            raise ValueError("图片大小需在 1 B 到 15 MB 之间。")
        ext = Path(filename or "ref.png").suffix.lower()
        if ext not in ALLOWED_UPLOAD_EXTS:
            raise ValueError("仅支持 PNG、JPG、JPEG、WebP 图片格式。")
        # Phase 1: strictly separate image decoding/validation errors (ValueError -> HTTP 400, zero raw path leak)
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
        except ValueError:
            raise
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError) as exc:
            raise ValueError("无法读取上传图片文件，请确认文件为未损坏的 PNG、JPG 或 WebP 图片。") from exc

        # Phase 2: disk space pre-check + atomic PNG write (OSError propagates cleanly -> HTTP 507/403/500, W-02 & W-11)
        _check_disk_space_available(
            self.uploads_dir,
            max(len(raw_bytes) * 2, _MIN_WRITE_HEADROOM_BYTES),
            message="磁盘空间不足，无法保存上传的参考图，请先清理空间或更换作品库目录",
        )
        uid = f"ref_{uuid.uuid4().hex[:12]}.png"
        dst = self.uploads_dir / uid
        _save_pil_png_atomic(clean, dst)

        return {
            "url": f"data/uploads/{uid}",
            "name": _sanitize_display_filename(filename, max_len=60) or "style_ref.png",
        }

    def resolve_media_url(self, url_path: str, *, already_unquoted: bool = False) -> Path | None:
        """Strictly resolve ONLY safe media images under `assets/` or allowed `data/<media_subdir>/`."""
        if not isinstance(url_path, str):
            return None
        raw_str = url_path if already_unquoted else urllib.parse.unquote(url_path)
        clean = raw_str.strip().replace("\\", "/").lstrip("/")
        parts = clean.split("/")
        if not clean or ".." in parts or "\x00" in clean or ":" in clean:
            return None
        try:
            if clean.startswith("assets/"):
                assets_raw = self.repo_root / "assets"
                if _is_link_or_junction(assets_raw):
                    return None
                assets_root = assets_raw.resolve()
                cur = assets_root
                for seg in parts[1:]:
                    if not seg or seg == ".":
                        continue
                    cur = cur / seg
                    if _is_link_or_junction(cur):
                        return None
                p = cur.resolve()
                if (
                    p.is_relative_to(assets_root)
                    and p.suffix.lower() in ALLOWED_MEDIA_EXTS
                    and p.is_file()
                ):
                    return p
            elif clean.startswith("data/") and len(parts) >= 3 and parts[1] in self.media_roots:
                subdir_raw = self.media_roots[parts[1]]
                if _is_link_or_junction(subdir_raw):
                    return None
                subdir_root = subdir_raw.resolve()
                cur = subdir_root
                for seg in parts[2:]:
                    if not seg or seg == ".":
                        continue
                    cur = cur / seg
                    if _is_link_or_junction(cur):
                        return None
                p = cur.resolve()
                if (
                    p.is_relative_to(subdir_root)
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
        scene_preset_id = str(payload.get("scenePresetId") or "free").strip()[:40] or "free"
        if creation_type == "sticker" or style_mode != "world":
            scene_preset_id = "free"
        elif scene_preset_id != "free":
            matched_scene = next(
                (sc for sc in self.presets.scenes if sc.get("id") == scene_preset_id),
                None,
            )
            if matched_scene is None or matched_scene.get("style_id") != world_id:
                scene_preset_id = "free"

        with self._lock:
            ch = self.presets.get_variant(char_ids[0], self._custom_chars, strict=False)
            sid = f"s_{uuid.uuid4().hex[:10]}"
            style_ref_url = str(payload.get("styleRefUrl") or "")
            if style_ref_url and not self.resolve_media_url(style_ref_url):
                style_ref_url = ""
            style_ref_name = _sanitize_display_filename(payload.get("styleRefName"), max_len=60) if style_ref_url else ""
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
                "styleRefName": style_ref_name,
                "ratio": ratio,
                "scenePresetId": scene_preset_id,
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
            if "styleRefUrl" in meta:
                if meta["styleRefUrl"]:
                    if "styleRefName" in meta:
                        meta["styleRefName"] = _sanitize_display_filename(meta.get("styleRefName"), max_len=60)
                else:
                    meta["styleRefName"] = ""
            elif "styleRefName" in meta:
                meta["styleRefName"] = _sanitize_display_filename(meta.get("styleRefName"), max_len=60)

            run_param_keys = (
                "creationType", "charIds", "genMode", "genCount", "styleMode", "worldId",
                "customStyleText", "styleRefUrl", "styleRefName", "ratio", "scenePresetId",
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
        *,
        warnings_out: list[str] | None = None,
    ) -> dict[str, Any] | None:
        # Phase 1: snapshot caption settings under lock without blocking HTTP/polling during Pillow render (B-18)
        with self._lock:
            found = self.find_work(work_id)
            if not found:
                return None
            _, _, snap_item = found
            _migrate_legacy_caption_item(snap_item)
            raw_cfg = snap_item.get("captionConfig")
            prev_style = str(snap_item.get("captionStyle", "none"))
            prev_text = str(snap_item.get("captionText", ""))
            if isinstance(raw_cfg, dict):
                eff_text = str(raw_cfg.get("text") or "") if "text" in raw_cfg else prev_text
                prev_norm = normalize_caption_config(prev_style, eff_text, raw_cfg)
            else:
                prev_norm = normalize_caption_config(prev_style, prev_text, None)
            caption_active = is_caption_active(prev_norm)
            new_src_path = self.resolve_media_url(new_image_url) if caption_active else None

        # Phase 2: render Pillow caption OUTSIDE self._lock; if caption fails, preserve clean rerolled image!
        new_cap_path: Path | None = None
        new_cap_url = ""
        caption_failed = False
        if caption_active and new_src_path is not None:
            safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(work_id))[:32] or "work"
            fname = f"cap_{safe_id}_{uuid.uuid4().hex[:8]}.png"
            dst, rel_url = self.allocate_media_path("captioned", fname)
            try:
                render_captioned_image(new_src_path, dst, prev_norm["style"], prev_norm["text"], config=prev_norm)
                new_cap_path = dst
                new_cap_url = rel_url
            except Exception as cap_exc:
                unlink_file_with_retry(dst, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                caption_failed = True
                warn_msg = f"重绘后重新合成配字失败（已保留无字新图）：{cap_exc}"[:200]
                _log.warning("Reroll caption re-render failed for %s: %s", work_id, cap_exc)
                if warnings_out is not None:
                    warnings_out.append(warn_msg)

        # Phase 3: commit atomically under lock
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
                                for k in ("seed", "elapsedSec", "channel", "strategy", "charIds", "charName"):
                                    if k in extra_fields and extra_fields[k] is not None:
                                        item[k] = extra_fields[k]
                                if "autoScene" in extra_fields:
                                    # A reroll recompiles the scene, so drop a stale auto label when it no longer applies
                                    if isinstance(extra_fields["autoScene"], dict):
                                        item["autoScene"] = copy.deepcopy(extra_fields["autoScene"])
                                    else:
                                        item.pop("autoScene", None)
                            if caption_active and not caption_failed and new_cap_url:
                                item["captionStyle"] = prev_norm["style"]
                                item["captionText"] = prev_norm["text"] or (
                                    prev_norm["subText"]
                                    if prev_norm["style"] == "meme_duet"
                                    else (prev_norm["extraLayers"][0]["text"] if prev_norm["extraLayers"] else "")
                                )
                                item["captionConfig"] = copy.deepcopy(prev_norm)
                                item["captionedImage"] = new_cap_url
                            elif caption_failed:
                                item["captionStyle"] = "none"
                                item["captionText"] = ""
                                item["captionConfig"] = None
                                item["captionedImage"] = ""
                            try:
                                self._atomic_write_json(self._sessions_file, cand_sessions)
                            except Exception:
                                if new_cap_path is not None:
                                    unlink_file_with_retry(
                                        new_cap_path,
                                        retries=4,
                                        base_delay=0.02,
                                        missing_ok=True,
                                        ignore_errors=True,
                                    )
                                raise
                            self._sessions = cand_sessions
                            self._safe_unlink_data_urls_locked(stale_urls)
                            return copy.deepcopy(item)
            if new_cap_path is not None:
                unlink_file_with_retry(new_cap_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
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
        fname = f"cap_{safe_id}_{uuid.uuid4().hex[:8]}.png"
        dst, rel_url = self.allocate_media_path("captioned", fname)
        try:
            render_captioned_image(src, dst, norm["style"], norm["text"], config=norm)
        except Exception:
            unlink_file_with_retry(dst, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            raise
        item["captionStyle"] = norm["style"]
        item["captionText"] = norm["text"] or (
            norm["subText"]
            if norm["style"] == "meme_duet"
            else (norm["extraLayers"][0]["text"] if norm["extraLayers"] else "")
        )
        item["captionConfig"] = copy.deepcopy(norm)
        item["captionedImage"] = rel_url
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
        cancel_event: threading.Event | None = None,
        proc_register: Any | None = None,
        job_id: str = "",
    ) -> tuple[Path, Path | None, Path]:
        from app.video_transcoder import (
            burn_caption_onto_video,
            clip_mp4_to_gif,
            extract_poster_png,
            find_ffmpeg_executable,
            probe_video_info,
            transcode_mp4_to_gif,
        )

        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("已取消视频配字")

        ffmpeg_exe = find_ffmpeg_executable(
            str(ffmpeg_path or "").strip() or None,
            data_dir=self.data_dir,
            state_dir=self.state_dir,
        )
        if ffmpeg_exe is None:
            raise ValueError("给视频或动图逐帧加字需要本地 FFmpeg 工具，请先在「设置」中一键安装 FFmpeg")

        info = probe_video_info(
            src_mp4,
            ffmpeg_path=ffmpeg_exe,
            data_dir=self.data_dir,
            state_dir=self.state_dir,
            cancel_event=cancel_event,
            proc_register=proc_register,
            job_id=job_id,
        )
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("已取消视频配字")
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(work_id))[:32] or "work"
        uid = uuid.uuid4().hex[:8]
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_overlay = self.tmp_dir / f"vcap_ov_{safe_id}_{uid}.png"
        dst_mp4, _ = self.allocate_media_path("captioned", f"cap_{safe_id}_{uid}.mp4")
        dst_gif = self.allocate_media_path("captioned", f"cap_{safe_id}_{uid}.gif")[0] if generate_gif else None
        dst_poster, _ = self.allocate_media_path("captioned", f"cap_{safe_id}_{uid}.png")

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
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("已取消视频配字")
            burn_caption_onto_video(
                src_mp4,
                tmp_overlay,
                dst_mp4,
                ffmpeg_path=ffmpeg_exe,
                data_dir=self.data_dir,
                state_dir=self.state_dir,
                tmp_dir=self.tmp_dir,
                pad_top=int(assets["pad_top"]),
                pad_bottom=int(assets["pad_bottom"]),
                pad_left=int(assets["pad_left"]),
                pad_right=int(assets["pad_right"]),
                pad_color=str(assets["pad_color"]),
                dst_gif=(dst_gif if (dst_gif is not None and not isinstance(clip_window, dict)) else None),
                cancel_event=cancel_event,
                proc_register=proc_register,
                job_id=job_id,
            )
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("已取消视频配字")
            if dst_gif is not None and isinstance(clip_window, dict):
                reclipped = False
                try:
                    c_start = clip_window.get("startSec")
                    c_end = clip_window.get("endSec")
                    c_fps = clip_window.get("fps", 12)
                    c_width = clip_window.get("width", 480)
                    out_info = probe_video_info(
                        dst_mp4,
                        ffmpeg_path=ffmpeg_exe,
                        data_dir=self.data_dir,
                        state_dir=self.state_dir,
                        cancel_event=cancel_event,
                        proc_register=proc_register,
                        job_id=job_id,
                    )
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
                                    data_dir=self.data_dir,
                                    state_dir=self.state_dir,
                                    tmp_dir=self.tmp_dir,
                                    fps=int(c_fps) if isinstance(c_fps, (int, float)) and not isinstance(c_fps, bool) else 12,
                                    width=int(c_width) if isinstance(c_width, (int, float)) and not isinstance(c_width, bool) else 480,
                                    cancel_event=cancel_event,
                                    proc_register=proc_register,
                                    job_id=job_id,
                                )
                                reclipped = True
                except InterruptedError:
                    raise
                except Exception:
                    unlink_file_with_retry(dst_gif, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    reclipped = False
                if not reclipped:
                    transcode_mp4_to_gif(
                        dst_mp4,
                        dst_gif,
                        ffmpeg_path=ffmpeg_exe,
                        data_dir=self.data_dir,
                        state_dir=self.state_dir,
                        tmp_dir=self.tmp_dir,
                        cancel_event=cancel_event,
                        proc_register=proc_register,
                        job_id=job_id,
                    )
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("已取消视频配字")
            extract_poster_png(
                dst_mp4,
                dst_poster,
                ffmpeg_path=ffmpeg_exe,
                data_dir=self.data_dir,
                state_dir=self.state_dir,
                timestamp_sec=0.0,
                cancel_event=cancel_event,
                proc_register=proc_register,
                job_id=job_id,
            )
            return dst_mp4, dst_gif, dst_poster
        except BaseException:
            unlink_file_with_retry(dst_mp4, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            if dst_gif is not None:
                unlink_file_with_retry(dst_gif, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            unlink_file_with_retry(dst_poster, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            raise
        finally:
            unlink_file_with_retry(tmp_overlay, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)

    def _captioned_rel_url(self, file_path: Path) -> str:
        rel = file_path.resolve().relative_to(self.captioned_dir.resolve()).as_posix()
        return f"data/captioned/{rel}"

    def apply_work_caption(
        self,
        work_id: str,
        style: str,
        text: str,
        caption_config: dict[str, Any] | None = None,
        *,
        cancel_event: threading.Event | None = None,
        proc_register: Any | None = None,
        job_id: str = "",
    ) -> dict[str, Any] | None:
        norm = normalize_caption_config(style, text, caption_config)
        active = is_caption_active(norm)
        # Phase 1: snapshot metadata under lock (including gif & gifClipWindow for video CAS, B-19)
        with self._lock:
            found = self.find_work(work_id)
            if not found:
                return None
            _, _, snap_item = found
            is_video = snap_item.get("mediaType") == "video" or bool(snap_item.get("video"))
            snap_image = str(snap_item.get("image") or "")
            snap_video = str(snap_item.get("video") or "")
            snap_gif = str(snap_item.get("gif") or "")
            raw_clip_win = snap_item.get("gifClipWindow")
            snap_clip_win = copy.deepcopy(raw_clip_win) if isinstance(raw_clip_win, dict) else None
            has_gif = bool(snap_gif or snap_item.get("captionedGif"))
            clip_win = copy.deepcopy(snap_clip_win) if has_gif else None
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
                    cancel_event=cancel_event,
                    proc_register=proc_register,
                    job_id=job_id,
                )
                new_cap_video_url = self._captioned_rel_url(new_cap_video_path)
                new_cap_gif_url = self._captioned_rel_url(new_cap_gif_path) if new_cap_gif_path is not None else ""
                new_cap_url = self._captioned_rel_url(new_cap_path)
            else:
                safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(work_id))[:32] or "work"
                fname = f"cap_{safe_id}_{uuid.uuid4().hex[:8]}.png"
                dst, rel_url = self.allocate_media_path("captioned", fname)
                try:
                    render_captioned_image(src_path, dst, norm["style"], norm["text"], config=norm)
                except Exception:
                    unlink_file_with_retry(dst, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    raise
                new_cap_path = dst
                new_cap_url = rel_url

        def _cleanup_new() -> None:
            for p in (new_cap_path, new_cap_video_path, new_cap_gif_path):
                if p is not None:
                    unlink_file_with_retry(p, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)

        # Phase 3: verify source URL & video GIF/clipWindow unchanged and commit atomically under lock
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
            if is_video:
                cur_clip_win = target_item.get("gifClipWindow")
                cur_clip_norm = cur_clip_win if isinstance(cur_clip_win, dict) else None
                if (
                    str(target_item.get("video") or "") != snap_video
                    or str(target_item.get("gif") or "") != snap_gif
                    or cur_clip_norm != snap_clip_win
                ):
                    _cleanup_new()
                    raise WorkStateConflictError("作品原视频或动图裁切区间刚刚已更新，请重新预览后再应用配字")
            elif str(target_item.get("image") or "") != snap_image:
                _cleanup_new()
                raise WorkStateConflictError("作品原图刚刚已更新，请重新预览后再应用配字")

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
        *,
        cancel_event: threading.Event | None = None,
        proc_register: Any | None = None,
        job_id: str = "",
    ) -> tuple[list[dict[str, Any]], list[str]]:
        norm = normalize_caption_config(style, text, caption_config)
        unique_ids = list(dict.fromkeys(str(w).strip() for w in work_ids if str(w).strip()))
        if len(unique_ids) > 100:
            raise ValueError("单次批量配字最多支持 100 张作品")
        if not unique_ids:
            return [], []
        active = is_caption_active(norm)

        # Phase 1: snapshot valid targets under lock (including gif & gifClipWindow for video CAS, B-19)
        snapshots: list[tuple[str, str, bool, str, Path | None, bool, str | None, dict[str, Any] | None, str, dict[str, Any] | None]] = []
        skipped_ids: list[str] = []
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
                    skipped_ids.append(wid)
                    continue
                item_label = str(it.get("label") or "").strip()
                is_video = it.get("mediaType") == "video" or bool(it.get("video"))
                snap_key = str(it.get("video") or "") if is_video else str(it.get("image") or "")
                snap_gif = str(it.get("gif") or "")
                raw_clip_win = it.get("gifClipWindow")
                snap_clip_win = copy.deepcopy(raw_clip_win) if isinstance(raw_clip_win, dict) else None
                has_gif = bool(snap_gif or it.get("captionedGif"))
                clip_win = copy.deepcopy(snap_clip_win) if has_gif else None
                if not active:
                    snapshots.append((wid, item_label, is_video, snap_key, None, has_gif, ffmpeg_path, None, snap_gif, snap_clip_win))
                else:
                    src = self.resolve_media_url(snap_key)
                    if src is None:
                        skipped_ids.append(wid)
                        continue
                    snapshots.append((wid, item_label, is_video, snap_key, src, has_gif, ffmpeg_path, clip_win, snap_gif, snap_clip_win))

        if not snapshots:
            return [], skipped_ids

        # Phase 2: render outside _lock so concurrent reads/polls stay responsive
        created_paths: list[Path] = []
        rendered_map: dict[str, tuple[bool, str, str, dict[str, Any] | None, list[Path], dict[str, str]]] = {}
        try:
            for wid, item_label, is_video, snap_key, src, has_gif, ff_path, clip_win, snap_gif, snap_clip_win in snapshots:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("已取消批量配字")
                if not active:
                    rendered_map[wid] = (is_video, snap_key, snap_gif, snap_clip_win, [], {"image": "", "video": "", "gif": ""})
                    continue
                assert src is not None
                try:
                    if is_video:
                        dst_mp4, dst_gif, dst_poster = self._render_video_caption_files(
                            wid,
                            src,
                            norm,
                            generate_gif=has_gif,
                            ffmpeg_path=ff_path,
                            clip_window=clip_win,
                            cancel_event=cancel_event,
                            proc_register=proc_register,
                            job_id=job_id,
                        )
                        item_paths = [dst_mp4, dst_poster, *([dst_gif] if dst_gif is not None else [])]
                        created_paths.extend(item_paths)
                        rendered_map[wid] = (
                            True,
                            snap_key,
                            snap_gif,
                            snap_clip_win,
                            item_paths,
                            {
                                "image": self._captioned_rel_url(dst_poster),
                                "video": self._captioned_rel_url(dst_mp4),
                                "gif": self._captioned_rel_url(dst_gif) if dst_gif is not None else "",
                            },
                        )
                    else:
                        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(wid))[:32] or "work"
                        fname = f"cap_{safe_id}_{uuid.uuid4().hex[:8]}.png"
                        dst, rel_url = self.allocate_media_path("captioned", fname)
                        try:
                            render_captioned_image(src, dst, norm["style"], norm["text"], config=norm)
                        except Exception:
                            unlink_file_with_retry(dst, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                            raise
                        created_paths.append(dst)
                        rendered_map[wid] = (False, snap_key, snap_gif, snap_clip_win, [dst], {"image": rel_url, "video": "", "gif": ""})
                except InterruptedError:
                    raise
                except Exception as exc:
                    label_desc = f"「{item_label}」（{wid}）" if item_label else wid
                    if isinstance(exc, ValueError):
                        raise ValueError(f"处理作品 {label_desc} 失败：{exc}") from exc
                    raise RuntimeError(f"处理作品 {label_desc} 失败：{exc}") from exc
        except Exception:
            for cp in created_paths:
                unlink_file_with_retry(cp, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            raise

        # Phase 3: commit atomically under lock for items still present & unchanged (B-19 CAS)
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
            for wid, (is_video, snap_key, snap_gif, snap_clip_win, item_paths, urls) in rendered_map.items():
                target_item = items_by_id.get(wid)
                cur_key = str(target_item.get("video") or "") if (target_item and is_video) else (str(target_item.get("image") or "") if target_item else "")
                vid_cas_mismatch = False
                if target_item is not None and is_video:
                    cur_cw = target_item.get("gifClipWindow")
                    cur_cw_norm = cur_cw if isinstance(cur_cw, dict) else None
                    if str(target_item.get("gif") or "") != snap_gif or cur_cw_norm != snap_clip_win:
                        vid_cas_mismatch = True
                if target_item is None or cur_key != snap_key or vid_cas_mismatch:
                    unused_paths.extend(item_paths)
                    skipped_ids.append(wid)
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
                        unlink_file_with_retry(cp, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    raise
                self._sessions = cand_sessions
                self._safe_unlink_data_urls_locked(old_caps)

        for up in unused_paths:
            unlink_file_with_retry(up, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
        skipped_set = set(skipped_ids)
        skipped_ordered = [w for w in unique_ids if w in skipped_set]
        return updated_items, skipped_ordered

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

    def _collect_item_media_urls(self, items: list[dict[str, Any]]) -> list[str]:
        urls: list[str] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            for k in ITEM_MEDIA_URL_KEYS:
                if it.get(k):
                    urls.append(str(it[k]))
        return list(dict.fromkeys(urls))

    def _build_session_snapshot(self, sess: dict[str, Any]) -> dict[str, Any]:
        snap = copy.deepcopy(sess)
        snap["runs"] = []
        return snap

    def list_trash_items(self) -> list[dict[str, Any]]:
        """List soft-deleted works and runs in the trash bin (newest deleted first)."""
        with self._lock:
            entries = sorted(
                self._trash,
                key=lambda x: _safe_finite_float(x.get("deletedAt"), 0.0),
                reverse=True,
            )
            return copy.deepcopy(entries)

    def restore_trash_item(self, item_id: str) -> dict[str, Any] | None:
        """Restore a soft-deleted work or run back into its original session."""
        target_id = str(item_id or "").strip()
        if not target_id:
            return None
        with self._lock:
            cand_trash = copy.deepcopy(self._trash)
            idx = next((i for i, e in enumerate(cand_trash) if str(e.get("id")) == target_id), -1)
            if idx < 0:
                return None
            entry = cand_trash.pop(idx)
            cand_sessions = copy.deepcopy(self._sessions)

            sid = str(entry.get("sessionId") or "")
            rid = str(entry.get("runId") or "")
            kind = str(entry.get("kind") or "work")
            raw_entry_items = entry.get("items")
            items = [copy.deepcopy(it) for it in raw_entry_items if isinstance(it, dict)] if isinstance(raw_entry_items, list) else []
            rsnap_probe = entry.get("runSnapshot")
            rsnap_items = (
                [copy.deepcopy(it) for it in rsnap_probe.get("items") if isinstance(it, dict)]
                if (kind == "run" and isinstance(rsnap_probe, dict) and isinstance(rsnap_probe.get("items"), list))
                else []
            )
            if not items and not rsnap_items:
                self._atomic_write_json(self._trash_file, cand_trash)
                self._trash = cand_trash
                return {
                    "id": target_id,
                    "kind": kind,
                    "sessionId": sid,
                    "runId": rid,
                    "restoredCount": 0,
                    "missingMedia": [],
                }

            missing_media: list[str] = []

            def _is_intact_data_file(raw_u: Any) -> bool:
                s_u = str(raw_u or "").strip()
                if not s_u.lstrip("/").startswith("data/"):
                    return True
                p = self.resolve_media_url(s_u)
                if p is None:
                    return False
                try:
                    return p.stat().st_size > 0
                except OSError:
                    return False

            def _sanitize_restored_item_media(it_obj: dict[str, Any]) -> None:
                is_vid = it_obj.get("mediaType") == "video" or bool(it_obj.get("video"))
                primary_key = "video" if is_vid else "image"
                primary_url = str(it_obj.get(primary_key) or "").strip()
                primary_ok = bool(primary_url) and _is_intact_data_file(primary_url)
                if primary_url and not primary_ok:
                    missing_media.append(primary_url)
                if not primary_ok:
                    return
                if is_vid:
                    for dk in ("captionedVideo", "captionedGif", "captionedImage", "gif", "poster"):
                        dv = str(it_obj.get(dk) or "").strip()
                        if dv and not _is_intact_data_file(dv):
                            missing_media.append(dv)
                            it_obj[dk] = ""
                            if dk == "poster" and str(it_obj.get("image") or "").strip() == dv:
                                it_obj["image"] = ""
                    if not str(it_obj.get("captionedVideo") or "").strip() and not str(it_obj.get("captionedGif") or "").strip():
                        if str(it_obj.get("captionStyle") or "none") != "none" or it_obj.get("captionedImage"):
                            it_obj["captionStyle"] = "none"
                            it_obj["captionText"] = ""
                            it_obj["captionConfig"] = None
                            it_obj["captionedImage"] = ""
                else:
                    cap_u = str(it_obj.get("captionedImage") or "").strip()
                    if cap_u and not _is_intact_data_file(cap_u):
                        missing_media.append(cap_u)
                        it_obj["captionedImage"] = ""
                        it_obj["captionStyle"] = "none"
                        it_obj["captionText"] = ""
                        it_obj["captionConfig"] = None

            all_live_ids: set[str] = {
                str(it.get("id"))
                for s in cand_sessions
                if isinstance(s, dict)
                for r in (s.get("runs") or [])
                if isinstance(r, dict)
                for it in (r.get("items") or [])
                if isinstance(it, dict) and it.get("id")
            }

            def _mint_unique_work_id(it_obj: dict[str, Any]) -> str:
                prefix = "wv" if (it_obj.get("mediaType") == "video" or it_obj.get("video")) else "w"
                new_id = f"{prefix}_{uuid.uuid4().hex[:10]}"
                while new_id in all_live_ids:
                    new_id = f"{prefix}_{uuid.uuid4().hex[:10]}"
                return new_id

            sess = next((s for s in cand_sessions if s.get("id") == sid), None)
            if sess is None:
                existing_sess_ids = {str(s.get("id") or "") for s in cand_sessions if isinstance(s, dict)}
                ssnap = entry.get("sessionSnapshot")
                if isinstance(ssnap, dict):
                    sess = copy.deepcopy(ssnap)
                    snap_sid = str(sess.get("id") or sid or "").strip()
                    if not snap_sid or snap_sid in existing_sess_ids:
                        snap_sid = f"s_{uuid.uuid4().hex[:10]}"
                    sess["id"] = snap_sid
                    _migrate_legacy_session(sess)
                    sess["runs"] = []
                    sess["activeRunIndex"] = 0
                else:
                    new_sid = sid if (sid and sid not in existing_sess_ids) else f"s_{uuid.uuid4().hex[:10]}"
                    sess = {
                        "id": new_sid,
                        "title": str(entry.get("sessionTitle") or "已恢复创作")[:40],
                        "creationType": "scene",
                        "charIds": [self.presets.defaults["char_id"]],
                        "genMode": "single",
                        "genCount": 1,
                        "styleMode": "world",
                        "worldId": self.presets.defaults["style_id"],
                        "customStyleText": "",
                        "styleRefUrl": "",
                        "ratio": self.presets.defaults["ratio"],
                        "scenePresetId": "free",
                        "actionPresetId": "none",
                        "outfitPresetId": "none",
                        "scene": "",
                        "activeRunIndex": 0,
                        "runs": [],
                    }
                cand_sessions.insert(0, sess)
                sid = str(sess["id"])
            if not isinstance(sess.get("runs"), list):
                sess["runs"] = []

            restored_count = 0
            if kind == "run":
                rsnap = entry.get("runSnapshot")
                if isinstance(rsnap, dict):
                    new_run = copy.deepcopy(rsnap)
                    snap_rid = str(new_run.get("id") or rid or "").strip() or f"r_{uuid.uuid4().hex[:10]}"
                    new_run["id"] = snap_rid
                    raw_run_items = new_run.get("items")
                    run_items = [it for it in raw_run_items if isinstance(it, dict)] if isinstance(raw_run_items, list) else []
                    if not run_items and items:
                        run_items = items
                else:
                    new_run = {
                        "id": rid or f"r_{uuid.uuid4().hex[:10]}",
                        "kind": "single",
                        "createdAt": int(time.time()),
                        "items": [],
                    }
                    run_items = items
                deduped_run_items: list[dict[str, Any]] = []
                for it in run_items:
                    _migrate_legacy_caption_item(it)
                    _sanitize_restored_item_media(it)
                    orig_id = str(it.get("id") or "").strip()
                    if not orig_id or orig_id in all_live_ids:
                        orig_id = _mint_unique_work_id(it)
                        it["id"] = orig_id
                    all_live_ids.add(orig_id)
                    deduped_run_items.append(it)
                new_run["items"] = deduped_run_items
                existing_run_ids = {str(r.get("id")) for r in sess["runs"]}
                if str(new_run["id"]) in existing_run_ids:
                    new_run["id"] = f"r_{uuid.uuid4().hex[:10]}"
                sess["runs"].append(new_run)
                sess["activeRunIndex"] = len(sess["runs"]) - 1
                rid = str(new_run["id"])
                restored_count = len(deduped_run_items)
            else:
                run = next((r for r in sess["runs"] if str(r.get("id")) == rid), None)
                if run is None:
                    rsnap = entry.get("runSnapshot")
                    if isinstance(rsnap, dict):
                        run = copy.deepcopy(rsnap)
                        snap_rid = str(run.get("id") or rid or "").strip() or f"r_{uuid.uuid4().hex[:10]}"
                        run["id"] = snap_rid
                        run["items"] = []
                    else:
                        run = {
                            "id": rid or f"r_{uuid.uuid4().hex[:10]}",
                            "kind": "single",
                            "createdAt": int(time.time()),
                            "items": [],
                        }
                    existing_run_ids = {str(r.get("id")) for r in sess["runs"]}
                    if str(run["id"]) in existing_run_ids:
                        run["id"] = f"r_{uuid.uuid4().hex[:10]}"
                    sess["runs"].append(run)
                    sess["activeRunIndex"] = len(sess["runs"]) - 1
                    rid = str(run["id"])
                if not isinstance(run.get("items"), list):
                    run["items"] = []
                existing_by_id = {str(it.get("id")): it for it in run["items"] if isinstance(it, dict) and it.get("id")}
                for it in items:
                    _migrate_legacy_caption_item(it)
                    _sanitize_restored_item_media(it)
                    orig_id = str(it.get("id") or "").strip()
                    if orig_id and orig_id in existing_by_id and existing_by_id[orig_id] == it:
                        continue
                    if not orig_id or orig_id in all_live_ids:
                        new_id = _mint_unique_work_id(it)
                        it["id"] = new_id
                        existing_by_id[new_id] = it
                        all_live_ids.add(new_id)
                        run["items"].append(it)
                        restored_count += 1
                    else:
                        existing_by_id[orig_id] = it
                        all_live_ids.add(orig_id)
                        run["items"].append(it)
                        restored_count += 1

            self._atomic_write_pair_locked(
                self._sessions_file,
                cand_sessions,
                self._trash_file,
                cand_trash,
            )
            self._sessions = cand_sessions
            self._trash = cand_trash
            return {
                "id": target_id,
                "kind": kind,
                "sessionId": sid,
                "runId": rid,
                "restoredCount": restored_count,
                "missingMedia": list(dict.fromkeys(missing_media)),
            }

    def purge_trash_item(self, item_id: str) -> bool:
        """Permanently remove one trash entry and unlink media only after ref + symlink checks."""
        target_id = str(item_id or "").strip()
        if not target_id:
            return False
        with self._lock:
            cand_trash = copy.deepcopy(self._trash)
            idx = next((i for i, e in enumerate(cand_trash) if str(e.get("id")) == target_id), -1)
            if idx < 0:
                return False
            entry = cand_trash.pop(idx)
            raw_mu = entry.get("mediaUrls")
            media_urls = list(raw_mu) if isinstance(raw_mu, list) else []
            raw_items = entry.get("items")
            media_urls.extend(self._collect_item_media_urls(raw_items if isinstance(raw_items, list) else []))
            self._atomic_write_json(self._trash_file, cand_trash)
            self._trash = cand_trash
            self._safe_unlink_data_urls_locked(media_urls)
            return True

    def prune_expired_trash(self, *, now: float | None = None) -> int:
        """Purge trash items past their retention window (stand aside if core JSON is read-only/corrupt)."""
        if self._readonly_files or self._corrupt_files:
            return 0
        cur_now = float(now if now is not None else time.time())
        with self._lock:
            if not self._trash:
                return 0
            kept: list[dict[str, Any]] = []
            expired_urls: list[str] = []
            purged = 0
            for entry in self._trash:
                del_ts = _safe_finite_float(entry.get("deletedAt"), 0.0)
                exp_raw = entry.get("expiresAt")
                exp_ts = _safe_finite_float(exp_raw, float("nan")) if exp_raw is not None else (del_ts + TRASH_RETENTION_SEC)
                if not math.isfinite(exp_ts):
                    exp_ts = del_ts + TRASH_RETENTION_SEC
                if exp_ts <= cur_now and purged < _MAX_TRASH_PURGE_BATCH:
                    purged += 1
                    raw_mu = entry.get("mediaUrls")
                    if isinstance(raw_mu, list):
                        expired_urls.extend(raw_mu)
                    raw_items = entry.get("items")
                    expired_urls.extend(self._collect_item_media_urls(raw_items if isinstance(raw_items, list) else []))
                else:
                    kept.append(entry)
            if purged == 0:
                return 0
            self._atomic_write_json(self._trash_file, kept)
            self._trash = kept
            self._safe_unlink_data_urls_locked(expired_urls)
            return purged

    def delete_works(
        self,
        work_ids: list[str],
        *,
        hard: bool = False,
        protected_run_ids: set[str] | None = None,
    ) -> tuple[int, list[str]]:
        """Delete works safely without disturbing active generating runs; soft-deletes into trash by default."""
        id_set = set(work_ids)
        protected_set = {str(r) for r in (protected_run_ids or ()) if r}
        removed = 0
        removed_run_ids: list[str] = []
        stale_urls: list[str] = []
        new_trash_entries: list[dict[str, Any]] = []
        now_ts = time.time()
        with self._lock:
            cand_sessions = copy.deepcopy(self._sessions)
            for si in range(len(cand_sessions) - 1, -1, -1):
                sess = cand_sessions[si]
                sess_snap = self._build_session_snapshot(sess)
                for ri in range(len(sess["runs"]) - 1, -1, -1):
                    run = sess["runs"][ri]
                    before = len(run["items"])
                    kept_items: list[dict[str, Any]] = []
                    removed_items: list[dict[str, Any]] = []
                    for it in run["items"]:
                        if it["id"] in id_set:
                            removed += 1
                            removed_items.append(copy.deepcopy(it))
                            for k in ITEM_MEDIA_URL_KEYS:
                                if it.get(k):
                                    stale_urls.append(str(it[k]))
                        else:
                            kept_items.append(it)
                    run["items"] = kept_items

                    if removed_items and not hard:
                        run_snap = copy.deepcopy(run)
                        run_snap["items"] = []
                        for rit in removed_items:
                            m_urls = self._collect_item_media_urls([rit])
                            new_trash_entries.append(
                                {
                                    "id": f"tr_{uuid.uuid4().hex[:10]}",
                                    "kind": "work",
                                    "deletedAt": now_ts,
                                    "expiresAt": now_ts + TRASH_RETENTION_SEC,
                                    "sessionId": str(sess.get("id") or ""),
                                    "sessionTitle": str(sess.get("title") or ""),
                                    "sessionSnapshot": copy.deepcopy(sess_snap),
                                    "runId": str(run.get("id") or ""),
                                    "runSnapshot": copy.deepcopy(run_snap),
                                    "items": [rit],
                                    "mediaUrls": m_urls,
                                }
                            )

                    # CRITICAL: Only clean up a run if items were ACTUALLY removed from it
                    # and the run is not currently protected by an active generation/video job
                    if len(kept_items) < before and not kept_items and str(run["id"]) not in protected_set:
                        if len(sess["runs"]) > 1:
                            removed_run_ids.append(run["id"])
                            prev_active = int(sess.get("activeRunIndex", 0))
                            sess["runs"].pop(ri)
                            active = prev_active - 1 if ri < prev_active else prev_active
                            active = max(0, min(active, len(sess["runs"]) - 1))
                            sess["activeRunIndex"] = active
                            # Sync session top-level params when active run was popped (B-29, matching delete_run)
                            if ri == prev_active:
                                cur_run = sess["runs"][active]
                                cur_params = cur_run.get("params")
                                if cur_run.get("kind") != "video" and isinstance(cur_params, dict):
                                    for pk in (
                                        "creationType", "charIds", "genMode", "genCount", "styleMode", "worldId",
                                        "customStyleText", "styleRefUrl", "styleRefName", "ratio", "scenePresetId",
                                        "actionPresetId", "outfitPresetId", "scene",
                                    ):
                                        if pk in cur_params:
                                            sess[pk] = copy.deepcopy(cur_params[pk])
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
                if hard:
                    self._atomic_write_json(self._sessions_file, cand_sessions)
                    self._sessions = cand_sessions
                    self._safe_unlink_data_urls_locked(stale_urls)
                else:
                    cand_trash = [*self._trash, *new_trash_entries]
                    self._atomic_write_pair_locked(
                        self._trash_file,
                        cand_trash,
                        self._sessions_file,
                        cand_sessions,
                    )
                    self._trash = cand_trash
                    self._sessions = cand_sessions
        return removed, removed_run_ids

    def delete_run(self, session_id: str, run_id: str, *, hard: bool = False) -> str:
        """Delete a run (moves to trash by default); returns `'deleted'`, `'not_found'`, or `'last_run'`."""
        stale_urls: list[str] = []
        now_ts = time.time()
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
            sess_snap = self._build_session_snapshot(sess)
            old_run = sess["runs"].pop(idx)
            old_items = [it for it in (old_run.get("items") or []) if isinstance(it, dict)]
            for it in old_items:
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
                    "customStyleText", "styleRefUrl", "styleRefName", "ratio", "scenePresetId",
                    "actionPresetId", "outfitPresetId", "scene",
                ):
                    if k in cur_params:
                        sess[k] = copy.deepcopy(cur_params[k])
            if hard or not old_items:
                self._atomic_write_json(self._sessions_file, cand_sessions)
                self._sessions = cand_sessions
                if hard:
                    self._safe_unlink_data_urls_locked(stale_urls)
            else:
                trash_entry = {
                    "id": f"tr_{uuid.uuid4().hex[:10]}",
                    "kind": "run",
                    "deletedAt": now_ts,
                    "expiresAt": now_ts + TRASH_RETENTION_SEC,
                    "sessionId": str(sess.get("id") or ""),
                    "sessionTitle": str(sess.get("title") or ""),
                    "sessionSnapshot": sess_snap,
                    "runId": str(old_run.get("id") or ""),
                    "runSnapshot": copy.deepcopy(old_run),
                    "items": copy.deepcopy(old_items),
                    "mediaUrls": list(dict.fromkeys(stale_urls)),
                }
                cand_trash = [*self._trash, trash_entry]
                self._atomic_write_pair_locked(
                    self._trash_file,
                    cand_trash,
                    self._sessions_file,
                    cand_sessions,
                )
                self._trash = cand_trash
                self._sessions = cand_sessions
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

    # ---- Storage Usage, Preferences & Safe Export Helpers (P1 / P2) ----
    def _dir_size_no_follow(self, root: Path) -> int:
        total = 0
        if _is_link_or_junction(root) or not root.is_dir():
            return 0
        stack: list[Path] = [root]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        p = Path(entry.path)
                        if _is_link_or_junction(p):
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(p)
                            elif entry.is_file(follow_symlinks=False):
                                total += int(entry.stat(follow_symlinks=False).st_size)
                        except OSError:
                            continue
            except OSError:
                continue
        return total

    def get_storage_usage(self) -> dict[str, int]:
        outputs_b = self._dir_size_no_follow(self.outputs_dir)
        captioned_b = self._dir_size_no_follow(self.captioned_dir)
        uploads_b = self._dir_size_no_follow(self.uploads_dir)
        custom_chars_b = self._dir_size_no_follow(self.custom_chars_dir)
        tmp_b = self._dir_size_no_follow(self.tmp_dir)
        trash_urls: set[str] = set()
        with self._lock:
            for entry in self._trash:
                if not isinstance(entry, dict):
                    continue
                for u in (entry.get("mediaUrls") or []):
                    if isinstance(u, str) and u.strip():
                        trash_urls.add(u)
                for it in (entry.get("items") or []):
                    if isinstance(it, dict):
                        for k in ITEM_MEDIA_URL_KEYS:
                            if it.get(k):
                                trash_urls.add(str(it[k]))
        trash_b = 0
        seen_paths: set[Path] = set()
        for u in trash_urls:
            p = self.resolve_media_url(u)
            if p is None or _is_link_or_junction(p):
                continue
            try:
                rp = p.resolve()
                if rp in seen_paths:
                    continue
                seen_paths.add(rp)
                trash_b += int(rp.stat().st_size)
            except OSError:
                continue
        meta_b = 0
        for mf in (
            self._sessions_file,
            self._custom_chars_file,
            self._trash_file,
            self._cloud_video_jobs_file,
            self._cloud_video_jobs_quarantine_file,
        ):
            try:
                if mf.is_file() and not _is_link_or_junction(mf):
                    meta_b += int(mf.stat().st_size)
            except OSError:
                continue
        drive_free = 0
        probe = _nearest_existing_dir(self.data_dir)
        if probe is not None:
            try:
                drive_free = int(shutil.disk_usage(probe).free)
            except OSError:
                drive_free = 0
        total_b = outputs_b + captioned_b + uploads_b + custom_chars_b + meta_b
        return {
            "outputs": outputs_b,
            "captioned": captioned_b,
            "uploads": uploads_b,
            "customChars": custom_chars_b,
            "trash": trash_b,
            "tmp": tmp_b,
            "totalBytes": total_b,
            "driveFreeBytes": drive_free,
        }

    def get_storage_preferences(self) -> dict[str, Any]:
        ptr = read_storage_pointer(self.state_dir)
        layout = str(ptr.get("folder_layout") or "flat")
        if layout not in VALID_FOLDER_LAYOUTS:
            layout = "flat"
        preset = str(ptr.get("naming_preset") or "date_char_id")
        if preset not in VALID_NAMING_PRESETS:
            preset = "date_char_id"
        custom_tpl = str(ptr.get("custom_naming_template") or "")
        sample = build_work_export_filename(
            work_id="w_a1b2c3d4",
            ext="png",
            preset=preset,
            custom_template=custom_tpl,
            date_str=_dt.datetime.now().strftime("%Y%m%d"),
            time_str="143025",
            char_name="大奶蛙",
            style_name="胶片雨夜",
            title="雨夜便利店",
            caption="今天也很努力",
        )
        return {
            "exportDir": str(ptr.get("export_dir") or ""),
            "askSaveAs": bool(ptr.get("ask_save_as", False)),
            "folderLayout": layout,
            "namingPreset": preset,
            "customNamingTemplate": custom_tpl,
            "recentWorksDirs": list(ptr.get("recent_works_dirs") or []),
            "sampleFilename": sample,
        }

    def update_storage_preferences(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("存储偏好配置必须是 JSON 对象")
        with self._lock:
            cur = read_storage_pointer(self.state_dir)
            merged = dict(cur)

            if "folderLayout" in patch:
                val = patch["folderLayout"]
                if not isinstance(val, str) or val.strip() not in VALID_FOLDER_LAYOUTS:
                    raise ValueError("无效的目录组织方式（仅支持 flat 或 monthly）")
                merged["folder_layout"] = val.strip()

            if "namingPreset" in patch:
                val = patch["namingPreset"]
                if not isinstance(val, str) or val.strip() not in VALID_NAMING_PRESETS:
                    raise ValueError("无效的导出命名规则")
                merged["naming_preset"] = val.strip()

            if "customNamingTemplate" in patch:
                val = patch["customNamingTemplate"]
                if not isinstance(val, str):
                    raise ValueError("自定义命名模板必须是字符串")
                if any(ch in val for ch in ("\x00", "\r", "\n")):
                    raise ValueError("自定义命名模板不能包含换行或非法控制字符")
                merged["custom_naming_template"] = val.strip()[:120]

            if "askSaveAs" in patch:
                val = patch["askSaveAs"]
                if not isinstance(val, bool):
                    raise ValueError("askSaveAs 必须是布尔开关")
                merged["ask_save_as"] = val

            if "exportDir" in patch:
                val = patch["exportDir"]
                if not isinstance(val, str):
                    raise ValueError("默认导出目录必须是字符串")
                clean_exp = strip_path_quotes(val)
                if not clean_exp:
                    merged["export_dir"] = ""
                else:
                    if "\x00" in clean_exp or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in clean_exp):
                        raise ValueError("默认导出目录包含非法字符")
                    if is_unc_path(clean_exp):
                        raise ValueError("默认导出目录暂不支持网络共享路径，请选择本机文件夹")
                    exp_p = Path(clean_exp)
                    if not (exp_p.is_absolute() or is_extended_local_path(clean_exp)):
                        raise ValueError("默认导出目录必须是完整绝对路径")
                    if _is_link_or_junction(exp_p):
                        raise ValueError("默认导出目录不能是符号链接或目录联接")
                    from app.setup_manager import check_dangerous_target_dir

                    danger = check_dangerous_target_dir(
                        exp_p,
                        repo_root=self.repo_root,
                        app_dir=get_app_dir(self.repo_root),
                    )
                    if danger:
                        raise ValueError(danger)
                    if exp_p.exists():
                        if not exp_p.is_dir():
                            raise ValueError("默认导出路径已存在同名文件，请选择文件夹")
                        ok_w, w_err = probe_dir_writable(exp_p, create=False)
                        if not ok_w:
                            raise ValueError(f"默认导出目录不可写入：{w_err}")
                    else:
                        anc = _nearest_existing_dir(exp_p)
                        if anc is None:
                            raise ValueError("默认导出目录所在磁盘未连接或不可访问")
                        ok_w, w_err = probe_dir_writable(anc, create=False)
                        if not ok_w:
                            raise ValueError(f"默认导出目录所在位置不可写入：{w_err}")
                    merged["export_dir"] = str(exp_p.resolve()) if exp_p.exists() else str(exp_p)

            write_storage_pointer(self.state_dir, merged, app_dir=get_app_dir(self.repo_root))
            return self.get_storage_preferences()

    def _resolve_work_char_name_locked(self, item: dict[str, Any]) -> str:
        """Resolve display character name without mislabeling deleted custom characters as '大奶蛙' (B-21)."""
        cid = str(item.get("charId") or "").strip()
        if cid:
            for v in self.presets.variants:
                if str(v.get("id") or "") == cid:
                    return str(v.get("name") or cid)
            for c in self._custom_chars:
                if str(c.get("id") or "") == cid:
                    return str(c.get("name") or cid)
        snap_name = str(item.get("charName") or "").strip()
        if snap_name:
            return snap_name
        lbl = str(item.get("label") or "").strip()
        if lbl and not lbl.startswith("方案"):
            head = lbl.split("·", 1)[0].strip()
            if head:
                return head
        return "自定义角色" if cid.startswith("custom_") else "大奶蛙"

    def _resolve_style_name_locked(self, sess: dict[str, Any]) -> str:
        if str(sess.get("styleMode") or "world") != "world":
            return ""
        wid = str(sess.get("worldId") or "").strip()
        if not wid:
            return ""
        for st in self.presets.styles:
            if str(st.get("id") or "") == wid:
                return str(st.get("name") or "")
        return ""

    def _build_export_name_for_item_locked(
        self,
        sess: dict[str, Any],
        run: dict[str, Any],
        item: dict[str, Any],
        *,
        ext: str,
        variant_suffix: str = "",
        preset: str | None = None,
        custom_template: str | None = None,
    ) -> str:
        if preset is None or custom_template is None:
            ptr = read_storage_pointer(self.state_dir)
            preset = str(ptr.get("naming_preset") or "date_char_id")
            custom_template = str(ptr.get("custom_naming_template") or "")
        created_ts = _safe_finite_float(run.get("createdAt"), time.time())
        try:
            dt = _dt.datetime.fromtimestamp(created_ts)
        except (OSError, OverflowError, ValueError):
            dt = _dt.datetime.now()
        return build_work_export_filename(
            work_id=str(item.get("id") or "work"),
            ext=ext,
            preset=preset,
            custom_template=custom_template,
            date_str=dt.strftime("%Y%m%d"),
            time_str=dt.strftime("%H%M%S"),
            char_name=self._resolve_work_char_name_locked(item),
            style_name=self._resolve_style_name_locked(sess),
            title=str(sess.get("title") or item.get("label") or ""),
            caption=str(item.get("captionText") or ""),
            variant_suffix=variant_suffix,
        )

    def resolve_work_file_for_export(
        self,
        work_id: str,
        *,
        prefer_orig: bool = False,
        kind: str = "auto",
    ) -> dict[str, Any]:
        """Resolve a safe local media file + sanitized export filename for single-work Save-As / Reveal (P2)."""
        wid = str(work_id or "").strip()
        if not wid:
            raise ValueError("缺少作品编号")
        eff_kind = str(kind or "auto").strip().lower()
        if eff_kind not in ("auto", "image", "video", "gif"):
            raise ValueError("不支持的导出媒体类型")
        with self._lock:
            found = self.find_work(wid)
            if not found:
                raise ValueError("未找到该作品")
            sess, run, item = found
            is_video = item.get("mediaType") == "video" or bool(item.get("video"))
            has_caption = bool(
                str(item.get("captionedVideo") or "").strip()
                or str(item.get("captionedGif") or "").strip()
                or str(item.get("captionedImage") or "").strip()
            )
            candidates: list[tuple[str, bool]] = []
            if eff_kind == "gif":
                candidates = (
                    [("gif", True), ("captionedGif", False)]
                    if prefer_orig
                    else [("captionedGif", False), ("gif", True)]
                )
            elif is_video and eff_kind in ("auto", "video"):
                candidates = (
                    [("video", True), ("captionedVideo", False), ("gif", True), ("captionedGif", False)]
                    if prefer_orig
                    else [("captionedVideo", False), ("video", True), ("captionedGif", False), ("gif", True)]
                )
            else:
                candidates = (
                    [("image", True), ("captionedImage", False)]
                    if prefer_orig
                    else [("captionedImage", False), ("image", True)]
                )

            chosen_path: Path | None = None
            chosen_is_orig = True
            for field_key, is_orig_flag in candidates:
                raw_u = str(item.get(field_key) or "").strip()
                if not raw_u:
                    continue
                p = self.resolve_media_url(raw_u)
                if p is not None and p.is_file() and not _is_link_or_junction(p):
                    chosen_path = p
                    chosen_is_orig = is_orig_flag
                    break

            if chosen_path is None:
                raise ValueError("该作品的媒体文件不存在或已被移除")

            ext = chosen_path.suffix.lstrip(".").lower() or ("mp4" if is_video else "png")
            variant_suffix = ("-orig" if chosen_is_orig else "-cap") if has_caption else ""
            filename = self._build_export_name_for_item_locked(
                sess,
                run,
                item,
                ext=ext,
                variant_suffix=variant_suffix,
            )
            mime = (
                _EXPORT_MIME_MAP.get(chosen_path.suffix.lower())
                or mimetypes.guess_type(str(chosen_path))[0]
                or "application/octet-stream"
            )
            return {
                "path": chosen_path,
                "filename": filename,
                "mime": mime,
                "workId": wid,
                "isOrig": chosen_is_orig,
            }

    def _collect_works_zip_entries(self, work_ids: list[str]) -> tuple[list[tuple[str, list[tuple[Path, str]]]], int]:
        unique_ids = list(dict.fromkeys(str(w) for w in work_ids))
        if len(unique_ids) > 100:
            raise ValueError("单次打包导出最多支持 100 张作品")
        grouped: list[tuple[str, list[tuple[Path, str]]]] = []
        skipped_works = 0
        ptr = read_storage_pointer(self.state_dir)
        naming_preset = str(ptr.get("naming_preset") or "date_char_id")
        custom_tpl = str(ptr.get("custom_naming_template") or "")

        # Snapshot valid media paths under lock, then perform disk I/O & zip outside lock
        seen_arcnames: set[str] = set()

        def _unique_arcname(raw_name: str) -> str:
            p_name = Path(raw_name)
            stem_name = p_name.stem
            ext_name = p_name.suffix
            cand = f"{stem_name}{ext_name}"
            cand_key = unicodedata.normalize("NFC", cand).casefold()
            if cand_key not in seen_arcnames:
                seen_arcnames.add(cand_key)
                return cand
            n = 2
            while True:
                alt = f"{stem_name}_{n}{ext_name}"
                alt_key = unicodedata.normalize("NFC", alt).casefold()
                if alt_key not in seen_arcnames:
                    seen_arcnames.add(alt_key)
                    return alt
                n += 1

        with self._lock:
            for wid in unique_ids:
                found = self.find_work(wid)
                if not found:
                    skipped_works += 1
                    continue
                sess, run, item = found
                is_video = item.get("mediaType") == "video" or bool(item.get("video"))
                has_caption = bool(
                    str(item.get("captionedVideo") or "").strip()
                    or str(item.get("captionedGif") or "").strip()
                    or str(item.get("captionedImage") or "").strip()
                )
                work_files: list[tuple[Path, str]] = []
                if is_video:
                    mp4_path = None
                    used_cap_mp4 = False
                    if item.get("captionedVideo"):
                        mp4_path = self.resolve_media_url(str(item["captionedVideo"]))
                        used_cap_mp4 = mp4_path is not None
                    if mp4_path is None and item.get("video"):
                        mp4_path = self.resolve_media_url(str(item["video"]))
                    gif_path = None
                    used_cap_gif = False
                    if item.get("captionedGif"):
                        gif_path = self.resolve_media_url(str(item["captionedGif"]))
                        used_cap_gif = gif_path is not None
                    if gif_path is None and not used_cap_mp4 and item.get("gif"):
                        gif_path = self.resolve_media_url(str(item["gif"]))
                    if mp4_path is None and gif_path is None:
                        skipped_works += 1
                        continue
                    if mp4_path is not None:
                        ext = mp4_path.suffix.lstrip(".").lower() or "mp4"
                        vsuf = ("-cap" if used_cap_mp4 else "-orig") if has_caption else ""
                        fname = self._build_export_name_for_item_locked(
                            sess,
                            run,
                            item,
                            ext=ext,
                            variant_suffix=vsuf,
                            preset=naming_preset,
                            custom_template=custom_tpl,
                        )
                        work_files.append((mp4_path, _unique_arcname(fname)))
                    if gif_path is not None:
                        vsuf = ("-cap" if used_cap_gif else "-orig") if has_caption else ""
                        fname = self._build_export_name_for_item_locked(
                            sess,
                            run,
                            item,
                            ext="gif",
                            variant_suffix=vsuf,
                            preset=naming_preset,
                            custom_template=custom_tpl,
                        )
                        work_files.append((gif_path, _unique_arcname(fname)))
                else:
                    path = None
                    used_cap = False
                    if item.get("captionedImage"):
                        path = self.resolve_media_url(str(item["captionedImage"]))
                        used_cap = path is not None
                    if path is None and item.get("image"):
                        path = self.resolve_media_url(str(item["image"]))
                    if path is None:
                        skipped_works += 1
                        continue
                    ext = path.suffix.lstrip(".").lower() or "png"
                    vsuf = ("-cap" if used_cap else "-orig") if has_caption else ""
                    fname = self._build_export_name_for_item_locked(
                        sess,
                        run,
                        item,
                        ext=ext,
                        variant_suffix=vsuf,
                        preset=naming_preset,
                        custom_template=custom_tpl,
                    )
                    work_files.append((path, _unique_arcname(fname)))
                grouped.append((wid, work_files))

        if not grouped:
            raise ValueError("未找到可导出的有效作品")
        return grouped, skipped_works

    @staticmethod
    def _estimate_zip_bytes(grouped: list[tuple[str, list[tuple[Path, str]]]]) -> int:
        total = 0
        for _wid, work_files in grouped:
            for p, _arc in work_files:
                try:
                    if not _is_link_or_junction(p) and p.is_file():
                        total += int(p.stat().st_size)
                except OSError:
                    continue
        return total

    def stream_works_zip_to_path(
        self,
        work_ids: list[str],
        dest_path: Path,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Stream a works ZIP directly to `dest_path` via sibling temp + atomic replace (P2 / W-11)."""
        grouped, skipped_count = self._collect_works_zip_entries(work_ids)
        dst = Path(dest_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        est_bytes = self._estimate_zip_bytes(grouped)
        _check_disk_space_available(
            dst.parent,
            max(est_bytes + _ZIP_WRITE_HEADROOM_BYTES, int(est_bytes * 1.05)),
            message="目标磁盘空间不足，无法打包导出，请清理空间或更换导出位置",
        )
        tmp_path: Path | None = None
        written_count = 0
        try:
            with tempfile.NamedTemporaryFile(
                dir=str(dst.parent),
                prefix=f".{dst.name[:24]}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED) as zf:
                for _wid, work_files in grouped:
                    if callable(cancel_check) and cancel_check():
                        raise InterruptedError("已取消打包导出")
                    wrote_any = False
                    for path, arcname in work_files:
                        if callable(cancel_check) and cancel_check():
                            raise InterruptedError("已取消打包导出")
                        try:
                            if not _is_link_or_junction(path) and path.is_file():
                                zf.write(path, arcname=arcname)
                                wrote_any = True
                        except OSError as exc:
                            _log.warning("Skipping missing or unreadable file during ZIP export path=%s err=%s", path, exc)
                    if wrote_any:
                        written_count += 1
                    else:
                        skipped_count += 1
            if written_count == 0:
                raise ValueError("导出过程中作品文件已被移除，未找到可导出的有效作品")
            try:
                with open(tmp_path, "r+b") as sync_fh:
                    os.fsync(sync_fh.fileno())
            except OSError:
                pass
            replace_file_with_retry(tmp_path, dst, retries=8, base_delay=0.04)
            tmp_path = None
            bytes_size = dst.stat().st_size if dst.is_file() else 0
            return {
                "ok": True,
                "path": str(dst),
                "writtenCount": written_count,
                "skippedCount": skipped_count,
                "bytesSize": int(bytes_size),
            }
        except Exception:
            if tmp_path is not None:
                unlink_file_with_retry(tmp_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            raise

    def build_works_zip_file(self, work_ids: list[str]) -> tuple[Path, int, int]:
        grouped, skipped_count = self._collect_works_zip_entries(work_ids)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        est_bytes = self._estimate_zip_bytes(grouped)
        _check_disk_space_available(
            self.tmp_dir,
            max(est_bytes + _ZIP_WRITE_HEADROOM_BYTES, int(est_bytes * 1.05)),
            message="临时缓存所在磁盘空间不足，无法打包导出，请先清理空间",
        )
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
                for _wid, work_files in grouped:
                    wrote_any = False
                    for path, arcname in work_files:
                        try:
                            if not _is_link_or_junction(path) and path.is_file():
                                zf.write(path, arcname=arcname)
                                wrote_any = True
                        except OSError as exc:
                            _log.warning("Skipping missing or unreadable file during ZIP export path=%s err=%s", path, exc)
                    if wrote_any:
                        written_count += 1
                    else:
                        skipped_count += 1
            if written_count == 0:
                raise ValueError("导出过程中作品文件已被移除，未找到可导出的有效作品")
            return tmp_path, written_count, skipped_count
        except Exception:
            if tmp_path is not None:
                unlink_file_with_retry(tmp_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
            raise

    def build_works_zip(self, work_ids: list[str]) -> bytes:
        tmp_zip, _written, _skipped = self.build_works_zip_file(work_ids)
        try:
            return tmp_zip.read_bytes()
        finally:
            unlink_file_with_retry(tmp_zip, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
