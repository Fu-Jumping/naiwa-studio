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
    aspect_ratios: list[dict[str, Any]]
    generation_counts: list[int]
    quality_presets: list[dict[str, Any]]
    caption_styles: list[dict[str, Any]]
    channels: list[dict[str, Any]]
    defaults: dict[str, Any]

    def get_variant(self, variant_id: str, custom_chars: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        for item in self.variants:
            if item["id"] == variant_id:
                return item
        if custom_chars:
            for item in custom_chars:
                if item["id"] == variant_id:
                    return item
        return self.variants[0]

    def get_style(self, style_id: str) -> dict[str, Any]:
        for item in self.styles:
            if item["id"] == style_id:
                return item
        return self.styles[0]

    def get_ratio(self, ratio_id: str) -> dict[str, Any]:
        for item in self.aspect_ratios:
            if item["id"] == ratio_id:
                return item
        return self.aspect_ratios[1]  # 3:4 default

    def get_quality(self, quality_id: str) -> dict[str, Any]:
        for item in self.quality_presets:
            if item["id"] == quality_id:
                return item
        return self.quality_presets[0]

    def resolve_path(self, rel_or_abs: str | Path) -> Path:
        p = Path(rel_or_abs)
        if p.is_absolute():
            return p
        return (self.repo_root / p).resolve()

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "variants": self.variants,
            "custom_template": self.custom_template,
            "style_categories": self.style_categories,
            "styles": self.styles,
            "scenes": self.scenes,
            "aspect_ratios": self.aspect_ratios,
            "generation_counts": self.generation_counts,
            "quality_presets": self.quality_presets,
            "caption_styles": self.caption_styles,
            "channels": self.channels,
            "defaults": self.defaults,
        }


def load_presets(repo_root: Path) -> PresetBundle:
    presets_dir = repo_root / "presets"
    variants_raw = json.loads((presets_dir / "variants.json").read_text(encoding="utf-8"))
    styles_raw = json.loads((presets_dir / "styles.json").read_text(encoding="utf-8"))
    scenes_raw = json.loads((presets_dir / "scenes.json").read_text(encoding="utf-8"))
    params_raw = json.loads((presets_dir / "params.json").read_text(encoding="utf-8"))

    return PresetBundle(
        repo_root=repo_root.resolve(),
        variants=list(variants_raw["variants"]),
        custom_template=dict(variants_raw["custom_template"]),
        style_categories=list(styles_raw["categories"]),
        styles=list(styles_raw["styles"]),
        scenes=list(scenes_raw["scenes"]),
        aspect_ratios=list(params_raw["aspect_ratios"]),
        generation_counts=[int(x) for x in params_raw["generation_counts"]],
        quality_presets=list(params_raw["quality_presets"]),
        caption_styles=list(params_raw["caption_styles"]),
        channels=list(params_raw["channels"]),
        defaults=dict(params_raw["defaults"]),
    )
