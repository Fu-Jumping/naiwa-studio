"""Declarative cloud image wire profiles, contracts, ref-image cache, key pool state & ComfyUI helpers.

Keeps protocol-specific routing, size normalization, Seedream validation, DashScope
family dispatch, adaptive payload-too-large retry tiers, LRU reference preprocessing
cache, key rotation cooldown tracking, and safe custom header/body merging decoupled
from `app/backends.py`.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import random
import re
import sys
import threading
import time
import urllib.parse
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageChops, ImageOps

from app import cloud_http
from app.cloud_parsers import convert_int16_to_i, normalize_float_image_to_l

MIN_REF_IMAGE_EDGE = 15
MIN_PROTECTED_SHORT_EDGE = 768
MAX_PROTECTED_LONG_EDGE = 4096
DEFAULT_REF_CACHE_MAX_BYTES = 32 * 1024 * 1024
DEFAULT_REF_CACHE_MAX_ENTRY_BYTES = 4 * 1024 * 1024
GEMINI_INLINE_MAX_BODY_BYTES = 20_000_000

DEFAULT_SYNC_IMAGE_READ_TIMEOUT = 300.0
DEFAULT_ASYNC_SUBMIT_READ_TIMEOUT = 60.0

ADAPTIVE_RECOMPRESS_TIERS: tuple[tuple[int, int, int], ...] = (
    (3_000_000, 960, 75),
    (1_500_000, 640, 62),
)

SEEDREAM_MIN_AREA = 921_600
SEEDREAM_MAX_AREA = 4_624_220
SEEDREAM_MAX_ASPECT = 16.0
SEEDREAM_UNSUPPORTED_KEYS: frozenset[str] = frozenset({"numImages", "webSearch", "stream", "tools"})

ALLOWED_AUTO_STRIP_PARAMS: frozenset[str] = frozenset(
    {
        "response_format",
        "quality",
        "n",
        "watermark",
        "style",
        "background",
        "output_format",
        "output-format",
        "modalities",
        "image_config",
        "imageConfig",
        "guidance_scale",
        "num_inference_steps",
        "prompt_enhancement",
        "negative_prompt",
        "enable_interleave",
    }
)
CORE_PROTECTED_PARAMS: frozenset[str] = frozenset(
    {
        "prompt",
        "model",
        "size",
        "image_size",
        "image",
        "image2",
        "image3",
        "images",
        "image_url",
        "image_urls",
        "input_image",
        "messages",
        "contents",
        "input",
    }
)

_SIZE_SEP_RE = re.compile(r"^\s*(\d+)\s*[xX×*]\s*(\d+)\s*$")
_TIER_SIZE_RE = re.compile(r"^(auto|1k|1\.5k|2k|4k)$", re.IGNORECASE)
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
_HOP_BY_HOP_HEADERS: frozenset[str] = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
        "content-encoding",
        "proxy-connection",
    }
)
_PAYLOAD_TOO_LARGE_MARKERS: tuple[str, ...] = (
    "payload too large",
    "request entity too large",
    "body exceeded",
    "file too large",
    "image too large",
    "image size exceeds",
    "image_size_exceeded",
    "exceeds the maximum allowed size",
    "exceeds maximum size",
    "maximum image size",
    "too large to process",
    "size limit exceeded",
    "图片过大",
    "图片体积超",
    "请求体过大",
)
_GPT_IMAGE_RE = re.compile(r"(^|/)gpt-image", re.IGNORECASE)


@dataclass(frozen=True)
class ImageWireProfile:
    """Declarative transport/wire profile for a cloud image protocol or provider overlay."""

    protocol_id: str
    endpoint_path: str
    size_format: str = "x"  # "x" | "*" | "tier" | "wh"
    ref_mode: str = "multipart"  # "none" | "single_str" | "multi_list" | "slots_123" | "multipart" | "messages" | "subject_ref"
    max_refs: int = 8
    batch_key: str = "n"  # "n" | "batch_size"
    is_json_base64: bool = False
    supports_refs_default: bool = True
    default_read_timeout: float = DEFAULT_SYNC_IMAGE_READ_TIMEOUT
    submit_read_timeout: float = DEFAULT_ASYNC_SUBMIT_READ_TIMEOUT
    supports_async: bool = False
    cancel_strategy: str = "none"  # "none" | "comfyui_queue_interrupt" | "hook"
    drop_blank_canvas: bool = True
    allowed_strip_params: frozenset[str] = ALLOWED_AUTO_STRIP_PARAMS
    notes: str = ""


IMAGE_WIRE_PROFILES: dict[str, ImageWireProfile] = {
    "openai_edits": ImageWireProfile(
        protocol_id="openai_edits",
        endpoint_path="/v1/images/edits",
        size_format="x",
        ref_mode="multipart",
        max_refs=10,
        batch_key="n",
        is_json_base64=False,
        supports_refs_default=True,
        default_read_timeout=300.0,
        submit_read_timeout=300.0,
        supports_async=False,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="OpenAI multipart/form-data image edits with strict 415/unsupported-multipart JSON fallback.",
    ),
    "openai_generations": ImageWireProfile(
        protocol_id="openai_generations",
        endpoint_path="/v1/images/generations",
        size_format="x",
        ref_mode="none",
        max_refs=0,
        batch_key="n",
        is_json_base64=False,
        supports_refs_default=False,
        default_read_timeout=300.0,
        submit_read_timeout=300.0,
        supports_async=False,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="OpenAI-compatible text-to-image JSON endpoint.",
    ),
    "openai_chat": ImageWireProfile(
        protocol_id="openai_chat",
        endpoint_path="/v1/chat/completions",
        size_format="x",
        ref_mode="messages",
        max_refs=8,
        batch_key="n",
        is_json_base64=True,
        supports_refs_default=True,
        default_read_timeout=300.0,
        submit_read_timeout=300.0,
        supports_async=False,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="OpenRouter / chat-completions image generation wrapper.",
    ),
    "gemini_native": ImageWireProfile(
        protocol_id="gemini_native",
        endpoint_path="/v1beta/models/{model}:generateContent",
        size_format="x",
        ref_mode="messages",
        max_refs=8,
        batch_key="n",
        is_json_base64=True,
        supports_refs_default=True,
        default_read_timeout=300.0,
        submit_read_timeout=300.0,
        supports_async=False,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="Google Gemini native generateContent with 20 MB inline preflight guard.",
    ),
    "dashscope_image": ImageWireProfile(
        protocol_id="dashscope_image",
        endpoint_path="/api/v1/services/aigc/text2image/image-synthesis",
        size_format="*",
        ref_mode="messages",
        max_refs=4,
        batch_key="n",
        is_json_base64=True,
        supports_refs_default=True,
        default_read_timeout=300.0,
        submit_read_timeout=60.0,
        supports_async=True,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="Alibaba DashScope / QwenCloud 4-family router (multimodal sync, i2i async, t2i async, mt translate).",
    ),
    "bfl_flux": ImageWireProfile(
        protocol_id="bfl_flux",
        endpoint_path="/v1/{model}",
        size_format="wh",
        ref_mode="multi_list",
        max_refs=4,
        batch_key="n",
        is_json_base64=True,
        supports_refs_default=False,
        default_read_timeout=300.0,
        submit_read_timeout=60.0,
        supports_async=True,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="BFL Flux official API (x-key + polling_url; kontext supports input_image..input_image_4).",
    ),
    "fal_queue": ImageWireProfile(
        protocol_id="fal_queue",
        endpoint_path="/{model}",
        size_format="wh",
        ref_mode="multi_list",
        max_refs=4,
        batch_key="n",
        is_json_base64=True,
        supports_refs_default=False,
        default_read_timeout=300.0,
        submit_read_timeout=60.0,
        supports_async=True,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="Fal.ai queue API (Authorization: Key; single image_url or multi image_urls).",
    ),
    "comfyui": ImageWireProfile(
        protocol_id="comfyui",
        endpoint_path="/prompt",
        size_format="wh",
        ref_mode="none",
        max_refs=4,
        batch_key="n",
        is_json_base64=False,
        supports_refs_default=False,
        default_read_timeout=300.0,
        submit_read_timeout=60.0,
        supports_async=True,
        cancel_strategy="comfyui_queue_interrupt",
        drop_blank_canvas=True,
        notes="ComfyUI remote HTTP workflow (/prompt + /history + /view + /upload/image + queue.delete/interrupt).",
    ),
    "pollinations": ImageWireProfile(
        protocol_id="pollinations",
        endpoint_path="/prompt/{text}",
        size_format="wh",
        ref_mode="none",
        max_refs=0,
        batch_key="n",
        is_json_base64=False,
        supports_refs_default=False,
        default_read_timeout=180.0,
        submit_read_timeout=180.0,
        supports_async=False,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="Pollinations direct GET image stream (text-to-image only).",
    ),
    # --- Wave 2 provider overlay profiles (do NOT alter storage.VALID_CLOUD_PROTOCOLS) ---
    "siliconflow": ImageWireProfile(
        protocol_id="openai_generations",
        endpoint_path="/v1/images/generations",
        size_format="x",
        ref_mode="slots_123",
        max_refs=3,
        batch_key="batch_size",
        is_json_base64=True,
        supports_refs_default=True,
        default_read_timeout=300.0,
        submit_read_timeout=300.0,
        supports_async=False,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="SiliconFlow image/image2/image3 slots + batch_size + image_size.",
    ),
    "volc_ark": ImageWireProfile(
        protocol_id="openai_generations",
        endpoint_path="/v1/images/generations",
        size_format="x",
        ref_mode="multi_list",
        max_refs=4,
        batch_key="n",
        is_json_base64=True,
        supports_refs_default=True,
        default_read_timeout=300.0,
        submit_read_timeout=300.0,
        supports_async=False,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="Volcengine Ark / BytePlus Seedream (single image string or multi list, strict pixel area contract).",
    ),
    "aihubmix_doubao": ImageWireProfile(
        protocol_id="openai_generations",
        endpoint_path="/v1/images/generations",
        size_format="tier",
        ref_mode="single_str",
        max_refs=4,
        batch_key="n",
        is_json_base64=True,
        supports_refs_default=True,
        default_read_timeout=300.0,
        submit_read_timeout=300.0,
        supports_async=False,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="AiHubMix Doubao Seedream uses 1K/2K/4K/auto size tiers and response_format=url.",
    ),
    "zhipu": ImageWireProfile(
        protocol_id="openai_generations",
        endpoint_path="/images/generations",
        size_format="x",
        ref_mode="none",
        max_refs=0,
        batch_key="n",
        is_json_base64=False,
        supports_refs_default=False,
        default_read_timeout=300.0,
        submit_read_timeout=300.0,
        supports_async=False,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="Zhipu BigModel CogView JSON /images/generations under /api/paas/v4.",
    ),
    "qwencloud_intl": ImageWireProfile(
        protocol_id="dashscope_image",
        endpoint_path="/api/v1/services/aigc/multimodal-generation/generation",
        size_format="*",
        ref_mode="messages",
        max_refs=4,
        batch_key="n",
        is_json_base64=True,
        supports_refs_default=True,
        default_read_timeout=300.0,
        submit_read_timeout=60.0,
        supports_async=True,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="QwenCloud international native endpoint (maas.qianwenaiapi.com).",
    ),
    "minimax_image": ImageWireProfile(
        protocol_id="openai_generations",
        endpoint_path="/image_generation",
        size_format="wh",
        ref_mode="subject_ref",
        max_refs=1,
        batch_key="n",
        is_json_base64=True,
        supports_refs_default=True,
        default_read_timeout=300.0,
        submit_read_timeout=300.0,
        supports_async=False,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="Planned adapter descriptor: MiniMax image_generation (subject_reference).",
    ),
    "modelscope": ImageWireProfile(
        protocol_id="openai_generations",
        endpoint_path="/v1/images/generations",
        size_format="x",
        ref_mode="single_str",
        max_refs=1,
        batch_key="n",
        is_json_base64=True,
        supports_refs_default=True,
        default_read_timeout=300.0,
        submit_read_timeout=60.0,
        supports_async=True,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="Planned adapter descriptor: ModelScope X-ModelScope-Async-Mode.",
    ),
    "ppio": ImageWireProfile(
        protocol_id="openai_generations",
        endpoint_path="/v3/async",
        size_format="*",
        ref_mode="multi_list",
        max_refs=4,
        batch_key="n",
        is_json_base64=True,
        supports_refs_default=True,
        default_read_timeout=300.0,
        submit_read_timeout=60.0,
        supports_async=True,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="Planned adapter descriptor: PPIO /v3/async/*.",
    ),
    "dmxapi": ImageWireProfile(
        protocol_id="openai_generations",
        endpoint_path="/v1/images/generations",
        size_format="x",
        ref_mode="multi_list",
        max_refs=4,
        batch_key="n",
        is_json_base64=True,
        supports_refs_default=True,
        default_read_timeout=300.0,
        submit_read_timeout=300.0,
        supports_async=False,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="Planned adapter descriptor: DMXAPI aggregator routing.",
    ),
    "tokenhub": ImageWireProfile(
        protocol_id="openai_generations",
        endpoint_path="/v1/wand/hunyuan-image/v3-generation",
        size_format="*",
        ref_mode="none",
        max_refs=0,
        batch_key="n",
        is_json_base64=False,
        supports_refs_default=False,
        default_read_timeout=300.0,
        submit_read_timeout=60.0,
        supports_async=True,
        cancel_strategy="none",
        drop_blank_canvas=True,
        notes="Planned adapter descriptor: Tencent TokenHub wand endpoints.",
    ),
}

MODEL_ALIAS_GROUPS: dict[str, tuple[str, ...]] = {
    "gemini_image": ("nano-banana", "gemini-2.5-flash-image", "gemini-2.0-flash-exp-image-generation", "gemini-3-pro-image"),
    "seedream": ("doubao-seedream", "seedream-3", "seedream-4", "seedream-5"),
    "dashscope_multimodal": ("qwen-image-max", "qwen-image-plus", "qwen-image-edit", "qwen-image-2", "qwen-image", "z-image-turbo", "z-image", "wan2.7-image", "wan2.6-image"),
    "dashscope_i2i": ("wanx2.1-imageedit", "wan2.5-i2i", "wanx-i2i", "i2i-preview"),
    "dashscope_mt": ("qwen-mt-image",),
}


def _host_of(api_base: str) -> str:
    raw = (api_base or "").strip()
    if raw and "://" not in raw:
        raw = f"https://{raw}"
    try:
        return cloud_http._normalize_hostname(urllib.parse.urlsplit(raw).hostname or "")
    except ValueError:
        return ""


def is_siliconflow_host(api_base: str) -> bool:
    host = _host_of(api_base)
    return host in ("siliconflow.cn", "siliconflow.com") or host.endswith((".siliconflow.cn", ".siliconflow.com"))


def is_volc_ark_host(api_base: str) -> bool:
    host = _host_of(api_base)
    return host == "volces.com" or host.endswith(".volces.com") or host == "bytepluses.com" or host.endswith(".bytepluses.com")


def is_aihubmix_host(api_base: str) -> bool:
    host = _host_of(api_base)
    return host == "aihubmix.com" or host.endswith(".aihubmix.com")


def is_zhipu_host(api_base: str) -> bool:
    host = _host_of(api_base)
    return host == "open.bigmodel.cn" or host.endswith(".bigmodel.cn")


def is_qwencloud_intl_host(api_base: str) -> bool:
    host = _host_of(api_base)
    return host == "maas.qianwenaiapi.com" or host.endswith(".maas.qianwenaiapi.com")


def is_gemini_image_model(model: str) -> bool:
    low = (model or "").strip().lower()
    return ("nano-banana" in low) or ("gemini" in low and "image" in low)


def is_ark_or_seedream_generations(api_base: str, model: str) -> bool:
    """Single source of truth for whether `openai_generations` uses Ark/Seedream `image` ref semantics."""
    model_low = (model or "").strip().lower()
    if is_aihubmix_host(api_base):
        return "seedream" in model_low
    return is_volc_ark_host(api_base) or ("seedream" in model_low)


def resolve_image_wire_profile(protocol: str, api_base: str = "", model: str = "") -> ImageWireProfile:
    """Resolve the most specific immutable wire profile for `(protocol, api_base, model)`."""
    proto = (protocol or "openai_edits").strip().lower()
    model_low = (model or "").strip().lower()
    if proto == "openai_generations":
        if is_siliconflow_host(api_base):
            return IMAGE_WIRE_PROFILES["siliconflow"]
        if is_aihubmix_host(api_base) and "seedream" in model_low:
            return IMAGE_WIRE_PROFILES["aihubmix_doubao"]
        if is_ark_or_seedream_generations(api_base, model):
            return IMAGE_WIRE_PROFILES["volc_ark"]
        if is_zhipu_host(api_base):
            return IMAGE_WIRE_PROFILES["zhipu"]
    if proto == "dashscope_image" and is_qwencloud_intl_host(api_base):
        return IMAGE_WIRE_PROFILES["qwencloud_intl"]
    return IMAGE_WIRE_PROFILES.get(proto, IMAGE_WIRE_PROFILES["openai_edits"])


@dataclass(frozen=True)
class DashScopeRouteSpec:
    """Model-table-driven routing descriptor for Alibaba DashScope / QwenCloud image endpoints."""

    family: str  # "multimodal" | "i2i" | "t2i" | "mt_translate" | "image_gen_async"
    endpoint_suffix: str
    is_sync: bool
    body_family: str  # "messages" | "i2i" | "t2i" | "mt_translate"
    max_refs: int = 4
    default_read_timeout: float = DEFAULT_SYNC_IMAGE_READ_TIMEOUT
    supports_interleave: bool = False


def resolve_dashscope_route(model: str, has_refs: bool = False) -> DashScopeRouteSpec:
    """Select DashScope endpoint by model family (NOT naively by `bool(refs)`)."""
    low = (model or "").strip().lower()
    # 1. Dedicated image translation model
    if "qwen-mt-image" in low:
        return DashScopeRouteSpec(
            family="mt_translate",
            endpoint_suffix="/api/v1/services/aigc/image2image/image-synthesis",
            is_sync=False,
            body_family="mt_translate",
            max_refs=1,
            default_read_timeout=DEFAULT_ASYNC_SUBMIT_READ_TIMEOUT,
        )
    # 2. Classic async image-to-image editing models (MUST precede generic `"edit"` substring check!)
    if any(tok in low for tok in ("wanx2.1-imageedit", "imageedit", "wan2.5-i2i", "-i2i-", "-i2i", "wanx-i2i")):
        return DashScopeRouteSpec(
            family="i2i",
            endpoint_suffix="/api/v1/services/aigc/image2image/image-synthesis",
            is_sync=False,
            body_family="i2i",
            max_refs=4,
            default_read_timeout=DEFAULT_ASYNC_SUBMIT_READ_TIMEOUT,
        )
    # 3. Sync multimodal family (even when refs=0 for qwen-image-max / z-image-turbo / wan2.7-image / wan2.6-image!)
    if any(tok in low for tok in ("qwen-image", "z-image", "wan2.7-image", "wan2.6-image")):
        return DashScopeRouteSpec(
            family="multimodal",
            endpoint_suffix="/api/v1/services/aigc/multimodal-generation/generation",
            is_sync=True,
            body_family="messages",
            max_refs=4,
            default_read_timeout=DEFAULT_SYNC_IMAGE_READ_TIMEOUT,
            supports_interleave=("wan2.6-image" in low),
        )
    # 4. Other edit models with refs fall into multimodal sync
    if has_refs and "edit" in low:
        return DashScopeRouteSpec(
            family="multimodal",
            endpoint_suffix="/api/v1/services/aigc/multimodal-generation/generation",
            is_sync=True,
            body_family="messages",
            max_refs=4,
            default_read_timeout=DEFAULT_SYNC_IMAGE_READ_TIMEOUT,
        )
    # 5. Default classic async text-to-image (e.g. wanx2.1-t2i-turbo)
    return DashScopeRouteSpec(
        family="t2i",
        endpoint_suffix="/api/v1/services/aigc/text2image/image-synthesis",
        is_sync=False,
        body_family="t2i",
        max_refs=0,
        default_read_timeout=DEFAULT_ASYNC_SUBMIT_READ_TIMEOUT,
    )


def resolve_image_request_supports_refs(
    protocol: str,
    api_base: str,
    model: str,
    *,
    has_refs: bool = True,
    has_comfyui_load_image: bool = False,
) -> bool:
    """Return True if the actual outgoing wire payload for this request will transmit reference images."""
    if not has_refs:
        return False
    proto = (protocol or "openai_edits").strip().lower()
    model_low = (model or "").strip().lower()
    if proto in ("openai_edits", "openai_chat", "gemini_native"):
        return True
    if proto == "openai_generations":
        return is_siliconflow_host(api_base) or is_ark_or_seedream_generations(api_base, model)
    if proto == "dashscope_image":
        route = resolve_dashscope_route(model, has_refs=True)
        return route.max_refs > 0
    if proto == "bfl_flux":
        return "kontext" in model_low
    if proto == "fal_queue":
        return ("edit" in model_low) or ("kontext" in model_low)
    if proto == "comfyui":
        return bool(has_comfyui_load_image)
    if proto == "pollinations":
        return False
    return True


def normalize_image_size(raw_size: str, *, sep: str = "x") -> str:
    """Normalize pixel sizes (`1536×1024`, `1536*1024`, `1536X1024` -> `1536x1024`) while preserving tiers (`auto`, `1K`, `2K`, `4K`)."""
    clean = str(raw_size or "").strip()
    if not clean:
        return ""
    m_tier = _TIER_SIZE_RE.match(clean)
    if m_tier:
        val = m_tier.group(1)
        return "auto" if val.lower() == "auto" else val.upper()
    m_px = _SIZE_SEP_RE.match(clean)
    if m_px:
        out_sep = "*" if sep == "*" else "x"
        return f"{int(m_px.group(1))}{out_sep}{int(m_px.group(2))}"
    return clean


def map_aspect_tier(w: int, h: int, *, model: str = "") -> str:
    """Map canvas pixels to AiHubMix / resolution tier strings (`1K` / `2K` / `4K`)."""
    low = (model or "").strip().lower()
    if "4k" in low or max(w, h) >= 3200:
        return "4K"
    if max(w, h) <= 1024 and "seedream-4" not in low and "seedream-5" not in low:
        return "1K"
    return "2K"


def validate_seedream_params(
    size: str = "",
    *,
    width: int = 0,
    height: int = 0,
    image_resolution: str = "",
    background: str = "",
    output_format: str = "",
) -> list[str]:
    """Validate Seedream contract rules and return plain-Chinese violations (`[]` if valid)."""
    violations: list[str] = []
    norm_size = normalize_image_size(size)
    norm_res = normalize_image_size(image_resolution)

    pw, ph = int(width or 0), int(height or 0)
    has_pixel_size = False
    if norm_size:
        m_px = _SIZE_SEP_RE.match(norm_size)
        if m_px:
            pw, ph = int(m_px.group(1)), int(m_px.group(2))
            has_pixel_size = True
        elif not _TIER_SIZE_RE.match(norm_size):
            violations.append(f"Seedream 尺寸格式无效：{norm_size}")
    elif pw > 0 and ph > 0:
        has_pixel_size = True

    if has_pixel_size and (pw <= 0 or ph <= 0):
        violations.append(f"Seedream 像素尺寸必须大于 0：{pw}x{ph}")
    elif not norm_size and (pw < 0 or ph < 0 or ((pw == 0) != (ph == 0))):
        violations.append(f"Seedream 像素尺寸必须大于 0：{pw}x{ph}")

    if has_pixel_size and norm_res and norm_res.lower() != "auto":
        violations.append("Seedream 不支持同时指定像素尺寸（WxH）与清晰度档位（1K/1.5K/2K/4K）。")

    if has_pixel_size and pw > 0 and ph > 0:
        area = pw * ph
        if area < SEEDREAM_MIN_AREA or area > SEEDREAM_MAX_AREA:
            violations.append(
                f"Seedream 像素总面积 {area:,} 超出允许范围（{SEEDREAM_MIN_AREA:,}～{SEEDREAM_MAX_AREA:,}）。"
            )
        ratio = max(pw, ph) / max(1, min(pw, ph))
        if ratio > SEEDREAM_MAX_ASPECT:
            violations.append(f"Seedream 宽高比 {ratio:.2f}:1 超过最大限制 16:1。")

    if norm_res and norm_res.lower() not in ("auto", "1k", "1.5k", "2k", "4k"):
        violations.append(f"Seedream 清晰度档位无效：{image_resolution}")

    bg_low = str(background or "").strip().lower()
    fmt_low = str(output_format or "").strip().lower()
    if bg_low == "transparent" and fmt_low and fmt_low != "png":
        violations.append("Seedream 使用透明背景（transparent）时，输出格式必须为 PNG。")

    return violations


def strip_unsupported_seedream_keys(body: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of `body` excluding keys rejected by Seedream endpoints."""
    return {k: v for k, v in body.items() if k not in SEEDREAM_UNSUPPORTED_KEYS}


