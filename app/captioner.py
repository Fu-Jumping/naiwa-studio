"""Post-generation meme caption renderer (separated from image generation)."""

from __future__ import annotations

import array
import base64
from collections import OrderedDict
import io
import math
import os
import re
import struct
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, UnidentifiedImageError

from app.cloud_parsers import convert_int16_to_i

OVERLAY_CAPTION_STYLES = {"redbar", "topstroke", "bottom_sub", "bubble", "burst"}
FRAME_CAPTION_STYLES = {"whitebar", "blackbar", "polaroid", "meme_duet"}
VALID_CAPTION_STYLES = {"none"} | OVERLAY_CAPTION_STYLES | FRAME_CAPTION_STYLES

VALID_CAPTION_FONTS = {"sans", "serif", "kaiti", "modern"}
VALID_CAPTION_ALIGNS = {"left", "center", "right"}
VALID_BUBBLE_TAILS = {"down-left", "down-right", "up-left", "up-right", "none"}
VALID_FRAME_MODES = {"append", "overlay"}
VALID_TEXT_DIRS = {"horizontal", "vertical"}

STYLE_DEFAULT_POS: dict[str, tuple[float, float]] = {
    "redbar": (0.0, 0.0),
    "topstroke": (0.5, 0.02),
    "bottom_sub": (0.5, 0.93),
    "bubble": (0.5, 0.08),
    "burst": (0.86, 0.14),
}

_STYLE_DEFAULT_BG_OPACITY: dict[str, float] = {
    "bottom_sub": 0.0,
    "redbar": 0.96,
    "bubble": 0.98,
    "burst": 0.98,
}

_STYLE_DEFAULT_STROKE_SCALE: dict[str, float] = {
    "topstroke": 1.0,
    "meme_duet": 1.0,
    "bottom_sub": 1.0,
    "bubble": 1.0,
    "burst": 1.0,
    "redbar": 0.0,
    "whitebar": 0.0,
    "blackbar": 0.0,
    "polaroid": 0.0,
}

_VERTICAL_PUNCT_MAP: dict[str, str] = {
    "（": "︵",
    "）": "︶",
    "【": "︻",
    "】": "︼",
    "《": "︽",
    "》": "︾",
    "〈": "︿",
    "〉": "﹀",
    "「": "﹁",
    "」": "﹂",
    "『": "﹃",
    "』": "﹄",
    "(": "︵",
    ")": "︶",
    "[": "︹",
    "]": "︺",
    "{": "︷",
    "}": "︸",
    "—": "｜",
    "－": "｜",
    "…": "︙",
    "～": "︴",
    "〜": "︴",
}
_VERTICAL_SMALL_PUNCT = set("，。、；：")
_VERTICAL_MEDIUM_PUNCT = set("！？")

# Deterministic asymmetric comic starburst spike lengths (14 outer spikes + 14 inner valleys)
_BURST_SPIKE_SCALES = (
    1.38, 1.24, 1.46, 1.28, 1.36, 1.22, 1.48,
    1.26, 1.40, 1.24, 1.44, 1.23, 1.35, 1.30,
)
_BURST_ANGLE_OFFSETS = (
    0.02, -0.03, 0.04, -0.02, 0.03, -0.04, 0.01,
    0.04, -0.02, 0.03, -0.03, 0.02, -0.04, 0.03,
)

_MAX_EXTRA_LAYERS = 4
_MAX_TEXT_SPANS = 24
# 24 overlapping spans can flatten to at most 2*24-1 = 47 disjoint segments.
_MAX_MERGED_SPANS = 64
_MAX_LINES = 6
_MAX_TEXT_LEN = 160
_MAX_SUBTEXT_LEN = 120
_MAX_EXTRA_TEXT_LEN = 120
_MAX_IMAGE_SIDE = 10_000
_MAX_IMAGE_PIXELS = 25_000_000

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\x0b|\x0c|\x1c|\x1d|\x1e|\x85|\u2028|\u2029")
_UNSET = object()
_FONT_CACHE_LOCK = threading.Lock()
_FONT_PATH_CACHE: dict[tuple[str, bool], tuple[str, bool] | None] = {}
_FALLBACK_PATHS_CACHE: dict[str, tuple[str, ...]] = {}
_FONT_OBJ_CACHE_MAX = 64
_FALLBACK_FONT_CACHE_MAX = 64
_NOTDEF_CACHE_MAX = 64
_GLYPH_PROBE_CACHE_MAX = 2048
_FONT_OBJ_CACHE: OrderedDict[
    tuple[str, int, bool],
    tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, bool, bool, bool],
] = OrderedDict()
_FALLBACK_FONT_CACHE: OrderedDict[
    tuple[str, int],
    tuple[tuple[str, ImageFont.FreeTypeFont], ...],
] = OrderedDict()
_NOTDEF_CACHE: OrderedDict[Any, tuple[tuple[int, int], bytes]] = OrderedDict()
_GLYPH_PROBE_CACHE: OrderedDict[tuple[Any, str], bool] = OrderedDict()
_ORIG_PATH_IS_FILE = Path.is_file


def _lru_get(od: OrderedDict[Any, Any], key: Any, default: Any = _UNSET) -> Any:
    val = od.get(key, _UNSET)
    if val is not _UNSET:
        od.move_to_end(key)
        return val
    return default


def _lru_put(od: OrderedDict[Any, Any], key: Any, value: Any, max_size: int) -> None:
    od[key] = value
    od.move_to_end(key)
    while len(od) > max_size:
        od.popitem(last=False)


def _emoji_font_candidates() -> tuple[str, ...]:
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    return (
        str(win_fonts / "seguiemj.ttf"),
        "/System/Library/Fonts/Apple Color Emoji.ttc",
        "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
        "/usr/share/fonts/noto/NotoColorEmoji.ttf",
        "/usr/share/fonts/truetype/twemoji/TwemojiMozilla.ttf",
    )


def _ext_glyph_font_candidates() -> tuple[str, ...]:
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    return (
        str(win_fonts / "simsunb.ttf"),
        str(win_fonts / "seguisym.ttf"),
        str(win_fonts / "arialuni.ttf"),
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/Library/Fonts/Arial Unicode.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/symbola/Symbola.ttf",
    )


_ZERO_WIDTH_NON_JOINERS = frozenset(
    {
        "\u200b",
        "\u200c",
        "\u200e",
        "\u200f",
        "\u202a",
        "\u202b",
        "\u202c",
        "\u202d",
        "\u202e",
        "\u2060",
        "\u2066",
        "\u2067",
        "\u2068",
        "\u2069",
        "\ufeff",
    }
)
_ZERO_WIDTH_FORMAT_CHARS = _ZERO_WIDTH_NON_JOINERS | frozenset({"\u200d"})
_NON_NEWLINE_CTRL_RE = re.compile(r"[\x01-\x08\x0e-\x1f\x7f-\x9f]+")


def _clean_grapheme_for_render(g: str) -> str:
    """Strip standalone zero-width/BiDi format chars and non-emoji/dangling ZWJ so Pillow never draws tofu."""
    if not g:
        return ""
    if g in _ZERO_WIDTH_FORMAT_CHARS:
        return ""
    if any(ch in _ZERO_WIDTH_FORMAT_CHARS for ch in g):
        g = "".join(ch for ch in g if ch not in _ZERO_WIDTH_NON_JOINERS).strip("\u200d")
        if "\u200d" in g and not _grapheme_prefers_color_emoji(g):
            g = g.replace("\u200d", "")
    return g


def _is_emoji_modifier_or_joiner(ch: str) -> bool:
    return (
        ch in ("\ufe0e", "\ufe0f", "\u200d", "\u20e3")
        or "\U0001f3fb" <= ch <= "\U0001f3ff"
        or "\U000e0020" <= ch <= "\U000e007f"
        or unicodedata.combining(ch) != 0
        or unicodedata.category(ch) in ("Mn", "Mc", "Me")
    )


def _grapheme_prefers_color_emoji(grapheme: str) -> bool:
    if not grapheme or "\ufe0e" in grapheme:
        return False
    if "\ufe0f" in grapheme or "\u20e3" in grapheme:
        return True
    for ch in grapheme:
        cp = ord(ch)
        if (
            0x1F300 <= cp <= 0x1FAFF
            or 0x1F1E6 <= cp <= 0x1F1FF
            or 0x1F000 <= cp <= 0x1F02F
            or 0x2600 <= cp <= 0x27BF
        ):
            return True
    return False


def _grapheme_is_fast_common(ch: str) -> bool:
    cp = ord(ch)
    return (
        cp < 128
        or 0x4E00 <= cp <= 0x9FFF
        or 0x3000 <= cp <= 0x303F
        or 0xFF00 <= cp <= 0xFFEF
        or 0x2010 <= cp <= 0x2027
    )


def _is_regional_indicator(ch: str) -> bool:
    return "\U0001f1e6" <= ch <= "\U0001f1ff"


def _iter_grapheme_ranges(text: str) -> list[tuple[int, int]]:
    """Split text into grapheme clusters without swallowing characters after VS15/VS16/skin-tone modifiers."""
    ranges: list[tuple[int, int]] = []
    n = len(text)
    i = 0
    while i < n:
        start = i
        ch = text[i]
        i += 1
        if ch == "\n" or ch in _ZERO_WIDTH_FORMAT_CHARS:
            ranges.append((start, i))
            continue
        if _is_regional_indicator(ch) and i < n and _is_regional_indicator(text[i]):
            i += 1
        while i < n:
            nxt = text[i]
            if (
                unicodedata.combining(nxt)
                or unicodedata.category(nxt) in ("Mn", "Mc", "Me")
                or nxt in ("\ufe0e", "\ufe0f", "\u20e3")
                or "\U0001f3fb" <= nxt <= "\U0001f3ff"
                or "\U000e0020" <= nxt <= "\U000e007f"
            ):
                i += 1
            elif nxt == "\u200d":
                if (
                    i + 1 < n
                    and text[i + 1] != "\n"
                    and text[i + 1] not in _ZERO_WIDTH_FORMAT_CHARS
                    and not text[i + 1].isspace()
                ):
                    i += 2
                else:
                    i += 1
            else:
                break
        ranges.append((start, i))
    return ranges


def _split_graphemes(text: str) -> list[str]:
    return [text[s:e] for s, e in _iter_grapheme_ranges(text)]


def _tokenize_plain_para(para: str) -> list[str]:
    """Group whitespace and ASCII word runs while keeping grapheme clusters intact."""
    graphemes = _split_graphemes(para)
    tokens: list[str] = []
    n = len(graphemes)
    i = 0
    while i < n:
        g = graphemes[i]
        if g.isspace():
            buf = [g]
            i += 1
            while i < n and graphemes[i].isspace():
                buf.append(graphemes[i])
                i += 1
            tokens.append("".join(buf))
        elif len(g) == 1 and g.isascii() and (g.isalnum() or g in "_'-.,!?;:"):
            buf = [g]
            i += 1
            while (
                i < n
                and len(graphemes[i]) == 1
                and graphemes[i].isascii()
                and (graphemes[i].isalnum() or graphemes[i] in "_'-.,!?;:")
            ):
                buf.append(graphemes[i])
                i += 1
            tokens.append("".join(buf))
        else:
            tokens.append(g)
            i += 1
    return tokens


def _font_candidates_with_weight(font_family: str = "sans", bold: bool = False) -> tuple[tuple[str, bool], ...]:
    """Return `(font_path, is_native_bold_file)` candidates ordered for the requested weight."""
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    sans_reg = (
        (str(win_fonts / "msyh.ttc"), False),
        (str(win_fonts / "simhei.ttf"), False),
        ("/System/Library/Fonts/PingFang.ttc", False),
        ("/System/Library/Fonts/Hiragino Sans GB.ttc", False),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", False),
        ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", False),
        (str(win_fonts / "msyhbd.ttc"), True),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", True),
        ("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc", True),
        ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", False),
    )
    sans_bold = (
        (str(win_fonts / "msyhbd.ttc"), True),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", True),
        ("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc", True),
        (str(win_fonts / "simhei.ttf"), False),
        (str(win_fonts / "msyh.ttc"), False),
        ("/System/Library/Fonts/PingFang.ttc", False),
        ("/System/Library/Fonts/Hiragino Sans GB.ttc", False),
        ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", False),
    )
    modern_reg = (
        (str(win_fonts / "Deng.ttf"), False),
        (str(win_fonts / "msyh.ttc"), False),
        ("/System/Library/Fonts/PingFang.ttc", False),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", False),
        ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", False),
        (str(win_fonts / "Dengb.ttf"), True),
    )
    modern_bold = (
        (str(win_fonts / "Dengb.ttf"), True),
        (str(win_fonts / "msyhbd.ttc"), True),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", True),
        ("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc", True),
        (str(win_fonts / "Deng.ttf"), False),
        ("/System/Library/Fonts/PingFang.ttc", False),
    )
    serif_reg = (
        (str(win_fonts / "simsun.ttc"), False),
        ("/System/Library/Fonts/Songti.ttc", False),
        ("/System/Library/Fonts/Supplemental/Songti.ttc", False),
        (str(win_fonts / "STSong.ttf"), False),
        ("/System/Library/Fonts/Supplemental/STSong.ttf", False),
        ("/Library/Fonts/STSong.ttf", False),
        ("/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc", False),
        ("/usr/share/fonts/truetype/noto/NotoSerifCJK-Regular.ttc", False),
        ("/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc", True),
        ("/usr/share/fonts/truetype/noto/NotoSerifCJK-Bold.ttc", True),
    )
    serif_bold = (
        ("/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc", True),
        ("/usr/share/fonts/truetype/noto/NotoSerifCJK-Bold.ttc", True),
        (str(win_fonts / "simsun.ttc"), False),
        ("/System/Library/Fonts/Songti.ttc", False),
        ("/System/Library/Fonts/Supplemental/Songti.ttc", False),
        (str(win_fonts / "STSong.ttf"), False),
        ("/System/Library/Fonts/Supplemental/STSong.ttf", False),
        ("/Library/Fonts/STSong.ttf", False),
    )
    kaiti_only = (
        (str(win_fonts / "simkai.ttf"), False),
        ("/System/Library/Fonts/Kaiti.ttc", False),
        ("/System/Library/Fonts/Supplemental/Kaiti.ttc", False),
        (str(win_fonts / "STKaiti.ttf"), False),
        ("/System/Library/Fonts/Supplemental/STKaiti.ttf", False),
        ("/Library/Fonts/STKaiti.ttf", False),
        ("/usr/share/fonts/truetype/arphic/ukai.ttc", False),
    )

    sans = sans_bold if bold else sans_reg
    serif = serif_bold if bold else serif_reg
    modern = modern_bold if bold else modern_reg
    if font_family == "serif":
        return serif + sans
    if font_family == "kaiti":
        return kaiti_only + serif + sans
    if font_family == "modern":
        return modern + sans
    return sans


def _font_supports_cjk(font: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> bool:
    if not isinstance(font, ImageFont.FreeTypeFont):
        return False
    try:
        notdef = font.getmask("\uffff")
        sample = font.getmask("奶")
        if sample.size[0] <= 0 or sample.size[1] <= 0:
            return False
        if sample.size == notdef.size and bytes(sample) == bytes(notdef):
            return False
        return True
    except Exception:
        return False


def _font_cache_id(
    font: ImageFont.ImageFont,
    cache: dict[Any, Any] | None = None,
) -> Any:
    """Build a collision-free cache identity for a Pillow font (safe against GC `id()` reuse)."""
    path = getattr(font, "path", None)
    size = getattr(font, "size", None)
    index = getattr(font, "index", 0)
    encoding = getattr(font, "encoding", "")
    layout = getattr(font, "layout_engine", None)
    if isinstance(path, (str, bytes, os.PathLike)):
        norm_path = os.fspath(path) if isinstance(path, os.PathLike) else path
        return ("ft", norm_path, size, index, encoding, layout)
    # In-memory / BytesIO fonts (e.g. ImageFont.load_default(size=...)): pin in cache so id() cannot be reused
    if cache is not None:
        refs = cache.get("__font_refs__")
        if refs is None:
            refs = {}
            cache["__font_refs__"] = refs
        refs[id(font)] = font
    return ("obj", id(font), size, index, encoding, layout)


def _font_has_glyph(
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    ch: str,
    cache: dict[Any, Any] | None = None,
) -> bool:
    if not isinstance(font, ImageFont.FreeTypeFont):
        return False
    font_id = _font_cache_id(font, cache)
    glyph_key = ("__has_glyph__", font_id, ch)
    if cache is not None and glyph_key in cache:
        return bool(cache[glyph_key])
    use_global = (Path.is_file is _ORIG_PATH_IS_FILE) and isinstance(font_id, tuple) and font_id[0] == "ft"
    global_glyph_key = (font_id, ch)
    if use_global:
        with _FONT_CACHE_LOCK:
            g_hit = _lru_get(_GLYPH_PROBE_CACHE, global_glyph_key)
        if g_hit is not _UNSET:
            ok_val = bool(g_hit)
            if cache is not None:
                cache[glyph_key] = ok_val
            return ok_val
    try:
        notdef_key = ("__notdef__", font_id)
        if cache is not None and notdef_key in cache:
            notdef_size, notdef_bytes = cache[notdef_key]
        else:
            g_notdef = _UNSET
            if use_global:
                with _FONT_CACHE_LOCK:
                    g_notdef = _lru_get(_NOTDEF_CACHE, font_id)
            if g_notdef is not _UNSET:
                notdef_size, notdef_bytes = g_notdef
            else:
                notdef = font.getmask("\uffff")
                notdef_size, notdef_bytes = notdef.size, bytes(notdef)
                if use_global:
                    with _FONT_CACHE_LOCK:
                        _lru_put(_NOTDEF_CACHE, font_id, (notdef_size, notdef_bytes), _NOTDEF_CACHE_MAX)
            if cache is not None:
                cache[notdef_key] = (notdef_size, notdef_bytes)
        if len(ch) == 1:
            sample = font.getmask(ch)
            ok = not (
                sample.size[0] <= 0
                or sample.size[1] <= 0
                or (sample.size == notdef_size and bytes(sample) == notdef_bytes)
            )
        else:
            bases = [c for c in ch if not _is_emoji_modifier_or_joiner(c)]
            if not bases:
                ok = True
            else:
                ok = True
                for base in bases:
                    sample = font.getmask(base)
                    if (
                        sample.size[0] <= 0
                        or sample.size[1] <= 0
                        or (sample.size == notdef_size and bytes(sample) == notdef_bytes)
                    ):
                        ok = False
                        break
        if use_global:
            with _FONT_CACHE_LOCK:
                _lru_put(_GLYPH_PROBE_CACHE, global_glyph_key, ok, _GLYPH_PROBE_CACHE_MAX)
        if cache is not None:
            cache[glyph_key] = ok
        return ok
    except Exception:
        return False


def _resolve_fallback_font_paths(kind: str) -> tuple[str, ...]:
    use_cache = Path.is_file is _ORIG_PATH_IS_FILE
    if use_cache:
        with _FONT_CACHE_LOCK:
            cached = _FALLBACK_PATHS_CACHE.get(kind)
            if cached is not None:
                return cached
    candidates = _emoji_font_candidates() if kind == "emoji" else _ext_glyph_font_candidates()
    found = tuple(p for p in candidates if Path(p).is_file())
    if use_cache:
        with _FONT_CACHE_LOCK:
            _FALLBACK_PATHS_CACHE[kind] = found
    return found


def _load_fallback_fonts(
    size: int,
    kind: str,
    cache: dict[Any, Any] | None = None,
) -> list[tuple[str, ImageFont.FreeTypeFont]]:
    sz = max(8, int(size))
    cache_key = ("__fallback__", kind, sz)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    use_global = Path.is_file is _ORIG_PATH_IS_FILE
    global_key = (kind, sz)
    if use_global:
        with _FONT_CACHE_LOCK:
            cached = _lru_get(_FALLBACK_FONT_CACHE, global_key)
        if cached is not _UNSET:
            loaded = list(cached)
            if cache is not None:
                cache[cache_key] = loaded
            return loaded
    loaded = []
    for path in _resolve_fallback_font_paths(kind):
        try:
            loaded.append((path, ImageFont.truetype(path, size=sz)))
        except OSError:
            continue
    if use_global:
        with _FONT_CACHE_LOCK:
            _lru_put(_FALLBACK_FONT_CACHE, global_key, tuple(loaded), _FALLBACK_FONT_CACHE_MAX)
    if cache is not None:
        cache[cache_key] = loaded
    return loaded


def _resolve_glyph_font(
    grapheme: str,
    primary_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    primary_is_ft: bool,
    primary_supports_cjk: bool,
    primary_needs_synth: bool,
    size: int,
    font_family: str,
    bold: bool,
    font_cache: dict[Any, Any] | None = None,
) -> tuple[str, str, ImageFont.FreeTypeFont | ImageFont.ImageFont, bool, bool, bool, bool]:
    """Return `(key, render_text, font, is_ft, supports_cjk, needs_synth, is_color_emoji)`."""
    primary_key = f"primary:{font_family}:{int(bool(bold))}"
    if not grapheme or grapheme.isspace() or (len(grapheme) == 1 and ord(grapheme[0]) < 128):
        return primary_key, grapheme, primary_font, primary_is_ft, primary_supports_cjk, primary_needs_synth, False

    font_id = _font_cache_id(primary_font, font_cache) if font_cache is not None else None
    cache_key = (
        "__glyph_font__",
        grapheme,
        font_id,
        size,
        font_family,
        bool(bold),
        bool(primary_is_ft),
        bool(primary_supports_cjk),
        bool(primary_needs_synth),
    )
    if font_cache is not None and cache_key in font_cache:
        return font_cache[cache_key]

    def _finish(
        result: tuple[str, str, ImageFont.FreeTypeFont | ImageFont.ImageFont, bool, bool, bool, bool],
    ) -> tuple[str, str, ImageFont.FreeTypeFont | ImageFont.ImageFont, bool, bool, bool, bool]:
        if font_cache is not None:
            font_cache[cache_key] = result
        return result

    prefer_emoji = _grapheme_prefers_color_emoji(grapheme)
    primary_has = _font_has_glyph(primary_font, grapheme, cache=font_cache)
    if primary_has and not (prefer_emoji and ("\ufe0f" in grapheme or ord(grapheme[0]) >= 0x1F000)):
        return _finish((primary_key, grapheme, primary_font, primary_is_ft, primary_supports_cjk, primary_needs_synth, False))

    if prefer_emoji:
        for em_path, em_font in _load_fallback_fonts(size, "emoji", font_cache):
            if _font_has_glyph(em_font, grapheme, cache=font_cache):
                render_g = grapheme.replace("\ufe0f", "")
                return _finish((f"emoji:{em_path}", (render_g or grapheme), em_font, True, True, False, True))

    if primary_has:
        return _finish((primary_key, grapheme, primary_font, primary_is_ft, primary_supports_cjk, primary_needs_synth, False))

    for ext_path, ext_font in _load_fallback_fonts(size, "ext", font_cache):
        if _font_has_glyph(ext_font, grapheme, cache=font_cache):
            return _finish((f"ext:{ext_path}", grapheme, ext_font, True, True, bool(bold), False))

    for em_path, em_font in _load_fallback_fonts(size, "emoji", font_cache):
        if _font_has_glyph(em_font, grapheme, cache=font_cache):
            render_g = grapheme.replace("\ufe0f", "")
            return _finish((f"emoji:{em_path}", (render_g or grapheme), em_font, True, True, False, True))

    return _finish((primary_key, grapheme, primary_font, primary_is_ft, primary_supports_cjk, primary_needs_synth, False))


def _text_needs_glyph_fallback(
    text: str,
    font_family: str,
    base_size: int,
    font_cache: dict[Any, Any] | None = None,
) -> bool:
    if not text or all(_grapheme_is_fast_common(ch) for ch in text):
        return False
    font, is_ft, supports_cjk, needs_synth = _load_font_styled(
        base_size, font_family=font_family, bold=False, cache=font_cache
    )
    primary_key = f"primary:{font_family}:0"
    for g in _split_graphemes(text):
        if not g or g.isspace() or (len(g) == 1 and ord(g[0]) < 128):
            continue
        r_key, *_ = _resolve_glyph_font(g, font, is_ft, supports_cjk, needs_synth, base_size, font_family, False, font_cache)
        if r_key != primary_key:
            return True
    return False


def _resolve_font_candidate(fam: str, is_bold: bool) -> tuple[str, bool] | None:
    """Resolve and cache the best existing font file path (bypassing cache if Path.is_file is mocked)."""
    use_cache = Path.is_file is _ORIG_PATH_IS_FILE
    key = (fam, is_bold)
    if use_cache:
        with _FONT_CACHE_LOCK:
            if key in _FONT_PATH_CACHE:
                return _FONT_PATH_CACHE[key]
    found: tuple[str, bool] | None = None
    for path, is_native_bold in _font_candidates_with_weight(fam, bold=is_bold):
        if Path(path).is_file():
            found = (path, is_native_bold)
            break
    if use_cache:
        with _FONT_CACHE_LOCK:
            if len(_FONT_PATH_CACHE) < 32:
                _FONT_PATH_CACHE[key] = found
    return found


def _clear_font_cache() -> None:
    with _FONT_CACHE_LOCK:
        _FONT_PATH_CACHE.clear()
        _FALLBACK_PATHS_CACHE.clear()
        _FONT_OBJ_CACHE.clear()
        _FALLBACK_FONT_CACHE.clear()
        _NOTDEF_CACHE.clear()
        _GLYPH_PROBE_CACHE.clear()


def _load_font_styled(
    size: int,
    font_family: str = "sans",
    bold: bool = False,
    cache: dict[Any, Any] | None = None,
) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, bool, bool, bool]:
    """Return `(font, supports_stroke, supports_cjk, needs_synth_bold)`."""
    fam = font_family if font_family in VALID_CAPTION_FONTS else "sans"
    sz = max(8, int(size))
    is_bold = bool(bold)
    cache_key = (fam, sz, is_bold)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    use_global = Path.is_file is _ORIG_PATH_IS_FILE
    if use_global:
        with _FONT_CACHE_LOCK:
            g_hit = _lru_get(_FONT_OBJ_CACHE, cache_key)
        if g_hit is not _UNSET:
            if cache is not None:
                cache[cache_key] = g_hit
            return g_hit

    result: tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, bool, bool, bool] | None = None
    resolved = _resolve_font_candidate(fam, is_bold)
    if resolved is not None:
        path, is_native_bold = resolved
        try:
            f = ImageFont.truetype(path, size=sz)
            result = (f, True, _font_supports_cjk(f), is_bold and not is_native_bold)
        except OSError:
            result = None
    if result is None:
        for path, is_native_bold in _font_candidates_with_weight(fam, bold=is_bold):
            if resolved is not None and path == resolved[0]:
                continue
            if Path(path).is_file():
                try:
                    f = ImageFont.truetype(path, size=sz)
                    result = (f, True, _font_supports_cjk(f), is_bold and not is_native_bold)
                    break
                except OSError:
                    continue
    if result is None:
        try:
            f = ImageFont.load_default(size=sz)
            is_ft = isinstance(f, ImageFont.FreeTypeFont)
            result = (f, is_ft, _font_supports_cjk(f), is_bold and is_ft)
        except TypeError:
            result = (ImageFont.load_default(), False, False, False)

    if use_global:
        with _FONT_CACHE_LOCK:
            _lru_put(_FONT_OBJ_CACHE, cache_key, result, _FONT_OBJ_CACHE_MAX)
    if cache is not None:
        cache[cache_key] = result
    return result


