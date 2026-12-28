from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from app.video_transcoder import (
    burn_caption_onto_video,
    clip_mp4_to_gif,
    extract_poster_png,
    find_ffmpeg_executable,
    is_safe_ffmpeg_path,
    probe_video_info,
    transcode_mp4_to_gif,
)


def _synthesize_test_mp4(ffmpeg_exe: Path, dst: Path) -> None:
    cmd = [
        str(ffmpeg_exe),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x240:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=44100",
        "-t",
        "2",
        "-c:v",
        "mpeg4",
        "-q:v",
        "4",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-shortest",
        str(dst),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0 or not dst.is_file():
        raise RuntimeError(f"Failed to synthesize test MP4: {res.stderr}")


class TestVideoTranscoder(unittest.TestCase):
    def test_is_safe_ffmpeg_path_rejects_invalid(self) -> None:
        self.assertFalse(is_safe_ffmpeg_path(""))
        self.assertFalse(is_safe_ffmpeg_path(sys.executable))
        self.assertFalse(is_safe_ffmpeg_path(r"C:\nonexistent\ffmpeg.exe"))
        exe = find_ffmpeg_executable()
        if exe is not None:
            self.assertTrue(is_safe_ffmpeg_path(str(exe)))

    def test_real_ffmpeg_probe_poster_gif_clip_and_caption_burn(self) -> None:
        exe = find_ffmpeg_executable()
        if exe is None:
            self.skipTest("Local ffmpeg executable not available")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            src_mp4 = tdir / "sample.mp4"
            _synthesize_test_mp4(exe, src_mp4)

            info = probe_video_info(src_mp4, ffmpeg_path=exe)
            self.assertEqual(info["width"], 320)
            self.assertEqual(info["height"], 240)
            self.assertGreater(info["duration_sec"], 1.5)
            self.assertTrue(info["has_audio"])

            poster = extract_poster_png(src_mp4, tdir / "poster.png", ffmpeg_path=exe, timestamp_sec=0.5)
            with Image.open(poster) as im:
                self.assertEqual(im.size, (320, 240))

            full_gif = transcode_mp4_to_gif(src_mp4, tdir / "full.gif", ffmpeg_path=exe, fps=10, width=280)
            with Image.open(full_gif) as gim:
                self.assertEqual(gim.format, "GIF")
                self.assertGreater(getattr(gim, "n_frames", 1), 5)
                self.assertEqual(gim.size[0], 280)
                full_frames = getattr(gim, "n_frames", 1)

            # Shrink loop with very tight max_mb completes cleanly and produces smaller file
            shrunk_gif = transcode_mp4_to_gif(
                src_mp4,
                tdir / "shrunk.gif",
                ffmpeg_path=exe,
                fps=12,
                width=320,
                max_mb=0.05,
            )
            self.assertTrue(shrunk_gif.is_file())
            self.assertGreater(shrunk_gif.stat().st_size, 0)

            # Segment clip to GIF
            clipped = clip_mp4_to_gif(
                src_mp4,
                tdir / "clip.gif",
                start_sec=0.5,
                end_sec=1.3,
                ffmpeg_path=exe,
                fps=10,
                width=240,
            )
            with Image.open(clipped) as cim:
                self.assertEqual(cim.format, "GIF")
                clip_frames = getattr(cim, "n_frames", 1)
                self.assertGreater(clip_frames, 1)
                self.assertLess(clip_frames, full_frames)

            # Invalid clip ranges raise ValueError
            with self.assertRaises(ValueError):
                clip_mp4_to_gif(src_mp4, tdir / "bad1.gif", start_sec=-1, end_sec=1, ffmpeg_path=exe)
            with self.assertRaises(ValueError):
                clip_mp4_to_gif(src_mp4, tdir / "bad2.gif", start_sec=1.5, end_sec=1.0, ffmpeg_path=exe)
            with self.assertRaises(ValueError):
                clip_mp4_to_gif(src_mp4, tdir / "bad3.gif", start_sec=0.0, end_sec=35.0, ffmpeg_path=exe)

            # Overlay caption burn (same dimensions, audio preserved)
            ov_path = tdir / "overlay.png"
            ov = Image.new("RGBA", (320, 240), (0, 0, 0, 0))
            draw = ImageDraw.Draw(ov)
            draw.rectangle([20, 190, 300, 230], fill=(220, 40, 40, 230))
            ov.save(ov_path, "PNG")

            out_overlay = burn_caption_onto_video(src_mp4, ov_path, tdir / "cap_ov.mp4", ffmpeg_path=exe)
            ov_info = probe_video_info(out_overlay["mp4"], ffmpeg_path=exe)
            self.assertEqual((ov_info["width"], ov_info["height"]), (320, 240))
            self.assertTrue(ov_info["has_audio"])

            ov_frame = extract_poster_png(out_overlay["mp4"], tdir / "ov_frame.png", ffmpeg_path=exe, timestamp_sec=0.5)
            with Image.open(ov_frame) as ofim:
                r, g, b = ofim.convert("RGB").getpixel((160, 210))
                self.assertGreater(r, 170)
                self.assertLess(g, 90)
                self.assertLess(b, 90)

            # Frame pad caption burn (height expands 240 -> 304, audio preserved, GIF exported)
            pad_ov_path = tdir / "overlay_pad.png"
            pad_ov = Image.new("RGBA", (320, 304), (0, 0, 0, 0))
            pdraw = ImageDraw.Draw(pad_ov)
            pdraw.rectangle([10, 250, 310, 294], fill=(20, 20, 20, 255))
            pad_ov.save(pad_ov_path, "PNG")

            out_pad = burn_caption_onto_video(
                src_mp4,
                pad_ov_path,
                tdir / "cap_pad.mp4",
                ffmpeg_path=exe,
                pad_bottom=64,
                pad_color="#FFFFFF",
                dst_gif=tdir / "cap_pad.gif",
                gif_fps=10,
                gif_width=240,
            )
            pad_info = probe_video_info(out_pad["mp4"], ffmpeg_path=exe)
            self.assertEqual((pad_info["width"], pad_info["height"]), (320, 304))
            self.assertTrue(pad_info["has_audio"])
            self.assertTrue(out_pad["gif"].is_file())
            with Image.open(out_pad["gif"]) as pgim:
                self.assertEqual(pgim.format, "GIF")
                self.assertGreater(getattr(pgim, "n_frames", 1), 5)


if __name__ == "__main__":
    unittest.main()