def _nearest_ratio_label(w: int, h: int) -> str:
    if w <= 0 or h <= 0:
        return "1:1"
    import math

    aspect = w / float(h)
    cands = (
        ("1:1", 1.0),
        ("3:4", 3 / 4),
        ("4:3", 4 / 3),
        ("2:3", 2 / 3),
        ("3:2", 3 / 2),
        ("9:16", 9 / 16),
        ("16:9", 16 / 9),
        ("21:9", 21 / 9),
    )
    return min(cands, key=lambda item: abs(math.log(aspect / item[1])))[0]


_SILICONFLOW_RATIO_SIZES: dict[str, str] = {
    "1:1": "1024x1024",
    "3:4": "960x1280",
    "4:3": "1280x960",
    "2:3": "768x1152",
    "3:2": "1152x768",
    "9:16": "720x1280",
    "16:9": "1280x720",
    "21:9": "1344x576",
}
_DASHSCOPE_T2I_RATIO_SIZES: dict[str, str] = {
    "1:1": "1024*1024",
    "3:4": "864*1152",
    "4:3": "1152*864",
    "2:3": "768*1152",
    "3:2": "1152*768",
    "9:16": "720*1280",
    "16:9": "1280*720",
    "21:9": "1440*608",
}
_SEEDREAM3_RATIO_SIZES: dict[str, str] = {
    "1:1": "1024x1024",
    "3:4": "864x1152",
    "4:3": "1152x864",
    "2:3": "832x1248",
    "3:2": "1248x832",
    "9:16": "720x1280",
    "16:9": "1280x720",
    "21:9": "1512x648",
}
_SEEDREAM4_RATIO_SIZES: dict[str, str] = {
    "1:1": "2048x2048",
    "3:4": "1728x2304",
    "4:3": "2304x1728",
    "2:3": "1664x2496",
    "3:2": "2496x1664",
    "9:16": "1440x2560",
    "16:9": "2560x1440",
    "21:9": "3024x1296",
}


