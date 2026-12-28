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
        self.assertFalse(is_safe_ffmpeg_path("relative/ffmpeg.exe"))
        self.assertFalse(is_safe_ffmpeg_path(r"\\evil-server\share\ffmpeg.exe"))
        self.assertFalse(is_safe_ffmpeg_path("C:\\ffmpeg.exe\x00"))
        exe = find_ffmpeg_executable()
        if exe is not None:
            self.assertTrue(is_safe_ffmpeg_path(str(exe)))

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # Symlink named ffmpeg.exe pointing to a non-ffmpeg file must be rejected
            target = tdir / "other.exe"
            target.write_bytes(b"MZ")
            sym = tdir / "ffmpeg.exe"
            try:
                sym.symlink_to(target)
                self.assertFalse(is_safe_ffmpeg_path(str(sym)))
            except OSError:
                pass
            # Custom data_dir lookup finds <data_dir>/tools/ffmpeg/ffmpeg.exe
            custom_data = tdir / "custom_data"
            ff_dir = custom_data / "tools" / "ffmpeg"
            ff_dir.mkdir(parents=True)
            fake_ff = ff_dir / "ffmpeg.exe"
            fake_ff.write_bytes(b"MZ")
            import os

            if os.name != "nt":
                fake_ff.chmod(0o755)
            found = find_ffmpeg_executable(data_dir=custom_data)
            self.assertEqual(found, fake_ff.resolve())

    def test_cancel_event_and_unique_atomic_tmp(self) -> None:
        import threading
        from app.video_transcoder import _atomic_tmp_path

        dst = Path(tempfile.gettempdir()) / "naiwa_atomic_check.gif"
        self.assertNotEqual(_atomic_tmp_path(dst), _atomic_tmp_path(dst))

        exe = find_ffmpeg_executable()
        if exe is None:
            self.skipTest("Local ffmpeg executable not available")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            src_mp4 = tdir / "sample.mp4"
            _synthesize_test_mp4(exe, src_mp4)
            cancel_ev = threading.Event()
            cancel_ev.set()
            with self.assertRaises(InterruptedError):
                transcode_mp4_to_gif(src_mp4, tdir / "cancelled.gif", ffmpeg_path=exe, cancel_event=cancel_ev)
            self.assertFalse((tdir / "cancelled.gif").exists())

            # Mid-run cancel kills live ffmpeg subprocess cleanly
            long_ev = threading.Event()
            registered: list[object] = []

            def _reg(proc: object | None) -> None:
                if proc is not None:
                    registered.append(proc)
                    long_ev.set()

            with self.assertRaises(InterruptedError):
                transcode_mp4_to_gif(
                    src_mp4,
                    tdir / "mid_cancel.gif",
                    ffmpeg_path=exe,
                    fps=24,
                    width=640,
                    cancel_event=long_ev,
                    proc_register=_reg,
                )
            self.assertTrue(registered)
            self.assertFalse((tdir / "mid_cancel.gif").exists())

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

            # D6: start_sec >= duration raises clear ValueError; returncode=0 empty output raises friendly message
            with self.assertRaisesRegex(ValueError, "超出视频总时长"):
                clip_mp4_to_gif(src_mp4, tdir / "oob.gif", start_sec=5.0, end_sec=8.0, ffmpeg_path=exe)

            import subprocess as _sp
            from unittest.mock import patch as _patch
            from app.video_transcoder import _run_two_pass_gif

            with _patch(
                "app.video_transcoder._run_ffmpeg",
                return_value=_sp.CompletedProcess(["ffmpeg"], 0, stdout="", stderr=""),
            ):
                with self.assertRaisesRegex(RuntimeError, "未读取到有效画面帧"):
                    _run_two_pass_gif(exe, src_mp4, tdir / "empty.gif", fps=10, width=240, start_sec=0.0, end_sec=1.0)

            # D18: Odd overlay height (e.g., 320x283) uses transparent pad instead of stretching overlay
            odd_ov_path = tdir / "overlay_odd.png"
            odd_ov = Image.new("RGBA", (320, 283), (0, 0, 0, 0))
            ImageDraw.Draw(odd_ov).rectangle([10, 250, 310, 280], fill=(20, 20, 20, 255))
            odd_ov.save(odd_ov_path, "PNG")
            captured_cmds: list[list[str]] = []
            real_run_ff = __import__("app.video_transcoder", fromlist=["_run_ffmpeg"])._run_ffmpeg

            def _spy_run_ff(cmd: list[str], **kw: object) -> object:
                captured_cmds.append(list(cmd))
                return real_run_ff(cmd, **kw)

            with _patch("app.video_transcoder._run_ffmpeg", side_effect=_spy_run_ff):
                out_odd = burn_caption_onto_video(
                    src_mp4,
                    odd_ov_path,
                    tdir / "cap_odd.mp4",
                    ffmpeg_path=exe,
                    pad_bottom=43,
                    pad_color="#FFFFFF",
                )
            odd_info = probe_video_info(out_odd["mp4"], ffmpeg_path=exe)
            self.assertEqual((odd_info["width"], odd_info["height"]), (320, 284))
            burn_cmd = next(c for c in captured_cmds if "-filter_complex" in c)
            fc = burn_cmd[burn_cmd.index("-filter_complex") + 1]
            self.assertIn("[1:v]format=rgba,pad=320:284:0:0:color=0x00000000[ov]", fc)
            self.assertNotIn("[1:v]scale=", fc)


if __name__ == "__main__":
    unittest.main()
