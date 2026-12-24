"""Post-generation meme caption renderer (separated from image generation)."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT_CANDIDATES: tuple[str, ...] = (
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\msyh.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in FONT_CANDIDATES:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int) -> list[str]:
    lines: list[str] = []
    for raw_para in text.splitlines():
        para = raw_para.strip()
        if not para:
            continue
        buf = ""
        for ch in para:
            test = buf + ch
            bbox = draw.textbbox((0, 0), test, font=font)
            if (bbox[2] - bbox[0]) <= max_width or not buf:
                buf = test
            else:
                lines.append(buf)
                buf = ch
        if buf:
            lines.append(buf)
    return lines or [text.strip()]


def render_captioned_image(src_path: Path, dst_path: Path, style: str, text: str) -> Path:
    """Burn meme caption cleanly onto a copy of `src_path`, preserving the clean original."""
    clean_text = (text or "").strip()
    dst_path.parent.mkdir(parents=True, exist_ok=True)

    with Image.open(src_path) as im_orig:
        im = im_orig.convert("RGBA")

    if style == "none" or not clean_text:
        im.convert("RGB").save(dst_path, "PNG")
        return dst_path

    w, h = im.size
    short_side = min(w, h)
    draw = ImageDraw.Draw(im)

    if style == "redbar":
        font_size = max(24, int(short_side * 0.058))
        font = _load_font(font_size)
        pad_x = int(font_size * 0.65)
        pad_y = int(font_size * 0.36)
        margin = int(short_side * 0.04)
        lines = _wrap_text(draw, clean_text, font, max_width=int(w * 0.82))
        line_h = int(font_size * 1.24)
        text_w = max((draw.textbbox((0, 0), ln, font=font)[2] - draw.textbbox((0, 0), ln, font=font)[0]) for ln in lines)
        box_w = text_w + pad_x * 2
        box_h = line_h * len(lines) + pad_y * 2 - int(font_size * 0.16)
        draw.rounded_rectangle(
            [margin, margin, margin + box_w, margin + box_h],
            radius=max(10, int(font_size * 0.28)),
            fill=(220, 38, 38, 245),
        )
        y = margin + pad_y
        for ln in lines:
            draw.text((margin + pad_x, y), ln, font=font, fill=(255, 255, 255, 255))
            y += line_h

    elif style == "whitebar":
        font_size = max(24, int(short_side * 0.056))
        font = _load_font(font_size)
        lines = _wrap_text(draw, clean_text, font, max_width=int(w * 0.88))
        line_h = int(font_size * 1.26)
        pad_y = int(font_size * 0.55)
        bar_h = line_h * len(lines) + pad_y * 2
        canvas = Image.new("RGBA", (w, h + bar_h), (255, 255, 255, 255))
        canvas.paste(im, (0, 0))
        cdraw = ImageDraw.Draw(canvas)
        y = h + pad_y
        for ln in lines:
            bbox = cdraw.textbbox((0, 0), ln, font=font)
            tw = bbox[2] - bbox[0]
            cdraw.text(((w - tw) // 2, y), ln, font=font, fill=(18, 21, 26, 255))
            y += line_h
        im = canvas

    elif style == "topstroke":
        font_size = max(28, int(short_side * 0.068))
        font = _load_font(font_size)
        stroke_w = max(3, int(font_size * 0.09))
        lines = _wrap_text(draw, clean_text, font, max_width=int(w * 0.88))
        line_h = int(font_size * 1.24)
        y = int(h * 0.045)
        for ln in lines:
            bbox = draw.textbbox((0, 0), ln, font=font, stroke_width=stroke_w)
            tw = bbox[2] - bbox[0]
            draw.text(
                ((w - tw) // 2, y),
                ln,
                font=font,
                fill=(255, 255, 255, 255),
                stroke_width=stroke_w,
                stroke_fill=(10, 12, 16, 255),
            )
            y += line_h

    im.convert("RGB").save(dst_path, "PNG")
    return dst_path
