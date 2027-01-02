"""Load and validate Naiwa Studio V2 presets from `presets/*.json`."""

from __future__ import annotations

import copy
import json
import math
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VALID_ANATOMIES = frozenset({"biped", "quadruped", "armless"})
VALID_VIDEO_MODES = frozenset({"i2v", "fl2v", "r2v", "t2v"})
VALID_VIDEO_HAND_USES = frozenset({"none", "one", "two"})
VALID_VIDEO_PRICE_UNITS = frozenset({"sec", "clip"})
VALID_GEN_MODES = frozenset({"single", "batch", "group"})
VALID_CAPTION_MODES = frozenset({"none", "overlay", "frame"})
# Kept in sync with app.storage to avoid circular imports during startup validation
VALID_CLOUD_PROTOCOLS = frozenset({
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
})
VALID_AUTH_MODES = frozenset({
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
})
VALID_KEY_POOL_MODES = frozenset({"client_rotate", "raw_passthrough"})
# Shared vocabulary linking outfits/actions to style scenes when the user leaves the scene empty
VALID_SCENE_TAGS = frozenset({
    "water", "rain", "food", "ramen", "drink", "cozy", "work", "vista", "sunny", "street", "explore", "show",
})


def _is_pos_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val > 0


def _is_finite_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _require_dict(val: Any, label: str) -> dict[str, Any]:
    if not isinstance(val, dict):
        raise ValueError(f"{label} 必须是 JSON 对象")
    return val


def _require_list(val: Any, label: str, allow_empty: bool = False) -> list[Any]:
    if not isinstance(val, list):
        raise ValueError(f"{label} 必须是数组")
    if not allow_empty and not val:
        raise ValueError(f"{label} 不能为空")
    return val


