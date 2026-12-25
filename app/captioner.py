"""Post-generation meme caption renderer (separated from image generation)."""

from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

VALID_CAPTION_STYLES = {"none", "redbar", "whitebar", "topstroke"}

# Tokenize into ASCII words/runs, spaces, or grapheme-ish chunks (keeping ZWJ/VS emoji sequences intact)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_'\-.,!?;:]+|\s+|.(?:[\u200d\ufe0e\ufe0f\U0001f3fb-\U0001f3ff].?)*")


def _font_candidates() -> tuple[str, ...]:
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    return (
        str(win_fonts / "msyhbd.ttc"),
        str(win_fonts / "simhei.ttf"),
        str(win_fonts / "msyh.ttc"),
        str(win_fonts / "simsun.ttc"),
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    )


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


def _load_font(size: int) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, bool, bool]:
    """Return `(font, supports_stroke, supports_cjk)`."""
    for path in _font_candidates():
        if Path(path).is_file():
            try:
                f = ImageFont.truetype(path, size=size)
                return f, True, _font_supports_cjk(f)
            except OSError:
                continue
    try:
        f = ImageFont.load_default(size=size)
        return f, isinstance(f, ImageFont.FreeTypeFont), _font_supports_cjk(f)
    except TypeError:
        return ImageFont.load_default(), False, False


def _measure_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    stroke_width: int = 0,
) -> tuple[int, int, int, int]:
    if stroke_width > 0 and isinstance(font, ImageFont.FreeTypeFont):
        return draw.textbbox((0, 0), text, font=font, stroke_width=stroke_width)
    return draw.textbbox((0, 0), text, font=font)


def _safe_text_for_font(text: str, supports_cjk: bool) -> str:
    if supports_cjk:
        return text
    # Fonts without CJK glyph coverage (e.g. Pillow default bitmap/Latin font) fall back safely
    cleaned = "".join(ch if ord(ch) < 256 else "?" for ch in text)
    return cleaned or "Meme"


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    stroke_width: int = 0,
) -> list[str]:
    lines: list[str] = []
    max_w = max(40, int(max_width))
    for raw_para in text.splitlines():
        para = raw_para.strip()
        if not para:
            continue
        tokens = _TOKEN_RE.findall(para)
        buf = ""
        for tok in tokens:
            if not buf and tok.isspace():
                continue
            cand = (buf + tok)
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
            # Single token wider than max_w -> split by characters safely (avoid splitting ZWJ combining marks)
            sub = ""
            for ch in tok:
                if unicodedata.combining(ch) or ch in ("\u200d", "\ufe0f", "\ufe0e"):
                    sub += ch
                    continue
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


def _fit_font_and_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    base_size: int,
    min_size: int,
    max_width: int,
    max_block_height: int,
    stroke_ratio: float = 0.0,
    line_gap_ratio: float = 0.24,
) -> tuple[ImageFont.ImageFont, bool, int, int, int, list[str]]:
    """Shrink font size smoothly if needed so multi-line captions never overflow tall/wide canvases."""
    size = max(min_size, base_size)
    while True:
        font, supports_stroke, supports_cjk = _load_font(size)
        sw = max(2, int(size * stroke_ratio)) if (stroke_ratio > 0 and supports_stroke) else 0
        safe_txt = _safe_text_for_font(text, supports_cjk)
        lines = _wrap_text(draw, safe_txt, font, max_width=max_width, stroke_width=sw)
        line_gap = max(6, int(size * line_gap_ratio))
        total_h = 0
        for ln in lines:
            bb = _measure_text(draw, ln, font, stroke_width=sw)
            total_h += max(size, bb[3] - bb[1]) + line_gap
        total_h -= line_gap
        if total_h <= max_block_height or size <= min_size:
            # Hard cap lines if user pasted many explicit newlines
            if total_h > max_block_height and len(lines) > 1:
                kept: list[str] = []
                acc_h = 0
                for ln in lines:
                    bb = _measure_text(draw, ln, font, stroke_width=sw)
                    lh = max(size, bb[3] - bb[1])
                    if acc_h + lh > max_block_height and kept:
                        prefix = kept[-1][:-1] if len(kept[-1]) > 1 else ""
                        cand = f"{prefix}…" if prefix else kept[-1]
                        while len(prefix) > 0:
                            bb_c = _measure_text(draw, cand, font, stroke_width=sw)
                            if (bb_c[2] - bb_c[0]) <= max_width:
                                break
                            prefix = prefix[:-1]
                            cand = f"{prefix}…" if prefix else "…"
                        kept[-1] = cand
                        break
                    kept.append(ln)
                    acc_h += lh + line_gap
                lines = kept
            return font, supports_stroke, size, sw, line_gap, lines
        size = max(min_size, int(size * 0.86))


def _composite_opaque_rgba(src_path: Path) -> Image.Image:
    with Image.open(src_path) as im_orig:
        im = ImageOps.exif_transpose(im_orig)
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            return Image.alpha_composite(white, rgba)
        return im.convert("RGBA")


