from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image

from app.backends import (
    _composite_white_rgb,
    _prepare_scaled_ref,
    _prepare_single_pose_char_ref,
    _prepare_style_texture_swatch,
    _use_single_pose_char_ref,
)
from app.prompt_compiler import CompiledTask


def _task(strategy: str, size: tuple[int, int], chars: list[str]) -> CompiledTask:
    return CompiledTask(
        target_char_ids=chars,
        label="t",
        reference_strategy=strategy,
        canvas_size=size,
        canvas_color=(255, 255, 255),
        reference_images=[Path("x.png")],
        instruction="",
    )


class TestSinglePoseCharRef(unittest.TestCase):
    def test_scene_canvases_always_use_one_pose(self) -> None:
        # Portrait single-character scenes used to get the full 3-view sheet and sometimes painted 2-3 copies
        for strategy in ("blank_canvas_first", "custom_single_canvas", "direct_style_embed"):
            self.assertTrue(_use_single_pose_char_ref(_task(strategy, (896, 1184), ["naiwa"]), "naiwa"), strategy)
            self.assertTrue(_use_single_pose_char_ref(_task(strategy, (1344, 768), ["naiwa"]), "naiwa"), strategy)

    def test_sticker_keeps_previous_rule(self) -> None:
        self.assertFalse(_use_single_pose_char_ref(_task("solid_white_canvas", (1024, 1024 + 160), ["naiwa"]), "naiwa"))
        self.assertTrue(_use_single_pose_char_ref(_task("solid_white_canvas", (1024, 1024), ["naiwa"]), "naiwa"))
        self.assertTrue(
            _use_single_pose_char_ref(_task("solid_white_canvas", (896, 1184), ["naiwa", "naidan"]), "naiwa")
        )
        self.assertTrue(_use_single_pose_char_ref(_task("solid_white_canvas", (896, 1184), ["naifen"]), "naifen"))

    def test_char_ref_crop_exotic_modes_exif_and_tiny_images(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)

            # 16-bit PNG with tRNS scales accurately (~32) and composites tRNS pixels to white
            im16 = Image.new("I;16", (160, 80), 8192)
            im16.putpixel((0, 0), 0)
            p16 = tmp / "sheet16.png"
            im16.save(p16, format="PNG", transparency=0)
            with Image.open(p16) as raw16:
                comp16 = _composite_white_rgb(raw16)
                self.assertEqual(comp16.getpixel((0, 0)), (255, 255, 255))
                self.assertEqual(comp16.getpixel((80, 40)), (32, 32, 32))

            # I;16L vs I;16B 2-byte tRNS byte-order
            im_l = Image.new("I;16L", (8, 8), 8192)
            im_l.putpixel((0, 0), 258)
            im_l.info["transparency"] = b"\x02\x01"
            self.assertEqual(_composite_white_rgb(im_l).getpixel((0, 0)), (255, 255, 255))
            im_b = Image.new("I;16B", (8, 8), 8192)
            im_b.putpixel((0, 0), 258)
            im_b.info["transparency"] = b"\x01\x02"
            self.assertEqual(_composite_white_rgb(im_b).getpixel((0, 0)), (255, 255, 255))

            # Float F ([0..1] + HDR with NaN), premultiplied La / RGBa, PA, RGB+tRNS, L+tRNS
            self.assertEqual(_composite_white_rgb(Image.new("F", (4, 4), 0.5)).getpixel((0, 0)), (127, 127, 127))
            im_fnan = Image.new("F", (4, 4), 300.0)
            im_fnan.putpixel((1, 0), float("nan"))
            self.assertEqual(_composite_white_rgb(im_fnan).getpixel((0, 0)), (255, 255, 255))
            self.assertEqual(_composite_white_rgb(Image.new("LA", (4, 4), (0, 0)).convert("La")).getpixel((0, 0)), (255, 255, 255))
            self.assertEqual(_composite_white_rgb(Image.new("RGBA", (4, 4), (0, 0, 0, 0)).convert("RGBa")).getpixel((0, 0)), (255, 255, 255))
            self.assertEqual(_composite_white_rgb(Image.new("RGBA", (4, 4), (0, 0, 0, 0)).convert("PA")).getpixel((0, 0)), (255, 255, 255))

            p_rgbt = tmp / "rgb_trns.png"
            im_rgbt = Image.new("RGB", (64, 64), (10, 20, 30))
            im_rgbt.putpixel((0, 0), (0, 0, 0))
            im_rgbt.save(p_rgbt, format="PNG", transparency=(0, 0, 0))
            scaled_rgbt = _prepare_scaled_ref(tmp, p_rgbt, 256)
            self.assertIsNotNone(scaled_rgbt)
            with Image.open(scaled_rgbt) as o_rgbt:
                self.assertEqual(o_rgbt.getpixel((0, 0)), (255, 255, 255))
                self.assertEqual(o_rgbt.getpixel((10, 10)), (10, 20, 30))

            # CMYK & EXIF Orientation 6 & tiny images (1x1, 2x1, 4x1, 1x5)
            p_cmyk = tmp / "cmyk.jpg"
            Image.new("CMYK", (160, 80), (0, 100, 100, 0)).save(p_cmyk, format="JPEG")
            out_cmyk = _prepare_single_pose_char_ref(tmp, p_cmyk, 256)
            self.assertIsNotNone(out_cmyk)
            with Image.open(out_cmyk) as oc:
                self.assertEqual(oc.mode, "RGB")

            im_ex = Image.new("RGB", (80, 160), (255, 255, 255))
            for y in range(60, 100):
                for x in range(20, 60):
                    im_ex.putpixel((x, y), (40, 120, 200))
            ex = im_ex.getexif()
            ex[0x0112] = 6
            p_ex = tmp / "exif6.jpg"
            im_ex.save(p_ex, format="JPEG", exif=ex)
            out_ex = _prepare_single_pose_char_ref(tmp, p_ex, 256)
            self.assertIsNotNone(out_ex)
            with Image.open(out_ex) as oe:
                self.assertEqual(oe.mode, "RGB")
                self.assertEqual(oe.width, oe.height)

            for w, h in ((1, 1), (2, 1), (4, 1), (1, 5)):
                pt = tmp / f"tiny_{w}x{h}.png"
                Image.new("RGBA", (w, h), (100, 150, 200, 128)).save(pt, format="PNG")
                o_c = _prepare_single_pose_char_ref(tmp, pt, 256)
                o_s = _prepare_style_texture_swatch(tmp, pt, (512, 512), 256)
                self.assertIsNotNone(o_c)
                with Image.open(o_c) as imc, Image.open(o_s) as ims:
                    self.assertEqual(imc.mode, "RGB")
                    self.assertEqual(ims.mode, "RGB")


if __name__ == "__main__":
    unittest.main()
