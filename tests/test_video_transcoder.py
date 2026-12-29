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
            tree_code = (
                f"import subprocess, sys, time; "
                f"gp = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                f"open(r'{pid_file}', 'w').write(str(gp.pid)); "
                f"print('ready', flush=True); time.sleep(30)"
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
            time.sleep(0.25)
            import os

            alive = False
            if os.name == "nt":
                chk = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {gc_pid}", "/FO", "CSV", "/NH"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                alive = any(
                    len(parts) >= 2 and parts[1].strip('"') == str(gc_pid)
                    for ln in (chk.stdout or "").splitlines()
                    if (parts := ln.split(","))
                )
            else:
                try:
                    os.kill(gc_pid, 0)
                    alive = True
                except OSError:
                    alive = False
            if alive:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(gc_pid)], capture_output=True, check=False)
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


if __name__ == "__main__":
    unittest.main()
