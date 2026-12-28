"""Load and validate Naiwa Studio V2 presets from `presets/*.json`."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VALID_ANATOMIES = frozenset({"biped", "quadruped", "armless"})


def _is_pos_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val > 0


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


def _check_unique_ids(items: list[Any], label: str) -> set[str]:
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError(f"{label} 中的元素必须是对象")
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ValueError(f"{label} 存在空或非字符串 id")
        if raw_id in seen:
            raise ValueError(f"{label} 存在重复 id：{raw_id}")
        seen.add(raw_id)
    return seen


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
                if item["id"] == variant_id:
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
        return copy.deepcopy(self.actions[0])

    def get_outfit(self, outfit_id: str, strict: bool = False) -> dict[str, Any]:
        for item in self.outfits:
            if item["id"] == outfit_id:
                return copy.deepcopy(item)
        if strict:
            raise ValueError(f"未知的装扮与道具预设：{outfit_id}")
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

    def get_scenes_for_style(self, style_id: str | None) -> list[dict[str, Any]]:
        """Return `free` plus scenes belonging exclusively to `style_id`."""
        return copy.deepcopy([
            sc for sc in self.scenes
            if sc.get("id") == "free" or (style_id and sc.get("style_id") == style_id)
        ])

    def resolve_path(self, rel_or_abs: str | Path) -> Path:
        p = Path(rel_or_abs)
        resolved = p.resolve() if p.is_absolute() else (self.repo_root / p).resolve()
        if not resolved.is_relative_to(self.repo_root):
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
        })


def load_presets(repo_root: Path) -> PresetBundle:
    root = repo_root.resolve()
    presets_dir = root / "presets"
    variants_raw = _require_dict(json.loads((presets_dir / "variants.json").read_text(encoding="utf-8")), "variants.json")
    styles_raw = _require_dict(json.loads((presets_dir / "styles.json").read_text(encoding="utf-8")), "styles.json")
    scenes_raw = _require_dict(json.loads((presets_dir / "scenes.json").read_text(encoding="utf-8")), "scenes.json")
    actions_raw = _require_dict(json.loads((presets_dir / "actions.json").read_text(encoding="utf-8")), "actions.json")
    outfits_raw = _require_dict(json.loads((presets_dir / "outfits.json").read_text(encoding="utf-8")), "outfits.json")
    params_raw = _require_dict(json.loads((presets_dir / "params.json").read_text(encoding="utf-8")), "params.json")
    video_models_raw = _require_dict(
        json.loads((presets_dir / "video_models.json").read_text(encoding="utf-8")),
        "video_models.json",
    )

    for fname, raw in (
        ("variants.json", variants_raw),
        ("styles.json", styles_raw),
        ("scenes.json", scenes_raw),
        ("actions.json", actions_raw),
        ("outfits.json", outfits_raw),
        ("params.json", params_raw),
        ("video_models.json", video_models_raw),
    ):
        if raw.get("schema_version") != "2.0":
            raise ValueError(f"预设文件 {fname} 的 schema_version 必须为 2.0")

    variants = copy.deepcopy(_require_list(variants_raw.get("variants"), "variants.json.variants"))
    custom_template = copy.deepcopy(_require_dict(variants_raw.get("custom_template"), "variants.json.custom_template"))
    style_categories = copy.deepcopy(_require_list(styles_raw.get("categories"), "styles.json.categories"))
    styles = copy.deepcopy(_require_list(styles_raw.get("styles"), "styles.json.styles"))
    scenes = copy.deepcopy(_require_list(scenes_raw.get("scenes"), "scenes.json.scenes"))
    action_categories = copy.deepcopy(_require_list(actions_raw.get("categories") or [], "actions.json.categories", allow_empty=True))
    actions = copy.deepcopy(_require_list(actions_raw.get("actions"), "actions.json.actions"))
    outfit_categories = copy.deepcopy(_require_list(outfits_raw.get("categories") or [], "outfits.json.categories", allow_empty=True))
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

    _check_unique_ids(variants, "variants.json.variants")
    style_cat_ids = _check_unique_ids(style_categories, "styles.json.categories")
    style_ids = _check_unique_ids(styles, "styles.json.styles")
    scene_ids = _check_unique_ids(scenes, "scenes.json.scenes")
    if action_categories:
        _check_unique_ids(action_categories, "actions.json.categories")
    _check_unique_ids(actions, "actions.json.actions")
    if outfit_categories:
        _check_unique_ids(outfit_categories, "outfits.json.categories")
    _check_unique_ids(outfits, "outfits.json.outfits")
    creation_type_ids = _check_unique_ids(creation_types, "params.json.creation_types")
    _check_unique_ids(ratios, "params.json.aspect_ratios")
    _check_unique_ids(qualities, "params.json.quality_presets")
    _check_unique_ids(caption_styles, "params.json.caption_styles")
    channel_ids = _check_unique_ids(channels, "params.json.channels")

    video_providers = _require_list(video_models_raw.get("providers"), "video_models.json.providers")
    video_provider_ids = _check_unique_ids(video_providers, "video_models.json.providers")
    video_provider_models: dict[str, set[str]] = {}
    for vp in video_providers:
        pid = str(vp["id"])
        vp_models = _require_list(vp.get("models"), f"video_models.json.providers[{pid}].models")
        vp_model_ids = _check_unique_ids(vp_models, f"video_models.json.providers[{pid}].models")
        video_provider_models[pid] = vp_model_ids
        def_model = str(vp.get("default_model") or "").strip()
        if not def_model or def_model not in vp_model_ids:
            raise ValueError(f"视频平台 {pid} 的 default_model 无效：{def_model}")
    video_motions = _require_list(video_models_raw.get("motion_presets"), "video_models.json.motion_presets")
    video_motion_ids = _check_unique_ids(video_motions, "video_models.json.motion_presets")
    video_defaults = _require_dict(video_models_raw.get("defaults"), "video_models.json.defaults")
    def_vprovider = str(video_defaults.get("provider") or "").strip()
    def_vmodel = str(video_defaults.get("model") or "").strip()
    def_vmotion = str(video_defaults.get("motion_preset_id") or "").strip()
    if def_vprovider not in video_provider_ids:
        raise ValueError(f"video_models.json 默认平台无效：{def_vprovider}")
    if def_vmodel not in video_provider_models.get(def_vprovider, set()):
        raise ValueError(f"video_models.json 默认模型无效：{def_vmodel}")
    if def_vmotion not in video_motion_ids:
        raise ValueError(f"video_models.json 默认动作预设无效：{def_vmotion}")

    # Startup invariant verification (L21 cross-reference validation)
    valid_style_cats = style_cat_ids - {"all"}
    for st in styles:
        slots = st.get("slots")
        if not isinstance(slots, dict):
            raise ValueError(f"风格 {st.get('id')} 缺少 slots 定义")
        for slot_key in ("lighting", "palette", "texture", "composition"):
            if not str(slots.get(slot_key) or "").strip():
                raise ValueError(f"风格 {st.get('id')} 的 slots.{slot_key} 不能为空")
        if valid_style_cats and st.get("category") not in valid_style_cats:
            raise ValueError(f"风格 {st.get('id')} 的 category 无效：{st.get('category')}")

    if scenes[0].get("id") != "free":
        raise ValueError("scenes.json 第一项必须为 'free'")
    for sc in scenes[1:]:
        if "char_id" in sc:
            raise ValueError(f"场景 {sc.get('id')} 不得绑定 char_id")
        sc_style = sc.get("style_id")
        if not sc_style or sc_style not in style_ids:
            raise ValueError(f"场景 {sc.get('id')} 引用了无效的 style_id：{sc_style}")
        sc_text = sc.get("text")
        if not isinstance(sc_text, str) or not sc_text.strip():
            raise ValueError(f"场景 {sc.get('id')} 的 text 不能为空")

    if actions[0].get("id") != "none":
        raise ValueError("actions.json 第一项必须为 'none'")
    for ac in actions[1:]:
        if "style_id" in ac:
            raise ValueError(f"动作 {ac.get('id')} 不得绑定 style_id")
        if "char_id" in ac:
            raise ValueError(f"动作 {ac.get('id')} 不得绑定 char_id")
        ac_text = ac.get("text")
        if not isinstance(ac_text, str) or not ac_text.strip():
            raise ValueError(f"动作 {ac.get('id')} 的 text 不能为空")

    if outfits[0].get("id") != "none":
        raise ValueError("outfits.json 第一项必须为 'none'")
    for of in outfits[1:]:
        if "style_id" in of:
            raise ValueError(f"装扮与道具 {of.get('id')} 不得绑定 style_id")
        if "char_id" in of:
            raise ValueError(f"装扮与道具 {of.get('id')} 不得绑定 char_id")
        of_text = of.get("text")
        if not isinstance(of_text, str) or not of_text.strip():
            raise ValueError(f"装扮与道具 {of.get('id')} 的 text 不能为空")
        if of.get("needs_hands", "none") not in ("none", "one", "two"):
            raise ValueError(f"装扮与道具 {of.get('id')} 的 needs_hands 无效")

    for v in variants:
        anatomy = v.get("anatomy")
        if anatomy not in VALID_ANATOMIES:
            raise ValueError(f"角色 {v.get('id')} 的 anatomy 无效：{anatomy}")
        def_style = v.get("default_style")
        if not def_style or def_style not in style_ids:
            raise ValueError(f"角色 {v.get('id')} 的 default_style 无效：{def_style}")

    for r in ratios:
        if not _is_pos_int(r.get("width")) or not _is_pos_int(r.get("height")):
            raise ValueError(f"构图比例 {r.get('id')} 的宽高必须为正整数")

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
    )

    for req_key in ("char_id", "style_id", "ratio", "quality"):
        if not isinstance(defaults.get(req_key), str) or not defaults[req_key].strip():
            raise ValueError(f"默认配置 defaults.{req_key} 缺失或无效")

    def_scene = defaults.get("scene_id", "free")
    if def_scene not in scene_ids:
        raise ValueError(f"默认场景 defaults.scene_id 无效：{def_scene}")
    if "gen_count" in defaults:
        def_count = defaults["gen_count"]
        if not _is_pos_int(def_count) or def_count not in gen_counts:
            raise ValueError(f"默认张数 defaults.gen_count 无效：{def_count!r}")
    if "creation_type" in defaults and defaults["creation_type"] not in creation_type_ids:
        raise ValueError(f"默认创作类型 defaults.creation_type 无效：{defaults['creation_type']!r}")
    if "channel" in defaults and defaults["channel"] not in channel_ids:
        raise ValueError(f"默认通道 defaults.channel 无效：{defaults['channel']!r}")

    bundle.get_variant(defaults["char_id"], strict=True)
    bundle.get_style(defaults["style_id"], strict=True)
    bundle.get_action(defaults.get("action_id", "none"), strict=True)
    bundle.get_outfit(defaults.get("outfit_id", "none"), strict=True)
    bundle.get_ratio(defaults["ratio"], strict=True)
    bundle.get_quality(defaults["quality"], strict=True)
    return bundle