def _load_font(
    size: int,
    font_family: str = "sans",
    cache: dict[Any, Any] | None = None,
) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, bool, bool]:
    """Return `(font, supports_stroke, supports_cjk)`."""
    return _load_font_styled(size, font_family=font_family, bold=False, cache=cache)[:3]


def _measure_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    stroke_width: int = 0,
) -> tuple[int, int, int, int]:
    if stroke_width > 0 and isinstance(font, ImageFont.FreeTypeFont):
        return draw.textbbox((0, 0), text, font=font, stroke_width=stroke_width)
    return draw.textbbox((0, 0), text, font=font)


def _safe_text_for_font(
    text: str,
    supports_cjk: bool,
    font: ImageFont.ImageFont | None = None,
    fallback: str = "Meme",
) -> str:
    if supports_cjk:
        if any(ch in _ZERO_WIDTH_FORMAT_CHARS for ch in text):
            cleaned = "".join(_clean_grapheme_for_render(g) for g in _split_graphemes(text))
            return cleaned or fallback
        return text
    # Fonts without CJK glyph coverage check glyph availability per grapheme cluster before replacing with "?"
    if font is not None and isinstance(font, ImageFont.FreeTypeFont):
        glyph_ok: dict[str, bool] = {}
        out: list[str] = []
        for raw_g in _split_graphemes(text):
            g = _clean_grapheme_for_render(raw_g)
            if not g:
                continue
            if (len(g) == 1 and ord(g) < 128) or g.isspace():
                out.append(g)
                continue
            if g not in glyph_ok:
                glyph_ok[g] = _font_has_glyph(font, g)
            out.append(g if glyph_ok[g] else "?")
        cleaned = "".join(out)
    else:
        out_fb: list[str] = []
        for raw_g in _split_graphemes(text):
            g = _clean_grapheme_for_render(raw_g)
            if not g:
                continue
            out_fb.append(g if (len(g) == 1 and ord(g) < 256) else "?")
        cleaned = "".join(out_fb)
    return cleaned or fallback


def _parse_clamped_float(val: Any, default: float, lo: float, hi: float, field_name: str) -> float:
    if val is None or (isinstance(val, str) and not val.strip()):
        return float(default)
    if isinstance(val, bool):
        raise ValueError(f"{field_name} 必须是有效数字")
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是有效数字") from exc
    if not math.isfinite(num):
        raise ValueError(f"{field_name} 不能为 NaN 或无穷大")
    return max(lo, min(hi, num))


def _parse_hex_color(val: Any) -> str:
    if val is None:
        return ""
    if not isinstance(val, str):
        raise ValueError("颜色格式必须为 #RRGGBB")
    s = val.strip()
    if not s:
        return ""
    if not _HEX_COLOR_RE.fullmatch(s):
        raise ValueError("颜色格式必须为 #RRGGBB")
    return s.upper()


def _has_illegal_caption_char(s: str) -> bool:
    return "\x00" in s or any(0xD800 <= ord(ch) <= 0xDFFF for ch in s)


def _clean_text_value(raw: Any, max_len: int, max_lines: int | None = None) -> str:
    if raw is not None and not isinstance(raw, str):
        raise ValueError("配字内容必须是文本")
    s = "" if raw is None else raw
    if _has_illegal_caption_char(s):
        raise ValueError("配字内容包含非法字符")
    s = _LINE_BREAK_RE.sub("\n", s)
    s = _NON_NEWLINE_CTRL_RE.sub("", s.replace("\t", " ")).strip()
    if max_lines is not None and s:
        s = "\n".join(s.split("\n")[:max_lines]).strip()
    if max_len <= 0:
        return ""
    if len(s) > max_len:
        cut = 0
        for _, end in _iter_grapheme_ranges(s):
            if end > max_len:
                break
            cut = end
        s = s[:cut]
    return s.strip()


def _default_font_for_style(style: str) -> str:
    if style == "blackbar":
        return "serif"
    if style == "polaroid":
        return "kaiti"
    return "sans"


def _default_align_for_style(style: str) -> str:
    return "left" if style == "redbar" else "center"


def _default_opacity_for_style(style: str) -> float:
    return _STYLE_DEFAULT_BG_OPACITY.get(style, 0.95)


def _default_stroke_scale_for_style(style: str) -> float:
    return _STYLE_DEFAULT_STROKE_SCALE.get(style, 0.0)


def _parse_optional_str(val: Any, field_name: str) -> str:
    if val is None:
        return ""
    if not isinstance(val, str):
        raise ValueError(f"{field_name} 必须是文本")
    return val.strip()


def _parse_frame_mode(val: Any) -> str:
    mode = _parse_optional_str(val, "frameMode")
    if not mode:
        return "append"
    if mode not in VALID_FRAME_MODES:
        raise ValueError(f"不支持的画幅模式：{mode}")
    return mode


def _parse_text_dir(val: Any) -> str:
    tdir = _parse_optional_str(val, "textDir")
    if not tdir:
        return "horizontal"
    if tdir not in VALID_TEXT_DIRS:
        raise ValueError(f"不支持的文字方向：{tdir}")
    return tdir


def _parse_bool(val: Any, default: bool = False, field_name: str = "fontBold") -> bool:
    if val is None:
        return bool(default)
    if isinstance(val, bool):
        return val
    raise ValueError(f"{field_name} 必须是布尔值")


def _normalize_text_spans(raw_spans: Any, text_len: int) -> list[dict[str, Any]]:
    """Validate, flatten overlaps independently for scale/color/font/bold, and merge adjacent spans."""
    if raw_spans is None:
        return []
    if not isinstance(raw_spans, list):
        raise ValueError("textSpans 必须是数组")
    if len(raw_spans) > _MAX_MERGED_SPANS:
        raise ValueError(f"局部字号片段最多支持 {_MAX_TEXT_SPANS} 段")

    parsed: list[tuple[int, int, float | None, str | None, str | None, Any]] = []
    for item in raw_spans:
        if not isinstance(item, dict):
            raise ValueError("textSpans 每一项必须是对象")
        start = item.get("start")
        end = item.get("end")
        if isinstance(start, bool) or not isinstance(start, int):
            raise ValueError("textSpans 的 start 必须是整数")
        if isinstance(end, bool) or not isinstance(end, int):
            raise ValueError("textSpans 的 end 必须是整数")
        has_scale = "scale" in item and item["scale"] is not None
        scale = _parse_clamped_float(item.get("scale"), 1.0, 0.4, 2.5, "textSpans.scale") if has_scale else None
        has_color = "color" in item and item["color"] is not None
        color = _parse_hex_color(item.get("color")) if has_color else None

        font_val: str | None = None
        if "font" in item and item["font"] is not None:
            raw_f = item["font"]
            if not isinstance(raw_f, str):
                raise ValueError("不支持的配字字体")
            f_clean = raw_f.strip()
            if f_clean == "":
                font_val = ""
            elif f_clean in VALID_CAPTION_FONTS:
                font_val = f_clean
            else:
                raise ValueError(f"不支持的配字字体：{f_clean}")

        bold_val: Any = _UNSET
        if "bold" in item:
            raw_b = item["bold"]
            if raw_b is None or raw_b == "":
                bold_val = None
            elif isinstance(raw_b, bool):
                bold_val = raw_b
            else:
                raise ValueError("textSpans.bold 必须是布尔值")

        parsed.append((start, end, scale, color, font_val, bold_val))

    if len(parsed) > _MAX_TEXT_SPANS:
        # Allow persisted flattened outputs (strictly sorted, non-overlapping, up to _MAX_MERGED_SPANS)
        prev_end = 0
        for start, end, *_ in parsed:
            if start < prev_end or end <= start:
                raise ValueError(f"局部字号片段最多支持 {_MAX_TEXT_SPANS} 段")
            prev_end = end

    if text_len <= 0:
        return []

    char_scales = [1.0] * text_len
    char_colors = [""] * text_len
    char_fonts = [""] * text_len
    char_bolds: list[bool | None] = [None] * text_len
    for start, end, scale, color, font_val, bold_val in parsed:
        s = max(0, min(text_len, start))
        e = max(0, min(text_len, end))
        if s >= e:
            continue
        for i in range(s, e):
            if scale is not None:
                char_scales[i] = scale
            if color is not None:
                char_colors[i] = color
            if font_val is not None:
                char_fonts[i] = font_val
            if bold_val is not _UNSET:
                char_bolds[i] = bold_val

    merged: list[dict[str, Any]] = []
    i = 0
    while i < text_len:
        is_def_sc = abs(char_scales[i] - 1.0) < 0.01
        eff_sc = 1.0 if is_def_sc else round(char_scales[i], 3)
        col = char_colors[i]
        fnt = char_fonts[i]
        bld = char_bolds[i]
        if is_def_sc and col == "" and fnt == "" and bld is None:
            i += 1
            continue
        s = i
        j = i + 1
        while j < text_len:
            j_def_sc = abs(char_scales[j] - 1.0) < 0.01
            j_sc = 1.0 if j_def_sc else round(char_scales[j], 3)
            j_col = char_colors[j]
            j_fnt = char_fonts[j]
            j_bld = char_bolds[j]
            if (
                (j_def_sc and j_col == "" and j_fnt == "" and j_bld is None)
                or j_col != col
                or j_fnt != fnt
                or j_bld is not bld
                or abs(j_sc - eff_sc) >= 0.005
            ):
                break
            j += 1
        entry: dict[str, Any] = {"start": s, "end": j, "scale": eff_sc}
        if col:
            entry["color"] = col
        if fnt:
            entry["font"] = fnt
        if bld is not None:
            entry["bold"] = bld
        merged.append(entry)
        i = j
    return merged


def _expand_char_styles(
    text_len: int,
    spans: list[dict[str, Any]] | None,
    base_font: str = "sans",
    base_bold: bool = False,
) -> list[tuple[float, str, str, bool]]:
    def_font = base_font if base_font in VALID_CAPTION_FONTS else "sans"
    def_bold = bool(base_bold)
    styles: list[tuple[float, str, str, bool]] = [(1.0, "", def_font, def_bold)] * max(0, text_len)
    if not spans or text_len <= 0:
        return styles
    for sp in spans:
        s = max(0, min(text_len, int(sp["start"])))
        e = max(0, min(text_len, int(sp["end"])))
        sc = float(sp.get("scale", 1.0)) if sp.get("scale") is not None else 1.0
        col = str(sp.get("color") or "")
        sp_fnt = str(sp.get("font") or "")
        eff_fnt = sp_fnt if sp_fnt in VALID_CAPTION_FONTS else def_font
        sp_bld = sp.get("bold")
        eff_bld = sp_bld if isinstance(sp_bld, bool) else def_bold
        for i in range(s, e):
            styles[i] = (sc, col, eff_fnt, eff_bld)
    return styles


def _normalize_extra_layer(raw: Any, idx: int) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        raise ValueError("附加文字贴纸必须是对象")

    l_style = _parse_optional_str(raw.get("style"), "extraLayers.style")
    if l_style not in OVERLAY_CAPTION_STYLES:
        raise ValueError(f"不支持的附加文字贴纸样式：{l_style}")

    l_text = _clean_text_value(raw.get("text"), _MAX_EXTRA_TEXT_LEN, max_lines=_MAX_LINES)
    l_text_spans = _normalize_text_spans(raw.get("textSpans"), len(l_text))

    if raw.get("id") is not None and not isinstance(raw.get("id"), str):
        raise ValueError("附加文字贴纸 id 必须是文本")
    raw_id = "" if raw.get("id") is None else raw.get("id")
    if _has_illegal_caption_char(raw_id):
        raise ValueError("配字内容包含非法字符")
    l_id = raw_id.strip()[:40] or f"layer_{idx + 1}"

    font_family = _parse_optional_str(raw.get("fontFamily"), "fontFamily") or _default_font_for_style(l_style)
    if font_family not in VALID_CAPTION_FONTS:
        raise ValueError(f"不支持的配字字体：{font_family}")

    font_bold = _parse_bool(raw.get("fontBold"), default=False, field_name="fontBold")
    font_scale = round(_parse_clamped_float(raw.get("fontScale"), 1.0, 0.5, 2.0, "fontScale"), 3)
    stroke_scale = round(
        _parse_clamped_float(raw.get("strokeScale"), _default_stroke_scale_for_style(l_style), 0.0, 2.5, "strokeScale"),
        3,
    )
    text_dir = _parse_text_dir(raw.get("textDir"))

    align = _parse_optional_str(raw.get("align"), "align") or _default_align_for_style(l_style)
    if align not in VALID_CAPTION_ALIGNS:
        raise ValueError(f"不支持的对齐方式：{align}")

    def_px, def_py = STYLE_DEFAULT_POS.get(l_style, (0.5, 0.5))
    pos_x = round(_parse_clamped_float(raw.get("posX"), def_px, 0.0, 1.0, "posX"), 4)
    pos_y = round(_parse_clamped_float(raw.get("posY"), def_py, 0.0, 1.0, "posY"), 4)

    text_color = _parse_hex_color(raw.get("textColor"))
    accent_color = _parse_hex_color(raw.get("accentColor"))
    bg_opacity = round(
        _parse_clamped_float(raw.get("bgOpacity"), _default_opacity_for_style(l_style), 0.0, 1.0, "bgOpacity"),
        3,
    )

    tail_dir = _parse_optional_str(raw.get("tailDir"), "tailDir") or "down-left"
    if tail_dir not in VALID_BUBBLE_TAILS:
        raise ValueError(f"不支持的气泡尖角方向：{tail_dir}")

    if not l_text:
        return None

    return {
        "id": l_id,
        "style": l_style,
        "text": l_text,
        "textSpans": l_text_spans,
        "fontFamily": font_family,
        "fontBold": font_bold,
        "fontScale": font_scale,
        "strokeScale": stroke_scale,
        "textDir": text_dir,
        "align": align,
        "posX": pos_x,
        "posY": pos_y,
        "textColor": text_color,
        "accentColor": accent_color,
        "bgOpacity": bg_opacity,
        "tailDir": tail_dir,
    }