def _require_non_empty_str(val: Any, label: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{label} 必须是非空字符串")
    return val


def _require_strict_str(val: Any, label: str) -> str:
    if not isinstance(val, str) or not val.strip() or val != val.strip():
        raise ValueError(f"{label} 必须是不含首尾空白的非空字符串：{val!r}")
    return val


def _require_http_url(val: Any, label: str) -> str:
    url = _require_strict_str(val, label)
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError(f"{label} 必须以 http:// 或 https:// 开头：{url!r}")
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise ValueError(f"{label} 格式无效：{url!r}") from exc
    if not parsed.netloc:
        raise ValueError(f"{label} 缺少有效主机名：{url!r}")
    return url


def _load_json_dict(path: Path, label: str) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8-sig")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"预设文件 {label} JSON 格式错误：{exc}") from exc
    return _require_dict(data, label)


def _check_unique_ids(items: list[Any], label: str, *, case_insensitive: bool = False) -> set[str]:
    seen: set[str] = set()
    seen_keys: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError(f"{label} 中的元素必须是对象")
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip() or raw_id != raw_id.strip():
            raise ValueError(f"{label} 存在空、非字符串或含首尾空白的 id：{raw_id!r}")
        dedup_key = raw_id.lower() if case_insensitive else raw_id
        if dedup_key in seen_keys:
            raise ValueError(f"{label} 存在重复 id：{raw_id}")
        seen.add(raw_id)
        seen_keys.add(dedup_key)
    return seen


def _check_scene_tags(val: Any, label: str, required: bool) -> None:
    if val is None and not required:
        return
    if not isinstance(val, list):
        raise ValueError(f"{label} 必须是数组")
    for tag in val:
        if not isinstance(tag, str) or tag not in VALID_SCENE_TAGS:
            raise ValueError(f"{label} 包含未登记的标签：{tag!r}")
    if len(set(val)) != len(val):
        raise ValueError(f"{label} 存在重复标签")


@dataclass(frozen=True)
class PresetBundle:
    repo_root: Path
    variants: list[dict[str, Any]]
    custom_template: dict[str, Any]
    style_categories: list[dict[str, Any]]
    styles: list[dict[str, Any]]
    scenes: list[dict[str, Any]]
    action_categories: list[dict[str, Any]]
    actions: list[dict[str, Any]]
    outfit_categories: list[dict[str, Any]]
    outfits: list[dict[str, Any]]
    creation_types: list[dict[str, Any]]
    aspect_ratios: list[dict[str, Any]]
    generation_counts: list[int]
    quality_presets: list[dict[str, Any]]
    caption_styles: list[dict[str, Any]]
    channels: list[dict[str, Any]]
    defaults: dict[str, Any]
    video_models: dict[str, Any] = field(default_factory=dict)
    image_models: dict[str, Any] = field(default_factory=dict)

    def get_variant(
        self,
        variant_id: str,
        custom_chars: list[dict[str, Any]] | None = None,
        strict: bool = False,
    ) -> dict[str, Any]:
        for item in self.variants:
            if item["id"] == variant_id:
                return copy.deepcopy(item)
        if custom_chars:
            for item in custom_chars:
                if isinstance(item, dict) and item.get("id") == variant_id:
                    return copy.deepcopy(item)
        if strict:
            raise ValueError(f"未知的角色标识：{variant_id}")
        default_id = self.defaults.get("char_id")
        for item in self.variants:
            if item["id"] == default_id:
                return copy.deepcopy(item)
        return copy.deepcopy(self.variants[0])

    def get_style(self, style_id: str, strict: bool = False) -> dict[str, Any]:
        for item in self.styles:
            if item["id"] == style_id:
                return copy.deepcopy(item)
        if strict:
            raise ValueError(f"未知的风格标识：{style_id}")
        default_id = self.defaults.get("style_id")
        for item in self.styles:
            if item["id"] == default_id:
                return copy.deepcopy(item)
        return copy.deepcopy(self.styles[0])

    def get_ratio(self, ratio_id: str, strict: bool = False) -> dict[str, Any]:
        for item in self.aspect_ratios:
            if item["id"] == ratio_id:
                return copy.deepcopy(item)
        if strict:
            raise ValueError(f"不支持的构图比例：{ratio_id}")
        default_id = self.defaults.get("ratio", "3:4")
        for item in self.aspect_ratios:
            if item["id"] == default_id:
                return copy.deepcopy(item)
        return copy.deepcopy(self.aspect_ratios[0])

    def get_quality(self, quality_id: str, strict: bool = False) -> dict[str, Any]:
        for item in self.quality_presets:
            if item["id"] == quality_id:
                return copy.deepcopy(item)
        if strict:
            raise ValueError(f"不支持的画质档位：{quality_id}")
        default_id = self.defaults.get("quality", "turbo")
        for item in self.quality_presets:
            if item["id"] == default_id:
                return copy.deepcopy(item)
        return copy.deepcopy(self.quality_presets[0])

    def get_action(self, action_id: str, strict: bool = False) -> dict[str, Any]:
        for item in self.actions:
            if item["id"] == action_id:
                return copy.deepcopy(item)
        if strict:
            raise ValueError(f"未知的动作预设：{action_id}")
        default_id = self.defaults.get("action_id")
        for item in self.actions:
            if item["id"] == default_id:
                return copy.deepcopy(item)
        return copy.deepcopy(self.actions[0])

    def get_outfit(self, outfit_id: str, strict: bool = False) -> dict[str, Any]:
        for item in self.outfits:
            if item["id"] == outfit_id:
                return copy.deepcopy(item)
        if strict:
            raise ValueError(f"未知的装扮与道具预设：{outfit_id}")
        default_id = self.defaults.get("outfit_id")
        for item in self.outfits:
            if item["id"] == default_id:
                return copy.deepcopy(item)
        return copy.deepcopy(self.outfits[0])

    def get_video_provider(self, provider_id: str, strict: bool = False) -> dict[str, Any]:
        providers = self.video_models.get("providers") or []
        for item in providers:
            if item.get("id") == provider_id:
                return copy.deepcopy(item)
        if strict:
            raise ValueError(f"未知的视频接口平台：{provider_id}")
        default_pid = (self.video_models.get("defaults") or {}).get("provider")
        for item in providers:
            if item.get("id") == default_pid:
                return copy.deepcopy(item)
        return copy.deepcopy(providers[0]) if providers else {}

    def get_video_motion_preset(self, motion_id: str, strict: bool = False) -> dict[str, Any]:
        motions = self.video_models.get("motion_presets") or []
        for item in motions:
            if item.get("id") == motion_id:
                return copy.deepcopy(item)
        if strict:
            raise ValueError(f"未知的视频动作预设：{motion_id}")
        default_mid = (self.video_models.get("defaults") or {}).get("motion_preset_id")
        for item in motions:
            if item.get("id") == default_mid:
                return copy.deepcopy(item)
        return copy.deepcopy(motions[0]) if motions else {}

    def get_default_scene_for_style(self, style_id: str | None) -> dict[str, Any] | None:
        """Return the signature scene declared by `styles.json[].default_scene_id`, or None."""
        style = next((s for s in self.styles if s.get("id") == style_id), None)
        if not style:
            return None
        def_id = style.get("default_scene_id")
        for sc in self.scenes:
            if sc.get("id") == def_id and sc.get("style_id") == style_id:
                return copy.deepcopy(sc)
        return None

    def get_scenes_for_style(self, style_id: str | None) -> list[dict[str, Any]]:
        """Return `free` plus scenes belonging exclusively to `style_id`."""
        return copy.deepcopy([
            sc for sc in self.scenes
            if sc.get("id") == "free" or (style_id and sc.get("style_id") == style_id)
        ])

    def resolve_path(self, rel_or_abs: str | Path) -> Path:
        if not isinstance(rel_or_abs, (str, Path)) or not str(rel_or_abs).strip():
            raise ValueError("预设资源路径不能为空")
        if "\x00" in str(rel_or_abs):
            raise ValueError("预设资源路径包含非法空字符")
        root = self.repo_root.resolve()
        p = Path(rel_or_abs)
        resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"预设资源路径越界：{rel_or_abs}")
        return resolved

    def to_public_dict(self) -> dict[str, Any]:
        return copy.deepcopy({
            "variants": self.variants,
            "custom_template": self.custom_template,
            "style_categories": self.style_categories,
            "styles": self.styles,
            "scenes": self.scenes,
            "action_categories": self.action_categories,
            "actions": self.actions,
            "outfit_categories": self.outfit_categories,
            "outfits": self.outfits,
            "creation_types": self.creation_types,
            "aspect_ratios": self.aspect_ratios,
            "generation_counts": self.generation_counts,
            "quality_presets": self.quality_presets,
            "caption_styles": self.caption_styles,
            "channels": self.channels,
            "defaults": self.defaults,
            "video_models": self.video_models,
            "image_models": self.image_models,
        })