def render_captioned_image(src_path: Path, dst_path: Path, style: str, text: str) -> Path:
    """Burn meme caption cleanly onto a copy of `src_path`, preserving the clean original."""
    if style not in VALID_CAPTION_STYLES:
        raise ValueError(f"不支持的后期配字样式：{style}")

    clean_text = (text or "").strip()
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    im = _composite_opaque_rgba(src_path)

    if style == "none" or not clean_text:
        im.convert("RGB").save(dst_path, "PNG")
        return dst_path

    w, h = im.size
    short_side = min(w, h)
    draw = ImageDraw.Draw(im)

    if style == "redbar":
        margin = max(8, int(short_side * 0.04))
        base_size = max(20, int(short_side * 0.056))
        min_size = max(14, int(short_side * 0.032))
        max_pad_x = max(10, int(base_size * 0.6))
        max_pad_y = max(8, int(base_size * 0.36))
        max_text_w = max(24, w - margin * 2 - max_pad_x * 2)
        max_text_h = max(24, min(int(h * 0.32), h - margin * 2) - max_pad_y * 2)

        font, _, font_size, _, line_gap, lines = _fit_font_and_lines(
            draw, clean_text, base_size, min_size, max_text_w, max_text_h, line_gap_ratio=0.24
        )
        pad_x = min(max_pad_x, max(10, int(font_size * 0.58)))
        pad_y = min(max_pad_y, max(8, int(font_size * 0.36)))
        bboxes = [_measure_text(draw, ln, font) for ln in lines]
        text_w = max(bb[2] - bb[0] for bb in bboxes)
        heights = [max(font_size, bb[3] - bb[1]) for bb in bboxes]
        total_text_h = sum(heights) + line_gap * (len(lines) - 1)

        box_w = min(w - margin * 2, text_w + pad_x * 2)
        box_h = min(h - margin * 2, total_text_h + pad_y * 2)
        draw.rounded_rectangle(
            [margin, margin, margin + box_w, margin + box_h],
            radius=max(10, int(font_size * 0.28)),
            fill=(220, 38, 38, 245),
        )
        cur_y = max(margin + pad_y // 2, margin + (box_h - total_text_h) // 2)
        pad_left = max(4, (box_w - text_w) // 2)
        max_y = margin + box_h - 2
        for ln, bb, lh in zip(lines, bboxes, heights):
            if cur_y + lh > max_y and cur_y > margin + pad_y // 2:
                break
            draw.text((margin + pad_left - bb[0], cur_y - bb[1]), ln, font=font, fill=(255, 255, 255, 255))
            cur_y += lh + line_gap

    elif style == "whitebar":
        base_size = max(20, int(short_side * 0.054))
        min_size = max(14, int(short_side * 0.032))
        max_text_w = max(48, int(w * 0.88))
        max_text_h = max(40, int(h * 0.34))

        font, _, font_size, _, line_gap, lines = _fit_font_and_lines(
            draw, clean_text, base_size, min_size, max_text_w, max_text_h, line_gap_ratio=0.26
        )
        pad_y = max(14, int(font_size * 0.52))
        bboxes = [_measure_text(draw, ln, font) for ln in lines]
        heights = [max(font_size, bb[3] - bb[1]) for bb in bboxes]
        total_text_h = sum(heights) + line_gap * (len(lines) - 1)
        bar_h = total_text_h + pad_y * 2

        canvas = Image.new("RGBA", (w, h + bar_h), (255, 255, 255, 255))
        canvas.alpha_composite(im, (0, 0))
        cdraw = ImageDraw.Draw(canvas)
        cur_y = h + (bar_h - total_text_h) // 2
        for ln, bb, lh in zip(lines, bboxes, heights):
            tw = bb[2] - bb[0]
            cdraw.text(((w - tw) // 2 - bb[0], cur_y - bb[1]), ln, font=font, fill=(18, 21, 26, 255))
            cur_y += lh + line_gap
        im = canvas

    elif style == "topstroke":
        base_size = max(24, int(short_side * 0.066))
        min_size = max(16, int(short_side * 0.036))
        max_text_w = max(48, int(w * 0.88))
        max_text_h = max(40, int(h * 0.30))

        font, is_ft, font_size, stroke_w, line_gap, lines = _fit_font_and_lines(
            draw, clean_text, base_size, min_size, max_text_w, max_text_h, stroke_ratio=0.09, line_gap_ratio=0.24
        )
        bboxes = [_measure_text(draw, ln, font, stroke_width=stroke_w) for ln in lines]
        heights = [max(font_size, bb[3] - bb[1]) for bb in bboxes]
        cur_y = max(10, int(h * 0.045))
        for ln, bb, lh in zip(lines, bboxes, heights):
            tw = bb[2] - bb[0]
            x = (w - tw) // 2 - bb[0]
            y = cur_y - bb[1]
            if stroke_w > 0 and is_ft:
                draw.text(
                    (x, y),
                    ln,
                    font=font,
                    fill=(255, 255, 255, 255),
                    stroke_width=stroke_w,
                    stroke_fill=(10, 12, 16, 255),
                )
            else:
                draw.text((x, y), ln, font=font, fill=(255, 255, 255, 255))
            cur_y += lh + line_gap

    im.convert("RGB").save(dst_path, "PNG")
    return dst_path
