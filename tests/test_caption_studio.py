from __future__ import annotations

import base64
import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import requests
from PIL import Image, ImageChops
from playwright.sync_api import sync_playwright

from app import captioner
from app.presets_loader import load_presets
from app.server import create_server
from app.storage import StudioStorage

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_STYLES = {
    "none",
    "redbar",
    "whitebar",
    "topstroke",
    "bottom_sub",
    "meme_duet",
    "bubble",
    "blackbar",
    "polaroid",
    "burst",
}


def _images_differ(a_path: Path, b_path: Path) -> bool:
    with Image.open(a_path) as im_a, Image.open(b_path) as im_b:
        rgb_a = im_a.convert("RGB")
        rgb_b = im_b.convert("RGB")
        if rgb_a.size != rgb_b.size:
            return True
        diff = ImageChops.difference(rgb_a, rgb_b)
        return diff.getbbox() is not None


class TestCaptionStudio(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.work_dir = Path(self._tmp.name)
        self.data_dir = self.work_dir / "studio_data"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_base_image(self, name: str, size: tuple[int, int], color: tuple[int, int, int] = (72, 118, 168)) -> Path:
        p = self.work_dir / name
        Image.new("RGB", size, color).save(p, "PNG")
        return p

    def _start_server(self) -> tuple[object, str, threading.Thread]:
        server = create_server(host="127.0.0.1", port=0, repo_root=REPO_ROOT, data_dir=self.data_dir)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, f"http://127.0.0.1:{port}", thread

    def _wait_job(self, base: str, job_id: str, timeout: float = 15.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = requests.get(f"{base}/api/jobs/{job_id}", timeout=5)
            r.raise_for_status()
            job = r.json()
            if job["status"] in ("completed", "failed", "cancelled"):
                return job
            time.sleep(0.08)
        self.fail(f"Job {job_id} did not finish within {timeout}s")

    # Test 1: 10 styles (with burst), canvas sizes, append vs overlay frameMode, bubble tails, meme_duet, bottom_sub
    def test_01_ten_styles_dimensions_and_variants(self) -> None:
        self.assertEqual(captioner.VALID_CAPTION_STYLES, EXPECTED_STYLES)
        self.assertEqual(captioner.VALID_FRAME_MODES, {"append", "overlay"})
        self.assertEqual(captioner.VALID_TEXT_DIRS, {"horizontal", "vertical"})

        sizes = [
            ("1x1", (1024, 1024)),
            ("21x9", (1536, 640)),
            ("9x16", (768, 1344)),
            ("small", (180, 180)),
        ]
        for label, sz in sizes:
            src = self._make_base_image(f"base_{label}.png", sz)
            none_out = self.work_dir / f"out_{label}_none.png"
            captioner.render_captioned_image(src, none_out, "none", "不该出现")
            with Image.open(none_out) as im_none:
                self.assertEqual(im_none.size, sz)

            for style in sorted(EXPECTED_STYLES):
                out = self.work_dir / f"out_{label}_{style}.png"
                cfg = {"subText": "副标题测试"} if style in ("bottom_sub", "meme_duet", "blackbar", "polaroid") else None
                text = "蚌埠住了！" if style == "burst" else "今天也很努力"
                captioner.render_captioned_image(src, out, style, text, config=cfg)
                self.assertTrue(out.is_file(), f"Missing output for {style} @ {sz}")
                with Image.open(out) as im:
                    im.verify()
                with Image.open(out) as im:
                    out_w, out_h = im.size
                if style == "whitebar":
                    self.assertGreater(out_h, sz[1], f"whitebar append should expand height @ {sz}")
                    self.assertEqual(out_w, sz[0])
                elif style == "blackbar":
                    self.assertGreater(out_h, sz[1], f"blackbar append should expand height @ {sz}")
                    self.assertEqual(out_w, sz[0])
                elif style == "polaroid":
                    self.assertGreater(out_w, sz[0], f"polaroid append should expand width @ {sz}")
                    self.assertGreater(out_h, sz[1], f"polaroid append should expand height @ {sz}")
                elif style != "none":
                    self.assertEqual((out_w, out_h), sz, f"overlay/meme_duet should preserve size for {style} @ {sz}")
                    self.assertTrue(_images_differ(none_out, out), f"{style} @ {sz} did not alter image")

                # frameMode="overlay" strictly preserves original (w, h)
                if style in ("whitebar", "blackbar", "polaroid"):
                    out_ov = self.work_dir / f"out_{label}_{style}_overlay.png"
                    ov_cfg = {"frameMode": "overlay", "bgOpacity": 0.85}
                    if style in ("blackbar", "polaroid"):
                        ov_cfg["subText"] = "原比例覆盖"
                    captioner.render_captioned_image(src, out_ov, style, "覆盖模式测试", config=ov_cfg)
                    with Image.open(out_ov) as im_ov:
                        self.assertEqual(im_ov.size, sz, f"{style} overlay must keep original size @ {sz}")
                    self.assertTrue(_images_differ(none_out, out_ov), f"{style} overlay did not alter image")

        # Bubble 5 tail directions
        src_sq = self._make_base_image("bubble_base.png", (768, 768))
        none_sq = self.work_dir / "bubble_baseline_none.png"
        captioner.render_captioned_image(src_sq, none_sq, "none", "")
        for tail in ("down-left", "down-right", "up-left", "up-right", "none"):
            out_b = self.work_dir / f"bubble_tail_{tail}.png"
            captioner.render_captioned_image(src_sq, out_b, "bubble", "真的假的？", config={"tailDir": tail})
            with Image.open(out_b) as im:
                im.verify()
            self.assertTrue(_images_differ(none_sq, out_b), f"bubble tail={tail} matches none")

        # Burst horizontal & vertical + strokeScale 0/1/2
        burst_variants: list[Path] = []
        for idx, bcfg in enumerate((
            {"textDir": "horizontal", "strokeScale": 0.0},
            {"textDir": "horizontal", "strokeScale": 1.0},
            {"textDir": "horizontal", "strokeScale": 2.0},
            {"textDir": "vertical", "strokeScale": 1.2},
        )):
            out_bs = self.work_dir / f"burst_{idx}.png"
            captioner.render_captioned_image(src_sq, out_bs, "burst", "蚌埠住了！\n急了", config=bcfg)
            with Image.open(out_bs) as im:
                im.verify()
            self.assertTrue(_images_differ(none_sq, out_bs))
            burst_variants.append(out_bs)
        self.assertTrue(_images_differ(burst_variants[0], burst_variants[1]))
        self.assertTrue(_images_differ(burst_variants[1], burst_variants[2]))
        self.assertTrue(_images_differ(burst_variants[1], burst_variants[3]))

        # meme_duet dual-line and single-line
        out_duet_both = self.work_dir / "duet_both.png"
        out_duet_one = self.work_dir / "duet_one.png"
        captioner.render_captioned_image(src_sq, out_duet_both, "meme_duet", "周一早上的我", config={"subText": "灵魂已经先睡了"})
        captioner.render_captioned_image(src_sq, out_duet_one, "meme_duet", "只写上面这一句")
        self.assertTrue(_images_differ(out_duet_both, out_duet_one))

        # bottom_sub primary + secondary line
        out_sub_both = self.work_dir / "sub_both.png"
        out_sub_one = self.work_dir / "sub_one.png"
        captioner.render_captioned_image(src_sq, out_sub_both, "bottom_sub", "晚风吹过路口", config={"subText": "Still vibing quietly"})
        captioner.render_captioned_image(src_sq, out_sub_one, "bottom_sub", "晚风吹过路口")
        self.assertTrue(_images_differ(out_sub_both, out_sub_one))

    # Test 2: fonts, scales, strokeScale, vertical text/punctuation, custom colors, and ValueError validation
    def test_02_fonts_scales_colors_and_validation(self) -> None:
        src = self._make_base_image("font_base.png", (640, 640))
        for font_family in ("sans", "serif", "kaiti", "modern"):
            out = self.work_dir / f"font_{font_family}.png"
            captioner.render_captioned_image(
                src,
                out,
                "redbar",
                "测试字体排版效果",
                config={"fontFamily": font_family, "fontScale": 1.0},
            )
            with Image.open(out) as im:
                im.verify()

        out_small = self.work_dir / "scale_06.png"
        out_big = self.work_dir / "scale_15.png"
        captioner.render_captioned_image(src, out_small, "topstroke", "缩放字号", config={"fontScale": 0.6})
        captioner.render_captioned_image(src, out_big, "topstroke", "缩放字号", config={"fontScale": 1.5})
        self.assertTrue(_images_differ(out_small, out_big))

        # strokeScale 0.0 vs 1.0 vs 2.0 on topstroke and redbar (>0 adds contrast outline!)
        for style in ("topstroke", "redbar"):
            s0 = self.work_dir / f"{style}_stroke_0.png"
            s1 = self.work_dir / f"{style}_stroke_1.png"
            s2 = self.work_dir / f"{style}_stroke_2.png"
            captioner.render_captioned_image(src, s0, style, "描边粗细", config={"strokeScale": 0.0})
            captioner.render_captioned_image(src, s1, style, "描边粗细", config={"strokeScale": 1.0})
            captioner.render_captioned_image(src, s2, style, "描边粗细", config={"strokeScale": 2.0})
            self.assertTrue(_images_differ(s0, s1), f"{style} strokeScale 0 vs 1 identical")
            self.assertTrue(_images_differ(s1, s2), f"{style} strokeScale 1 vs 2 identical")

        # Vertical Chinese text with punctuation mapping & multi-column layout
        for style in ("redbar", "topstroke", "bottom_sub", "bubble", "burst"):
            oh = self.work_dir / f"dir_{style}_h.png"
            ov = self.work_dir / f"dir_{style}_v.png"
            sample = "（第一列）……\n「第二列」～！"
            captioner.render_captioned_image(src, oh, style, sample, config={"textDir": "horizontal", "subText": "副列"})
            captioner.render_captioned_image(src, ov, style, sample, config={"textDir": "vertical", "subText": "副列"})
            with Image.open(ov) as im:
                im.verify()
            self.assertTrue(_images_differ(oh, ov), f"{style} vertical matches horizontal")

        out_color = self.work_dir / "custom_color.png"
        out_default = self.work_dir / "default_color.png"
        captioner.render_captioned_image(
            src,
            out_color,
            "redbar",
            "自定义配色",
            config={"textColor": "#FFE066", "accentColor": "#1E3A8A"},
        )
        captioner.render_captioned_image(src, out_default, "redbar", "自定义配色")
        self.assertTrue(_images_differ(out_color, out_default))

        # Invalid style prefix compatibility (including removed legacy ink_stamp)
        for bad_style in ("not_a_style", "ink_stamp"):
            with self.assertRaisesRegex(ValueError, "不支持的后期配字样式："):
                captioner.normalize_caption_config(bad_style, "abc")

        invalid_configs = [
            ("redbar", "ok", {"textColor": "red"}),
            ("redbar", "ok", {"accentColor": "#12345"}),
            ("redbar", "ok", {"fontFamily": "comic_invalid"}),
            ("redbar", "ok", {"fontScale": float("nan")}),
            ("redbar", "ok", {"fontScale": float("inf")}),
            ("redbar", "ok", {"fontScale": True}),
            ("redbar", "ok", {"strokeScale": float("nan")}),
            ("redbar", "ok", {"strokeScale": float("inf")}),
            ("redbar", "ok", {"strokeScale": True}),
            ("redbar", "ok", {"frameMode": "stretch"}),
            ("redbar", "ok", {"textDir": "diagonal"}),
            ("redbar", "ok", {"posX": True}),
            ("redbar", "ok", {"posY": float("nan")}),
            ("redbar", "ok", {"tailDir": "sideways"}),
            ("redbar", "bad\x00text", None),
            ("bottom_sub", "ok", {"subText": "bad\x00sub"}),
            ("none", "", {"extraLayers": [{"style": "bubble", "text": f"L{i}"} for i in range(5)]}),
            ("none", "", {"extraLayers": [{"style": "whitebar", "text": "frame forbidden"}]}),
            ("none", "", {"extraLayers": [{"style": "polaroid", "text": "frame forbidden"}]}),
            ("none", "", {"extraLayers": [{"style": "blackbar", "text": "frame forbidden"}]}),
            ("none", "", {"extraLayers": [{"style": "meme_duet", "text": "frame forbidden"}]}),
            ("none", "", {"extraLayers": [{"style": "ink_stamp", "text": "legacy forbidden"}]}),
            ("none", "", "not_a_dict"),
        ]
        for style, text, cfg in invalid_configs:
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {(style, text, cfg)}"):
                captioner.normalize_caption_config(style, text, cfg)  # type: ignore[arg-type]

        clamped_low = captioner.normalize_caption_config("redbar", "ok", {"fontScale": 0.1, "strokeScale": -1.0})
        clamped_high = captioner.normalize_caption_config("redbar", "ok", {"fontScale": 5.0, "strokeScale": 9.0})
        self.assertGreaterEqual(clamped_low["fontScale"], 0.5)
        self.assertLessEqual(clamped_high["fontScale"], 2.0)
        self.assertGreaterEqual(clamped_low["strokeScale"], 0.0)
        self.assertLessEqual(clamped_high["strokeScale"], 2.5)

        # Inline mixed font sizes (textSpans & subTextSpans)
        # 1. All 9 text styles horizontal @ 1024x1024 and 180x180
        for sz_label, sz in (("sq", (1024, 1024)), ("sm", (180, 180))):
            sp_src = self._make_base_image(f"span_src_{sz_label}.png", sz)
            for style in sorted(EXPECTED_STYLES - {"none"}):
                plain_p = self.work_dir / f"span_{sz_label}_{style}_plain.png"
                mix_p = self.work_dir / f"span_{sz_label}_{style}_mix.png"
                base_cfg = {"subText": "副标题测试"} if style in ("bottom_sub", "meme_duet", "blackbar", "polaroid") else None
                mix_cfg = dict(base_cfg or {})
                mix_cfg["textSpans"] = [{"start": 1, "end": 5, "scale": 1.8}]
                captioner.render_captioned_image(sp_src, plain_p, style, "你追不上我", config=base_cfg)
                captioner.render_captioned_image(sp_src, mix_p, style, "你追不上我", config=mix_cfg)
                with Image.open(mix_p) as im_m:
                    im_m.verify()
                self.assertTrue(_images_differ(plain_p, mix_p), f"{style} @ {sz} textSpans had no visual effect")

        # 2. All 5 overlay styles vertical textSpans
        for style in ("redbar", "topstroke", "bottom_sub", "bubble", "burst"):
            vp = self.work_dir / f"vspan_{style}_plain.png"
            vm = self.work_dir / f"vspan_{style}_mix.png"
            captioner.render_captioned_image(src, vp, style, "你追不上我", config={"textDir": "vertical"})
            captioner.render_captioned_image(
                src,
                vm,
                style,
                "你追不上我",
                config={"textDir": "vertical", "textSpans": [{"start": 2, "end": 4, "scale": 1.8}]},
            )
            with Image.open(vm) as im_vm:
                im_vm.verify()
            self.assertTrue(_images_differ(vp, vm), f"{style} vertical textSpans had no visual effect")

        # 3. Dual-line subTextSpans
        for style in ("bottom_sub", "meme_duet", "blackbar", "polaroid"):
            sp_p = self.work_dir / f"subspan_{style}_plain.png"
            sp_m = self.work_dir / f"subspan_{style}_mix.png"
            captioner.render_captioned_image(src, sp_p, style, "上句铺垫", config={"subText": "下句反转啦"})
            captioner.render_captioned_image(
                src,
                sp_m,
                style,
                "上句铺垫",
                config={"subText": "下句反转啦", "subTextSpans": [{"start": 2, "end": 5, "scale": 1.7}]},
            )
            self.assertTrue(_images_differ(sp_p, sp_m), f"{style} subTextSpans had no visual effect")

        # 4. Emoji code-point alignment, overlap override, adjacent merge, default filter
        emoji_norm = captioner.normalize_caption_config(
            "redbar",
            "😀追不上我",
            {"textSpans": [{"start": 1, "end": 4, "scale": 1.8}]},
        )
        self.assertEqual(emoji_norm["textSpans"], [{"start": 1, "end": 4, "scale": 1.8}])
        overlap_norm = captioner.normalize_caption_config(
            "redbar",
            "一二三四五",
            {
                "textSpans": [
                    {"start": 0, "end": 4, "scale": 1.5},
                    {"start": 2, "end": 5, "scale": 1.8},
                ]
            },
        )
        self.assertEqual(
            overlap_norm["textSpans"],
            [{"start": 0, "end": 2, "scale": 1.5}, {"start": 2, "end": 5, "scale": 1.8}],
        )
        merge_norm = captioner.normalize_caption_config(
            "redbar",
            "一二三四",
            {
                "textSpans": [
                    {"start": 0, "end": 2, "scale": 1.6},
                    {"start": 2, "end": 4, "scale": 1.6},
                ]
            },
        )
        self.assertEqual(merge_norm["textSpans"], [{"start": 0, "end": 4, "scale": 1.6}])
        default_norm = captioner.normalize_caption_config(
            "redbar",
            "一二三",
            {"textSpans": [{"start": 0, "end": 2, "scale": 1.0}]},
        )
        self.assertEqual(default_norm["textSpans"], [])

        # 5. Invalid textSpans raise ValueError
        bad_span_cases = [
            "not_a_list",
            [{"start": 0, "end": 1, "scale": 1.5}] * 25,
            ["not_a_dict"],
            [{"start": True, "end": 2, "scale": 1.5}],
            [{"start": 0, "end": 2.5, "scale": 1.5}],
            [{"start": "0", "end": 2, "scale": 1.5}],
            [{"start": 0, "end": 2, "scale": True}],
            [{"start": 0, "end": 2, "scale": float("nan")}],
            [{"start": 0, "end": 2, "scale": float("inf")}],
            [{"start": 0, "end": 2, "color": "nothex"}],
            [{"start": 0, "end": 2, "color": "#123"}],
            [{"start": 0, "end": 2, "color": 123}],
            [{"start": 0, "end": 2, "color": True}],
        ]
        for bad_spans in bad_span_cases:
            with self.assertRaises(ValueError, msg=f"Expected ValueError for textSpans={bad_spans!r}"):
                captioner.normalize_caption_config("redbar", "测试文本", {"textSpans": bad_spans})
        # Invalid span color must still raise ValueError even on empty text
        with self.assertRaises(ValueError):
            captioner.normalize_caption_config("redbar", "", {"textSpans": [{"start": 0, "end": 1, "color": "nothex"}]})

        # 6. Round 6 composable inline text coloring (independent of scale)
        color_only_norm = captioner.normalize_caption_config(
            "redbar",
            "一二三四五",
            {"textSpans": [{"start": 1, "end": 4, "color": "#EF4444"}]},
        )
        self.assertEqual(
            color_only_norm["textSpans"],
            [{"start": 1, "end": 4, "scale": 1.0, "color": "#EF4444"}],
        )
        comp_norm = captioner.normalize_caption_config(
            "redbar",
            "一二三四五六",
            {
                "textSpans": [
                    {"start": 0, "end": 4, "scale": 1.8},
                    {"start": 2, "end": 6, "color": "#EF4444"},
                ]
            },
        )
        self.assertEqual(
            comp_norm["textSpans"],
            [
                {"start": 0, "end": 2, "scale": 1.8},
                {"start": 2, "end": 4, "scale": 1.8, "color": "#EF4444"},
                {"start": 4, "end": 6, "scale": 1.0, "color": "#EF4444"},
            ],
        )
        clear_col_keep_sc = captioner.normalize_caption_config(
            "redbar",
            "一二三四五六",
            {
                "textSpans": [
                    {"start": 0, "end": 4, "scale": 1.8},
                    {"start": 2, "end": 6, "color": "#EF4444"},
                    {"start": 2, "end": 4, "color": ""},
                ]
            },
        )
        self.assertEqual(
            clear_col_keep_sc["textSpans"],
            [
                {"start": 0, "end": 4, "scale": 1.8},
                {"start": 4, "end": 6, "scale": 1.0, "color": "#EF4444"},
            ],
        )
        drop_both = captioner.normalize_caption_config(
            "redbar",
            "一二三四",
            {
                "textSpans": [
                    {"start": 0, "end": 2, "scale": 1.6, "color": "#38BDF8"},
                    {"start": 0, "end": 2, "scale": 1.0, "color": ""},
                ]
            },
        )
        self.assertEqual(drop_both["textSpans"], [])

        # 7. Round 7 whole-layer fontBold + 4-attribute inline font & bold composition
        # Whole-layer fontBold=False vs True across 4 font families at 640x640 and 180x180
        for sz_label, sz in (("md", (640, 640)), ("sm", (180, 180))):
            b_src = self._make_base_image(f"bold_src_{sz_label}.png", sz)
            for fam in ("sans", "serif", "kaiti", "modern"):
                reg_p = self.work_dir / f"bold_{sz_label}_{fam}_reg.png"
                bld_p = self.work_dir / f"bold_{sz_label}_{fam}_bld.png"
                captioner.render_captioned_image(b_src, reg_p, "redbar", "测试加粗效果", config={"fontFamily": fam, "fontBold": False})
                captioner.render_captioned_image(b_src, bld_p, "redbar", "测试加粗效果", config={"fontFamily": fam, "fontBold": True})
                with Image.open(bld_p) as im_b:
                    im_b.verify()
                self.assertTrue(_images_differ(reg_p, bld_p), f"{fam} @ {sz} fontBold False vs True identical")

        # Per-span font & bold across 9 horizontal styles, 5 vertical overlays, and 4 dual-line subTextSpans
        for style in sorted(EXPECTED_STYLES - {"none"}):
            fp_plain = self.work_dir / f"hfb_{style}_plain.png"
            fp_mix = self.work_dir / f"hfb_{style}_mix.png"
            b_cfg = {"subText": "副标题测试"} if style in ("bottom_sub", "meme_duet", "blackbar", "polaroid") else None
            m_cfg = dict(b_cfg or {})
            m_cfg["textSpans"] = [
                {"start": 0, "end": 2, "font": "kaiti", "bold": True},
                {"start": 3, "end": 5, "font": "serif", "bold": False},
            ]
            captioner.render_captioned_image(src, fp_plain, style, "你追不上我", config=b_cfg)
            captioner.render_captioned_image(src, fp_mix, style, "你追不上我", config=m_cfg)
            with Image.open(fp_mix) as im_fb:
                im_fb.verify()
            self.assertTrue(_images_differ(fp_plain, fp_mix), f"{style} horizontal font/bold textSpans identical")

            # Also verify bold=False override on fontBold=True layer
            fb_base = self.work_dir / f"hfb_unbold_{style}_base.png"
            fb_ovr = self.work_dir / f"hfb_unbold_{style}_ovr.png"
            ub_cfg = dict(b_cfg or {})
            ub_cfg["fontBold"] = True
            uo_cfg = dict(ub_cfg)
            uo_cfg["textSpans"] = [{"start": 1, "end": 4, "bold": False}]
            captioner.render_captioned_image(src, fb_base, style, "你追不上我", config=ub_cfg)
            captioner.render_captioned_image(src, fb_ovr, style, "你追不上我", config=uo_cfg)
            self.assertTrue(_images_differ(fb_base, fb_ovr), f"{style} bold=False override on fontBold=True identical")

        for style in ("redbar", "topstroke", "bottom_sub", "bubble", "burst"):
            vfb_p = self.work_dir / f"vfb_{style}_plain.png"
            vfb_m = self.work_dir / f"vfb_{style}_mix.png"
            captioner.render_captioned_image(src, vfb_p, style, "你追不上我", config={"textDir": "vertical"})
            captioner.render_captioned_image(
                src,
                vfb_m,
                style,
                "你追不上我",
                config={
                    "textDir": "vertical",
                    "textSpans": [{"start": 1, "end": 4, "font": "kaiti", "bold": True}],
                },
            )
            with Image.open(vfb_m) as im_vfb:
                im_vfb.verify()
            self.assertTrue(_images_differ(vfb_p, vfb_m), f"{style} vertical font/bold textSpans identical")

        for style in ("bottom_sub", "meme_duet", "blackbar", "polaroid"):
            sfb_p = self.work_dir / f"sfb_{style}_plain.png"
            sfb_m = self.work_dir / f"sfb_{style}_mix.png"
            captioner.render_captioned_image(src, sfb_p, style, "上句铺垫", config={"subText": "下句反转啦"})
            captioner.render_captioned_image(
                src,
                sfb_m,
                style,
                "上句铺垫",
                config={"subText": "下句反转啦", "subTextSpans": [{"start": 2, "end": 5, "font": "modern", "bold": True}]},
            )
            self.assertTrue(_images_differ(sfb_p, sfb_m), f"{style} subTextSpans font/bold identical")

        # 4-attribute independent composition & reset semantics (including bold:"" sentinel)
        comp4 = captioner.normalize_caption_config(
            "redbar",
            "一二三四五六",
            {
                "textSpans": [
                    {"start": 0, "end": 4, "scale": 1.6, "color": "#EF4444"},
                    {"start": 2, "end": 6, "font": "kaiti", "bold": True},
                ]
            },
        )
        self.assertEqual(
            comp4["textSpans"],
            [
                {"start": 0, "end": 2, "scale": 1.6, "color": "#EF4444"},
                {"start": 2, "end": 4, "scale": 1.6, "color": "#EF4444", "font": "kaiti", "bold": True},
                {"start": 4, "end": 6, "scale": 1.0, "font": "kaiti", "bold": True},
            ],
        )
        reset_fb = captioner.normalize_caption_config(
            "redbar",
            "一二三四",
            {
                "textSpans": [
                    {"start": 0, "end": 4, "scale": 1.5, "color": "#38BDF8", "font": "serif", "bold": True},
                    {"start": 0, "end": 2, "font": "", "bold": None},
                    {"start": 2, "end": 4, "bold": ""},
                ]
            },
        )
        self.assertEqual(
            reset_fb["textSpans"],
            [
                {"start": 0, "end": 2, "scale": 1.5, "color": "#38BDF8"},
                {"start": 2, "end": 4, "scale": 1.5, "color": "#38BDF8", "font": "serif"},
            ],
        )
        drop_all_4 = captioner.normalize_caption_config(
            "redbar",
            "一二三",
            {
                "textSpans": [
                    {"start": 0, "end": 2, "scale": 1.4, "color": "#DC2626", "font": "kaiti", "bold": True},
                    {"start": 0, "end": 2, "scale": 1.0, "color": "", "font": "", "bold": None},
                ]
            },
        )
        self.assertEqual(drop_all_4["textSpans"], [])

        # Invalid fontBold, span font, and span bold raise ValueError (including on empty text)
        for bad_fb in ("yes", 123):
            with self.assertRaises(ValueError):
                captioner.normalize_caption_config("redbar", "", {"fontBold": bad_fb})
        for bad_sp in (
            {"start": 0, "end": 1, "font": "comic"},
            {"start": 0, "end": 1, "font": 123},
            {"start": 0, "end": 1, "font": True},
            {"start": 0, "end": 1, "bold": "yes"},
            {"start": 0, "end": 1, "bold": 1},
        ):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad_sp!r}"):
                captioner.normalize_caption_config("redbar", "", {"textSpans": [bad_sp]})

        # Horizontal multi-color across all 9 active styles
        for style in sorted(EXPECTED_STYLES - {"none"}):
            cp_plain = self.work_dir / f"hcol_{style}_plain.png"
            cp_mix = self.work_dir / f"hcol_{style}_mix.png"
            b_cfg = {"subText": "副标题测试"} if style in ("bottom_sub", "meme_duet", "blackbar", "polaroid") else None
            m_cfg = dict(b_cfg or {})
            m_cfg["textSpans"] = [
                {"start": 0, "end": 2, "color": "#38BDF8"},
                {"start": 3, "end": 5, "scale": 1.5, "color": "#EF4444"},
            ]
            captioner.render_captioned_image(src, cp_plain, style, "你追不上我", config=b_cfg)
            captioner.render_captioned_image(src, cp_mix, style, "你追不上我", config=m_cfg)
            with Image.open(cp_mix) as im_cm:
                im_cm.verify()
            self.assertTrue(_images_differ(cp_plain, cp_mix), f"{style} horizontal color textSpans had no visual effect")

        # Vertical multi-color across all 5 overlay styles
        for style in ("redbar", "topstroke", "bottom_sub", "bubble", "burst"):
            vp_plain = self.work_dir / f"vcol_{style}_plain.png"
            vp_mix = self.work_dir / f"vcol_{style}_mix.png"
            captioner.render_captioned_image(src, vp_plain, style, "你追不上我", config={"textDir": "vertical"})
            captioner.render_captioned_image(
                src,
                vp_mix,
                style,
                "你追不上我",
                config={
                    "textDir": "vertical",
                    "textSpans": [{"start": 2, "end": 4, "scale": 1.5, "color": "#EF4444"}],
                },
            )
            with Image.open(vp_mix) as im_vcm:
                im_vcm.verify()
            self.assertTrue(_images_differ(vp_plain, vp_mix), f"{style} vertical color textSpans had no visual effect")

        # Dual-line subTextSpans coloring
        for style in ("bottom_sub", "meme_duet", "blackbar", "polaroid"):
            sub_plain = self.work_dir / f"subcol_{style}_plain.png"
            sub_mix = self.work_dir / f"subcol_{style}_mix.png"
            captioner.render_captioned_image(src, sub_plain, style, "上句铺垫", config={"subText": "下句反转啦"})
            captioner.render_captioned_image(
                src,
                sub_mix,
                style,
                "上句铺垫",
                config={"subText": "下句反转啦", "subTextSpans": [{"start": 2, "end": 5, "color": "#38BDF8"}]},
            )
            with Image.open(sub_mix) as im_sc:
                im_sc.verify()
            self.assertTrue(_images_differ(sub_plain, sub_mix), f"{style} subTextSpans color had no visual effect")

    # Test 3: extraLayers (2-4 layers), layered sprite zero-disk preview (plateDataUrl + spriteDataUrl + sx/sy/sw/sh/mx/my)
    def test_03_extra_layers_and_zero_disk_preview(self) -> None:
        src = self._make_base_image("layers_base.png", (896, 1184))
        cfg = {
            "style": "none",
            "text": "",
            "extraLayers": [
                {"id": "l1", "style": "bubble", "text": "你先说", "posX": 0.2, "posY": 0.2, "tailDir": "down-left"},
                {"id": "l2", "style": "bubble", "text": "你先说吧", "posX": 0.8, "posY": 0.55, "tailDir": "down-right"},
                {"id": "l3", "style": "burst", "text": "急了！", "posX": 0.88, "posY": 0.12, "textDir": "vertical"},
                {"id": "l4", "style": "bottom_sub", "text": "两个人都不想先开口", "posX": 0.5, "posY": 0.92},
            ],
        }
        before_files = set(self.work_dir.rglob("*"))
        preview = captioner.render_caption_preview(src, "none", "", config=cfg, max_side=960)
        after_files = set(self.work_dir.rglob("*"))
        self.assertEqual(before_files, after_files, "render_caption_preview must not write temporary files to disk")

        self.assertTrue(str(preview["dataUrl"]).startswith("data:image/png;base64,"))
        self.assertTrue(str(preview["plateDataUrl"]).startswith("data:image/png;base64,"))
        for key in ("dataUrl", "plateDataUrl"):
            raw_png = base64.b64decode(preview[key].split(",", 1)[1])
            with Image.open(io.BytesIO(raw_png)) as im:
                self.assertEqual(im.size, (preview["width"], preview["height"]))
        self.assertLessEqual(max(preview["width"], preview["height"]), 960)

        boxes = preview["boxes"]
        self.assertEqual(len(boxes), 4)
        for idx, box in enumerate(boxes, start=1):
            self.assertEqual(box["layerIndex"], idx)
            self.assertEqual(box["kind"], "extra")
            self.assertTrue(box["draggable"])
            self.assertGreaterEqual(box["x"], 0.0)
            self.assertGreaterEqual(box["y"], 0.0)
            self.assertGreater(box["w"], 0.0)
            self.assertGreater(box["h"], 0.0)
            self.assertLessEqual(box["x"] + box["w"], 1.0001)
            self.assertLessEqual(box["y"] + box["h"], 1.0001)
            # Layered sprite fields for 60fps dragging
            self.assertTrue(str(box["spriteDataUrl"]).startswith("data:image/png;base64,"))
            for field in ("sx", "sy", "sw", "sh", "mx", "my"):
                self.assertIn(field, box)
                self.assertGreaterEqual(box[field], 0.0)
            self.assertGreater(box["sw"], 0.0)
            self.assertGreater(box["sh"], 0.0)
            self.assertLessEqual(box["sx"] + box["sw"], 1.0001)
            self.assertLessEqual(box["sy"] + box["sh"], 1.0001)

        # Frame style (polaroid append) + extra layer normalized boxes check
        prev_frame = captioner.render_caption_preview(
            src,
            "polaroid",
            "夏日海风",
            config={
                "frameMode": "append",
                "subText": "2026.08",
                "extraLayers": [{"style": "burst", "text": "好热啊", "posX": 0.7, "posY": 0.2}],
            },
        )
        self.assertEqual(len(prev_frame["boxes"]), 2)
        for box in prev_frame["boxes"]:
            self.assertGreaterEqual(box["x"], 0.0)
            self.assertGreaterEqual(box["y"], 0.0)
            self.assertGreater(box["w"], 0.0)
            self.assertGreater(box["h"], 0.0)
            self.assertLessEqual(box["x"] + box["w"], 1.0001)
            self.assertLessEqual(box["y"] + box["h"], 1.0001)

        # Preview with enlarged textSpans still wraps sprite cleanly & writes zero temp files
        before_span_files = set(self.work_dir.rglob("*"))
        span_prev = captioner.render_caption_preview(
            src,
            "bubble",
            "表面认真开会",
            config={"textSpans": [{"start": 4, "end": 6, "scale": 1.9}]},
            max_side=960,
        )
        self.assertEqual(before_span_files, set(self.work_dir.rglob("*")))
        self.assertEqual(len(span_prev["boxes"]), 1)
        sb = span_prev["boxes"][0]
        self.assertTrue(str(sb["spriteDataUrl"]).startswith("data:image/png;base64,"))
        self.assertGreater(sb["sw"], 0.0)
        self.assertGreater(sb["sh"], 0.0)
        self.assertLessEqual(sb["sx"] + sb["sw"], 1.0001)
        self.assertLessEqual(sb["sy"] + sb["sh"], 1.0001)

        # Storage clear removes old captioned PNG file
        from tests._mock_cloud import LocalMockCloudServer

        server, base, thread = self._start_server()
        mock_cloud = None
        try:
            mock_cloud = LocalMockCloudServer().start()
            mock_cloud.configure_server(server)
            boot = requests.get(f"{base}/api/bootstrap", timeout=20).json()
            work_id = boot["sessions"][0]["runs"][0]["items"][0]["id"]
            applied = requests.post(
                f"{base}/api/works/{work_id}/caption",
                json={"captionStyle": "bubble", "captionText": "临时文字", "captionConfig": cfg},
                timeout=5,
            )
            self.assertEqual(applied.status_code, 200)
            cap_url = applied.json()["captionedImage"]
            self.assertTrue(cap_url.startswith("data/captioned/"))
            cap_path = server.storage.resolve_media_url(cap_url)
            self.assertIsNotNone(cap_path)
            self.assertTrue(cap_path.is_file())

            cleared = requests.post(
                f"{base}/api/works/{work_id}/caption",
                json={"captionStyle": "none", "captionText": ""},
                timeout=5,
            )
            self.assertEqual(cleared.status_code, 200)
            cdata = cleared.json()
            self.assertEqual(cdata["captionStyle"], "none")
            self.assertEqual(cdata["captionText"], "")
            self.assertEqual(cdata["captionedImage"], "")
            self.assertIsNone(cdata.get("captionConfig"))
            self.assertFalse(cap_path.exists(), "Old captioned PNG should be removed after clearing caption")
        finally:
            if mock_cloud is not None:
                mock_cloud.stop()
            server.shutdown_workers(timeout=2.0)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    # Test 4: Legacy migration (ink_stamp -> burst), APIs with frameMode/textDir/strokeScale, rollback, isolation, reroll
    def test_04_backend_apis_migration_rollback_isolation_and_reroll(self) -> None:
        # Verify StudioStorage migrates legacy ink_stamp -> burst on sessions.json load
        with tempfile.TemporaryDirectory() as mig_tmp:
            mig_dir = Path(mig_tmp) / "studio_data"
            st_init = StudioStorage(REPO_ROOT, load_presets(REPO_ROOT), data_dir=mig_dir)
            raw_sessions = json.loads(st_init._sessions_file.read_text(encoding="utf-8"))
            target_item = raw_sessions[0]["runs"][0]["items"][0]
            target_item["captionStyle"] = "ink_stamp"
            target_item["captionConfig"] = {
                "style": "ink_stamp",
                "text": "旧版印章",
                "extraLayers": [{"id": "old1", "style": "ink_stamp", "text": "角标"}],
            }
            st_init._sessions_file.write_text(json.dumps(raw_sessions, ensure_ascii=False), encoding="utf-8")

            st_reloaded = StudioStorage(REPO_ROOT, load_presets(REPO_ROOT), data_dir=mig_dir)
            migrated = st_reloaded.find_work(target_item["id"])[2]
            self.assertEqual(migrated["captionStyle"], "burst")
            self.assertEqual(migrated["captionConfig"]["style"], "burst")
            self.assertEqual(migrated["captionConfig"]["extraLayers"][0]["style"], "burst")

        from tests._mock_cloud import LocalMockCloudServer

        server, base, thread = self._start_server()
        mock_cloud = None
        try:
            mock_cloud = LocalMockCloudServer().start()
            mock_cloud.configure_server(server)
            boot = requests.get(f"{base}/api/bootstrap", timeout=20).json()
            all_ids = [
                it["id"]
                for sess in boot["sessions"]
                for run in sess.get("runs", [])
                for it in run.get("items", [])
            ]
            self.assertGreaterEqual(len(all_ids), 2)
            wid1, wid2 = all_ids[0], all_ids[1]

            # caption-preview: 200 (with frameMode/textDir/strokeScale + sprites) / 404 / 400 (including ink_stamp)
            prev_ok = requests.post(
                f"{base}/api/works/{wid1}/caption-preview",
                json={
                    "captionStyle": "polaroid",
                    "captionText": "覆盖预览",
                    "captionConfig": {
                        "frameMode": "overlay",
                        "strokeScale": 0.8,
                        "extraLayers": [{"style": "burst", "text": "竖排！", "textDir": "vertical", "strokeScale": 1.6}],
                    },
                },
                timeout=5,
            )
            self.assertEqual(prev_ok.status_code, 200)
            pj = prev_ok.json()
            self.assertTrue(pj["dataUrl"].startswith("data:image/png;base64,"))
            self.assertTrue(pj["plateDataUrl"].startswith("data:image/png;base64,"))
            self.assertEqual(len(pj["boxes"]), 2)
            self.assertTrue(pj["boxes"][1]["spriteDataUrl"].startswith("data:image/png;base64,"))

            self.assertEqual(
                requests.post(
                    f"{base}/api/works/w_does_not_exist_999/caption-preview",
                    json={"captionStyle": "redbar", "captionText": "不存在"},
                    timeout=5,
                ).status_code,
                404,
            )
            for bad_payload in (
                {"captionStyle": "redbar", "captionText": "非法", "captionConfig": {"textColor": "nothex"}},
                {"captionStyle": "ink_stamp", "captionText": "旧样式"},
                {"captionStyle": "polaroid", "captionText": "坏模式", "captionConfig": {"frameMode": "invalid"}},
                {"captionStyle": "burst", "captionText": "坏方向", "captionConfig": {"textDir": "slant"}},
                {"captionStyle": "redbar", "captionText": "坏片段色", "captionConfig": {"textSpans": [{"start": 0, "end": 1, "color": "nothex"}]}},
                {"captionStyle": "redbar", "captionText": "坏整层粗", "captionConfig": {"fontBold": "yes"}},
                {"captionStyle": "redbar", "captionText": "坏片段字", "captionConfig": {"textSpans": [{"start": 0, "end": 1, "font": "comic"}]}},
                {"captionStyle": "redbar", "captionText": "坏片段粗", "captionConfig": {"textSpans": [{"start": 0, "end": 1, "bold": "yes"}]}},
            ):
                self.assertEqual(
                    requests.post(f"{base}/api/works/{wid1}/caption-preview", json=bad_payload, timeout=5).status_code,
                    400,
                )

            # batch-caption: apply -> rollback -> clear
            batch_ok = requests.post(
                f"{base}/api/works/batch-caption",
                json={
                    "workIds": [wid1, wid2],
                    "captionStyle": "bottom_sub",
                    "captionText": "同组批量配字",
                    "captionConfig": {"subText": "Batch sync", "fontFamily": "sans", "strokeScale": 1.4},
                },
                timeout=5,
            )
            self.assertEqual(batch_ok.status_code, 200)
            bj = batch_ok.json()
            self.assertEqual(bj["updated"], 2)
            old_paths = []
            for item in bj["items"]:
                self.assertEqual(item["captionStyle"], "bottom_sub")
                self.assertTrue(item["captionedImage"].startswith("data/captioned/"))
                self.assertEqual(item["captionConfig"]["subText"], "Batch sync")
                self.assertAlmostEqual(item["captionConfig"]["strokeScale"], 1.4, places=2)
                old_paths.append(server.storage.resolve_media_url(item["captionedImage"]))

            cap_dir = server.storage.captioned_dir
            before_files = set(cap_dir.glob("*.png"))
            before_w1 = server.storage.find_work(wid1)[2].copy()
            before_w2 = server.storage.find_work(wid2)[2].copy()
            real_render = captioner.render_captioned_image
            call_count = {"n": 0}

            def _fail_second(*args, **kwargs):
                call_count["n"] += 1
                if call_count["n"] == 2:
                    raise RuntimeError("simulated batch failure")
                return real_render(*args, **kwargs)

            with mock.patch("app.storage.render_captioned_image", side_effect=_fail_second):
                with self.assertRaises(RuntimeError):
                    server.storage.batch_apply_work_caption([wid1, wid2], "redbar", "不该落盘")

            self.assertEqual(set(cap_dir.glob("*.png")), before_files, "Rollback left orphan PNG files")
            self.assertEqual(server.storage.find_work(wid1)[2]["captionText"], before_w1["captionText"])
            self.assertEqual(server.storage.find_work(wid2)[2]["captionText"], before_w2["captionText"])

            batch_clear = requests.post(
                f"{base}/api/works/batch-caption",
                json={"workIds": [wid1, wid2], "captionStyle": "none", "captionText": ""},
                timeout=5,
            )
            self.assertEqual(batch_clear.status_code, 200)
            for p in old_paths:
                if p is not None:
                    self.assertFalse(p.exists())

            # POST /api/generate with postCaption: MUST NOT leak into prompt_compiler instruction
            secret_caption = "绝不能进生图词XYZ"
            captured_instructions: list[str] = []
            from app import server as server_mod

            orig_compile = server_mod.compile_generation_tasks

            def _spy_compile(*args, **kwargs):
                tasks = orig_compile(*args, **kwargs)
                for t in tasks:
                    captured_instructions.append(t.instruction)
                return tasks

            with mock.patch("app.server.compile_generation_tasks", side_effect=_spy_compile):
                gen_resp = requests.post(
                    f"{base}/api/generate",
                    json={
                        "charIds": ["naiwa"],
                        "genMode": "single",
                        "genCount": 1,
                        "styleMode": "world",
                        "worldId": "azure_horizon",
                        "ratio": "3:4",
                        "scene": "站在海边吹风",
                        "channel": "cloud_ref",
                        "postCaption": {
                            "style": "bubble",
                            "text": secret_caption,
                            "tailDir": "up-right",
                            "extraLayers": [{"style": "burst", "text": "稳住", "textDir": "vertical", "strokeScale": 1.5}],
                        },
                    },
                    timeout=5,
                )
            self.assertEqual(gen_resp.status_code, 202)
            job = self._wait_job(base, gen_resp.json()["id"])
            self.assertEqual(job["status"], "completed")
            self.assertGreaterEqual(len(captured_instructions), 1)
            for instr in captured_instructions:
                self.assertNotIn(secret_caption, instr, "postCaption leaked into image generation instruction!")

            gen_item = job["items"][0]
            self.assertTrue(gen_item["image"].startswith("data/outputs/"))
            self.assertTrue(gen_item["captionedImage"].startswith("data/captioned/"))
            self.assertEqual(gen_item["captionStyle"], "bubble")
            self.assertEqual(gen_item["captionConfig"]["tailDir"], "up-right")
            self.assertEqual(gen_item["captionConfig"]["extraLayers"][0]["style"], "burst")
            self.assertEqual(gen_item["captionConfig"]["extraLayers"][0]["textDir"], "vertical")
            self.assertAlmostEqual(gen_item["captionConfig"]["extraLayers"][0]["strokeScale"], 1.5, places=2)

            orig_path = server.storage.resolve_media_url(gen_item["image"])
            cap_path = server.storage.resolve_media_url(gen_item["captionedImage"])
            assert orig_path is not None and cap_path is not None
            self.assertTrue(_images_differ(orig_path, cap_path), "captionedImage should differ from clean original")

            # Single-item reroll (replace_work_image) keeps full captionConfig and re-renders
            new_base_name = "reroll_new_test.png"
            new_base = server.storage.outputs_dir / new_base_name
            new_base.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (896, 1184), (210, 120, 60)).save(new_base, "PNG")
            old_cap_url = gen_item["captionedImage"]
            rerolled = server.storage.replace_work_image(
                gen_item["id"],
                f"data/outputs/{new_base_name}",
                extra_fields={"seed": 999, "channel": "cloud_ref", "width": 896, "height": 1184},
            )
            self.assertIsNotNone(rerolled)
            assert rerolled is not None
            self.assertNotEqual(rerolled["captionedImage"], old_cap_url)
            self.assertEqual(rerolled["captionConfig"]["extraLayers"][0]["style"], "burst")
            rerolled_orig = server.storage.resolve_media_url(rerolled["image"])
            rerolled_cap = server.storage.resolve_media_url(rerolled["captionedImage"])
            assert rerolled_orig is not None and rerolled_cap is not None
            self.assertTrue(_images_differ(rerolled_orig, rerolled_cap))
        finally:
            if mock_cloud is not None:
                mock_cloud.stop()
            server.shutdown_workers(timeout=2.0)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    # Test 5: Playwright E2E checks (symmetric inputs, frameMode, burst/vertical/stroke, mid-drag sprite, compact UI)
    def test_05_playwright_caption_studio_e2e(self) -> None:
        from contextlib import ExitStack
        from tests._mock_cloud import LocalMockCloudServer

        server, base, thread = self._start_server()
        mock_cloud = None
        url = f"{base}/"
        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []

        try:
            mock_cloud = LocalMockCloudServer().start()
            mock_cloud.configure_server(server)
            with sync_playwright() as p, ExitStack() as stack:
                browser = p.chromium.launch(headless=True)
                stack.callback(browser.close)
                ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
                stack.callback(ctx.close)
                page = ctx.new_page()
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on("response", lambda r: failed_reqs.append(f"{r.status} {r.url}") if r.status >= 400 else None)

                page.goto(url, wait_until="networkidle")
                page.wait_for_timeout(300)

                page.locator("#titlebar-layout-switch [data-layout='workbench']").click()
                page.wait_for_timeout(200)
                page.locator("#wb-channel-select").select_option("cloud_ref")
                page.locator("#wb-count-seg [data-gen-count='2']").click()

                page.locator("#wb-auto-cap-style").select_option("bottom_sub")
                page.locator("#wb-auto-cap-text").fill("生图前自动加字")

                page.locator("#wb-generate-btn").click()
                page.wait_for_function(
                    "() => document.querySelectorAll('#batch-stage-grid .batch-item-card:not(.pending-slot)').length === 2",
                    timeout=15000,
                )
                page.wait_for_timeout(300)

                page.locator("#batch-caption-all-btn").click()
                page.wait_for_function("() => document.querySelector('#post-caption-dialog')?.open === true", timeout=5000)
                page.wait_for_timeout(250)

                # 10 styles with burst replacing ink_stamp, zero stale terms
                self.assertEqual(page.locator("#post-caption-style-row [data-post-cap]").count(), 10)
                self.assertEqual(page.locator("#post-caption-style-row [data-post-cap='burst']").count(), 1)
                self.assertEqual(page.locator("#post-caption-style-row [data-post-cap='ink_stamp']").count(), 0)
                self.assertEqual(page.locator("#post-caption-palette-row").count(), 0)
                self.assertIn("添加文字", page.locator("#add-caption-layer-btn").inner_text())
                dlg_text = page.locator("#post-caption-dialog").inner_text()
                for stale_term in ("加气泡/贴纸", "主配字", "贴纸 1", "国风印章"):
                    self.assertNotIn(stale_term, dlg_text, f"Stale UI term found in caption dialog: {stale_term}")

                # Empty input still triggers live sample-text preview for burst, meme_duet, bubble
                page.locator("#post-caption-input").fill("")
                if page.locator("#post-caption-sub-input").is_visible():
                    page.locator("#post-caption-sub-input").fill("")
                for sid in ("burst", "meme_duet", "bubble"):
                    with page.expect_response(
                        lambda r: "/caption-preview" in r.url and r.status == 200,
                        timeout=8000,
                    ):
                        page.locator(f"#post-caption-style-row [data-post-cap='{sid}']").click()
                    page.wait_for_function(
                        "() => (document.querySelector('#post-caption-img')?.getAttribute('src') || '').startsWith('data:image/png;base64,')",
                        timeout=6000,
                    )
                    ph = page.locator("#post-caption-input").get_attribute("placeholder") or ""
                    self.assertTrue(ph.startswith("如："), f"Expected sample placeholder for {sid}, got {ph!r}")

                # Symmetric dual-line inputs check on meme_duet (height diff <= 4px)
                page.locator("#post-caption-style-row [data-post-cap='meme_duet']").click()
                page.wait_for_timeout(180)
                heights = page.evaluate(
                    """() => {
                      const a = document.querySelector('#post-caption-input')?.getBoundingClientRect();
                      const b = document.querySelector('#post-caption-sub-input')?.getBoundingClientRect();
                      return { h1: a ? a.height : 0, h2: b ? b.height : 0 };
                    }"""
                )
                self.assertGreater(heights["h1"], 0)
                self.assertGreater(heights["h2"], 0)
                self.assertLessEqual(abs(heights["h1"] - heights["h2"]), 4.0, f"Asymmetric dual inputs: {heights}")

                # frameMode append vs overlay aspect ratio change for polaroid/whitebar/blackbar
                for fid in ("whitebar", "blackbar", "polaroid"):
                    with page.expect_response(
                        lambda r: "/caption-preview" in r.url and r.status == 200,
                        timeout=8000,
                    ):
                        page.locator(f"#post-caption-style-row [data-post-cap='{fid}']").click()
                    page.wait_for_timeout(140)
                    with page.expect_response(
                        lambda r: "/caption-preview" in r.url and r.status == 200,
                        timeout=8000,
                    ):
                        page.locator("#post-caption-frame-mode-row [data-cap-frame-mode='append']").click()
                    page.wait_for_timeout(120)
                    r_app = page.evaluate("() => { const i = document.querySelector('#post-caption-img'); return i.naturalWidth / i.naturalHeight; }")
                    with page.expect_response(
                        lambda r: "/caption-preview" in r.url and r.status == 200,
                        timeout=8000,
                    ):
                        page.locator("#post-caption-frame-mode-row [data-cap-frame-mode='overlay']").click()
                    page.wait_for_timeout(120)
                    r_ov = page.evaluate("() => { const i = document.querySelector('#post-caption-img'); return i.naturalWidth / i.naturalHeight; }")
                    self.assertNotAlmostEqual(r_app, r_ov, places=2, msg=f"{fid} append vs overlay aspect ratio unchanged")

                # Switch to burst, verify single SVG vertical toggle button (no dir row / no Chinese "横/竖"), adjust stroke slider
                self.assertEqual(page.locator("#post-caption-dir-row").count(), 0)
                dir_btn = page.locator("#post-caption-dir-btn")
                self.assertEqual(dir_btn.count(), 1)
                self.assertEqual(dir_btn.locator("svg").count(), 1)
                self.assertEqual(dir_btn.inner_text().strip(), "")
                with page.expect_response(
                    lambda r: "/caption-preview" in r.url and r.status == 200,
                    timeout=8000,
                ):
                    page.locator("#post-caption-style-row [data-post-cap='burst']").click()
                self.assertEqual(dir_btn.get_attribute("aria-pressed"), "false")
                with page.expect_response(
                    lambda r: "/caption-preview" in r.url and r.status == 200,
                    timeout=8000,
                ):
                    dir_btn.click()
                self.assertEqual(dir_btn.get_attribute("aria-pressed"), "true")
                with page.expect_response(
                    lambda r: "/caption-preview" in r.url and r.status == 200,
                    timeout=8000,
                ):
                    dir_btn.click()
                self.assertEqual(dir_btn.get_attribute("aria-pressed"), "false")
                page.locator("#post-caption-stroke").fill("180")
                page.locator("#post-caption-stroke").dispatch_event("input")
                page.wait_for_timeout(260)

                # Switch to bubble and check one-screen zero-scroll at 1440x900
                with page.expect_response(
                    lambda r: "/caption-preview" in r.url and r.status == 200,
                    timeout=8000,
                ):
                    page.locator("#post-caption-style-row [data-post-cap='bubble']").click()
                page.wait_for_timeout(220)
                scroll_check = page.evaluate(
                    """() => {
                      const col = document.querySelector('.caption-controls-col');
                      const body = document.querySelector('.caption-studio-body');
                      return {
                        colSH: col ? col.scrollHeight : 0,
                        colCH: col ? col.clientHeight : 0,
                        bodySH: body ? body.scrollHeight : 0,
                        bodyCH: body ? body.clientHeight : 0,
                      };
                    }"""
                )
                self.assertLessEqual(scroll_check["colSH"], scroll_check["colCH"] + 8, f"Right inspector overflows: {scroll_check}")
                self.assertLessEqual(scroll_check["bodySH"], scroll_check["bodyCH"] + 8, f"Studio body overflows: {scroll_check}")

                # Zero native <input type="color"> & custom rounded HSV color picker (no accidental close on drag outside)
                self.assertEqual(page.locator("#text-color-popover input[type='color'], #accent-color-popover input[type='color']").count(), 0)
                page.locator("#text-color-picker-trigger").click()
                page.wait_for_timeout(120)
                self.assertEqual(page.locator("#text-color-picker-trigger").get_attribute("aria-expanded"), "true")
                page.locator("#text-color-custom-toggle").click()
                page.wait_for_timeout(120)
                sv_pad = page.locator("#text-color-popover .cap-sv-pad")
                self.assertTrue(sv_pad.is_visible())
                sv_bb = sv_pad.bounding_box()
                assert sv_bb is not None
                page.mouse.move(sv_bb["x"] + sv_bb["width"] * 0.4, sv_bb["y"] + sv_bb["height"] * 0.4)
                page.mouse.down()
                page.mouse.move(sv_bb["x"] - 40, sv_bb["y"] + sv_bb["height"] + 40, steps=4)
                page.mouse.up()
                page.wait_for_timeout(120)
                self.assertTrue(page.evaluate("() => document.querySelector('#text-color-popover')?.matches(':popover-open') === true"))
                self.assertTrue(page.evaluate("() => document.querySelector('#post-caption-dialog')?.open === true"))

                hex_input = page.locator("#text-color-popover .cap-hex-input")
                with page.expect_response(
                    lambda r: "/caption-preview" in r.url and r.status == 200,
                    timeout=8000,
                ):
                    hex_input.fill("#22CC88")
                    hex_input.dispatch_event("input")
                page.wait_for_timeout(120)
                self.assertEqual(page.locator("#text-color-value-label").inner_text().strip().upper(), "#22CC88")
                with page.expect_response(
                    lambda r: "/caption-preview" in r.url and r.status == 200,
                    timeout=8000,
                ):
                    page.locator("#post-caption-text-color-grid [data-cap-swatch='#FACC15']").click()
                page.wait_for_timeout(120)
                self.assertEqual(page.locator("#text-color-value-label").inner_text().strip().upper(), "#FACC15")
                self.assertTrue(page.evaluate("() => document.querySelector('#post-caption-dialog')?.open === true"))

                page.locator("#accent-color-picker-trigger").click()
                page.wait_for_timeout(120)
                with page.expect_response(
                    lambda r: "/caption-preview" in r.url and r.status == 200,
                    timeout=8000,
                ):
                    page.locator("#post-caption-accent-color-grid [data-cap-swatch='#1E3A8A']").click()
                page.wait_for_timeout(120)
                self.assertEqual(page.locator("#accent-color-value-label").inner_text().strip().upper(), "#1E3A8A")
                self.assertTrue(page.evaluate("() => document.querySelector('#post-caption-dialog')?.open === true"))

                # Format toolbar uses aria-pressed and supports arrow-key focus navigation
                sans_btn = page.locator("#caption-format-toolbar [data-cap-font='sans']")
                self.assertEqual(sans_btn.get_attribute("aria-pressed"), "true")
                sans_btn.focus()
                page.keyboard.press("ArrowRight")
                focused_font = page.evaluate("() => document.activeElement?.getAttribute('data-cap-font') || ''")
                self.assertEqual(focused_font, "serif")

                # No corner badge and invisible resting border/bg on drag hitbox
                page.mouse.move(0, 0)
                page.wait_for_timeout(120)
                self.assertEqual(page.locator("#post-caption-hitboxes .caption-drag-tag").count(), 0)
                resting_box = page.evaluate(
                    """() => {
                      const el = document.querySelector('#post-caption-hitboxes .caption-drag-box');
                      if (!el) return null;
                      const cs = getComputedStyle(el);
                      return { borderTopColor: cs.borderTopColor, backgroundColor: cs.backgroundColor };
                    }"""
                )
                self.assertIsNotNone(resting_box)
                for prop, val in resting_box.items():
                    self.assertIn(val, ("rgba(0, 0, 0, 0)", "transparent"), f"{prop} was {val!r}")

                # Real 60fps sprite live follow check MID-DRAG (before mouse.up!)
                page.wait_for_timeout(200)
                hitbox = page.locator("#post-caption-hitboxes .caption-drag-box").first
                bb = hitbox.bounding_box()
                self.assertIsNotNone(bb)
                assert bb is not None
                sx = bb["x"] + bb["width"] / 2
                sy = bb["y"] + bb["height"] / 2
                page.mouse.move(sx, sy)
                page.mouse.down()
                page.mouse.move(sx - 40, sy + 60, steps=5)
                page.wait_for_timeout(80)
                mid_drag = page.evaluate(
                    """() => {
                      const wrap = document.querySelector('#post-caption-sprites');
                      const sp = document.querySelector('#post-caption-sprites .caption-layer-sprite');
                      return {
                        spritesHidden: wrap ? wrap.hidden : true,
                        transform: sp ? getComputedStyle(sp).transform : 'none',
                      };
                    }"""
                )
                self.assertFalse(mid_drag["spritesHidden"], f"#post-caption-sprites should be visible mid-drag: {mid_drag}")
                self.assertNotEqual(mid_drag["transform"], "none", f"Sprite transform should update mid-drag: {mid_drag}")
                page.mouse.up()
                page.wait_for_timeout(320)

                # "随机一句" fills phrase directly without opening inspiration popover
                page.locator("#shuffle-caption-phrases-btn").click()
                page.wait_for_timeout(180)
                self.assertFalse(page.evaluate("() => document.querySelector('#caption-inspire-popover')?.matches(':popover-open') === true"))
                self.assertNotEqual(page.locator("#post-caption-input").input_value().strip(), "")

                # Inspiration popover opens on demand, closes after picking phrase, keeps parent dialog open
                page.locator("#open-caption-inspire-btn").click()
                page.wait_for_timeout(150)
                self.assertEqual(page.locator("#open-caption-inspire-btn").get_attribute("aria-expanded"), "true")
                capsules = page.locator("#caption-phrase-list .caption-phrase-chip")
                self.assertGreaterEqual(capsules.count(), 1)
                capsules.first.click()
                page.wait_for_timeout(180)
                self.assertEqual(page.locator("#open-caption-inspire-btn").get_attribute("aria-expanded"), "false")
                self.assertTrue(page.evaluate("() => document.querySelector('#post-caption-dialog')?.open === true"))

                # Switching back to "none" hides #post-caption-inspector automatically
                page.locator("#post-caption-style-row [data-post-cap='none']").click()
                page.wait_for_timeout(150)
                self.assertTrue(page.locator("#post-caption-inspector").is_hidden())
                page.locator("#post-caption-style-row [data-post-cap='bubble']").click()
                page.wait_for_timeout(180)
                self.assertFalse(page.locator("#post-caption-inspector").is_hidden())

                # Unified "添加文字" multi-text model: delete Text 1 -> Text 2 promotes cleanly
                page.locator("#add-caption-layer-btn").click()
                page.wait_for_timeout(200)
                self.assertEqual(page.locator("#post-caption-layers-bar [role='tab']").count(), 2)
                page.locator("#post-caption-input").fill("第二条独立文字")
                page.wait_for_timeout(240)
                page.locator("#post-caption-layers-bar [role='tab']").first.click()
                page.wait_for_timeout(120)
                page.locator("#del-caption-layer-btn").click()
                page.wait_for_timeout(240)
                self.assertEqual(page.locator("#post-caption-layers-bar [role='tab']").count(), 1)
                self.assertEqual(page.locator("#post-caption-input").input_value(), "第二条独立文字")

                # Re-add 2nd text item & test 3x3 grid anchor + 3-viewport zero horizontal overflow
                page.locator("#add-caption-layer-btn").click()
                page.wait_for_timeout(200)
                page.locator("#post-caption-input").fill("再加一句吐槽")
                page.wait_for_timeout(240)
                grid_btns = page.locator("#post-caption-pos-grid button")
                self.assertEqual(grid_btns.count(), 9)
                grid_btns.nth(8).click()
                page.wait_for_timeout(220)

                for vw, vh in ((1440, 900), (860, 720), (560, 720)):
                    page.set_viewport_size({"width": vw, "height": vh})
                    page.wait_for_timeout(180)
                    overflow = page.evaluate(
                        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
                    )
                    self.assertLessEqual(overflow, 2, f"Page horizontal overflow {overflow}px at {vw}x{vh}")
                    dlg_overflow = page.evaluate(
                        """() => {
                          const d = document.querySelector('#post-caption-dialog');
                          return d ? (d.scrollWidth - d.clientWidth) : 0;
                        }"""
                    )
                    self.assertLessEqual(dlg_overflow, 2, f"Dialog horizontal overflow {dlg_overflow}px at {vw}x{vh}")

                page.set_viewport_size({"width": 1440, "height": 900})
                page.wait_for_timeout(150)

                # Inline mixed font sizes + color + font + bold (Round 7 4-attribute textSpans):
                # 1) Select "开会" [4,6) -> 180% -> #DC2626 -> kaiti -> bold
                page.locator("#post-caption-layers-bar [role='tab']").first.click()
                page.wait_for_timeout(120)
                page.locator("#post-caption-input").fill("表面认真开会")
                page.wait_for_timeout(120)
                page.evaluate(
                    """() => {
                      const ta = document.querySelector('#post-caption-input');
                      ta.focus();
                      ta.setSelectionRange(4, 6);
                      ta.dispatchEvent(new Event('select', { bubbles: true }));
                    }"""
                )
                page.wait_for_timeout(120)
                self.assertFalse(page.locator("#post-caption-scale-scope").is_hidden())
                with page.expect_response(
                    lambda r: "/caption-preview" in r.url and r.status == 200,
                    timeout=8000,
                ):
                    page.locator("#post-caption-scale").fill("180")
                    page.locator("#post-caption-scale").dispatch_event("input")
                page.wait_for_timeout(140)
                page.locator("#text-color-picker-trigger").click()
                page.wait_for_timeout(120)
                self.assertFalse(page.locator("#text-color-scope-pill").is_hidden())
                self.assertEqual(page.locator("#post-caption-text-color-label").inner_text().strip(), "局部色")
                with page.expect_response(
                    lambda r: "/caption-preview" in r.url and r.status == 200,
                    timeout=8000,
                ):
                    page.locator("#post-caption-text-color-grid [data-cap-swatch='#DC2626']").click()
                page.wait_for_timeout(140)
                with page.expect_response(
                    lambda r: "/caption-preview" in r.url and r.status == 200,
                    timeout=8000,
                ):
                    page.locator("#caption-format-toolbar [data-cap-font='kaiti']").click()
                page.wait_for_timeout(120)
                with page.expect_response(
                    lambda r: "/caption-preview" in r.url and r.status == 200,
                    timeout=8000,
                ):
                    page.locator("#post-caption-bold-btn").click()
                page.wait_for_timeout(140)
                self.assertEqual(page.locator("#post-caption-bold-btn").get_attribute("aria-pressed"), "true")
                self.assertIn("is-partial-scope", page.locator("#post-caption-font-row").get_attribute("class") or "")
                self.assertIn("is-partial-scope", page.locator("#post-caption-bold-btn").get_attribute("class") or "")
                self.assertTrue(page.evaluate("() => document.querySelector('#post-caption-dialog')?.open === true"))
                self.assertFalse(page.locator("#post-caption-span-chips").is_hidden())
                self.assertGreaterEqual(page.locator("#post-caption-span-chips .caption-span-color-dot").count(), 1)
                chips_text_1 = page.locator("#post-caption-span-chips").inner_text()
                for tok in ("开会", "楷体", "粗", "180%"):
                    self.assertIn(tok, chips_text_1)

                # 2) Select "表面" [0,2) -> HSV #38BDF8 -> serif (no bold, no 100%)
                page.evaluate(
                    """() => {
                      const ta = document.querySelector('#post-caption-input');
                      ta.focus();
                      ta.setSelectionRange(0, 2);
                      ta.dispatchEvent(new Event('select', { bubbles: true }));
                    }"""
                )
                page.wait_for_timeout(120)
                page.locator("#text-color-picker-trigger").click()
                page.wait_for_timeout(120)
                if not page.locator("#text-color-popover .cap-hex-input").is_visible():
                    page.locator("#text-color-custom-toggle").click()
                    page.wait_for_timeout(120)
                hex_sp = page.locator("#text-color-popover .cap-hex-input")
                with page.expect_response(
                    lambda r: "/caption-preview" in r.url and r.status == 200,
                    timeout=8000,
                ):
                    hex_sp.fill("#38BDF8")
                    hex_sp.dispatch_event("input")
                page.wait_for_timeout(160)
                page.locator("#text-color-picker-trigger").click()
                page.wait_for_timeout(100)
                with page.expect_response(
                    lambda r: "/caption-preview" in r.url and r.status == 200,
                    timeout=8000,
                ):
                    page.locator("#caption-format-toolbar [data-cap-font='serif']").click()
                page.wait_for_timeout(140)
                self.assertEqual(page.locator("#post-caption-span-chips .caption-span-color-dot").count(), 2)
                chips_text_2 = page.locator("#post-caption-span-chips").inner_text()
                self.assertIn("表面", chips_text_2)
                self.assertIn("宋体", chips_text_2)
                self.assertNotIn("表面 宋体 100%", chips_text_2)
                self.assertIn("开会", chips_text_2)
                self.assertIn("楷体", chips_text_2)
                self.assertIn("粗", chips_text_2)
                self.assertIn("180%", chips_text_2)

                # 3) Exit partial selection -> whole-layer toolbar still shows sans + unbold!
                page.locator("#exit-partial-scale-btn").click()
                page.wait_for_timeout(120)
                self.assertEqual(page.locator("#caption-format-toolbar [data-cap-font='sans']").get_attribute("aria-pressed"), "true")
                self.assertEqual(page.locator("#post-caption-bold-btn").get_attribute("aria-pressed"), "false")

                # 4) Apply to group images, assert full 4-attribute persistence & whole-layer untouched!
                page.locator("#apply-post-caption-btn").click()
                page.wait_for_function("() => !document.querySelector('#post-caption-dialog')?.open", timeout=8000)
                page.wait_for_timeout(250)
                boot_after = requests.get(f"{base}/api/bootstrap", timeout=20).json()
                saved_cfgs = [
                    it.get("captionConfig")
                    for sess in boot_after["sessions"]
                    for run in sess.get("runs", [])
                    for it in run.get("items", [])
                    if it.get("captionText") == "表面认真开会" and isinstance(it.get("captionConfig"), dict)
                ]
                self.assertTrue(
                    any(
                        cfg.get("fontFamily") == "sans"
                        and cfg.get("fontBold") is False
                        and cfg.get("textColor") not in ("#DC2626", "#38BDF8")
                        and isinstance(cfg.get("textSpans"), list)
                        and len(cfg["textSpans"]) == 2
                        and cfg["textSpans"][0] == {"start": 0, "end": 2, "scale": 1.0, "color": "#38BDF8", "font": "serif"}
                        and "bold" not in cfg["textSpans"][0]
                        and cfg["textSpans"][1]["start"] == 4
                        and cfg["textSpans"][1]["end"] == 6
                        and cfg["textSpans"][1].get("color") == "#DC2626"
                        and cfg["textSpans"][1].get("font") == "kaiti"
                        and cfg["textSpans"][1].get("bold") is True
                        and abs(float(cfg.get("fontScale", 1.0)) * float(cfg["textSpans"][1]["scale"]) - 1.8) < 0.02
                        for cfg in saved_cfgs
                    ),
                    f"Expected persisted 4-attr textSpans (表面 serif #38BDF8 + 开会 kaiti bold 180% #DC2626), got {saved_cfgs}",
                )
                page.locator(".sidebar-nav [data-view='works']").click()
                page.wait_for_timeout(250)
                page.locator("#works-type-filter").select_option("captioned")
                page.wait_for_timeout(250)
                self.assertGreaterEqual(page.locator("#works-grid .work-card").count(), 2)
        finally:
            if mock_cloud is not None:
                mock_cloud.stop()
            server.shutdown_workers(timeout=2.0)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"Failed HTTP requests: {failed_reqs}")

    # Test 6: Stage 2 regressions (CE-01..CE-13 + blackbar/polaroid default alignment)
    def test_06_edge_cases_and_regressions(self) -> None:
        from PIL import ImageDraw

        # CE-01: _normalize_text_spans idempotency on flattened outputs >24, still rejects >24 overlapping / >64
        nested_13 = [{"start": i, "end": 26 - i, "scale": round(1.1 + i * 0.08, 2)} for i in range(13)]
        norm1 = captioner.normalize_caption_config("redbar", "a" * 30, {"textSpans": nested_13})
        self.assertEqual(len(norm1["textSpans"]), 25)
        norm2 = captioner.normalize_caption_config("redbar", "a" * 30, {"textSpans": norm1["textSpans"]})
        self.assertEqual(norm2["textSpans"], norm1["textSpans"])
        with self.assertRaises(ValueError):
            captioner.normalize_caption_config("redbar", "a" * 30, {"textSpans": [{"start": 0, "end": 1, "scale": 1.5}] * 25})
        too_many_disjoint = [{"start": i, "end": i + 1, "scale": 1.5} for i in range(65)]
        with self.assertRaises(ValueError):
            captioner.normalize_caption_config("redbar", "a" * 70, {"textSpans": too_many_disjoint})

        # CE-02 & CE-06: pixel guard, PA/RGB+tRNS/L+tRNS white-compositing, EXIF, malformed files
        huge_src = self._make_base_image("huge_header.png", (10001, 10))
        with self.assertRaises(ValueError):
            captioner.render_caption_preview(huge_src, "redbar", "超宽")
        with mock.patch("PIL.Image.open") as mock_open:
            fake_im = mock.MagicMock()
            fake_im.__enter__.return_value = fake_im
            fake_im.size = (6000, 5000)  # 30 MP > 25 MP
            mock_open.return_value = fake_im
            with self.assertRaises(ValueError):
                captioner._composite_opaque_rgba(huge_src)

        bad_png = self.work_dir / "corrupt.png"
        bad_png.write_bytes(b"not a real image")
        with self.assertRaises(ValueError):
            captioner.render_caption_preview(bad_png, "redbar", "损坏")

        # PA TIFF, RGB+tRNS, L+tRNS composite transparent corners onto opaque white
        rgba_src = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        ImageDraw.Draw(rgba_src).rectangle([16, 16, 48, 48], fill=(220, 40, 40, 255))
        pa_tiff = self.work_dir / "mode_pa.tiff"
        rgba_src.convert("PA").save(pa_tiff, "TIFF")
        self.assertEqual(captioner._composite_opaque_rgba(pa_tiff).getpixel((0, 0)), (255, 255, 255, 255))

        rgb_trns = self.work_dir / "mode_rgb_trns.png"
        im_rt = Image.new("RGB", (64, 64), (1, 2, 3))
        ImageDraw.Draw(im_rt).rectangle([16, 16, 48, 48], fill=(200, 100, 50))
        im_rt.save(rgb_trns, transparency=(1, 2, 3))
        self.assertEqual(captioner._composite_opaque_rgba(rgb_trns).getpixel((0, 0)), (255, 255, 255, 255))

        l_trns = self.work_dir / "mode_l_trns.png"
        im_lt = Image.new("L", (64, 64), 10)
        ImageDraw.Draw(im_lt).rectangle([16, 16, 48, 48], fill=200)
        im_lt.save(l_trns, transparency=10)
        self.assertEqual(captioner._composite_opaque_rgba(l_trns).getpixel((0, 0)), (255, 255, 255, 255))

        # CMYK, 1-bit, I;16, float F modes succeed
        cmyk_jpg = self.work_dir / "mode_cmyk.jpg"
        Image.new("CMYK", (80, 80), (0, 200, 200, 0)).save(cmyk_jpg)
        b1_png = self.work_dir / "mode_1.png"
        Image.new("1", (80, 80), 1).save(b1_png)
        i16_png = self.work_dir / "mode_i16.png"
        Image.new("I;16", (80, 80), 32000).save(i16_png)
        flt_tiff = self.work_dir / "mode_f.tiff"
        Image.new("F", (80, 80), 128.0).save(flt_tiff)
        for mp in (cmyk_jpg, b1_png, i16_png, flt_tiff):
            out_m = self.work_dir / f"out_{mp.stem}.png"
            captioner.render_captioned_image(mp, out_m, "redbar", "模式兼容")
            with Image.open(out_m) as im_m:
                im_m.verify()

        # EXIF rotation (orient=6 rotates 80x40 -> 40x80) and malformed EXIF tag fallback
        ex_base = Image.new("RGB", (80, 40), (60, 120, 180))
        ex = ex_base.getexif()
        ex[274] = 6
        ex_p = self.work_dir / "exif_6.jpg"
        ex_base.save(ex_p, exif=ex)
        self.assertEqual(captioner._composite_opaque_rgba(ex_p).size, (40, 80))

        with mock.patch("app.captioner.ImageOps.exif_transpose", side_effect=RuntimeError("bad exif")):
            self.assertEqual(captioner._composite_opaque_rgba(ex_p).size, (80, 40))

        # CE-03: grapheme splitting keeps VS16/skin-tone/ZWJ/flags/combining/keycaps intact
        self.assertEqual(captioner._split_graphemes("❤️你"), ["❤️", "你"])
        self.assertEqual(captioner._split_graphemes("👍🏻你"), ["👍🏻", "你"])
        self.assertEqual(captioner._split_graphemes("⚠️注意"), ["⚠️", "注", "意"])
        self.assertEqual(captioner._split_graphemes("😀\ufe0f!"), ["😀\ufe0f", "!"])
        self.assertEqual(captioner._split_graphemes("👩‍💻你"), ["👩‍💻", "你"])
        self.assertEqual(captioner._split_graphemes("🇨🇳🇺🇸好"), ["🇨🇳", "🇺🇸", "好"])
        self.assertEqual(captioner._split_graphemes("e\u0301a"), ["e\u0301", "a"])
        self.assertEqual(captioner._split_graphemes("1️⃣2"), ["1️⃣", "2"])

        # CE-04: Unicode line separators normalized & capped to _MAX_LINES; plain == rich line counts
        for sep in ("\u2028", "\x0b", "\x0c", "\x85", "\u2029"):
            cleaned = captioner._clean_text_value(sep.join(["行"] * 12), 160, max_lines=6)
            self.assertEqual(cleaned.count("\n"), 5)
            dr_tmp = ImageDraw.Draw(Image.new("RGBA", (300, 300)))
            f_tmp, _, _ = captioner._load_font(20, "sans")
            lines_plain = captioner._wrap_text(dr_tmp, cleaned, f_tmp, 260)
            st_rich = captioner._expand_char_styles(len(cleaned), [{"start": 0, "end": 1, "bold": True}], "sans", False)
            lines_rich = captioner._wrap_rich_lines(dr_tmp, cleaned, st_rich, 20, 260, 0.0, 0.0, "sans", {})
            self.assertEqual(len(lines_plain), len(lines_rich))

        # CE-05: tiny images (1x1..24x24) never crash on any style/dir/mode
        for sz in ((1, 1), (3, 3), (10, 10), (16, 16), (24, 24)):
            tiny_src = self._make_base_image(f"tiny_{sz[0]}.png", sz)
            for st in sorted(EXPECTED_STYLES - {"none"}):
                for mode in (("append", "overlay") if st in captioner.FRAME_CAPTION_STYLES else ("append",)):
                    for tdir in (("horizontal", "vertical") if st in captioner.OVERLAY_CAPTION_STYLES else ("horizontal",)):
                        out_t = self.work_dir / "tiny_out.png"
                        captioner.render_captioned_image(tiny_src, out_t, st, "测", {"frameMode": mode, "textDir": tdir})
                        with Image.open(out_t) as im_t:
                            im_t.verify()

        # CE-07: missing CJK fonts preserve supported symbols like "…" while replacing CJK with "?"
        with mock.patch("pathlib.Path.is_file", return_value=False):
            f_fb, _, cjk_fb, _ = captioner._load_font_styled(24, "sans", bold=False)
            self.assertFalse(cjk_fb)
            safe = captioner._safe_text_for_font("你好…abc", cjk_fb, font=f_fb)
            self.assertEqual(safe, "??…abc")
            fb_src = self._make_base_image("nocjk.png", (320, 320))
            fb_out = self.work_dir / "nocjk_out.png"
            captioner.render_captioned_image(fb_src, fb_out, "redbar", "你好…abc")
            with Image.open(fb_out) as im_fb:
                im_fb.verify()

        # CE-08: _fit_rich_lines truncates overflow lines with "…" and caps line width
        dr_r = ImageDraw.Draw(Image.new("RGBA", (300, 300)))
        _, _, mw_r, _, lns_r = captioner._fit_rich_lines(
            dr_r,
            "一二三四五六\n七八九十\n第三行内容\n第四行内容",
            [{"start": 0, "end": 2, "scale": 1.5}],
            base_size=36,
            min_size=10,
            max_width=120,
            max_block_height=36,
            font_family="sans",
        )
        kept_text = "".join(r["text"] for ln in lns_r for _, r in ln["runs"])
        self.assertTrue(kept_text.endswith("…"), f"Expected ellipsis on truncated rich line, got {kept_text!r}")
        self.assertLessEqual(mw_r, 120)

        # CE-09: render_caption_preview rejects NaN/Inf/str/bool max_side with ValueError
        pv_src = self._make_base_image("pv_ms.png", (240, 240))
        for bad_ms in (float("nan"), float("inf"), float("-inf"), "abc", True):
            with self.assertRaises(ValueError):
                captioner.render_caption_preview(pv_src, "redbar", "测试", max_side=bad_ms)  # type: ignore[arg-type]

        # CE-10: meme_duet rich stroke_pad covers ink bbox; short overlay bars clip text inside bar bounds
        blank_md = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
        cfg_md = captioner.normalize_caption_config(
            "meme_duet",
            "超大字",
            {
                "fontScale": 2.0,
                "strokeScale": 2.5,
                "subText": "下句大字",
                "textSpans": [{"start": 0, "end": 3, "scale": 2.5}],
                "subTextSpans": [{"start": 0, "end": 4, "scale": 2.5}],
            },
        )
        out_md, box_md = captioner._draw_meme_duet(blank_md, cfg_md, {})
        ink_md = out_md.getbbox()
        assert ink_md is not None
        # Also verify stroke_scale=0.0 yields 0 stroke padding on rich topstroke/meme_duet
        cfg_md0 = captioner.normalize_caption_config(
            "meme_duet", "字", {"strokeScale": 0.0, "textSpans": [{"start": 0, "end": 1, "scale": 1.8}]}
        )
        dr_md0 = ImageDraw.Draw(Image.new("RGBA", (400, 400)))
        blk_md0 = captioner._fit_horiz_block(dr_md0, "字", cfg_md0["textSpans"], 28, 12, 360, 100, stroke_ratio=0.10, stroke_scale=0.0)
        self.assertEqual(captioner._rich_max_stroke_pad(blk_md0, 0.0), 0)
        # Returned box covers core text + outer stroke (shadow blur extends slightly further)
        self.assertLessEqual(box_md[1], ink_md[1] + 8)
        self.assertGreaterEqual(box_md[1] + box_md[3] + 8, ink_md[3])

        for ov_st in ("whitebar", "blackbar", "polaroid"):
            im_sh = Image.new("RGBA", (300, 40), (100, 100, 100, 255))
            cfg_sh = captioner.normalize_caption_config(
                ov_st, "第一行\n第二行\n第三行", {"frameMode": "overlay", "subText": "副标题", "bgOpacity": 0.0}
            )
            out_sh, box_sh = getattr(captioner, f"_draw_{ov_st}")(im_sh, cfg_sh, {})
            diff_sh = ImageChops.difference(im_sh.convert("RGB"), out_sh.convert("RGB")).getbbox()
            if diff_sh is not None:
                self.assertGreaterEqual(diff_sh[1], box_sh[1], f"{ov_st} overlay painted above bar_y0={box_sh[1]}: {diff_sh}")

        # CE-11: vertical punctuation map fixes wave dash and ASCII parens
        self.assertEqual(captioner._VERTICAL_PUNCT_MAP["～"], "︴")
        self.assertEqual(captioner._VERTICAL_PUNCT_MAP["〜"], "︴")
        self.assertEqual(captioner._VERTICAL_PUNCT_MAP["("], "︵")
        self.assertEqual(captioner._VERTICAL_PUNCT_MAP[")"], "︶")

        # CE-12: native-scale sprite alignment pixel-exact (max_rgb_diff == 0)
        align_src = self._make_base_image("align_src.png", (600, 800), (40, 80, 120))
        for st in ("polaroid", "whitebar", "blackbar", "redbar", "bubble", "burst"):
            prev = captioner.render_caption_preview(
                align_src,
                st,
                "主标题测试",
                {
                    "frameMode": "append",
                    "subText": "2026",
                    "extraLayers": [
                        {"style": "bubble", "text": "气泡一层", "posX": 0.25, "posY": 0.25, "bgOpacity": 0.75},
                        {"style": "burst", "text": "爆炸！", "posX": 0.8, "posY": 0.15, "textDir": "vertical"},
                    ],
                },
                max_side=2048,
            )
            with Image.open(io.BytesIO(base64.b64decode(prev["dataUrl"].split(",", 1)[1]))) as raw_main:
                main_im = raw_main.convert("RGB")
            with Image.open(io.BytesIO(base64.b64decode(prev["plateDataUrl"].split(",", 1)[1]))) as raw_plate:
                plate_im = raw_plate.convert("RGBA")
            try:
                pw, ph = plate_im.size
                for b in prev["boxes"]:
                    if not b.get("draggable"):
                        continue
                    with Image.open(io.BytesIO(base64.b64decode(b["spriteDataUrl"].split(",", 1)[1]))) as raw_sp:
                        sp = raw_sp.convert("RGBA")
                    try:
                        plate_im.alpha_composite(sp, (int(round(b["sx"] * pw)), int(round(b["sy"] * ph))))
                    finally:
                        sp.close()
                with plate_im.convert("RGB") as plate_rgb:
                    diff = ImageChops.difference(main_im, plate_rgb)
                self.assertEqual(max(hi for _, hi in diff.getextrema()), 0, f"Sprite mismatch on {st}")
            finally:
                main_im.close()
                plate_im.close()

        # CE-13 + Contract #2: defaults alignment, non-string rejection, storage precedence preserved
        self.assertEqual(captioner.normalize_caption_config("blackbar", "hi")["fontFamily"], "serif")
        self.assertEqual(captioner.normalize_caption_config("polaroid", "hi")["fontFamily"], "kaiti")
        self.assertEqual(
            captioner.normalize_caption_config("redbar", "", {"style": "redbar", "text": "旧文本"})["text"],
            "旧文本",
        )
        for bad_args in (
            ("redbar", 123, None),
            ("redbar", "ok", {"subText": ["x"]}),
            ("none", "", {"extraLayers": [{"id": 99, "style": "bubble", "text": "ok"}]}),
        ):
            with self.assertRaises(ValueError):
                captioner.normalize_caption_config(*bad_args)  # type: ignore[arg-type]

    # Test 7: Phase 3 — overlay asset pixel equivalence + real FFmpeg MP4/GIF caption burning
    def test_07_video_and_gif_caption_overlay_and_burning(self) -> None:
        import subprocess
        from app.video_transcoder import (
            extract_poster_png,
            find_ffmpeg_executable,
            probe_video_info,
            transcode_mp4_to_gif,
        )

        # 7a. Pixel-exact equivalence (max_rgb_diff == 0) across all 10 styles + append/overlay + extraLayers
        w, h = 480, 360
        src = self._make_base_image("ov_eq_src.png", (w, h), (64, 128, 176))
        none_assets = captioner.render_caption_overlay_assets(w, h, "none", "忽略")
        self.assertFalse(none_assets["active"])

        cases: list[tuple[str, str, dict[str, object] | None]] = [
            ("redbar", "红条标题", None),
            ("topstroke", "顶部描边字", None),
            ("bottom_sub", "底部字幕", {"subText": "subtitle"}),
            ("bubble", "气泡对白", {"posX": 0.35, "posY": 0.3, "bgOpacity": 0.8}),
            ("burst", "太离谱啦！", {"posX": 0.72, "posY": 0.25, "textDir": "vertical"}),
            ("meme_duet", "上方梗字", {"subText": "下方梗字"}),
            ("whitebar", "白底扩边", {"frameMode": "append"}),
            ("whitebar", "白底浮层", {"frameMode": "overlay", "bgOpacity": 0.85}),
            ("blackbar", "电影宽银幕", {"frameMode": "append", "subText": "Naiwa Film"}),
            ("blackbar", "黑条浮层", {"frameMode": "overlay", "subText": "Overlay", "bgOpacity": 0.8}),
            ("polaroid", "拍立得", {"frameMode": "append", "subText": "2026"}),
            ("polaroid", "拍立得浮层", {"frameMode": "overlay", "subText": "2026", "bgOpacity": 0.85}),
            (
                "polaroid",
                "多层叠加",
                {
                    "frameMode": "append",
                    "subText": "2026",
                    "extraLayers": [{"style": "bubble", "text": "角标", "posX": 0.8, "posY": 0.2}],
                },
            ),
        ]
        exact_zero_cases = {
            ("redbar", "def", 0),
            ("topstroke", "def", 0),
            ("bottom_sub", "def", 0),
            ("bubble", "def", 0),
            ("burst", "def", 0),
            ("whitebar", "append", 0),
            ("whitebar", "overlay", 0),
            ("blackbar", "overlay", 0),
        }
        from PIL import ImageStat

        for style, text, cfg in cases:
            fmode = str((cfg or {}).get("frameMode", "def"))
            extra_n = len((cfg or {}).get("extraLayers") or [])
            expected_path = self.work_dir / f"eq_{style}_{fmode}_{extra_n}.png"
            captioner.render_captioned_image(src, expected_path, style, text, config=cfg)
            assets = captioner.render_caption_overlay_assets(w, h, style, text, config=cfg)
            self.assertTrue(assets["active"])
            pl, pt, pr, pb = assets["pad_left"], assets["pad_top"], assets["pad_right"], assets["pad_bottom"]
            pad_hex = str(assets["pad_color"]).lstrip("#")
            pad_rgb = (int(pad_hex[0:2], 16), int(pad_hex[2:4], 16), int(pad_hex[4:6], 16))
            with Image.open(src) as sim:
                composed = Image.new("RGBA", (w + pl + pr, h + pt + pb), (*pad_rgb, 255))
                composed.alpha_composite(sim.convert("RGBA"), (pl, pt))
            composed.alpha_composite(assets["overlay_image"], (0, 0))
            with Image.open(expected_path) as eim:
                self.assertEqual(composed.size, eim.size, f"Size mismatch for {style} cfg={cfg}")
                diff = ImageChops.difference(composed.convert("RGB"), eim.convert("RGB"))
                max_diff = max(hi for _, hi in diff.getextrema())
                mean_diff = max(ImageStat.Stat(diff).mean)
                if (style, fmode, extra_n) in exact_zero_cases:
                    self.assertEqual(max_diff, 0, f"Pixel diff {max_diff} for {style} cfg={cfg}")
                else:
                    # Benign ImageDraw alpha-overwrite / shadow-blur rounding vs .convert("RGB")
                    self.assertLessEqual(max_diff, 25, f"Pixel diff {max_diff} for {style} cfg={cfg}")
                    self.assertLess(mean_diff, 0.5, f"Mean diff {mean_diff:.3f} for {style} cfg={cfg}")

        # 7b. Real FFmpeg video & GIF caption burning through HTTP API
        ffmpeg_exe = find_ffmpeg_executable()
        if ffmpeg_exe is None:
            self.skipTest("Local ffmpeg executable not available")

        server, base, thread = self._start_server()
        try:
            vid_name = "vid_cap_src.mp4"
            poster_name = "poster_cap_src.png"
            gif_name = "gif_cap_src.gif"
            vid_path = server.storage.outputs_dir / vid_name
            poster_path = server.storage.outputs_dir / poster_name
            gif_path = server.storage.outputs_dir / gif_name
            res = subprocess.run(
                [
                    str(ffmpeg_exe), "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                    "-t", "2", "-c:v", "mpeg4", "-q:v", "4", "-c:a", "aac", "-b:a", "64k", "-shortest",
                    str(vid_path),
                ],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            extract_poster_png(vid_path, poster_path, ffmpeg_path=ffmpeg_exe, timestamp_sec=0.0)
            transcode_mp4_to_gif(vid_path, gif_path, ffmpeg_path=ffmpeg_exe, fps=10, width=240)

            sid, rid, _, _ = server.storage.begin_run_in_session(None, {"kind": "video", "charIds": ["naiwa"]})
            video_item = {
                "id": "wv_cap_test1",
                "mediaType": "video",
                "charId": "naiwa",
                "charIds": ["naiwa"],
                "label": "测试视频",
                "image": f"data/outputs/{poster_name}",
                "poster": f"data/outputs/{poster_name}",
                "video": f"data/outputs/{vid_name}",
                "gif": f"data/outputs/{gif_name}",
                "captionedImage": "",
                "captionedVideo": "",
                "captionedGif": "",
                "durationSec": 2,
                "resolution": "320x240",
                "hasAudio": True,
                "starred": False,
                "captionStyle": "none",
                "captionText": "",
                "captionConfig": None,
            }
            self.assertTrue(server.storage.append_item_to_run(sid, rid, video_item))

            # Preview uses poster frame in memory
            prev_r = requests.post(
                f"{base}/api/works/wv_cap_test1/caption-preview",
                json={"captionStyle": "redbar", "captionText": "视频预览"},
                timeout=10,
            )
            self.assertEqual(prev_r.status_code, 200)
            self.assertTrue(prev_r.json()["dataUrl"].startswith("data:image/png;base64,"))
            self.assertGreaterEqual(len(prev_r.json()["boxes"]), 1)

            # Apply overlay caption (redbar): keeps 320x240, preserves audio, creates MP4 + GIF + PNG poster
            ov_r = requests.post(
                f"{base}/api/works/wv_cap_test1/caption",
                json={"captionStyle": "redbar", "captionText": "红条视频"},
                timeout=60,
            )
            self.assertEqual(ov_r.status_code, 200)
            ov_item = ov_r.json()
            self.assertTrue(ov_item["captionedVideo"].endswith(".mp4"))
            self.assertTrue(ov_item["captionedGif"].endswith(".gif"))
            self.assertTrue(ov_item["captionedImage"].endswith(".png"))
            old_ov_mp4 = server.storage.resolve_media_url(ov_item["captionedVideo"])
            old_ov_gif = server.storage.resolve_media_url(ov_item["captionedGif"])
            old_ov_png = server.storage.resolve_media_url(ov_item["captionedImage"])
            ov_info = probe_video_info(old_ov_mp4, ffmpeg_path=ffmpeg_exe)
            self.assertEqual((ov_info["width"], ov_info["height"]), (320, 240))
            self.assertTrue(ov_info["has_audio"])

            # Apply append frame caption (polaroid): expands W & H, preserves audio, deletes old redbar files
            pol_r = requests.post(
                f"{base}/api/works/wv_cap_test1/caption",
                json={
                    "captionStyle": "polaroid",
                    "captionText": "拍立得视频",
                    "captionConfig": {"frameMode": "append", "subText": "2026"},
                },
                timeout=60,
            )
            self.assertEqual(pol_r.status_code, 200)
            pol_item = pol_r.json()
            pol_mp4 = server.storage.resolve_media_url(pol_item["captionedVideo"])
            pol_gif = server.storage.resolve_media_url(pol_item["captionedGif"])
            pol_png = server.storage.resolve_media_url(pol_item["captionedImage"])
            pol_info = probe_video_info(pol_mp4, ffmpeg_path=ffmpeg_exe)
            self.assertGreater(pol_info["width"], 320)
            self.assertGreater(pol_info["height"], 240)
            self.assertTrue(pol_info["has_audio"])
            self.assertFalse(old_ov_mp4.exists())
            self.assertFalse(old_ov_gif.exists())
            self.assertFalse(old_ov_png.exists())

            # Clip GIF from captioned video updates captionedGif and keeps original gif intact
            clip_r = requests.post(
                f"{base}/api/video/clip-gif",
                json={"workId": "wv_cap_test1", "startSec": 0.2, "endSec": 1.0, "fps": 10, "width": 240},
                timeout=30,
            )
            self.assertEqual(clip_r.status_code, 200)
            clipped_item = clip_r.json()["item"]
            self.assertEqual(clipped_item["gif"], f"data/outputs/{gif_name}")
            self.assertEqual(clipped_item["captionedGif"], clip_r.json()["gif"])
            self.assertFalse(pol_gif.exists())
            clipped_gif_path = server.storage.resolve_media_url(clipped_item["captionedGif"])

            # Clear caption removes captionedVideo, captionedGif, captionedImage from state and disk
            clr_r = requests.post(
                f"{base}/api/works/wv_cap_test1/caption",
                json={"captionStyle": "none", "captionText": ""},
                timeout=10,
            )
            self.assertEqual(clr_r.status_code, 200)
            clr_item = clr_r.json()
            self.assertEqual(clr_item["captionedVideo"], "")
            self.assertEqual(clr_item["captionedGif"], "")
            self.assertEqual(clr_item["captionedImage"], "")
            self.assertFalse(pol_mp4.exists())
            self.assertFalse(pol_png.exists())
            self.assertFalse(clipped_gif_path.exists())

            # Mixed batch caption updates static image + video work cleanly
            batch_r = requests.post(
                f"{base}/api/works/batch-caption",
                json={"workIds": ["w_seed_101", "wv_cap_test1"], "captionStyle": "topstroke", "captionText": "批量配字"},
                timeout=60,
            )
            self.assertEqual(batch_r.status_code, 200)
            self.assertEqual(batch_r.json()["updated"], 2)
            items_map = {it["id"]: it for it in batch_r.json()["items"]}
            self.assertTrue(items_map["w_seed_101"]["captionedImage"].endswith(".png"))
            self.assertTrue(items_map["wv_cap_test1"]["captionedVideo"].endswith(".mp4"))
            self.assertTrue(items_map["wv_cap_test1"]["captionedGif"].endswith(".gif"))

            # C14: Video without original gif -> caption -> clip-gif -> re-caption preserves/re-clips captionedGif
            nogif_mp4_name = "cap_nogif_src.mp4"
            nogif_mp4_path = server.storage.outputs_dir / nogif_mp4_name
            nogif_mp4_path.write_bytes(vid_path.read_bytes())
            with server.storage._lock:
                server.storage._sessions[0]["runs"][0]["items"].append(
                    {
                        "id": "wv_cap_nogif",
                        "mediaType": "video",
                        "charId": "naiwa",
                        "label": "无GIF视频",
                        "image": "",
                        "poster": "",
                        "video": f"data/outputs/{nogif_mp4_name}",
                        "gif": "",
                        "captionedImage": "",
                        "captionedVideo": "",
                        "captionedGif": "",
                        "captionStyle": "none",
                        "captionText": "",
                        "captionConfig": None,
                    }
                )
                server.storage._atomic_write_json(server.storage._sessions_file, server.storage._sessions)
            ng1 = requests.post(
                f"{base}/api/works/wv_cap_nogif/caption",
                json={"captionStyle": "redbar", "captionText": "第一版"},
                timeout=60,
            ).json()
            self.assertTrue(ng1["captionedVideo"].endswith(".mp4"))
            self.assertEqual(ng1["captionedGif"], "")
            ng_clip = requests.post(
                f"{base}/api/video/clip-gif",
                json={"workId": "wv_cap_nogif", "startSec": 0.2, "endSec": 0.8, "fps": 10, "width": 240},
                timeout=30,
            ).json()
            self.assertTrue(ng_clip["item"]["captionedGif"].endswith(".gif"))
            self.assertEqual(ng_clip["item"]["gifClipWindow"]["startSec"], 0.2)
            self.assertEqual(ng_clip["item"]["gifClipWindow"]["endSec"], 0.8)
            with Image.open(server.storage.resolve_media_url(ng_clip["item"]["captionedGif"])) as g1:
                clip_frames_1 = getattr(g1, "n_frames", 1)
            ng2 = requests.post(
                f"{base}/api/works/wv_cap_nogif/caption",
                json={"captionStyle": "redbar", "captionText": "第二版"},
                timeout=60,
            ).json()
            self.assertTrue(ng2["captionedGif"].endswith(".gif"))
            self.assertNotEqual(ng2["captionedGif"], ng_clip["item"]["captionedGif"])
            with Image.open(server.storage.resolve_media_url(ng2["captionedGif"])) as g2:
                clip_frames_2 = getattr(g2, "n_frames", 1)
            self.assertEqual(clip_frames_2, clip_frames_1)

            # O1: Clip uncaptioned video first (sets gif + gifClipWindow), then apply caption -> captionedGif preserves window
            o1_mp4_name = "cap_o1_src.mp4"
            o1_mp4_path = server.storage.outputs_dir / o1_mp4_name
            o1_mp4_path.write_bytes(vid_path.read_bytes())
            with server.storage._lock:
                server.storage._sessions[0]["runs"][0]["items"].append(
                    {
                        "id": "wv_cap_o1",
                        "mediaType": "video",
                        "charId": "naiwa",
                        "label": "先裁后配字",
                        "image": "",
                        "poster": "",
                        "video": f"data/outputs/{o1_mp4_name}",
                        "gif": "",
                        "captionedImage": "",
                        "captionedVideo": "",
                        "captionedGif": "",
                        "captionStyle": "none",
                        "captionText": "",
                        "captionConfig": None,
                    }
                )
                server.storage._atomic_write_json(server.storage._sessions_file, server.storage._sessions)
            o1_clip = requests.post(
                f"{base}/api/video/clip-gif",
                json={"workId": "wv_cap_o1", "startSec": 0.2, "endSec": 0.8, "fps": 10, "width": 240},
                timeout=30,
            ).json()
            self.assertTrue(o1_clip["item"]["gif"].endswith(".gif"))
            with Image.open(server.storage.resolve_media_url(o1_clip["item"]["gif"])) as o1g1:
                o1_frames_1 = getattr(o1g1, "n_frames", 1)
            o1_cap = requests.post(
                f"{base}/api/works/wv_cap_o1/caption",
                json={"captionStyle": "redbar", "captionText": "O1配字"},
                timeout=60,
            ).json()
            self.assertTrue(o1_cap["captionedGif"].endswith(".gif"))
            with Image.open(server.storage.resolve_media_url(o1_cap["captionedGif"])) as o1g2:
                o1_frames_2 = getattr(o1g2, "n_frames", 1)
            self.assertEqual(o1_frames_2, o1_frames_1)

            # Missing FFmpeg returns clear HTTP 400 error
            with mock.patch("app.video_transcoder.find_ffmpeg_executable", return_value=None):
                no_ff_r = requests.post(
                    f"{base}/api/works/wv_cap_test1/caption",
                    json={"captionStyle": "redbar", "captionText": "无工具"},
                    timeout=10,
                )
                self.assertEqual(no_ff_r.status_code, 400)
                self.assertIn("FFmpeg", no_ff_r.json().get("error", ""))
        finally:
            server.shutdown_workers(timeout=2.0)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


    def test_emoji_extb_glyph_fallback_and_polaroid_even_borders(self) -> None:
        import os

        # Polaroid border widths must be even even on sizes like 326x326 (prevents YUV420p chroma fringe)
        src_326 = self._make_base_image("pol_326.png", (326, 326), color=(220, 40, 40))
        out_pol_app = self.work_dir / "pol_326_app.png"
        captioner.render_captioned_image(src_326, out_pol_app, "polaroid", "拍立得", config={"frameMode": "append"})
        with Image.open(out_pol_app) as im_pa:
            self.assertEqual(im_pa.size[0] % 2, 0)
            self.assertEqual(im_pa.size[1] % 2, 0)
            self.assertGreater(im_pa.size[0], 326)
        out_pol_ov = self.work_dir / "pol_326_ov.png"
        captioner.render_captioned_image(src_326, out_pol_ov, "polaroid", "拍立得", config={"frameMode": "overlay"})
        with Image.open(out_pol_ov) as im_po:
            self.assertEqual(im_po.size, (326, 326))

        # Emoji fallback renders colored glyphs (not missing boxes or solid stroke blobs)
        win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        if (win_fonts / "seguiemj.ttf").is_file():
            neutral = self._make_base_image("emoji_bg.png", (640, 240), color=(240, 240, 240))
            out_no_em = self.work_dir / "emoji_plain.png"
            out_em_h = self.work_dir / "emoji_horiz.png"
            out_em_v = self.work_dir / "emoji_vert.png"
            captioner.render_captioned_image(
                neutral,
                out_no_em,
                "topstroke",
                "笑死我了",
                config={"textColor": "#111111", "accentColor": "#FFFFFF", "strokeScale": 1.5},
            )
            captioner.render_captioned_image(
                neutral,
                out_em_h,
                "topstroke",
                "笑死我了😂🔥🐸❤️",
                config={"textColor": "#111111", "accentColor": "#FFFFFF", "strokeScale": 1.5},
            )
            self.assertTrue(_images_differ(out_no_em, out_em_h))
            with Image.open(out_em_h) as im_em:
                rgb_em = im_em.convert("RGB")
                px_data = rgb_em.get_flattened_data() if hasattr(rgb_em, "get_flattened_data") else rgb_em.getdata()
                colored_px = sum(1 for r, g, b in px_data if max(r, g, b) - min(r, g, b) > 40)
                self.assertGreater(colored_px, 40, "Expected color emoji pixels with embedded_color=True")

            captioner.render_captioned_image(
                neutral,
                out_em_v,
                "burst",
                "急了😂🔥",
                config={"textDir": "vertical", "strokeScale": 1.2},
            )
            with Image.open(out_em_v) as im_ev:
                im_ev.verify()

        # CJK Ext-B fallback resolves to a font containing the glyph when installed
        if (win_fonts / "simsunb.ttf").is_file():
            self.assertTrue(captioner._text_needs_glyph_fallback("生僻字𠀀", "sans", 32))
            ext_src = self._make_base_image("extb_bg.png", (480, 180), color=(30, 30, 30))
            out_ext = self.work_dir / "extb.png"
            out_q = self.work_dir / "extb_q.png"
            captioner.render_captioned_image(ext_src, out_ext, "topstroke", "测试𠀀字")
            captioner.render_captioned_image(ext_src, out_q, "topstroke", "测试?字")
            self.assertTrue(_images_differ(out_ext, out_q))

    def test_user_path_audit_caption_regressions(self) -> None:
        from app.server import create_server

        srv = create_server(host="127.0.0.1", port=0, repo_root=REPO_ROOT, data_dir=self.work_dir / "up_cap_data")
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            src_img = srv.storage.outputs_dir / "up_cap_src.png"
            Image.new("RGB", (320, 320), (220, 230, 240)).save(src_img, "PNG")
            sid = srv.storage.list_sessions()[0]["id"]
            _, rid, _, _ = srv.storage.begin_run_in_session(sid, {"charIds": ["naiwa"]})
            srv.storage.append_item_to_run(
                sid, rid, {"id": "w_up_cap_1", "charId": "naiwa", "label": "双梗测试图", "image": "data/outputs/up_cap_src.png"}
            )
            srv.storage.append_item_to_run(
                sid, rid, {"id": "w_up_cap_2", "charId": "naiwa", "label": "出错目标图", "image": "data/outputs/up_cap_src.png"}
            )

            # --- UP-23: meme_duet with empty text & non-empty subText keeps text == "" ---
            duet_payload = {
                "captionStyle": "meme_duet",
                "captionText": "下句文案不应复制到上句",
                "captionConfig": {"style": "meme_duet", "text": "", "subText": "下句文案不应复制到上句"},
            }
            r_prev = requests.post(f"{base}/api/works/w_up_cap_1/caption-preview", json=duet_payload, timeout=10)
            self.assertEqual(r_prev.status_code, 200, r_prev.text)
            r_cap = requests.post(f"{base}/api/works/w_up_cap_1/caption", json=duet_payload, timeout=10)
            self.assertEqual(r_cap.status_code, 200, r_cap.text)
            self.assertEqual(r_cap.json()["captionConfig"]["text"], "")
            self.assertEqual(r_cap.json()["captionConfig"]["subText"], "下句文案不应复制到上句")

            # --- UP-47: batch caption returns skippedIds and names failing item on error ---
            r_batch = requests.post(
                f"{base}/api/works/batch-caption",
                json={
                    "workIds": ["w_up_cap_1", "w_missing_cap"],
                    "captionStyle": "meme_duet",
                    "captionText": "只放底部",
                    "captionConfig": {"style": "meme_duet", "text": "", "subText": "只放底部"},
                },
                timeout=10,
            )
            self.assertEqual(r_batch.status_code, 200, r_batch.text)
            bj = r_batch.json()
            self.assertEqual(bj["updated"], 1)
            self.assertEqual(bj["skippedIds"], ["w_missing_cap"])
            self.assertEqual(bj["items"][0]["captionConfig"]["text"], "")

            real_render = captioner.render_captioned_image
            calls = {"n": 0}

            def _boom_second(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("boom!")
                return real_render(*args, **kwargs)

            with mock.patch("app.storage.render_captioned_image", side_effect=_boom_second):
                with self.assertRaises(RuntimeError) as ctx:
                    srv.storage.batch_apply_work_caption(["w_up_cap_1", "w_up_cap_2"], "redbar", "测试")
            self.assertIn("出错目标图", str(ctx.exception))
            self.assertIn("w_up_cap_2", str(ctx.exception))
        finally:
            srv.shutdown_workers(timeout=2.0)
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)

    def test_captioner_extreme_inputs_16bit_atomic_and_overlay_validation(self) -> None:
        from PIL import ImageDraw, PngImagePlugin

        # 1. Narrow/short/tiny canvases with bottom_sub bgOpacity>0 and topstroke/burst never crash or yield 0-size boxes
        for sz in ((1, 1), (10, 10), (1000, 16), (16, 1000)):
            src = self._make_base_image(f"strip_{sz[0]}x{sz[1]}.png", sz)
            for st in ("redbar", "topstroke", "bottom_sub", "bubble", "burst"):
                for tdir in ("horizontal", "vertical"):
                    out = self.work_dir / f"strip_{sz[0]}x{sz[1]}_{st}_{tdir}.png"
                    cfg = {"textDir": tdir, "bgOpacity": 0.85, "subText": "副标题", "strokeScale": 2.0}
                    captioner.render_captioned_image(src, out, st, "极窄图测试", config=cfg)
                    with Image.open(out) as im_out:
                        im_out.verify()
                    prev = captioner.render_caption_preview(src, st, "极窄图测试", config=cfg)
                    self.assertEqual(len(prev["boxes"]), 1)
                    b = prev["boxes"][0]
                    self.assertGreater(b["w"], 0.0, f"Zero box width for {st} @ {sz} ({tdir}): {b}")
                    self.assertGreater(b["h"], 0.0, f"Zero box height for {st} @ {sz} ({tdir}): {b}")
            # Polaroid overlay on 1x1 must not fail
            out_pol = self.work_dir / f"strip_{sz[0]}x{sz[1]}_pol.png"
            captioner.render_captioned_image(src, out_pol, "polaroid", "测试", config={"frameMode": "overlay"})
            with Image.open(out_pol) as im_p:
                im_p.verify()

        # 2. 16-bit grayscale (I;16), 16-bit + tRNS, and signed 32-bit (I) images scale properly instead of blowing out to white
        p16_mid = self.work_dir / "i16_mid.png"
        Image.new("I;16", (32, 32), 32768).save(p16_mid)
        px_mid = captioner._composite_opaque_rgba(p16_mid).getpixel((0, 0))
        self.assertEqual(px_mid, (128, 128, 128, 255))

        p16_low = self.work_dir / "i16_low.png"
        Image.new("I;16", (32, 32), 200).save(p16_low)
        px_low = captioner._composite_opaque_rgba(p16_low).getpixel((0, 0))
        self.assertEqual(px_low, (0, 0, 0, 255))

        p16_trns = self.work_dir / "i16_trns.png"
        im16_t = Image.new("I;16", (32, 32), 1000)
        im16_t.putpixel((16, 16), 32768)
        im16_t.save(p16_trns, transparency=1000)
        res_t = captioner._composite_opaque_rgba(p16_trns)
        self.assertEqual(res_t.getpixel((0, 0)), (255, 255, 255, 255))
        self.assertEqual(res_t.getpixel((16, 16)), (128, 128, 128, 255))

        p32_neg = self.work_dir / "i32_neg.tiff"
        im32 = Image.new("I", (16, 16), -10000)
        im32.putpixel((8, 8), 10000)
        im32.save(p32_neg)
        res_32 = captioner._composite_opaque_rgba(p32_neg)
        self.assertEqual(res_32.getpixel((0, 0)), (0, 0, 0, 255))
        self.assertEqual(res_32.getpixel((8, 8)), (255, 255, 255, 255))

        # 3. DecompressionBombError raises clear size-limit ValueError
        dummy_src = self._make_base_image("bomb_dummy.png", (32, 32))
        with mock.patch("PIL.Image.open", side_effect=Image.DecompressionBombError("too big")):
            with self.assertRaisesRegex(ValueError, "超出安全限制"):
                captioner._composite_opaque_rgba(dummy_src)

        # 4. PNG metadata stripping & safe in-place atomic write (src_path == dst_path)
        meta_src = self.work_dir / "meta_inplace.png"
        png_info = PngImagePlugin.PngInfo()
        png_info.add_text("prompt", "internal secret prompt")
        png_info.add_text("author", "internal author")
        Image.new("RGB", (180, 180), (40, 80, 120)).save(meta_src, "PNG", pnginfo=png_info)
        captioner.render_captioned_image(meta_src, meta_src, "redbar", "原地写入测试")
        with Image.open(meta_src) as im_ip:
            self.assertNotIn("prompt", im_ip.info)
            self.assertNotIn("author", im_ip.info)
            self.assertEqual(im_ip.size, (180, 180))
        self.assertEqual(list(self.work_dir.glob("*.tmp")), [])

        # 5. render_caption_overlay_assets rejects bool / None / NaN / Inf / non-numeric / <=0 dims with ValueError
        for bw, bh in (
            (True, 100),
            (100, False),
            (None, 100),
            (float("nan"), 100),
            (float("inf"), 100),
            (100.5, 100),
            ("abc", 100),
            (0, 100),
            (-10, 100),
            (10001, 100),
        ):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for dims=({bw!r}, {bh!r})"):
                captioner.render_caption_overlay_assets(bw, bh, "redbar", "hi")  # type: ignore[arg-type]

        # 6. Grapheme-safe truncation and no-font fallback preserve cluster boundaries (no dangling ZWJ)
        dr = ImageDraw.Draw(Image.new("RGBA", (240, 240)))
        f_sans, _, _ = captioner._load_font(28, "sans")
        for lim in (20, 40, 55, 70, 90, 110):
            tr = captioner._truncate_line_to_width(dr, "a👩‍💻👍🏻b", f_sans, lim)
            self.assertNotIn("\u200d…", tr, f"Dangling ZWJ in truncated string at max_w={lim}: {tr!r}")
        with mock.patch("pathlib.Path.is_file", return_value=False):
            f_fb, _, cjk_fb, _ = captioner._load_font_styled(24, "sans", bold=False)
            self.assertEqual(captioner._safe_text_for_font("你好…abc", cjk_fb, font=f_fb), "??…abc")
            self.assertEqual(captioner._safe_text_for_font("👍🏻👩‍💻", cjk_fb, font=f_fb), "??")

        # 7. RTL, mixed BiDi, zero-width chars, and max-length unbreakable strings render cleanly
        rtl_src = self._make_base_image("rtl_base.png", (360, 360))
        for txt in ("\u200b", "مرحبا بالعالم", "שלום עולם", "Hello مرحبا 你好 😂", "W" * 160, "你" * 160):
            out_r = self.work_dir / "rtl_out.png"
            captioner.render_captioned_image(rtl_src, out_r, "bubble", txt, config={"textDir": "horizontal"})
            captioner.render_caption_preview(rtl_src, "burst", txt, config={"textDir": "vertical"})

    def test_wave2_float_la_atomic_retry_polaroid_alpha_and_graphemes(self) -> None:
        import os

        # 1. 32-bit float (F), constant out-of-range 32-bit int (I), I+tRNS, and La premultiplied grayscale
        pf_norm = self.work_dir / "f_norm.tiff"
        im_fn = Image.new("F", (16, 16), 0.5)
        im_fn.putpixel((0, 0), 0.0)
        im_fn.putpixel((8, 8), 1.0)
        im_fn.save(pf_norm)
        res_fn = captioner._composite_opaque_rgba(pf_norm)
        self.assertEqual(res_fn.getpixel((0, 0)), (0, 0, 0, 255))
        self.assertEqual(res_fn.getpixel((4, 4)), (128, 128, 128, 255))
        self.assertEqual(res_fn.getpixel((8, 8)), (255, 255, 255, 255))

        pf_signed = self.work_dir / "f_signed.tiff"
        im_fs = Image.new("F", (8, 8), -10.0)
        im_fs.putpixel((4, 4), 10.0)
        im_fs.save(pf_signed)
        res_fs = captioner._composite_opaque_rgba(pf_signed)
        self.assertEqual(res_fs.getpixel((0, 0)), (0, 0, 0, 255))
        self.assertEqual(res_fs.getpixel((4, 4)), (255, 255, 255, 255))

        pf_nonfin = self.work_dir / "f_nonfin.tiff"
        im_fnf = Image.new("F", (4, 4), 0.5)
        im_fnf.putpixel((0, 0), float("nan"))
        im_fnf.putpixel((1, 0), float("-inf"))
        im_fnf.putpixel((2, 0), float("inf"))
        im_fnf.save(pf_nonfin)
        res_fnf = captioner._composite_opaque_rgba(pf_nonfin)
        self.assertEqual(res_fnf.getpixel((0, 0)), (0, 0, 0, 255))
        self.assertEqual(res_fnf.getpixel((1, 0)), (0, 0, 0, 255))
        self.assertEqual(res_fnf.getpixel((2, 0)), (255, 255, 255, 255))
        self.assertEqual(res_fnf.getpixel((3, 0)), (128, 128, 128, 255))

        pi_const = self.work_dir / "i32_const_hi.tiff"
        Image.new("I", (8, 8), 100000).save(pi_const)
        self.assertEqual(captioner._composite_opaque_rgba(pi_const).getpixel((0, 0)), (255, 255, 255, 255))

        im_i_trns = Image.new("I", (8, 8), 1000)
        im_i_trns.putpixel((4, 4), 32768)
        im_i_trns.info["transparency"] = 1000
        res_it = captioner._convert_int_image_to_rgba(im_i_trns)
        self.assertEqual(res_it.getpixel((0, 0)), (255, 255, 255, 255))
        self.assertEqual(res_it.getpixel((4, 4)), (128, 128, 128, 255))

        # La premultiplied grayscale converts via LA->RGBA without Pillow ValueError
        im_la = Image.new("LA", (8, 8), (100, 128)).convert("La")
        with mock.patch("PIL.Image.open", return_value=im_la):
            res_la = captioner._composite_opaque_rgba(self.work_dir / "fake_la.png")
            self.assertEqual(res_la.mode, "RGBA")
            self.assertGreater(res_la.getpixel((0, 0))[0], 150)

        # 2. _save_png_atomic retries transient Windows PermissionError and cleans up .tmp on permanent error
        dst_retry = self.work_dir / "atomic_retry.png"
        real_replace = os.replace
        calls = {"n": 0}

        def _flaky_replace(src, dst):
            calls["n"] += 1
            if calls["n"] < 3:
                raise PermissionError("WinError 32 locked")
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=_flaky_replace), mock.patch("time.sleep"):
            captioner._save_png_atomic(Image.new("RGB", (32, 32), (10, 20, 30)), dst_retry)
        self.assertEqual(calls["n"], 3)
        self.assertTrue(dst_retry.is_file())
        self.assertEqual(list(self.work_dir.glob("*.tmp")), [])

        dst_fail = self.work_dir / "atomic_fail.png"
        with mock.patch("os.replace", side_effect=PermissionError("locked")), mock.patch("time.sleep"):
            with self.assertRaises(PermissionError):
                captioner._save_png_atomic(Image.new("RGB", (32, 32), (10, 20, 30)), dst_fail)
        self.assertEqual(list(self.work_dir.glob("*.tmp")), [])

        # 3. Polaroid inner hairline alpha-composites instead of overwriting into solid pure black (0, 0, 0)
        pol_src = self._make_base_image("pol_alpha_base.png", (300, 300), color=(120, 160, 200))
        pol_app = self.work_dir / "pol_alpha_app.png"
        captioner.render_captioned_image(
            pol_src, pol_app, "polaroid", "拍立得", config={"accentColor": "#FAF0E6", "frameMode": "append"}
        )
        with Image.open(pol_app) as im_pa:
            side_pad = (im_pa.size[0] - 300) // 2
            border_px = im_pa.getpixel((side_pad - 1, side_pad - 1))
            self.assertNotEqual(border_px, (0, 0, 0), "Polaroid append border must be alpha-blended, not pure black")
            self.assertGreater(border_px[0], 180)

        pol_ov = self.work_dir / "pol_alpha_ov.png"
        captioner.render_captioned_image(
            pol_src, pol_ov, "polaroid", "拍立得", config={"accentColor": "#FAF0E6", "frameMode": "overlay", "bgOpacity": 0.9}
        )
        with Image.open(pol_ov) as im_po:
            sp = max(8, (min(max(12, ((int(round(300 * 0.052)) + 1) // 2) * 2), int(round(300 * 0.14))) // 2) * 2)
            border_ov = im_po.getpixel((sp - 1, sp - 1))
            self.assertNotEqual(border_ov, (0, 0, 0), "Polaroid overlay border must be alpha-blended, not pure black")
            self.assertGreater(border_ov[0], 150)

        # 4. Tiny canvas boxes for meme_duet and polaroid overlay stay positive non-zero
        for sz in ((1, 1), (2, 2), (10, 10), (16, 1000)):
            tiny_src = self._make_base_image(f"tiny_frame_{sz[0]}x{sz[1]}.png", sz)
            for st, fm in (("meme_duet", "append"), ("polaroid", "overlay")):
                prev = captioner.render_caption_preview(tiny_src, st, "极小测试", config={"frameMode": fm, "subText": "副"})
                self.assertEqual(len(prev["boxes"]), 1)
                self.assertGreater(prev["boxes"][0]["w"], 0.0, f"Zero width for {st}@{sz}: {prev['boxes'][0]}")
                self.assertGreater(prev["boxes"][0]["h"], 0.0, f"Zero height for {st}@{sz}: {prev['boxes'][0]}")

        # 5. Grapheme cluster splitting keeps ccc=0 combining marks (Me/Mc), emoji tag flags, and trailing ZWJ intact
        self.assertEqual(captioner._split_graphemes("a\u20dd"), ["a\u20dd"])
        self.assertEqual(captioner._split_graphemes("क\u093e"), ["क\u093e"])
        self.assertEqual(captioner._split_graphemes("🏴󠁧󠁢󠁥󠁮󠁧󠁿"), ["🏴󠁧󠁢󠁥󠁮󠁧󠁿"])
        self.assertEqual(captioner._split_graphemes("👩\u200d"), ["👩\u200d"])
        with mock.patch("pathlib.Path.is_file", return_value=False):
            f_fb, _, cjk_fb, _ = captioner._load_font_styled(24, "sans", bold=False)
            self.assertEqual(captioner._safe_text_for_font("a\u200bb", cjk_fb, font=f_fb), "ab")
            self.assertEqual(captioner._safe_text_for_font("\u200b", cjk_fb, font=f_fb), "Meme")

    def test_wave3_trns_bytes_float_nan_narrow_clipping_and_rich_perf(self) -> None:
        import struct
        import time

        # 1. I;16B / I;16L / I / F with 2-byte bytes tRNS, bool tRNS, and F int tRNS never crash or leak alpha=0
        im_16b = Image.frombytes("I;16B", (2, 1), struct.pack(">HH", 0x0102, 0x8000))
        im_16b.info["transparency"] = struct.pack(">H", 0x0102)
        out_16b = captioner._convert_int_image_to_rgba(im_16b)
        self.assertEqual(out_16b.getpixel((0, 0)), (255, 255, 255, 255))
        self.assertEqual(out_16b.getpixel((1, 0)), (128, 128, 128, 255))

        im_16l = Image.frombytes("I;16L", (2, 1), struct.pack("<HH", 0x0102, 0x8000))
        im_16l.info["transparency"] = struct.pack("<H", 0x0102)
        out_16l = captioner._convert_int_image_to_rgba(im_16l)
        self.assertEqual(out_16l.getpixel((0, 0)), (255, 255, 255, 255))
        self.assertEqual(out_16l.getpixel((1, 0)), (128, 128, 128, 255))

        im_i_bytes = Image.new("I", (2, 1), 0x0102)
        im_i_bytes.putpixel((1, 0), 0x8000)
        im_i_bytes.info["transparency"] = b"\x01\x02"
        out_ib = captioner._convert_int_image_to_rgba(im_i_bytes)
        self.assertEqual(out_ib.getpixel((0, 0)), (255, 255, 255, 255))
        self.assertEqual(out_ib.getpixel((1, 0)), (128, 128, 128, 255))

        im_bool_trns = Image.new("I;16", (2, 1), 1)
        im_bool_trns.info["transparency"] = True
        self.assertEqual(captioner._convert_int_image_to_rgba(im_bool_trns).getpixel((0, 0)), (0, 0, 0, 255))

        for bad_f_trns in (128, b"\x01\x02"):
            im_ft = Image.new("F", (2, 1), 0.5)
            im_ft.info["transparency"] = bad_f_trns
            self.assertEqual(captioner._convert_int_image_to_rgba(im_ft).getpixel((0, 0)), (128, 128, 128, 255))

        # 2. F mode all-NaN, all-±Inf, negative-only, and constant >255 with hidden non-(0,0) NaN
        self.assertEqual(captioner._convert_int_image_to_rgba(Image.new("F", (2, 2), float("nan"))).getpixel((0, 0)), (0, 0, 0, 255))
        self.assertEqual(captioner._convert_int_image_to_rgba(Image.new("F", (2, 2), float("inf"))).getpixel((0, 0)), (255, 255, 255, 255))
        self.assertEqual(captioner._convert_int_image_to_rgba(Image.new("F", (2, 2), float("-inf"))).getpixel((0, 0)), (0, 0, 0, 255))
        im_neg = Image.new("F", (2, 1), -10.0)
        im_neg.putpixel((1, 0), -2.0)
        out_neg = captioner._convert_int_image_to_rgba(im_neg)
        self.assertEqual(out_neg.getpixel((0, 0)), (0, 0, 0, 255))
        self.assertEqual(out_neg.getpixel((1, 0)), (255, 255, 255, 255))
        self.assertEqual(captioner._convert_int_image_to_rgba(Image.new("F", (2, 1), -5.0)).getpixel((0, 0)), (0, 0, 0, 255))

        im_hidden_nan = Image.new("F", (4, 4), 1000.0)
        im_hidden_nan.putpixel((2, 2), float("nan"))
        out_hn = captioner._convert_int_image_to_rgba(im_hidden_nan)
        self.assertEqual(out_hn.getpixel((0, 0)), (255, 255, 255, 255))
        self.assertEqual(out_hn.getpixel((2, 2)), (0, 0, 0, 255))

        # La premultiplied grayscale un-premultiplication matches mathematical over-white composite
        for lp, alpha, expected in ((64, 128, 191), (100, 128, 227), (0, 0, 255), (100, 255, 100)):
            im_la = Image.frombytes("La", (2, 2), bytes([lp, alpha]) * 4)
            with mock.patch("PIL.Image.open", return_value=im_la):
                px = captioner._composite_opaque_rgba(self.work_dir / "la_exact.png").getpixel((0, 0))
                self.assertEqual(px, (expected, expected, expected, 255))

        # 3. _save_png_atomic cleans up temp file when im.save() raises and accepts str destination
        class _FailSaveImg:
            def save(self, *args, **kwargs):
                raise OSError("disk full")

        with self.assertRaises(OSError):
            captioner._save_png_atomic(_FailSaveImg(), self.work_dir / "save_err.png")  # type: ignore[arg-type]
        self.assertEqual(list(self.work_dir.glob("*.tmp")), [])
        str_dst = str(self.work_dir / "atomic_str_path.png")
        captioner._save_png_atomic(Image.new("RGB", (8, 8), (12, 34, 56)), str_dst)
        self.assertTrue(Path(str_dst).is_file())

        # 4. Narrow canvases keep text visible inside canvas for polaroid/burst/whitebar/blackbar/topstroke
        for sz in ((16, 200), (24, 200)):
            nsrc = self._make_base_image(f"narrow_vis_{sz[0]}x{sz[1]}.png", sz, color=(100, 120, 140))
            for st, fm in (
                ("polaroid", "overlay"),
                ("polaroid", "append"),
                ("burst", "append"),
                ("whitebar", "overlay"),
                ("blackbar", "overlay"),
                ("topstroke", "append"),
            ):
                out_n = self.work_dir / f"narrow_{st}_{fm}_{sz[0]}.png"
                captioner.render_captioned_image(
                    nsrc,
                    out_n,
                    st,
                    "测试",
                    config={
                        "frameMode": fm,
                        "textColor": "#FF0000",
                        "accentColor": "#000000" if st == "topstroke" else "#FFFFFF",
                        "strokeScale": 2.5 if st == "topstroke" else 0.0,
                    },
                )
                with Image.open(out_n) as im_n:
                    pxs = list(im_n.get_flattened_data()) if hasattr(im_n, "get_flattened_data") else list(im_n.getdata())
                    red_px = sum(1 for r, g, b in pxs if r > 180 and g < 80 and b < 80)
                    self.assertGreater(red_px, 0, f"Text clipped completely off-canvas for {st} ({fm}) @ {sz}")

        # 5. subText line count capped, DoS layer/invalid inputs rejected, and 5-layer rich+emoji stays fast
        norm_sub = captioner.normalize_caption_config("bottom_sub", "主标题", {"subText": ("行\n" * 40).strip()})
        self.assertLessEqual(len(norm_sub["subText"].split("\n")), captioner._MAX_LINES)
        for bad_cfg in (
            {"fontScale": float("nan")},
            {"strokeScale": float("inf")},
            {"posX": float("-inf")},
            {"textColor": "#12"},
            {"accentColor": "rgb(bad)"},
            {"textColor": 123},
            {"extraLayers": [{"style": "redbar", "text": "x"}] * 100},
            {"extraLayers": [123]},
        ):
            with self.assertRaises(ValueError):
                captioner.normalize_caption_config("redbar", "测试", bad_cfg)

        perf_src = self._make_base_image("perf_rich_base.png", (512, 512))
        long_cjk = "奶蛙抽象梗图生成测试" * 15 + "🎉"
        extra_4 = [
            {"style": "bubble", "text": "奶蛙测试文字" * 19 + "🔥", "textSpans": [{"start": 0, "end": 6, "scale": 1.4}]}
            for _ in range(4)
        ]
        t0 = time.monotonic()
        prev_perf = captioner.render_caption_preview(
            perf_src,
            "redbar",
            long_cjk,
            config={"textSpans": [{"start": 0, "end": 10, "scale": 1.5, "color": "#FFFF00"}], "extraLayers": extra_4},
        )
        self.assertEqual(len(prev_perf["boxes"]), 5)
        self.assertLess(time.monotonic() - t0, 5.0, "Cached rich+emoji 5-layer preview should finish well under 5s")

        # 6. Animated GIF (P+tRNS) and animated WebP (RGBA) inputs decode cleanly for static caption rendering
        gif_src = self.work_dir / "anim_in.gif"
        gf0 = Image.new("P", (64, 64), 0)
        gf0.putpalette([255, 0, 0, 0, 255, 0] + [0] * (768 - 6))
        gf1 = Image.new("P", (64, 64), 1)
        gf1.putpalette([255, 0, 0, 0, 255, 0] + [0] * (768 - 6))
        gf0.save(gif_src, save_all=True, append_images=[gf1], duration=100, loop=0, transparency=0)
        webp_src = self.work_dir / "anim_in.webp"
        Image.new("RGBA", (64, 64), (0, 120, 255, 128)).save(
            webp_src, save_all=True, append_images=[Image.new("RGBA", (64, 64), (255, 0, 0, 255))], duration=100, loop=0
        )
        for anim_in in (gif_src, webp_src):
            out_a = self.work_dir / f"cap_{anim_in.stem}.png"
            captioner.render_captioned_image(anim_in, out_a, "redbar", "动图首帧")
            self.assertTrue(out_a.is_file())
            prev_a = captioner.render_caption_preview(anim_in, "polaroid", "动图预览")
            self.assertEqual(len(prev_a["boxes"]), 1)

    def test_wave4_font_cache_gc_vertical_zwsp_narrow_and_extra_layer_fuzzing(self) -> None:
        import gc
        from PIL import ImageDraw, ImageFont

        # 1. Per-render font cache resists GC id() reuse across different fonts, sizes, and in-memory BytesIO fonts
        cache_mem: dict[object, object] = {}
        for sz in (12, 16, 20, 24, 32, 48):
            fd = ImageFont.load_default(size=sz)
            self.assertFalse(captioner._font_has_glyph(fd, "奶", cache=cache_mem))
            self.assertTrue(captioner._font_has_glyph(fd, "A", cache=cache_mem))
            del fd
        gc.collect()
        self.assertEqual(len(cache_mem.get("__font_refs__", {})), 6)

        resolved_cjk = captioner._resolve_font_candidate("sans", False)
        if resolved_cjk is not None:
            cjk_path = resolved_cjk[0]
            cache_mix: dict[object, object] = {}
            for _ in range(40):
                fd = ImageFont.load_default(size=24)
                self.assertFalse(captioner._font_has_glyph(fd, "奶", cache=cache_mix))
                del fd
            gc.collect()
            for _ in range(40):
                fc = ImageFont.truetype(cjk_path, size=24)
                self.assertTrue(captioner._font_has_glyph(fc, "奶", cache=cache_mix))
                del fc
            # Different sizes of the same font file never share stale notdef masks
            cache_sz: dict[object, object] = {}
            for _ in range(30):
                f_big = ImageFont.truetype(cjk_path, size=48)
                self.assertTrue(captioner._font_has_glyph(f_big, "A", cache=cache_sz))
                del f_big
            gc.collect()
            for _ in range(30):
                f_sm = ImageFont.truetype(cjk_path, size=12)
                self.assertFalse(captioner._font_has_glyph(f_sm, "\U000f0000", cache=cache_sz))
                del f_sm

        # Multi-layer mixed-font/size/bold/vertical/emoji render exercises shared cache safely
        mix_src = self._make_base_image("w4_mix_base.png", (512, 512), color=(48, 72, 108))
        mix_prev = captioner.render_caption_preview(
            mix_src,
            "polaroid",
            "（奶蛙）2026 😂",
            config={
                "subText": "副标 A-Z",
                "textSpans": [
                    {"start": 0, "end": 4, "font": "kaiti", "bold": True, "scale": 1.4, "color": "#DC2626"},
                    {"start": 4, "end": 8, "font": "serif", "bold": False, "scale": 0.8},
                ],
                "extraLayers": [
                    {"style": "redbar", "text": "横排\n👩‍💻🔥", "fontFamily": "modern", "fontBold": True, "fontScale": 1.3},
                    {"style": "bubble", "text": "（竖排）…～\n123", "textDir": "vertical", "fontFamily": "serif", "fontScale": 0.8},
                    {"style": "burst", "text": "急了！👍🏻", "textDir": "vertical", "fontFamily": "kaiti", "fontBold": True},
                    {"style": "topstroke", "text": "Hello 奶蛙", "fontFamily": "sans", "fontScale": 1.5},
                ],
            },
        )
        self.assertEqual(len(mix_prev["boxes"]), 5)

        # 2. Zero-width format chars never inject "Meme" in rich/no-CJK mode and never bloat vertical columns
        with mock.patch("pathlib.Path.is_file", return_value=False):
            dr_no = ImageDraw.Draw(Image.new("RGBA", (400, 400)))
            _, _, _, _, rich_lines = captioner._fit_rich_lines(
                dr_no,
                "Hello\u200bWorld",
                [{"start": 5, "end": 6, "bold": True}],
                24,
                10,
                300,
                200,
                font_family="sans",
            )
            self.assertEqual("".join(r["text"] for ln in rich_lines for _, r in ln["runs"]), "HelloWorld")
            _, v_cols, *_ = captioner._fit_vertical_rich_cols(
                dr_no,
                "Hello\u200bWorld",
                None,
                24,
                10,
                300,
                200,
                font_family="sans",
                font_bold=True,
            )
            self.assertEqual("".join(it["glyph"] for col in v_cols for it in col), "HelloWorld")
            # Pure zero-width rich caption renders safely without crashing
            out_zw = self.work_dir / "w4_zw_nocjk.png"
            captioner.render_captioned_image(mix_src, out_zw, "redbar", "\u200b", config={"fontBold": True, "textDir": "vertical"})
            with Image.open(out_zw) as im_zw:
                im_zw.verify()

        dr_cjk = ImageDraw.Draw(Image.new("RGBA", (300, 300)))
        f_sans, _, _ = captioner._load_font(32, "sans")
        _, hs_zw, *_ = captioner._layout_vertical_columns(dr_cjk, "你\u200b好", f_sans, 32, 0, 300, {})
        _, hs_plain, *_ = captioner._layout_vertical_columns(dr_cjk, "你好", f_sans, 32, 0, 300, {})
        self.assertEqual(hs_zw, hs_plain)
        self.assertEqual(captioner._safe_text_for_font("你\u200b好", True), "你好")
        self.assertEqual(captioner._safe_text_for_font("👩‍💻", True), "👩‍💻")

        # 3. Vertical writing mode across ALL 10 styles with CJK punct, Latin/digits, emoji, ZWJ, subText, >max_lines
        v_text = "（测试）【2026】—－…～〜\nHello 100% 👩‍💻🔥👍🏻\n三列\n四列\n五列\n六列\n七列截断"
        norm_v = captioner.normalize_caption_config("bottom_sub", v_text, {"textDir": "vertical", "subText": "副1\n副2\n副3\n副4\n副5\n副6\n副7"})
        self.assertLessEqual(len(norm_v["text"].split("\n")), captioner._MAX_LINES)
        self.assertLessEqual(len(norm_v["subText"].split("\n")), captioner._MAX_LINES)
        for st in sorted(EXPECTED_STYLES):
            out_v = self.work_dir / f"w4_vert_{st}.png"
            v_cfg = {"textDir": "vertical", "subText": "副标 2026 😂", "strokeScale": 1.2, "bgOpacity": 0.85}
            captioner.render_captioned_image(mix_src, out_v, st, v_text, config=v_cfg)
            with Image.open(out_v) as im_v:
                im_v.verify()
            prev_v = captioner.render_caption_preview(mix_src, st, v_text, config=v_cfg)
            if st != "none":
                self.assertEqual(len(prev_v["boxes"]), 1)
                self.assertGreater(prev_v["boxes"][0]["w"], 0.0)
                self.assertGreater(prev_v["boxes"][0]["h"], 0.0)

        # Narrow & short canvases keep vertical primary text visible across all 5 overlay styles (incl. bottom_sub + subText)
        for sz in ((16, 200), (24, 200), (200, 16), (200, 24)):
            nsrc = self._make_base_image(f"w4_vnarrow_{sz[0]}x{sz[1]}.png", sz, color=(100, 120, 140))
            for st in ("redbar", "topstroke", "bottom_sub", "bubble", "burst"):
                out_vn = self.work_dir / f"w4_vn_{st}_{sz[0]}x{sz[1]}.png"
                captioner.render_captioned_image(
                    nsrc,
                    out_vn,
                    st,
                    "测试竖排",
                    config={
                        "textDir": "vertical",
                        "subText": "副标" if st == "bottom_sub" else "",
                        "textColor": "#FF0000",
                        "accentColor": "#000000" if st == "topstroke" else "#FFFFFF",
                        "strokeScale": 0.0,
                    },
                )
                with Image.open(out_vn) as im_vn:
                    pxs = list(im_vn.get_flattened_data()) if hasattr(im_vn, "get_flattened_data") else list(im_vn.getdata())
                    red_px = sum(1 for r, g, b in pxs if r > 180 and g < 80 and b < 80)
                    self.assertGreater(red_px, 0, f"Vertical primary text clipped off-canvas for {st} @ {sz}")

        # 4. extraLayers deduplicates explicit/auto/truncated IDs, clamps negatives, and rejects malformed inputs
        norm_dup = captioner.normalize_caption_config(
            "none",
            "",
            {
                "extraLayers": [
                    {"id": "dup", "style": "bubble", "text": "一"},
                    {"id": "dup", "style": "bubble", "text": "二"},
                    {"id": "layer_4", "style": "redbar", "text": "三"},
                    {"style": "burst", "text": "四"},
                ]
            },
        )
        ids_dup = [layer["id"] for layer in norm_dup["extraLayers"]]
        self.assertEqual(len(ids_dup), 4)
        self.assertEqual(len(set(ids_dup)), 4, f"Duplicate extraLayer IDs leaked: {ids_dup}")

        long_prefix = "x" * 40
        norm_trunc = captioner.normalize_caption_config(
            "none",
            "",
            {
                "extraLayers": [
                    {"id": long_prefix + "a", "style": "bubble", "text": "A"},
                    {"id": long_prefix + "b", "style": "bubble", "text": "B"},
                ]
            },
        )
        ids_trunc = [layer["id"] for layer in norm_trunc["extraLayers"]]
        self.assertEqual(len(set(ids_trunc)), 2)
        self.assertTrue(all(len(lid) <= 40 for lid in ids_trunc))

        norm_neg = captioner.normalize_caption_config(
            "none",
            "",
            {
                "extraLayers": [
                    {
                        "style": "bubble",
                        "text": "边界",
                        "fontScale": -5,
                        "strokeScale": -2,
                        "bgOpacity": -1,
                        "posX": -0.5,
                        "posY": -9.0,
                    }
                ]
            },
        )
        el0 = norm_neg["extraLayers"][0]
        self.assertEqual((el0["fontScale"], el0["strokeScale"], el0["bgOpacity"], el0["posX"], el0["posY"]), (0.5, 0.0, 0.0, 0.0, 0.0))

        for bad_extra in (
            [None],
            ["bad"],
            [{"style": "whitebar", "text": "x"}],
            [{"style": "none", "text": "x"}],
            [{"style": 123, "text": "x"}],
            [{"style": "bubble", "text": "x", "fontScale": "NaN"}],
            [{"style": "bubble", "text": "x", "strokeScale": float("inf")}],
            [{"style": "bubble", "text": "x", "bgOpacity": float("-inf")}],
            [{"style": "bubble", "text": "x", "posX": float("nan")}],
            [{"style": "bubble", "text": "x", "posY": True}],
            [{"style": "bubble", "text": "x", "textColor": "#GGG000"}],
            [{"style": "bubble", "text": "x", "accentColor": 42}],
        ):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for extraLayers={bad_extra!r}"):
                captioner.normalize_caption_config("none", "", {"extraLayers": bad_extra})  # type: ignore[arg-type]

        # Zero-width + ZWJ combinations MUST strip dangling format chars for rendering while preserving valid ZWJ emoji
        self.assertEqual(captioner._split_graphemes("\u200b\u200dA"), ["\u200b", "\u200d", "A"])
        self.assertEqual(captioner._split_graphemes("\ufeff\u200d你"), ["\ufeff", "\u200d", "你"])
        self.assertEqual(captioner._split_graphemes("👨‍👩‍👧‍👦"), ["👨‍👩‍👧‍👦"])
        self.assertEqual(captioner._clean_grapheme_for_render("A\u200d"), "A")
        self.assertEqual(captioner._clean_grapheme_for_render("👨‍👩‍👧‍👦"), "👨‍👩‍👧‍👦")
        self.assertEqual(captioner._safe_text_for_font("\u200b\u200dA\u200d", True), "A")
        self.assertEqual(captioner._safe_text_for_font("\u200b\u200dA\u200d", False, font=ImageFont.load_default()), "A")
        self.assertEqual(captioner._safe_text_for_font("\u200b\u200d", True), "Meme")

    def test_r1_pkg09_captioner_regressions(self) -> None:
        from PIL import ImageDraw, ImageFont

        # R1-205: Overlay frame modes reserve padding inside clamped bar/chin height (no clipping to edge)
        overlay_cases = [
            (
                "blackbar",
                (1000, 1000),
                "一二三四\n五六七八\n九十一二",
                {
                    "frameMode": "overlay",
                    "fontScale": 2.0,
                    "strokeScale": 2.5,
                    "bgOpacity": 0.0,
                    "subText": "副一二\n副三四\n副五六",
                },
            ),
            (
                "whitebar",
                (400, 100),
                "第一行测试\n第二行测试",
                {"frameMode": "overlay", "fontScale": 2.0, "bgOpacity": 0.0},
            ),
            (
                "polaroid",
                (300, 100),
                "拍立得主标题\n第二行",
                {"frameMode": "overlay", "fontScale": 2.0, "bgOpacity": 0.0, "subText": "副标题"},
            ),
        ]
        for st, sz, txt, cfg in overlay_cases:
            base_im = Image.new("RGBA", sz, (100, 100, 100, 255))
            nc = captioner.normalize_caption_config(st, txt, cfg)
            out_im, box = getattr(captioner, f"_draw_{st}")(base_im, nc, {})
            ink = ImageChops.difference(base_im.convert("RGB"), out_im.convert("RGB")).getbbox()
            self.assertIsNotNone(ink, f"Expected visible overlay ink for {st} @ {sz}")
            assert ink is not None
            bar_y0, bar_y1 = box[1], box[1] + box[3]
            self.assertGreater(ink[1], bar_y0, f"{st} overlay ink touched top bar edge ({ink[1]} <= {bar_y0})")
            self.assertLess(ink[3], bar_y1, f"{st} overlay ink touched bottom bar edge ({ink[3]} >= {bar_y1})")

        # R1-206: Bounded process-level font/glyph LRU reused across renders, cleared by _clear_font_cache, bypassed on mock
        captioner._clear_font_cache()
        src_cache = self._make_base_image("cache_lru.png", (320, 320))
        captioner.render_caption_preview(src_cache, "redbar", "缓存复用测试")
        with mock.patch("app.captioner.ImageFont.truetype", wraps=ImageFont.truetype) as spy_tt:
            captioner.render_caption_preview(src_cache, "redbar", "缓存复用测试")
            self.assertEqual(spy_tt.call_count, 0, "Expected repeated render to hit process-level font LRU cache")
        # Bounded size cap <= _FONT_OBJ_CACHE_MAX
        for sz_i in range(10, 82):
            captioner._load_font_styled(sz_i, "sans", bold=False)
        self.assertLessEqual(len(captioner._FONT_OBJ_CACHE), captioner._FONT_OBJ_CACHE_MAX)
        # Mocked Path.is_file bypasses global cache cleanly
        with mock.patch("pathlib.Path.is_file", return_value=False):
            _, _, cjk_mock, _ = captioner._load_font_styled(24, "sans", bold=False)
            self.assertFalse(cjk_mock)
        captioner._clear_font_cache()
        self.assertEqual(len(captioner._FONT_OBJ_CACHE), 0)
        self.assertEqual(len(captioner._GLYPH_PROBE_CACHE), 0)

        # R1-207: _composite_opaque_rgba sanitizes malformed transparency & wraps Pillow ValueError/TypeError cleanly
        bad_trns_cases = [
            ("P", (0, 1)),
            ("P", 999),
            ("P", True),
            ("P", b"\x00" * 300),
            ("RGB", (10, 20, 30, 1)),
            ("L", (1, 2)),
        ]
        for mode, bad_trns in bad_trns_cases:
            im_bad = Image.new(mode, (16, 16))
            im_bad.info["transparency"] = bad_trns
            with mock.patch("PIL.Image.open", return_value=im_bad):
                out_rgba = captioner._composite_opaque_rgba(src_cache)
                self.assertEqual(out_rgba.mode, "RGBA")
                self.assertEqual(out_rgba.size, (16, 16))
        for err_exc in (TypeError("pillow internal type mismatch"), ValueError("raw pillow decode error")):
            fake_err_im = mock.MagicMock()
            fake_err_im.__enter__.return_value = fake_err_im
            fake_err_im.size = (32, 32)
            fake_err_im.mode = "RGB"
            fake_err_im.info = {}
            fake_err_im.convert.side_effect = err_exc
            with mock.patch("PIL.Image.open", return_value=fake_err_im), mock.patch(
                "app.captioner.ImageOps.exif_transpose", side_effect=lambda x: x
            ):
                with self.assertRaisesRegex(ValueError, "图片文件损坏或格式不受支持"):
                    captioner._composite_opaque_rgba(src_cache)

        # R1-227: Non-string enum values rejected with ValueError instead of str() coercion
        bad_enum_cases = [
            (False, "ok", None),
            (123, "ok", None),
            ("redbar", "ok", {"style": False}),
            ("redbar", "ok", {"frameMode": False}),
            ("redbar", "ok", {"frameMode": 123}),
            ("redbar", "ok", {"textDir": False}),
            ("redbar", "ok", {"textDir": 456}),
            ("redbar", "ok", {"fontFamily": False}),
            ("redbar", "ok", {"align": 123}),
            ("redbar", "ok", {"tailDir": False}),
            ("none", "", {"extraLayers": [{"style": False, "text": "x"}]}),
            ("none", "", {"extraLayers": [{"style": "bubble", "text": "x", "fontFamily": 1}]}),
            ("none", "", {"extraLayers": [{"style": "bubble", "text": "x", "align": False}]}),
            ("none", "", {"extraLayers": [{"style": "bubble", "text": "x", "tailDir": 9}]}),
            ("none", "", {"extraLayers": [{"style": "bubble", "text": "x", "textDir": False}]}),
        ]
        for st_arg, txt_arg, cfg_arg in bad_enum_cases:
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {(st_arg, txt_arg, cfg_arg)!r}"):
                captioner.normalize_caption_config(st_arg, txt_arg, cfg_arg)  # type: ignore[arg-type]

        # R1-228: Vertical wrap strips trailing space on mid-paragraph column breaks (plain & rich)
        dr_v = ImageDraw.Draw(Image.new("RGBA", (200, 200)))
        f_v, _, _ = captioner._load_font(32, "sans")
        cols_p, hs_p, *_ = captioner._layout_vertical_columns(dr_v, "你 好", f_v, 32, 0, 50, {})
        self.assertEqual([[item[0] for item in col] for col in cols_p], [["你"], ["好"]])
        self.assertEqual(hs_p[0], hs_p[1])
        styles_v = captioner._expand_char_styles(len("你 好"), [{"start": 0, "end": 1, "bold": True}], "sans", False)
        cols_r, _, hs_r, *_ = captioner._layout_vertical_rich_columns(dr_v, "你 好", styles_v, 32, 0.0, 0.0, 50, {}, {})
        self.assertEqual([[item["glyph"] for item in col] for col in cols_r], [["你"], ["好"]])
        self.assertEqual(hs_r[0], hs_r[1])

        # R1-229: Large bubble/burst boxes (>2_000_000 px) use ss=1 without resize and render cleanly
        big_canvas = Image.new("RGBA", (3600, 3000), (0, 0, 0, 0))
        big_b_cfg = captioner.normalize_caption_config(
            "bubble",
            "一二三四五六七八九十\n一二三四五六七八九十\n一二三四五六七八九十",
            {"fontScale": 2.0, "bgOpacity": 0.0},
        )
        big_s_canvas = Image.new("RGBA", (2600, 2600), (0, 0, 0, 0))
        big_s_cfg = captioner.normalize_caption_config(
            "burst", "一二三四五六\n一二三四五六\n一二三四五六", {"fontScale": 2.0, "bgOpacity": 0.0}
        )
        orig_resize = Image.Image.resize
        with mock.patch.object(Image.Image, "resize", autospec=True, side_effect=orig_resize) as spy_resize:
            _, _, bw_b, bh_b, _, _ = captioner._draw_bubble(big_canvas, big_b_cfg, {})
            _, _, bw_s, bh_s, _, _ = captioner._draw_burst(big_s_canvas, big_s_cfg, {})
            self.assertGreater(bw_b * bh_b, 2_000_000)
            self.assertGreater(bw_s * bh_s, 2_000_000)
            self.assertEqual(spy_resize.call_count, 0, "ss=1 large bubble/burst should skip LANCZOS resize")
        self.assertIsNotNone(big_canvas.getbbox())
        self.assertIsNotNone(big_s_canvas.getbbox())

        # R1-230: Short-canvas blackbar overlay does not overlap top/bottom bars, and meme_duet splits half-height
        bb_im = Image.new("RGBA", (100, 40), (100, 100, 100, 255))
        bb_cfg = captioner.normalize_caption_config(
            "blackbar", "短图", {"frameMode": "overlay", "bgOpacity": 0.5, "accentColor": "#000000", "textColor": "#000000"}
        )
        bb_out, bb_box = captioner._draw_blackbar(bb_im, bb_cfg, {})
        # With bgOpacity=0.5 black over gray 100, a single layer gives ~50; double-composited overlap would drop to ~25
        for y_row in range(40):
            r_val = bb_out.getpixel((0, y_row))[0]
            self.assertGreaterEqual(r_val, 40, f"Blackbar overlay double-composited overlap at row {y_row}: r={r_val}")
        self.assertEqual(bb_box[1] + bb_box[3], 40)

        md_both = Image.new("RGBA", (200, 40), (0, 0, 0, 0))
        md_cfg_both = captioner.normalize_caption_config(
            "meme_duet",
            "上句一行\n上句二行",
            {"subText": "下句一行\n下句二行", "strokeScale": 0.0, "textColor": "#FF0000"},
        )
        out_both, _ = captioner._draw_meme_duet(md_both, md_cfg_both, {})
        red_rows = {y for y in range(40) if any(out_both.getpixel((x, y))[0] > 180 for x in range(200))}
        self.assertTrue(any(y < 19 for y in red_rows), f"Expected top meme_duet text rows: {sorted(red_rows)}")
        self.assertTrue(any(y > 20 for y in red_rows), f"Expected bottom meme_duet text rows: {sorted(red_rows)}")
        self.assertNotIn(19, red_rows, f"meme_duet top/bottom overlapped across center row 19: {sorted(red_rows)}")
        self.assertNotIn(20, red_rows, f"meme_duet top/bottom overlapped across center row 20: {sorted(red_rows)}")

        # R1-231: Compact float32 array conversion of non-finite 'F' images handles mixed & extreme values
        im_f_mix = Image.new("F", (5, 1), 0.0)
        for idx_f, val_f in enumerate((float("nan"), float("-inf"), float("inf"), -20.0, 20.0)):
            im_f_mix.putpixel((idx_f, 0), val_f)
        out_f_mix = captioner._convert_int_image_to_rgba(im_f_mix)
        self.assertEqual(out_f_mix.getpixel((0, 0)), (0, 0, 0, 255))
        self.assertEqual(out_f_mix.getpixel((1, 0)), (0, 0, 0, 255))
        self.assertEqual(out_f_mix.getpixel((2, 0)), (255, 255, 255, 255))
        self.assertEqual(out_f_mix.getpixel((3, 0)), (0, 0, 0, 255))
        self.assertEqual(out_f_mix.getpixel((4, 0)), (255, 255, 255, 255))

    def test_r2_pkg02_captioner_surrogates_and_grapheme_truncation(self) -> None:
        # R2-022: Unpaired UTF-16 surrogates rejected across _clean_text_value and normalize_caption_config
        for bad_txt in ("abc\ud800def", "\udfff", "ok\udc00"):
            with self.assertRaisesRegex(ValueError, "非法字符"):
                captioner._clean_text_value(bad_txt, 160)
            with self.assertRaisesRegex(ValueError, "非法字符"):
                captioner.normalize_caption_config("redbar", bad_txt)
            with self.assertRaisesRegex(ValueError, "非法字符"):
                captioner.normalize_caption_config("redbar", "", {"text": bad_txt})
            with self.assertRaisesRegex(ValueError, "非法字符"):
                captioner.normalize_caption_config("redbar", "ok", {"subText": bad_txt})
            with self.assertRaisesRegex(ValueError, "非法字符"):
                captioner.normalize_caption_config("none", "", {"extraLayers": [{"id": bad_txt, "style": "bubble", "text": "hi"}]})

        # R2-028: _clean_text_value truncates strictly on grapheme boundaries (no dangling ZWJ / dropped combining mark)
        zwj_src = "a" * 158 + "\U0001f468\u200d\U0001f4bb"
        zwj_out = captioner._clean_text_value(zwj_src, 160)
        self.assertEqual(zwj_out, "a" * 158)
        self.assertNotIn("\u200d", zwj_out)

        comb_src = "a" * 159 + "e\u0301"
        comb_out = captioner._clean_text_value(comb_src, 160)
        self.assertEqual(comb_out, "a" * 159)
        self.assertFalse(comb_out.endswith("e"))

        self.assertEqual(captioner._clean_text_value("e\u0301", 1), "")
        self.assertEqual(captioner._clean_text_value("hello", 0), "")
        self.assertEqual(captioner._clean_text_value("a" * 157 + "\U0001f468\u200d\U0001f4bb", 160), "a" * 157 + "\U0001f468\u200d\U0001f4bb")

    def test_r3_pkg02_captioner_control_zwj_and_bidi_regressions(self) -> None:
        def _render_bbox(
            txt: str,
            *,
            font: str = "sans",
            bold: bool = False,
            spans: list[dict[str, object]] | None = None,
        ) -> tuple[int, int, int, int] | None:
            src_p = self.work_dir / "r3_cap_src.png"
            out_p = self.work_dir / "r3_cap_out.png"
            Image.new("RGBA", (300, 80), (0, 0, 0, 0)).save(src_p, "PNG")
            extra: dict[str, object] = {
                "fontFamily": font,
                "fontBold": bold,
                "strokeScale": 0.0,
                "bgOpacity": 0.0,
            }
            if spans is not None:
                extra["textSpans"] = spans
            captioner.render_captioned_image(src_p, out_p, "topstroke", txt, config=extra)
            with Image.open(out_p) as im:
                return im.convert("RGBA").getchannel("A").getbbox()

        # R3-023: Internal ZWJ in non-emoji text stripped so Pillow never renders tofu; emoji ZWJ preserved
        self.assertEqual(captioner._clean_grapheme_for_render("A\u200dB"), "AB")
        self.assertEqual(
            captioner._clean_grapheme_for_render("\U0001f468\u200d\U0001f4bb"),
            "\U0001f468\u200d\U0001f4bb",
        )
        bb_ab = _render_bbox("AB")
        bb_zwj = _render_bbox("A\u200dB")
        self.assertIsNotNone(bb_ab)
        self.assertEqual(bb_zwj, bb_ab)

        # R3-024: _clean_text_value maps \t to space and strips non-newline C0/C1 control chars
        self.assertEqual(captioner._clean_text_value("A\x07B", 50), "AB")
        self.assertEqual(captioner._clean_text_value("A\tB", 50), "A B")
        self.assertEqual(captioner._clean_text_value("A\x1bB\x7fC\x80D", 50), "ABCD")
        self.assertEqual(captioner._clean_text_value("L1\nL2", 50), "L1\nL2")
        for ctrl_txt in ("A\x07B", "A\x80B"):
            self.assertEqual(_render_bbox(ctrl_txt), bb_ab)

        # R3-025: BiDi controls stripped and _finalize_rich_line cleans zero-width/BiDi chars before font resolution
        self.assertEqual(captioner._clean_grapheme_for_render("A\u202eB"), "AB")
        self.assertEqual(captioner._clean_grapheme_for_render("\u200e"), "")
        self.assertEqual(captioner._clean_grapheme_for_render("\u2066"), "")
        bb_rich_base = _render_bbox("AB", font="kaiti", bold=True, spans=[{"start": 0, "end": 2, "bold": True}])
        bb_rich_zwnj = _render_bbox("A\u200cB", font="kaiti", bold=True, spans=[{"start": 0, "end": 3, "bold": True}])
        bb_rich_bidi = _render_bbox("A\u202eB", font="kaiti", bold=True, spans=[{"start": 0, "end": 3, "bold": True}])
        self.assertIsNotNone(bb_rich_base)
        self.assertEqual(bb_rich_zwnj, bb_rich_base)
        self.assertEqual(bb_rich_bidi, bb_rich_base)


if __name__ == "__main__":
    unittest.main()