def map_dashscope_t2i_size(w: int, h: int) -> str:
    """Map canvas dimensions to full 8-ratio DashScope text2image sizes (`*` separator)."""
    return _DASHSCOPE_T2I_RATIO_SIZES[_nearest_ratio_label(w, h)]


def map_image_size(w: int, h: int, protocol: str, base: str = "", model: str = "") -> str:
    """Map canvas dimensions to provider-appropriate size strings across all 8 aspect ratios."""
    proto = (protocol or "").strip().lower()
    model_low = (model or "").strip().lower()
    # DashScope MUST precede `gpt-image` check so separator is always `*`.
    if proto == "dashscope_image":
        cw = max(512, min(1440, int(w)))
        ch = max(512, min(1440, int(h)))
        return f"{cw}*{ch}"
    if _GPT_IMAGE_RE.search(model or ""):
        return "1024x1024" if w == h else ("1024x1536" if h > w else "1536x1024")
    if "dall-e-2" in model_low:
        return "1024x1024"
    if "dall-e-3" in model_low:
        return "1024x1024" if w == h else ("1024x1792" if h > w else "1792x1024")
    ratio_key = _nearest_ratio_label(w, h)
    if is_aihubmix_host(base) and "seedream" in model_low:
        return map_aspect_tier(w, h, model=model)
    if is_siliconflow_host(base):
        return _SILICONFLOW_RATIO_SIZES[ratio_key]
    if "seedream" in model_low or is_volc_ark_host(base):
        if "3-0" in model_low or "3.0" in model_low:
            return _SEEDREAM3_RATIO_SIZES[ratio_key]
        return _SEEDREAM4_RATIO_SIZES[ratio_key]
    return f"{int(w)}x{int(h)}"


