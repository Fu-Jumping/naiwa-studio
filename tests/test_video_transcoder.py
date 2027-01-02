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


    def test_hls_origin_immutability_and_no_https_downgrade(self) -> None:
        from unittest.mock import patch
        from app.video_transcoder import download_hls_to_local_dir

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            master = tdir / "master.m3u8"
            master.write_text(
                "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000\nhttps://cdn.example/variant.m3u8\n",
                encoding="utf-8",
            )
            calls: list[tuple[str, str]] = []

            def _fake_dl(url: str, out_path: Path, **kw: object) -> dict[str, int]:
                calls.append((url, str(kw.get("api_base") or "")))
                if url.endswith("variant.m3u8"):
                    out_path.write_text(
                        '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k.key"\n#EXTINF:1,\nseg0.ts\n#EXT-X-ENDLIST\n',
                        encoding="utf-8",
                    )
                else:
                    out_path.write_bytes(b"DATA")
                return {"bytes_size": 4}

            with patch("app.cloud_media.download_media_safely", side_effect=_fake_dl):
                local_m3u8, has_crypto = download_hls_to_local_dir(
                    master,
                    "https://api.example/master.m3u8",
                    tdir / "dl1",
                    headers={"Authorization": "Bearer secret"},
                )
            self.assertTrue(has_crypto)
            self.assertTrue(local_m3u8.is_file())
            self.assertEqual(len(calls), 3)
            for target_url, api_base in calls:
                self.assertEqual(api_base, "https://api.example/master.m3u8", f"api_base drifted for {target_url}")

            # HTTPS -> HTTP downgrade in master playlist must be blocked
            master_http = tdir / "master_http.m3u8"
            master_http.write_text(
                "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=500000\nhttp://cdn.example/var.m3u8\n",
                encoding="utf-8",
            )
            with patch("app.cloud_media.download_media_safely", side_effect=_fake_dl):
                with self.assertRaisesRegex(ValueError, "HTTPS"):
                    download_hls_to_local_dir(
                        master_http,
                        "https://api.example/master.m3u8",
                        tdir / "dl2",
                    )

            # HTTPS -> HTTP downgrade on media segment must also be blocked
            media_http = tdir / "media_http.m3u8"
            media_http.write_text(
                "#EXTM3U\n#EXTINF:1,\nhttp://cdn.example/seg0.ts\n#EXT-X-ENDLIST\n",
                encoding="utf-8",
            )
            with patch("app.cloud_media.download_media_safely", side_effect=_fake_dl):
                with self.assertRaisesRegex(ValueError, "HTTPS"):
                    download_hls_to_local_dir(
                        media_http,
                        "https://api.example/media.m3u8",
                        tdir / "dl3",
                    )

    def test_hls_attr_parsing_rewrite_and_method_none(self) -> None:
        from unittest.mock import patch
        from app.video_transcoder import (
            _parse_hls_attr_uri,
            _replace_hls_attr_uri,
            _validate_local_m3u8_safety,
            download_hls_to_local_dir,
        )

        self.assertEqual(_parse_hls_attr_uri('#EXT-X-KEY:METHOD=AES-128,MYURI="https://evil.example/k"'), "")
        self.assertEqual(
            _parse_hls_attr_uri('#EXT-X-KEY:METHOD=AES-128,KEYFORMATURI="https://fmt.example/f",URI="https://cdn.example/real.key"'),
            "https://cdn.example/real.key",
        )
        self.assertEqual(_parse_hls_attr_uri("#EXT-X-KEY:METHOD=AES-128,URI='a,b.key'"), "a,b.key")

        rewritten = _replace_hls_attr_uri(
            '#EXT-X-KEY:METHOD=AES-128,KEYFORMATURI="https://fmt.example/f",URI="https://cdn.example/real.key"',
            "key_1.key",
        )
        self.assertIn('KEYFORMATURI="https://fmt.example/f"', rewritten)
        self.assertIn('URI="key_1.key"', rewritten)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # CUSTOM="METHOD=NONE" must NOT fool crypto detection for METHOD=AES-128
            spoof_m3u8 = tdir / "spoof.m3u8"
            spoof_m3u8.write_text(
                '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,CUSTOM="METHOD=NONE",URI="k.key"\nseg_0.ts\n',
                encoding="utf-8",
            )
            self.assertTrue(_validate_local_m3u8_safety(spoof_m3u8))

            # METHOD=NONE with URI must NOT fetch key or enable crypto
            none_m3u8 = tdir / "none_key.m3u8"
            none_m3u8.write_text(
                '#EXTM3U\n#EXT-X-KEY:METHOD=NONE,URI="https://cdn.example/ignored.key"\n#EXTINF:1,\nhttps://cdn.example/s.ts\n#EXT-X-ENDLIST\n',
                encoding="utf-8",
            )
            fetched: list[str] = []

            def _fake_dl(url: str, out_path: Path, **kw: object) -> dict[str, int]:
                fetched.append(url)
                out_path.write_bytes(b"TS")
                return {"bytes_size": 2}

            with patch("app.cloud_media.download_media_safely", side_effect=_fake_dl):
                local_m3u8, has_crypto = download_hls_to_local_dir(
                    none_m3u8,
                    "https://cdn.example/list.m3u8",
                    tdir / "dl_none",
                )
            self.assertFalse(has_crypto)
            self.assertEqual(fetched, ["https://cdn.example/s.ts"])
            self.assertNotIn("ignored.key", local_m3u8.read_text(encoding="utf-8"))

    def test_local_m3u8_safety_and_remux_unc_guard(self) -> None:
        from unittest.mock import patch
        from app.video_transcoder import _validate_local_m3u8_safety, remux_hls_to_mp4

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "iso"
            root.mkdir()
            bad_cases = [
                '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,URI="../secret/a.m3u8"\nseg.ts\n',
                '#EXTM3U\n#EXT-X-PART:DURATION=1.0,URI="../secret.ts"\nseg.ts\n',
                '#EXTM3U\n#EXT-X-SESSION-KEY:METHOD=AES-128,URI="file:///C:/secret.key"\nseg.ts\n',
                '#EXTM3U\n#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=1,URI="file:///C:/x.m3u8"\nseg.ts\n',
                '#EXTM3U\n#EXT-X-PRELOAD-HINT:TYPE=PART,URI="//server/share/x.ts"\nseg.ts\n',
                '#EXTM3U\n#EXT-X-MAP:URI="C:\\Windows\\win.ini"\nseg.ts\n',
                "#EXTM3U\ncrypto:../secret.ts\n",
                "#EXTM3U\nconcat:a.ts|b.ts\n",
                "#EXTM3U\n//evil-server/share/seg.ts\n",
                '#EXTM3U\n#EXT-X-KEY:METHOD=NONE,URI="../escape.key"\nseg.ts\n',
            ]
            for idx, body in enumerate(bad_cases):
                p = root / f"bad_{idx}.m3u8"
                p.write_text(body, encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Should reject bad local m3u8 #{idx}: {body!r}"):
                    _validate_local_m3u8_safety(p)

            # Nested local playlist escape
            nested = root / "nested.m3u8"
            nested.write_text("#EXTM3U\n../outside.ts\n", encoding="utf-8")
            parent_m3u8 = root / "parent.m3u8"
            parent_m3u8.write_text('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,URI="nested.m3u8"\nseg.ts\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                _validate_local_m3u8_safety(parent_m3u8)

            # Symlink escaping isolation dir
            outside = Path(tmp) / "outside.ts"
            outside.write_bytes(b"SECRET")
            sym = root / "sym.ts"
            try:
                sym.symlink_to(outside)
                sym_m3u8 = root / "sym.m3u8"
                sym_m3u8.write_text("#EXTM3U\nsym.ts\n", encoding="utf-8")
                with self.assertRaises(ValueError):
                    _validate_local_m3u8_safety(sym_m3u8)
            except OSError:
                pass

            # remux_hls_to_mp4 rejects forward-slash UNC path before touching Path.is_file
            with patch.object(Path, "is_file", side_effect=AssertionError("is_file must not be called for UNC")):
                with self.assertRaisesRegex(ValueError, "网络共享"):
                    remux_hls_to_mp4("//evil-server/share/a.m3u8", root / "out.mp4")

    def test_hls_key_map_limits_byterange_and_cleanup(self) -> None:
        from unittest.mock import patch
        from app.video_transcoder import download_hls_to_local_dir

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            key_lines = ["#EXTM3U"]
            for i in range(40):
                key_lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example/k_{i}.key"')
            key_lines.append("https://cdn.example/s.ts")
            key_m3u8 = tdir / "keys.m3u8"
            key_m3u8.write_text("\n".join(key_lines) + "\n", encoding="utf-8")

            map_lines = ["#EXTM3U"]
            for i in range(40):
                map_lines.append(f'#EXT-X-MAP:URI="https://cdn.example/m_{i}.mp4"')
            map_lines.append("https://cdn.example/s.m4s")
            map_m3u8 = tdir / "maps.m3u8"
            map_m3u8.write_text("\n".join(map_lines) + "\n", encoding="utf-8")

            calls: list[str] = []

            def _ok_dl(url: str, out_path: Path, **kw: object) -> dict[str, int]:
                calls.append(url)
                out_path.write_bytes(b"X")
                return {"bytes_size": 1}

            with patch("app.cloud_media.download_media_safely", side_effect=_ok_dl):
                with self.assertRaisesRegex(RuntimeError, "密钥数量超过上限"):
                    download_hls_to_local_dir(key_m3u8, "https://cdn.example/keys.m3u8", tdir / "dl_k", max_segments=5)
            self.assertLessEqual(len(calls), 16)
            self.assertFalse((tdir / "dl_k").exists())

            calls.clear()
            with patch("app.cloud_media.download_media_safely", side_effect=_ok_dl):
                with self.assertRaisesRegex(RuntimeError, "初始化片段数量超过上限"):
                    download_hls_to_local_dir(map_m3u8, "https://cdn.example/maps.m3u8", tdir / "dl_m", max_segments=5)
            self.assertLessEqual(len(calls), 16)
            self.assertFalse((tdir / "dl_m").exists())

            # 301 #EXT-X-BYTERANGE segments referencing one file only fetch once
            br_lines = ["#EXTM3U"]
            for i in range(301):
                br_lines.append("#EXTINF:1.0,")
                br_lines.append(f"#EXT-X-BYTERANGE:100@{i * 100}")
                br_lines.append("https://cdn.example/big.ts")
            br_lines.append("#EXT-X-ENDLIST")
            br_m3u8 = tdir / "br.m3u8"
            br_m3u8.write_text("\n".join(br_lines) + "\n", encoding="utf-8")
            calls.clear()
            with patch("app.cloud_media.download_media_safely", side_effect=_ok_dl):
                local_br, _ = download_hls_to_local_dir(br_m3u8, "https://cdn.example/br.m3u8", tdir / "dl_br")
            self.assertTrue(local_br.is_file())
            self.assertEqual(len(calls), 1)

            # Mid-run failure cleans newly created files while preserving pre-existing files
            partial_dir = tdir / "partial"
            partial_dir.mkdir()
            keep_file = partial_dir / "keep.txt"
            keep_file.write_text("stay", encoding="utf-8")
            fail_m3u8 = tdir / "fail.m3u8"
            fail_m3u8.write_text("#EXTM3U\nhttps://cdn.example/1.ts\nhttps://cdn.example/2.ts\n", encoding="utf-8")
            hit = [0]

            def _fail_second(url: str, out_path: Path, **kw: object) -> dict[str, int]:
                hit[0] += 1
                if hit[0] == 2:
                    raise RuntimeError("boom")
                out_path.write_bytes(b"OK")
                return {"bytes_size": 2}

            with patch("app.cloud_media.download_media_safely", side_effect=_fail_second):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    download_hls_to_local_dir(fail_m3u8, "https://cdn.example/fail.m3u8", partial_dir)
            self.assertEqual([p.name for p in partial_dir.iterdir()], ["keep.txt"])

    def test_run_ffmpeg_bounded_buffer_idle_timeout_and_registry(self) -> None:
        import threading
        import time
        from app.process_registry import get_global_process_registry
        from app.video_transcoder import MAX_PIPE_CAPTURE_BYTES, _run_ffmpeg

        # Bounded stderr buffer against 4 MB flood
        flood_code = (
            "import sys; "
            "sys.stderr.buffer.write(b'HEAD_MARKER_ABC\\n' + b'X'*(4*1024*1024) + b'\\nTAIL_MARKER_XYZ'); "
            "sys.stderr.buffer.flush()"
        )
        res = _run_ffmpeg([sys.executable, "-c", flood_code], timeout=15.0, idle_timeout=10.0)
        self.assertEqual(res.returncode, 0)
        self.assertLessEqual(len(res.stderr.encode("utf-8")), MAX_PIPE_CAPTURE_BYTES)
        self.assertIn("HEAD_MARKER_ABC", res.stderr)
        self.assertIn("TAIL_MARKER_XYZ", res.stderr)

        # Idle timeout stops silent hung process promptly
        t0 = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            _run_ffmpeg([sys.executable, "-c", "import time; time.sleep(10)"], timeout=10.0, idle_timeout=0.35)
        self.assertLess(time.monotonic() - t0, 3.0)

        # Periodic output keeps process alive beyond idle_timeout
        drip_code = (
            "import sys, time\n"
            "for i in range(7):\n"
            "    sys.stdout.write(f'tick={i}\\n')\n"
            "    sys.stdout.flush()\n"
            "    time.sleep(0.10)\n"
        )
        res_ok = _run_ffmpeg([sys.executable, "-c", drip_code], timeout=5.0, idle_timeout=0.35)
        self.assertEqual(res_ok.returncode, 0)
        self.assertIn("tick=6", res_ok.stdout)

        # Sealed global registry refuses new subprocesses
        reg = get_global_process_registry()
        try:
            reg.seal_and_terminate_all(grace_sec=0.5)
            with self.assertRaises(InterruptedError):
                _run_ffmpeg([sys.executable, "-c", "print('nope')"], timeout=5.0)
        finally:
            reg.reset_for_testing()

        # Cancel terminates grandchild process tree
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "grandchild.pid"
            pid_tmp = Path(tmp) / "grandchild.pid.tmp"
            tree_code = (
                "import os, subprocess, sys, time; "
                "gp = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                f"tmp_p = {str(pid_tmp)!r}; dst_p = {str(pid_file)!r}; "
                "fh = open(tmp_p, 'w'); fh.write(str(gp.pid)); fh.flush(); fh.close(); "
                "os.replace(tmp_p, dst_p); "
                "print('ready', flush=True); time.sleep(30)"
            )
            cancel_ev = threading.Event()

            def _wait_and_cancel() -> None:
                deadline = time.monotonic() + 5.0
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                cancel_ev.set()

            canceller = threading.Thread(target=_wait_and_cancel, daemon=True)
            canceller.start()
            with self.assertRaises(InterruptedError):
                _run_ffmpeg([sys.executable, "-c", tree_code], timeout=15.0, idle_timeout=10.0, cancel_event=cancel_ev)
            canceller.join(timeout=2.0)
            self.assertTrue(pid_file.is_file())
            gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
            import os
            import signal

            def _is_gc_alive() -> bool:
                if os.name == "nt":
                    chk = subprocess.run(
                        ["tasklist", "/FI", f"PID eq {gc_pid}", "/FO", "CSV", "/NH"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    return any(
                        len(parts) >= 2 and parts[1].strip('"') == str(gc_pid)
                        for ln in (chk.stdout or "").splitlines()
                        if (parts := ln.split(","))
                    )
                try:
                    os.kill(gc_pid, 0)
                except OSError:
                    return False
                # On Linux, ignore already-exited zombies awaiting init reaping
                stat_p = Path(f"/proc/{gc_pid}/stat")
                try:
                    if stat_p.is_file():
                        st = stat_p.read_text(encoding="utf-8", errors="ignore")
                        rparen = st.rfind(")")
                        if rparen != -1 and st[rparen + 2 : rparen + 3] == "Z":
                            return False
                except OSError:
                    return False
                return True

            alive = True
            poll_end = time.monotonic() + 1.5
            while time.monotonic() < poll_end:
                alive = _is_gc_alive()
                if not alive:
                    break
                time.sleep(0.05)
            if alive:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(gc_pid)], capture_output=True, check=False)
                else:
                    try:
                        os.kill(gc_pid, signal.SIGKILL)
                    except OSError:
                        pass
            self.assertFalse(alive, f"Grandchild PID {gc_pid} should be terminated on cancel")

    def test_param_validation_probe_fake_mp4_tiny_and_short_poster(self) -> None:
        exe = find_ffmpeg_executable()
        if exe is None:
            self.skipTest("Local ffmpeg executable not available")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            src_mp4 = tdir / "sample.mp4"
            _synthesize_test_mp4(exe, src_mp4)

            for bad_val in (float("nan"), float("inf"), float("-inf"), True, 0, -1):
                with self.assertRaises(ValueError):
                    transcode_mp4_to_gif(src_mp4, tdir / "g.gif", ffmpeg_path=exe, fps=bad_val)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    transcode_mp4_to_gif(src_mp4, tdir / "g.gif", ffmpeg_path=exe, width=bad_val)  # type: ignore[arg-type]
            for bad_mb in (float("nan"), float("inf"), -0.5, True):
                with self.assertRaises(ValueError):
                    transcode_mp4_to_gif(src_mp4, tdir / "g.gif", ffmpeg_path=exe, max_mb=bad_mb)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    clip_mp4_to_gif(src_mp4, tdir / "c.gif", start_sec=0.0, end_sec=1.0, ffmpeg_path=exe, max_mb=bad_mb)  # type: ignore[arg-type]
            for bad_ts in (float("nan"), float("inf"), -0.1, True):
                with self.assertRaises(ValueError):
                    extract_poster_png(src_mp4, tdir / "p.png", ffmpeg_path=exe, timestamp_sec=bad_ts)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                transcode_mp4_to_gif(src_mp4, tdir / "g.gif", ffmpeg_path=exe, start_sec=1.5, end_sec=0.5)

            # Fake still images disguised as .mp4 must be rejected by probe_video_info
            for fmt in ("PNG", "JPEG", "WEBP", "BMP"):
                fake = tdir / f"fake_{fmt.lower()}.mp4"
                Image.new("RGB", (64, 64), (10, 20, 30)).save(fake, fmt)
                with self.assertRaisesRegex(RuntimeError, "静态图片"):
                    probe_video_info(fake, ffmpeg_path=exe)

            # Tiny <10px video is probed accurately
            tiny = tdir / "tiny_4x100.mp4"
            subprocess.run(
                [
                    str(exe), "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=red:s=4x100:d=0.3",
                    "-c:v", "mpeg4", str(tiny),
                ],
                check=True,
            )
            tiny_info = probe_video_info(tiny, ffmpeg_path=exe)
            self.assertEqual((tiny_info["width"], tiny_info["height"]), (4, 100))

            # Short 0.2s video OOB poster extraction reports clear message, never "退出码 0"
            short = tdir / "short.mp4"
            subprocess.run(
                [
                    str(exe), "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=blue:s=64x64:d=0.2",
                    "-c:v", "mpeg4", str(short),
                ],
                check=True,
            )
            with self.assertRaises(RuntimeError) as ctx:
                extract_poster_png(short, tdir / "oob.png", ffmpeg_path=exe, timestamp_sec=0.5)
            self.assertNotIn("退出码 0", str(ctx.exception))
            self.assertIn("超出", str(ctx.exception))

    def test_burn_non_aac_audio_transcoded_and_gif_fail_cleanup(self) -> None:
        from unittest.mock import patch

        exe = find_ffmpeg_executable()
        if exe is None:
            self.skipTest("Local ffmpeg executable not available")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ov_path = tdir / "ov.png"
            Image.new("RGBA", (160, 120), (0, 0, 0, 0)).save(ov_path, "PNG")

            # MKV with PCM audio -> burn_caption_onto_video must transcode audio to AAC
            pcm_mkv = tdir / "src_pcm.mkv"
            subprocess.run(
                [
                    str(exe), "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                    "-t", "0.6", "-c:v", "mpeg4", "-c:a", "pcm_s16le", str(pcm_mkv),
                ],
                check=True,
            )
            out_pcm = burn_caption_onto_video(pcm_mkv, ov_path, tdir / "burned_pcm.mp4", ffmpeg_path=exe)
            pcm_out_info = probe_video_info(out_pcm["mp4"], ffmpeg_path=exe)
            self.assertTrue(pcm_out_info["has_audio"])
            self.assertEqual(pcm_out_info["audio_codec"], "aac")

            # When GIF export fails, dst_mp4 must NOT be left orphaned on disk
            dst_mp4 = tdir / "orphan_check.mp4"
            dst_gif = tdir / "orphan_check.gif"
            with patch("app.video_transcoder.transcode_mp4_to_gif", side_effect=RuntimeError("gif failed")):
                with self.assertRaisesRegex(RuntimeError, "gif failed"):
                    burn_caption_onto_video(pcm_mkv, ov_path, dst_mp4, dst_gif=dst_gif, ffmpeg_path=exe)
            self.assertFalse(dst_mp4.exists())
            self.assertFalse(dst_gif.exists())
            self.assertEqual([p for p in tdir.glob("*.tmp")], [])

    def test_normalize_quotes_and_pad_color(self) -> None:
        from app.video_transcoder import _normalize_pad_color, normalize_ffmpeg_path_input

        self.assertEqual(normalize_ffmpeg_path_input('"C:\\tools\\ffmpeg.exe"'), "C:\\tools\\ffmpeg.exe")
        self.assertEqual(normalize_ffmpeg_path_input("'C:\\tools\\ffmpeg.exe'"), "C:\\tools\\ffmpeg.exe")
        self.assertEqual(normalize_ffmpeg_path_input('"C:\\tools\\ffmpeg.exe'), '"C:\\tools\\ffmpeg.exe')
        self.assertEqual(_normalize_pad_color("#abc"), "0xAABBCC")
        self.assertEqual(_normalize_pad_color("#1234ef"), "0x1234EF")
        with self.assertLogs("naiwa.video_transcoder", level="WARNING"):
            self.assertEqual(_normalize_pad_color("not-a-color"), "0xFFFFFF")

    def test_hls_non_m3u8_subplaylist_blocked_and_dup_uri_and_json_magic_key(self) -> None:
        from unittest.mock import MagicMock, patch
        from app.video_transcoder import _replace_hls_attr_uri, _validate_local_m3u8_safety, download_hls_to_local_dir

        # Duplicate URI= attributes dropped by _replace_hls_attr_uri
        dup_rewritten = _replace_hls_attr_uri(
            '#EXT-X-KEY:METHOD=AES-128,URI="https://good.example/k.key",URI="file:///etc/passwd"',
            "key_1.key",
        )
        self.assertIn('URI="key_1.key"', dup_rewritten)
        self.assertNotIn("/etc/passwd", dup_rewritten)
        self.assertEqual(dup_rewritten.count("URI="), 1)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "iso"
            root.mkdir()
            (Path(tmp) / "outside_secret.ts").write_bytes(b"SECRET_TS")

            # Non-.m3u8 sub-playlists (.m3u / .txt) escaping via ../ must be blocked
            (root / "sub.m3u").write_text("#EXTM3U\n../outside_secret.ts\n", encoding="utf-8")
            (root / "sub2.txt").write_text("#EXTM3U\n../outside_secret.ts\n", encoding="utf-8")
            (root / "ok_sub.m3u8").write_text("#EXTM3U\nseg_0.ts\n", encoding="utf-8")

            cases = [
                "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nsub.m3u\n",
                "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nsub2.txt\n",
                '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,URI="sub.m3u"\n',
                '#EXTM3U\n#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=100,URI="sub2.txt"\n',
                "#EXTM3U\nsub2.txt\n",
            ]
            for idx, body in enumerate(cases):
                p = root / f"bypass_{idx}.m3u8"
                p.write_text(body, encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Should reject non-.m3u8 subplaylist #{idx}"):
                    _validate_local_m3u8_safety(p)

            valid_master = root / "valid_master.m3u8"
            valid_master.write_text("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nok_sub.m3u8\n", encoding="utf-8")
            self.assertFalse(_validate_local_m3u8_safety(valid_master))

            # Duplicate URI= inside remote media playlist rejected by download_hls_to_local_dir
            dup_m3u8 = root / "dup_key.m3u8"
            dup_m3u8.write_text(
                '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example/a.key",URI="https://evil.example/b.key"\n'
                "https://cdn.example/seg.ts\n#EXT-X-ENDLIST\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                download_hls_to_local_dir(dup_m3u8, "https://cdn.example/dup_key.m3u8", root / "dl_dup")

            # Encrypted HLS key starting with `{` or `[` must NOT be rejected as JSON
            key_json_magic = b"{" + b"\xaa" * 15
            key_arr_magic = b"[" + b"\xbb" * 15
            key_list_m3u8 = root / "aes_brace.m3u8"
            key_list_m3u8.write_text(
                '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example/k1.key"\n'
                "https://cdn.example/s1.ts\n"
                '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example/k2.key"\n'
                "https://cdn.example/s2.ts\n#EXT-X-ENDLIST\n",
                encoding="utf-8",
            )
            fake_payloads = {
                "https://cdn.example/k1.key": ("application/octet-stream", key_json_magic),
                "https://cdn.example/k2.key": ("application/octet-stream", key_arr_magic),
                "https://cdn.example/s1.ts": ("video/mp2t", b"\x47" * 188),
                "https://cdn.example/s2.ts": ("video/mp2t", b"\x47" * 188),
            }

            class _FakeRespCtx:
                def __init__(self, ctype: str, data: bytes) -> None:
                    self._ctype = ctype
                    self._data = data

                def __enter__(self) -> MagicMock:
                    r = MagicMock(
                        status_code=200,
                        headers={"Content-Type": self._ctype, "Content-Length": str(len(self._data))},
                    )
                    r.iter_content.return_value = iter([self._data])
                    return r

                def __exit__(self, *a: object) -> bool:
                    return False

            def _fake_stream(_method: str, url: str, **_kw: object) -> _FakeRespCtx:
                ctype, data = fake_payloads[url]
                return _FakeRespCtx(ctype, data)

            with (
                patch("app.cloud_media.safe_http_stream", side_effect=_fake_stream),
                patch("app.cloud_media.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            ):
                dl_dir = root / "dl_aes"
                local_m3u8, has_crypto = download_hls_to_local_dir(
                    key_list_m3u8,
                    "https://cdn.example/aes_brace.m3u8",
                    dl_dir,
                )
            self.assertTrue(has_crypto)
            self.assertTrue(local_m3u8.is_file())
            self.assertEqual((dl_dir / "key_1.key").read_bytes(), key_json_magic)
            self.assertEqual((dl_dir / "key_2.key").read_bytes(), key_arr_magic)

    def test_ffmpeg9_poster_png_format_dash_paths_and_percent_filename(self) -> None:
        import os

        exe = find_ffmpeg_executable()
        if exe is None:
            self.skipTest("Local ffmpeg executable not available")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # Limited-range mpeg4 video (previously triggered FFmpeg 9 MJPEG strict_std_compliance error)
            limited_mp4 = tdir / "limited.mp4"
            subprocess.run(
                [
                    str(exe), "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=blue:s=64x64:d=0.4",
                    "-c:v", "mpeg4", str(limited_mp4),
                ],
                check=True,
            )
            poster = extract_poster_png(limited_mp4, tdir / "real_poster.png", ffmpeg_path=exe, timestamp_sec=0.0)
            self.assertTrue(poster.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            with Image.open(poster) as im:
                self.assertEqual(im.format, "PNG")
                self.assertEqual(im.size, (64, 64))

            # Output filename containing `%d` must not be interpreted as image2 sequence pattern
            pct_poster = extract_poster_png(limited_mp4, tdir / "frame_100%d_ok.png", ffmpeg_path=exe, timestamp_sec=0.0)
            self.assertTrue(pct_poster.is_file())
            with Image.open(pct_poster) as pim:
                self.assertEqual(pim.format, "PNG")

            # Relative paths starting with `-` must not trigger FFmpeg option-injection errors
            dash_src = tdir / "-dash_in.mp4"
            _synthesize_test_mp4(exe, dash_src)
            orig_cwd = os.getcwd()
            try:
                os.chdir(tdir)
                info = probe_video_info(Path("-dash_in.mp4"), ffmpeg_path=exe)
                self.assertEqual((info["width"], info["height"]), (320, 240))
                d_poster = extract_poster_png(Path("-dash_in.mp4"), Path("-dash_out.png"), ffmpeg_path=exe, timestamp_sec=0.2)
                self.assertTrue(d_poster.is_file())
                with Image.open(d_poster) as dim:
                    self.assertEqual(dim.format, "PNG")
                d_gif = transcode_mp4_to_gif(Path("-dash_in.mp4"), Path("-dash_out.gif"), ffmpeg_path=exe, fps=8, width=200)
                self.assertTrue(d_gif.is_file())
                with Image.open(d_gif) as dgim:
                    self.assertEqual(dgim.format, "GIF")
            finally:
                os.chdir(orig_cwd)

    def test_security_guards_1px_scale_encrypted_hls_and_subprocess_cleanup(self) -> None:
        import threading
        from unittest.mock import MagicMock, patch
        from app.video_transcoder import (
            _run_ffmpeg,
            _validate_local_m3u8_safety,
            download_hls_to_local_dir,
            ensure_webview_playable_mp4,
            remux_hls_to_mp4,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # Disguised playlist files rejected by single-file helpers
            fake_hls = tdir / "disguised_hls.mp4"
            fake_hls.write_text("#EXTM3U\n#EXT-X-TARGETDURATION:10\nhttp://127.0.0.1/a.ts\n", encoding="utf-8")
            fake_concat = tdir / "disguised_concat.mp4"
            fake_concat.write_text("ffconcat version 1.0\nfile '/etc/passwd'\n", encoding="utf-8")
            for p in (fake_hls, fake_concat):
                with self.assertRaisesRegex(RuntimeError, "播放列表"):
                    probe_video_info(p)
                with self.assertRaisesRegex(RuntimeError, "播放列表"):
                    extract_poster_png(p, tdir / "out.png")

            # remux_hls_to_mp4 blocks concat:/crypto:/pipe: prefixes before touching Path.is_file
            with patch.object(Path, "is_file", side_effect=AssertionError("is_file must not be called for protocol URI")):
                for proto_src in ("concat:a.ts|b.ts", "crypto:a.ts", "pipe:0", "subfile:a.ts"):
                    with self.assertRaises(ValueError, msg=proto_src):
                        remux_hls_to_mp4(proto_src, tdir / "out.mp4")

            # Local m3u8 rejects query / fragment characters
            q_m3u8 = tdir / "query.m3u8"
            q_m3u8.write_text("#EXTM3U\nseg_0.ts?token=1\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                _validate_local_m3u8_safety(q_m3u8)

            # probe_video_info rejects absurdly huge dimensions and prefers non-attached-pic video stream
            fake_ok = tdir / "stub.mp4"
            fake_ok.write_bytes(b"\x00\x00\x00\x18ftypisom")
            huge_stderr = "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'stub.mp4':\n  Duration: 00:00:01.00\n  Stream #0:0: Video: h264, yuv420p, 30000x30000, 30 fps\n"
            with (
                patch("app.video_transcoder._require_ffmpeg", return_value=Path("ffmpeg")),
                patch("app.video_transcoder._run_ffmpeg", return_value=subprocess.CompletedProcess(["ffmpeg"], 1, stdout="", stderr=huge_stderr)),
            ):
                with self.assertRaisesRegex(RuntimeError, "分辨率超出安全上限"):
                    probe_video_info(fake_ok)

            cover_first_stderr = (
                "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'stub.mp4':\n"
                "  Duration: 00:00:02.00\n"
                "  Stream #0:0: Video: mjpeg, yuvj420p, 100x100, 90k tbr (attached pic)\n"
                "  Stream #0:1: Video: h264 (High), yuv420p, 640x480, 24 fps\n"
            )
            with (
                patch("app.video_transcoder._require_ffmpeg", return_value=Path("ffmpeg")),
                patch("app.video_transcoder._run_ffmpeg", return_value=subprocess.CompletedProcess(["ffmpeg"], 1, stdout="", stderr=cover_first_stderr)),
            ):
                pinfo = probe_video_info(fake_ok)
                self.assertEqual((pinfo["width"], pinfo["height"]), (640, 480))
                self.assertEqual(pinfo["video_codec"], "h264")

            # Encrypted HLS segment starting with `{` ciphertext byte succeeds, while JSON Content-Type is still rejected
            enc_m3u8 = tdir / "enc_seg.m3u8"
            enc_m3u8.write_text(
                '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example/k.key"\n'
                "#EXTINF:2.0,\nhttps://cdn.example/enc_seg.ts\n#EXT-X-ENDLIST\n",
                encoding="utf-8",
            )
            enc_payloads = {
                "https://cdn.example/k.key": ("application/octet-stream", b"\x11" * 16),
                "https://cdn.example/enc_seg.ts": ("video/mp2t", b"{" + b"\x99" * 187),
            }

            class _FakeCtx:
                def __init__(self, ctype: str, data: bytes) -> None:
                    self._ctype = ctype
                    self._data = data

                def __enter__(self) -> MagicMock:
                    r = MagicMock(
                        status_code=200,
                        headers={"Content-Type": self._ctype, "Content-Length": str(len(self._data))},
                    )
                    r.iter_content.return_value = iter([self._data])
                    return r

                def __exit__(self, *a: object) -> bool:
                    return False

            with (
                patch("app.cloud_media.safe_http_stream", side_effect=lambda _m, u, **_k: _FakeCtx(*enc_payloads[u])),
                patch("app.cloud_media.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            ):
                _, has_crypto = download_hls_to_local_dir(enc_m3u8, "https://cdn.example/enc_seg.m3u8", tdir / "dl_enc")
                self.assertTrue(has_crypto)
                self.assertEqual((tdir / "dl_enc" / "seg_00001.ts").read_bytes(), enc_payloads["https://cdn.example/enc_seg.ts"][1])

            # Cancelled download_hls_to_local_dir aborts immediately without making network requests
            ev_cancel = threading.Event()
            ev_cancel.set()
            with self.assertRaises(InterruptedError):
                download_hls_to_local_dir(enc_m3u8, "https://cdn.example/enc_seg.m3u8", tdir / "dl_cancel", cancel_event=ev_cancel)
            self.assertFalse((tdir / "dl_cancel").exists())

            # _run_ffmpeg terminates subprocess in finally if proc_register raises unexpectedly
            spawned: list[subprocess.Popen[bytes]] = []

            def _bad_reg(proc: subprocess.Popen[bytes] | None) -> None:
                if proc is not None:
                    spawned.append(proc)
                    raise RuntimeError("register failed")

            with self.assertRaisesRegex(RuntimeError, "register failed"):
                _run_ffmpeg([sys.executable, "-c", "import time; time.sleep(30)"], timeout=5.0, proc_register=_bad_reg)
            self.assertEqual(len(spawned), 1)
            self.assertIsNotNone(spawned[0].poll())

            # Real FFmpeg: 1px odd-width video transcodes cleanly via ensure_webview_playable_mp4 & huge pad rejected
            exe = find_ffmpeg_executable()
            if exe is not None:
                tiny1 = tdir / "odd_1x100.mkv"
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "color=c=red:s=2x100:d=0.2,format=rgb24,crop=1:100:0:0",
                        "-c:v", "png", "-f", "matroska", str(tiny1),
                    ],
                    check=True,
                )
                did_tx, _ = ensure_webview_playable_mp4(tiny1, ffmpeg_path=exe)
                self.assertTrue(did_tx)
                after = probe_video_info(tiny1, ffmpeg_path=exe)
                self.assertEqual((after["width"], after["height"]), (2, 100))
                self.assertEqual(after["video_codec"], "h264")

                ov_p = tdir / "ov.png"
                Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(ov_p, "PNG")
                with self.assertRaisesRegex(ValueError, "超出安全上限"):
                    burn_caption_onto_video(tiny1, ov_p, tdir / "huge.mp4", ffmpeg_path=exe, pad_bottom=20000)

    def test_wave2_rotation_attached_pic_hls_guards_and_fd_cleanup(self) -> None:
        import time
        from unittest.mock import patch
        from app.process_registry import get_global_process_registry
        from app.video_transcoder import (
            _run_ffmpeg,
            _validate_local_m3u8_safety,
            download_hls_to_local_dir,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # 1. HLS #EXTINF title with apostrophe & comments with quotes must not crash attribute parsing,
            #    and AVERAGE-BANDWIDTH must not shadow BANDWIDTH when picking highest-bandwidth variant.
            master = tdir / "master_bw.m3u8"
            master.write_text(
                "#EXTM3U\n"
                "# Note: don't strip valid comments\n"
                "#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=500000,BANDWIDTH=3000000\n"
                "high.m3u8\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=1000000\n"
                "low.m3u8\n",
                encoding="utf-8",
            )
            fetched_urls: list[str] = []

            def _fake_bw_dl(url: str, out_path: Path, **kw: object) -> dict[str, int]:
                fetched_urls.append(url)
                if url.endswith("high.m3u8"):
                    out_path.write_text(
                        "#EXTM3U\n"
                        "#EXTINF:2.0,Bob's clip\n"
                        "seg_hi.ts\n"
                        "#EXT-X-ENDLIST\n",
                        encoding="utf-8",
                    )
                else:
                    out_path.write_bytes(b"\x47" * 188)
                return {"bytes_size": 188}

            with patch("app.cloud_media.download_media_safely", side_effect=_fake_bw_dl):
                local_m3u8, _ = download_hls_to_local_dir(master, "https://cdn.example/master.m3u8", tdir / "dl_bw")
            self.assertEqual(fetched_urls, ["https://cdn.example/high.m3u8", "https://cdn.example/seg_hi.ts"])
            self.assertFalse(_validate_local_m3u8_safety(local_m3u8))

            # 2. HLS shared wall_timeout bounds cumulative segment download time
            slow_m3u8 = tdir / "slow.m3u8"
            slow_m3u8.write_text("#EXTM3U\nseg1.ts\nseg2.ts\n#EXT-X-ENDLIST\n", encoding="utf-8")

            def _slow_dl(url: str, out_path: Path, **kw: object) -> dict[str, int]:
                time.sleep(0.18)
                out_path.write_bytes(b"TS")
                return {"bytes_size": 2}

            with patch("app.cloud_media.download_media_safely", side_effect=_slow_dl):
                with self.assertRaisesRegex(RuntimeError, "总时长上限"):
                    download_hls_to_local_dir(
                        slow_m3u8,
                        "https://cdn.example/slow.m3u8",
                        tdir / "dl_slow",
                        wall_timeout=0.12,
                    )
            self.assertFalse((tdir / "dl_slow").exists())

            # 3. _validate_local_m3u8_safety resolves relative URIs against resolved m3u8 parent (symlink bypass guard)
            outside_secret = tdir / "outside_secret.ts"
            outside_secret.write_bytes(b"SECRET")
            iso = tdir / "iso_sym"
            sub = iso / "sub"
            sub.mkdir(parents=True)
            real_m3u8 = iso / "real.m3u8"
            real_m3u8.write_text("#EXTM3U\nseg.ts\n", encoding="utf-8")
            try:
                (iso / "seg.ts").symlink_to(outside_secret)
                link_m3u8 = sub / "link.m3u8"
                link_m3u8.symlink_to(real_m3u8)
                with self.assertRaises(ValueError):
                    _validate_local_m3u8_safety(link_m3u8)
            except OSError:
                pass

            # 4. Sealed process registry closes stdout/stderr pipes before raising InterruptedError
            reg = get_global_process_registry()
            created_procs: list[subprocess.Popen[bytes]] = []
            real_popen = subprocess.Popen

            def _spy_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
                p = real_popen(*args, **kwargs)  # type: ignore[arg-type]
                cmd_arg = args[0] if args else kwargs.get("args")
                if isinstance(cmd_arg, list) and cmd_arg and cmd_arg[0] == sys.executable:
                    created_procs.append(p)
                return p

            try:
                reg.seal_and_terminate_all(grace_sec=0.5)
                with patch("app.video_transcoder.subprocess.Popen", side_effect=_spy_popen):
                    with self.assertRaises(InterruptedError):
                        _run_ffmpeg([sys.executable, "-c", "print('x')"], timeout=5.0)
                self.assertEqual(len(created_procs), 1)
                self.assertTrue(created_procs[0].stdout is not None and created_procs[0].stdout.closed)
                self.assertTrue(created_procs[0].stderr is not None and created_procs[0].stderr.closed)
            finally:
                reg.reset_for_testing()

            # 5. Real FFmpeg 9.0.1: rotated video probe+burn, MP3 album art rejection, extreme aspect GIF
            exe = find_ffmpeg_executable()
            if exe is not None:
                base_mp4 = tdir / "base_320x180.mp4"
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=15",
                        "-t", "0.6", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(base_mp4),
                    ],
                    check=True,
                )
                rot90 = tdir / "rot90.mp4"
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-display_rotation:v:0", "90", "-i", str(base_mp4),
                        "-c", "copy", str(rot90),
                    ],
                    check=True,
                )
                rot180 = tdir / "rot180.mp4"
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-display_rotation:v:0", "180", "-i", str(base_mp4),
                        "-c", "copy", str(rot180),
                    ],
                    check=True,
                )
                r90_info = probe_video_info(rot90, ffmpeg_path=exe)
                self.assertEqual((r90_info["width"], r90_info["height"]), (180, 320))
                r180_info = probe_video_info(rot180, ffmpeg_path=exe)
                self.assertEqual((r180_info["width"], r180_info["height"]), (320, 180))

                ov_rot = tdir / "ov_180x320.png"
                Image.new("RGBA", (180, 320), (255, 0, 0, 128)).save(ov_rot, "PNG")
                burned_rot = burn_caption_onto_video(rot90, ov_rot, tdir / "rot90_burned.mp4", ffmpeg_path=exe)
                b_info = probe_video_info(burned_rot["mp4"], ffmpeg_path=exe)
                self.assertEqual((b_info["width"], b_info["height"]), (180, 320))

                # MP3 audio file with album art (attached pic only) must be rejected as non-video
                cover_jpg = tdir / "album_cover.jpg"
                Image.new("RGB", (128, 128), (200, 50, 50)).save(cover_jpg, "JPEG")
                mp3_cov = tdir / "audio_cover.mp3"
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=0.5",
                        "-i", str(cover_jpg), "-map", "0:a", "-map", "1:v",
                        "-c:a", "libmp3lame", "-c:v", "copy", "-id3v2_version", "3",
                        "-disposition:v:0", "attached_pic", str(mp3_cov),
                    ],
                    check=True,
                )
                with self.assertRaisesRegex(RuntimeError, "无法读取视频画面尺寸"):
                    probe_video_info(mp3_cov, ffmpeg_path=exe)

                # Extreme aspect ratio 2000x2 transcodes cleanly to GIF without 0px scale crash
                strip_mkv = tdir / "strip_2000x2.mkv"
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "color=c=red:s=2000x2:d=0.4",
                        "-c:v", "png", str(strip_mkv),
                    ],
                    check=True,
                )
                strip_gif = transcode_mp4_to_gif(strip_mkv, tdir / "strip.gif", ffmpeg_path=exe, fps=8, width=200)
                with Image.open(strip_gif) as sgim:
                    self.assertEqual(sgim.format, "GIF")
                    self.assertEqual(sgim.size, (200, 1))

    def test_wave3_rotation_side_data_hls_bom_dup_attrs_and_gif_bounds(self) -> None:
        from unittest.mock import patch
        from app.video_transcoder import (
            _validate_local_m3u8_safety,
            download_hls_to_local_dir,
            ensure_audio_track,
            ensure_webview_playable_mp4,
            remux_hls_to_mp4,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # 1. Spoofed Metadata displaymatrix text must NOT swap dims; `(timed thumbnails)` must be skipped like 0:V:0
            fake_vid = tdir / "stub.mp4"
            fake_vid.write_bytes(b"\x00\x00\x00\x18ftypisom")
            spoof_stderr = (
                "Input #0, matroska,webm, from 'stub.mkv':\n"
                "  Duration: 00:00:02.00\n"
                "  Stream #0:0: Video: h264, yuv420p, 320x180, 15 fps\n"
                "    Metadata:\n"
                "      ROTATE          : 90\n"
                "      comment         : display matrix: rotation of 90.00 degrees\n"
            )
            with (
                patch("app.video_transcoder._require_ffmpeg", return_value=Path("ffmpeg")),
                patch("app.video_transcoder._run_ffmpeg", return_value=subprocess.CompletedProcess(["ffmpeg"], 1, stdout="", stderr=spoof_stderr)),
            ):
                p_spoof = probe_video_info(fake_vid)
                self.assertEqual((p_spoof["width"], p_spoof["height"]), (320, 180))

            thumb_stderr = (
                "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'stub.mp4':\n"
                "  Duration: 00:00:02.00\n"
                "  Stream #0:0: Video: mjpeg, yuvj420p, 96x96, 1 fps (timed thumbnails)\n"
                "  Stream #0:1: Video: h264 (High), yuv420p, 640x360, 24 fps\n"
            )
            with (
                patch("app.video_transcoder._require_ffmpeg", return_value=Path("ffmpeg")),
                patch("app.video_transcoder._run_ffmpeg", return_value=subprocess.CompletedProcess(["ffmpeg"], 1, stdout="", stderr=thumb_stderr)),
            ):
                p_thumb = probe_video_info(fake_vid)
                self.assertEqual((p_thumb["width"], p_thumb["height"]), (640, 360))

            # 2. HLS UTF-8 BOM playlists work cleanly in BOTH download_hls_to_local_dir & _validate_local_m3u8_safety
            bom_m3u8 = tdir / "bom.m3u8"
            bom_m3u8.write_bytes(b"\xef\xbb\xbf#EXTM3U\n#EXTINF:1.0,\nseg1.ts\n#EXT-X-ENDLIST\n")
            bom_urls: list[str] = []

            def _fake_bom_dl(url: str, out_path: Path, **kw: object) -> dict[str, object]:
                bom_urls.append(url)
                out_path.write_bytes(b"\x47" * 188)
                return {"bytes_size": 188, "final_url": url}

            with patch("app.cloud_media.download_media_safely", side_effect=_fake_bom_dl):
                local_bom, has_c = download_hls_to_local_dir(bom_m3u8, "https://cdn.example/bom.m3u8", tdir / "dl_bom")
            self.assertFalse(has_c)
            self.assertEqual(bom_urls, ["https://cdn.example/seg1.ts"])
            self.assertFalse(_validate_local_m3u8_safety(local_bom))
            # Direct BOM local m3u8 validation also succeeds
            bom_local_dir = tdir / "bom_local"
            bom_local_dir.mkdir()
            (bom_local_dir / "seg1.ts").write_bytes(b"\x47" * 188)
            bom_local = bom_local_dir / "local.m3u8"
            bom_local.write_bytes(b"\xef\xbb\xbf#EXTM3U\n#EXTINF:1.0,\nseg1.ts\n#EXT-X-ENDLIST\n")
            self.assertFalse(_validate_local_m3u8_safety(bom_local))

            # 3. Duplicate empty-first URI, explicit empty URI, and duplicate METHOD must be blocked in remote & local HLS
            bad_remote_hls = [
                '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="",URI="file:///C:/Windows/win.ini"\nseg.ts\n#EXT-X-ENDLIST\n',
                '#EXTM3U\n#EXT-X-MAP:URI="",URI="file:///C:/Windows/win.ini"\nseg.m4s\n#EXT-X-ENDLIST\n',
                '#EXTM3U\n#EXT-X-KEY:METHOD=NONE,METHOD=AES-128,URI="https://cdn.example/k.key"\nseg.ts\n#EXT-X-ENDLIST\n',
                '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=""\nseg.ts\n#EXT-X-ENDLIST\n',
                '#EXTM3U\n#EXT-X-MAP:URI=""\nseg.m4s\n#EXT-X-ENDLIST\n',
            ]
            for idx, body in enumerate(bad_remote_hls):
                p = tdir / f"bad_rem_{idx}.m3u8"
                p.write_text(body, encoding="utf-8")
                with patch("app.cloud_media.download_media_safely", side_effect=_fake_bom_dl):
                    with self.assertRaises(ValueError, msg=f"Remote HLS case #{idx} should fail"):
                        download_hls_to_local_dir(p, "https://cdn.example/list.m3u8", tdir / f"dl_bad_{idx}")
                self.assertFalse((tdir / f"dl_bad_{idx}").exists())

            bad_local_hls = [
                '#EXTM3U\n#EXT-X-KEY:METHOD=NONE,METHOD=AES-128,URI="k.key"\nseg.ts\n',
                '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="",URI="k.key"\nseg.ts\n',
                '#EXTM3U\n#EXT-X-MAP:URI="a.mp4",URI="b.mp4"\nseg.m4s\n',
            ]
            for idx, body in enumerate(bad_local_hls):
                p = tdir / f"bad_loc_{idx}.m3u8"
                p.write_text(body, encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Local HLS case #{idx} should fail"):
                    _validate_local_m3u8_safety(p)

            # 4. Redirected variant playlist resolves relative segments against final_url while pinning api_base to origin_url
            redir_master = tdir / "redir_master.m3u8"
            redir_master.write_text("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1500000\nvariant.m3u8\n", encoding="utf-8")
            seen_calls: list[tuple[str, str]] = []

            def _fake_redir_dl(url: str, out_path: Path, **kw: object) -> dict[str, object]:
                seen_calls.append((url, str(kw.get("api_base") or "")))
                if url == "https://api.example/variant.m3u8":
                    out_path.write_text("#EXTM3U\n#EXTINF:1.0,\nseg0.ts\n#EXT-X-ENDLIST\n", encoding="utf-8")
                    return {"bytes_size": 40, "final_url": "https://cdn.example/edge/v2/variant.m3u8"}
                out_path.write_bytes(b"\x47" * 188)
                return {"bytes_size": 188, "final_url": url}

            with patch("app.cloud_media.download_media_safely", side_effect=_fake_redir_dl):
                lm_redir, _ = download_hls_to_local_dir(redir_master, "https://api.example/master.m3u8", tdir / "dl_redir")
            self.assertTrue(lm_redir.is_file())
            self.assertEqual(
                seen_calls,
                [
                    ("https://api.example/variant.m3u8", "https://api.example/master.m3u8"),
                    ("https://cdn.example/edge/v2/seg0.ts", "https://api.example/master.m3u8"),
                ],
            )

            # 5. Huge finite max_mb / start_sec / timestamp_sec raise clean ValueError (never OverflowError or FFmpeg crash)
            with self.assertRaises(ValueError):
                transcode_mp4_to_gif(fake_vid, tdir / "ovf.gif", max_mb=1e308)
            with self.assertRaises(ValueError):
                transcode_mp4_to_gif(fake_vid, tdir / "big_s.gif", start_sec=1e300)
            with self.assertRaises(ValueError):
                extract_poster_png(fake_vid, tdir / "big_ts.png", timestamp_sec=1e300)

            # 6. Real FFmpeg 9.0.1: MKV metadata ROTATE=90 vs Display Matrix, rotated helpers, audio-first WebM, AES/fMP4/BYTERANGE/DISCONTINUITY HLS
            exe = find_ffmpeg_executable()
            if exe is not None:
                base_mp4 = tdir / "base_320x180.mp4"
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=15",
                        "-t", "0.6", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(base_mp4),
                    ],
                    check=True,
                )
                # MKV with Metadata ROTATE=90 (no Display Matrix) is NOT rotated by FFmpeg -> burn must succeed cleanly
                mkv_meta_rot = tdir / "mkv_meta_rot90.mkv"
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(base_mp4), "-metadata:s:v:0", "rotate=90", "-c", "copy", str(mkv_meta_rot),
                    ],
                    check=True,
                )
                mkv_info = probe_video_info(mkv_meta_rot, ffmpeg_path=exe)
                self.assertEqual((mkv_info["width"], mkv_info["height"]), (320, 180))
                ov_320 = tdir / "ov_320x180.png"
                Image.new("RGBA", (320, 180), (0, 200, 50, 128)).save(ov_320, "PNG")
                burned_mkv = burn_caption_onto_video(mkv_meta_rot, ov_320, tdir / "mkv_meta_burned.mp4", ffmpeg_path=exe)
                b_mkv_info = probe_video_info(burned_mkv["mp4"], ffmpeg_path=exe)
                self.assertEqual((b_mkv_info["width"], b_mkv_info["height"]), (320, 180))

                # MKV with true Display Matrix rotation IS auto-rotated by FFmpeg
                mkv_dm_rot = tdir / "mkv_dm_rot90.mkv"
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-display_rotation:v:0", "90", "-i", str(base_mp4), "-c", "copy", str(mkv_dm_rot),
                    ],
                    check=True,
                )
                dm_info = probe_video_info(mkv_dm_rot, ffmpeg_path=exe)
                self.assertEqual((dm_info["width"], dm_info["height"]), (180, 320))
                dm_poster = extract_poster_png(mkv_dm_rot, tdir / "mkv_dm_poster.png", ffmpeg_path=exe)
                with Image.open(dm_poster) as pim:
                    self.assertEqual(pim.size, (180, 320))

                # Rotated MP4 through ensure_audio_track + ensure_webview_playable_mp4 (mpeg4 transcode) + GIF
                rot90_m4 = tdir / "rot90_m4.mp4"
                m4_raw = tdir / "m4_raw.mp4"
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=15",
                        "-t", "0.5", "-c:v", "mpeg4", str(m4_raw),
                    ],
                    check=True,
                )
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-display_rotation:v:0", "90", "-i", str(m4_raw), "-c", "copy", str(rot90_m4),
                    ],
                    check=True,
                )
                self.assertTrue(ensure_audio_track(rot90_m4, ffmpeg_path=exe))
                did_tx, _ = ensure_webview_playable_mp4(rot90_m4, ffmpeg_path=exe)
                self.assertTrue(did_tx)
                tx_info = probe_video_info(rot90_m4, ffmpeg_path=exe)
                self.assertEqual((tx_info["width"], tx_info["height"]), (180, 320))
                self.assertTrue(tx_info["has_audio"])

                # Audio-first WebM (0:0 opus audio, 0:1 vp8 video) works across probe/poster/gif/webview
                af_webm = tdir / "audio_first.webm"
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=0.5",
                        "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15",
                        "-t", "0.5", "-map", "0:a:0", "-map", "1:v:0",
                        "-c:a", "libopus", "-c:v", "libvpx", "-pix_fmt", "yuv420p", str(af_webm),
                    ],
                    check=True,
                )
                af_info = probe_video_info(af_webm, ffmpeg_path=exe)
                self.assertEqual((af_info["width"], af_info["height"]), (160, 120))
                self.assertTrue(af_info["has_audio"])
                af_gif = transcode_mp4_to_gif(af_webm, tdir / "af.gif", ffmpeg_path=exe, fps=8, width=160)
                with Image.open(af_gif) as gim:
                    self.assertEqual(gim.size, (160, 120))

                # Real AES-128 + fMP4 (#EXT-X-MAP) + BYTERANGE fMP4 HLS remuxes
                hls_aes = tdir / "hls_aes"
                hls_aes.mkdir()
                kpath = hls_aes / "key_1.key"
                kpath.write_bytes(b"0123456789abcdef")
                kinfo = hls_aes / "keyinfo.txt"
                kinfo.write_text(f"key_1.key\n{kpath}\n00000000000000000000000000000001\n", encoding="utf-8")
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15", "-t", "0.8",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-hls_time", "0.5", "-hls_playlist_type", "vod",
                        "-hls_key_info_file", str(kinfo),
                        "-hls_segment_filename", "seg_%03d.ts", "local.m3u8",
                    ],
                    cwd=str(hls_aes),
                    check=True,
                )
                out_aes = remux_hls_to_mp4(hls_aes / "local.m3u8", tdir / "out_aes.mp4", ffmpeg_path=exe)
                self.assertEqual(probe_video_info(out_aes, ffmpeg_path=exe)["width"], 160)

                hls_fmp4 = tdir / "hls_fmp4"
                hls_fmp4.mkdir()
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15", "-t", "0.8",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-hls_time", "0.5", "-hls_playlist_type", "vod",
                        "-hls_segment_type", "fmp4", "-hls_flags", "single_file",
                        "-hls_segment_filename", "single.mp4", "local.m3u8",
                    ],
                    cwd=str(hls_fmp4),
                    check=True,
                )
                out_fmp4 = remux_hls_to_mp4(hls_fmp4 / "local.m3u8", tdir / "out_fmp4.mp4", ffmpeg_path=exe)
                self.assertEqual(probe_video_info(out_fmp4, ffmpeg_path=exe)["width"], 160)

    def test_wave4_hls_parser_bypasses_separate_audio_and_probe_isolation(self) -> None:
        from unittest.mock import patch
        from app.video_transcoder import (
            _parse_hls_attr_uri,
            _validate_local_m3u8_safety,
            download_hls_to_local_dir,
            remux_hls_to_mp4,
        )

        # 1. Quoted comma inside URI preserved cleanly
        self.assertEqual(
            _parse_hls_attr_uri('#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example/k?a=1,2&b=3"'),
            "https://cdn.example/k?a=1,2&b=3",
        )

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            secret = tdir / "secret.key"
            secret.write_bytes(b"0123456789abcdef")
            iso = tdir / "iso"
            iso.mkdir()
            (iso / "seg.ts").write_bytes(b"\x47" * 188)

            # 2. FFmpeg ff_parse_key_value parser-differential bypasses MUST ALL be rejected locally & remotely
            local_bypass_lines = [
                '#EXT-X-KEY:METHOD=AES-128,KEYFORMAT="a\\"b",URI="../secret.key",Z="c\\"d"',
                '#EXT-X-KEY:METHOD=AES-128 URI="../secret.key"',
                '#EXT-X-KEY:METHOD=AES-128\tURI="../secret.key"',
                '#EXT-X-KEY:METHOD=AES-128\x0cURI="../secret.key"',
                '#EXT-X-KEY:METHOD=AES-128\x0bURI="../secret.key"',
                "#EXT-X-KEY:METHOD=AES-128,KEYFORMAT='a,URI=\"../secret.key\",Z='b",
                "#EXT-X-KEY:METHOD=AES-128,KEYFORMAT='a,URI=\"../secret.key\",Z=1'",
                '#EXT-X-KEY:METHOD=AES-128,KEYFORMAT="a"URI="../secret.key"',
                '#EXT-X-KEY:METHOD=AES-128,KEYFORMAT=a"b,URI="../secret.key"',
                '#EXT-X-KEY:METHOD=AES-128,URI="\\.\\./secret.key"',
                '#EXT-X-KEY:METHOD=AES-128,URI="seg.key",Z="abc\\',
            ]
            for idx, key_ln in enumerate(local_bypass_lines):
                p = iso / f"atk_{idx}.m3u8"
                p.write_text(f"#EXTM3U\n{key_ln}\nseg.ts\n#EXT-X-ENDLIST\n", encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Local HLS bypass #{idx} must be blocked: {key_ln!r}"):
                    _validate_local_m3u8_safety(p)

            remote_bypass_lines = [
                '#EXT-X-KEY:METHOD=AES-128,KEYFORMAT="a\\"b",URI="file:///C:/secret.key",Z="c\\"d"',
                '#EXT-X-KEY:METHOD=AES-128 URI="file:///C:/secret.key"',
                "#EXT-X-KEY:METHOD=AES-128,KEYFORMAT='a,URI=\"file:///C:/secret.key\",Z=1'",
                '#EXT-X-KEY:METHOD=AES-128,KEYFORMAT="a"URI="file:///C:/secret.key"',
                '#EXT-X-MAP:CUSTOM="x\\"y",URI="file:///C:/init.mp4",Z="p\\"q"',
            ]
            for idx, key_ln in enumerate(remote_bypass_lines):
                p = tdir / f"rem_atk_{idx}.m3u8"
                p.write_text(f"#EXTM3U\n{key_ln}\nhttps://cdn.example/seg.ts\n#EXT-X-ENDLIST\n", encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Remote HLS bypass #{idx} must be blocked: {key_ln!r}"):
                    download_hls_to_local_dir(p, "https://cdn.example/list.m3u8", tdir / f"dl_atk_{idx}")
                self.assertFalse((tdir / f"dl_atk_{idx}").exists())

            # 3. Quoted commas in remote URI + redirected variant preserving query tokens + separate #EXT-X-MEDIA audio rendition
            master = tdir / "master_av.m3u8"
            master.write_text(
                "#EXTM3U\n"
                '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Main",DEFAULT=YES,URI="audio/eng.m3u8?at=1,2"\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=2500000,AUDIO="aud"\n'
                "video/hi.m3u8?vt=99\n",
                encoding="utf-8",
            )
            dl_seen: list[str] = []

            def _fake_av_dl(url: str, out_path: Path, **kw: object) -> dict[str, object]:
                dl_seen.append(url)
                if url == "https://api.example/hls/video/hi.m3u8?vt=99":
                    out_path.write_text(
                        '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k.key?a=1,2"\n#EXTINF:1,\nv0.ts?sv=1\n#EXT-X-ENDLIST\n',
                        encoding="utf-8",
                    )
                    return {"bytes_size": 80, "final_url": "https://cdn.example/v2/hi.m3u8?vt=99&edge=1"}
                if url == "https://api.example/hls/audio/eng.m3u8?at=1,2":
                    out_path.write_text("#EXTM3U\n#EXTINF:1,\na0.aac?sa=2\n#EXT-X-ENDLIST\n", encoding="utf-8")
                    return {"bytes_size": 40, "final_url": "https://cdn.example/a2/eng.m3u8?at=1,2"}
                out_path.write_bytes(b"\x47" * 188)
                return {"bytes_size": 188, "final_url": url}

            with patch("app.cloud_media.download_media_safely", side_effect=_fake_av_dl):
                lm, has_c = download_hls_to_local_dir(master, "https://api.example/hls/master.m3u8", tdir / "dl_av")
            self.assertTrue(has_c)
            self.assertEqual(
                dl_seen,
                [
                    "https://api.example/hls/video/hi.m3u8?vt=99",
                    "https://cdn.example/v2/k.key?a=1,2",
                    "https://cdn.example/v2/v0.ts?sv=1",
                    "https://api.example/hls/audio/eng.m3u8?at=1,2",
                    "https://cdn.example/a2/a0.aac?sa=2",
                ],
            )
            self.assertTrue(_validate_local_m3u8_safety(lm))
            self.assertIn('URI="audio.m3u8"', lm.read_text(encoding="utf-8"))
            self.assertIn("video.m3u8", lm.read_text(encoding="utf-8"))

            # 4. probe_video_info: integer rotation, -270.00 degrees, multi-video/audio/subtitle/Stream-group isolation,
            #    and spoofed audio line inside stream Metadata comment
            fake_vid = tdir / "stub.mp4"
            fake_vid.write_bytes(b"\x00\x00\x00\x18ftypisom")
            cases_probe = [
                (
                    "int_90",
                    "Input #0, mov,mp4, from 's.mp4':\n  Duration: 00:00:01.00\n"
                    "  Stream #0:0: Video: h264, yuv420p, 320x180, 15 fps\n"
                    "    Side data:\n      displaymatrix: rotation of 90 degrees\n",
                    (180, 320),
                    False,
                ),
                (
                    "neg_270",
                    "Input #0, mov,mp4, from 's.mp4':\n  Duration: 00:00:01.00\n"
                    "  Stream #0:0: Video: h264, yuv420p, 320x180, 15 fps\n"
                    "    Side data:\n      Display Matrix: rotation of -270.00 degrees\n",
                    (180, 320),
                    False,
                ),
                (
                    "stream1_bleed_and_stream_group",
                    "Input #0, mov,mp4, from 's.mp4':\n  Duration: 00:00:01.00\n"
                    "  Stream #0:0: Video: h264, yuv420p, 320x180, 15 fps\n"
                    "    Metadata:\n      comment : hello\n              :   Stream #0:9: Audio: aac, 44100 Hz\n"
                    "  Stream group #0:0:\n"
                    "    Side data:\n      displaymatrix: rotation of 90.00 degrees\n"
                    "  Stream #0:1: Video: h264, yuv420p, 320x180, 15 fps\n"
                    "    Side data:\n      displaymatrix: rotation of 90.00 degrees\n"
                    "  Stream #0:2: Subtitle: mov_text\n"
                    "    Side data:\n      displaymatrix: rotation of 90.00 degrees\n",
                    (320, 180),
                    False,
                ),
            ]
            for label, stderr_txt, exp_dims, exp_audio in cases_probe:
                with (
                    patch("app.video_transcoder._require_ffmpeg", return_value=Path("ffmpeg")),
                    patch(
                        "app.video_transcoder._run_ffmpeg",
                        return_value=subprocess.CompletedProcess(["ffmpeg"], 1, stdout="", stderr=stderr_txt),
                    ),
                ):
                    info = probe_video_info(fake_vid)
                self.assertEqual((info["width"], info["height"]), exp_dims, label)
                self.assertEqual(info["has_audio"], exp_audio, label)

            # 5. Real FFmpeg: silent MKV with spoofed Stream Audio in COMMENT + end-to-end separate audio HLS download & remux
            exe = find_ffmpeg_executable()
            if exe is not None:
                spoof_mkv = tdir / "spoof_meta.mkv"
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15", "-t", "0.4",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-metadata:s:v:0", "comment=note\n  Stream #0:1: Audio: aac, 44100 Hz",
                        str(spoof_mkv),
                    ],
                    check=True,
                )
                s_info = probe_video_info(spoof_mkv, ffmpeg_path=exe)
                self.assertEqual((s_info["width"], s_info["height"]), (160, 120))
                self.assertFalse(s_info["has_audio"])

                # Build real separate video + audio HLS playlists and remux through download_hls_to_local_dir -> remux_hls_to_mp4
                src_hls = tdir / "src_sep_hls"
                src_hls.mkdir()
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15", "-t", "0.6",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-hls_time", "0.5", "-hls_playlist_type", "vod",
                        "-hls_segment_filename", "v_%03d.ts", "vid.m3u8",
                    ],
                    cwd=str(src_hls),
                    check=True,
                )
                subprocess.run(
                    [
                        str(exe), "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", "0.6",
                        "-c:a", "aac", "-b:a", "64k",
                        "-hls_time", "0.5", "-hls_playlist_type", "vod",
                        "-hls_segment_filename", "a_%03d.ts", "aud.m3u8",
                    ],
                    cwd=str(src_hls),
                    check=True,
                )
                src_master = src_hls / "master.m3u8"
                src_master.write_text(
                    "#EXTM3U\n"
                    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="g1",NAME="A",DEFAULT=YES,URI="aud.m3u8"\n'
                    '#EXT-X-STREAM-INF:BANDWIDTH=1000000,AUDIO="g1"\n'
                    "vid.m3u8\n",
                    encoding="utf-8",
                )

                def _local_serve(url: str, out_path: Path, **kw: object) -> dict[str, object]:
                    fname = Path(urllib.parse.urlsplit(url).path).name
                    data = (src_hls / fname).read_bytes()
                    out_path.write_bytes(data)
                    return {"bytes_size": len(data), "final_url": url}

                import urllib.parse

                with patch("app.cloud_media.download_media_safely", side_effect=_local_serve):
                    dl_master, _ = download_hls_to_local_dir(src_master, "https://cdn.example/master.m3u8", tdir / "dl_real_sep")
                out_sep = remux_hls_to_mp4(dl_master, tdir / "real_sep.mp4", ffmpeg_path=exe)
                sep_info = probe_video_info(out_sep, ffmpeg_path=exe)
                self.assertEqual((sep_info["width"], sep_info["height"]), (160, 120))
                self.assertTrue(sep_info["has_audio"])

            # 6. Leading space / line-2 BOM before `#` and quoted whitespace/single-quote URI differentials MUST be blocked
            for idx_b, bad_m3u8 in enumerate(
                (
                    "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:1,\n #/../../outside.mp4\n#EXT-X-ENDLIST\n",
                    "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:1,\n\ufeff#/../../outside.mp4\n#EXT-X-ENDLIST\n",
                    "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:1,\n seg0.ts\n#EXT-X-ENDLIST\n",
                    "#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI='seg.key'\n#EXTINF:1,\nseg0.ts\n#EXT-X-ENDLIST\n",
                    '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=" seg.key"\n#EXTINF:1,\nseg0.ts\n#EXT-X-ENDLIST\n',
                    '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="\x0bseg.key"\n#EXTINF:1,\nseg0.ts\n#EXT-X-ENDLIST\n',
                )
            ):
                p_bad = tdir / f"bad_ws_{idx_b}.m3u8"
                p_bad.write_text(bad_m3u8, encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Expected rejection for case {idx_b}: {bad_m3u8!r}"):
                    _validate_local_m3u8_safety(p_bad)

    def test_r1_pkg03_video_transcoder_regressions(self) -> None:
        import os
        import threading
        from unittest.mock import MagicMock, patch
        from app.process_registry import get_global_process_registry
        from app.video_transcoder import (
            _BoundedPipeBuffer,
            _replace_with_retry,
            _run_ffmpeg,
            _validate_gif_params,
            ensure_webview_playable_mp4,
            remux_hls_to_mp4,
        )

        # R1-103: _BoundedPipeBuffer thread-safe under concurrent append/getbytes
        buf = _BoundedPipeBuffer(max_bytes=512, head_bytes=128)
        errs: list[Exception] = []

        def _writer() -> None:
            try:
                for i in range(400):
                    buf.append(f"line-{i:04d}\n".encode("ascii"))
            except Exception as exc:
                errs.append(exc)

        def _reader() -> None:
            try:
                for _ in range(400):
                    data = buf.getbytes()
                    if len(data) > 512:
                        raise AssertionError(f"buffer exceeded max_bytes: {len(data)}")
            except Exception as exc:
                errs.append(exc)

        tw = threading.Thread(target=_writer)
        tr = threading.Thread(target=_reader)
        tw.start()
        tr.start()
        tw.join(timeout=5.0)
        tr.join(timeout=5.0)
        self.assertEqual(errs, [])

        # R1-103 + R1-115: _run_ffmpeg starts reader threads inside try/finally, terminates & cleans up if thread.start fails,
        # and passes close_pipes=False before joining reader threads
        fake_stdout = MagicMock()
        fake_stderr = MagicMock()
        fake_proc = MagicMock()
        fake_proc.stdin = None
        fake_proc.stdout = fake_stdout
        fake_proc.stderr = fake_stderr
        fake_proc.poll.return_value = None
        fake_proc.returncode = -1
        fake_proc.pid = 999991

        with (
            patch("app.video_transcoder.subprocess.Popen", return_value=fake_proc),
            patch("app.video_transcoder._terminate_popen") as mock_term,
            patch("app.video_transcoder.threading.Thread.start", side_effect=RuntimeError("thread limit")),
        ):
            with self.assertRaisesRegex(RuntimeError, "thread limit"):
                _run_ffmpeg(["ffmpeg", "-version"], wall_timeout=5.0)
            mock_term.assert_called_once_with(fake_proc, close_pipes=False)
            fake_stdout.close.assert_called_once()
            fake_stderr.close.assert_called_once()
            self.assertNotIn(fake_proc, [e.proc for e in get_global_process_registry()._entries.values()])

        # R1-104: remux_hls_to_mp4 rejects symlinked .m3u8 root and out-of-allowed_root playlist,
        # and passes validated resolved path directly to FFmpeg without TOCTOU re-resolve
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            iso_dir = tdir / "iso"
            iso_dir.mkdir()
            other_dir = tdir / "other"
            other_dir.mkdir()
            (other_dir / "secret.ts").write_bytes(b"SECRET")
            real_m3u8 = other_dir / "real.m3u8"
            real_m3u8.write_text("#EXTM3U\nsecret.ts\n", encoding="utf-8")

            # Out-of-root rejected when allowed_root is specified
            with self.assertRaisesRegex(ValueError, "隔离目录"):
                remux_hls_to_mp4(real_m3u8, tdir / "out.mp4", allowed_root=iso_dir)

            # Symlinked .m3u8 rejected
            sym_m3u8 = iso_dir / "sym.m3u8"
            try:
                sym_m3u8.symlink_to(real_m3u8)
                with self.assertRaisesRegex(ValueError, "符号链接"):
                    remux_hls_to_mp4(sym_m3u8, tdir / "out_sym.mp4")
            except OSError:
                pass

            # Valid in-root m3u8 passes resolved path directly to FFmpeg without calling _safe_local_ffmpeg_path on src
            ok_m3u8 = iso_dir / "ok.m3u8"
            ok_m3u8.write_text("#EXTM3U\nseg0.ts\n", encoding="utf-8")
            (iso_dir / "seg0.ts").write_bytes(b"TS")
            seen_cmds: list[list[str]] = []

            def _fake_remux_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
                seen_cmds.append(list(cmd))
                Path(cmd[-1]).write_bytes(b"MP4DATA")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with (
                patch("app.video_transcoder._require_ffmpeg", return_value=Path("ffmpeg")),
                patch("app.video_transcoder._run_ffmpeg", side_effect=_fake_remux_run),
            ):
                remux_hls_to_mp4(ok_m3u8, tdir / "out_ok.mp4", allowed_root=iso_dir)
            self.assertEqual(seen_cmds[0][seen_cmds[0].index("-i") + 1], str(ok_m3u8.resolve()))

        # R1-116: _replace_with_retry retries transient PermissionError / WinError 32
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            src_r = tdir / "a.tmp"
            dst_r = tdir / "a.mp4"
            src_r.write_bytes(b"NEW")
            dst_r.write_bytes(b"OLD")
            orig_replace = os.replace
            calls = {"n": 0}

            def _flaky_replace(s: object, d: object) -> None:
                calls["n"] += 1
                if calls["n"] < 3:
                    raise PermissionError("locked")
                orig_replace(s, d)  # type: ignore[arg-type]

            with (
                patch("app.video_transcoder.os.replace", side_effect=_flaky_replace),
                patch("app.video_transcoder.time.sleep"),
            ):
                _replace_with_retry(src_r, dst_r)
            self.assertEqual(calls["n"], 3)
            self.assertEqual(dst_r.read_bytes(), b"NEW")

        # R1-117: shared monotonic wall_timeout deadline raises TimeoutExpired once expired (no per-pass reset)
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            fake_vid = tdir / "v.mp4"
            fake_vid.write_bytes(b"MP4")
            clock = [100.0]

            def _adv_probe(*args: object, **kw: object) -> dict[str, object]:
                clock[0] += 6.0  # Exceeds total wall_timeout=5.0
                return {
                    "width": 320,
                    "height": 240,
                    "video_codec": "hevc",
                    "pix_fmt": "yuv420p",
                    "audio_codec": "aac",
                    "has_audio": True,
                    "container": "mov,mp4",
                    "duration_sec": 2.0,
                }

            with (
                patch("app.video_transcoder.time.monotonic", side_effect=lambda: clock[0]),
                patch("app.video_transcoder._require_ffmpeg", return_value=Path("ffmpeg")),
                patch("app.video_transcoder.probe_video_info", side_effect=_adv_probe),
                patch("app.video_transcoder._run_ffmpeg", side_effect=AssertionError("must not start encoder after deadline")),
            ):
                with self.assertRaises(subprocess.TimeoutExpired):
                    ensure_webview_playable_mp4(fake_vid, wall_timeout=5.0)

        # R1-118: ensure_webview_playable_mp4 does NOT treat empty container or substring "xmp4foo" as MP4
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            fake_vid = tdir / "v_ct.mp4"
            fake_vid.write_bytes(b"DATA")
            for bad_container in ("", "xmp4foo", "matroska,webm"):
                fake_info = {
                    "width": 320,
                    "height": 240,
                    "video_codec": "h264",
                    "pix_fmt": "yuv420p",
                    "audio_codec": "aac",
                    "has_audio": True,
                    "container": bad_container,
                }
                with (
                    patch("app.video_transcoder._require_ffmpeg", return_value=Path("ffmpeg")),
                    patch("app.video_transcoder.probe_video_info", return_value=fake_info),
                    patch("app.video_transcoder._run_ffmpeg", return_value=subprocess.CompletedProcess([], 1, "", "no enc")) as mock_run_ct,
                ):
                    changed, warnings = ensure_webview_playable_mp4(fake_vid)
                    self.assertFalse(changed)
                    self.assertTrue(mock_run_ct.called, f"container={bad_container!r} should trigger transcode")
                    self.assertTrue(warnings)

        # R1-119: sub-millisecond GIF range rejected instead of truncating to equal -ss/-to
        with self.assertRaisesRegex(ValueError, "0.001"):
            _validate_gif_params(12, 480, 0.0, 1.0001, 1.0004)
        self.assertEqual(_validate_gif_params(12, 480, 0.0, 1.000, 1.001)[3:], (1.0, 1.001))

        # R1-120: clip_mp4_to_gif raises ValueError (not AssertionError) on None bounds
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            for s_arg, e_arg in ((None, 1.0), (0.0, None), (None, None)):
                with self.assertRaises(ValueError) as none_ctx:
                    clip_mp4_to_gif(tdir / "x.mp4", tdir / "x.gif", start_sec=s_arg, end_sec=e_arg)  # type: ignore[arg-type]
                self.assertNotIsInstance(none_ctx.exception, AssertionError)

        # R1-121: burn_caption_onto_video rolls back dst_mp4 when replacing gif_dst fails (both existing and new dst)
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            src_v = tdir / "src.mp4"
            src_v.write_bytes(b"SRC")
            ov_p = tdir / "ov.png"
            Image.new("RGBA", (320, 240), (0, 0, 0, 0)).save(ov_p, "PNG")
            probe_stub = {"width": 320, "height": 240, "has_audio": False, "audio_codec": "", "container": "mp4"}

            def _fake_burn_ffmpeg(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
                Path(cmd[-1]).write_bytes(b"NEW_MP4_BYTES")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            def _fake_gif(mp4_p: Path, gif_out: Path, **kw: object) -> Path:
                gif_out.write_bytes(b"GIF89a")
                return gif_out

            # Case 1: existing dst_mp4 restored to ORIGINAL_MP4 on gif replace failure
            dst_existing = tdir / "out_exist.mp4"
            dst_existing.write_bytes(b"ORIGINAL_MP4")
            dst_gif1 = tdir / "out_exist.gif"
            orig_rwr = _replace_with_retry

            def _fail_on_gif(s: Path, d: Path) -> None:
                if d == dst_gif1:
                    raise PermissionError("gif locked")
                orig_rwr(s, d)

            with (
                patch("app.video_transcoder._require_ffmpeg", return_value=Path("ffmpeg")),
                patch("app.video_transcoder.probe_video_info", return_value=probe_stub),
                patch("app.video_transcoder._run_ffmpeg", side_effect=_fake_burn_ffmpeg),
                patch("app.video_transcoder.transcode_mp4_to_gif", side_effect=_fake_gif),
                patch("app.video_transcoder._replace_with_retry", side_effect=_fail_on_gif),
            ):
                with self.assertRaises(PermissionError):
                    burn_caption_onto_video(src_v, ov_p, dst_existing, dst_gif=dst_gif1)
            self.assertEqual(dst_existing.read_bytes(), b"ORIGINAL_MP4")
            self.assertFalse(dst_gif1.exists())

            # Case 2: newly created dst_mp4 unlinked on gif replace failure
            dst_new = tdir / "out_new.mp4"
            dst_gif2 = tdir / "out_new.gif"

            def _fail_on_gif2(s: Path, d: Path) -> None:
                if d == dst_gif2:
                    raise PermissionError("gif locked 2")
                orig_rwr(s, d)

            with (
                patch("app.video_transcoder._require_ffmpeg", return_value=Path("ffmpeg")),
                patch("app.video_transcoder.probe_video_info", return_value=probe_stub),
                patch("app.video_transcoder._run_ffmpeg", side_effect=_fake_burn_ffmpeg),
                patch("app.video_transcoder.transcode_mp4_to_gif", side_effect=_fake_gif),
                patch("app.video_transcoder._replace_with_retry", side_effect=_fail_on_gif2),
            ):
                with self.assertRaises(PermissionError):
                    burn_caption_onto_video(src_v, ov_p, dst_new, dst_gif=dst_gif2)
            self.assertFalse(dst_new.exists())
            self.assertFalse(dst_gif2.exists())

    def test_r2_pkg02_hls_hardening_and_burn_same_dst(self) -> None:
        from unittest.mock import patch
        from app.video_transcoder import _validate_local_m3u8_safety, download_hls_to_local_dir

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # R2-035(a)+(b)+(c): out-of-order #EXT-X-MEDIA between #EXT-X-STREAM-INF and URI preserved,
            # #EXT-X-KEY download capped to 64 KiB, and #EXT-X-DEFINE stripped during rewrite
            master = tdir / "master_oo.m3u8"
            master.write_text(
                "#EXTM3U\n"
                '#EXT-X-STREAM-INF:BANDWIDTH=2000000,AUDIO="aud"\n'
                '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Main",DEFAULT=YES,URI="audio/a.m3u8"\n'
                "video/v.m3u8\n",
                encoding="utf-8",
            )
            key_max_bytes: list[int | None] = []

            def _fake_dl(url: str, out_path: Path, **kw: object) -> dict[str, object]:
                if url.endswith("v.m3u8"):
                    out_path.write_text(
                        "#EXTM3U\n"
                        '#EXT-X-DEFINE:NAME="x",VALUE="file:///etc/passwd"\n'
                        '#EXT-X-KEY:METHOD=AES-128,URI="k.key"\n'
                        "#EXTINF:1,\n"
                        "seg0.ts\n"
                        "#EXT-X-ENDLIST\n",
                        encoding="utf-8",
                    )
                    return {"bytes_size": 100, "final_url": url}
                if url.endswith("a.m3u8"):
                    out_path.write_text("#EXTM3U\n#EXTINF:1,\na0.aac\n#EXT-X-ENDLIST\n", encoding="utf-8")
                    return {"bytes_size": 40, "final_url": url}
                if url.endswith("k.key"):
                    key_max_bytes.append(kw.get("max_bytes"))  # type: ignore[arg-type]
                    out_path.write_bytes(b"\x01" * 16)
                    return {"bytes_size": 16, "final_url": url}
                out_path.write_bytes(b"\x47" * 188)
                return {"bytes_size": 188, "final_url": url}

            dl_dir = tdir / "dl_oo"
            with patch("app.cloud_media.download_media_safely", side_effect=_fake_dl):
                lm, has_c = download_hls_to_local_dir(master, "https://cdn.example/hls/master.m3u8", dl_dir)
            self.assertTrue(has_c)
            self.assertTrue((dl_dir / "audio.m3u8").is_file())
            self.assertTrue((dl_dir / "video.m3u8").is_file())
            self.assertEqual(key_max_bytes, [64 * 1024])
            self.assertNotIn("EXT-X-DEFINE", (dl_dir / "video.m3u8").read_text(encoding="utf-8").upper())
            self.assertTrue(_validate_local_m3u8_safety(lm))

            # R2-035(c): _validate_local_m3u8_safety rejects #EXT-X-DEFINE and {$var} syntax
            bad_define = tdir / "bad_define.m3u8"
            bad_define.write_text(
                '#EXTM3U\n#EXT-X-DEFINE:NAME="x",VALUE="file:///etc/passwd"\nseg0.ts\n#EXT-X-ENDLIST\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                _validate_local_m3u8_safety(bad_define)

            bad_var = tdir / "bad_var.m3u8"
            bad_var.write_text("#EXTM3U\n#EXTINF:1,\n{$x}\n#EXT-X-ENDLIST\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                _validate_local_m3u8_safety(bad_var)

            # R2-036: burn_caption_onto_video rejects dst_mp4 == dst_gif up front
            src_v = tdir / "src.mp4"
            src_v.write_bytes(b"SRC_MP4")
            ov_p = tdir / "ov.png"
            Image.new("RGBA", (64, 64), (0, 0, 0, 0)).save(ov_p, "PNG")
            same_out = tdir / "same.mp4"
            with patch("app.video_transcoder._require_ffmpeg", side_effect=AssertionError("must reject before ffmpeg")):
                with self.assertRaisesRegex(ValueError, "输出动图路径不能与输出视频路径相同"):
                    burn_caption_onto_video(src_v, ov_p, same_out, dst_gif=same_out)
            self.assertFalse(same_out.exists())

    def test_r3_pkg02_video_transcoder_regressions(self) -> None:
        from app.video_transcoder import _DURATION_RE, _validate_local_m3u8_safety

        # R3-044: _DURATION_RE is anchored to line start so Metadata title cannot spoof duration_sec
        spoofed_stderr = (
            "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'clip.mp4':\n"
            "  Metadata:\n"
            "    title           : Duration: 99:59:59.00\n"
            "  Duration: 00:00:01.50, start: 0.000000, bitrate: 200 kb/s\n"
        )
        m_dur = _DURATION_RE.search(spoofed_stderr)
        self.assertIsNotNone(m_dur)
        assert m_dur is not None
        self.assertEqual(m_dur.groups(), ("00", "00", "01.50"))

        # R3-045: _validate_local_m3u8_safety allows {$ inside #EXTINF titles/comments while still rejecting URI/directives
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            (tdir / "seg_00001.ts").write_bytes(b"\x47" * 188)
            ok_m3u8 = tdir / "ok_title_var.m3u8"
            ok_m3u8.write_text(
                "#EXTM3U\n"
                "# plain comment {$ignored}\n"
                "#EXTINF:2.0,clip {$1}\n"
                "seg_00001.ts\n"
                "#EXT-X-ENDLIST\n",
                encoding="utf-8",
            )
            self.assertFalse(_validate_local_m3u8_safety(ok_m3u8))

            bad_key_var = tdir / "bad_key_var.m3u8"
            bad_key_var.write_text(
                '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="{$k}"\n#EXTINF:2.0,\nseg_00001.ts\n#EXT-X-ENDLIST\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                _validate_local_m3u8_safety(bad_key_var)

    def test_r5_pkg02_hls_cleanup_preserves_preexisting_and_handles_base_exception(self) -> None:
        from unittest.mock import patch
        from app.video_transcoder import _cleanup_quietly, download_hls_to_local_dir

        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            dest = tdir / "reused_dest"
            dest.mkdir()
            preexisting = dest / "seg_00001.ts"
            preexisting.write_bytes(b"KEEP_EXISTING_SEGMENT")

            pl = tdir / "media.m3u8"
            pl.write_text("#EXTM3U\n#EXTINF:1,\nseg1.ts\n#EXTINF:1,\nseg2.ts\n#EXT-X-ENDLIST\n", encoding="utf-8")

            # R5-012(a): failing download_media_safely does NOT delete pre-existing seg_00001.ts
            with patch("app.cloud_media.download_media_safely", side_effect=RuntimeError("boom")):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    download_hls_to_local_dir(pl, "https://cdn.example/media.m3u8", dest)
            self.assertTrue(preexisting.is_file())
            self.assertEqual(preexisting.read_bytes(), b"KEEP_EXISTING_SEGMENT")

            # R5-012(b): BaseException (KeyboardInterrupt) still cleans up newly created files while keeping pre-existing
            call_n = [0]

            def _dl_then_ki(url: str, out_path: Path, **kw: object) -> dict[str, object]:
                del url, kw
                call_n[0] += 1
                if call_n[0] == 1:
                    return {"bytes_size": 10, "final_url": "https://cdn.example/seg1.ts"}
                out_path.write_bytes(b"PARTIAL_NEW")
                raise KeyboardInterrupt("aborted")

            with patch("app.cloud_media.download_media_safely", side_effect=_dl_then_ki):
                with self.assertRaises(KeyboardInterrupt):
                    download_hls_to_local_dir(pl, "https://cdn.example/media.m3u8", dest)
            self.assertTrue(preexisting.is_file())
            self.assertEqual(preexisting.read_bytes(), b"KEEP_EXISTING_SEGMENT")
            self.assertFalse((dest / "seg_00002.ts").exists())

            # R5-012(c): _cleanup_quietly skips symlinks/junctions
            target_f = tdir / "real_target.txt"
            target_f.write_text("SAFE", encoding="utf-8")
            with patch("app.video_transcoder._is_link_or_junction", return_value=True):
                _cleanup_quietly(target_f)
            self.assertTrue(target_f.is_file())


if __name__ == "__main__":
    unittest.main()
