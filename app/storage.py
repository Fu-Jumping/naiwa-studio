"""Persistent local storage under `_local/studio_data/` (strictly gitignored).

Handles atomic JSON persistence for sessions, works, custom characters, user settings,
safe image uploads (MIME/Pillow verification + size limit), and real ZIP batch exports.
"""

from __future__ import annotations

import io
import json
import os
import re
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

from PIL import Image

from app.captioner import render_captioned_image
from app.presets_loader import PresetBundle

MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_IMAGE_PIXELS = 25_000_000  # 25 MP decompression bomb guard
MAX_IMAGE_AXIS = 10_000
ALLOWED_UPLOAD_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
ALLOWED_DATA_MEDIA_SUBDIRS = {"outputs", "captioned", "uploads", "custom_chars", "tmp"}
ALLOWED_MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def _validate_cloud_base_url(raw: str) -> str:
    clean = (raw or "").strip().rstrip("/")
    if not clean:
        return ""
    import urllib.parse
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme == "https" and parsed.netloc:
        return clean
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        return clean
    raise ValueError("云端接口地址必须使用 https://（或本机 http://127.0.0.1 / localhost）")


def _validate_local_endpoint(raw: str) -> str:
    clean = (raw or "").strip().rstrip("/")
    if not clean:
        return ""
    import urllib.parse
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        return clean
    raise ValueError("本地服务地址仅允许指向本机回环地址（127.0.0.1 / localhost）")


def mask_secret(secret: str) -> str:
    clean = (secret or "").strip()
    if not clean:
        return ""
    if len(clean) <= 12:
        return "****"
    return f"****{clean[-4:]}"