def normalize_caption_config(
    style: str = "none",
    text: str = "",
    raw_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and normalize caption settings and optional extra sticker layers."""
    if raw_config is not None and not isinstance(raw_config, dict):
        raise ValueError("captionConfig 必须是对象")
    cfg = raw_config if isinstance(raw_config, dict) else {}

    raw_cfg_style = _parse_optional_str(cfg.get("style"), "style")
    arg_style = _parse_optional_str(style, "style")
    eff_style = raw_cfg_style or arg_style or "none"
    if eff_style not in VALID_CAPTION_STYLES:
        raise ValueError(f"不支持的后期配字样式：{eff_style}")

    if text is not None and not isinstance(text, str):
        raise ValueError("配字内容必须是文本")
    arg_text_raw = "" if text is None else text
    if _has_illegal_caption_char(arg_text_raw):
        raise ValueError("配字内容包含非法字符")
    if arg_text_raw.strip() or "text" not in cfg:
        eff_text = _clean_text_value(arg_text_raw, _MAX_TEXT_LEN, max_lines=_MAX_LINES)
    else:
        eff_text = _clean_text_value(cfg.get("text"), _MAX_TEXT_LEN, max_lines=_MAX_LINES)

    sub_text = _clean_text_value(cfg.get("subText"), _MAX_SUBTEXT_LEN, max_lines=_MAX_LINES)
    text_spans = _normalize_text_spans(cfg.get("textSpans"), len(eff_text))
    sub_text_spans = _normalize_text_spans(cfg.get("subTextSpans"), len(sub_text))

    font_family = _parse_optional_str(cfg.get("fontFamily"), "fontFamily") or _default_font_for_style(eff_style)
    if font_family not in VALID_CAPTION_FONTS:
        raise ValueError(f"不支持的配字字体：{font_family}")

    font_bold = _parse_bool(cfg.get("fontBold"), default=False, field_name="fontBold")
    font_scale = round(_parse_clamped_float(cfg.get("fontScale"), 1.0, 0.5, 2.0, "fontScale"), 3)
    stroke_scale = round(
        _parse_clamped_float(
            cfg.get("strokeScale"),
            _default_stroke_scale_for_style(eff_style),
            0.0,
            2.5,
            "strokeScale",
        ),
        3,
    )
    frame_mode = _parse_frame_mode(cfg.get("frameMode"))
    text_dir = _parse_text_dir(cfg.get("textDir"))

    align = _parse_optional_str(cfg.get("align"), "align") or _default_align_for_style(eff_style)
    if align not in VALID_CAPTION_ALIGNS:
        raise ValueError(f"不支持的对齐方式：{align}")

    def_px, def_py = STYLE_DEFAULT_POS.get(eff_style, (0.5, 0.5))
    pos_x = round(_parse_clamped_float(cfg.get("posX"), def_px, 0.0, 1.0, "posX"), 4)
    pos_y = round(_parse_clamped_float(cfg.get("posY"), def_py, 0.0, 1.0, "posY"), 4)

    text_color = _parse_hex_color(cfg.get("textColor"))
    accent_color = _parse_hex_color(cfg.get("accentColor"))
    bg_opacity = round(
        _parse_clamped_float(cfg.get("bgOpacity"), _default_opacity_for_style(eff_style), 0.0, 1.0, "bgOpacity"),
        3,
    )

    tail_dir = _parse_optional_str(cfg.get("tailDir"), "tailDir") or "down-left"
    if tail_dir not in VALID_BUBBLE_TAILS:
        raise ValueError(f"不支持的气泡尖角方向：{tail_dir}")

    raw_extra = cfg.get("extraLayers")
    if raw_extra is None:
        extra_layers: list[dict[str, Any]] = []
    else:
        if not isinstance(raw_extra, list):
            raise ValueError("extraLayers 必须是数组")
        if len(raw_extra) > _MAX_EXTRA_LAYERS:
            raise ValueError(f"附加文字贴纸最多支持 {_MAX_EXTRA_LAYERS} 个")
        extra_layers = []
        used_extra_ids: set[str] = set()
        for idx, item in enumerate(raw_extra):
            norm_item = _normalize_extra_layer(item, idx)
            if norm_item is not None:
                base_id = norm_item["id"]
                cand_id = base_id
                if cand_id in used_extra_ids:
                    suffix = 2
                    while True:
                        tag = f"_{suffix}"
                        cand_id = f"{base_id[: max(1, 40 - len(tag))]}{tag}"
                        if cand_id not in used_extra_ids:
                            break
                        suffix += 1
                    norm_item["id"] = cand_id
                used_extra_ids.add(cand_id)
                extra_layers.append(norm_item)

    return {
        "style": eff_style,
        "text": eff_text,
        "subText": sub_text,
        "textSpans": text_spans,
        "subTextSpans": sub_text_spans,
        "fontFamily": font_family,
        "fontBold": font_bold,
        "fontScale": font_scale,
        "strokeScale": stroke_scale,
        "frameMode": frame_mode,
        "textDir": text_dir,
        "align": align,
        "posX": pos_x,
        "posY": pos_y,
        "textColor": text_color,
        "accentColor": accent_color,
        "bgOpacity": bg_opacity,
        "tailDir": tail_dir,
        "extraLayers": extra_layers,
    }


def is_caption_active(norm_cfg: dict[str, Any]) -> bool:
    """Return True if either the primary caption layer or any extra sticker layer renders content."""
    if not isinstance(norm_cfg, dict):
        return False
    style = str(norm_cfg.get("style") or "none")
    text = str(norm_cfg.get("text") or "").strip()
    sub_text = str(norm_cfg.get("subText") or "").strip()
    primary_active = style != "none" and (bool(text) or (style == "meme_duet" and bool(sub_text)))
    extra_active = bool(norm_cfg.get("extraLayers"))
    return primary_active or extra_active


def _hex_to_rgba(hex_color: str, fallback: tuple[int, int, int], alpha: int = 255) -> tuple[int, int, int, int]:
    a = max(0, min(255, int(alpha)))
    if hex_color and _HEX_COLOR_RE.fullmatch(hex_color):
        return (int(hex_color[1:3], 16), int(hex_color[3:5], 16), int(hex_color[5:7], 16), a)
    return (fallback[0], fallback[1], fallback[2], a)


def _opacity_alpha(opacity: float) -> int:
    return max(0, min(255, int(round(max(0.0, min(1.0, opacity)) * 255))))


def _contrast_stroke_for_text(text_rgba: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    lum = 0.299 * text_rgba[0] + 0.587 * text_rgba[1] + 0.114 * text_rgba[2]
    return (17, 19, 24, 255) if lum >= 140 else (255, 255, 255, 255)


def _calc_stroke_width(size: int, base_ratio: float, stroke_scale: float, supports_stroke: bool) -> int:
    if not supports_stroke or base_ratio <= 0 or stroke_scale <= 0.001:
        return 0
    raw = size * base_ratio * stroke_scale
    max_sw = max(2, int(round(size * 0.24)))
    return max(1, min(max_sw, int(round(raw))))


def _anchor_pos(
    canvas_w: int,
    canvas_h: int,
    box_w: int,
    box_h: int,
    margin_x: int,
    margin_y: int,
    pos_x: float,
    pos_y: float,
) -> tuple[int, int]:
    left = margin_x + pos_x * max(0, canvas_w - 2 * margin_x - box_w)
    top = margin_y + pos_y * max(0, canvas_h - 2 * margin_y - box_h)
    return int(round(left)), int(round(top))


def _aligned_x(inner_left: int, inner_w: int, line_w: int, align: str) -> int:
    slack = max(0, inner_w - line_w)
    if align == "left":
        return inner_left
    if align == "right":
        return inner_left + slack
    return inner_left + slack // 2


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    stroke_width: int = 0,
) -> list[str]:
    lines: list[str] = []
    max_w = max(20, int(max_width))
    for raw_para in text.split("\n"):
        para = raw_para.strip()
        if not para:
            continue
        tokens = _tokenize_plain_para(para)
        buf = ""
        for tok in tokens:
            if not buf and tok.isspace():
                continue
            cand = buf + tok
            bb = _measure_text(draw, cand.strip(), font, stroke_width=stroke_width)
            if (bb[2] - bb[0]) <= max_w:
                buf = cand
                continue
            if buf.strip():
                lines.append(buf.strip())
                buf = ""
                if tok.isspace():
                    continue
                bb_tok = _measure_text(draw, tok, font, stroke_width=stroke_width)
                if (bb_tok[2] - bb_tok[0]) <= max_w:
                    buf = tok
                    continue
            # Single token wider than max_w -> split by grapheme cluster safely
            sub = ""
            for ch in _split_graphemes(tok):
                t2 = sub + ch
                bb2 = _measure_text(draw, t2, font, stroke_width=stroke_width)
                if (bb2[2] - bb2[0]) <= max_w or not sub:
                    sub = t2
                else:
                    if sub.strip():
                        lines.append(sub.strip())
                    sub = ch
            buf = sub
        if buf.strip():
            lines.append(buf.strip())
    return lines or [text.strip()]


def _measure_lines(
    draw: ImageDraw.ImageDraw,
    lines: list[str],
    font: ImageFont.ImageFont,
    font_size: int,
    stroke_width: int,
    line_gap: int,
) -> tuple[list[tuple[int, int, int, int]], list[int], int, int]:
    bboxes = [_measure_text(draw, ln, font, stroke_width=stroke_width) for ln in lines]
    heights = [max(font_size, bb[3] - bb[1]) for bb in bboxes]
    max_w = max((bb[2] - bb[0] for bb in bboxes), default=0)
    total_h = sum(heights) + line_gap * max(0, len(lines) - 1)
    return bboxes, heights, max_w, total_h


def _truncate_line_to_width(
    draw: ImageDraw.ImageDraw,
    line: str,
    font: ImageFont.ImageFont,
    max_width: int,
    stroke_width: int = 0,
) -> str:
    graphemes = _split_graphemes(line)
    if len(graphemes) <= 1:
        return line
    prefix = graphemes[:-1]
    cand = f"{''.join(prefix)}…"
    while prefix:
        bb = _measure_text(draw, cand, font, stroke_width=stroke_width)
        if (bb[2] - bb[0]) <= max_width:
            return cand
        prefix.pop()
        cand = f"{''.join(prefix)}…" if prefix else "…"
    return cand


def _fit_font_and_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    base_size: int,
    min_size: int,
    max_width: int,
    max_block_height: int,
    stroke_ratio: float = 0.0,
    stroke_scale: float = 1.0,
    line_gap_ratio: float = 0.24,
    font_family: str = "sans",
    font_cache: dict[Any, Any] | None = None,
) -> tuple[ImageFont.ImageFont, bool, int, int, int, list[str]]:
    """Shrink font size smoothly so multi-line captions never overflow narrow, short, or wide canvases."""
    safe_min = max(10, int(min_size))
    size = max(safe_min, int(base_size))
    max_w = max(20, int(max_width))
    max_h = max(safe_min, int(max_block_height))
    while True:
        font, supports_stroke, supports_cjk = _load_font(size, font_family=font_family, cache=font_cache)
        sw = _calc_stroke_width(size, stroke_ratio, stroke_scale, supports_stroke)
        safe_txt = _safe_text_for_font(text, supports_cjk, font=font)
        lines = _wrap_text(draw, safe_txt, font, max_width=max_w, stroke_width=sw)
        line_gap = max(3, int(round(size * line_gap_ratio)))
        _, heights, max_line_w, total_h = _measure_lines(draw, lines, font, size, sw, line_gap)
        if (total_h <= max_h and max_line_w <= max_w) or size <= safe_min:
            if total_h > max_h and len(lines) > 1:
                kept: list[str] = []
                acc_h = 0
                for ln, lh in zip(lines, heights):
                    if acc_h + lh > max_h and kept:
                        kept[-1] = _truncate_line_to_width(draw, kept[-1], font, max_w, stroke_width=sw)
                        break
                    kept.append(ln)
                    acc_h += lh + line_gap
                lines = kept
            fitted_lines = [
                ln
                if (
                    _measure_text(draw, ln, font, stroke_width=sw)[2]
                    - _measure_text(draw, ln, font, stroke_width=sw)[0]
                )
                <= max_w
                or len(ln) <= 1
                else _truncate_line_to_width(draw, ln, font, max_w, stroke_width=sw)
                for ln in lines
            ]
            return font, supports_stroke, size, sw, line_gap, fitted_lines
        next_size = int(size * 0.86)
        size = max(safe_min, next_size if next_size < size else size - 1)


def _map_vertical_char(ch: str, font: ImageFont.ImageFont, glyph_cache: dict[Any, Any]) -> str:
    mapped = _VERTICAL_PUNCT_MAP.get(ch)
    if not mapped:
        return ch
    return mapped if _font_has_glyph(font, mapped, cache=glyph_cache) else ch


def _layout_vertical_columns(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    font_size: int,
    stroke_width: int,
    max_col_height: int,
    glyph_cache: dict[Any, Any],
) -> tuple[list[list[tuple[str, tuple[int, int, int, int], int, int]]], list[int], int, int, int, int]:
    """Layout text top-to-bottom, right-to-left columns.

    Returns `(columns, col_heights, col_w, col_gap, total_w, max_h)`.
    Each item in a column is `(glyph, bbox, cell_h, adv_h)`.
    """
    max_h_lim = max(font_size + stroke_width * 2, int(max_col_height))
    char_gap = max(1, int(round(font_size * 0.08)))
    col_w = font_size + stroke_width * 2
    col_gap = max(3, int(round(font_size * 0.24)))

    columns: list[list[tuple[str, tuple[int, int, int, int], int, int]]] = []
    for raw_para in text.split("\n"):
        para = raw_para.strip()
        if not para:
            continue
        graphemes = _split_graphemes(para)
        cur_col: list[tuple[str, tuple[int, int, int, int], int, int]] = []
        cur_h = 0
        for raw_g in graphemes:
            g = _clean_grapheme_for_render(raw_g)
            if not g:
                continue
            if g.isspace():
                if not cur_col:
                    continue
                sp_adv = max(4, int(round(font_size * 0.42)))
                if cur_h + sp_adv > max_h_lim and cur_col:
                    while cur_col and cur_col[-1][0] == " ":
                        cur_col.pop()
                    if cur_col:
                        columns.append(cur_col)
                    cur_col = []
                    cur_h = 0
                    continue
                cur_col.append((" ", (0, 0, 0, 0), sp_adv, sp_adv))
                cur_h += sp_adv
                continue

            vg = _map_vertical_char(g, font, glyph_cache) if len(g) == 1 else g
            bb = _measure_text(draw, vg, font, stroke_width=stroke_width)
            gw = max(1, bb[2] - bb[0])
            gh = max(1, bb[3] - bb[1])
            col_w = max(col_w, gw)

            if g in _VERTICAL_SMALL_PUNCT:
                cell_h = max(gh, int(round(font_size * 0.56)))
                adv = cell_h + max(1, char_gap // 2)
            elif g in _VERTICAL_MEDIUM_PUNCT:
                cell_h = max(gh, int(round(font_size * 0.88)))
                adv = cell_h + char_gap
            else:
                cell_h = max(gh, int(round(font_size * 1.02)))
                adv = cell_h + char_gap

            if cur_col and cur_h + cell_h > max_h_lim:
                while cur_col and cur_col[-1][0] == " ":
                    cur_col.pop()
                if cur_col:
                    columns.append(cur_col)
                cur_col = []
                cur_h = 0
            cur_col.append((vg, bb, cell_h, adv))
            cur_h += adv

        if cur_col:
            # Strip trailing whitespace entries from column end
            while cur_col and cur_col[-1][0] == " ":
                cur_col.pop()
            if cur_col:
                columns.append(cur_col)

    if not columns:
        ch = text.strip()[:1] or " "
        bb = _measure_text(draw, ch, font, stroke_width=stroke_width)
        gh = max(font_size, bb[3] - bb[1])
        columns = [[(ch, bb, gh, gh)]]

    col_heights: list[int] = []
    for col in columns:
        ch_sum = sum(item[3] for item in col[:-1]) + col[-1][2]
        col_heights.append(ch_sum)

    total_w = len(columns) * col_w + max(0, len(columns) - 1) * col_gap
    max_h = max(col_heights, default=font_size)
    return columns, col_heights, col_w, col_gap, total_w, max_h


def _fit_vertical_font_and_cols(
    draw: ImageDraw.ImageDraw,
    text: str,
    base_size: int,
    min_size: int,
    max_width: int,
    max_col_height: int,
    stroke_ratio: float = 0.0,
    stroke_scale: float = 1.0,
    font_family: str = "sans",
    font_cache: dict[Any, Any] | None = None,
) -> tuple[
    ImageFont.ImageFont,
    bool,
    int,
    int,
    list[list[tuple[str, tuple[int, int, int, int], int, int]]],
    list[int],
    int,
    int,
    int,
    int,
]:
    safe_min = max(10, int(min_size))
    size = max(safe_min, int(base_size))
    max_w = max(20, int(max_width))
    max_h = max(safe_min + 2, int(max_col_height))
    cache = font_cache if font_cache is not None else {}

    while True:
        font, supports_stroke, supports_cjk = _load_font(size, font_family=font_family, cache=cache)
        sw = _calc_stroke_width(size, stroke_ratio, stroke_scale, supports_stroke)
        safe_txt = _safe_text_for_font(text, supports_cjk, font=font)
        cols, col_hs, col_w, col_gap, total_w, block_h = _layout_vertical_columns(
            draw, safe_txt, font, size, sw, max_h, cache
        )
        if (total_w <= max_w and block_h <= max_h) or size <= safe_min:
            # Hard-cap column count if tiny canvas cannot fit all columns horizontally
            if total_w > max_w and len(cols) > 1:
                stride = col_w + col_gap
                max_cols = max(1, (max_w + col_gap) // max(1, stride))
                cols = cols[:max_cols]
                col_hs = col_hs[:max_cols]
                total_w = len(cols) * col_w + max(0, len(cols) - 1) * col_gap
                block_h = max(col_hs, default=size)
            return font, supports_stroke, size, sw, cols, col_hs, col_w, col_gap, total_w, block_h
        next_size = int(size * 0.86)
        size = max(safe_min, next_size if next_size < size else size - 1)


def _safe_alpha_composite(canvas: Image.Image, overlay: Image.Image, x: int, y: int) -> None:
    """Alpha-composite `overlay` onto `canvas` at `(x, y)`, clipping safely if coordinates are negative."""
    cw, ch = canvas.size
    ow, oh = overlay.size
    src_x0 = max(0, -x)
    src_y0 = max(0, -y)
    dst_x0 = max(0, x)
    dst_y0 = max(0, y)
    vis_w = min(ow - src_x0, cw - dst_x0)
    vis_h = min(oh - src_y0, ch - dst_y0)
    if vis_w <= 0 or vis_h <= 0:
        return
    if src_x0 == 0 and src_y0 == 0 and vis_w == ow and vis_h == oh:
        canvas.alpha_composite(overlay, (dst_x0, dst_y0))
    else:
        crop = overlay.crop((src_x0, src_y0, src_x0 + vis_w, src_y0 + vis_h))
        canvas.alpha_composite(crop, (dst_x0, dst_y0))


def _composite_shadow_patch(
    canvas: Image.Image,
    rect: tuple[int, int, int, int],
    blur_radius: int,
    offset: tuple[int, int],
    color: tuple[int, int, int, int],
    painter: Callable[[ImageDraw.ImageDraw, int, int], None],
) -> None:
    """Paint a soft drop shadow inside a small padded patch and composite onto `canvas`."""
    if color[3] <= 0 or blur_radius < 0:
        return
    cw, ch = canvas.size
    pad = blur_radius * 3 + 2
    ox, oy = offset
    x0 = max(0, rect[0] + ox - pad)
    y0 = max(0, rect[1] + oy - pad)
    x1 = min(cw, rect[2] + ox + pad)
    y1 = min(ch, rect[3] + oy + pad)
    pw = x1 - x0
    ph = y1 - y0
    if pw <= 0 or ph <= 0:
        return
    patch = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    pdraw = ImageDraw.Draw(patch)
    painter(pdraw, ox - x0, oy - y0)
    if blur_radius > 0:
        patch = patch.filter(ImageFilter.GaussianBlur(radius=blur_radius))
    canvas.alpha_composite(patch, (x0, y0))


def _composite_rounded_fill(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    radius: int,
    fill_rgba: tuple[int, int, int, int],
) -> None:
    """Alpha-composite a rounded rectangle cleanly so semi-transparent fills never erase shadows."""
    x0, y0, x1, y1 = box
    pw = x1 - x0
    ph = y1 - y0
    if pw <= 0 or ph <= 0 or fill_rgba[3] <= 0:
        return
    patch = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    pdraw = ImageDraw.Draw(patch)
    pdraw.rounded_rectangle([0, 0, pw - 1, ph - 1], radius=radius, fill=fill_rgba)
    _safe_alpha_composite(canvas, patch, x0, y0)


def _composite_rect_outline(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    outline_rgba: tuple[int, int, int, int],
) -> None:
    """Alpha-composite a crisp 1px rectangle outline onto `canvas` without overwriting underlying alpha."""
    if outline_rgba[3] <= 0:
        return
    cw, ch = canvas.size
    x0, y0, x1, y1 = box
    if x1 < x0 or y1 < y0:
        return
    hx0 = max(0, x0)
    hx1 = min(cw - 1, x1)
    if hx1 >= hx0:
        h_strip = Image.new("RGBA", (hx1 - hx0 + 1, 1), outline_rgba)
        if 0 <= y0 < ch:
            canvas.alpha_composite(h_strip, (hx0, y0))
        if y1 != y0 and 0 <= y1 < ch:
            canvas.alpha_composite(h_strip, (hx0, y1))
    vy0 = max(0, y0 + 1)
    vy1 = min(ch - 1, y1 - 1)
    if vy1 >= vy0:
        v_strip = Image.new("RGBA", (1, vy1 - vy0 + 1), outline_rgba)
        if 0 <= x0 < cw:
            canvas.alpha_composite(v_strip, (x0, vy0))
        if x1 != x0 and 0 <= x1 < cw:
            canvas.alpha_composite(v_strip, (x1, vy0))


def _draw_text_lines_with_stroke(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    lines: list[str],
    bboxes: list[tuple[int, int, int, int]],
    heights: list[int],
    font: ImageFont.ImageFont,
    is_ft: bool,
    stroke_w: int,
    line_gap: int,
    inner_left: int,
    inner_w: int,
    start_y: int,
    align: str,
    fill_rgba: tuple[int, int, int, int],
    stroke_rgba: tuple[int, int, int, int],
    shadow_alpha: int = 0,
    shadow_blur: int = 0,
    shadow_offset: tuple[int, int] = (0, 2),
) -> None:
    positions: list[tuple[int, int, str]] = []
    cur_y = start_y
    for ln, bb, lh in zip(lines, bboxes, heights):
        lw = bb[2] - bb[0]
        x = _aligned_x(inner_left, inner_w, lw, align) - bb[0]
        y = cur_y - bb[1]
        positions.append((x, y, ln))
        cur_y += lh + line_gap

    if shadow_alpha > 0 and shadow_blur > 0 and positions:
        min_x = inner_left - stroke_w - 4
        max_x = inner_left + inner_w + stroke_w + 4
        min_y = start_y - stroke_w - 4
        max_y = cur_y + stroke_w + 4
        s_rgba = (0, 0, 0, max(0, min(255, shadow_alpha)))

        def _paint_shadow(pdraw: ImageDraw.ImageDraw, dx: int, dy: int) -> None:
            for px, py, ln in positions:
                if stroke_w > 0 and is_ft:
                    pdraw.text(
                        (px + dx, py + dy),
                        ln,
                        font=font,
                        fill=s_rgba,
                        stroke_width=stroke_w,
                        stroke_fill=s_rgba,
                    )
                else:
                    pdraw.text((px + dx, py + dy), ln, font=font, fill=s_rgba)

        _composite_shadow_patch(
            canvas,
            (min_x, min_y, max_x, max_y),
            blur_radius=shadow_blur,
            offset=shadow_offset,
            color=s_rgba,
            painter=_paint_shadow,
        )
        draw = ImageDraw.Draw(canvas)

    for px, py, ln in positions:
        if stroke_w > 0 and is_ft:
            draw.text(
                (px, py),
                ln,
                font=font,
                fill=fill_rgba,
                stroke_width=stroke_w,
                stroke_fill=stroke_rgba,
            )
        else:
            draw.text((px, py), ln, font=font, fill=fill_rgba)


def _draw_vertical_cols_with_stroke(
    canvas: Image.Image,
    cols: list[list[tuple[str, tuple[int, int, int, int], int, int]]],
    col_heights: list[int],
    col_w: int,
    col_gap: int,
    block_left: int,
    block_top: int,
    block_w: int,
    block_h: int,
    font: ImageFont.ImageFont,
    is_ft: bool,
    stroke_w: int,
    align: str,
    fill_rgba: tuple[int, int, int, int],
    stroke_rgba: tuple[int, int, int, int],
    shadow_alpha: int = 0,
    shadow_blur: int = 0,
    shadow_offset: tuple[int, int] = (0, 2),
) -> None:
    """Draw vertical columns right-to-left; `align` maps left=top, center=middle, right=bottom."""
    positions: list[tuple[int, int, str]] = []
    block_right = block_left + block_w
    for idx, (col, ch) in enumerate(zip(cols, col_heights)):
        col_x0 = block_right - (idx + 1) * col_w - idx * col_gap
        slack_y = max(0, block_h - ch)
        if align == "left":
            cur_y = block_top
        elif align == "right":
            cur_y = block_top + slack_y
        else:
            cur_y = block_top + slack_y // 2
        for glyph, bb, cell_h, adv in col:
            if glyph != " ":
                gw = bb[2] - bb[0]
                gh = bb[3] - bb[1]
                gx = col_x0 + (col_w - gw) // 2 - bb[0]
                gy = cur_y + (cell_h - gh) // 2 - bb[1]
                positions.append((gx, gy, glyph))
            cur_y += adv

    if shadow_alpha > 0 and shadow_blur > 0 and positions:
        s_rgba = (0, 0, 0, max(0, min(255, shadow_alpha)))

        def _paint_shadow(pdraw: ImageDraw.ImageDraw, dx: int, dy: int) -> None:
            for px, py, g in positions:
                if stroke_w > 0 and is_ft:
                    pdraw.text(
                        (px + dx, py + dy),
                        g,
                        font=font,
                        fill=s_rgba,
                        stroke_width=stroke_w,
                        stroke_fill=s_rgba,
                    )
                else:
                    pdraw.text((px + dx, py + dy), g, font=font, fill=s_rgba)

        _composite_shadow_patch(
            canvas,
            (block_left - stroke_w - 4, block_top - stroke_w - 4, block_left + block_w + stroke_w + 4, block_top + block_h + stroke_w + 4),
            blur_radius=shadow_blur,
            offset=shadow_offset,
            color=s_rgba,
            painter=_paint_shadow,
        )

    draw = ImageDraw.Draw(canvas)
    for px, py, g in positions:
        if stroke_w > 0 and is_ft:
            draw.text(
                (px, py),
                g,
                font=font,
                fill=fill_rgba,
                stroke_width=stroke_w,
                stroke_fill=stroke_rgba,
            )
        else:
            draw.text((px, py), g, font=font, fill=fill_rgba)


def _synth_bold_params(run_size: int, needs_synth_bold: bool, supports_stroke: bool) -> tuple[int, int]:
    """Return `(synth_dx, synth_sw)` for crisp size-adaptive synthetic bold."""
    if not needs_synth_bold or not supports_stroke:
        return (0, 0)
    if run_size < 36:
        return (1, 0)
    return (0, max(1, int(round(run_size * 0.018))))


def _indexed_graphemes_with_styles(
    text: str,
    char_styles: list[tuple[float, str, str, bool]],
) -> list[tuple[str, float, str, str, bool]]:
    """Split text into grapheme clusters paired with `(scale, color, font, bold)`."""
    out: list[tuple[str, float, str, str, bool]] = []
    for start, end in _iter_grapheme_ranges(text):
        sc, col, fnt, bld = char_styles[start] if start < len(char_styles) else (1.0, "", "sans", False)
        out.append((text[start:end], sc, col, fnt, bld))
    return out


def _font_metrics(font: ImageFont.ImageFont, size: int, bbox: tuple[int, int, int, int]) -> tuple[int, int]:
    """Return `(ascent, descent)` in pixels for true baseline alignment."""
    if isinstance(font, ImageFont.FreeTypeFont):
        try:
            asc, desc = font.getmetrics()
            if asc > 0 or desc > 0:
                return int(asc), max(0, int(desc))
        except Exception:
            pass
    est_asc = max(int(round(size * 0.82)), -bbox[1] if bbox[1] < 0 else int(round((bbox[3] - bbox[1]) * 0.82)))
    est_desc = max(int(round(size * 0.18)), max(0, bbox[3] - est_asc))
    return est_asc, est_desc


def _build_rich_run(
    draw: ImageDraw.ImageDraw,
    text: str,
    scale: float,
    color: str,
    font_family: str,
    bold: bool,
    base_size: int,
    stroke_ratio: float,
    stroke_scale: float,
    font_cache: dict[Any, Any],
    *,
    font_override: tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, bool, bool, bool, bool] | None = None,
) -> dict[str, Any]:
    run_size = max(10, int(round(base_size * scale)))
    if font_override is not None:
        font, is_ft, supports_cjk, needs_synth, is_color = font_override
    else:
        font, is_ft, supports_cjk, needs_synth = _load_font_styled(
            run_size, font_family=font_family, bold=bold, cache=font_cache
        )
        is_color = False
    if is_color:
        sw = 0
        synth_dx, synth_sw = 0, 0
        outer_sw = 0
        safe_txt = text
    else:
        sw = _calc_stroke_width(run_size, stroke_ratio, stroke_scale, is_ft)
        synth_dx, synth_sw = _synth_bold_params(run_size, needs_synth, is_ft)
        outer_sw = sw + synth_sw
        safe_txt = _safe_text_for_font(text, supports_cjk, font=font, fallback="")
    if not safe_txt:
        bb = (0, 0, 0, 0)
        asc, desc = _font_metrics(font, run_size, bb)
        adv = 0.0
    else:
        bb = _measure_text(draw, safe_txt, font, stroke_width=outer_sw)
        if synth_dx > 0:
            bb = (bb[0], bb[1], bb[2] + synth_dx, bb[3])
        asc, desc = _font_metrics(font, run_size, bb)
        try:
            adv = float(font.getlength(safe_txt)) + float(synth_dx)
        except Exception:
            adv = float(max(0, bb[2] - bb[0]))
    return {
        "text": safe_txt,
        "scale": scale,
        "color": color,
        "fontFamily": font_family,
        "bold": bool(bold),
        "size": run_size,
        "font": font,
        "is_ft": is_ft,
        "is_color": is_color,
        "sw": sw,
        "synth_dx": synth_dx,
        "synth_sw": synth_sw,
        "outer_sw": outer_sw,
        "bbox": bb,
        "advance": adv,
        "ascent": asc,
        "descent": desc,
    }


def _finalize_rich_line(
    draw: ImageDraw.ImageDraw,
    items: list[tuple[str, float, str, str, bool]],
    base_size: int,
    stroke_ratio: float,
    stroke_scale: float,
    font_family: str,
    font_cache: dict[Any, Any],
) -> dict[str, Any]:
    # Group adjacent graphemes ONLY when all 4 style attributes AND resolved font match
    grouped: list[tuple[str, float, str, str, bool, str, tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, bool, bool, bool, bool]]] = []
    for g_txt, g_sc, g_col, g_fnt, g_bld in items:
        g_txt = _clean_grapheme_for_render(g_txt)
        if not g_txt:
            continue
        run_size = max(10, int(round(base_size * g_sc)))
        p_font, p_ft, p_cjk, p_synth = _load_font_styled(run_size, font_family=g_fnt, bold=g_bld, cache=font_cache)
        r_key, r_txt, r_font, r_ft, r_cjk, r_synth, r_color = _resolve_glyph_font(
            g_txt, p_font, p_ft, p_cjk, p_synth, run_size, g_fnt, g_bld, font_cache
        )
        override = (r_font, r_ft, r_cjk, r_synth, r_color)
        if (
            grouped
            and abs(grouped[-1][1] - g_sc) < 0.005
            and grouped[-1][2] == g_col
            and grouped[-1][3] == g_fnt
            and grouped[-1][4] is g_bld
            and grouped[-1][5] == r_key
        ):
            grouped[-1] = (grouped[-1][0] + r_txt, grouped[-1][1], g_col, g_fnt, g_bld, r_key, override)
        else:
            grouped.append((r_txt, g_sc, g_col, g_fnt, g_bld, r_key, override))

    runs = [
        _build_rich_run(
            draw, r_txt, r_sc, r_col, r_fnt, r_bld, base_size, stroke_ratio, stroke_scale, font_cache,
            font_override=r_ovr,
        )
        for r_txt, r_sc, r_col, r_fnt, r_bld, _, r_ovr in grouped
    ]
    if not runs:
        runs = [_build_rich_run(draw, " ", 1.0, "", font_family, False, base_size, stroke_ratio, stroke_scale, font_cache)]

    cur_x = 0.0
    min_x = float("inf")
    max_x = float("-inf")
    max_above = 0
    max_below = 0
    prev_outer_sw = 0
    prev_scale = 1.0
    prev_synth_dx = 0
    positioned: list[tuple[float, dict[str, Any]]] = []

    for idx, r in enumerate(runs):
        if idx > 0:
            if (prev_outer_sw > 0 or r["outer_sw"] > 0) and abs(prev_scale - r["scale"]) >= 0.02:
                cur_x += max(prev_outer_sw, r["outer_sw"]) * 0.35
            if prev_synth_dx > 0:
                cur_x += prev_synth_dx
        positioned.append((cur_x, r))
        bb = r["bbox"]
        min_x = min(min_x, cur_x + bb[0])
        max_x = max(max_x, cur_x + bb[2])
        # Baseline is at `r["ascent"]` from Pillow default anchor "la"
        max_above = max(max_above, r["ascent"] - min(0, bb[1]))
        max_below = max(max_below, max(r["descent"], bb[3] - r["ascent"]))
        cur_x += r["advance"]
        prev_outer_sw = r["outer_sw"]
        prev_scale = r["scale"]
        prev_synth_dx = r["synth_dx"]

    if not math.isfinite(min_x):
        min_x = 0.0
        max_x = 1.0
    width = max(1, int(math.ceil(max_x - min_x)))
    height = max(base_size, int(math.ceil(max_above + max_below)))
    return {
        "runs": positioned,
        "min_x": min_x,
        "width": width,
        "height": height,
        "top_pad": int(math.ceil(max_above)),
    }


def _tokenize_indexed_para(
    items: list[tuple[str, float, str, str, bool]],
) -> list[list[tuple[str, float, str, str, bool]]]:
    """Group whitespace and same `(scale, font, bold)` ASCII words (even across color changes)."""
    tokens: list[list[tuple[str, float, str, str, bool]]] = []
    n = len(items)
    i = 0
    while i < n:
        g, sc, col, fnt, bld = items[i]
        if g.isspace():
            buf = [(g, sc, col, fnt, bld)]
            i += 1
            while i < n and items[i][0].isspace():
                buf.append(items[i])
                i += 1
            tokens.append(buf)
        elif len(g) == 1 and g.isascii() and (g.isalnum() or g in "_'-.,!?;:"):
            buf = [(g, sc, col, fnt, bld)]
            i += 1
            while (
                i < n
                and abs(items[i][1] - sc) < 0.005
                and items[i][3] == fnt
                and items[i][4] is bld
                and len(items[i][0]) == 1
                and items[i][0].isascii()
                and (items[i][0].isalnum() or items[i][0] in "_'-.,!?;:")
            ):
                buf.append(items[i])
                i += 1
            tokens.append(buf)
        else:
            tokens.append([(g, sc, col, fnt, bld)])
            i += 1
    return tokens


def _wrap_rich_lines_with_items(
    draw: ImageDraw.ImageDraw,
    text: str,
    char_styles: list[tuple[float, str, str, bool]],
    base_size: int,
    max_width: int,
    stroke_ratio: float,
    stroke_scale: float,
    font_family: str,
    font_cache: dict[Any, Any],
) -> list[tuple[dict[str, Any], list[tuple[str, float, str, str, bool]]]]:
    max_w = max(20, int(max_width))
    out_lines: list[tuple[dict[str, Any], list[tuple[str, float, str, str, bool]]]] = []
    pos = 0
    for raw_para in text.split("\n"):
        p_len = len(raw_para)
        p_styles = char_styles[pos : pos + p_len]
        pos += p_len + 1
        lead = p_len - len(raw_para.lstrip())
        stripped = raw_para.strip()
        if not stripped:
            continue
        s_styles = p_styles[lead : lead + len(stripped)]
        para_items = _indexed_graphemes_with_styles(stripped, s_styles)
        tokens = _tokenize_indexed_para(para_items)

        cur: list[tuple[str, float, str, str, bool]] = []
        for tok in tokens:
            is_ws = all(ch.isspace() for ch, _, _, _, _ in tok)
            if not cur and is_ws:
                continue
            cand = cur + tok
            trim_cand = list(cand)
            while trim_cand and trim_cand[-1][0].isspace():
                trim_cand.pop()
            if not trim_cand:
                continue
            m = _finalize_rich_line(draw, trim_cand, base_size, stroke_ratio, stroke_scale, font_family, font_cache)
            if m["width"] <= max_w:
                cur = cand
                continue
            if cur:
                while cur and cur[-1][0].isspace():
                    cur.pop()
                if cur:
                    out_lines.append(
                        (_finalize_rich_line(draw, cur, base_size, stroke_ratio, stroke_scale, font_family, font_cache), list(cur))
                    )
                cur = []
                if is_ws:
                    continue
                m_tok = _finalize_rich_line(draw, tok, base_size, stroke_ratio, stroke_scale, font_family, font_cache)
                if m_tok["width"] <= max_w:
                    cur = list(tok)
                    continue
            sub: list[tuple[str, float, str, str, bool]] = []
            for item in tok:
                t2 = sub + [item]
                m2 = _finalize_rich_line(draw, t2, base_size, stroke_ratio, stroke_scale, font_family, font_cache)
                if m2["width"] <= max_w or not sub:
                    sub = t2
                else:
                    out_lines.append(
                        (_finalize_rich_line(draw, sub, base_size, stroke_ratio, stroke_scale, font_family, font_cache), list(sub))
                    )
                    sub = [item]
            cur = sub
        while cur and cur[-1][0].isspace():
            cur.pop()
        if cur:
            out_lines.append(
                (_finalize_rich_line(draw, cur, base_size, stroke_ratio, stroke_scale, font_family, font_cache), list(cur))
            )

    if not out_lines:
        fallback_items = _indexed_graphemes_with_styles(text.strip(), char_styles[: len(text.strip())])
        out_lines.append(
            (_finalize_rich_line(draw, fallback_items, base_size, stroke_ratio, stroke_scale, font_family, font_cache), fallback_items)
        )
    return out_lines


def _wrap_rich_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    char_styles: list[tuple[float, str, str, bool]],
    base_size: int,
    max_width: int,
    stroke_ratio: float,
    stroke_scale: float,
    font_family: str,
    font_cache: dict[Any, Any],
) -> list[dict[str, Any]]:
    return [
        ln
        for ln, _ in _wrap_rich_lines_with_items(
            draw, text, char_styles, base_size, max_width, stroke_ratio, stroke_scale, font_family, font_cache
        )
    ]


def _truncate_rich_line_to_width(
    draw: ImageDraw.ImageDraw,
    items: list[tuple[str, float, str, str, bool]],
    max_width: int,
    base_size: int,
    stroke_ratio: float,
    stroke_scale: float,
    font_family: str,
    font_cache: dict[Any, Any],
) -> tuple[dict[str, Any], list[tuple[str, float, str, str, bool]]]:
    trimmed = list(items)
    while trimmed and trimmed[-1][0].isspace():
        trimmed.pop()
    if not trimmed:
        ell_item = ("…", 1.0, "", font_family, False)
        return _finalize_rich_line(draw, [ell_item], base_size, stroke_ratio, stroke_scale, font_family, font_cache), [ell_item]
    prefix = trimmed[:-1] if len(trimmed) > 1 else list(trimmed)
    while True:
        ref = prefix[-1] if prefix else trimmed[0]
        ell = ("…", ref[1], ref[2], ref[3], ref[4])
        cand_items = prefix + [ell]
        cand_ln = _finalize_rich_line(draw, cand_items, base_size, stroke_ratio, stroke_scale, font_family, font_cache)
        if cand_ln["width"] <= max_width or not prefix:
            return cand_ln, cand_items
        prefix = prefix[:-1]


def _fit_rich_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    spans: list[dict[str, Any]] | None,
    base_size: int,
    min_size: int,
    max_width: int,
    max_block_height: int,
    stroke_ratio: float = 0.0,
    stroke_scale: float = 1.0,
    line_gap_ratio: float = 0.24,
    font_family: str = "sans",
    font_bold: bool = False,
    font_cache: dict[Any, Any] | None = None,
) -> tuple[int, int, int, int, list[dict[str, Any]]]:
    safe_min = max(10, int(min_size))
    size = max(safe_min, int(base_size))
    max_w = max(20, int(max_width))
    max_h = max(safe_min, int(max_block_height))
    cache = font_cache if font_cache is not None else {}
    char_styles = _expand_char_styles(len(text), spans, base_font=font_family, base_bold=font_bold)

    while True:
        pairs = _wrap_rich_lines_with_items(draw, text, char_styles, size, max_w, stroke_ratio, stroke_scale, font_family, cache)
        line_gap = max(3, int(round(size * line_gap_ratio)))
        max_line_w = max((ln["width"] for ln, _ in pairs), default=0)
        total_h = sum(ln["height"] for ln, _ in pairs) + line_gap * max(0, len(pairs) - 1)
        if (total_h <= max_h and max_line_w <= max_w) or size <= safe_min:
            if total_h > max_h and len(pairs) > 1:
                kept: list[tuple[dict[str, Any], list[tuple[str, float, str, str, bool]]]] = []
                acc_h = 0
                truncated = False
                for pair in pairs:
                    ln = pair[0]
                    if acc_h + ln["height"] > max_h and kept:
                        truncated = True
                        break
                    kept.append(pair)
                    acc_h += ln["height"] + line_gap
                if truncated and kept:
                    kept[-1] = _truncate_rich_line_to_width(
                        draw, kept[-1][1], max_w, size, stroke_ratio, stroke_scale, font_family, cache
                    )
                pairs = kept
            fitted: list[dict[str, Any]] = []
            for ln, items in pairs:
                if ln["width"] > max_w and len(items) > 1:
                    ln, _ = _truncate_rich_line_to_width(
                        draw, items, max_w, size, stroke_ratio, stroke_scale, font_family, cache
                    )
                fitted.append(ln)
            max_line_w = max((ln["width"] for ln in fitted), default=0)
            total_h = sum(ln["height"] for ln in fitted) + line_gap * max(0, len(fitted) - 1)
            return size, line_gap, max_line_w, total_h, fitted
        next_size = int(size * 0.86)
        size = max(safe_min, next_size if next_size < size else size - 1)


def _draw_rich_lines(
    canvas: Image.Image,
    lines: list[dict[str, Any]],
    line_gap: int,
    inner_left: int,
    inner_w: int,
    start_y: int,
    align: str,
    fill_rgba: tuple[int, int, int, int],
    stroke_rgba: tuple[int, int, int, int],
    shadow_alpha: int = 0,
    shadow_blur: int = 0,
    shadow_offset: tuple[int, int] = (0, 2),
    auto_contrast_stroke: bool = False,
) -> None:
    draw_ops: list[tuple[float, float, dict[str, Any], tuple[int, int, int, int], tuple[int, int, int, int]]] = []
    cur_y = start_y
    max_sw = 0
    for ln in lines:
        line_x = _aligned_x(inner_left, inner_w, ln["width"], align) - ln["min_x"]
        baseline_y = cur_y + ln["top_pad"]
        for rx, r in ln["runs"]:
            if not r["text"]:
                continue
            r_col = r.get("color") or ""
            r_fill = _hex_to_rgba(r_col, fill_rgba[:3], fill_rgba[3]) if r_col else fill_rgba
            r_stroke = _contrast_stroke_for_text(r_fill) if (auto_contrast_stroke and r_col) else stroke_rgba
            draw_ops.append((line_x + rx, baseline_y - r["ascent"], r, r_fill, r_stroke))
            max_sw = max(max_sw, r["outer_sw"] + r["synth_dx"])
        cur_y += ln["height"] + line_gap

    if shadow_alpha > 0 and shadow_blur > 0 and draw_ops:
        s_rgba = (0, 0, 0, max(0, min(255, shadow_alpha)))

        def _paint_shadow(pdraw: ImageDraw.ImageDraw, dx: int, dy: int) -> None:
            for px, py, r, _, _ in draw_ops:
                offsets = (0, 1) if r["synth_dx"] > 0 else (0,)
                for sdx in offsets:
                    if r["outer_sw"] > 0 and r["is_ft"]:
                        pdraw.text((px + dx + sdx, py + dy), r["text"], font=r["font"], fill=s_rgba, stroke_width=r["outer_sw"], stroke_fill=s_rgba)
                    else:
                        pdraw.text((px + dx + sdx, py + dy), r["text"], font=r["font"], fill=s_rgba)

        _composite_shadow_patch(
            canvas,
            (inner_left - max_sw - 4, start_y - max_sw - 4, inner_left + inner_w + max_sw + 4, cur_y + max_sw + 4),
            blur_radius=shadow_blur,
            offset=shadow_offset,
            color=s_rgba,
            painter=_paint_shadow,
        )

    draw = ImageDraw.Draw(canvas)
    # Pass 1: outer strokes so neighboring outlines never clip colored interiors
    for px, py, r, _, r_stroke in draw_ops:
        if r["sw"] > 0 and r["is_ft"]:
            offsets = (0, 1) if r["synth_dx"] > 0 else (0,)
            for sdx in offsets:
                draw.text((px + sdx, py), r["text"], font=r["font"], fill=r_stroke, stroke_width=r["outer_sw"], stroke_fill=r_stroke)
    # Pass 2: fills (with size-adaptive synthetic bold when needed; color emoji uses embedded_color)
    for px, py, r, r_fill, _ in draw_ops:
        if r.get("is_color"):
            draw.text((px, py), r["text"], font=r["font"], embedded_color=True)
        elif r["synth_sw"] > 0 and r["is_ft"]:
            draw.text((px, py), r["text"], font=r["font"], fill=r_fill, stroke_width=r["synth_sw"], stroke_fill=r_fill)
        elif r["synth_dx"] > 0:
            draw.text((px, py), r["text"], font=r["font"], fill=r_fill)
            draw.text((px + 1, py), r["text"], font=r["font"], fill=r_fill)
        else:
            draw.text((px, py), r["text"], font=r["font"], fill=r_fill)


def _layout_vertical_rich_columns(
    draw: ImageDraw.ImageDraw,
    text: str,
    char_styles: list[tuple[float, str, str, bool]],
    base_size: int,
    stroke_ratio: float,
    stroke_scale: float,
    max_col_height: int,
    font_cache: dict[Any, Any],
    glyph_cache: dict[Any, Any],
) -> tuple[list[list[dict[str, Any]]], list[int], list[int], int, int, int]:
    """Layout mixed-size/color/font/bold vertical columns top-to-bottom, right-to-left along center spines."""
    max_h_lim = max(base_size + 4, int(max_col_height))
    col_gap = max(3, int(round(base_size * 0.24)))

    columns: list[list[dict[str, Any]]] = []
    col_widths: list[int] = []
    pos = 0
    for raw_para in text.split("\n"):
        p_len = len(raw_para)
        p_styles = char_styles[pos : pos + p_len]
        pos += p_len + 1
        lead = p_len - len(raw_para.lstrip())
        stripped = raw_para.strip()
        if not stripped:
            continue
        s_styles = p_styles[lead : lead + len(stripped)]
        para_items = _indexed_graphemes_with_styles(stripped, s_styles)

        cur_col: list[dict[str, Any]] = []
        cur_h = 0
        cur_w = base_size
        for raw_g, g_sc, g_col, g_fnt, g_bld in para_items:
            g = _clean_grapheme_for_render(raw_g)
            if not g:
                continue
            g_size = max(10, int(round(base_size * g_sc)))
            p_font, p_is_ft, p_supports_cjk, p_needs_synth = _load_font_styled(
                g_size, font_family=g_fnt, bold=g_bld, cache=font_cache
            )
            _, r_g, g_font, g_is_ft, supports_cjk, needs_synth, g_is_color = _resolve_glyph_font(
                g, p_font, p_is_ft, p_supports_cjk, p_needs_synth, g_size, g_fnt, g_bld, font_cache
            )
            if g_is_color:
                g_sw = 0
                synth_dx, synth_sw = 0, 0
                outer_sw = 0
                safe_g = r_g
            else:
                g_sw = _calc_stroke_width(g_size, stroke_ratio, stroke_scale, g_is_ft)
                synth_dx, synth_sw = _synth_bold_params(g_size, needs_synth, g_is_ft)
                outer_sw = g_sw + synth_sw
                safe_g = _safe_text_for_font(r_g, supports_cjk, font=g_font, fallback="")
                if not safe_g:
                    continue
            char_gap = max(1, int(round(g_size * 0.08)))

            if g.isspace():
                if not cur_col:
                    continue
                sp_adv = max(4, int(round(g_size * 0.42)))
                if cur_h + sp_adv > max_h_lim and cur_col:
                    while cur_col and cur_col[-1]["glyph"] == " ":
                        cur_col.pop()
                    if cur_col:
                        columns.append(cur_col)
                        col_widths.append(cur_w)
                    cur_col = []
                    cur_h = 0
                    cur_w = base_size
                    continue
                cur_col.append({"glyph": " ", "color": "", "bbox": (0, 0, 0, 0), "cell_h": sp_adv, "adv": sp_adv, "font": g_font, "is_ft": g_is_ft, "is_color": False, "sw": 0, "synth_dx": 0, "synth_sw": 0, "outer_sw": 0})
                cur_h += sp_adv
                continue

            vg = _map_vertical_char(safe_g, g_font, glyph_cache) if (not g_is_color and len(safe_g) == 1) else safe_g
            bb = _measure_text(draw, vg, g_font, stroke_width=outer_sw)
            if synth_dx > 0:
                bb = (bb[0], bb[1], bb[2] + synth_dx, bb[3])
            gw = max(1, bb[2] - bb[0])
            gh = max(1, bb[3] - bb[1])

            if g in _VERTICAL_SMALL_PUNCT:
                cell_h = max(gh, int(round(g_size * 0.56)))
                adv = cell_h + max(1, char_gap // 2)
            elif g in _VERTICAL_MEDIUM_PUNCT:
                cell_h = max(gh, int(round(g_size * 0.88)))
                adv = cell_h + char_gap
            else:
                cell_h = max(gh, int(round(g_size * 1.02)))
                adv = cell_h + char_gap

            min_w = max(g_size + outer_sw * 2 + synth_dx, gw)
            if cur_col and cur_h + cell_h > max_h_lim:
                while cur_col and cur_col[-1]["glyph"] == " ":
                    cur_col.pop()
                if cur_col:
                    columns.append(cur_col)
                    col_widths.append(cur_w)
                cur_col = []
                cur_h = 0
                cur_w = min_w
            else:
                cur_w = max(cur_w if cur_col else min_w, min_w)
            cur_col.append({
                "glyph": vg, "color": g_col, "bbox": bb, "cell_h": cell_h, "adv": adv,
                "font": g_font, "is_ft": g_is_ft, "is_color": g_is_color, "sw": g_sw, "synth_dx": synth_dx,
                "synth_sw": synth_sw, "outer_sw": outer_sw,
            })
            cur_h += adv

        while cur_col and cur_col[-1]["glyph"] == " ":
            cur_col.pop()
        if cur_col:
            columns.append(cur_col)
            col_widths.append(cur_w)

    if not columns:
        g_font, g_is_ft, _, _ = _load_font_styled(base_size, font_family="sans", bold=False, cache=font_cache)
        columns = [[{"glyph": " ", "color": "", "bbox": (0, 0, 0, 0), "cell_h": base_size, "adv": base_size, "font": g_font, "is_ft": g_is_ft, "is_color": False, "sw": 0, "synth_dx": 0, "synth_sw": 0, "outer_sw": 0}]]
        col_widths = [base_size]

    col_heights = [sum(it["adv"] for it in col[:-1]) + col[-1]["cell_h"] for col in columns]
    total_w = sum(col_widths) + col_gap * max(0, len(columns) - 1)
    block_h = max(col_heights, default=base_size)
    return columns, col_widths, col_heights, col_gap, total_w, block_h


def _fit_vertical_rich_cols(
    draw: ImageDraw.ImageDraw,
    text: str,
    spans: list[dict[str, Any]] | None,
    base_size: int,
    min_size: int,
    max_width: int,
    max_col_height: int,
    stroke_ratio: float = 0.0,
    stroke_scale: float = 1.0,
    font_family: str = "sans",
    font_bold: bool = False,
    font_cache: dict[Any, Any] | None = None,
) -> tuple[int, list[list[dict[str, Any]]], list[int], list[int], int, int, int]:
    safe_min = max(10, int(min_size))
    size = max(safe_min, int(base_size))
    max_w = max(20, int(max_width))
    max_h = max(safe_min + 2, int(max_col_height))
    cache = font_cache if font_cache is not None else {}
    char_styles = _expand_char_styles(len(text), spans, base_font=font_family, base_bold=font_bold)

    while True:
        cols, col_ws, col_hs, col_gap, total_w, block_h = _layout_vertical_rich_columns(
            draw, text, char_styles, size, stroke_ratio, stroke_scale, max_h, cache, cache
        )
        if (total_w <= max_w and block_h <= max_h) or size <= safe_min:
            if total_w > max_w and len(cols) > 1:
                kept_c: list[list[dict[str, Any]]] = []
                kept_w: list[int] = []
                kept_h: list[int] = []
                acc_w = 0
                for c, cw, ch in zip(cols, col_ws, col_hs):
                    need = cw if not kept_c else col_gap + cw
                    if acc_w + need > max_w and kept_c:
                        break
                    kept_c.append(c)
                    kept_w.append(cw)
                    kept_h.append(ch)
                    acc_w += need
                cols, col_ws, col_hs = kept_c, kept_w, kept_h
                total_w = acc_w
                block_h = max(col_hs, default=size)
            return size, cols, col_ws, col_hs, col_gap, total_w, block_h
        next_size = int(size * 0.86)
        size = max(safe_min, next_size if next_size < size else size - 1)


def _draw_vertical_rich_cols(
    canvas: Image.Image,
    cols: list[list[dict[str, Any]]],
    col_widths: list[int],
    col_heights: list[int],
    col_gap: int,
    block_left: int,
    block_top: int,
    block_w: int,
    block_h: int,
    align: str,
    fill_rgba: tuple[int, int, int, int],
    stroke_rgba: tuple[int, int, int, int],
    shadow_alpha: int = 0,
    shadow_blur: int = 0,
    shadow_offset: tuple[int, int] = (0, 2),
    auto_contrast_stroke: bool = False,
) -> None:
    """Draw mixed-size/color/font/bold vertical columns right-to-left along center spines."""
    positions: list[tuple[int, int, dict[str, Any], tuple[int, int, int, int], tuple[int, int, int, int]]] = []
    cur_right = block_left + block_w
    max_sw = 0
    for col, cw, ch in zip(cols, col_widths, col_heights):
        col_x0 = cur_right - cw
        slack_y = max(0, block_h - ch)
        if align == "left":
            cur_y = block_top
        elif align == "right":
            cur_y = block_top + slack_y
        else:
            cur_y = block_top + slack_y // 2
        for it in col:
            if it["glyph"] != " ":
                bb = it["bbox"]
                gw = bb[2] - bb[0]
                gh = bb[3] - bb[1]
                gx = int(round(col_x0 + (cw - gw) * 0.5)) - bb[0]
                gy = int(round(cur_y + (it["cell_h"] - gh) * 0.5)) - bb[1]
                it_col = it.get("color") or ""
                it_fill = _hex_to_rgba(it_col, fill_rgba[:3], fill_rgba[3]) if it_col else fill_rgba
                it_stroke = _contrast_stroke_for_text(it_fill) if (auto_contrast_stroke and it_col) else stroke_rgba
                positions.append((gx, gy, it, it_fill, it_stroke))
                max_sw = max(max_sw, it["outer_sw"] + it["synth_dx"])
            cur_y += it["adv"]
        cur_right = col_x0 - col_gap

    if shadow_alpha > 0 and shadow_blur > 0 and positions:
        s_rgba = (0, 0, 0, max(0, min(255, shadow_alpha)))

        def _paint_shadow(pdraw: ImageDraw.ImageDraw, dx: int, dy: int) -> None:
            for px, py, it, _, _ in positions:
                offsets = (0, 1) if it["synth_dx"] > 0 else (0,)
                for sdx in offsets:
                    if it["outer_sw"] > 0 and it["is_ft"]:
                        pdraw.text((px + dx + sdx, py + dy), it["glyph"], font=it["font"], fill=s_rgba, stroke_width=it["outer_sw"], stroke_fill=s_rgba)
                    else:
                        pdraw.text((px + dx + sdx, py + dy), it["glyph"], font=it["font"], fill=s_rgba)

        _composite_shadow_patch(
            canvas,
            (block_left - max_sw - 4, block_top - max_sw - 4, block_left + block_w + max_sw + 4, block_top + block_h + max_sw + 4),
            blur_radius=shadow_blur,
            offset=shadow_offset,
            color=s_rgba,
            painter=_paint_shadow,
        )

    draw = ImageDraw.Draw(canvas)
    # Pass 1: outer strokes
    for px, py, it, _, it_stroke in positions:
        if it["sw"] > 0 and it["is_ft"]:
            offsets = (0, 1) if it["synth_dx"] > 0 else (0,)
            for sdx in offsets:
                draw.text((px + sdx, py), it["glyph"], font=it["font"], fill=it_stroke, stroke_width=it["outer_sw"], stroke_fill=it_stroke)
    # Pass 2: fills (with size-adaptive synthetic bold when needed; color emoji uses embedded_color)
    for px, py, it, it_fill, _ in positions:
        if it.get("is_color"):
            draw.text((px, py), it["glyph"], font=it["font"], embedded_color=True)
        elif it["synth_sw"] > 0 and it["is_ft"]:
            draw.text((px, py), it["glyph"], font=it["font"], fill=it_fill, stroke_width=it["synth_sw"], stroke_fill=it_fill)
        elif it["synth_dx"] > 0:
            draw.text((px, py), it["glyph"], font=it["font"], fill=it_fill)
            draw.text((px + 1, py), it["glyph"], font=it["font"], fill=it_fill)
        else:
            draw.text((px, py), it["glyph"], font=it["font"], fill=it_fill)


def _fit_horiz_block(
    draw: ImageDraw.ImageDraw,
    text: str,
    spans: list[dict[str, Any]] | None,
    base_size: int,
    min_size: int,
    max_width: int,
    max_block_height: int,
    stroke_ratio: float = 0.0,
    stroke_scale: float = 1.0,
    line_gap_ratio: float = 0.24,
    font_family: str = "sans",
    font_bold: bool = False,
    font_cache: dict[Any, Any] | None = None,
) -> dict[str, Any]:
    if spans or font_bold or _text_needs_glyph_fallback(text, font_family, max(10, int(base_size)), font_cache):
        sz, gap, w, h, lines = _fit_rich_lines(
            draw, text, spans, base_size, min_size, max_width, max_block_height,
            stroke_ratio=stroke_ratio, stroke_scale=stroke_scale,
            line_gap_ratio=line_gap_ratio, font_family=font_family,
            font_bold=font_bold, font_cache=font_cache,
        )
        return {"rich": True, "size": sz, "gap": gap, "width": w, "height": h, "lines": lines, "sw": 0}
    font, is_ft, sz, sw, gap, lines = _fit_font_and_lines(
        draw, text, base_size, min_size, max_width, max_block_height,
        stroke_ratio=stroke_ratio, stroke_scale=stroke_scale,
        line_gap_ratio=line_gap_ratio, font_family=font_family, font_cache=font_cache,
    )
    bbs, hs, w, h = _measure_lines(draw, lines, font, sz, sw, gap)
    return {
        "rich": False, "font": font, "is_ft": is_ft, "size": sz, "sw": sw,
        "gap": gap, "lines": lines, "bboxes": bbs, "heights": hs, "width": w, "height": h,
    }


def _draw_horiz_block(
    canvas: Image.Image,
    blk: dict[str, Any],
    inner_left: int,
    inner_w: int,
    start_y: int,
    align: str,
    fill_rgba: tuple[int, int, int, int],
    stroke_rgba: tuple[int, int, int, int],
    shadow_alpha: int = 0,
    shadow_blur: int = 0,
    shadow_offset: tuple[int, int] = (0, 2),
    auto_contrast_stroke: bool = False,
) -> None:
    if blk["rich"]:
        _draw_rich_lines(
            canvas, blk["lines"], blk["gap"], inner_left, inner_w, start_y, align,
            fill_rgba, stroke_rgba, shadow_alpha=shadow_alpha, shadow_blur=shadow_blur,
            shadow_offset=shadow_offset, auto_contrast_stroke=auto_contrast_stroke,
        )
    else:
        _draw_text_lines_with_stroke(
            canvas, ImageDraw.Draw(canvas), blk["lines"], blk["bboxes"], blk["heights"],
            blk["font"], blk["is_ft"], blk["sw"], blk["gap"], inner_left, inner_w, start_y,
            align, fill_rgba, stroke_rgba, shadow_alpha=shadow_alpha, shadow_blur=shadow_blur, shadow_offset=shadow_offset,
        )


def _fit_vert_block(
    draw: ImageDraw.ImageDraw,
    text: str,
    spans: list[dict[str, Any]] | None,
    base_size: int,
    min_size: int,
    max_width: int,
    max_col_height: int,
    stroke_ratio: float = 0.0,
    stroke_scale: float = 1.0,
    font_family: str = "sans",
    font_bold: bool = False,
    font_cache: dict[Any, Any] | None = None,
) -> dict[str, Any]:
    if spans or font_bold or _text_needs_glyph_fallback(text, font_family, max(10, int(base_size)), font_cache):
        sz, cols, col_ws, col_hs, col_gap, total_w, block_h = _fit_vertical_rich_cols(
            draw, text, spans, base_size, min_size, max_width, max_col_height,
            stroke_ratio=stroke_ratio, stroke_scale=stroke_scale, font_family=font_family,
            font_bold=font_bold, font_cache=font_cache,
        )
        return {
            "rich": True, "size": sz, "sw": 0, "cols": cols, "col_ws": col_ws,
            "col_hs": col_hs, "col_gap": col_gap, "width": total_w, "height": block_h,
        }
    font, is_ft, sz, sw, cols, col_hs, col_w, col_gap, total_w, block_h = _fit_vertical_font_and_cols(
        draw, text, base_size, min_size, max_width, max_col_height,
        stroke_ratio=stroke_ratio, stroke_scale=stroke_scale, font_family=font_family, font_cache=font_cache,
    )
    return {
        "rich": False, "font": font, "is_ft": is_ft, "size": sz, "sw": sw, "cols": cols,
        "col_hs": col_hs, "col_w": col_w, "col_gap": col_gap, "width": total_w, "height": block_h,
    }


def _draw_vert_block(
    canvas: Image.Image,
    blk: dict[str, Any],
    block_left: int,
    block_top: int,
    block_w: int,
    block_h: int,
    align: str,
    fill_rgba: tuple[int, int, int, int],
    stroke_rgba: tuple[int, int, int, int],
    shadow_alpha: int = 0,
    shadow_blur: int = 0,
    shadow_offset: tuple[int, int] = (0, 2),
    auto_contrast_stroke: bool = False,
) -> None:
    if blk["rich"]:
        _draw_vertical_rich_cols(
            canvas, blk["cols"], blk["col_ws"], blk["col_hs"], blk["col_gap"],
            block_left, block_top, block_w, block_h, align, fill_rgba, stroke_rgba,
            shadow_alpha=shadow_alpha, shadow_blur=shadow_blur, shadow_offset=shadow_offset,
            auto_contrast_stroke=auto_contrast_stroke,
        )
    else:
        _draw_vertical_cols_with_stroke(
            canvas, blk["cols"], blk["col_hs"], blk["col_w"], blk["col_gap"],
            block_left, block_top, block_w, block_h, blk["font"], blk["is_ft"], blk["sw"],
            align, fill_rgba, stroke_rgba, shadow_alpha=shadow_alpha, shadow_blur=shadow_blur, shadow_offset=shadow_offset,
        )


def _norm_box(
    layer_index: int,
    kind: str,
    style: str,
    left: float,
    top: float,
    width: float,
    height: float,
    canvas_w: int,
    canvas_h: int,
    draggable: bool,
) -> dict[str, Any]:
    cw = max(1, canvas_w)
    ch = max(1, canvas_h)
    nx = max(0.0, min(1.0, left / cw))
    ny = max(0.0, min(1.0, top / ch))
    nw = max(0.0, min(1.0 - nx, width / cw))
    nh = max(0.0, min(1.0 - ny, height / ch))
    return {
        "layerIndex": layer_index,
        "kind": kind,
        "style": style,
        "x": round(nx, 5),
        "y": round(ny, 5),
        "w": round(nw, 5),
        "h": round(nh, 5),
        "draggable": bool(draggable),
    }


def _rich_max_stroke_pad(blk: dict[str, Any], stroke_scale: float, *, vertical: bool = False) -> int:
    if not blk.get("rich"):
        return int(blk.get("sw") or 0)
    if stroke_scale <= 0.001:
        return 0
    if vertical:
        return max(
            (int(it.get("outer_sw", 0)) + int(it.get("synth_dx", 0)) for col in blk["cols"] for it in col),
            default=0,
        )
    return max(
        (int(r.get("outer_sw", 0)) + int(r.get("synth_dx", 0)) for ln in blk["lines"] for _, r in ln["runs"]),
        default=0,
    )


def _draw_redbar(
    canvas: Image.Image,
    cfg: dict[str, Any],
    font_cache: dict[Any, Any],
) -> tuple[int, int, int, int, int, int]:
    w, h = canvas.size
    short = min(w, h)
    draw = ImageDraw.Draw(canvas)
    scale = float(cfg["fontScale"])
    stroke_scale = float(cfg.get("strokeScale", 0.0))
    is_vert = cfg.get("textDir") == "vertical"
    margin = min(max(8, int(round(short * 0.04))), max(0, (short - 4) // 4))

    bg_alpha = _opacity_alpha(float(cfg["bgOpacity"]))
    fill_rgba = _hex_to_rgba(cfg["accentColor"], (220, 38, 38), bg_alpha)
    text_rgba = _hex_to_rgba(cfg["textColor"], (255, 255, 255), 255)
    stroke_rgba = _contrast_stroke_for_text(text_rgba)
    text_spans = cfg.get("textSpans") or None
    font_bold = bool(cfg.get("fontBold", False))

    if is_vert:
        base_size = max(18, int(round(short * 0.056 * scale)))
        min_size = max(10, int(round(short * 0.026)))
        max_pad_x = max(9, int(round(base_size * 0.40)))
        max_pad_y = max(10, int(round(base_size * 0.56)))
        max_text_w = max(20, min(int(w * 0.45), w - margin * 2) - max_pad_x * 2)
        max_text_h = max(24, h - margin * 2 - max_pad_y * 2)

        blk = _fit_vert_block(
            draw, cfg["text"], text_spans, base_size, min_size, max_text_w, max_text_h,
            stroke_ratio=0.06, stroke_scale=stroke_scale, font_family=cfg["fontFamily"],
            font_bold=font_bold, font_cache=font_cache,
        )
        font_size, text_w, total_text_h = blk["size"], blk["width"], blk["height"]
        pad_x = min(max_pad_x, max(8, int(round(font_size * 0.38))))
        pad_y = min(max_pad_y, max(9, int(round(font_size * 0.52))))
        box_w = max(1, min(max(1, w - margin * 2), text_w + pad_x * 2))
        box_h = max(1, min(max(1, h - margin * 2), total_text_h + pad_y * 2))
        left, top = _anchor_pos(w, h, box_w, box_h, margin, margin, float(cfg["posX"]), float(cfg["posY"]))
        radius = max(0, min(max(7, int(round(font_size * 0.28))), box_w // 2, box_h // 2))

        if bg_alpha > 20 and box_w >= 2 and box_h >= 2:
            shadow_a = int(round(92 * (bg_alpha / 255.0)))
            blur_r = max(2, min(10, int(round(short * 0.008))))
            _composite_shadow_patch(
                canvas,
                (left, top, left + box_w, top + box_h),
                blur_radius=blur_r,
                offset=(0, max(2, blur_r // 2)),
                color=(10, 12, 16, shadow_a),
                painter=lambda pd, dx, dy: pd.rounded_rectangle(
                    [left + dx, top + dy, left + box_w - 1 + dx, top + box_h - 1 + dy],
                    radius=radius,
                    fill=(10, 12, 16, shadow_a),
                ),
            )
        _composite_rounded_fill(canvas, (left, top, left + box_w, top + box_h), radius, fill_rgba)
        vert_left = left + ((box_w - text_w) // 2 if text_w > box_w else max(2, (box_w - text_w) // 2))
        _draw_vert_block(
            canvas, blk,
            vert_left,
            top + max(0, (box_h - total_text_h) // 2),
            text_w, total_text_h, cfg["align"], text_rgba, stroke_rgba,
            auto_contrast_stroke=True,
        )
        return (left, top, box_w, box_h, margin, margin)

    base_size = max(18, int(round(short * 0.056 * scale)))
    min_size = max(10, int(round(short * 0.026)))
    max_pad_x = max(10, int(round(base_size * 0.6)))
    max_pad_y = max(7, int(round(base_size * 0.36)))
    max_text_w = max(20, w - margin * 2 - max_pad_x * 2)
    max_text_h = max(20, min(int(h * 0.42), h - margin * 2) - max_pad_y * 2)

    blk = _fit_horiz_block(
        draw, cfg["text"], text_spans, base_size, min_size, max_text_w, max_text_h,
        stroke_ratio=0.06, stroke_scale=stroke_scale, line_gap_ratio=0.24,
        font_family=cfg["fontFamily"], font_bold=font_bold, font_cache=font_cache,
    )
    font_size, text_w, total_text_h = blk["size"], blk["width"], blk["height"]
    pad_x = min(max_pad_x, max(9, int(round(font_size * 0.6))))
    pad_y = min(max_pad_y, max(6, int(round(font_size * 0.36))))

    box_w = max(1, min(max(1, w - margin * 2), text_w + pad_x * 2))
    box_h = max(1, min(max(1, h - margin * 2), total_text_h + pad_y * 2))
    left, top = _anchor_pos(w, h, box_w, box_h, margin, margin, float(cfg["posX"]), float(cfg["posY"]))
    radius = max(0, min(max(7, int(round(font_size * 0.28))), box_w // 2, box_h // 2))

    if bg_alpha > 20 and box_w >= 2 and box_h >= 2:
        shadow_a = int(round(92 * (bg_alpha / 255.0)))
        blur_r = max(2, min(10, int(round(short * 0.008))))
        _composite_shadow_patch(
            canvas,
            (left, top, left + box_w, top + box_h),
            blur_radius=blur_r,
            offset=(0, max(2, blur_r // 2)),
            color=(10, 12, 16, shadow_a),
            painter=lambda pd, dx, dy: pd.rounded_rectangle(
                [left + dx, top + dy, left + box_w - 1 + dx, top + box_h - 1 + dy],
                radius=radius,
                fill=(10, 12, 16, shadow_a),
            ),
        )
    _composite_rounded_fill(canvas, (left, top, left + box_w, top + box_h), radius, fill_rgba)

    eff_pad_x = min(pad_x, max(0, (box_w - 1) // 2))
    inner_w = max(1, box_w - eff_pad_x * 2)
    cur_y = max(top + 2, top + (box_h - total_text_h) // 2)
    _draw_horiz_block(canvas, blk, left + eff_pad_x, inner_w, cur_y, cfg["align"], text_rgba, stroke_rgba, auto_contrast_stroke=True)

    return (left, top, box_w, box_h, margin, margin)


def _draw_topstroke(
    canvas: Image.Image,
    cfg: dict[str, Any],
    font_cache: dict[Any, Any],
) -> tuple[int, int, int, int, int, int]:
    w, h = canvas.size
    short = min(w, h)
    draw = ImageDraw.Draw(canvas)
    scale = float(cfg["fontScale"])
    stroke_scale = float(cfg.get("strokeScale", 1.0))
    is_vert = cfg.get("textDir") == "vertical"
    margin = min(max(8, int(round(short * 0.036))), max(0, (short - 4) // 4))

    fill_rgba = _hex_to_rgba(cfg["textColor"], (255, 255, 255), 255)
    stroke_rgba = _hex_to_rgba(cfg["accentColor"], (10, 12, 16), 255)
    shadow_a = int(round(125 * max(0.35, float(cfg["bgOpacity"]))))
    blur_r = max(2, min(8, int(round(short * 0.006))))
    text_spans = cfg.get("textSpans") or None
    font_bold = bool(cfg.get("fontBold", False))

    if is_vert:
        base_size = max(20, int(round(short * 0.068 * scale)))
        min_size = max(11, int(round(short * 0.028)))
        max_text_w = max(24, min(int(w * 0.48), w - margin * 2) - 8)
        max_text_h = max(24, h - margin * 2 - 12)
        blk = _fit_vert_block(
            draw, cfg["text"], text_spans, base_size, min_size, max_text_w, max_text_h,
            stroke_ratio=0.09, stroke_scale=stroke_scale, font_family=cfg["fontFamily"],
            font_bold=font_bold, font_cache=font_cache,
        )
        stroke_pad = _rich_max_stroke_pad(blk, stroke_scale, vertical=True)
        text_w, total_h = blk["width"], blk["height"]
        pad_x = max(2, stroke_pad + 2) if stroke_pad > 0 else 2
        pad_y = max(2, stroke_pad + 2) if stroke_pad > 0 else 2
        box_w = max(1, min(max(1, w - margin * 2), text_w + pad_x * 2))
        box_h = max(1, min(max(1, h - margin * 2), total_h + pad_y * 2))
        left, top = _anchor_pos(w, h, box_w, box_h, margin, margin, float(cfg["posX"]), float(cfg["posY"]))
        vert_left = left + ((box_w - text_w) // 2 if text_w > box_w else max(1, (box_w - text_w) // 2))
        _draw_vert_block(
            canvas, blk,
            vert_left,
            top + max(0, (box_h - total_h) // 2),
            text_w, total_h, cfg["align"], fill_rgba, stroke_rgba,
            shadow_alpha=shadow_a, shadow_blur=blur_r, shadow_offset=(0, max(1, blur_r // 2)),
        )
        return (left, top, box_w, box_h, margin, margin)

    base_size = max(20, int(round(short * 0.068 * scale)))
    min_size = max(11, int(round(short * 0.028)))
    max_text_w = max(24, w - margin * 2 - 12)
    max_text_h = max(24, min(int(h * 0.40), h - margin * 2) - 8)

    blk = _fit_horiz_block(
        draw, cfg["text"], text_spans, base_size, min_size, max_text_w, max_text_h,
        stroke_ratio=0.09, stroke_scale=stroke_scale, line_gap_ratio=0.22,
        font_family=cfg["fontFamily"], font_bold=font_bold, font_cache=font_cache,
    )
    stroke_pad = _rich_max_stroke_pad(blk, stroke_scale, vertical=False)
    text_w, total_h = blk["width"], blk["height"]
    pad_x = max(2, stroke_pad + 2) if stroke_pad > 0 else 2
    pad_y = max(1, stroke_pad) if stroke_pad > 0 else 1
    box_w = max(1, min(max(1, w - margin * 2), text_w + pad_x * 2))
    box_h = max(1, min(max(1, h - margin * 2), total_h + pad_y * 2))
    left, top = _anchor_pos(w, h, box_w, box_h, margin, margin, float(cfg["posX"]), float(cfg["posY"]))

    eff_pad_x = min(pad_x, max(0, (box_w - 1) // 2))
    _draw_horiz_block(
        canvas, blk, left + eff_pad_x, max(1, box_w - eff_pad_x * 2),
        top + max(1, (box_h - total_h) // 2), cfg["align"], fill_rgba, stroke_rgba,
        shadow_alpha=shadow_a, shadow_blur=blur_r, shadow_offset=(0, max(1, blur_r // 2)),
    )
    return (left, top, box_w, box_h, margin, margin)


def _draw_bottom_sub(
    canvas: Image.Image,
    cfg: dict[str, Any],
    font_cache: dict[Any, Any],
) -> tuple[int, int, int, int, int, int]:
    w, h = canvas.size
    short = min(w, h)
    draw = ImageDraw.Draw(canvas)
    scale = float(cfg["fontScale"])
    stroke_scale = float(cfg.get("strokeScale", 1.0))
    is_vert = cfg.get("textDir") == "vertical"
    margin = min(max(8, int(round(short * 0.036))), max(0, (short - 4) // 4))
    has_bg = float(cfg["bgOpacity"]) > 0.01
    has_sub = bool(cfg.get("subText"))
    main_fill = _hex_to_rgba(cfg["textColor"], (250, 204, 21), 255)
    sub_fill = (248, 250, 252, 248)
    stroke_rgba = (10, 12, 16, 255)
    blur_t = max(2, min(7, int(round(short * 0.005))))
    shadow_t = 90 if has_bg else 145
    bg_alpha = _opacity_alpha(float(cfg["bgOpacity"]))
    text_spans = cfg.get("textSpans") or None
    sub_spans = cfg.get("subTextSpans") or None
    font_bold = bool(cfg.get("fontBold", False))

    if is_vert:
        pad_x = max(9, int(round(short * 0.018))) if has_bg else max(5, int(round(short * 0.008)))
        pad_y = max(10, int(round(short * 0.022))) if has_bg else max(5, int(round(short * 0.010)))
        max_col_h = max(24, h - margin * 2 - pad_y * 2)
        base_size = max(18, int(round(short * 0.056 * scale)))
        min_size = max(11, int(round(short * 0.026)))
        main_max_w = max(24, int(w * (0.30 if has_sub else 0.42)))

        m_blk = _fit_vert_block(
            draw, cfg["text"], text_spans, base_size, min_size, main_max_w, max_col_h,
            stroke_ratio=0.075, stroke_scale=stroke_scale, font_family=cfg["fontFamily"],
            font_bold=font_bold, font_cache=font_cache,
        )
        m_size, m_tw, m_th = m_blk["size"], m_blk["width"], m_blk["height"]
        s_blk = None
        sub_block_gap = 0
        if has_sub:
            sub_base = max(12, int(round(m_size * 0.66)))
            sub_min = max(10, int(round(short * 0.020)))
            s_max_w = max(20, int(w * 0.22))
            s_blk = _fit_vert_block(
                draw, cfg["subText"], sub_spans, sub_base, sub_min, s_max_w, max_col_h,
                stroke_ratio=0.065, stroke_scale=stroke_scale, font_family=cfg["fontFamily"],
                font_bold=font_bold, font_cache=font_cache,
            )
            sub_block_gap = max(5, int(round(m_size * 0.24)))

        content_w = m_tw + (sub_block_gap + s_blk["width"] if s_blk else 0)
        content_h = max(m_th, s_blk["height"] if s_blk else 0)
        box_w = max(1, min(max(1, w - margin * 2), content_w + pad_x * 2))
        box_h = max(1, min(max(1, h - margin * 2), content_h + pad_y * 2))
        left, top = _anchor_pos(w, h, box_w, box_h, margin, margin, float(cfg["posX"]), float(cfg["posY"]))

        if bg_alpha > 2:
            bg_rgba = _hex_to_rgba(cfg["accentColor"], (12, 14, 18), bg_alpha)
            radius = max(0, min(max(7, int(round(m_size * 0.28))), box_w // 2, box_h // 2))
            if box_w >= 2 and box_h >= 2:
                blur_r = max(2, min(8, int(round(short * 0.006))))
                shadow_a = int(round(88 * (bg_alpha / 255.0)))
                _composite_shadow_patch(
                    canvas,
                    (left, top, left + box_w, top + box_h),
                    blur_radius=blur_r,
                    offset=(0, 2),
                    color=(0, 0, 0, shadow_a),
                    painter=lambda pd, dx, dy: pd.rounded_rectangle(
                        [left + dx, top + dy, left + box_w - 1 + dx, top + box_h - 1 + dy],
                        radius=radius,
                        fill=(0, 0, 0, shadow_a),
                    ),
                )
            _composite_rounded_fill(canvas, (left, top, left + box_w, top + box_h), radius, bg_rgba)

        inner_top = top + max(0, (box_h - content_h) // 2)
        if content_w <= box_w:
            inner_left = left + max(1, (box_w - content_w) // 2) if (box_w - content_w) >= 2 else left + (box_w - content_w) // 2
            main_left = inner_left + (s_blk["width"] + sub_block_gap if s_blk else 0)
            sub_left = inner_left
        else:
            main_left = left + (box_w - m_tw) // 2
            sub_left = main_left - sub_block_gap - s_blk["width"] if s_blk else left
        _draw_vert_block(
            canvas, m_blk, main_left, inner_top, m_tw, content_h, cfg["align"],
            main_fill, stroke_rgba, shadow_alpha=shadow_t, shadow_blur=blur_t, shadow_offset=(0, 2),
        )
        if s_blk is not None:
            _draw_vert_block(
                canvas, s_blk, sub_left, inner_top, s_blk["width"], content_h, cfg["align"],
                sub_fill, stroke_rgba, shadow_alpha=shadow_t, shadow_blur=max(1, blur_t - 1), shadow_offset=(0, 1),
            )
        return (left, top, box_w, box_h, margin, margin)

    pad_x = max(10, int(round(short * 0.022))) if has_bg else max(6, int(round(short * 0.01)))
    pad_y = max(6, int(round(short * 0.013))) if has_bg else max(4, int(round(short * 0.006)))
    max_text_w = max(24, w - margin * 2 - pad_x * 2)
    main_budget_ratio = 0.25 if has_sub else 0.36
    base_size = max(18, int(round(short * 0.056 * scale)))
    min_size = max(11, int(round(short * 0.026)))

    m_blk = _fit_horiz_block(
        draw, cfg["text"], text_spans, base_size, min_size, max_text_w, max(20, int(h * main_budget_ratio)),
        stroke_ratio=0.075, stroke_scale=stroke_scale, line_gap_ratio=0.18,
        font_family=cfg["fontFamily"], font_bold=font_bold, font_cache=font_cache,
    )
    m_size, m_w, m_total_h = m_blk["size"], m_blk["width"], m_blk["height"]

    s_blk_h = None
    sub_block_gap = 0
    if has_sub:
        sub_base = max(12, int(round(m_size * 0.66)))
        sub_min = max(10, int(round(short * 0.020)))
        sub_max_h = max(16, int(h * 0.16))
        s_blk_h = _fit_horiz_block(
            draw, cfg["subText"], sub_spans, sub_base, sub_min, max_text_w, sub_max_h,
            stroke_ratio=0.065, stroke_scale=stroke_scale, line_gap_ratio=0.16,
            font_family=cfg["fontFamily"], font_bold=font_bold, font_cache=font_cache,
        )
        sub_block_gap = max(3, int(round(m_size * 0.18)))

    content_w = max(m_w, s_blk_h["width"] if s_blk_h else 0)
    content_h = m_total_h + (sub_block_gap + s_blk_h["height"] if s_blk_h else 0)
    box_w = max(1, min(max(1, w - margin * 2), content_w + pad_x * 2))
    box_h = max(1, min(max(1, h - margin * 2), content_h + pad_y * 2))
    left, top = _anchor_pos(w, h, box_w, box_h, margin, margin, float(cfg["posX"]), float(cfg["posY"]))

    if bg_alpha > 2:
        bg_rgba = _hex_to_rgba(cfg["accentColor"], (12, 14, 18), bg_alpha)
        radius = max(0, min(max(7, int(round(m_size * 0.28))), box_w // 2, box_h // 2))
        if box_w >= 2 and box_h >= 2:
            blur_r = max(2, min(8, int(round(short * 0.006))))
            shadow_a = int(round(88 * (bg_alpha / 255.0)))
            _composite_shadow_patch(
                canvas,
                (left, top, left + box_w, top + box_h),
                blur_radius=blur_r,
                offset=(0, 2),
                color=(0, 0, 0, shadow_a),
                painter=lambda pd, dx, dy: pd.rounded_rectangle(
                    [left + dx, top + dy, left + box_w - 1 + dx, top + box_h - 1 + dy],
                    radius=radius,
                    fill=(0, 0, 0, shadow_a),
                ),
            )
        _composite_rounded_fill(canvas, (left, top, left + box_w, top + box_h), radius, bg_rgba)

    eff_pad_x = min(pad_x, max(0, (box_w - 1) // 2))
    inner_left = left + eff_pad_x
    inner_w = max(1, box_w - eff_pad_x * 2)
    start_y = top + max(1, (box_h - content_h) // 2)
    _draw_horiz_block(
        canvas, m_blk, inner_left, inner_w, start_y, cfg["align"],
        main_fill, stroke_rgba, shadow_alpha=shadow_t, shadow_blur=blur_t, shadow_offset=(0, 2),
    )
    if s_blk_h is not None:
        _draw_horiz_block(
            canvas, s_blk_h, inner_left, inner_w, start_y + m_total_h + sub_block_gap, cfg["align"],
            sub_fill, stroke_rgba, shadow_alpha=shadow_t, shadow_blur=max(1, blur_t - 1), shadow_offset=(0, 1),
        )

    return (left, top, box_w, box_h, margin, margin)


def _draw_bubble(
    canvas: Image.Image,
    cfg: dict[str, Any],
    font_cache: dict[Any, Any],
) -> tuple[int, int, int, int, int, int]:
    w, h = canvas.size
    short = min(w, h)
    draw = ImageDraw.Draw(canvas)
    scale = float(cfg["fontScale"])
    stroke_scale = float(cfg.get("strokeScale", 1.0))
    is_vert = cfg.get("textDir") == "vertical"
    tail_dir = str(cfg.get("tailDir") or "down-left")
    has_tail = tail_dir != "none"

    margin = min(max(8, int(round(short * 0.036))), max(0, (short - 4) // 4))
    border_w = 0 if stroke_scale <= 0.001 else max(1, min(10, int(round(max(2.0, short * 0.0045) * stroke_scale))))
    base_size = max(17, int(round(short * 0.050 * scale)))
    min_size = max(10, int(round(short * 0.025)))
    if h < 32 or w < 24:
        has_tail = False
    tail_est = int(round(base_size * 0.56)) if has_tail else 0

    text_spans = cfg.get("textSpans") or None
    font_bold = bool(cfg.get("fontBold", False))
    if is_vert:
        max_pad_x = max(10, int(round(base_size * 0.50)))
        max_pad_y = max(12, int(round(base_size * 0.66)))
        max_text_w = max(22, min(int(w * 0.48), w - margin * 2) - max_pad_x * 2)
        max_text_h = max(24, min(int(h * 0.72), h - margin * 2 - tail_est) - max_pad_y * 2)
        vert_blk = _fit_vert_block(
            draw, cfg["text"], text_spans, base_size, min_size, max_text_w, max_text_h,
            stroke_ratio=0.0, stroke_scale=0.0, font_family=cfg["fontFamily"],
            font_bold=font_bold, font_cache=font_cache,
        )
        font_size, text_w, total_text_h = vert_blk["size"], vert_blk["width"], vert_blk["height"]
        pad_x = min(max_pad_x, max(9, int(round(font_size * 0.50))))
        pad_y = min(max_pad_y, max(10, int(round(font_size * 0.64))))
        horiz_blk = None
    else:
        max_pad_x = max(12, int(round(base_size * 0.72)))
        max_pad_y = max(9, int(round(base_size * 0.46)))
        max_text_w = max(24, min(int(w * 0.84), w - margin * 2) - max_pad_x * 2)
        max_text_h = max(20, min(int(h * 0.38), h - margin * 2 - tail_est) - max_pad_y * 2)
        horiz_blk = _fit_horiz_block(
            draw, cfg["text"], text_spans, base_size, min_size, max_text_w, max_text_h,
            stroke_ratio=0.0, stroke_scale=0.0, line_gap_ratio=0.22,
            font_family=cfg["fontFamily"], font_bold=font_bold, font_cache=font_cache,
        )
        font_size, text_w, total_text_h = horiz_blk["size"], horiz_blk["width"], horiz_blk["height"]
        pad_x = min(max_pad_x, max(10, int(round(font_size * 0.72))))
        pad_y = min(max_pad_y, max(8, int(round(font_size * 0.44))))
        vert_blk = None

    tail_h = max(9, min(int(round(font_size * 0.58)), max(9, h // 9))) if has_tail else 0
    min_body_w = max(44, int(round(tail_h * 2.4 + pad_x))) if has_tail else 36
    body_w = max(1, min(max(1, w - margin * 2), max(min_body_w, text_w + pad_x * 2)))
    body_h = max(1, min(max(1, h - margin * 2 - tail_h), total_text_h + pad_y * 2))
    if has_tail and (body_w < 16 or body_h < 12):
        has_tail = False
        tail_h = 0
    box_w = body_w
    box_h = body_h + tail_h

    left, top = _anchor_pos(w, h, box_w, box_h, margin, margin, float(cfg["posX"]), float(cfg["posY"]))
    body_top = top + tail_h if tail_dir.startswith("up-") else top
    radius = max(0, min(max(10, int(round(font_size * 0.56))), body_h // 2, body_w // 2))

    bg_alpha = _opacity_alpha(float(cfg["bgOpacity"]))
    fill_rgba = _hex_to_rgba(cfg["accentColor"], (255, 255, 255), bg_alpha)
    ink_rgba = (24, 24, 27, 255)
    text_rgba = _hex_to_rgba(cfg["textColor"], (24, 24, 27), 255)

    def _build_tail(ox: float, oy: float, bw: float, bh: float, th: float, btop: float, bbot: float):
        half_span = max(th * 0.42, min(bw * 0.12, th * 0.65))
        if tail_dir.endswith("left"):
            base_cx = max(radius + half_span * 0.5, min(bw * 0.30, bw - radius - half_span * 0.6))
            tip_x = max(2.0, base_cx - th * 0.52)
        else:
            base_cx = min(bw - radius - half_span * 0.5, max(bw * 0.70, radius + half_span * 0.6))
            tip_x = min(bw - 2.0, base_cx + th * 0.52)
        p_a = (ox + max(4.0, base_cx - half_span * 0.75), 0.0)
        p_b = (ox + min(bw - 4.0, base_cx + half_span * 0.75), 0.0)
        if tail_dir.startswith("down-"):
            tip = (ox + tip_x, oy + bbot + th)
            p_a = (p_a[0], oy + bbot - 1.5)
            p_b = (p_b[0], oy + bbot - 1.5)
        else:
            tip = (ox + tip_x, oy + btop - th)
            p_a = (p_a[0], oy + btop + 1.5)
            p_b = (p_b[0], oy + btop + 1.5)
        return p_a, tip, p_b

    ss = 1 if box_w * box_h > 2_000_000 else 2
    pad_ss = border_w + 4
    patch_w = (box_w + pad_ss * 2) * ss
    patch_h = (box_h + pad_ss * 2) * ss
    fill_mask = Image.new("L", (patch_w, patch_h), 0)
    fdraw = ImageDraw.Draw(fill_mask)
    stroke_mask = Image.new("L", (patch_w, patch_h), 0) if border_w > 0 else None
    kdraw = ImageDraw.Draw(stroke_mask) if stroke_mask is not None else None

    sb_x0 = pad_ss * ss
    sb_y0 = (pad_ss + (tail_h if tail_dir.startswith("up-") else 0)) * ss
    sb_x1 = sb_x0 + body_w * ss
    sb_y1 = sb_y0 + body_h * ss
    s_rad = radius * ss
    s_bw = border_w * ss

    fdraw.rounded_rectangle([sb_x0, sb_y0, sb_x1, sb_y1], radius=s_rad, fill=255)
    if kdraw is not None:
        kdraw.rounded_rectangle([sb_x0, sb_y0, sb_x1, sb_y1], radius=s_rad, outline=255, width=s_bw)

    if has_tail:
        local_btop = tail_h if tail_dir.startswith("up-") else 0
        local_bbot = local_btop + body_h
        pa, tip, pb = _build_tail(
            pad_ss * ss,
            pad_ss * ss,
            body_w * ss,
            body_h * ss,
            tail_h * ss,
            local_btop * ss,
            local_bbot * ss,
        )
        overlap = max(2, s_bw + 2)
        if tail_dir.startswith("down-"):
            inner_poly = [(pa[0], pa[1] - overlap), tip, (pb[0], pb[1] - overlap)]
            edge_a = (pa[0], sb_y1 - s_bw * 0.45)
            edge_b = (pb[0], sb_y1 - s_bw * 0.45)
            erase_poly = [
                (pa[0] + s_bw * 0.4, pa[1] - overlap),
                (tip[0], tip[1] - s_bw * 0.5),
                (pb[0] - s_bw * 0.4, pb[1] - overlap),
            ]
        else:
            inner_poly = [(pa[0], pa[1] + overlap), tip, (pb[0], pb[1] + overlap)]
            edge_a = (pa[0], sb_y0 + s_bw * 0.45)
            edge_b = (pb[0], sb_y0 + s_bw * 0.45)
            erase_poly = [
                (pa[0] + s_bw * 0.4, pa[1] + overlap),
                (tip[0], tip[1] + s_bw * 0.5),
                (pb[0] - s_bw * 0.4, pb[1] + overlap),
            ]
        fdraw.polygon(inner_poly, fill=255)
        if kdraw is not None:
            kdraw.polygon(erase_poly, fill=0)
            kdraw.line([edge_a, tip, edge_b], fill=255, width=s_bw, joint="curve")
            cap_r = s_bw * 0.42
            kdraw.ellipse([tip[0] - cap_r, tip[1] - cap_r, tip[0] + cap_r, tip[1] + cap_r], fill=255)

    shape = Image.new("RGBA", (patch_w, patch_h), (0, 0, 0, 0))
    shape.paste(fill_rgba, (0, 0), fill_mask)
    if stroke_mask is not None:
        ink_layer = Image.new("RGBA", (patch_w, patch_h), ink_rgba)
        ink_layer.putalpha(stroke_mask)
        shape.alpha_composite(ink_layer)

    smooth = (
        shape
        if ss == 1
        else shape.resize((box_w + pad_ss * 2, box_h + pad_ss * 2), Image.Resampling.LANCZOS)
    )

    if bg_alpha > 15:
        shadow_a = int(round(78 * (bg_alpha / 255.0)))
        blur_r = max(2, min(9, int(round(short * 0.008))))
        alpha_mask = smooth.getchannel("A")
        sh_src = Image.new("RGBA", smooth.size, (15, 18, 24, 0))
        sh_src.putalpha(alpha_mask.point(lambda p: int(p * (shadow_a / 255.0))))
        sh_pad = blur_r * 3 + 2
        sh_big = Image.new("RGBA", (smooth.width + sh_pad * 2, smooth.height + sh_pad * 2), (0, 0, 0, 0))
        sh_big.paste(sh_src, (sh_pad, sh_pad))
        sh_big = sh_big.filter(ImageFilter.GaussianBlur(radius=blur_r))
        ox = left - pad_ss - sh_pad
        oy = top - pad_ss - sh_pad + max(2, blur_r // 2)
        _safe_alpha_composite(canvas, sh_big, ox, oy)

    _safe_alpha_composite(canvas, smooth, left - pad_ss, top - pad_ss)

    if vert_blk is not None:
        vert_left = left + ((body_w - text_w) // 2 if text_w > body_w else max(2, (body_w - text_w) // 2))
        _draw_vert_block(
            canvas, vert_blk,
            vert_left,
            body_top + max(0, (body_h - total_text_h) // 2),
            text_w, total_text_h, cfg["align"], text_rgba, ink_rgba,
        )
    elif horiz_blk is not None:
        eff_pad_x = min(pad_x, max(0, (body_w - 1) // 2))
        _draw_horiz_block(
            canvas, horiz_blk,
            left + eff_pad_x, max(1, body_w - eff_pad_x * 2),
            max(body_top + 2, body_top + (body_h - total_text_h) // 2),
            cfg["align"], text_rgba, ink_rgba,
        )

    return (left, top, box_w, box_h, margin, margin)


def _draw_burst(
    canvas: Image.Image,
    cfg: dict[str, Any],
    font_cache: dict[Any, Any],
) -> tuple[int, int, int, int, int, int]:
    """Draw a 2x-supersampled comic starburst callout guaranteed not to pierce its text."""
    w, h = canvas.size
    short = min(w, h)
    draw = ImageDraw.Draw(canvas)
    scale = float(cfg["fontScale"])
    stroke_scale = float(cfg.get("strokeScale", 1.0))
    is_vert = cfg.get("textDir") == "vertical"

    margin = min(max(6, int(round(short * 0.03))), max(0, (short - 4) // 4))
    border_w = 0 if stroke_scale <= 0.001 else max(1, min(10, int(round(max(2.0, short * 0.0048) * stroke_scale))))
    max_outer_w = max(1, w - margin * 2)
    max_outer_h = max(1, h - margin * 2)

    text_spans = cfg.get("textSpans") or None
    font_bold = bool(cfg.get("fontBold", False))
    if is_vert:
        base_size = max(16, int(round(short * 0.048 * scale)))
        min_size = max(10, int(round(short * 0.022)))
        max_tw = max(20, int(max_outer_w * 0.42))
        max_th = max(24, int(max_outer_h * 0.56))
        vert_blk = _fit_vert_block(
            draw, cfg["text"], text_spans, base_size, min_size, max_tw, max_th,
            stroke_ratio=0.0, stroke_scale=0.0, font_family=cfg["fontFamily"],
            font_bold=font_bold, font_cache=font_cache,
        )
        font_size, text_w, total_text_h = vert_blk["size"], vert_blk["width"], vert_blk["height"]
        horiz_blk = None
    else:
        base_size = max(16, int(round(short * 0.050 * scale)))
        min_size = max(10, int(round(short * 0.022)))
        max_tw = max(24, int(max_outer_w * 0.56))
        max_th = max(20, int(max_outer_h * 0.46))
        horiz_blk = _fit_horiz_block(
            draw, cfg["text"], text_spans, base_size, min_size, max_tw, max_th,
            stroke_ratio=0.0, stroke_scale=0.0, line_gap_ratio=0.18,
            font_family=cfg["fontFamily"], font_bold=font_bold, font_cache=font_cache,
        )
        font_size, text_w, total_text_h = horiz_blk["size"], horiz_blk["width"], horiz_blk["height"]
        vert_blk = None

    # Safe inner rectangle around the text that NO valley vertex is allowed to cross
    safe_pad_x = max(8.0, font_size * 0.52)
    safe_pad_y = max(7.0, font_size * 0.44)
    rx_safe = max(16.0, text_w * 0.5 + safe_pad_x)
    ry_safe = max(14.0, total_text_h * 0.5 + safe_pad_y)

    num_spikes = len(_BURST_SPIKE_SCALES)
    step = (2.0 * math.pi) / num_spikes
    rel_pts: list[tuple[float, float]] = []
    for i in range(num_spikes):
        # Outer spike peak
        ang_p = i * step + _BURST_ANGLE_OFFSETS[i]
        upx, upy = math.cos(ang_p), math.sin(ang_p)
        d_rect_p = min(
            rx_safe / abs(upx) if abs(upx) > 1e-6 else float("inf"),
            ry_safe / abs(upy) if abs(upy) > 1e-6 else float("inf"),
        )
        r_ell_p = (rx_safe * ry_safe) / math.hypot(ry_safe * upx, rx_safe * upy)
        r_base_p = max(r_ell_p * 1.16, d_rect_p * 1.10)
        r_peak = r_base_p * _BURST_SPIKE_SCALES[i]
        rel_pts.append((upx * r_peak, upy * r_peak))

        # Inner valley (strictly outside the safe rectangle!)
        ang_v = (i + 0.5) * step + _BURST_ANGLE_OFFSETS[(i + 7) % num_spikes] * 0.5
        uvx, uvy = math.cos(ang_v), math.sin(ang_v)
        d_rect_v = min(
            rx_safe / abs(uvx) if abs(uvx) > 1e-6 else float("inf"),
            ry_safe / abs(uvy) if abs(uvy) > 1e-6 else float("inf"),
        )
        r_ell_v = (rx_safe * ry_safe) / math.hypot(ry_safe * uvx, rx_safe * uvy)
        r_valley = max(r_ell_v * 1.12, d_rect_v * 1.08)
        rel_pts.append((uvx * r_valley, uvy * r_valley))

    # Clamp spike tips smoothly if an extreme aspect ratio pushes past outer canvas budget
    min_rx = min(p[0] for p in rel_pts)
    max_rx = max(p[0] for p in rel_pts)
    min_ry = min(p[1] for p in rel_pts)
    max_ry = max(p[1] for p in rel_pts)
    span_w = max(1.0, max_rx - min_rx)
    span_h = max(1.0, max_ry - min_ry)
    fit_x = min(1.0, max(1.0, max_outer_w - border_w * 2) / span_w)
    fit_y = min(1.0, max(1.0, max_outer_h - border_w * 2) / span_h)
    fit_s = min(fit_x, fit_y)
    if fit_s < 1.0:
        # Gently compress spike protrusion while keeping valleys outside text box
        def _clamp_pt(px: float, py: float) -> tuple[float, float]:
            ang = math.atan2(py, px)
            ux, uy = math.cos(ang), math.sin(ang)
            d_rect = min(
                (rx_safe * 0.92) / abs(ux) if abs(ux) > 1e-6 else float("inf"),
                (ry_safe * 0.92) / abs(uy) if abs(uy) > 1e-6 else float("inf"),
            )
            r_cur = math.hypot(px, py)
            r_new = max(min(r_cur, d_rect), r_cur * fit_s)
            return (ux * r_new, uy * r_new)

        rel_pts = [_clamp_pt(px, py) for px, py in rel_pts]
        min_rx = min(p[0] for p in rel_pts)
        max_rx = max(p[0] for p in rel_pts)
        min_ry = min(p[1] for p in rel_pts)
        max_ry = max(p[1] for p in rel_pts)

    min_box_w = min(36, max_outer_w)
    min_box_h = min(36, max_outer_h)
    box_w = max(1, min(max_outer_w, max(min_box_w, int(math.ceil(max_rx - min_rx)) + border_w * 2)))
    box_h = max(1, min(max_outer_h, max(min_box_h, int(math.ceil(max_ry - min_ry)) + border_w * 2)))
    left, top = _anchor_pos(w, h, box_w, box_h, margin, margin, float(cfg["posX"]), float(cfg["posY"]))

    # Center of the safe text cavity inside the polygon bounding box
    cx_local = (box_w * 0.5) - (min_rx + max_rx) * 0.5
    cy_local = (box_h * 0.5) - (min_ry + max_ry) * 0.5

    bg_alpha = _opacity_alpha(float(cfg["bgOpacity"]))
    fill_rgba = _hex_to_rgba(cfg["accentColor"], (250, 204, 21), bg_alpha)
    ink_rgba = (24, 24, 27, 255)
    text_rgba = _hex_to_rgba(cfg["textColor"], (24, 24, 27), 255)

    ss = 1 if box_w * box_h > 2_000_000 else 2
    pad_ss = border_w + 4
    patch_w = (box_w + pad_ss * 2) * ss
    patch_h = (box_h + pad_ss * 2) * ss
    poly_ss = [((pad_ss + cx_local + px) * ss, (pad_ss + cy_local + py) * ss) for px, py in rel_pts]

    fill_mask = Image.new("L", (patch_w, patch_h), 0)
    ImageDraw.Draw(fill_mask).polygon(poly_ss, fill=255)

    shape = Image.new("RGBA", (patch_w, patch_h), (0, 0, 0, 0))
    shape.paste(fill_rgba, (0, 0), fill_mask)

    if border_w > 0:
        stroke_mask = Image.new("L", (patch_w, patch_h), 0)
        kdraw = ImageDraw.Draw(stroke_mask)
        s_bw = border_w * ss
        kdraw.line(poly_ss + [poly_ss[0]], fill=255, width=s_bw, joint="curve")
        # Crisp circular joint caps keep sharp spike peaks solid without flat notches
        cap_r = s_bw * 0.44
        for vx, vy in poly_ss:
            kdraw.ellipse([vx - cap_r, vy - cap_r, vx + cap_r, vy + cap_r], fill=255)
        ink_layer = Image.new("RGBA", (patch_w, patch_h), ink_rgba)
        ink_layer.putalpha(stroke_mask)
        shape.alpha_composite(ink_layer)

    smooth = (
        shape
        if ss == 1
        else shape.resize((box_w + pad_ss * 2, box_h + pad_ss * 2), Image.Resampling.LANCZOS)
    )

    if bg_alpha > 15:
        shadow_a = int(round(82 * (bg_alpha / 255.0)))
        blur_r = max(2, min(9, int(round(short * 0.008))))
        alpha_mask = smooth.getchannel("A")
        sh_src = Image.new("RGBA", smooth.size, (15, 18, 24, 0))
        sh_src.putalpha(alpha_mask.point(lambda p: int(p * (shadow_a / 255.0))))
        sh_pad = blur_r * 3 + 2
        sh_big = Image.new("RGBA", (smooth.width + sh_pad * 2, smooth.height + sh_pad * 2), (0, 0, 0, 0))
        sh_big.paste(sh_src, (sh_pad, sh_pad))
        sh_big = sh_big.filter(ImageFilter.GaussianBlur(radius=blur_r))
        ox = left - pad_ss - sh_pad + 1
        oy = top - pad_ss - sh_pad + max(2, blur_r // 2)
        _safe_alpha_composite(canvas, sh_big, ox, oy)

    _safe_alpha_composite(canvas, smooth, left - pad_ss, top - pad_ss)

    text_cx = int(round(left + cx_local))
    text_cy = int(round(top + cy_local))
    if vert_blk is not None:
        _draw_vert_block(
            canvas, vert_blk, text_cx - text_w // 2, text_cy - total_text_h // 2,
            text_w, total_text_h, cfg["align"], text_rgba, ink_rgba,
        )
    elif horiz_blk is not None:
        _draw_horiz_block(
            canvas, horiz_blk, text_cx - text_w // 2, text_w,
            text_cy - total_text_h // 2, cfg["align"], text_rgba, ink_rgba,
        )

    return (left, top, box_w, box_h, margin, margin)


def _draw_overlay_layer(
    canvas: Image.Image,
    cfg: dict[str, Any],
    font_cache: dict[Any, Any],
) -> tuple[int, int, int, int, int, int]:
    style = cfg["style"]
    if style == "redbar":
        return _draw_redbar(canvas, cfg, font_cache)
    if style == "topstroke":
        return _draw_topstroke(canvas, cfg, font_cache)
    if style == "bottom_sub":
        return _draw_bottom_sub(canvas, cfg, font_cache)
    if style == "bubble":
        return _draw_bubble(canvas, cfg, font_cache)
    if style == "burst":
        return _draw_burst(canvas, cfg, font_cache)
    raise ValueError(f"不支持的浮层配字样式：{style}")


def _draw_whitebar(
    im: Image.Image,
    cfg: dict[str, Any],
    font_cache: dict[Any, Any],
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    w, h = im.size
    short = min(w, h)
    draw = ImageDraw.Draw(im)
    scale = float(cfg["fontScale"])
    stroke_scale = float(cfg.get("strokeScale", 0.0))
    frame_mode = str(cfg.get("frameMode") or "append")
    pad_x = max(12, int(round(w * 0.06)))
    base_size = max(18, int(round(short * 0.054 * scale)))
    min_size = max(11, int(round(short * 0.028)))
    max_text_w = max(24, w - pad_x * 2)
    font_bold = bool(cfg.get("fontBold", False))

    if frame_mode == "overlay":
        bar_h_cap = min(h, max(24, int(round(h * 0.40))))
        est_pad_y = (
            min(max(12, int(round(base_size * 0.56))), max(2, (bar_h_cap - min_size) // 2))
            if bar_h_cap > min_size
            else 0
        )
        max_text_h = max(min_size, min(max(28, int(h * 0.30)), max(10, bar_h_cap - est_pad_y * 2)))
    else:
        bar_h_cap = 0
        max_text_h = max(28, int(h * 0.36))

    blk = _fit_horiz_block(
        draw, cfg["text"], cfg.get("textSpans") or None, base_size, min_size, max_text_w, max_text_h,
        stroke_ratio=0.06, stroke_scale=stroke_scale, line_gap_ratio=0.26,
        font_family=cfg["fontFamily"], font_bold=font_bold, font_cache=font_cache,
    )
    font_size, total_text_h = blk["size"], blk["height"]
    pad_y = max(12, int(round(font_size * 0.56)))
    bar_h = total_text_h + pad_y * 2

    if frame_mode == "overlay" and bar_h > bar_h_cap:
        eff_pad_y = min(pad_y, max(2, (bar_h_cap - min_size) // 2)) if bar_h_cap > min_size else 0
        refit_max_h = max(min_size, bar_h_cap - eff_pad_y * 2)
        if total_text_h > refit_max_h:
            blk = _fit_horiz_block(
                draw, cfg["text"], cfg.get("textSpans") or None, base_size, min_size, max_text_w, refit_max_h,
                stroke_ratio=0.06, stroke_scale=stroke_scale, line_gap_ratio=0.26,
                font_family=cfg["fontFamily"], font_bold=font_bold, font_cache=font_cache,
            )
            font_size, total_text_h = blk["size"], blk["height"]
            pad_y = max(12, int(round(font_size * 0.56)))
            bar_h = total_text_h + pad_y * 2

    text_rgba = _hex_to_rgba(cfg["textColor"], (18, 21, 26), 255)
    stroke_rgba = _contrast_stroke_for_text(text_rgba)

    if frame_mode == "overlay":
        bar_h = min(bar_h_cap, bar_h)
        bg_alpha = _opacity_alpha(float(cfg["bgOpacity"]))
        bar_rgba = _hex_to_rgba(cfg["accentColor"], (255, 255, 255), bg_alpha)
        canvas = im.copy()
        bar_y0 = h - bar_h
        bar_layer = Image.new("RGBA", (w, bar_h), bar_rgba if bg_alpha > 0 else (0, 0, 0, 0))
        if not cfg["accentColor"] and bg_alpha > 20:
            ImageDraw.Draw(bar_layer).line([(0, 0), (w, 0)], fill=(228, 231, 235, min(255, bg_alpha)), width=1)
        cur_y = max(0, (bar_h - total_text_h) // 2)
        eff_pad_x = min(pad_x, max(0, (w - 1) // 2))
        _draw_horiz_block(bar_layer, blk, eff_pad_x, max(1, w - eff_pad_x * 2), cur_y, cfg["align"], text_rgba, stroke_rgba, auto_contrast_stroke=True)
        canvas.alpha_composite(bar_layer, (0, bar_y0))
        return canvas, (0, bar_y0, w, bar_h)

    bar_rgba = _hex_to_rgba(cfg["accentColor"], (255, 255, 255), 255)
    canvas = Image.new("RGBA", (w, h + bar_h), bar_rgba)
    canvas.alpha_composite(im, (0, 0))
    if not cfg["accentColor"]:
        ImageDraw.Draw(canvas).line([(0, h), (w, h)], fill=(228, 231, 235, 255), width=1)

    cur_y = h + (bar_h - total_text_h) // 2
    eff_pad_x = min(pad_x, max(0, (w - 1) // 2))
    _draw_horiz_block(canvas, blk, eff_pad_x, max(1, w - eff_pad_x * 2), cur_y, cfg["align"], text_rgba, stroke_rgba, auto_contrast_stroke=True)

    return canvas, (0, h, w, bar_h)


def _draw_blackbar(
    im: Image.Image,
    cfg: dict[str, Any],
    font_cache: dict[Any, Any],
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    w, h = im.size
    short = min(w, h)
    draw = ImageDraw.Draw(im)
    scale = float(cfg["fontScale"])
    stroke_scale = float(cfg.get("strokeScale", 0.0))
    frame_mode = str(cfg.get("frameMode") or "append")
    pad_x = max(14, int(round(w * 0.06)))
    max_text_w = max(24, w - pad_x * 2)
    has_sub = bool(cfg.get("subText"))

    base_size = max(17, int(round(short * 0.048 * scale)))
    min_size = max(11, int(round(short * 0.024)))
    sub_min = max(10, int(round(short * 0.019)))
    font_bold = bool(cfg.get("fontBold", False))

    if frame_mode == "overlay":
        bot_h_cap = min(h, max(24, int(round(h * 0.36))))
        top_h_cap = min(h, max(18, int(round(h * 0.28))))
        min_text_need = (min_size + sub_min + 4) if has_sub else min_size
        est_pad_y = (
            min(
                max(14, int(round(min(base_size, max(min_size, bot_h_cap // 3)) * 0.56))),
                max(2, (bot_h_cap - min_text_need) // 2),
            )
            if bot_h_cap > min_text_need
            else 0
        )
        avail_h = max(min_size, bot_h_cap - est_pad_y * 2)
        if has_sub:
            est_sub_gap = max(4, int(round(min(base_size, max(min_size, avail_h // 3)) * 0.22)))
            main_max_h = min(max(24, int(h * 0.24)), max(min_size, int(round((avail_h - est_sub_gap) * 0.62))))
        else:
            main_max_h = min(max(24, int(h * 0.24)), avail_h)
    else:
        bot_h_cap = 0
        top_h_cap = 0
        min_text_need = min_size
        avail_h = 0
        main_max_h = max(24, int(h * 0.24))

    def _fit_blackbar_blocks(
        m_budget: int,
        total_avail: int | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, int]:
        mb = _fit_horiz_block(
            draw, cfg["text"], cfg.get("textSpans") or None, base_size, min_size, max_text_w, m_budget,
            stroke_ratio=0.06, stroke_scale=stroke_scale, line_gap_ratio=0.22,
            font_family=cfg["fontFamily"], font_bold=font_bold, font_cache=font_cache,
        )
        sb = None
        sg = 0
        if has_sub:
            sub_base = max(11, int(round(mb["size"] * 0.64)))
            sg = max(4, int(round(mb["size"] * 0.22)))
            sub_budget = max(18, int(h * 0.14))
            if total_avail is not None:
                rem_h = total_avail - mb["height"] - sg
                sub_budget = min(sub_budget, max(sub_min, rem_h))
            sb = _fit_horiz_block(
                draw, cfg["subText"], cfg.get("subTextSpans") or None, sub_base, sub_min, max_text_w, sub_budget,
                stroke_ratio=0.055, stroke_scale=stroke_scale, line_gap_ratio=0.18,
                font_family=cfg["fontFamily"], font_bold=font_bold, font_cache=font_cache,
            )
        return mb, sb, sg

    if frame_mode == "overlay":
        m_blk, s_blk, sub_gap = _fit_blackbar_blocks(main_max_h, avail_h)
        m_size, m_total_h = m_blk["size"], m_blk["height"]
        content_h = m_total_h + (sub_gap + s_blk["height"] if s_blk else 0)
        pad_y = max(14, int(round(m_size * 0.56)))
        if content_h + pad_y * 2 > bot_h_cap:
            eff_pad_y = (
                min(pad_y, max(2, (bot_h_cap - min_text_need) // 2))
                if bot_h_cap > min_text_need
                else 0
            )
            refit_avail = max(min_size, bot_h_cap - eff_pad_y * 2)
            if content_h > refit_avail:
                refit_m_budget = (
                    max(min_size, int(round((refit_avail - sub_gap) * 0.60)))
                    if has_sub
                    else refit_avail
                )
                m_blk, s_blk, sub_gap = _fit_blackbar_blocks(refit_m_budget, refit_avail)
                m_size, m_total_h = m_blk["size"], m_blk["height"]
                content_h = m_total_h + (sub_gap + s_blk["height"] if s_blk else 0)
                pad_y = max(14, int(round(m_size * 0.56)))
    else:
        m_blk, s_blk, sub_gap = _fit_blackbar_blocks(main_max_h, None)
        m_size, m_total_h = m_blk["size"], m_blk["height"]
        content_h = m_total_h + (sub_gap + s_blk["height"] if s_blk else 0)
        pad_y = max(14, int(round(m_size * 0.56)))

    bottom_bar_h = max(int(round(short * 0.09)), content_h + pad_y * 2)
    top_bar_h = max(int(round(short * 0.075)), int(round(bottom_bar_h * 0.78)))

    main_rgba = _hex_to_rgba(cfg["textColor"], (250, 247, 242), 255)
    sub_rgba = (212, 180, 106, 240)
    main_stroke = _contrast_stroke_for_text(main_rgba)
    sub_stroke = _contrast_stroke_for_text(sub_rgba)

    if frame_mode == "overlay":
        bottom_bar_h = min(bot_h_cap, bottom_bar_h)
        top_bar_h = min(top_h_cap, top_bar_h)
        top_bar_h = min(top_bar_h, max(0, h - bottom_bar_h))
        bg_alpha = _opacity_alpha(float(cfg["bgOpacity"]))
        bg_rgba = _hex_to_rgba(cfg["accentColor"], (13, 15, 19), bg_alpha)
        canvas = im.copy()
        if bg_alpha > 0 and top_bar_h > 0:
            canvas.alpha_composite(Image.new("RGBA", (w, top_bar_h), bg_rgba), (0, 0))
        bar_layer = Image.new("RGBA", (w, bottom_bar_h), bg_rgba if bg_alpha > 0 else (0, 0, 0, 0))
        eff_pad_x = min(pad_x, max(0, (w - 1) // 2))
        inner_w = max(1, w - eff_pad_x * 2)
        bar_y0 = h - bottom_bar_h
        cur_y = max(0, (bottom_bar_h - content_h) // 2)
        _draw_horiz_block(bar_layer, m_blk, eff_pad_x, inner_w, cur_y, cfg["align"], main_rgba, main_stroke, auto_contrast_stroke=True)
        if s_blk is not None:
            _draw_horiz_block(bar_layer, s_blk, eff_pad_x, inner_w, cur_y + m_total_h + sub_gap, cfg["align"], sub_rgba, sub_stroke, auto_contrast_stroke=True)
        canvas.alpha_composite(bar_layer, (0, bar_y0))
        return canvas, (0, bar_y0, w, bottom_bar_h)

    bg_rgba = _hex_to_rgba(cfg["accentColor"], (13, 15, 19), 255)
    canvas = Image.new("RGBA", (w, h + top_bar_h + bottom_bar_h), bg_rgba)
    canvas.alpha_composite(im, (0, top_bar_h))

    eff_pad_x = min(pad_x, max(0, (w - 1) // 2))
    inner_w = max(1, w - eff_pad_x * 2)
    cur_y = top_bar_h + h + (bottom_bar_h - content_h) // 2
    _draw_horiz_block(canvas, m_blk, eff_pad_x, inner_w, cur_y, cfg["align"], main_rgba, main_stroke, auto_contrast_stroke=True)
    if s_blk is not None:
        _draw_horiz_block(canvas, s_blk, eff_pad_x, inner_w, cur_y + m_total_h + sub_gap, cfg["align"], sub_rgba, sub_stroke, auto_contrast_stroke=True)

    return canvas, (0, top_bar_h + h, w, bottom_bar_h)


def _draw_polaroid(
    im: Image.Image,
    cfg: dict[str, Any],
    font_cache: dict[Any, Any],
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    w, h = im.size
    short = min(w, h)
    draw = ImageDraw.Draw(im)
    scale = float(cfg["fontScale"])
    stroke_scale = float(cfg.get("strokeScale", 0.0))
    frame_mode = str(cfg.get("frameMode") or "append")

    side_pad = max(12, ((int(round(short * 0.052)) + 1) // 2) * 2)
    top_pad = side_pad
    inner_text_pad_x = max(6, int(round(side_pad * 0.35)))
    max_text_w = max(24, (w - side_pad * 2 if frame_mode == "overlay" else w) - inner_text_pad_x * 2)
    has_sub = bool(cfg.get("subText"))

    base_size = max(17, int(round(short * 0.050 * scale)))
    min_size = max(11, int(round(short * 0.025)))
    sub_min = max(10, int(round(short * 0.019)))
    font_bold = bool(cfg.get("fontBold", False))
    chin_pad_y = max(14, int(round(side_pad * 0.78)))

    if frame_mode == "overlay":
        bottom_pad_cap = (min(h, max(36, int(round(h * 0.34)))) // 2) * 2
        min_text_need = (min_size + sub_min + 5) if has_sub else min_size
        eff_chin_pad_y = (
            min(chin_pad_y, max(2, (bottom_pad_cap - min_text_need) // 2))
            if bottom_pad_cap > min_text_need
            else 0
        )
        avail_h = max(min_size, bottom_pad_cap - eff_chin_pad_y * 2)
        if has_sub:
            est_sub_gap = max(5, int(round(min(base_size, max(min_size, avail_h // 3)) * 0.24)))
            main_max_h = min(max(24, int(h * 0.20)), max(min_size, int(round((avail_h - est_sub_gap) * 0.60))))
        else:
            main_max_h = min(max(24, int(h * 0.20)), avail_h)
    else:
        bottom_pad_cap = 0
        avail_h = 0
        main_max_h = max(24, int(h * 0.25))

    def _fit_polaroid_blocks(
        m_budget: int,
        total_avail: int | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, int]:
        mb = _fit_horiz_block(
            draw, cfg["text"], cfg.get("textSpans") or None, base_size, min_size,
            max_text_w, m_budget,
            stroke_ratio=0.06, stroke_scale=stroke_scale, line_gap_ratio=0.22,
            font_family=cfg["fontFamily"], font_bold=font_bold, font_cache=font_cache,
        )
        sb = None
        sg = 0
        if has_sub:
            sub_base = max(11, int(round(mb["size"] * 0.64)))
            sg = max(5, int(round(mb["size"] * 0.24)))
            sub_budget = max(18, int(h * (0.12 if frame_mode == "overlay" else 0.14)))
            if total_avail is not None:
                rem_h = total_avail - mb["height"] - sg
                sub_budget = min(sub_budget, max(sub_min, rem_h))
            sb = _fit_horiz_block(
                draw, cfg["subText"], cfg.get("subTextSpans") or None, sub_base, sub_min,
                max_text_w, sub_budget,
                stroke_ratio=0.055, stroke_scale=stroke_scale, line_gap_ratio=0.18,
                font_family=cfg["fontFamily"], font_bold=font_bold, font_cache=font_cache,
            )
        return mb, sb, sg

    if frame_mode == "overlay":
        m_blk, s_blk, sub_gap = _fit_polaroid_blocks(main_max_h, avail_h)
        m_total_h = m_blk["height"]
        content_h = m_total_h + (sub_gap + s_blk["height"] if s_blk else 0)
        if content_h > avail_h:
            refit_m_budget = (
                max(min_size, int(round((avail_h - sub_gap) * 0.58)))
                if has_sub
                else avail_h
            )
            m_blk, s_blk, sub_gap = _fit_polaroid_blocks(refit_m_budget, avail_h)
            m_total_h = m_blk["height"]
            content_h = m_total_h + (sub_gap + s_blk["height"] if s_blk else 0)
    else:
        m_blk, s_blk, sub_gap = _fit_polaroid_blocks(main_max_h, None)
        m_total_h = m_blk["height"]
        content_h = m_total_h + (sub_gap + s_blk["height"] if s_blk else 0)

    bottom_pad = max(int(round(side_pad * 2.5)), content_h + chin_pad_y * 2)
    bottom_pad = ((bottom_pad + 1) // 2) * 2

    main_rgba = _hex_to_rgba(cfg["textColor"], (41, 37, 36), 255)
    sub_rgba = (113, 113, 122, 245)
    main_stroke = _contrast_stroke_for_text(main_rgba)
    sub_stroke = _contrast_stroke_for_text(sub_rgba)

    if frame_mode == "overlay":
        bottom_pad = (min(bottom_pad_cap, bottom_pad) // 2) * 2
        side_pad = max(8, (min(side_pad, int(round(w * 0.14))) // 2) * 2)
        top_pad = max(8, (min(top_pad, int(round(h * 0.14))) // 2) * 2)
        bg_alpha = _opacity_alpha(float(cfg["bgOpacity"]))
        paper_rgba = _hex_to_rgba(cfg["accentColor"], (250, 247, 242), bg_alpha)

        canvas = im.copy()
        frame_mask = Image.new("L", (w, h), 255)
        mdraw = ImageDraw.Draw(frame_mask)
        win_x0, win_y0 = side_pad, top_pad
        win_x1, win_y1 = w - side_pad - 1, h - bottom_pad - 1
        if win_x1 > win_x0 and win_y1 > win_y0:
            mdraw.rectangle([win_x0, win_y0, win_x1, win_y1], fill=0)
        if bg_alpha > 0:
            frame_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            paper_solid = Image.new("RGBA", (w, h), paper_rgba)
            frame_layer.paste(paper_solid, (0, 0), frame_mask)
            canvas.alpha_composite(frame_layer, (0, 0))
        if win_x1 > win_x0 and win_y1 > win_y0 and bg_alpha > 20:
            border_col = (
                (224, 218, 208, min(255, bg_alpha))
                if not cfg["accentColor"]
                else (0, 0, 0, min(60, int(round(bg_alpha * 0.2))))
            )
            _composite_rect_outline(canvas, (win_x0 - 1, win_y0 - 1, win_x1 + 1, win_y1 + 1), border_col)

        chin_top = h - bottom_pad
        eff_pad_x = min(side_pad + inner_text_pad_x, max(0, (w - 1) // 2))
        inner_left = eff_pad_x
        inner_w = max(1, w - eff_pad_x * 2)
        if bottom_pad > 0:
            chin_layer = Image.new("RGBA", (w, bottom_pad), (0, 0, 0, 0))
            cur_y = max(0, (bottom_pad - content_h) // 2)
            _draw_horiz_block(chin_layer, m_blk, inner_left, inner_w, cur_y, cfg["align"], main_rgba, main_stroke, auto_contrast_stroke=True)
            if s_blk is not None:
                sub_align = "right" if (cfg["align"] == "left" and len(s_blk["lines"]) == 1) else cfg["align"]
                _draw_horiz_block(chin_layer, s_blk, inner_left, inner_w, cur_y + m_total_h + sub_gap, sub_align, sub_rgba, sub_stroke, auto_contrast_stroke=True)
            canvas.alpha_composite(chin_layer, (0, chin_top))
        if bottom_pad <= 0:
            return canvas, (0, 0, w, max(1, h))
        return canvas, (0, chin_top, w, bottom_pad)

    out_w = w + side_pad * 2
    out_h = top_pad + h + bottom_pad
    paper_rgba = _hex_to_rgba(cfg["accentColor"], (250, 247, 242), 255)
    canvas = Image.new("RGBA", (out_w, out_h), paper_rgba)
    canvas.alpha_composite(im, (side_pad, top_pad))

    border_col = (224, 218, 208, 255) if not cfg["accentColor"] else (0, 0, 0, 32)
    _composite_rect_outline(canvas, (side_pad - 1, top_pad - 1, side_pad + w, top_pad + h), border_col)

    chin_top = top_pad + h
    eff_pad_x = min(side_pad + inner_text_pad_x, max(0, (out_w - 1) // 2))
    inner_left = eff_pad_x
    inner_w = max(1, out_w - eff_pad_x * 2)
    cur_y = chin_top + (bottom_pad - content_h) // 2
    _draw_horiz_block(canvas, m_blk, inner_left, inner_w, cur_y, cfg["align"], main_rgba, main_stroke, auto_contrast_stroke=True)
    if s_blk is not None:
        sub_align = "right" if (cfg["align"] == "left" and len(s_blk["lines"]) == 1) else cfg["align"]
        _draw_horiz_block(canvas, s_blk, inner_left, inner_w, cur_y + m_total_h + sub_gap, sub_align, sub_rgba, sub_stroke, auto_contrast_stroke=True)

    return canvas, (0, chin_top, out_w, bottom_pad)


def _draw_meme_duet(
    im: Image.Image,
    cfg: dict[str, Any],
    font_cache: dict[Any, Any],
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    canvas = im.copy()
    w, h = canvas.size
    short = min(w, h)
    draw = ImageDraw.Draw(canvas)
    scale = float(cfg["fontScale"])
    stroke_scale = float(cfg.get("strokeScale", 1.0))

    margin_x = min(max(10, int(round(w * 0.045))), max(0, (w - 4) // 4))
    margin_y = min(max(8, int(round(short * 0.04))), max(0, (h - 4) // 4))
    max_text_w = max(24, w - margin_x * 2)
    max_zone_h = max(22, int(h * 0.28))
    base_size = max(20, int(round(short * 0.072 * scale)))
    min_size = max(11, int(round(short * 0.028)))

    fill_rgba = _hex_to_rgba(cfg["textColor"], (255, 255, 255), 255)
    stroke_rgba = _hex_to_rgba(cfg["accentColor"], (10, 12, 16), 255)
    blur_r = max(2, min(8, int(round(short * 0.006))))
    shadow_a = 130

    drawn_boxes: list[tuple[int, int, int, int]] = []
    top_text = str(cfg.get("text") or "").strip()
    bot_text = str(cfg.get("subText") or "").strip()
    if top_text and bot_text:
        max_zone_h = min(max_zone_h, max(11, (h - 2 * margin_y) // 2))
    font_bold = bool(cfg.get("fontBold", False))
    inner_w = max(1, w - margin_x * 2)

    if top_text:
        t_blk = _fit_horiz_block(
            draw, top_text, cfg.get("textSpans") or None, base_size, min_size, max_text_w, max_zone_h,
            stroke_ratio=0.10, stroke_scale=stroke_scale, line_gap_ratio=0.20,
            font_family=cfg["fontFamily"], font_bold=font_bold, font_cache=font_cache,
        )
        t_pad = _rich_max_stroke_pad(t_blk, stroke_scale, vertical=False)
        t_w, t_total_h = t_blk["width"], t_blk["height"]
        _draw_horiz_block(
            canvas, t_blk, margin_x, inner_w, margin_y, cfg["align"],
            fill_rgba, stroke_rgba, shadow_alpha=shadow_a, shadow_blur=blur_r, shadow_offset=(0, 2),
        )
        tx = _aligned_x(margin_x, inner_w, t_w, cfg["align"])
        bx0 = min(w - 1, max(0, tx - t_pad))
        by0 = min(h - 1, max(0, margin_y - t_pad))
        drawn_boxes.append((bx0, by0, max(bx0 + 1, min(w, tx + t_w + t_pad)), max(by0 + 1, min(h, margin_y + t_total_h + t_pad))))
        draw = ImageDraw.Draw(canvas)

    if bot_text:
        b_blk = _fit_horiz_block(
            draw, bot_text, cfg.get("subTextSpans") or None, base_size, min_size, max_text_w, max_zone_h,
            stroke_ratio=0.10, stroke_scale=stroke_scale, line_gap_ratio=0.20,
            font_family=cfg["fontFamily"], font_bold=font_bold, font_cache=font_cache,
        )
        b_pad = _rich_max_stroke_pad(b_blk, stroke_scale, vertical=False)
        b_w, b_total_h = b_blk["width"], b_blk["height"]
        bot_y = max(margin_y, h - margin_y - b_total_h)
        _draw_horiz_block(
            canvas, b_blk, margin_x, inner_w, bot_y, cfg["align"],
            fill_rgba, stroke_rgba, shadow_alpha=shadow_a, shadow_blur=blur_r, shadow_offset=(0, 2),
        )
        bx = _aligned_x(margin_x, inner_w, b_w, cfg["align"])
        bx0 = min(w - 1, max(0, bx - b_pad))
        by0 = min(h - 1, max(0, bot_y - b_pad))
        drawn_boxes.append((bx0, by0, max(bx0 + 1, min(w, bx + b_w + b_pad)), max(by0 + 1, min(h, bot_y + b_total_h + b_pad))))

    if not drawn_boxes:
        return canvas, (0, 0, w, h)
    x0 = min(b[0] for b in drawn_boxes)
    y0 = min(b[1] for b in drawn_boxes)
    x1 = max(b[2] for b in drawn_boxes)
    y1 = max(b[3] for b in drawn_boxes)
    return canvas, (x0, y0, max(1, x1 - x0), max(1, y1 - y0))


def _encode_png_data_url(im: Image.Image, *, rgba: bool = False) -> str:
    buf = io.BytesIO()
    out = im if rgba else im.convert("RGB")
    out.save(buf, "PNG", compress_level=1)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _render_pipeline(
    im: Image.Image,
    norm_cfg: dict[str, Any],
    *,
    return_layers: bool = False,
) -> tuple[Image.Image, list[dict[str, Any]], Image.Image | None, list[tuple[dict[str, Any], Image.Image | None]]]:
    """Render primary layer (frame or overlay) plus extra overlay stickers on isolated RGBA layers."""
    font_cache: dict[Any, Any] = {}
    plate_im = im.copy()
    raw_boxes: list[tuple[int, str, str, tuple[int, int, int, int], bool, int, int, Image.Image | None]] = []

    p_style = norm_cfg["style"]
    p_text = norm_cfg["text"]
    p_sub = norm_cfg["subText"]
    primary_active = p_style != "none" and (bool(p_text) or (p_style == "meme_duet" and bool(p_sub)))

    if primary_active and p_style in FRAME_CAPTION_STYLES:
        if p_style == "whitebar":
            plate_im, box = _draw_whitebar(plate_im, norm_cfg, font_cache)
        elif p_style == "blackbar":
            plate_im, box = _draw_blackbar(plate_im, norm_cfg, font_cache)
        elif p_style == "polaroid":
            plate_im, box = _draw_polaroid(plate_im, norm_cfg, font_cache)
        else:
            plate_im, box = _draw_meme_duet(plate_im, norm_cfg, font_cache)
        raw_boxes.append((0, "primary", p_style, box, False, 0, 0, None))

    final_w, final_h = plate_im.size
    canvas = plate_im.copy() if return_layers else plate_im

    overlay_specs: list[tuple[int, str, dict[str, Any]]] = []
    if primary_active and p_style in OVERLAY_CAPTION_STYLES:
        overlay_specs.append((0, "primary", norm_cfg))
    for idx, extra in enumerate(norm_cfg.get("extraLayers") or []):
        overlay_specs.append((idx + 1, "extra", extra))

    for l_idx, kind, l_cfg in overlay_specs:
        layer_im = Image.new("RGBA", (final_w, final_h), (0, 0, 0, 0))
        bx0, by0, bw, bh, mx, my = _draw_overlay_layer(layer_im, l_cfg, font_cache)
        canvas.alpha_composite(layer_im, (0, 0))
        raw_boxes.append(
            (l_idx, kind, l_cfg["style"], (bx0, by0, bw, bh), True, mx, my, layer_im if return_layers else None)
        )

    boxes: list[dict[str, Any]] = []
    layer_records: list[tuple[dict[str, Any], Image.Image | None]] = []
    for l_idx, kind, l_style, bx, draggable, mx, my, layer_im in raw_boxes:
        box_dict = _norm_box(l_idx, kind, l_style, bx[0], bx[1], bx[2], bx[3], final_w, final_h, draggable)
        sprite_crop: Image.Image | None = None
        if return_layers and draggable and layer_im is not None:
            sbox = layer_im.getbbox()
            if sbox is None:
                sx0 = max(0, min(final_w - 1, bx[0]))
                sy0 = max(0, min(final_h - 1, bx[1]))
                sx1 = max(sx0 + 1, min(final_w, bx[0] + bx[2]))
                sy1 = max(sy0 + 1, min(final_h, bx[1] + bx[3]))
                sbox = (sx0, sy0, sx1, sy1)
            sx0, sy0, sx1, sy1 = sbox
            box_dict["sx"] = round(max(0.0, min(1.0, sx0 / max(1, final_w))), 5)
            box_dict["sy"] = round(max(0.0, min(1.0, sy0 / max(1, final_h))), 5)
            box_dict["sw"] = round(max(0.0, min(1.0 - box_dict["sx"], (sx1 - sx0) / max(1, final_w))), 5)
            box_dict["sh"] = round(max(0.0, min(1.0 - box_dict["sy"], (sy1 - sy0) / max(1, final_h))), 5)
            box_dict["mx"] = round(max(0.0, min(0.5, mx / max(1, final_w))), 5)
            box_dict["my"] = round(max(0.0, min(0.5, my / max(1, final_h))), 5)
            sprite_crop = layer_im.crop(sbox)
        boxes.append(box_dict)
        layer_records.append((box_dict, sprite_crop))

    return canvas, boxes, (plate_im if return_layers else None), layer_records


def _parse_int_trns(trns: Any, mode: str) -> int | None:
    if isinstance(trns, int) and not isinstance(trns, bool):
        return trns
    if isinstance(trns, (bytes, bytearray)) and len(trns) == 2:
        return int.from_bytes(trns, "little" if mode == "I;16L" else (sys.byteorder if mode == "I;16N" else "big"))
    return None


def _convert_int_image_to_rgba(im: Image.Image) -> Image.Image:
    """Scale 16-bit (`I;16*`), 32-bit int (`I`), or 32-bit float (`F`) grayscale images cleanly to 8-bit RGBA."""
    mode = im.mode
    trns = im.info.get("transparency")
    if mode.startswith("I;16"):
        i_im = convert_int16_to_i(im)
        l_im = i_im.point(lambda p: p * (1.0 / 256.0)).convert("L")
        l_im.info.pop("transparency", None)
        trns_val = _parse_int_trns(trns, mode)
        if trns_val is not None:
            data = i_im.get_flattened_data() if hasattr(i_im, "get_flattened_data") else i_im.getdata()
            alpha = Image.frombytes("L", i_im.size, bytes(0 if v == trns_val else 255 for v in data))
            rgba = l_im.convert("RGBA")
            rgba.putalpha(alpha)
            white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            return Image.alpha_composite(white, rgba)
        return l_im.convert("RGBA")
    if mode == "I":
        lo, hi = im.getextrema()
        if hi > 255 or lo < 0:
            if lo == hi:
                v = int(lo * (1.0 / 256.0)) if (0 <= lo <= 65535) else (255 if lo > 255 else 0)
                l_im = Image.new("L", im.size, v)
            elif 0 <= lo and hi <= 65535:
                l_im = im.point(lambda p: p * (1.0 / 256.0)).convert("L")
            else:
                span = hi - lo
                scale = 255.0 / span
                offset = -lo * scale + 0.5
                l_im = im.point(lambda p, s=scale, o=offset: p * s + o).convert("L")
        else:
            l_im = im.convert("L")
        l_im.info.pop("transparency", None)
        trns_val = _parse_int_trns(trns, mode)
        if trns_val is not None:
            data = im.get_flattened_data() if hasattr(im, "get_flattened_data") else im.getdata()
            alpha = Image.frombytes("L", im.size, bytes(0 if v == trns_val else 255 for v in data))
            rgba = l_im.convert("RGBA")
            rgba.putalpha(alpha)
            white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            return Image.alpha_composite(white, rgba)
        return l_im.convert("RGBA")
    if mode == "F":
        lo, hi = im.getextrema()
        if math.isfinite(lo) and math.isfinite(hi):
            if 0.0 <= lo and hi <= 1.0:
                l_im = Image.new("L", im.size, 0) if hi == 0.0 else im.point(lambda p: p * 255.0 + 0.5).convert("L")
            elif 0.0 <= lo and hi <= 255.0:
                l_im = im.point(lambda p: p + 0.5).convert("L")
            elif lo == hi:
                l_im = im.point(lambda p: p * 0.0 + 255.0).convert("L") if lo > 255.0 else Image.new("L", im.size, 0)
            else:
                scale = 255.0 / (hi - lo)
                offset = -lo * scale + 0.5
                l_im = im.point(lambda p, s=scale, o=offset: p * s + o).convert("L")
            l_im.info.pop("transparency", None)
            return l_im.convert("RGBA")
        # Non-finite extrema (contains +/-Inf or all NaN): sanitize safely via compact float32 array
        arr = array.array("f")
        arr.frombytes(im.tobytes())
        has_finite = False
        flo = 0.0
        fhi = 0.0
        isfinite = math.isfinite
        for v in arr:
            if isfinite(v):
                if not has_finite:
                    flo = fhi = v
                    has_finite = True
                else:
                    if v < flo:
                        flo = v
                    if v > fhi:
                        fhi = v
        out_bytes = bytearray(len(arr))
        if not has_finite:
            for idx, v in enumerate(arr):
                if v > 0.0 and not isfinite(v):
                    out_bytes[idx] = 255
        else:
            if 0.0 <= flo and fhi <= 1.0 and fhi > 0.0:
                scale, offset = 255.0, 0.5
            elif 0.0 <= flo and fhi <= 255.0:
                scale, offset = 1.0, 0.5
            elif flo == fhi:
                scale, offset = 0.0, (255.0 if flo > 255.0 else 0.0)
            else:
                scale = 255.0 / (fhi - flo)
                offset = -flo * scale + 0.5
            for idx, v in enumerate(arr):
                if isfinite(v):
                    px = int(v * scale + offset)
                    if px <= 0:
                        continue
                    out_bytes[idx] = 255 if px >= 255 else px
                elif v > 0.0:
                    out_bytes[idx] = 255
        return Image.frombytes("L", im.size, bytes(out_bytes)).convert("RGBA")
    return im.convert("RGBA")


def _save_png_atomic(im: Image.Image, dst_path: Path | str) -> None:
    """Atomically save a PNG image (zero metadata leakage, safe against in-place overwrite or Windows file locks)."""
    dst_path = Path(dst_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        safe_stem = re.sub(r"[^A-Za-z0-9._-]", "_", dst_path.stem)[:32] or "img"
        with tempfile.NamedTemporaryFile(
            dir=dst_path.parent,
            prefix=f".{safe_stem}_",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
        im.save(tmp_path, "PNG")
        last_err: OSError | None = None
        for attempt in range(8):
            try:
                os.replace(tmp_path, dst_path)
                last_err = None
                break
            except OSError as exc:
                if not (isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33)):
                    raise
                last_err = exc
                if attempt < 7:
                    time.sleep(0.02 * (attempt + 1))
        if last_err is not None:
            raise last_err
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _parse_dim_int(val: Any, label: str) -> int:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{label}必须是正整数")
    if isinstance(val, float):
        if not math.isfinite(val) or not val.is_integer():
            raise ValueError(f"{label}必须是正整数")
        return int(val)
    if isinstance(val, int):
        return val
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}必须是正整数") from exc


class _ImageSizeLimitError(ValueError):
    """Internal marker so image dimension errors are never rewritten as corrupt-file errors."""


def _sanitize_image_transparency(im: Image.Image) -> Image.Image:
    if "transparency" not in im.info:
        return im
    trns = im.info.get("transparency")
    valid = True
    if im.mode == "P":
        if isinstance(trns, bool):
            valid = False
        elif isinstance(trns, int):
            pal = im.getpalette()
            pal_bands = len(im.palette.mode) if getattr(im, "palette", None) is not None and im.palette.mode else 3
            max_entries = min(256, len(pal) // max(1, pal_bands)) if pal else 256
            valid = 0 <= trns < max_entries
        elif isinstance(trns, (bytes, bytearray)):
            valid = len(trns) <= 256
        else:
            valid = False
    elif im.mode == "RGB":
        valid = (
            isinstance(trns, tuple)
            and len(trns) == 3
            and all(isinstance(c, int) and not isinstance(c, bool) and 0 <= c <= 255 for c in trns)
        )
    elif im.mode == "L":
        valid = isinstance(trns, int) and not isinstance(trns, bool) and 0 <= trns <= 255
    if valid:
        return im
    cleaned = im.copy()
    cleaned.info.pop("transparency", None)
    return cleaned


def _composite_opaque_rgba(src_path: Path) -> Image.Image:
    try:
        with Image.open(src_path) as im_orig:
            ow, oh = im_orig.size
            if (
                ow <= 0
                or oh <= 0
                or ow > _MAX_IMAGE_SIDE
                or oh > _MAX_IMAGE_SIDE
                or (ow * oh) > _MAX_IMAGE_PIXELS
            ):
                raise _ImageSizeLimitError("图片尺寸超出安全限制（最大 10000×10000 且不超过 2500 万像素）")
            im = im_orig
            sanitized: Image.Image | None = None
            try:
                try:
                    im = ImageOps.exif_transpose(im_orig)
                except Exception:
                    im = im_orig
                if im.mode.startswith("I;16") or im.mode in ("I", "F"):
                    return _convert_int_image_to_rgba(im)
                if im.mode == "La":
                    rgba = im.convert("LA").convert("RGBA")
                    white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    return Image.alpha_composite(white, rgba)
                sanitized = _sanitize_image_transparency(im)
                if sanitized.mode in ("RGBA", "LA", "PA", "RGBa") or "transparency" in sanitized.info:
                    rgba = sanitized.convert("RGBA")
                    white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    return Image.alpha_composite(white, rgba)
                return sanitized.convert("RGBA")
            finally:
                if sanitized is not None and sanitized is not im and sanitized is not im_orig:
                    try:
                        sanitized.close()
                    except Exception:
                        pass
                if im is not im_orig:
                    try:
                        im.close()
                    except Exception:
                        pass
    except _ImageSizeLimitError as exc:
        raise ValueError(str(exc)) from None
    except (FileNotFoundError, PermissionError):
        raise
    except Image.DecompressionBombError as exc:
        raise ValueError("图片尺寸超出安全限制（最大 10000×10000 且不超过 2500 万像素）") from exc
    except (UnidentifiedImageError, struct.error, SyntaxError, OSError, ValueError, TypeError) as exc:
        raise ValueError("图片文件损坏或格式不受支持") from exc


def _downscale_max_side(im: Image.Image, max_side: int) -> Image.Image:
    w, h = im.size
    longest = max(w, h)
    if longest <= max_side:
        return im
    ratio = max_side / float(longest)
    nw = max(1, int(round(w * ratio)))
    nh = max(1, int(round(h * ratio)))
    return im.resize((nw, nh), Image.Resampling.LANCZOS)


def render_captioned_image(
    src_path: Path,
    dst_path: Path,
    style: str,
    text: str,
    config: dict[str, Any] | None = None,
) -> Path:
    """Burn meme caption cleanly onto a copy of `src_path`, preserving the clean original."""
    norm_cfg = normalize_caption_config(style, text, config)
    im = _composite_opaque_rgba(src_path)

    if not is_caption_active(norm_cfg):
        _save_png_atomic(im.convert("RGB"), dst_path)
        return dst_path

    out_im, _, _, _ = _render_pipeline(im, norm_cfg, return_layers=False)
    _save_png_atomic(out_im.convert("RGB"), dst_path)
    return dst_path


def render_caption_preview(
    src_path: Path,
    style: str,
    text: str,
    config: dict[str, Any] | None = None,
    max_side: int = 960,
) -> dict[str, Any]:
    """Render an in-memory PNG preview with clean plate + per-layer transparent sprites (zero disk writes)."""
    norm_cfg = normalize_caption_config(style, text, config)
    cap = int(round(_parse_clamped_float(max_side, 960, 120, 2048, "max_side")))
    im = _composite_opaque_rgba(src_path)
    im = _downscale_max_side(im, cap)

    if not is_caption_active(norm_cfg):
        data_url = _encode_png_data_url(im)
        return {
            "dataUrl": data_url,
            "plateDataUrl": data_url,
            "width": im.size[0],
            "height": im.size[1],
            "boxes": [],
        }

    out_im, boxes, plate_im, layer_records = _render_pipeline(im, norm_cfg, return_layers=True)
    assert plate_im is not None

    # Keep final preview dimensions within `cap` while preserving plate/sprite alignment
    longest = max(out_im.size)
    scale_ratio = (cap / float(longest)) if longest > cap else 1.0
    if scale_ratio < 1.0:
        out_im = _downscale_max_side(out_im, cap)
        plate_im = plate_im.resize(out_im.size, Image.Resampling.LANCZOS)

    has_draggable = any(b.get("draggable") for b in boxes)
    data_url = _encode_png_data_url(out_im)
    plate_url = _encode_png_data_url(plate_im) if has_draggable else data_url

    for box_dict, sprite_crop in layer_records:
        if sprite_crop is not None:
            if scale_ratio < 1.0:
                sw = max(1, int(round(sprite_crop.width * scale_ratio)))
                sh = max(1, int(round(sprite_crop.height * scale_ratio)))
                sprite_crop = sprite_crop.resize((sw, sh), Image.Resampling.LANCZOS)
            box_dict["spriteDataUrl"] = _encode_png_data_url(sprite_crop, rgba=True)

    return {
        "dataUrl": data_url,
        "plateDataUrl": plate_url,
        "width": out_im.size[0],
        "height": out_im.size[1],
        "boxes": boxes,
    }


def render_caption_overlay_assets(
    width: int,
    height: int,
    style: str,
    text: str,
    config: dict[str, Any] | None = None,
    dst_overlay_png: Path | None = None,
) -> dict[str, Any]:
    """Render a transparent RGBA caption overlay PNG plus exact frame-padding geometry for video burning."""
    w = _parse_dim_int(width, "视频宽度")
    h = _parse_dim_int(height, "视频高度")
    if w <= 0 or h <= 0 or w > _MAX_IMAGE_SIDE or h > _MAX_IMAGE_SIDE or (w * h) > _MAX_IMAGE_PIXELS:
        raise ValueError("视频尺寸超出安全限制（最大 10000×10000 且不超过 2500 万像素）")

    norm_cfg = normalize_caption_config(style, text, config)
    if not is_caption_active(norm_cfg):
        return {
            "active": False,
            "overlay_image": None,
            "overlay_path": None,
            "width": w,
            "height": h,
            "pad_top": 0,
            "pad_bottom": 0,
            "pad_left": 0,
            "pad_right": 0,
            "pad_color": "#FFFFFF",
        }

    font_cache: dict[Any, Any] = {}
    base_im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    p_style = norm_cfg["style"]
    p_text = norm_cfg["text"]
    p_sub = norm_cfg["subText"]
    primary_active = p_style != "none" and (bool(p_text) or (p_style == "meme_duet" and bool(p_sub)))

    pad_top = 0
    pad_bottom = 0
    pad_left = 0
    pad_right = 0
    pad_color = "#FFFFFF"

    if primary_active and p_style in FRAME_CAPTION_STYLES:
        if p_style == "whitebar":
            plate_im, box = _draw_whitebar(base_im, norm_cfg, font_cache)
        elif p_style == "blackbar":
            plate_im, box = _draw_blackbar(base_im, norm_cfg, font_cache)
        elif p_style == "polaroid":
            plate_im, box = _draw_polaroid(base_im, norm_cfg, font_cache)
        else:
            plate_im, box = _draw_meme_duet(base_im, norm_cfg, font_cache)
        out_w, out_h = plate_im.size
        frame_mode = str(norm_cfg.get("frameMode") or "append")
        if frame_mode == "append" and p_style == "whitebar":
            pad_bottom = max(0, out_h - h)
            pad_color = norm_cfg["accentColor"] or "#FFFFFF"
        elif frame_mode == "append" and p_style == "blackbar":
            pad_top = max(0, box[1] - h)
            pad_bottom = max(0, out_h - h - pad_top)
            pad_color = norm_cfg["accentColor"] or "#0D0F13"
        elif frame_mode == "append" and p_style == "polaroid":
            pad_left = max(0, (out_w - w) // 2)
            pad_right = max(0, out_w - w - pad_left)
            pad_top = max(0, box[1] - h)
            pad_bottom = max(0, out_h - h - pad_top)
            pad_color = norm_cfg["accentColor"] or "#FAF7F2"
        if pad_top > 0 or pad_bottom > 0 or pad_left > 0 or pad_right > 0:
            # Punch the inner video window transparent so frames show through cleanly while borders stay intact
            plate_im.paste((0, 0, 0, 0), (pad_left, pad_top, pad_left + w, pad_top + h))
    else:
        plate_im = base_im

    final_w, final_h = plate_im.size
    overlay_specs: list[dict[str, Any]] = []
    if primary_active and p_style in OVERLAY_CAPTION_STYLES:
        overlay_specs.append(norm_cfg)
    for extra in norm_cfg.get("extraLayers") or []:
        overlay_specs.append(extra)

    for l_cfg in overlay_specs:
        layer_im = Image.new("RGBA", (final_w, final_h), (0, 0, 0, 0))
        _draw_overlay_layer(layer_im, l_cfg, font_cache)
        plate_im.alpha_composite(layer_im, (0, 0))

    out_path: Path | None = None
    if dst_overlay_png is not None:
        out_path = Path(dst_overlay_png)
        _save_png_atomic(plate_im, out_path)

    return {
        "active": True,
        "overlay_image": plate_im,
        "overlay_path": out_path,
        "width": final_w,
        "height": final_h,
        "pad_top": pad_top,
        "pad_bottom": pad_bottom,
        "pad_left": pad_left,
        "pad_right": pad_right,
        "pad_color": pad_color,
    }
