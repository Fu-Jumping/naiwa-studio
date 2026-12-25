"""Load and validate Naiwa Studio V2 presets from `presets/*.json`."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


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
    aspect_ratios: list[dict[str, Any]]
    generation_counts: list[int]
    quality_presets: list[dict[str, Any]]
    caption_styles: list[dict[str, Any]]
    channels: list[dict[str, Any]]
    defaults: dict[str, Any]

    def get_variant(
        self,
        variant_id: str,
        custom_chars: list[dict[str, Any]] | None = None,
        strict: bool = False,
    ) -> dict[str, Any]:
        for item in self.variants:
            if item["id"] == variant_id:
                return item
        if custom_chars:
            for item in custom_chars:
                if item["id"] == variant_id:
                    return item
        if strict:
            raise ValueError(f"未知的角色标识：{variant_id}")
        default_id = self.defaults.get("char_id")
        for item in self.variants:
            if item["id"] == default_id:
                return item
        return self.variants[0]

    def get_style(self, style_id: str, strict: bool = False) -> dict[str, Any]:
        for item in self.styles:
            if item["id"] == style_id:
                return item
        if strict:
            raise ValueError(f"未知的风格标识：{style_id}")
        default_id = self.defaults.get("style_id")
        for item in self.styles:
            if item["id"] == default_id:
                return item
        return self.styles[0]

    def get_ratio(self, ratio_id: str, strict: bool = False) -> dict[str, Any]:
        for item in self.aspect_ratios:
            if item["id"] == ratio_id:
                return item
        if strict:
            raise ValueError(f"不支持的构图比例：{ratio_id}")
        default_id = self.defaults.get("ratio", "3:4")
        for item in self.aspect_ratios:
            if item["id"] == default_id:
                return item
        return self.aspect_ratios[0]

    def get_quality(self, quality_id: str, strict: bool = False) -> dict[str, Any]:
        for item in self.quality_presets:
            if item["id"] == quality_id:
                return item
        if strict:
            raise ValueError(f"不支持的画质档位：{quality_id}")
        default_id = self.defaults.get("quality", "turbo")
        for item in self.quality_presets:
            if item["id"] == default_id:
                return item
        return self.quality_presets[0]

    def get_action(self, action_id: str, strict: bool = False) -> dict[str, Any]:
        for item in self.actions:
            if item["id"] == action_id:
                return item
        if strict:
            raise ValueError(f"未知的动作预设：{action_id}")
        return self.actions[0]

    def get_scenes_for_style(self, style_id: str | None) -> list[dict[str, Any]]:
        """Return `free` plus scenes belonging exclusively to `style_id`."""
        return [
            sc for sc in self.scenes
            if sc.get("id") == "free" or (style_id and sc.get("style_id") == style_id)
        ]

    def resolve_path(self, rel_or_abs: str | Path) -> Path:
        p = Path(rel_or_abs)
        resolved = p.resolve() if p.is_absolute() else (self.repo_root / p).resolve()
        if not resolved.is_relative_to(self.repo_root):
            raise ValueError(f"预设资源路径越界：{rel_or_abs}")
        return resolved

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "variants": self.variants,
            "custom_template": self.custom_template,
            "style_categories": self.style_categories,
            "styles": self.styles,
            "scenes": self.scenes,
            "action_categories": self.action_categories,
            "actions": self.actions,
            "aspect_ratios": self.aspect_ratios,
            "generation_counts": self.generation_counts,
            "quality_presets": self.quality_presets,
            "caption_styles": self.caption_styles,
            "channels": self.channels,
            "defaults": self.defaults,
        }


def load_presets(repo_root: Path) -> PresetBundle:
    root = repo_root.resolve()
    presets_dir = root / "presets"
    variants_raw = json.loads((presets_dir / "variants.json").read_text(encoding="utf-8"))
    styles_raw = json.loads((presets_dir / "styles.json").read_text(encoding="utf-8"))
    scenes_raw = json.loads((presets_dir / "scenes.json").read_text(encoding="utf-8"))
    actions_raw = json.loads((presets_dir / "actions.json").read_text(encoding="utf-8"))
    params_raw = json.loads((presets_dir / "params.json").read_text(encoding="utf-8"))

    for fname, raw in (
        ("variants.json", variants_raw),
        ("styles.json", styles_raw),
        ("scenes.json", scenes_raw),
        ("actions.json", actions_raw),
        ("params.json", params_raw),
    ):
        if raw.get("schema_version") != "2.0":
            raise ValueError(f"预设文件 {fname} 的 schema_version 必须为 2.0")

    variants = list(variants_raw["variants"])
    styles = list(styles_raw["styles"])
    scenes = list(scenes_raw["scenes"])
    actions = list(actions_raw["actions"])
    ratios = list(params_raw["aspect_ratios"])
    qualities = list(params_raw["quality_presets"])
    defaults = dict(params_raw["defaults"])

    if not variants or not styles or not actions or not ratios or not qualities:
        raise ValueError("预设文件列表不能为空")

    bundle = PresetBundle(
        repo_root=root,
        variants=variants,
        custom_template=dict(variants_raw["custom_template"]),
        style_categories=list(styles_raw["categories"]),
        styles=styles,
        scenes=scenes,
        action_categories=list(actions_raw.get("categories") or []),
        actions=actions,
        aspect_ratios=ratios,
        generation_counts=[int(x) for x in params_raw["generation_counts"]],
        quality_presets=qualities,
        caption_styles=list(params_raw["caption_styles"]),
        channels=list(params_raw["channels"]),
        defaults=defaults,
    )
    # Startup invariant verification (L21 cross-reference validation)
    style_ids = {str(s["id"]) for s in styles}
    for st in styles:
        slots = st.get("slots")
        if not isinstance(slots, dict):
            raise ValueError(f"风格 {st.get('id')} 缺少 slots 定义")
        for slot_key in ("lighting", "palette", "texture", "composition"):
            if not str(slots.get(slot_key) or "").strip():
                raise ValueError(f"风格 {st.get('id')} 的 slots.{slot_key} 不能为空")

    if scenes[0].get("id") != "free":
        raise ValueError("scenes.json 第一项必须为 'free'")
    scene_ids = {str(sc.get("id") or "") for sc in scenes}
    for sc in scenes[1:]:
        sc_style = sc.get("style_id")
        if not sc_style or sc_style not in style_ids:
            raise ValueError(f"场景 {sc.get('id')} 引用了无效的 style_id：{sc_style}")

    if actions[0].get("id") != "none":
        raise ValueError("actions.json 第一项必须为 'none'")

    for v in variants:
        def_style = v.get("default_style")
        if not def_style or def_style not in style_ids:
            raise ValueError(f"角色 {v.get('id')} 的 default_style 无效：{def_style}")

    for r in ratios:
        if int(r.get("width") or 0) <= 0 or int(r.get("height") or 0) <= 0:
            raise ValueError(f"构图比例 {r.get('id')} 的宽高必须为正整数")

    def_scene = defaults.get("scene_id", "free")
    if def_scene not in scene_ids:
        raise ValueError(f"默认场景 defaults.scene_id 无效：{def_scene}")

    bundle.get_variant(defaults["char_id"], strict=True)
    bundle.get_style(defaults["style_id"], strict=True)
    bundle.get_action(defaults.get("action_id", "none"), strict=True)
    bundle.get_ratio(defaults["ratio"], strict=True)
    bundle.get_quality(defaults["quality"], strict=True)
    return bundle