def is_payload_too_large_error(status_code: int, message: str) -> bool:
    """Return True strictly for unbilled HTTP 413 or explicit image-size-exceeded 400/422 errors."""
    code = int(status_code or 0)
    if code == 413:
        return True
    if code not in (400, 422):
        return False
    low = str(message or "").lower()
    return any(tok in low for tok in _PAYLOAD_TOO_LARGE_MARKERS)


# --- Reference Image Transparency / Min-Edge / MPO Preparation & Byte-Budget LRU Cache ---


def image_has_real_transparency(im: Image.Image) -> bool:
    """Return True if an image genuinely contains pixels with alpha < 255."""
    if im.mode in ("RGBA", "LA"):
        alpha = im.getchannel("A")
        lo, _hi = alpha.getextrema()
        return int(lo) < 255
    if im.mode == "La":
        lo, _hi = im.convert("LA").getchannel("A").getextrema()
        return int(lo) < 255
    if im.mode in ("PA", "RGBa"):
        lo, _hi = im.convert("RGBA").getchannel("A").getextrema()
        return int(lo) < 255
    if im.mode == "P" and "transparency" in im.info:
        rgba = im.convert("RGBA")
        lo, _hi = rgba.getchannel("A").getextrema()
        return int(lo) < 255
    if "transparency" in im.info and im.mode in ("RGB", "L"):
        rgba = im.convert("RGBA")
        lo, _hi = rgba.getchannel("A").getextrema()
        return int(lo) < 255
    return False


def _is_near_blank_white(rgb: Image.Image) -> bool:
    extrema = rgb.getextrema()
    return all(lo >= 250 for lo, _hi in extrema)