def crop_square_front_thumb(sheet_path: Path, out_thumb: Path) -> Path:
    """Crop the left-third front view from a pure-white 3-view sheet into a clean 512x512 square."""
    out_thumb.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(sheet_path) as raw:
        im = raw.convert("RGB")
    w, h = im.size
    left_crop = im.crop((0, 0, max(1, int(w * 0.365)), h))
    px = left_crop.load()
    cw, ch = left_crop.size
    min_x, min_y, max_x, max_y = cw, ch, 0, 0
    for y in range(0, ch, 2):
        for x in range(0, cw, 2):
            r, g, b = px[x, y]
            if r < 245 or g < 245 or b < 245:
                if x < min_x:
                    min_x = x
                if y < min_y:
                    min_y = y
                if x > max_x:
                    max_x = x
                if y > max_y:
                    max_y = y
    if max_x <= min_x or max_y <= min_y:
        # Fallback center square crop
        side = min(w, h)
        cx, cy = w // 2, h // 2
        im.crop((cx - side // 2, cy - side // 2, cx + side // 2, cy + side // 2)).resize(
            (512, 512), Image.Resampling.LANCZOS
        ).save(out_thumb, "PNG")
        return out_thumb

    bw = max_x - min_x
    bh = max_y - min_y
    side = max(64, int(max(bw, bh) * 1.18))
    cx = (min_x + max_x) // 2
    cy = (min_y + max_y) // 2
    canvas = Image.new("RGB", (side, side), (255, 255, 255))
    canvas.paste(left_crop, (side // 2 - cx, side // 2 - cy))
    canvas.resize((512, 512), Image.Resampling.LANCZOS).save(out_thumb, "PNG")
    return out_thumb


class StudioStorage:
    def __init__(self, repo_root: Path, presets: PresetBundle, data_dir: Path | None = None) -> None:
        self.repo_root = repo_root.resolve()
        self.presets = presets
        self.data_dir = (data_dir or (self.repo_root / "_local" / "studio_data")).resolve()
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
        self._lock = threading.RLock()

        self._settings = self._load_or_init_settings()
        self._custom_chars = self._load_or_init_custom_chars()
        self._sessions = self._load_or_init_sessions()

    def _atomic_write_json(self, path: Path, payload: Any) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def _load_or_init_settings(self) -> dict[str, Any]:
        defaults = {
            "layout": "chat",
            "color_scheme": "light dark",
            "submit_key": "enter",
            "queue_mode": "queue",
            "keep_versions": True,
            "prevent_sleep": True,
            "auto_yield_bg": True,
            "auto_yield_light": True,
            "channel": self.presets.defaults.get("channel", "local_qwen"),
            "quality": self.presets.defaults.get("quality", "turbo"),
            "local_qil_path": "",
            "local_endpoint": os.environ.get("NAIWA_LOCAL_ENDPOINT", "http://127.0.0.1:8188"),
            "cloud_api_base": os.environ.get("NAIWA_CLOUD_API_BASE", "https://api.openai.com/v1"),
            "cloud_model": os.environ.get("NAIWA_CLOUD_MODEL", "gpt-image-1"),
            "cloud_api_key": "",
            "onboarding_done": False,
        }
        if self._settings_file.is_file():
            try:
                saved = json.loads(self._settings_file.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    defaults.update(saved)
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
                "charIds": ["naiwa"],
                "genMode": "single",
                "genCount": 1,
                "styleMode": "world",
                "worldId": "amber_noir_film",
                "customStyleText": "",
                "styleRefUrl": "",
                "ratio": "3:4",
                "scenePresetId": "rainy_store",
                "scene": "深夜下着小雨的便利店门口，双手捧着一杯冒热气的热饮站在屋檐下发呆，橱窗暖光倒映在湿漉漉的地面上",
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
                "charIds": ["naiwa", "xiaonaiwa", "naidan", "naishu", "naimao"],
                "genMode": "batch",
                "genCount": 1,
                "styleMode": "world",
                "worldId": "impressionist_oil",
                "customStyleText": "",
                "styleRefUrl": "",
                "ratio": "3:4",
                "scenePresetId": "pond_fishing",
                "scene": "按各自选定艺术流派呈现轻松治愈的日常瞬间，保持标准角色比例与表情神态",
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
                "charIds": ["xiaonaiwa"],
                "genMode": "single",
                "genCount": 4,
                "styleMode": "world",
                "worldId": "azure_horizon",
                "customStyleText": "",
                "styleRefUrl": "",
                "ratio": "3:4",
                "scenePresetId": "free",
                "scene": "戴着黑色头戴式耳机，坐在晴空白云倒映的浅水湖面小木凳上仰望远处的白色积雨云",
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
                "charIds": ["naiwa", "naifen"],
                "genMode": "group",
                "genCount": 1,
                "styleMode": "world",
                "worldId": "pastel_mist",
                "customStyleText": "",
                "styleRefUrl": "",
                "ratio": "3:4",
                "scenePresetId": "free",
                "scene": "大奶蛙和奶粉并排坐在晨雾草地的格子野餐布上开心碰杯喝草莓牛奶",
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
        ]

    def _load_or_init_sessions(self) -> list[dict[str, Any]]:
        if self._sessions_file.is_file():
            try:
                saved = json.loads(self._sessions_file.read_text(encoding="utf-8"))
                if isinstance(saved, list) and len(saved) > 0:
                    return saved
            except (OSError, json.JSONDecodeError):
                pass
        seeded = self._seed_default_sessions()
        self._atomic_write_json(self._sessions_file, seeded)
        return seeded

    # ---- Settings ----
    def get_internal_settings(self) -> dict[str, Any]:
        with self._lock:
            eff = dict(self._settings)
            # Only fall back to env cloud API key if cloud_api_base matches env (prevents key exfiltration on base change!)
            env_base = os.environ.get("NAIWA_CLOUD_API_BASE", "").strip().rstrip("/")
            cur_base = str(eff.get("cloud_api_base") or "").strip().rstrip("/")
            if not eff.get("cloud_api_key") and (not env_base or cur_base == env_base):
                eff["cloud_api_key"] = os.environ.get("NAIWA_CLOUD_API_KEY", "")
            if not eff.get("local_qil_path"):
                eff["local_qil_path"] = os.environ.get("NAIWA_QIL_PATH", "")
            return eff

    def get_public_settings(self) -> dict[str, Any]:
        with self._lock:
            pub = self.get_internal_settings()
            raw_key = str(pub.pop("cloud_api_key", "") or "")
            pub["cloud_api_key_masked"] = mask_secret(raw_key)
            pub["cloud_api_key_set"] = bool(raw_key.strip())
            return pub

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "layout", "color_scheme", "submit_key", "queue_mode", "keep_versions",
            "prevent_sleep", "auto_yield_bg", "auto_yield_light", "channel", "quality",
            "local_qil_path", "local_endpoint", "cloud_api_base", "cloud_model",
            "cloud_api_key", "onboarding_done",
        }
        with self._lock:
            new_base = patch.get("cloud_api_base")
            new_key = patch.get("cloud_api_key")
            has_fresh_key = isinstance(new_key, str) and bool(new_key.strip()) and "****" not in new_key

            if "cloud_api_base" in patch:
                validated_base = _validate_cloud_base_url(str(new_base or ""))
                # Prevent API key exfiltration: changing cloud_api_base without providing a new key clears stored key
                if validated_base != self._settings.get("cloud_api_base", "") and not has_fresh_key:
                    self._settings["cloud_api_key"] = ""
                self._settings["cloud_api_base"] = validated_base

            if "local_qil_path" in patch:
                qpath = str(patch["local_qil_path"] or "").strip()
                if qpath:
                    from app.setup_manager import is_safe_qil_path
                    if not is_safe_qil_path(qpath):
                        raise ValueError("本地千问程序路径必须是本机已存在的 qil 或 qil.exe（不支持网络路径或符号链接）")
                self._settings["local_qil_path"] = qpath

            if "local_endpoint" in patch:
                self._settings["local_endpoint"] = _validate_local_endpoint(str(patch["local_endpoint"] or ""))

            for k, v in patch.items():
                if k not in allowed or k in ("cloud_api_base", "local_qil_path", "local_endpoint"):
                    continue
                if k == "cloud_api_key":
                    if isinstance(v, str) and "****" in v:
                        continue
                    self._settings["cloud_api_key"] = str(v or "").strip()
                    continue
                self._settings[k] = v
            self._atomic_write_json(self._settings_file, self._settings)
            return self.get_public_settings()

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
        cid = f"custom_{uuid.uuid4().hex[:10]}"
        cdir = self.custom_chars_dir / cid
        cdir.mkdir(parents=True, exist_ok=True)
        sheet_dst = cdir / "sheet.png"
        thumb_dst = cdir / "front.png"
        with Image.open(preview_sheet_path) as im:
            im.convert("RGB").save(sheet_dst, "PNG")
        crop_square_front_thumb(sheet_dst, thumb_dst)

        base_char = self.presets.get_variant(base_char_id)
        record = {
            "id": cid,
            "name": name,
            "en_name": cid,
            "anatomy": base_char.get("anatomy", "biped"),
            "sheet_path": f"data/custom_chars/{cid}/sheet.png",
            "thumb_path": f"data/custom_chars/{cid}/front.png",
            "sample_image": f"data/custom_chars/{cid}/front.png",
            "identity_anchor": f"名为{name}的自创奶家族角色，融合{trait}特征",
            "anatomy_hint": base_char.get("anatomy_hint", "自然站姿或坐姿"),
            "default_style": base_char.get("default_style", "amber_noir_film"),
            "is_custom": True,
        }
        with self._lock:
            self._custom_chars.append(record)
            self._atomic_write_json(self._custom_chars_file, self._custom_chars)
        return record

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
                clean = img.convert("RGB")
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
        clean = (url_path or "").strip().lstrip("/").replace("\\", "/")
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
                    return s
            return None

    def create_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            char_ids = payload.get("charIds") or [self.presets.defaults["char_id"]]
            ch = self.presets.get_variant(char_ids[0], self._custom_chars)
            sid = f"s_{uuid.uuid4().hex[:10]}"
            now = int(time.time())
            sess = {
                "id": sid,
                "title": str(payload.get("title") or f"新创作 · {ch['name']}")[:40],
                "charIds": list(char_ids),
                "genMode": payload.get("genMode", "single"),
                "genCount": int(payload.get("genCount", 1)),
                "styleMode": payload.get("styleMode", "world"),
                "worldId": payload.get("worldId", self.presets.defaults["style_id"]),
                "customStyleText": str(payload.get("customStyleText", "")),
                "styleRefUrl": str(payload.get("styleRefUrl", "")),
                "ratio": payload.get("ratio", self.presets.defaults["ratio"]),
                "scenePresetId": payload.get("scenePresetId", "free"),
                "scene": str(payload.get("scene", "")),
                "activeRunIndex": 0,
                "runs": [
                    {
                        "id": f"r_{uuid.uuid4().hex[:8]}",
                        "kind": "single",
                        "createdAt": now,
                        "items": [
                            {
                                "id": f"w_{uuid.uuid4().hex[:10]}",
                                "charId": ch["id"],
                                "label": ch["name"],
                                "image": ch["sample_image"],
                                "starred": False,
                                "captionStyle": "none",
                                "captionText": "",
                                "captionedImage": "",
                            }
                        ],
                    }
                ],
            }
            self._sessions.insert(0, sess)
            self._atomic_write_json(self._sessions_file, self._sessions)
            return json.loads(json.dumps(sess))

    def begin_run_in_session(
        self,
        session_id: str | None,
        run_meta: dict[str, Any],
        keep_versions: bool = True,
    ) -> tuple[str, str, int]:
        with self._lock:
            sess = self.get_session(session_id) if session_id else (self._sessions[0] if self._sessions else None)
            if sess is None:
                sess = self.create_session(run_meta)
                sess = self.get_session(sess["id"])
            assert sess is not None

            if "styleRefUrl" in run_meta and run_meta["styleRefUrl"]:
                if not self.resolve_media_url(str(run_meta["styleRefUrl"])):
                    run_meta = dict(run_meta)
                    run_meta["styleRefUrl"] = ""
            # Update session state metadata & auto-name blank sessions from scene prompt
            for k in ("charIds", "genMode", "genCount", "styleMode", "worldId", "customStyleText", "styleRefUrl", "ratio", "scenePresetId", "scene"):
                if k in run_meta:
                    sess[k] = run_meta[k]
            scene_str = str(run_meta.get("scene") or "").strip()
            if scene_str and str(sess.get("title") or "").startswith("新创作"):
                ch = self.presets.get_variant((run_meta.get("charIds") or ["naiwa"])[0], self._custom_chars)
                sess["title"] = f"{scene_str[:12]} · {ch['name']}"

            run_id = f"r_{uuid.uuid4().hex[:10]}"
            new_run = {
                "id": run_id,
                "kind": run_meta.get("kind", "single"),
                "createdAt": int(time.time()),
                "items": [],
            }
            if keep_versions or not sess["runs"]:
                sess["runs"].append(new_run)
                sess["activeRunIndex"] = len(sess["runs"]) - 1
            else:
                idx = max(0, min(int(sess.get("activeRunIndex", 0)), len(sess["runs"]) - 1))
                sess["runs"][idx] = new_run
                sess["activeRunIndex"] = idx

            self._atomic_write_json(self._sessions_file, self._sessions)
            return sess["id"], run_id, sess["activeRunIndex"]

    def append_item_to_run(self, session_id: str, run_id: str, item: dict[str, Any]) -> None:
        with self._lock:
            sess = self.get_session(session_id)
            if not sess:
                return
            for run in sess["runs"]:
                if run["id"] == run_id:
                    run["items"].append(item)
                    self._atomic_write_json(self._sessions_file, self._sessions)
                    return

    def discard_empty_run(self, session_id: str | None, run_id: str | None) -> bool:
        """Remove a run that failed or was cancelled before producing any image."""
        if not session_id or not run_id:
            return False
        with self._lock:
            sess = self.get_session(session_id)
            if not sess:
                return False
            idx = next((i for i, r in enumerate(sess["runs"]) if r["id"] == run_id and not r.get("items")), -1)
            if idx < 0:
                return False
            if len(sess["runs"]) > 1:
                sess["runs"].pop(idx)
                sess["activeRunIndex"] = max(0, min(sess["activeRunIndex"], len(sess["runs"]) - 1))
                self._atomic_write_json(self._sessions_file, self._sessions)
                return True
            return False

    def replace_work_image(
        self,
        work_id: str,
        new_image_url: str,
        extra_fields: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            for sess in self._sessions:
                for run in sess["runs"]:
                    for item in run["items"]:
                        if item["id"] == work_id:
                            item["image"] = new_image_url
                            item["captionedImage"] = ""
                            if extra_fields:
                                for k in ("seed", "elapsedSec", "channel", "strategy", "charIds"):
                                    if k in extra_fields and extra_fields[k] is not None:
                                        item[k] = extra_fields[k]
                            if item.get("captionStyle", "none") != "none" and item.get("captionText"):
                                self._render_caption_locked(item)
                            self._atomic_write_json(self._sessions_file, self._sessions)
                            return dict(item)
            return None

    def find_work(self, work_id: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
        with self._lock:
            for sess in self._sessions:
                for run in sess["runs"]:
                    for item in run["items"]:
                        if item["id"] == work_id:
                            return sess, run, item
            return None

    def toggle_work_star(self, work_id: str, starred: bool | None = None) -> dict[str, Any] | None:
        with self._lock:
            found = self.find_work(work_id)
            if not found:
                return None
            _, _, item = found
            item["starred"] = (not item.get("starred", False)) if starred is None else bool(starred)
            self._atomic_write_json(self._sessions_file, self._sessions)
            return dict(item)

    def batch_star_works(self, work_ids: list[str], starred: bool) -> int:
        id_set = set(work_ids)
        changed = 0
        with self._lock:
            for sess in self._sessions:
                for run in sess["runs"]:
                    for item in run["items"]:
                        if item["id"] in id_set:
                            item["starred"] = bool(starred)
                            changed += 1
            if changed:
                self._atomic_write_json(self._sessions_file, self._sessions)
        return changed

    def _render_caption_locked(self, item: dict[str, Any]) -> None:
        style = str(item.get("captionStyle", "none"))
        text = str(item.get("captionText", "")).strip()
        if style == "none" or not text:
            item["captionedImage"] = ""
            return
        src = self.resolve_media_url(item["image"])
        if not src:
            item["captionedImage"] = ""
            return
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(item["id"]))[:32] or "work"
        fname = f"cap_{safe_id}_{uuid.uuid4().hex[:6]}.png"
        dst = self.captioned_dir / fname
        render_captioned_image(src, dst, style, text)
        item["captionedImage"] = f"data/captioned/{fname}"

    def apply_work_caption(self, work_id: str, style: str, text: str) -> dict[str, Any] | None:
        with self._lock:
            found = self.find_work(work_id)
            if not found:
                return None
            _, _, item = found
            item["captionStyle"] = style if style in ("none", "redbar", "whitebar", "topstroke") else "none"
            item["captionText"] = (text or "").strip()[:80]
            self._render_caption_locked(item)
            self._atomic_write_json(self._sessions_file, self._sessions)
            return dict(item)

    def delete_works(self, work_ids: list[str]) -> int:
        id_set = set(work_ids)
        removed = 0
        with self._lock:
            for si in range(len(self._sessions) - 1, -1, -1):
                sess = self._sessions[si]
                for ri in range(len(sess["runs"]) - 1, -1, -1):
                    run = sess["runs"][ri]
                    before = len(run["items"])
                    run["items"] = [it for it in run["items"] if it["id"] not in id_set]
                    removed += before - len(run["items"])
                    if not run["items"]:
                        if len(sess["runs"]) > 1:
                            sess["runs"].pop(ri)
                            sess["activeRunIndex"] = max(0, min(sess["activeRunIndex"], len(sess["runs"]) - 1))
                        elif len(self._sessions) > 1:
                            self._sessions.pop(si)
                            break
                        else:
                            run["items"].append(
                                {
                                    "id": f"w_{uuid.uuid4().hex[:10]}",
                                    "charId": "naiwa",
                                    "label": "大奶蛙",
                                    "image": "assets/showcase/rainy_store_naiwa.png",
                                    "starred": False,
                                    "captionStyle": "none",
                                    "captionText": "",
                                    "captionedImage": "",
                                }
                            )
            if removed:
                self._atomic_write_json(self._sessions_file, self._sessions)
        return removed

    def delete_run(self, session_id: str, run_id: str) -> bool:
        with self._lock:
            sess = self.get_session(session_id)
            if not sess or len(sess["runs"]) <= 1:
                return False
            idx = next((i for i, r in enumerate(sess["runs"]) if r["id"] == run_id), -1)
            if idx < 0:
                return False
            sess["runs"].pop(idx)
            sess["activeRunIndex"] = max(0, min(sess["activeRunIndex"], len(sess["runs"]) - 1))
            self._atomic_write_json(self._sessions_file, self._sessions)
            return True

    def build_works_zip(self, work_ids: list[str]) -> bytes:
        buf = io.BytesIO()
        safe_re = re.compile(r"[^\w\u4e00-\u9fff-]+")
        # Deduplicate & cap at 100 works to prevent ZIP memory DoS
        unique_ids = list(dict.fromkeys(str(w) for w in work_ids))[:100]
        with self._lock, zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            idx = 0
            for wid in unique_ids:
                found = self.find_work(wid)
                if not found:
                    continue
                sess, _, item = found
                target_url = item.get("captionedImage") or item.get("image") or ""
                path = self.resolve_media_url(target_url)
                if not path:
                    continue
                idx += 1
                ch = self.presets.get_variant(item.get("charId", "naiwa"), self._custom_chars)
                slug = safe_re.sub("_", f"{ch['name']}_{item.get('label', '')}").strip("_") or "naiwa"
                tail = safe_re.sub("", wid[-6:]) or str(idx)
                ext = path.suffix.lower() or ".png"
                arcname = f"{idx:02d}_{slug}_{tail}{ext}"
                zf.write(path, arcname=arcname)
        return buf.getvalue()