def load_presets(repo_root: Path) -> PresetBundle:
    root = repo_root.resolve()
    presets_dir = root / "presets"
    variants_raw = _load_json_dict(presets_dir / "variants.json", "variants.json")
    styles_raw = _load_json_dict(presets_dir / "styles.json", "styles.json")
    scenes_raw = _load_json_dict(presets_dir / "scenes.json", "scenes.json")
    actions_raw = _load_json_dict(presets_dir / "actions.json", "actions.json")
    outfits_raw = _load_json_dict(presets_dir / "outfits.json", "outfits.json")
    params_raw = _load_json_dict(presets_dir / "params.json", "params.json")
    video_models_raw = _load_json_dict(presets_dir / "video_models.json", "video_models.json")
    image_models_raw = _load_json_dict(presets_dir / "image_models.json", "image_models.json")

    for fname, raw in (
        ("variants.json", variants_raw),
        ("styles.json", styles_raw),
        ("scenes.json", scenes_raw),
        ("actions.json", actions_raw),
        ("outfits.json", outfits_raw),
        ("params.json", params_raw),
        ("video_models.json", video_models_raw),
        ("image_models.json", image_models_raw),
    ):
        if raw.get("schema_version") != "2.0":
            raise ValueError(f"预设文件 {fname} 的 schema_version 必须为 2.0")

    protocols_list = _require_list(image_models_raw.get("protocols"), "image_models.json.protocols")
    seen_proto_ids: set[str] = set()
    for p_idx, proto_obj in enumerate(protocols_list):
        if not isinstance(proto_obj, dict):
            raise ValueError(f"image_models.json.protocols[{p_idx}] 必须是对象")
        pid = _require_strict_str(proto_obj.get("id"), f"image_models.json.protocols[{p_idx}].id")
        if pid in seen_proto_ids:
            raise ValueError(f"image_models.json.protocols 存在重复 id：{pid}")
        if pid not in VALID_CLOUD_PROTOCOLS:
            raise ValueError(f"image_models.json.protocols 包含未支持的协议 id：{pid}")
        seen_proto_ids.add(pid)
        for req_k in ("label", "default_api_base", "default_model", "default_auth_mode"):
            _require_non_empty_str(proto_obj.get(req_k), f"image_models.json 协议 {pid} 的 {req_k}")
        def_auth = _require_strict_str(
            proto_obj.get("default_auth_mode"),
            f"image_models.json 协议 {pid} 的 default_auth_mode",
        )
        if def_auth not in VALID_AUTH_MODES:
            raise ValueError(f"image_models.json 协议 {pid} 的 default_auth_mode 无效：{def_auth!r}")
        _require_http_url(
            proto_obj.get("default_api_base"),
            f"image_models.json 协议 {pid} 的 default_api_base",
        )
        if "endpoint_hint" in proto_obj:
            _require_non_empty_str(
                proto_obj.get("endpoint_hint"),
                f"image_models.json 协议 {pid} 的 endpoint_hint",
            )
        if "model_aliases" in proto_obj:
            aliases = _require_list(proto_obj["model_aliases"], f"image_models.json.protocols[{pid}].model_aliases", allow_empty=True)
            for a_item in aliases:
                if not isinstance(a_item, str) or not a_item.strip():
                    raise ValueError(f"image_models.json 协议 {pid} 的 model_aliases 包含非法项：{a_item!r}")
        if "model_routing_hints" in proto_obj:
            _require_dict(proto_obj["model_routing_hints"], f"image_models.json.protocols[{pid}].model_routing_hints")

    image_defaults = _require_dict(image_models_raw.get("defaults"), "image_models.json.defaults")
    def_iprot = _require_strict_str(image_defaults.get("protocol"), "image_models.json.defaults.protocol")
    if def_iprot not in seen_proto_ids:
        raise ValueError(f"image_models.json.defaults.protocol 无效或未在 protocols 中定义：{def_iprot!r}")
    def_iauth = _require_strict_str(image_defaults.get("auth_mode"), "image_models.json.defaults.auth_mode")
    if def_iauth not in VALID_AUTH_MODES:
        raise ValueError(f"image_models.json.defaults.auth_mode 无效：{def_iauth!r}")
    def_ipool = _require_strict_str(image_defaults.get("key_pool_mode"), "image_models.json.defaults.key_pool_mode")
    if def_ipool not in VALID_KEY_POOL_MODES:
        raise ValueError(f"image_models.json.defaults.key_pool_mode 无效：{def_ipool!r}")
    _require_non_empty_str(image_defaults.get("model"), "image_models.json.defaults.model")
    _require_http_url(image_defaults.get("api_base"), "image_models.json.defaults.api_base")

    variants = copy.deepcopy(_require_list(variants_raw.get("variants"), "variants.json.variants"))
    custom_template = copy.deepcopy(_require_dict(variants_raw.get("custom_template"), "variants.json.custom_template"))
    style_categories = copy.deepcopy(_require_list(styles_raw.get("categories"), "styles.json.categories"))
    styles = copy.deepcopy(_require_list(styles_raw.get("styles"), "styles.json.styles"))
    scenes = copy.deepcopy(_require_list(scenes_raw.get("scenes"), "scenes.json.scenes"))
    raw_action_cats = actions_raw["categories"] if "categories" in actions_raw else []
    action_categories = copy.deepcopy(_require_list(raw_action_cats, "actions.json.categories", allow_empty=True))
    actions = copy.deepcopy(_require_list(actions_raw.get("actions"), "actions.json.actions"))
    raw_outfit_cats = outfits_raw["categories"] if "categories" in outfits_raw else []
    outfit_categories = copy.deepcopy(_require_list(raw_outfit_cats, "outfits.json.categories", allow_empty=True))
    outfits = copy.deepcopy(_require_list(outfits_raw.get("outfits"), "outfits.json.outfits"))
    creation_types = copy.deepcopy(_require_list(params_raw.get("creation_types"), "params.json.creation_types"))
    ratios = copy.deepcopy(_require_list(params_raw.get("aspect_ratios"), "params.json.aspect_ratios"))
    raw_gen_counts = _require_list(params_raw.get("generation_counts"), "params.json.generation_counts")
    for count in raw_gen_counts:
        if not _is_pos_int(count):
            raise ValueError(f"params.json.generation_counts 包含非法值：{count!r}")
    gen_counts = [int(x) for x in raw_gen_counts]
    qualities = copy.deepcopy(_require_list(params_raw.get("quality_presets"), "params.json.quality_presets"))
    caption_styles = copy.deepcopy(_require_list(params_raw.get("caption_styles"), "params.json.caption_styles"))
    channels = copy.deepcopy(_require_list(params_raw.get("channels"), "params.json.channels"))
    defaults = copy.deepcopy(_require_dict(params_raw.get("defaults"), "params.json.defaults"))

    variant_ids = _check_unique_ids(variants, "variants.json.variants")
    style_cat_ids = _check_unique_ids(style_categories, "styles.json.categories")
    style_ids = _check_unique_ids(styles, "styles.json.styles")
    scene_ids = _check_unique_ids(scenes, "scenes.json.scenes")
    action_cat_ids = _check_unique_ids(action_categories, "actions.json.categories") if action_categories else set()
    _check_unique_ids(actions, "actions.json.actions")
    outfit_cat_ids = _check_unique_ids(outfit_categories, "outfits.json.categories") if outfit_categories else set()
    _check_unique_ids(outfits, "outfits.json.outfits")
    creation_type_ids = _check_unique_ids(creation_types, "params.json.creation_types")
    ratio_ids = _check_unique_ids(ratios, "params.json.aspect_ratios")
    _check_unique_ids(qualities, "params.json.quality_presets")
    _check_unique_ids(caption_styles, "params.json.caption_styles")
    channel_ids = _check_unique_ids(channels, "params.json.channels")

    usd_to_cny = video_models_raw.get("usd_to_cny")
    if not _is_finite_num(usd_to_cny) or float(usd_to_cny) <= 0:
        raise ValueError(f"video_models.json.usd_to_cny 必须是正数：{usd_to_cny!r}")

    video_providers = _require_list(video_models_raw.get("providers"), "video_models.json.providers")
    video_provider_ids = _check_unique_ids(video_providers, "video_models.json.providers")
    video_provider_models: dict[str, set[str]] = {}
    video_model_specs: dict[tuple[str, str], dict[str, Any]] = {}
    for vp in video_providers:
        pid = str(vp["id"])
        vp_models = _require_list(vp.get("models"), f"video_models.json.providers[{pid}].models")
        vp_model_ids = _check_unique_ids(
            vp_models,
            f"video_models.json.providers[{pid}].models",
            case_insensitive=True,
        )
        video_provider_models[pid] = vp_model_ids
        for vm in vp_models:
            mid = str(vm["id"])
            ctx = f"video_models.json.providers[{pid}].models[{mid}]"
            vm_modes = _require_list(vm.get("modes"), f"{ctx}.modes")
            for mode_item in vm_modes:
                if not isinstance(mode_item, str) or mode_item not in VALID_VIDEO_MODES:
                    raise ValueError(f"{ctx}.modes 包含无效模式：{mode_item!r}")
            max_ref_images = vm.get("max_ref_images")
            if "r2v" in vm_modes:
                if not _is_pos_int(max_ref_images):
                    raise ValueError(f"{ctx} 支持 r2v 模式，必须配置正整数 max_ref_images")
            elif max_ref_images is not None and not _is_pos_int(max_ref_images):
                raise ValueError(f"{ctx}.max_ref_images 必须为正整数：{max_ref_images!r}")
            supported_ratios = vm.get("supported_ratios")
            if supported_ratios is not None:
                sr_list = _require_list(supported_ratios, f"{ctx}.supported_ratios")
                for sr_item in sr_list:
                    if not isinstance(sr_item, str) or not sr_item.strip():
                        raise ValueError(f"{ctx}.supported_ratios 包含空或非字符串项：{sr_item!r}")
            min_d = vm.get("min_duration")
            def_d = vm.get("default_duration")
            max_d = vm.get("max_duration")
            if not (_is_pos_int(min_d) and _is_pos_int(def_d) and _is_pos_int(max_d)):
                raise ValueError(f"{ctx} 时长字段必须为正整数")
            if not (1 <= min_d <= def_d <= max_d <= 60):
                raise ValueError(f"{ctx} 时长范围无效：min={min_d}, default={def_d}, max={max_d}")
            allowed_durs = vm.get("allowed_durations")
            allowed_set: set[int] | None = None
            if allowed_durs is not None:
                al = _require_list(allowed_durs, f"{ctx}.allowed_durations")
                allowed_set = set()
                for d_item in al:
                    if not _is_pos_int(d_item) or not (min_d <= d_item <= max_d):
                        raise ValueError(f"{ctx}.allowed_durations 包含越界或非法值：{d_item!r}")
                    allowed_set.add(d_item)
                if def_d not in allowed_set:
                    raise ValueError(f"{ctx}.default_duration ({def_d}) 不在 allowed_durations 内")
            quick_durs = vm.get("quick_durations")
            if quick_durs is not None:
                ql = _require_list(quick_durs, f"{ctx}.quick_durations", allow_empty=True)
                for q_item in ql:
                    if not _is_pos_int(q_item) or not (min_d <= q_item <= max_d):
                        raise ValueError(f"{ctx}.quick_durations 包含越界或非法值：{q_item!r}")
                    if allowed_set is not None and q_item not in allowed_set:
                        raise ValueError(f"{ctx}.quick_durations ({q_item}) 不在 allowed_durations 内")
            vm_res = _require_list(vm.get("resolutions"), f"{ctx}.resolutions")
            res_low_set: set[str] = set()
            for r_item in vm_res:
                if not isinstance(r_item, str) or not r_item.strip() or r_item != r_item.strip():
                    raise ValueError(f"{ctx}.resolutions 包含空、非字符串或含首尾空白项：{r_item!r}")
                r_low = r_item.lower()
                if r_low in res_low_set:
                    raise ValueError(f"{ctx}.resolutions 存在重复分辨率：{r_item!r}")
                res_low_set.add(r_low)
            def_res = vm.get("default_resolution")
            if not isinstance(def_res, str) or def_res not in vm_res:
                raise ValueError(f"{ctx}.default_resolution 无效：{def_res!r}")
            max_dur_by_res = vm.get("max_duration_by_resolution")
            if max_dur_by_res is not None:
                mdr = _require_dict(max_dur_by_res, f"{ctx}.max_duration_by_resolution")
                for rk, rv in mdr.items():
                    if not isinstance(rk, str) or not rk.strip() or rk != rk.strip() or rk.lower() not in res_low_set:
                        raise ValueError(f"{ctx}.max_duration_by_resolution 包含未知或含首尾空白分辨率：{rk!r}")
                    if not _is_pos_int(rv) or not (min_d <= rv <= max_d):
                        raise ValueError(f"{ctx}.max_duration_by_resolution[{rk}] 无效：{rv!r}")
            pricing = _require_dict(vm.get("pricing"), f"{ctx}.pricing")
            currency = pricing.get("currency")
            if not isinstance(currency, str) or not currency.strip():
                raise ValueError(f"{ctx}.pricing.currency 无效：{currency!r}")
            unit = pricing.get("unit")
            if not isinstance(unit, str) or unit not in VALID_VIDEO_PRICE_UNITS:
                raise ValueError(f"{ctx}.pricing.unit 无效：{unit!r}")
            rates = _require_dict(pricing.get("rates"), f"{ctx}.pricing.rates")
            if not rates:
                raise ValueError(f"{ctx}.pricing.rates 不能为空")
            for rk, rv in rates.items():
                if not isinstance(rk, str) or not rk.strip() or rk != rk.strip():
                    raise ValueError(f"{ctx}.pricing.rates 包含空、非字符串或含首尾空白键：{rk!r}")
                if not _is_finite_num(rv) or float(rv) < 0:
                    raise ValueError(f"{ctx}.pricing.rates[{rk}] 必须为非负数字：{rv!r}")
            if unit == "sec" and vm.get("supports_audio_toggle"):
                for r_item in vm_res:
                    for suf in ("_silent", "_audio"):
                        expected_key = f"{r_item}{suf}"
                        if expected_key not in rates:
                            raise ValueError(f"{ctx}.pricing.rates 缺少音频区分费率键：{expected_key}")
            video_model_specs[(pid, mid)] = vm
        def_model = _require_strict_str(vp.get("default_model"), f"视频平台 {pid} 的 default_model")
        if def_model not in vp_model_ids:
            raise ValueError(f"视频平台 {pid} 的 default_model 无效：{def_model}")
    video_motions = _require_list(video_models_raw.get("motion_presets"), "video_models.json.motion_presets")
    video_motion_ids = _check_unique_ids(video_motions, "video_models.json.motion_presets")
    for mp in video_motions:
        mp_id = str(mp["id"])
        mp_icon = mp.get("icon")
        if not isinstance(mp_icon, str) or not mp_icon.strip():
            raise ValueError(f"video_models.json.motion_presets[{mp_id}].icon 不能为空")
        hand_use = mp.get("hand_use")
        if not isinstance(hand_use, str) or hand_use not in VALID_VIDEO_HAND_USES:
            raise ValueError(f"video_models.json.motion_presets[{mp_id}].hand_use 无效：{hand_use!r}")
        if mp_id != "custom":
            mp_text = mp.get("text")
            if not isinstance(mp_text, str) or not mp_text.strip():
                raise ValueError(f"video_models.json.motion_presets[{mp_id}].text 不能为空")
        if hand_use != "none":
            for alt_key in ("armless_text", "quadruped_text"):
                alt_val = mp.get(alt_key)
                if not isinstance(alt_val, str) or not alt_val.strip():
                    raise ValueError(f"video_models.json.motion_presets[{mp_id}].{alt_key} 不能为空")
    video_defaults = _require_dict(video_models_raw.get("defaults"), "video_models.json.defaults")
    def_vprovider = _require_strict_str(video_defaults.get("provider"), "video_models.json.defaults.provider")
    def_vmodel = _require_strict_str(video_defaults.get("model"), "video_models.json.defaults.model")
    def_vmotion = _require_strict_str(video_defaults.get("motion_preset_id"), "video_models.json.defaults.motion_preset_id")
    if def_vprovider not in video_provider_ids:
        raise ValueError(f"video_models.json 默认平台无效：{def_vprovider}")
    if def_vmodel not in video_provider_models.get(def_vprovider, set()):
        raise ValueError(f"video_models.json 默认模型无效：{def_vmodel}")
    if def_vmotion not in video_motion_ids:
        raise ValueError(f"video_models.json 默认动作预设无效：{def_vmotion}")
    def_vspec = video_model_specs[(def_vprovider, def_vmodel)]
    if "mode" in video_defaults:
        dv_mode = video_defaults["mode"]
        if not isinstance(dv_mode, str) or dv_mode not in VALID_VIDEO_MODES:
            raise ValueError(f"video_models.json.defaults.mode 无效：{dv_mode!r}")
        if dv_mode not in def_vspec["modes"]:
            raise ValueError(f"video_models.json.defaults.mode ({dv_mode}) 不被默认模型支持")
    if "resolution" in video_defaults:
        dv_res = video_defaults["resolution"]
        if not isinstance(dv_res, str) or dv_res not in def_vspec["resolutions"]:
            raise ValueError(f"video_models.json.defaults.resolution 无效：{dv_res!r}")
    eff_res = str(video_defaults.get("resolution", def_vspec["default_resolution"]))
    if "duration_sec" in video_defaults:
        dv_dur = video_defaults["duration_sec"]
        if not _is_pos_int(dv_dur) or not (int(def_vspec["min_duration"]) <= dv_dur <= int(def_vspec["max_duration"])):
            raise ValueError(f"video_models.json.defaults.duration_sec 越界或无效：{dv_dur!r}")
        def_allowed = def_vspec.get("allowed_durations")
        if def_allowed is not None and dv_dur not in def_allowed:
            raise ValueError(f"video_models.json.defaults.duration_sec ({dv_dur}) 不在默认模型 allowed_durations 内")
        def_mdr = def_vspec.get("max_duration_by_resolution")
        if isinstance(def_mdr, dict):
            eff_res_low = eff_res.strip().lower()
            for rk, rv in def_mdr.items():
                if isinstance(rk, str) and rk.strip().lower() == eff_res_low:
                    if dv_dur > int(rv):
                        raise ValueError(
                            f"video_models.json.defaults.duration_sec ({dv_dur}) 超过分辨率 {eff_res} 上限 ({rv})"
                        )
                    break
    if "ratio" in video_defaults:
        dv_ratio = _require_strict_str(video_defaults.get("ratio"), "video_models.json.defaults.ratio")
        def_ratios = def_vspec.get("supported_ratios")
        if def_ratios is not None and dv_ratio not in def_ratios:
            raise ValueError(f"video_models.json.defaults.ratio ({dv_ratio}) 不在默认模型 supported_ratios 内")
    if "generate_audio" in video_defaults:
        dv_audio = video_defaults["generate_audio"]
        if not isinstance(dv_audio, bool):
            raise ValueError(f"video_models.json.defaults.generate_audio 必须是布尔值：{dv_audio!r}")
        if dv_audio and not def_vspec.get("supports_audio_toggle"):
            raise ValueError("video_models.json.defaults.generate_audio 为 True 但默认模型不支持音频开关")
    for gif_key in ("gif_auto_max_sec", "gif_fps", "gif_width"):
        if gif_key in video_defaults and not _is_pos_int(video_defaults[gif_key]):
            raise ValueError(f"video_models.json.defaults.{gif_key} 必须是正整数：{video_defaults[gif_key]!r}")

    # Startup invariant verification (L21 cross-reference validation)
    valid_style_cats = style_cat_ids - {"all"}
    for st in styles:
        sid = st.get("id")
        _require_non_empty_str(st.get("name"), f"风格 {sid} 的 name")
        _require_non_empty_str(st.get("board_path"), f"风格 {sid} 的 board_path")
        for opt_img_key in ("thumb_path", "sample_image"):
            if opt_img_key in st and st[opt_img_key] is not None:
                _require_non_empty_str(st[opt_img_key], f"风格 {sid} 的 {opt_img_key}")
        rec_ratio = st.get("recommended_ratio")
        if rec_ratio is not None and (not isinstance(rec_ratio, str) or rec_ratio not in ratio_ids):
            raise ValueError(f"风格 {sid} 的 recommended_ratio 无效：{rec_ratio!r}")
        slots = st.get("slots")
        if not isinstance(slots, dict):
            raise ValueError(f"风格 {sid} 缺少 slots 定义")
        for slot_key in ("lighting", "palette", "texture", "composition"):
            _require_non_empty_str(slots.get(slot_key), f"风格 {sid} 的 slots.{slot_key}")
        if valid_style_cats and (not isinstance(st.get("category"), str) or st.get("category") not in valid_style_cats):
            raise ValueError(f"风格 {sid} 的 category 无效：{st.get('category')}")

    if scenes[0].get("id") != "free":
        raise ValueError("scenes.json 第一项必须为 'free'")
    if "char_id" in scenes[0]:
        raise ValueError("场景 free 不得绑定 char_id")
    if scenes[0].get("style_id") is not None:
        raise ValueError(f"场景 free 的 style_id 必须为空：{scenes[0].get('style_id')!r}")
    scene_style_map: dict[str, str] = {}
    for sc in scenes[1:]:
        if "char_id" in sc:
            raise ValueError(f"场景 {sc.get('id')} 不得绑定 char_id")
        sc_style = sc.get("style_id")
        if not isinstance(sc_style, str) or not sc_style or sc_style not in style_ids:
            raise ValueError(f"场景 {sc.get('id')} 引用了无效的 style_id：{sc_style}")
        sc_text = sc.get("text")
        if not isinstance(sc_text, str) or not sc_text.strip():
            raise ValueError(f"场景 {sc.get('id')} 的 text 不能为空")
        _check_scene_tags(sc.get("tags"), f"场景 {sc.get('id')} 的 tags", required=True)
        scene_style_map[str(sc["id"])] = str(sc_style)

    for st in styles:
        def_sc = st.get("default_scene_id")
        if not isinstance(def_sc, str) or scene_style_map.get(def_sc) != st.get("id"):
            raise ValueError(f"风格 {st.get('id')} 的 default_scene_id 必须指向本风格自带的场景：{def_sc!r}")

    valid_action_cats = action_cat_ids - {"all"}
    if actions[0].get("id") != "none":
        raise ValueError("actions.json 第一项必须为 'none'")
    if "style_id" in actions[0]:
        raise ValueError("动作 none 不得绑定 style_id")
    if "char_id" in actions[0]:
        raise ValueError("动作 none 不得绑定 char_id")
    if "hand_use" in actions[0]:
        hu0 = actions[0].get("hand_use")
        if not isinstance(hu0, str) or hu0 not in VALID_VIDEO_HAND_USES:
            raise ValueError(f"动作 none 的 hand_use 无效：{hu0!r}")
        if hu0 != "none":
            for alt_key in ("armless_text", "quadruped_text"):
                _require_non_empty_str(actions[0].get(alt_key), f"动作 none 的 {alt_key}")
    for ac in actions[1:]:
        aid = ac.get("id")
        if "style_id" in ac:
            raise ValueError(f"动作 {aid} 不得绑定 style_id")
        if "char_id" in ac:
            raise ValueError(f"动作 {aid} 不得绑定 char_id")
        ac_text = ac.get("text")
        if not isinstance(ac_text, str) or not ac_text.strip():
            raise ValueError(f"动作 {aid} 的 text 不能为空")
        if valid_action_cats and (not isinstance(ac.get("category"), str) or ac.get("category") not in valid_action_cats):
            raise ValueError(f"动作 {aid} 的 category 无效：{ac.get('category')!r}")
        hand_use = ac.get("hand_use", "none")
        if not isinstance(hand_use, str) or hand_use not in VALID_VIDEO_HAND_USES:
            raise ValueError(f"动作 {aid} 的 hand_use 无效：{hand_use!r}")
        if hand_use != "none":
            for alt_key in ("armless_text", "quadruped_text"):
                _require_non_empty_str(ac.get(alt_key), f"动作 {aid} 的 {alt_key}")
        _check_scene_tags(ac.get("scene_tags"), f"动作 {aid} 的 scene_tags", required=False)

    valid_outfit_cats = outfit_cat_ids - {"all"}
    if outfits[0].get("id") != "none":
        raise ValueError("outfits.json 第一项必须为 'none'")
    if "style_id" in outfits[0]:
        raise ValueError("装扮与道具 none 不得绑定 style_id")
    if "char_id" in outfits[0]:
        raise ValueError("装扮与道具 none 不得绑定 char_id")
    if "needs_hands" in outfits[0]:
        nh0 = outfits[0].get("needs_hands")
        if not isinstance(nh0, str) or nh0 not in ("none", "one", "two"):
            raise ValueError(f"装扮与道具 none 的 needs_hands 无效：{nh0!r}")
        if nh0 != "none":
            for alt_key in ("placed_text", "armless_text", "quadruped_text"):
                _require_non_empty_str(outfits[0].get(alt_key), f"装扮与道具 none 的 {alt_key}")
    for of in outfits[1:]:
        oid = of.get("id")
        if "style_id" in of:
            raise ValueError(f"装扮与道具 {oid} 不得绑定 style_id")
        if "char_id" in of:
            raise ValueError(f"装扮与道具 {oid} 不得绑定 char_id")
        of_text = of.get("text")
        if not isinstance(of_text, str) or not of_text.strip():
            raise ValueError(f"装扮与道具 {oid} 的 text 不能为空")
        if valid_outfit_cats and (not isinstance(of.get("category"), str) or of.get("category") not in valid_outfit_cats):
            raise ValueError(f"装扮与道具 {oid} 的 category 无效：{of.get('category')!r}")
        needs_hands = of.get("needs_hands", "none")
        if not isinstance(needs_hands, str) or needs_hands not in ("none", "one", "two"):
            raise ValueError(f"装扮与道具 {oid} 的 needs_hands 无效")
        if needs_hands != "none":
            for alt_key in ("placed_text", "armless_text", "quadruped_text"):
                _require_non_empty_str(of.get(alt_key), f"装扮与道具 {oid} 的 {alt_key}")
        _check_scene_tags(of.get("scene_tags"), f"装扮与道具 {oid} 的 scene_tags", required=False)

    for v in variants:
        vid = v.get("id")
        _require_non_empty_str(v.get("name"), f"角色 {vid} 的 name")
        _require_non_empty_str(v.get("sheet_path"), f"角色 {vid} 的 sheet_path")
        for opt_img_key in ("thumb_path", "sample_image"):
            if opt_img_key in v and v[opt_img_key] is not None:
                _require_non_empty_str(v[opt_img_key], f"角色 {vid} 的 {opt_img_key}")
        _require_non_empty_str(v.get("identity_anchor"), f"角色 {vid} 的 identity_anchor")
        anatomy = v.get("anatomy")
        if not isinstance(anatomy, str) or anatomy not in VALID_ANATOMIES:
            raise ValueError(f"角色 {vid} 的 anatomy 无效：{anatomy}")
        def_style = v.get("default_style")
        if not isinstance(def_style, str) or not def_style or def_style not in style_ids:
            raise ValueError(f"角色 {vid} 的 default_style 无效：{def_style}")
        lora_cfg = v.get("lora")
        if lora_cfg is not None:
            lctx = f"角色 {vid} 的 lora"
            ld = _require_dict(lora_cfg, lctx)
            trig = ld.get("trigger_word")
            if not isinstance(trig, str) or not trig.strip():
                raise ValueError(f"{lctx}.trigger_word 必须为非空字符串")
            w = ld.get("default_weight", 0.8)
            if not _is_finite_num(w) or not (0.0 < float(w) <= 2.0):
                raise ValueError(f"{lctx}.default_weight 必须在 (0, 2.0] 范围内：{w!r}")
            prefixes = _require_list(ld.get("file_prefixes"), f"{lctx}.file_prefixes")
            for p_item in prefixes:
                if (
                    not isinstance(p_item, str)
                    or not p_item.strip()
                    or p_item != p_item.strip()
                    or "/" in p_item
                    or "\\" in p_item
                    or ".." in p_item
                    or "\x00" in p_item
                ):
                    raise ValueError(f"{lctx}.file_prefixes 包含非法路径或空项：{p_item!r}")
            if "base_model" in ld and (not isinstance(ld["base_model"], str) or not ld["base_model"].strip()):
                raise ValueError(f"{lctx}.base_model 必须为非空字符串")
            if "license_note" in ld and not isinstance(ld["license_note"], str):
                raise ValueError(f"{lctx}.license_note 必须是字符串")

    _require_non_empty_str(custom_template.get("prefix_zh"), "variants.json.custom_template.prefix_zh")
    base_opts = _require_list(custom_template.get("base_options"), "variants.json.custom_template.base_options")
    for bid in base_opts:
        if not isinstance(bid, str) or bid not in variant_ids:
            raise ValueError(f"variants.json.custom_template.base_options 包含未知角色：{bid!r}")
    tpl_pat = _require_non_empty_str(
        custom_template.get("sheet_prompt_pattern"), "variants.json.custom_template.sheet_prompt_pattern"
    )
    if "{name}" not in tpl_pat or "{trait}" not in tpl_pat:
        raise ValueError("variants.json.custom_template.sheet_prompt_pattern 必须包含 {name} 与 {trait} 占位符")
    try:
        tpl_pat.format(name="x", trait="y")
    except (KeyError, ValueError, IndexError) as exc:
        raise ValueError(f"variants.json.custom_template.sheet_prompt_pattern 模板格式无效：{exc}") from exc

    for r in ratios:
        if not _is_pos_int(r.get("width")) or not _is_pos_int(r.get("height")):
            raise ValueError(f"构图比例 {r.get('id')} 的宽高必须为正整数")

    for ct in creation_types:
        def_ratio = ct.get("default_ratio")
        if def_ratio is not None and (not isinstance(def_ratio, str) or def_ratio not in ratio_ids):
            raise ValueError(f"创作类型 {ct.get('id')} 的 default_ratio 无效：{def_ratio!r}")

    for cs in caption_styles:
        if "mode" in cs and (not isinstance(cs.get("mode"), str) or cs.get("mode") not in VALID_CAPTION_MODES):
            raise ValueError(f"后期配字样式 {cs.get('id')} 的 mode 无效：{cs.get('mode')!r}")

    bundle = PresetBundle(
        repo_root=root,
        variants=variants,
        custom_template=custom_template,
        style_categories=style_categories,
        styles=styles,
        scenes=scenes,
        action_categories=action_categories,
        actions=actions,
        outfit_categories=outfit_categories,
        outfits=outfits,
        creation_types=creation_types,
        aspect_ratios=ratios,
        generation_counts=gen_counts,
        quality_presets=qualities,
        caption_styles=caption_styles,
        channels=channels,
        defaults=defaults,
        video_models=copy.deepcopy(video_models_raw),
        image_models=copy.deepcopy(image_models_raw),
    )

    for st in styles:
        bundle.resolve_path(st["board_path"])
        for opt_img_key in ("thumb_path", "sample_image"):
            if st.get(opt_img_key) is not None:
                bundle.resolve_path(st[opt_img_key])
    for v in variants:
        bundle.resolve_path(v["sheet_path"])
        for opt_img_key in ("thumb_path", "sample_image"):
            if v.get(opt_img_key) is not None:
                bundle.resolve_path(v[opt_img_key])

    for req_key in ("char_id", "style_id", "ratio", "quality"):
        if not isinstance(defaults.get(req_key), str) or not defaults[req_key].strip():
            raise ValueError(f"默认配置 defaults.{req_key} 缺失或无效")

    def_scene = defaults.get("scene_id", "free")
    if not isinstance(def_scene, str) or def_scene not in scene_ids:
        raise ValueError(f"默认场景 defaults.scene_id 无效：{def_scene}")
    if def_scene != "free" and scene_style_map.get(def_scene) != defaults["style_id"]:
        raise ValueError(f"默认场景 defaults.scene_id ({def_scene}) 不属于默认风格 {defaults['style_id']}")
    if "gen_mode" in defaults and (not isinstance(defaults["gen_mode"], str) or defaults["gen_mode"] not in VALID_GEN_MODES):
        raise ValueError(f"默认生成模式 defaults.gen_mode 无效：{defaults['gen_mode']!r}")
    if "gen_count" in defaults:
        def_count = defaults["gen_count"]
        if not _is_pos_int(def_count) or def_count not in gen_counts:
            raise ValueError(f"默认张数 defaults.gen_count 无效：{def_count!r}")
    if "creation_type" in defaults and (
        not isinstance(defaults["creation_type"], str) or defaults["creation_type"] not in creation_type_ids
    ):
        raise ValueError(f"默认创作类型 defaults.creation_type 无效：{defaults['creation_type']!r}")
    if "channel" in defaults and (not isinstance(defaults["channel"], str) or defaults["channel"] not in channel_ids):
        raise ValueError(f"默认通道 defaults.channel 无效：{defaults['channel']!r}")

    bundle.get_variant(defaults["char_id"], strict=True)
    bundle.get_style(defaults["style_id"], strict=True)
    bundle.get_action(defaults.get("action_id", "none"), strict=True)
    bundle.get_outfit(defaults.get("outfit_id", "none"), strict=True)
    bundle.get_ratio(defaults["ratio"], strict=True)
    bundle.get_quality(defaults["quality"], strict=True)
    return bundle