def _pad_to_min_edge(im: Image.Image, min_edge: int, *, keep_alpha: bool) -> tuple[Image.Image, bool]:
    w, h = im.size
    if min(w, h) >= min_edge:
        return im, False
    nw = max(w, min_edge)
    nh = max(h, min_edge)
    bg: Any = (255, 255, 255, 0) if keep_alpha else (255, 255, 255)
    mode = "RGBA" if keep_alpha else "RGB"
    src = im.convert(mode)
    canvas = Image.new(mode, (nw, nh), bg)
    canvas.paste(src, ((nw - w) // 2, (nh - h) // 2))
    return canvas, True


def _target_dims_with_tall_protection(
    w: int,
    h: int,
    max_edge: int,
    *,
    protect_tall: bool,
) -> tuple[int, int] | None:
    if max_edge <= 0 or max(w, h) <= max_edge:
        return None
    short_edge = min(w, h)
    long_edge = max(w, h)
    scale = max_edge / float(long_edge)
    if protect_tall and (long_edge / max(1, short_edge)) >= 2.2:
        # Preserve legibility on tall screenshots without blowing past MAX_PROTECTED_LONG_EDGE
        desired_short = min(short_edge, MIN_PROTECTED_SHORT_EDGE)
        if short_edge * scale < desired_short:
            alt_scale = desired_short / float(short_edge)
            if long_edge * alt_scale <= MAX_PROTECTED_LONG_EDGE:
                scale = alt_scale
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    return (nw, nh)


@dataclass(frozen=True)
class PreparedRefImage:
    """Immutable prepared reference image bytes returned by `RefImagePrepCache`."""

    data: bytes
    ext: str  # ".jpg" | ".png"
    mime: str  # "image/jpeg" | "image/png"
    width: int
    height: int
    kept_original: bool = False
    preserved_alpha: bool = False
    padded_min_edge: bool = False
    stripped_mpo: bool = False


class RefImagePrepCache:
    """Thread-safe byte-budget LRU cache keeping source bytes immutable across failovers."""

    def __init__(
        self,
        *,
        max_total_bytes: int = DEFAULT_REF_CACHE_MAX_BYTES,
        max_entry_bytes: int = DEFAULT_REF_CACHE_MAX_ENTRY_BYTES,
    ) -> None:
        self._max_total = max(1, int(max_total_bytes))
        self._max_entry = max(1, int(max_entry_bytes))
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[Any, ...], PreparedRefImage] = OrderedDict()
        self._total_bytes = 0
        self.hits = 0
        self.misses = 0

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0
            self.hits = 0
            self.misses = 0

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    def prepare(
        self,
        raw_bytes: bytes,
        *,
        max_edge: int,
        quality: int = 90,
        allow_alpha: bool = True,
        min_edge: int = MIN_REF_IMAGE_EDGE,
        protect_tall: bool = True,
    ) -> PreparedRefImage:
        src_bytes = bytes(raw_bytes)
        eff_max_edge = max(0, int(max_edge))
        eff_min_edge = max(1, int(min_edge))
        sha = hashlib.sha256(src_bytes).hexdigest()
        key = (sha, eff_max_edge, int(quality), bool(allow_alpha), eff_min_edge, bool(protect_tall))
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                self._entries.move_to_end(key)
                self.hits += 1
                return cached
            self.misses += 1

        prepared = _encode_ref_bytes(
            src_bytes,
            max_edge=eff_max_edge,
            quality=quality,
            allow_alpha=allow_alpha,
            min_edge=eff_min_edge,
            protect_tall=protect_tall,
        )
        size = len(prepared.data)
        if size <= self._max_entry:
            with self._lock:
                old = self._entries.pop(key, None)
                if old is not None:
                    self._total_bytes -= len(old.data)
                while self._entries and self._total_bytes + size > self._max_total:
                    _k, evicted = self._entries.popitem(last=False)
                    self._total_bytes -= len(evicted.data)
                self._entries[key] = prepared
                self._total_bytes += size
        return prepared


def _encode_ref_bytes(
    src_bytes: bytes,
    *,
    max_edge: int,
    quality: int,
    allow_alpha: bool,
    min_edge: int,
    protect_tall: bool,
) -> PreparedRefImage:
    with Image.open(io.BytesIO(src_bytes)) as raw_im:
        orig_format = (raw_im.format or "").upper()
        orig_mode = raw_im.mode
        n_frames = int(getattr(raw_im, "n_frames", 1) or 1)
        is_mpo = orig_format == "MPO" or (orig_format == "JPEG" and n_frames > 1)
        try:
            exif_orient = int(raw_im.getexif().get(0x0112, 1))
        except Exception:
            exif_orient = 1
        has_alpha = image_has_real_transparency(raw_im)
        im = ImageOps.exif_transpose(raw_im)
        was_int_mode = im.mode in ("I;16", "I;16L", "I;16B", "I;16N", "I", "F")
        if im.mode in ("I;16", "I;16L", "I;16B", "I;16N", "I"):
            trans_val = im.info.get("transparency")
            if isinstance(trans_val, (bytes, bytearray)) and len(trans_val) == 2:
                byte_order = "little" if im.mode == "I;16L" else (sys.byteorder if im.mode == "I;16N" else "big")
                trans_val = int.from_bytes(trans_val, byte_order)
            im_i = convert_int16_to_i(im)
            _lo, hi = im_i.getextrema()
            scale = (255.0 / hi) if hi > 65535 else ((1.0 / 256.0) if hi > 255 else 1.0)
            im_l = im_i.point(lambda v, sc=scale: v * sc).convert("L")
            if isinstance(trans_val, int) and not isinstance(trans_val, bool):
                pos = im_i.point(lambda v, tv=trans_val: v - tv).convert("L")
                neg = im_i.point(lambda v, tv=trans_val: tv - v).convert("L")
                alpha_mask = ImageChops.lighter(pos, neg).point(lambda d: 0 if d == 0 else 255)
                im_l = Image.composite(im_l, Image.new("L", im_l.size, 255), alpha_mask)
            im_l.info.pop("transparency", None)
            im = im_l.convert("RGB")
            has_alpha = False
        elif im.mode == "F":
            im = normalize_float_image_to_l(im).convert("RGB")
            has_alpha = False
        elif im.mode == "La":
            im = im.convert("LA").convert("RGBA" if has_alpha else "RGB")
        elif has_alpha and im.mode != "RGBA":
            im = im.convert("RGBA")
        elif not has_alpha and im.mode != "RGB":
            im = im.convert("RGB")
        orig_w, orig_h = im.size

        resized = False
        eff_max_edge = max(0, int(max_edge))
        tgt = _target_dims_with_tall_protection(orig_w, orig_h, eff_max_edge, protect_tall=protect_tall)
        if tgt is not None:
            im = im.resize(tgt, Image.Resampling.LANCZOS)
            resized = True

        keep_png_alpha = False
        matte_gray = False
        if has_alpha:
            if allow_alpha:
                keep_png_alpha = True
                im = im.convert("RGBA")
            else:
                rgba = im.convert("RGBA")
                white_bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                flattened = Image.alpha_composite(white_bg, rgba).convert("RGB")
                # Guard white text/outlines on transparent canvas (including very thin low-coverage text)
                # from collapsing to pure blank white when flattened.
                _a_lo, a_hi = rgba.getchannel("A").getextrema()
                if int(a_hi) > 0 and _is_near_blank_white(flattened):
                    keep_png_alpha = True
                    im = rgba
                    matte_gray = True
                else:
                    im = flattened
        else:
            im = im.convert("RGB")

        im, padded = _pad_to_min_edge(im, max(1, int(min_edge)), keep_alpha=keep_png_alpha)
        final_w, final_h = im.size

        buf = io.BytesIO()
        out_preserved_alpha = keep_png_alpha
        if keep_png_alpha:
            if matte_gray and not allow_alpha:
                # Subtle neutral matte so callers strictly requiring opaque PNG still see white subjects
                gray_bg = Image.new("RGBA", im.size, (240, 240, 240, 255))
                Image.alpha_composite(gray_bg, im.convert("RGBA")).convert("RGB").save(buf, "PNG", optimize=True)
                out_preserved_alpha = False
            else:
                im.convert("RGBA").save(buf, "PNG", optimize=True)
            out_bytes = buf.getvalue()
            ext, mime = ".png", "image/png"
        else:
            im.convert("RGB").save(buf, "JPEG", quality=int(quality), optimize=True)
            out_bytes = buf.getvalue()
            ext, mime = ".jpg", "image/jpeg"

        # Preserve original bytes when re-encoding grew larger and no structural fix was required
        if (
            not resized
            and not padded
            and not is_mpo
            and not was_int_mode
            and not has_alpha
            and not keep_png_alpha
            and orig_mode not in ("CMYK", "La", "RGBa", "PA")
            and exif_orient == 1
            and orig_format in ("JPEG", "PNG")
            and len(out_bytes) >= len(src_bytes)
        ):
            orig_ext = ".png" if orig_format == "PNG" else ".jpg"
            orig_mime = "image/png" if orig_format == "PNG" else "image/jpeg"
            return PreparedRefImage(
                data=src_bytes,
                ext=orig_ext,
                mime=orig_mime,
                width=final_w,
                height=final_h,
                kept_original=True,
                preserved_alpha=False,
                padded_min_edge=False,
                stripped_mpo=False,
            )

        return PreparedRefImage(
            data=out_bytes,
            ext=ext,
            mime=mime,
            width=final_w,
            height=final_h,
            kept_original=False,
            preserved_alpha=out_preserved_alpha,
            padded_min_edge=padded,
            stripped_mpo=is_mpo,
        )


_GLOBAL_REF_CACHE = RefImagePrepCache()


def get_global_ref_cache() -> RefImagePrepCache:
    """Return the singleton byte-budget LRU reference preprocessing cache."""
    return _GLOBAL_REF_CACHE


# --- Multi-Key Pool Rotation Pointer, Cooldowns & Non-Sensitive Receipts ---


def mask_api_key(key: str) -> str:
    clean = (key or "").strip()
    if not clean:
        return "none"
    if len(clean) <= 4:
        return "****"
    return f"****{clean[-4:]}"


@dataclass(frozen=True)
class ServingCredentialReceipt:
    """Non-sensitive receipt recording which pool slot served a cloud call."""

    index: int
    masked: str

    def to_audit_dict(self) -> dict[str, Any]:
        return {"index": self.index, "masked": self.masked}


@dataclass
class _KeyCooldownEntry:
    cooldown_until: float
    category: str


class KeyPoolState:
    """Thread-safe key rotation pointer + cooldown tracker scoped by `(protocol, origin)`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_used_idx: dict[str, int] = {}
        self._cooldowns: dict[tuple[str, str], _KeyCooldownEntry] = {}

    @staticmethod
    def scope_hash(protocol: str, api_base: str) -> str:
        origin = cloud_http.normalized_origin_key(api_base) if "://" in (api_base or "") else ("", str(api_base), 0)
        raw = f"{(protocol or '').lower()}|{origin[0]}|{origin[1]}|{origin[2]}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _key_fp(key: str) -> str:
        return hashlib.sha256((key or "").encode("utf-8")).hexdigest()[:16]

    def reset(self) -> None:
        with self._lock:
            self._last_used_idx.clear()
            self._cooldowns.clear()

    def ordered_candidates(self, scope: str, keys: list[str], *, now: float | None = None) -> list[tuple[int, str]]:
        if not keys:
            return [(0, "")]
        ts = time.monotonic() if now is None else float(now)
        n = len(keys)
        with self._lock:
            start = (self._last_used_idx.get(scope, -1) + 1) % n
            rotated = [(idx, keys[idx]) for idx in ((start + off) % n for off in range(n))]
            healthy: list[tuple[int, str]] = []
            cooling: list[tuple[float, int, str]] = []
            for idx, key in rotated:
                fp = self._key_fp(key)
                entry = self._cooldowns.get((scope, fp))
                if entry is not None and entry.cooldown_until > ts:
                    cooling.append((entry.cooldown_until, idx, key))
                else:
                    if entry is not None:
                        self._cooldowns.pop((scope, fp), None)
                    healthy.append((idx, key))
            if healthy:
                # Keep cooling keys as final fallback only after healthy candidates
                cooling.sort(key=lambda item: item[0])
                return healthy + [(idx, key) for _, idx, key in cooling]
            # Every key is currently cooling down: try earliest-expiring first
            cooling.sort(key=lambda item: item[0])
            return [(idx, key) for _, idx, key in cooling]

    def mark_success(self, scope: str, key_index: int, key: str) -> None:
        fp = self._key_fp(key)
        with self._lock:
            self._last_used_idx[scope] = int(key_index)
            self._cooldowns.pop((scope, fp), None)

    def mark_failure(
        self,
        scope: str,
        key: str,
        category: str,
        *,
        retry_after: float | None = None,
        now: float | None = None,
    ) -> None:
        if not key:
            return
        cat = (category or "").strip().lower()
        if cat in ("auth", "billing"):
            cool_sec = 600.0
        elif cat == "rate_limit":
            cool_sec = 30.0
            if retry_after is not None:
                try:
                    val = float(retry_after)
                    if math.isfinite(val):
                        cool_sec = max(1.0, min(300.0, val))
                except (TypeError, ValueError):
                    pass
        else:
            return
        ts = time.monotonic() if now is None else float(now)
        fp = self._key_fp(key)
        with self._lock:
            self._cooldowns[(scope, fp)] = _KeyCooldownEntry(cooldown_until=ts + cool_sec, category=cat)

    @staticmethod
    def build_receipt(key_index: int, key: str) -> ServingCredentialReceipt:
        return ServingCredentialReceipt(index=int(key_index), masked=mask_api_key(key))


_GLOBAL_KEY_POOL_STATE = KeyPoolState()


def get_global_key_pool_state() -> KeyPoolState:
    """Return the singleton thread-safe key pool cooldown/rotation tracker."""
    return _GLOBAL_KEY_POOL_STATE


# --- Safe Custom Headers & Body Merger (Core-Fields-Win) ---


def sanitize_custom_headers(
    raw_headers: Any,
    *,
    reserved_lower: frozenset[str] = frozenset(),
) -> tuple[dict[str, str], list[str]]:
    """Validate optional custom headers (ASCII-only, no CRLF, no hop-by-hop or reserved overrides)."""
    if not isinstance(raw_headers, dict) or not raw_headers:
        return {}, []
    out: dict[str, str] = {}
    warnings: list[str] = []
    blocked = _HOP_BY_HOP_HEADERS | {h.lower() for h in reserved_lower} | cloud_http.SENSITIVE_HEADERS_LOWER
    for raw_k, raw_v in raw_headers.items():
        k = str(raw_k or "").strip()
        v = str(raw_v if raw_v is not None else "").strip()
        if not k or not _HEADER_NAME_RE.fullmatch(k):
            warnings.append(f"已忽略非法自定义请求头名：{k[:40]}")
            continue
        k_low = k.lower()
        if k_low in blocked or k_low.endswith(cloud_http._SENSITIVE_HEADER_SUFFIXES):
            warnings.append(f"为保护安全，已忽略受保护或敏感的自定义请求头：{k}")
            continue
        if any(ch in v for ch in ("\r", "\n", "\x00")):
            warnings.append(f"已忽略包含换行或控制字符的自定义请求头：{k}")
            continue
        try:
            k.encode("ascii")
            v.encode("ascii")
        except UnicodeEncodeError:
            warnings.append(f"已忽略包含非英文字符的自定义请求头：{k}")
            continue
        out[k] = v
    return out, warnings


def merge_custom_body(
    core_body: dict[str, Any],
    custom_body: Any,
    *,
    protected_keys: frozenset[str] = CORE_PROTECTED_PARAMS,
) -> tuple[dict[str, Any], list[str]]:
    """Merge optional custom body params ensuring core fields ALWAYS win."""
    if not isinstance(custom_body, dict) or not custom_body:
        return dict(core_body), []
    blocked_lower = {str(k).lower() for k in protected_keys} | {str(k).lower() for k in core_body}
    filtered: dict[str, Any] = {}
    warnings: list[str] = []
    for k, v in custom_body.items():
        ks = str(k or "").strip()
        if not ks:
            continue
        if ks.lower() in blocked_lower:
            warnings.append(f"自定义参数 {ks} 不允许覆盖核心字段，已自动保留软件默认值。")
            continue
        if v is None or v == "":
            continue
        filtered[ks] = v
    merged = dict(filtered)
    merged.update(core_body)
    return merged, warnings


# --- ComfyUI URL, Error Expansion, UI->API Workflow Conversion & Safe Cancel Helpers ---


def build_comfyui_url(
    root_base: str,
    path: str,
    extra_query: dict[str, str] | None = None,
    *,
    override_query: bool = False,
) -> str:
    """Safely join a ComfyUI root URL (preserving existing `?token=...`) with `path` and `extra_query`."""
    raw = (root_base or "").strip()
    if raw and "://" not in raw and not raw.startswith("/"):
        raw = f"http://{raw}"
    sp = urllib.parse.urlsplit(raw)
    base_path = re.sub(r"/prompt/?$", "", sp.path.rstrip("/"), flags=re.IGNORECASE)
    raw_sub = (path or "").strip()
    if raw_sub.startswith("/"):
        raw_sub = "/" + raw_sub.lstrip("/")
    elif raw_sub and not raw_sub.startswith("?"):
        raw_sub = f"/{raw_sub}"
    sub_sp = urllib.parse.urlsplit(raw_sub)
    sub_path = sub_sp.path or ("/" if not raw_sub else "")
    if sub_path and not sub_path.startswith("/"):
        sub_path = f"/{sub_path}"
    full_path = re.sub(r"/{2,}", "/", f"{base_path}{sub_path}") if sub_path else (base_path or "/")
    pairs = urllib.parse.parse_qsl(sp.query, keep_blank_values=True)
    if sub_sp.query:
        sub_pairs = urllib.parse.parse_qsl(sub_sp.query, keep_blank_values=True)
        if override_query:
            sub_keys = {sk.lower() for sk, _ in sub_pairs}
            pairs = [(k, v) for k, v in pairs if k.lower() not in sub_keys]
            pairs.extend(sub_pairs)
        else:
            existing_keys = {k.lower() for k, _ in pairs}
            for sk, sv in sub_pairs:
                if sk.lower() not in existing_keys:
                    pairs.append((sk, sv))
    if extra_query:
        if override_query:
            override_keys = {ek.lower() for ek in extra_query}
            pairs = [(k, v) for k, v in pairs if k.lower() not in override_keys]
            for ek, ev in extra_query.items():
                pairs.append((ek, ev))
        else:
            existing_keys = {k.lower() for k, _ in pairs}
            for ek, ev in extra_query.items():
                if ek.lower() not in existing_keys:
                    pairs.append((ek, ev))
    return urllib.parse.urlunsplit((sp.scheme, sp.netloc, full_path, urllib.parse.urlencode(pairs), ""))


def format_comfyui_prompt_error(payload: Any, fallback_msg: str = "") -> str:
    """Expand ComfyUI `node_errors.{id}.errors[]` into a readable message naming exact failing nodes."""
    parts: list[str] = []
    if isinstance(payload, dict):
        top_err = payload.get("error")
        if isinstance(top_err, dict):
            msg = str(top_err.get("message") or "").strip()
            details = str(top_err.get("details") or "").strip()
            if msg:
                parts.append(f"{msg}（{details}）" if details else msg)
        elif isinstance(top_err, str) and top_err.strip():
            parts.append(top_err.strip())
        node_errors = payload.get("node_errors")
        if isinstance(node_errors, dict):
            for node_id, info in node_errors.items():
                if not isinstance(info, dict):
                    continue
                ctype = str(info.get("class_type") or "").strip()
                label = f"节点 {node_id}（{ctype}）" if ctype else f"节点 {node_id}"
                errs = info.get("errors")
                if isinstance(errs, list):
                    for err_item in errs:
                        if isinstance(err_item, dict):
                            em = str(err_item.get("message") or "").strip()
                            ed = str(err_item.get("details") or "").strip()
                            detail_txt = f"{em} {ed}".strip() if (em or ed) else "参数校验失败"
                            parts.append(f"{label}：{detail_txt}")
                        elif err_item:
                            parts.append(f"{label}：{err_item}")
    if parts:
        return "；".join(parts)[:600]
    return fallback_msg or "ComfyUI 工作流校验失败。"


def compare_semver(version_a: str, version_b: str) -> int:
    """Compare dotted semantic versions (e.g. `'0.3.57-rc1'` vs `'0.3.57'`). Returns -1, 0, or 1."""
    def _parse(v: str) -> tuple[list[int], list[str]]:
        s = str(v or "").strip().split("+", 1)[0]
        if "-" in s:
            core_s, pre_s = s.split("-", 1)
        else:
            core_s, pre_s = s, ""
        nums = [int(x) for x in re.findall(r"\d+", core_s)[:3]]
        while len(nums) < 3:
            nums.append(0)
        pre_ids = [p for p in pre_s.strip().split(".") if p] if pre_s.strip() else []
        return nums, pre_ids

    na, pa = _parse(version_a)
    nb, pb = _parse(version_b)
    if na != nb:
        return -1 if na < nb else 1
    if not pa and not pb:
        return 0
    if pa and not pb:
        return -1
    if not pa and pb:
        return 1
    for ia, ib in zip(pa, pb):
        if ia == ib:
            continue
        da, db = ia.isdigit(), ib.isdigit()
        if da and db:
            return -1 if int(ia) < int(ib) else 1
        if da != db:
            return -1 if da else 1
        return -1 if ia < ib else 1
    return -1 if len(pa) < len(pb) else (1 if len(pa) > len(pb) else 0)


def convert_comfyui_ui_to_api(
    workflow: dict[str, Any],
    object_info: dict[str, Any] | None = None,
    *,
    seed: int | None = None,
) -> dict[str, Any]:
    """Convert ComfyUI web-UI workflow `{nodes, links}` JSON into API prompt graph format.

    If `workflow` is already an API prompt dict (`{node_id: {class_type, inputs}}`), returns a deep-ish copy.
    Handles muted (`mode == 2`), bypassed (`mode == 4`), `PrimitiveNode` passthrough, link wiring,
    `object_info.input_order` widget alignment, and `randomize` seed rerolling.
    """
    if not isinstance(workflow, dict):
        raise ValueError("ComfyUI 工作流必须是 JSON 对象。")
    # Reject corrupt `"nodes"` field rather than treating it as an API prompt graph
    if "nodes" in workflow:
        if not isinstance(workflow.get("nodes"), list):
            raise ValueError("ComfyUI UI 工作流的 nodes 字段必须是列表。")
    else:
        return json.loads(json.dumps(workflow))

    nodes_raw = workflow.get("nodes") or []
    links_raw = workflow.get("links") if isinstance(workflow.get("links"), list) else []
    nodes_by_id: dict[str, dict[str, Any]] = {}
    for nd in nodes_raw:
        if isinstance(nd, dict) and nd.get("id") is not None:
            nodes_by_id[str(nd["id"])] = nd

    def _safe_int(val: Any, default: int = 0) -> int:
        try:
            return int(val) if val is not None and not isinstance(val, bool) else default
        except (TypeError, ValueError):
            return default

    # link_id -> (src_node_id, src_slot_idx); reject unhashable link IDs from corrupt JSON
    links_map: dict[Any, tuple[str, int]] = {}
    link_types: dict[Any, str] = {}
    for lk in links_raw:
        if isinstance(lk, list) and len(lk) >= 3:
            lid_key = lk[0]
            if isinstance(lid_key, (int, str)) and not isinstance(lid_key, bool):
                links_map[lid_key] = (str(lk[1]), _safe_int(lk[2], 0))
                if len(lk) >= 6 and isinstance(lk[5], str):
                    link_types[lid_key] = lk[5].strip().upper()
        elif isinstance(lk, dict) and "id" in lk and "origin_id" in lk:
            lid_key = lk["id"]
            if isinstance(lid_key, (int, str)) and not isinstance(lid_key, bool):
                links_map[lid_key] = (str(lk["origin_id"]), _safe_int(lk.get("origin_slot"), 0))
                if isinstance(lk.get("type"), str):
                    link_types[lid_key] = str(lk["type"]).strip().upper()

    def _is_valid_link_key(val: Any) -> bool:
        return isinstance(val, (int, str)) and not isinstance(val, bool) and val in links_map

    def _resolve_link(src_id: str, src_slot: int) -> tuple[str, int] | Any:
        # Iterative DFS with shared `visited` set runs in O(V+E), avoiding RecursionError and diamond DAG blowup
        visited: set[str] = set()
        stack: list[tuple[str, int]] = [(src_id, src_slot)]
        while stack:
            cur_id, cur_slot = stack.pop()
            if cur_id in visited:
                continue
            visited.add(cur_id)
            nd = nodes_by_id.get(cur_id)
            if not nd:
                continue
            mode = _safe_int(nd.get("mode"), 0)
            ntype = str(nd.get("type") or "").strip()
            # Muted nodes produce no usable output
            if mode == 2:
                continue
            # PrimitiveNode expands directly to its literal widget value
            if ntype == "PrimitiveNode":
                wvals = nd.get("widgets_values")
                if isinstance(wvals, list) and wvals:
                    return wvals[0]
                continue
            # Bypassed (`mode == 4`) and `Reroute` nodes pass through connected upstream links
            if mode == 4 or ntype == "Reroute":
                nd_inputs = nd.get("inputs") if isinstance(nd.get("inputs"), list) else []
                nd_outputs = nd.get("outputs") if isinstance(nd.get("outputs"), list) else []
                conn_entries: list[tuple[int, str, tuple[str, int]]] = []
                for inp_idx, inp in enumerate(nd_inputs):
                    if isinstance(inp, dict) and _is_valid_link_key(inp.get("link")):
                        lid = inp["link"]
                        inp_type = str(inp.get("type") or "").strip().upper()
                        if not inp_type or inp_type == "*":
                            inp_type = link_types.get(lid, "")
                        if inp_type == "*":
                            inp_type = ""
                        conn_entries.append((inp_idx, inp_type, links_map[lid]))
                if mode == 4 and ntype != "Reroute" and conn_entries and (len(nd_outputs) > 1 or cur_slot > 0):
                    out_type = ""
                    if 0 <= cur_slot < len(nd_outputs) and isinstance(nd_outputs[cur_slot], dict):
                        ot = str(nd_outputs[cur_slot].get("type") or "").strip().upper()
                        if ot and ot != "*":
                            out_type = ot
                    preferred: list[tuple[str, int]] = []
                    fallback: list[tuple[str, int]] = []
                    if out_type:
                        exact_slot = [t for idx_i, itype, t in conn_entries if itype == out_type and idx_i == cur_slot]
                        other_type = [t for idx_i, itype, t in conn_entries if itype == out_type and idx_i != cur_slot]
                        non_match = [t for _idx_i, itype, t in conn_entries if itype != out_type]
                        preferred = exact_slot + other_type
                        fallback = non_match
                    if not preferred:
                        preferred = [t for idx_i, _itype, t in conn_entries if idx_i == cur_slot]
                        fallback = [t for idx_i, _itype, t in conn_entries if idx_i != cur_slot]
                    connected = preferred + fallback
                else:
                    connected = [t for _idx_i, _itype, t in conn_entries]
                # Push in reverse order so the highest-priority connected input is tried first, falling back if muted/cyclic
                for up_id, up_slot in reversed(connected):
                    if up_id not in visited:
                        stack.append((up_id, up_slot))
                continue
            return (cur_id, cur_slot)
        return None

    api_prompt: dict[str, Any] = {}
    for nid, nd in nodes_by_id.items():
        mode = _safe_int(nd.get("mode"), 0)
        ntype = str(nd.get("type") or "").strip()
        if not ntype or mode in (2, 4) or ntype in ("PrimitiveNode", "Note", "Reroute"):
            continue
        inputs_out: dict[str, Any] = {}
        linked_names: set[str] = set()
        nd_inputs_list = nd.get("inputs") if isinstance(nd.get("inputs"), list) else []
        for inp in nd_inputs_list:
            if not isinstance(inp, dict):
                continue
            iname = str(inp.get("name") or "").strip()
            lid = inp.get("link")
            if iname and _is_valid_link_key(lid):
                up_id, up_slot = links_map[lid]
                resolved = _resolve_link(up_id, up_slot)
                if isinstance(resolved, tuple):
                    inputs_out[iname] = [resolved[0], resolved[1]]
                    linked_names.add(iname)
                elif resolved is not None:
                    inputs_out[iname] = resolved
                    linked_names.add(iname)

        wvals = nd.get("widgets_values")
        if isinstance(wvals, dict):
            for k, v in wvals.items():
                if k not in linked_names:
                    inputs_out[k] = v
        elif isinstance(wvals, list) and wvals:
            info = (object_info or {}).get(ntype) if isinstance(object_info, dict) else None
            control_modes = ("randomize", "fixed", "increment", "decrement")
            widget_meta_names = {
                str(inp.get("name")).strip()
                for inp in nd_inputs_list
                if isinstance(inp, dict) and inp.get("widget") and str(inp.get("name") or "").strip()
            }
            widget_scalar_types = ("INT", "FLOAT", "STRING", "BOOLEAN", "COMBO")

            def _is_widget_key(key_name: str, spec_map: dict[str, Any]) -> bool:
                if key_name in widget_meta_names:
                    return True
                if not spec_map or key_name not in spec_map:
                    return True
                spec = spec_map.get(key_name)
                if not isinstance(spec, (list, tuple)) or not spec:
                    return True
                first = spec[0]
                if isinstance(first, (list, tuple)):
                    return True
                if isinstance(first, str):
                    return first.strip().upper() in widget_scalar_types
                return False

            ordered_keys: list[str] = []
            if isinstance(info, dict):
                inp_order = info.get("input_order") or {}
                inp_specs = info.get("input") if isinstance(info.get("input"), dict) else {}
                for sec in ("required", "optional"):
                    sec_dict = inp_specs.get(sec) if isinstance(inp_specs.get(sec), dict) else {}
                    sec_order = inp_order.get(sec)
                    if isinstance(sec_order, list):
                        raw_sec_keys = [str(x) for x in sec_order]
                    elif sec_dict:
                        raw_sec_keys = [str(x) for x in sec_dict.keys()]
                    else:
                        raw_sec_keys = []
                    for k_name in raw_sec_keys:
                        if _is_widget_key(k_name, sec_dict):
                            ordered_keys.append(k_name)

            def _skip_seed_control_if_present(idx: int) -> int:
                if idx < len(wvals) and wvals[idx] in control_modes:
                    return idx + 1
                return idx

            def _consume_linked_widget_slot(key_name: str, idx: int) -> tuple[int, bool]:
                # ComfyUI UI workflows often retain the widget value and trailing control_after_generate
                # token in `widgets_values` even after `seed` / `noise_seed` is converted to a linked input.
                if idx >= len(wvals):
                    return idx, False
                if key_name in ("seed", "noise_seed"):
                    if wvals[idx] in control_modes:
                        return idx + 1, True
                    if idx + 1 < len(wvals) and wvals[idx + 1] in control_modes:
                        return idx + 2, True
                    if key_name in widget_meta_names:
                        return idx + 1, False
                    return idx, False
                if key_name in widget_meta_names:
                    return idx + 1, False
                return idx, False

            if ordered_keys:
                w_idx = 0
                consumed_seed_control = False
                for key_name in ordered_keys:
                    if key_name == "control_after_generate" and consumed_seed_control:
                        consumed_seed_control = False
                        continue
                    consumed_seed_control = False
                    if w_idx >= len(wvals):
                        break
                    if key_name in linked_names:
                        w_idx, consumed_seed_control = _consume_linked_widget_slot(key_name, w_idx)
                        continue
                    val = wvals[w_idx]
                    w_idx += 1
                    # Skip ComfyUI UI control_after_generate widget placeholder following seed
                    if val in control_modes and key_name in ("control_after_generate",):
                        continue
                    inputs_out[key_name] = val
                    if key_name in ("seed", "noise_seed") and w_idx < len(wvals) and wvals[w_idx] in control_modes:
                        if wvals[w_idx] == "randomize":
                            inputs_out[key_name] = int(seed if seed is not None else random.randint(1, 2**31 - 1))
                        w_idx += 1
                        consumed_seed_control = True
            else:
                # Fallback without `object_info`: walk widget inputs in order, skipping linked slots
                # and trailing `randomize`/`fixed`/`increment`/`decrement` placeholders after seed widgets.
                all_widget_keys = [
                    str(inp.get("name")).strip()
                    for inp in nd_inputs_list
                    if isinstance(inp, dict) and inp.get("widget") and str(inp.get("name") or "").strip()
                ]
                w_idx = 0
                consumed_seed_control = False
                for key_name in all_widget_keys:
                    if key_name == "control_after_generate" and consumed_seed_control:
                        consumed_seed_control = False
                        continue
                    consumed_seed_control = False
                    if w_idx >= len(wvals):
                        break
                    if key_name in linked_names:
                        w_idx, consumed_seed_control = _consume_linked_widget_slot(key_name, w_idx)
                        continue
                    val = wvals[w_idx]
                    w_idx += 1
                    if val in control_modes and key_name in ("control_after_generate",):
                        continue
                    inputs_out[key_name] = val
                    if key_name in ("seed", "noise_seed"):
                        if w_idx < len(wvals) and wvals[w_idx] in control_modes:
                            if wvals[w_idx] == "randomize":
                                inputs_out[key_name] = int(seed if seed is not None else random.randint(1, 2**31 - 1))
                            w_idx = _skip_seed_control_if_present(w_idx)
                            consumed_seed_control = True
        api_prompt[nid] = {"class_type": ntype, "inputs": inputs_out}
    return api_prompt


def inject_comfyui_prompt_and_refs(
    api_prompt: dict[str, Any],
    instruction: str,
    uploaded_ref_names: list[str] | None = None,
    *,
    seed: int | None = None,
    width: int = 0,
    height: int = 0,
) -> tuple[dict[str, Any], int]:
    """Patch positive prompt, seed, dimensions, and `LoadImage` nodes in a ComfyUI API prompt graph.

    Returns `(patched_prompt, bound_ref_count)`.
    """
    graph: dict[str, Any] = json.loads(json.dumps(api_prompt))
    refs = list(uploaded_ref_names or [])
    pos_nodes: list[str] = []
    neg_roots: list[str] = []

    for node in graph.values():
        if not isinstance(node, dict):
            continue
        ctype = str(node.get("class_type") or "")
        inps = node.get("inputs")
        if not isinstance(inps, dict):
            continue
        if "Sampler" in ctype:
            if isinstance(inps.get("positive"), list) and inps["positive"]:
                pos_nodes.append(str(inps["positive"][0]))
            elif isinstance(inps.get("guider"), list) and inps["guider"]:
                pos_nodes.append(str(inps["guider"][0]))
            if isinstance(inps.get("negative"), list) and inps["negative"]:
                neg_roots.append(str(inps["negative"][0]))
        if seed is not None:
            if "seed" in inps and isinstance(inps["seed"], (int, float)) and not isinstance(inps["seed"], bool):
                inps["seed"] = int(seed)
            if "noise_seed" in inps and isinstance(inps["noise_seed"], (int, float)) and not isinstance(inps["noise_seed"], bool):
                inps["noise_seed"] = int(seed)
        if width > 0 and height > 0 and ctype in ("EmptyLatentImage", "EmptySD3LatentImage"):
            inps["width"] = max(64, (int(width) // 64) * 64)
            inps["height"] = max(64, (int(height) // 64) * 64)

    def _patch_upstream_prompt(start_id: str, visited: set[str]) -> bool:
        if not start_id or start_id in visited or len(visited) > 64:
            return False
        visited.add(start_id)
        target = graph.get(start_id)
        if not isinstance(target, dict):
            return False
        t_inps = target.get("inputs")
        if not isinstance(t_inps, dict):
            return False
        if "text" in t_inps:
            if isinstance(t_inps["text"], str):
                t_inps["text"] = instruction
                return True
        elif str(target.get("class_type") or "") == "CLIPTextEncode":
            t_inps["text"] = instruction
            return True
        # Walk upstream through intermediate conditioning/guidance/text nodes (e.g. FluxGuidance, BasicGuider, ControlNetApply, ConditioningConcat)
        for link_key in ("conditioning", "positive", "guider", "conditioning_1", "conditioning_2", "conditioning_to", "conditioning_from", "cond", "text"):
            link_val = t_inps.get(link_key)
            if isinstance(link_val, list) and link_val:
                if _patch_upstream_prompt(str(link_val[0]), visited):
                    return True
        return False

    def _collect_upstream(start_ids: list[str], link_keys: tuple[str, ...]) -> set[str]:
        reached: set[str] = set()
        stack = [sid for sid in start_ids if sid]
        while stack and len(reached) <= 256:
            cur = stack.pop()
            if not cur or cur in reached:
                continue
            reached.add(cur)
            target = graph.get(cur)
            if not isinstance(target, dict):
                continue
            t_inps = target.get("inputs")
            if not isinstance(t_inps, dict):
                continue
            for lk in link_keys:
                lv = t_inps.get(lk)
                if isinstance(lv, list) and lv:
                    nxt = str(lv[0])
                    if nxt and nxt not in reached:
                        stack.append(nxt)
        return reached

    patched_prompt = False
    for pn in pos_nodes:
        if _patch_upstream_prompt(pn, set()):
            patched_prompt = True
    if not patched_prompt:
        pos_reachable = _collect_upstream(
            pos_nodes,
            ("conditioning", "positive", "guider", "conditioning_1", "conditioning_2", "conditioning_to", "conditioning_from", "cond", "text"),
        )
        for pid in pos_reachable:
            pnode = graph.get(pid)
            if isinstance(pnode, dict) and isinstance(pnode.get("inputs"), dict):
                nv = pnode["inputs"].get("negative")
                if isinstance(nv, list) and nv:
                    neg_roots.append(str(nv[0]))
        neg_reachable = _collect_upstream(
            neg_roots,
            ("conditioning", "negative", "conditioning_1", "conditioning_2", "conditioning_to", "conditioning_from", "cond", "text"),
        )
        neg_only_nodes = neg_reachable - pos_reachable
        for nid, node in graph.items():
            if str(nid) in neg_only_nodes:
                continue
            if isinstance(node, dict) and str(node.get("class_type") or "") == "CLIPTextEncode":
                inps = node.get("inputs")
                if isinstance(inps, dict) and ("text" not in inps or isinstance(inps["text"], str)):
                    inps["text"] = instruction
                    break

    bound = 0
    if refs:
        for node in graph.values():
            if bound >= len(refs):
                break
            if isinstance(node, dict) and str(node.get("class_type") or "") == "LoadImage":
                inps = node.get("inputs")
                if isinstance(inps, dict):
                    inps["image"] = refs[bound]
                    bound += 1
    return graph, bound


def filter_safe_comfyui_workflow_paths(raw_items: Any) -> list[str]:
    """Filter `/v2/userdata?path=workflows` entries, rejecting traversal or reserved routing characters."""
    out: list[str] = []
    if not isinstance(raw_items, list):
        return out
    for item in raw_items:
        name = item.get("path") if isinstance(item, dict) else str(item or "")
        raw_str = str(name or "")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_str):
            continue
        clean = raw_str.strip().replace("\\", "/")
        if not clean or not clean.lower().endswith(".json"):
            continue
        if clean.startswith("/") or ".." in clean.split("/") or any(ch in clean for ch in ("?", "#", "\x00", "%", ":")):
            continue
        out.append(clean)
    return out
