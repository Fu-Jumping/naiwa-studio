from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from app import runtime_paths, win_native_frame
import desktop

REPO_ROOT = Path(__file__).resolve().parent.parent


class _FakeWindow:
    def __init__(self) -> None:
        self.uid = "fake_uid"
        self.minimized = False
        self.maximized = False
        self.destroyed = False
        self.exposed_functions: list[object] = []

    def expose(self, *funcs: object) -> None:
        self.exposed_functions.extend(funcs)

    def minimize(self) -> None:
        self.minimized = True

    def maximize(self) -> None:
        self.maximized = True

    def restore(self) -> None:
        self.maximized = False

    def destroy(self) -> None:
        self.destroyed = True


class TestDesktopPackaging(unittest.TestCase):
    def test_runtime_paths_source_vs_frozen_and_portable(self) -> None:
        # Source mode defaults to <repo>/_local/studio_data
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NAIWA_DATA_DIR", None)
            self.assertFalse(runtime_paths.is_frozen())
            dd = runtime_paths.get_default_data_dir(REPO_ROOT)
            self.assertEqual(dd, (REPO_ROOT / "_local" / "studio_data").resolve())

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            meipass = tmp_path / "_internal"
            exe_dir = tmp_path / "dist_app"
            local_app = tmp_path / "LocalAppData"
            meipass.mkdir()
            exe_dir.mkdir()
            local_app.mkdir()
            fake_exe = exe_dir / "NaiwaStudio.exe"
            fake_exe.write_bytes(b"")

            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "_MEIPASS", str(meipass), create=True),
                mock.patch.object(sys, "executable", str(fake_exe)),
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(local_app)}, clear=False),
            ):
                os.environ.pop("NAIWA_DATA_DIR", None)
                self.assertTrue(runtime_paths.is_frozen())
                self.assertEqual(runtime_paths.get_resource_root(), meipass.resolve())
                # Standard frozen mode stores data in %LOCALAPPDATA%\NaiwaStudio\studio_data
                dd_std = runtime_paths.get_default_data_dir()
                self.assertEqual(dd_std, (local_app / "NaiwaStudio" / "studio_data").resolve())

                # Portable flag next to exe switches data dir to <exe_dir>/studio_data
                (exe_dir / "portable.flag").write_text("", encoding="utf-8")
                dd_port = runtime_paths.get_default_data_dir()
                self.assertEqual(dd_port, (exe_dir / "studio_data").resolve())

                # dotenv checks exe_dir/.env before data_dir.parent/.env
                envs = runtime_paths.get_dotenv_candidates(data_dir=dd_std)
                self.assertEqual(envs[0], (exe_dir / ".env").resolve())
                self.assertEqual(envs[1], (local_app / "NaiwaStudio" / ".env").resolve())

    def test_desktop_window_api_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            api = desktop.DesktopWindowAPI(data_dir=Path(tmp))
            win = _FakeWindow()
            api.attach(win)

            self.assertTrue(api.is_desktop())
            st0 = api.get_window_state()
            self.assertTrue(st0["desktop"])
            self.assertEqual(st0["nativeSnap"], os.name == "nt")
            self.assertFalse(st0["maximized"])

            # start_drag / start_resize degrade safely when no native WinForms instance exists
            self.assertFalse(api.start_drag())
            self.assertFalse(api.start_resize("top"))
            self.assertFalse(api.start_resize("invalid-edge"))

            self.assertTrue(api.minimize())
            self.assertTrue(win.minimized)

            r1 = api.toggle_maximize()
            self.assertTrue(r1["maximized"])
            self.assertTrue(win.maximized)

            r2 = api.toggle_maximize()
            self.assertFalse(r2["maximized"])
            self.assertFalse(win.maximized)

            self.assertTrue(api.close())
            self.assertTrue(win.destroyed)

    def test_desktop_server_port_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp1:
            real_create = desktop.create_server
            seen_ports: list[int] = []

            def _fake_create_server(host: str = "127.0.0.1", port: int = 8765, repo_root: Path | None = None, data_dir: Path | None = None):
                seen_ports.append(port)
                if port == desktop.PREFERRED_DESKTOP_PORT:
                    raise OSError("preferred desktop port busy")
                return real_create(host=host, port=port, repo_root=repo_root, data_dir=data_dir)

            with mock.patch.object(desktop, "create_server", side_effect=_fake_create_server):
                srv = desktop._create_desktop_server(REPO_ROOT, Path(tmp1), requested_port=None)
                try:
                    self.assertEqual(seen_ports, [desktop.PREFERRED_DESKTOP_PORT, 0])
                    self.assertGreater(srv.server_address[1], 0)
                    self.assertNotEqual(srv.server_address[1], desktop.PREFERRED_DESKTOP_PORT)
                finally:
                    srv.shutdown_workers(timeout=2.0)
                    srv.server_close()

    def test_windows_app_icon_is_valid_multi_size_ico(self) -> None:
        import build_desktop

        with tempfile.TemporaryDirectory() as tmp:
            ico_path = build_desktop.ensure_app_icon(dst_ico=Path(tmp) / "test_naiwa_studio.ico")
            self.assertTrue(ico_path.is_file())
            with Image.open(ico_path) as im:
                self.assertEqual(im.format, "ICO")
                self.assertGreaterEqual(im.size[0], 128)
                sizes = set(im.info.get("sizes") or set())
                for expected_sz in ((16, 16), (32, 32), (48, 48), (128, 128), (256, 256)):
                    self.assertIn(expected_sz, sizes, f"Missing ICO entry size {expected_sz}: {sizes}")

    def test_h4_h6_m10_file_picker_shutdown_and_env_data_dir(self) -> None:
        import types
        import start as launcher
        from app.server import create_server

        # --- H4: DesktopWindowAPI.pick_qil_file() uses valid *.exe wildcard filter ---
        class _PickerWindow(_FakeWindow):
            def __init__(self) -> None:
                super().__init__()
                self.captured_file_types: tuple[str, ...] = ()

            def create_file_dialog(self, dialog_type, allow_multiple: bool = False, file_types: tuple[str, ...] = ()):
                self.captured_file_types = tuple(file_types)
                return ("C:\\qwen-image-local\\qil.exe",)

        fake_webview = types.ModuleType("webview")
        fake_webview.OPEN_DIALOG = 10
        with tempfile.TemporaryDirectory() as tmp:
            api = desktop.DesktopWindowAPI(data_dir=Path(tmp))
            pwin = _PickerWindow()
            api.attach(pwin)
            try:
                import webview.util as real_webview_util  # type: ignore[import-not-found]
                selected = api.pick_qil_file()
                self.assertTrue(pwin.captured_file_types, "pick_qil_file() must pass non-empty file_types")
                parse_fn = getattr(real_webview_util, "parse_file_type", None)
                if callable(parse_fn):
                    for ft in pwin.captured_file_types:
                        parse_fn(ft)
            except ImportError:
                with mock.patch.dict(sys.modules, {"webview": fake_webview}):
                    selected = api.pick_qil_file()
                self.assertTrue(pwin.captured_file_types, "pick_qil_file() must pass non-empty file_types")
            self.assertEqual(selected, "C:\\qwen-image-local\\qil.exe")
            if os.name == "nt":
                self.assertTrue(any("(*.exe)" in ft for ft in pwin.captured_file_types), f"Bad filter: {pwin.captured_file_types}")

        # --- H6: JobManager.shutdown & NaiwaServer.shutdown_workers exit worker thread cleanly ---
        with tempfile.TemporaryDirectory() as tmp_srv:
            srv = create_server(host="127.0.0.1", port=0, repo_root=REPO_ROOT, data_dir=Path(tmp_srv) / "sd")
            try:
                self.assertTrue(srv.jobs._worker.is_alive())
                srv.shutdown_workers(timeout=2.0)
                self.assertFalse(srv.jobs._worker.is_alive())
                self.assertTrue(srv.jobs._shutdown.is_set())
            finally:
                srv.server_close()

        # --- M10: start.py loads .env NAIWA_DATA_DIR BEFORE calling get_default_data_dir() ---
        from app.process_registry import get_global_process_registry

        self.addCleanup(get_global_process_registry().reset_for_testing)
        with tempfile.TemporaryDirectory() as tmp_env:
            app_root = Path(tmp_env) / "app"
            app_root.mkdir()
            custom_data = (Path(tmp_env) / "custom_studio_data").resolve()
            (app_root / ".env").write_text(f"NAIWA_DATA_DIR={custom_data}\n", encoding="utf-8")

            captured_data_dirs: list[Path | None] = []

            class _StopLoopServer:
                server_address = ("127.0.0.1", 19999)

                def serve_forever(self) -> None:
                    return None

                def shutdown_workers(self, timeout: float = 3.0) -> None:
                    return None

                def server_close(self) -> None:
                    return None

            def _fake_create_srv(host="127.0.0.1", port=8765, repo_root=None, data_dir=None):
                captured_data_dirs.append(data_dir)
                return _StopLoopServer()

            with (
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch.object(launcher, "get_resource_root", return_value=app_root),
                mock.patch.object(launcher, "get_app_dir", return_value=app_root),
                mock.patch.object(launcher, "create_server", side_effect=_fake_create_srv),
            ):
                os.environ.pop("NAIWA_DATA_DIR", None)
                rc = launcher.main(["--port", "0", "--no-browser"])
            self.assertEqual(rc, 0)
            self.assertEqual(captured_data_dirs, [custom_data])

    def test_windows_manifest_and_per_monitor_v2_dpi_awareness(self) -> None:
        import xml.etree.ElementTree as ET

        manifest = REPO_ROOT / "app" / "naiwa_desktop.manifest"
        self.assertTrue(manifest.is_file(), "Missing Windows Per-Monitor V2 DPI manifest")
        raw = manifest.read_text(encoding="utf-8")
        # Must parse as valid XML and declare both legacy true/pm and Windows 10/11 PerMonitorV2
        ET.fromstring(raw)
        self.assertIn(">true/pm<", raw)
        self.assertIn("PerMonitorV2", raw)
        self.assertIn("longPathAware", raw)

        if os.name == "nt":
            import subprocess

            probe = (
                "from app import win_native_frame; "
                "mode = win_native_frame.enable_per_monitor_dpi_awareness(); "
                "queried = win_native_frame.query_process_dpi_awareness(); "
                "print(f'{mode}|{queried}')"
            )
            res = subprocess.run(
                [sys.executable, "-B", "-c", probe],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"DPI probe subprocess failed: {res.stderr}")
            parts = res.stdout.strip().splitlines()[-1].split("|")
            self.assertEqual(len(parts), 2, f"Unexpected DPI probe output: {res.stdout!r}")
            mode, queried = parts
            self.assertIn(mode, ("per_monitor_v2", "per_monitor"))
            self.assertEqual(queried, mode)

    def test_sdcpp_picker_and_bundle_license_notices(self) -> None:
        import types
        import build_desktop

        class _MultiPickerWindow(_FakeWindow):
            def __init__(self) -> None:
                super().__init__()
                self.last_dtype = None
                self.last_types: tuple[str, ...] = ()

            def create_file_dialog(self, dialog_type, allow_multiple: bool = False, file_types: tuple[str, ...] = ()):
                self.last_dtype = dialog_type
                self.last_types = tuple(file_types)
                return ("D:\\qwen-image-local\\sdcpp\\sd-cli.exe",)

        fake_webview = types.ModuleType("webview")
        fake_webview.OPEN_DIALOG = 10
        fake_webview.FOLDER_DIALOG = 20
        with tempfile.TemporaryDirectory() as tmp:
            api = desktop.DesktopWindowAPI(data_dir=Path(tmp))
            pwin = _MultiPickerWindow()
            api.attach(pwin)
            try:
                import webview as _real_webview  # noqa: F401
                picked_sd = api.pick_sdcpp_file()
                picked_dir = api.pick_folder()
            except ImportError:
                with mock.patch.dict(sys.modules, {"webview": fake_webview}):
                    picked_sd = api.pick_sdcpp_file()
                    picked_dir = api.pick_folder()
            self.assertEqual(picked_sd, "D:\\qwen-image-local\\sdcpp\\sd-cli.exe")
            self.assertEqual(picked_dir, "D:\\qwen-image-local\\sdcpp\\sd-cli.exe")

            # Verify _bundle_sdcpp_if_available + _write_license_notices
            fake_dist = Path(tmp) / "dist_app"
            fake_sd_src_dir = Path(tmp) / "sd_src"
            fake_sd_src_dir.mkdir(parents=True)
            fake_sd_exe = fake_sd_src_dir / "sd-cli.exe"
            fake_sd_exe.write_bytes(b"MZ-SD")
            if os.name != "nt":
                fake_sd_exe.chmod(0o755)
            (fake_sd_src_dir / "ggml-vulkan.dll").write_bytes(b"DLL")
            (fake_sd_src_dir / "libwebp.dll").write_bytes(b"DLL")
            (fake_sd_src_dir / "libsharpyuv.dll").write_bytes(b"DLL")
            (fake_sd_src_dir / "webm.dll").write_bytes(b"DLL")
            (fake_sd_src_dir / "unrelated_tool.dll").write_bytes(b"NO")
            with mock.patch.object(build_desktop, "DIST_APP_DIR", fake_dist):
                bundled = build_desktop._bundle_sdcpp_if_available(explicit_sdcpp=str(fake_sd_exe))
                self.assertTrue(bundled)
                self.assertTrue((fake_dist / "sdcpp" / "sd-cli.exe").is_file())
                for expected_dll in ("ggml-vulkan.dll", "libwebp.dll", "libsharpyuv.dll", "webm.dll"):
                    self.assertTrue((fake_dist / "sdcpp" / expected_dll).is_file(), f"Missing {expected_dll}")
                self.assertFalse((fake_dist / "sdcpp" / "unrelated_tool.dll").exists())
                build_desktop._write_license_notices(bundled_qil=True, bundled_sdcpp=True)
                notices = (fake_dist / "THIRD_PARTY_LICENSES.txt").read_text(encoding="utf-8")
                root_notices = (REPO_ROOT / "THIRD_PARTY_LICENSES.txt").read_text(encoding="utf-8").rstrip()
                self.assertTrue(notices.startswith(root_notices))
                self.assertIn("Mats2208/qwen-image-local", notices)
                self.assertIn("leejet/stable-diffusion.cpp", notices)
                self.assertIn("ggml", notices)
                self.assertTrue((fake_dist / "LICENSE").is_file())
                self.assertIn("GNU AFFERO GENERAL PUBLIC LICENSE", (fake_dist / "LICENSE").read_text(encoding="utf-8")[:400])

    def test_dotenv_edge_cases_and_port_resolution(self) -> None:
        import io
        import start as launcher

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "edge.env"
            env_path.write_text(
                'ESC_KEY="say \\"hi\\"\\\\end"\n'
                "TAB_COMMENT=abc\t# trailing comment\n"
                "export\tEXP_TAB=ok\n"
                "WIN_PATH=\"C:\\qwen-image-local\\qil.exe\"\n"
                "KEEP_HASH=abc#def\n"
                "NAIWA_SECRET_TEST=should_skip\n",
                encoding="utf-8",
            )
            utf16_path = Path(tmp) / "utf16.env"
            utf16_path.write_text("UTF16_OK=奶蛙16\n", encoding="utf-16")
            bad_path = Path(tmp) / "bad.env"
            bad_path.write_bytes(b"BAD=\xff\xfe\x80\x81\n")

            with mock.patch.dict(os.environ, {}, clear=True):
                launcher.load_dotenv(env_path, allowed_keys={"ESC_KEY", "TAB_COMMENT", "EXP_TAB", "WIN_PATH", "KEEP_HASH"})
                self.assertEqual(os.environ["ESC_KEY"], 'say "hi"\\end')
                self.assertEqual(os.environ["TAB_COMMENT"], "abc")
                self.assertEqual(os.environ["EXP_TAB"], "ok")
                self.assertEqual(os.environ["WIN_PATH"], r"C:\qwen-image-local\qil.exe")
                self.assertEqual(os.environ["KEEP_HASH"], "abc#def")
                self.assertNotIn("NAIWA_SECRET_TEST", os.environ)

                launcher.load_dotenv(utf16_path)
                self.assertEqual(os.environ["UTF16_OK"], "奶蛙16")

                err_buf = io.StringIO()
                with mock.patch.object(sys, "stderr", err_buf):
                    launcher.load_dotenv(bad_path)
                self.assertIn("bad.env", err_buf.getvalue())

                # Port precedence: CLI > NAIWA_PORT > default
                self.assertEqual(launcher.resolve_port(None, default_port=8765), 8765)
                os.environ["NAIWA_PORT"] = "19123"
                self.assertEqual(launcher.resolve_port(None, default_port=8765), 19123)
                self.assertEqual(launcher.resolve_port(9999, default_port=8765), 9999)
                os.environ["NAIWA_PORT"] = "not-a-port"
                with self.assertRaises(ValueError):
                    launcher.resolve_port(None, default_port=8765)
                os.environ["NAIWA_PORT"] = "70000"
                with self.assertRaises(ValueError):
                    launcher.resolve_port(None, default_port=8765)

    def test_win_native_frame_safety_helpers(self) -> None:
        # _invoke_on_ui_thread must NEVER fall back to caller thread when Invoke raises or form is disposed
        called: list[str] = []

        class _DisposedForm:
            IsDisposed = True
            Disposing = False
            InvokeRequired = True

            def Invoke(self, _action):
                raise AssertionError("Invoke should not be called on disposed form")

        class _FailingInvokeForm:
            IsDisposed = False
            Disposing = False
            InvokeRequired = True

            def Invoke(self, _action):
                raise RuntimeError("boom")

        self.assertFalse(win_native_frame._invoke_on_ui_thread(_DisposedForm(), lambda: called.append("disposed")))
        self.assertFalse(win_native_frame._invoke_on_ui_thread(_FailingInvokeForm(), lambda: called.append("failed")))
        self.assertEqual(called, [])

        # Strict 32-bit MAKELPARAM packing for negative multi-monitor coordinates
        lp = win_native_frame._pack_lparam(-50, -100)
        self.assertEqual(lp, 0xFF9CFFCE)

        # Win7/8/8.1 metric fallback when GetDpiForWindow / GetSystemMetricsForDpi are absent
        class _LegacyUser32:
            def GetSystemMetrics(self, idx: int) -> int:
                return {32: 4, 33: 4, 92: 4}[idx]

        self.assertEqual(win_native_frame._get_resize_frame_metrics(_LegacyUser32(), 1), (8, 8))

    def test_desktop_fatal_error_reporting_and_nonblocking_shutdown(self) -> None:
        import types

        with tempfile.TemporaryDirectory() as tmp:
            dd = Path(tmp) / "data"
            fake_windll = mock.MagicMock()
            with (
                mock.patch.object(desktop, "is_frozen", return_value=True),
                mock.patch.object(sys, "stderr", None),
                mock.patch("ctypes.windll", fake_windll, create=True),
            ):
                desktop._report_fatal_error("port busy", title="Err", data_dir=dd)
            log_text = (dd / "desktop_error.log").read_text(encoding="utf-8")
            self.assertIn("port busy", log_text)
            if os.name == "nt":
                fake_windll.user32.MessageBoxW.assert_called_once()

            # Explicit busy --port returns 1 instead of crashing unhandled
            app_root = Path(tmp) / "app"
            app_root.mkdir()
            fake_webview = types.ModuleType("webview")
            fake_webview.settings = {}
            with (
                mock.patch.dict(sys.modules, {"webview": fake_webview}),
                mock.patch.object(desktop, "get_resource_root", return_value=app_root),
                mock.patch.object(desktop, "get_app_dir", return_value=app_root),
                mock.patch.object(desktop, "get_default_data_dir", return_value=dd),
                mock.patch.object(desktop, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(desktop, "_create_desktop_server", side_effect=OSError("in use")),
                mock.patch.object(desktop, "_report_fatal_error") as mock_rep,
            ):
                rc = desktop.main(["--port", "18765"])
            self.assertEqual(rc, 1)
            mock_rep.assert_called_once()

            # Early serve_forever crash does not hang shutdown()
            closed: list[bool] = []

            class _FailingServer:
                server_address = ("127.0.0.1", 18777)

                def serve_forever(self) -> None:
                    raise RuntimeError("serve boom")

                def shutdown_workers(self, timeout: float = 3.0) -> None:
                    return None

                def shutdown(self) -> None:
                    raise AssertionError("shutdown must not be called on dead server thread")

                def server_close(self) -> None:
                    closed.append(True)

            with (
                mock.patch.dict(sys.modules, {"webview": fake_webview}),
                mock.patch.object(desktop, "get_resource_root", return_value=app_root),
                mock.patch.object(desktop, "get_app_dir", return_value=app_root),
                mock.patch.object(desktop, "get_default_data_dir", return_value=dd),
                mock.patch.object(desktop, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(desktop, "_create_desktop_server", return_value=_FailingServer()),
                mock.patch.object(desktop, "_report_fatal_error") as mock_rep2,
            ):
                rc2 = desktop.main([])
            self.assertEqual(rc2, 1)
            self.assertEqual(closed, [True])
            mock_rep2.assert_called_once()

    def test_build_explicit_paths_reject_invalid_and_zip_creates_parent(self) -> None:
        import build_desktop

        with tempfile.TemporaryDirectory() as tmp:
            missing_qil = Path(tmp) / "missing" / "qil.exe"
            missing_sd = Path(tmp) / "missing" / "sd-cli.exe"
            with self.assertRaises(FileNotFoundError):
                build_desktop._bundle_qil_if_available(explicit_qil=str(missing_qil))
            with self.assertRaises(FileNotFoundError):
                build_desktop._bundle_sdcpp_if_available(explicit_sdcpp=str(missing_sd))

            fake_dist = Path(tmp) / "dist_app"
            fake_dist.mkdir()
            (fake_dist / "a.txt").write_text("ok", encoding="utf-8")
            fake_zip = Path(tmp) / "nested_out" / "portable.zip"
            with (
                mock.patch.object(build_desktop, "DIST_APP_DIR", fake_dist),
                mock.patch.object(build_desktop, "PORTABLE_ZIP", fake_zip),
            ):
                out = build_desktop.create_portable_zip()
            self.assertEqual(out, fake_zip)
            self.assertTrue(fake_zip.is_file())
            sha_file = Path(f"{fake_zip}.sha256")
            self.assertTrue(sha_file.is_file())
            sha_text = sha_file.read_text(encoding="utf-8")
            self.assertRegex(sha_text, r"^[0-9a-f]{64}  portable\.zip\n$")
        from app import APP_VERSION

        self.assertEqual(build_desktop.PORTABLE_ZIP.name, f"NaiwaStudio-v{APP_VERSION}-Windows-Portable.zip")

    def test_fetch_thirdparty_binaries_mocked_and_open_release_page_guard(self) -> None:
        import hashlib
        import io
        import zipfile
        import build_desktop
        import desktop

        def _make_zip_bytes(arcname: str, payload: bytes = b"MZfake") -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr(arcname, payload)
            return buf.getvalue()

        qil_bytes = _make_zip_bytes("qil-pkg/qil.exe", b"MZqil")
        sd_bytes = _make_zip_bytes("sd-pkg/sd-cli.exe", b"MZsd")

        class _FakeResp:
            def __init__(self, data: bytes) -> None:
                self._data = data

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def raise_for_status(self) -> None:
                return None

            def iter_content(self, chunk_size: int = 65536):
                yield self._data

        def _fake_get(url: str, stream: bool = True, timeout: int = 60) -> _FakeResp:
            return _FakeResp(qil_bytes if "qil" in url else sd_bytes)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tp"
            with (
                mock.patch.object(build_desktop, "QIL_RELEASE_ZIP_BYTES", len(qil_bytes)),
                mock.patch.object(build_desktop, "SDCPP_WIN_VULKAN_ZIP_BYTES", len(sd_bytes)),
                mock.patch.object(build_desktop.requests, "get", side_effect=_fake_get),
            ):
                qil_exe, sd_exe = build_desktop.fetch_thirdparty_binaries(root)
            self.assertTrue(qil_exe.is_file())
            self.assertEqual(qil_exe.name.lower(), "qil.exe")
            self.assertTrue(sd_exe.is_file())
            self.assertEqual(sd_exe.name.lower(), "sd-cli.exe")

            # Byte mismatch must raise ValueError
            with (
                mock.patch.object(build_desktop, "QIL_RELEASE_ZIP_BYTES", len(qil_bytes) + 1),
                mock.patch.object(build_desktop.requests, "get", side_effect=_fake_get),
                self.assertRaises(ValueError),
            ):
                build_desktop.fetch_thirdparty_binaries(Path(tmp) / "tp_bad")

            # open_release_page only allows official release URLs
            api = desktop.DesktopWindowAPI(Path(tmp))
            with mock.patch("desktop.webbrowser.open", return_value=True) as m_open:
                self.assertFalse(api.open_release_page("https://evil.example/x"))
                m_open.assert_not_called()
                self.assertTrue(api.open_release_page("https://github.com/Fu-Jumping/naiwa-studio/releases/tag/v0.1.1"))
                m_open.assert_called_once()
            self.assertEqual(len(hashlib.sha256(qil_bytes).hexdigest()), 64)

    def test_stage_runtime_assets_excludes_readme_only_media(self) -> None:
        import json
        import re
        import build_desktop

        with tempfile.TemporaryDirectory() as tmp:
            staged = build_desktop._stage_runtime_assets(REPO_ROOT, Path(tmp) / "runtime_assets")

            # Every preset-referenced image and runtime demo seed showcase image must be present
            for preset_name, key, fields in (
                ("variants.json", "variants", ("sheet_path", "thumb_path", "sample_image")),
                ("styles.json", "styles", ("board_path", "sample_image")),
            ):
                data = json.loads((REPO_ROOT / "presets" / preset_name).read_text(encoding="utf-8"))
                for item in data[key]:
                    for field in fields:
                        rel = str(item.get(field) or "").replace("\\", "/")
                        self.assertTrue(rel.startswith("assets/"))
                        self.assertTrue((staged / rel[len("assets/") :]).is_file(), f"Missing runtime asset: {rel}")

            storage_refs = set(
                re.findall(r"assets/showcase/[A-Za-z0-9_.-]+", (REPO_ROOT / "app" / "storage.py").read_text(encoding="utf-8"))
            )
            for rel in storage_refs:
                self.assertTrue((staged / rel[len("assets/") :]).is_file(), f"Missing storage demo asset: {rel}")

            # README-only banners, badges, UI screenshots, icon, and extra showcase PNGs must be excluded
            for excluded in (
                "badges",
                "hero-banner.png",
                "ui-preview-main.png",
                "ui-preview-result.png",
                "ui-preview-caption.png",
                "naiwa_studio.ico",
                "showcase/clay_nap_naifen.png",
                "showcase/riso_cafe_naiwa.png",
                "showcase/shuimo_sunglasses_xiaonaiwa.png",
            ):
                self.assertFalse((staged / excluded).exists(), f"Should exclude README-only asset: {excluded}")

    def test_video_presets_and_lgpl_ffmpeg_not_bundled(self) -> None:
        import json
        import build_desktop

        video_preset_path = REPO_ROOT / "presets" / "video_models.json"
        self.assertTrue(video_preset_path.is_file(), "Missing presets/video_models.json")
        vdata = json.loads(video_preset_path.read_text(encoding="utf-8"))
        self.assertEqual(vdata.get("schema_version"), "2.0")
        self.assertEqual(len(vdata.get("providers") or []), 4)
        self.assertEqual(len(vdata.get("motion_presets") or []), 8)

        with tempfile.TemporaryDirectory() as tmp:
            fake_dist = Path(tmp) / "dist_app"
            with mock.patch.object(build_desktop, "DIST_APP_DIR", fake_dist):
                build_desktop._write_license_notices(bundled_qil=True, bundled_sdcpp=True)
            notices = (fake_dist / "THIRD_PARTY_LICENSES.txt").read_text(encoding="utf-8")
            self.assertIn("BtbN/FFmpeg-Builds", notices)
            self.assertIn("LGPL-2.1-or-later", notices)
            footer_marker = "Optional Binaries Included in This Windows Portable Build"
            self.assertIn(footer_marker, notices)
            footer = notices.split(footer_marker, 1)[1]
            self.assertNotIn("ffmpeg", footer.lower())

        build_src = (REPO_ROOT / "build_desktop.py").read_text(encoding="utf-8")
        self.assertRegex(build_src, r"""REPO_ROOT\s*/\s*['"]presets['"]""")
        self.assertNotIn('DIST_APP_DIR / "ffmpeg"', build_src)
        self.assertNotIn("ffmpeg.exe", build_src)

        # Verify exact 44 models across 4 providers (16/14/12/2)
        counts = {str(p["id"]): len(p.get("models") or []) for p in vdata.get("providers") or []}
        self.assertEqual(
            counts,
            {
                "dashscope_wan": 16,
                "minimax_video": 14,
                "volc_seedance": 12,
                "openai_video": 2,
            },
        )
        self.assertEqual(sum(counts.values()), 44)

        # Verify start.load_dotenv loads all cloud video & FFmpeg env vars
        import start as launcher
        from app import video_transcoder

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env_file = tmp_path / "video.env"
            env_file.write_text(
                "NAIWA_VIDEO_PROVIDER=minimax_video\n"
                "NAIWA_VIDEO_API_BASE=https://api.minimaxi.com\n"
                "NAIWA_VIDEO_API_KEY=sk-test-video-key-1234\n"
                "NAIWA_VIDEO_MODEL=MiniMax-H3-Lite\n"
                f"NAIWA_FFMPEG_PATH={tmp_path / 'ffmpeg.exe'}\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                launcher.load_dotenv(env_file)
                self.assertEqual(os.environ.get("NAIWA_VIDEO_PROVIDER"), "minimax_video")
                self.assertEqual(os.environ.get("NAIWA_VIDEO_API_BASE"), "https://api.minimaxi.com")
                self.assertEqual(os.environ.get("NAIWA_VIDEO_API_KEY"), "sk-test-video-key-1234")
                self.assertEqual(os.environ.get("NAIWA_VIDEO_MODEL"), "MiniMax-H3-Lite")
                self.assertEqual(os.environ.get("NAIWA_FFMPEG_PATH"), str(tmp_path / "ffmpeg.exe"))

            # Verify find_ffmpeg_executable() locates <data_dir>/tools/ffmpeg/ffmpeg.exe in frozen std & portable modes
            meipass = tmp_path / "_internal"
            exe_dir = tmp_path / "dist_app"
            local_app = tmp_path / "LocalAppData"
            meipass.mkdir()
            exe_dir.mkdir()
            local_app.mkdir()
            fake_exe = exe_dir / "NaiwaStudio.exe"
            fake_exe.write_bytes(b"")

            std_ff = local_app / "NaiwaStudio" / "studio_data" / "tools" / "ffmpeg" / "ffmpeg.exe"
            std_ff.parent.mkdir(parents=True)
            std_ff.write_bytes(b"MZ-STD")
            port_ff = exe_dir / "studio_data" / "tools" / "ffmpeg" / "ffmpeg.exe"
            port_ff.parent.mkdir(parents=True)
            port_ff.write_bytes(b"MZ-PORT")
            if os.name != "nt":
                std_ff.chmod(0o755)
                port_ff.chmod(0o755)

            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "_MEIPASS", str(meipass), create=True),
                mock.patch.object(sys, "executable", str(fake_exe)),
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(local_app)}, clear=False),
                mock.patch.object(video_transcoder.shutil, "which", return_value=None),
            ):
                os.environ.pop("NAIWA_DATA_DIR", None)
                os.environ.pop("NAIWA_FFMPEG_PATH", None)
                self.assertEqual(video_transcoder.find_ffmpeg_executable(), std_ff.resolve())
                (exe_dir / "portable.flag").write_text("", encoding="utf-8")
                self.assertEqual(video_transcoder.find_ffmpeg_executable(), port_ff.resolve())

        # Verify app/video_transcoder.py sets CREATE_NO_WINDOW on Windows subprocesses
        transcoder_src = (REPO_ROOT / "app" / "video_transcoder.py").read_text(encoding="utf-8")
        self.assertIn("CREATE_NO_WINDOW", transcoder_src)
        self.assertIn("creationflags=_creation_flags()", transcoder_src)
        with mock.patch.object(video_transcoder.os, "name", "nt"):
            self.assertNotEqual(video_transcoder._creation_flags(), 0)
            self.assertEqual(
                video_transcoder._creation_flags(),
                int(getattr(video_transcoder.subprocess, "CREATE_NO_WINDOW", 0x08000000)),
            )

    def test_desktop_pick_ffmpeg_file(self) -> None:
        import desktop

        with tempfile.TemporaryDirectory() as tmp:
            api = desktop.DesktopWindowAPI(data_dir=Path(tmp))
            with mock.patch.object(api, "_pick_single_file", return_value=r"D:\tools\ffmpeg\ffmpeg.exe") as m_pick:
                picked = api.pick_ffmpeg_file()
        self.assertEqual(picked, r"D:\tools\ffmpeg\ffmpeg.exe")
        m_pick.assert_called_once()
        kw = m_pick.call_args.kwargs
        self.assertIn("file_types", kw)
        if os.name == "nt":
            self.assertTrue(any("*.exe" in ft for ft in kw["file_types"]))

    def test_desktop_pick_lora_file(self) -> None:
        import desktop

        with tempfile.TemporaryDirectory() as tmp:
            api = desktop.DesktopWindowAPI(data_dir=Path(tmp))
            with mock.patch.object(api, "_pick_single_file", return_value=r"D:\models\naiwa_char.safetensors") as m_pick:
                picked = api.pick_lora_file()
        self.assertEqual(picked, r"D:\models\naiwa_char.safetensors")
        m_pick.assert_called_once()
        kw = m_pick.call_args.kwargs
        self.assertIn("file_types", kw)
        self.assertTrue(any("*.safetensors" in ft for ft in kw["file_types"]))

    def test_quit_confirmation_blocks_and_allows_close_and_closing_event(self) -> None:
        from app.process_registry import get_global_process_registry

        registry = get_global_process_registry()
        self.addCleanup(registry.reset_for_testing)

        class _FakeProc:
            def __init__(self, alive: bool = True) -> None:
                self._alive = alive

            def poll(self):
                return None if self._alive else 0

        class _FakeServerSummary:
            def __init__(self, summary: dict) -> None:
                self._summary = summary
                self.shutdown_calls = 0

            def get_active_tasks_summary(self) -> dict:
                return dict(self._summary)

            def shutdown_workers(self, timeout: float = 3.0) -> None:
                self.shutdown_calls += 1

        # 1. Server-level summary + module-level _confirm_quit_cb monkeypatch: cancel blocks both close() and handle_closing()
        registry.reset_for_testing()
        srv = _FakeServerSummary({"video": 2, "videoSubmitting": 1, "image": 1, "transcode": 0, "setup": 1})
        prompts: list[dict] = []
        with tempfile.TemporaryDirectory() as tmp:
            api = desktop.DesktopWindowAPI(data_dir=Path(tmp), server=srv, persist_grace_sec=0.0)
            win = _FakeWindow()
            api.attach(win)

            tasks = api.get_active_tasks()
            self.assertTrue(tasks["hasActive"])
            self.assertEqual(tasks["total"], 4)
            self.assertEqual(tasks["video"], 2)
            self.assertEqual(tasks["videoSubmitting"], 1)
            self.assertIn("当前有 4 项生成/处理任务正在进行中，直接退出可能中断保存", tasks["message"])

            with mock.patch.object(desktop, "_confirm_quit_cb", side_effect=lambda s: prompts.append(s) or False):
                self.assertFalse(api.close())
                self.assertFalse(win.destroyed)
                self.assertIs(api.handle_closing(), False)
            self.assertEqual(len(prompts), 2)
            self.assertEqual(srv.shutdown_calls, 0)
            self.assertFalse(registry.is_sealed())

            # Callback exception fails safe
            with mock.patch.object(desktop, "_confirm_quit_cb", side_effect=RuntimeError("dialog boom")):
                self.assertFalse(api.close())
                self.assertFalse(win.destroyed)
            self.assertEqual(srv.shutdown_calls, 0)
            self.assertFalse(registry.is_sealed())

            # Allow close via callback: destroys window, shuts down, seals registry, and suppresses duplicate closing prompt
            prompts.clear()
            with mock.patch.object(desktop, "_confirm_quit_cb", side_effect=lambda s: prompts.append(s) or True):
                self.assertTrue(api.close())
                self.assertTrue(win.destroyed)
                # Simulate WinForms destroy_window -> on_closing firing right after close()
                self.assertIs(api.handle_closing(), True)
            self.assertEqual(len(prompts), 1)
            self.assertEqual(srv.shutdown_calls, 1)
            self.assertTrue(registry.is_sealed())

        # 2. Direct handle_closing() (Alt+F4 path) with instance-injected confirm_quit_cb
        registry.reset_for_testing()
        srv2 = _FakeServerSummary({"video": 1, "videoSubmitting": 0})
        seen_direct: list[dict] = []
        with tempfile.TemporaryDirectory() as tmp:
            api2 = desktop.DesktopWindowAPI(
                data_dir=Path(tmp),
                server=srv2,
                confirm_quit_cb=lambda s: seen_direct.append(s) or True,
                persist_grace_sec=0.0,
            )
            api2.attach(_FakeWindow())
            self.assertIs(api2.handle_closing(), True)
            self.assertEqual(len(seen_direct), 1)
            self.assertEqual(srv2.shutdown_calls, 1)
            self.assertTrue(registry.is_sealed())

        # 3. Fallback sources: video_jobs.get_active_tasks_summary / jobs.list_active_jobs / setup_runner / _preview_procs / storage
        class _FallbackServer:
            def __init__(self) -> None:
                self.video_jobs = mock.Mock()
                self.video_jobs.get_active_tasks_summary.return_value = {"video": 1, "video_submitting": 1}
                self.jobs = mock.Mock()
                self.jobs.get_active_tasks_summary = None
                self.jobs.list_active_jobs.return_value = [{"id": "img-1", "status": "running"}]
                self.setup_runner = mock.Mock()
                self.setup_runner.get_status.return_value = {"running": True}
                self._preview_lock = mock.MagicMock()
                self._preview_lock.__enter__ = lambda _s: None
                self._preview_lock.__exit__ = lambda *_a: False
                self._preview_procs = {_FakeProc(alive=True), _FakeProc(alive=False)}
                self.storage = mock.Mock()
                self.storage.get_active_tasks_summary.return_value = {"transcode": 1}

        registry.reset_for_testing()
        fb_tasks = desktop._query_active_tasks_summary(_FallbackServer())
        self.assertTrue(fb_tasks["hasActive"])
        self.assertEqual(fb_tasks["video"], 1)
        self.assertEqual(fb_tasks["videoSubmitting"], 1)
        self.assertEqual(fb_tasks["image"], 1)
        self.assertEqual(fb_tasks["transcode"], 1)
        self.assertEqual(fb_tasks["setup"], 1)
        self.assertEqual(fb_tasks["total"], 4)

        # 4. Fallback via video_jobs.list_active_jobs distinguishes unpersisted submitting job
        class _ListOnlyVideoServer:
            def __init__(self) -> None:
                self.video_jobs = mock.Mock()
                self.video_jobs.get_active_tasks_summary = None
                self.video_jobs.list_active_jobs.return_value = [
                    {"id": "v1", "status": "running", "remoteTaskId": ""},
                    {"id": "v2", "status": "running", "remoteTaskId": "task-999"},
                ]
                self.jobs = None
                self.setup_runner = None
                self.storage = None

        lv_tasks = desktop._query_active_tasks_summary(_ListOnlyVideoServer())
        self.assertEqual(lv_tasks["video"], 2)
        self.assertEqual(lv_tasks["videoSubmitting"], 1)

        # 5. Idle server skips confirmation callback and exits cleanly
        registry.reset_for_testing()
        idle_srv = _FakeServerSummary({"total": 0})
        idle_prompts: list[dict] = []
        with tempfile.TemporaryDirectory() as tmp:
            idle_api = desktop.DesktopWindowAPI(
                data_dir=Path(tmp),
                server=idle_srv,
                confirm_quit_cb=lambda s: idle_prompts.append(s) or False,
                persist_grace_sec=0.0,
            )
            idle_win = _FakeWindow()
            idle_api.attach(idle_win)
            self.assertTrue(idle_api.close())
            self.assertTrue(idle_win.destroyed)
            self.assertEqual(idle_prompts, [])
            self.assertEqual(idle_srv.shutdown_calls, 1)
            self.assertTrue(registry.is_sealed())

    def test_graceful_shutdown_waits_for_inflight_post_then_seals_registry(self) -> None:
        import threading
        import time
        import types
        from app.process_registry import get_global_process_registry

        registry = get_global_process_registry()
        self.addCleanup(registry.reset_for_testing)

        # 1. In-flight POST persists remoteTaskId inside grace window before shutdown_workers() runs
        registry.reset_for_testing()
        state = {"remote_id": "", "shutdown_saw_remote_id": None}

        class _InflightServer:
            def get_active_tasks_summary(self) -> dict:
                return {
                    "video": 1,
                    "videoSubmitting": 0 if state["remote_id"] else 1,
                }

            def shutdown_workers(self, timeout: float = 3.0) -> None:
                state["shutdown_saw_remote_id"] = state["remote_id"]

        def _finish_post_soon() -> None:
            time.sleep(0.12)
            state["remote_id"] = "remote_task_abc"

        worker = threading.Thread(target=_finish_post_soon, daemon=True)
        worker.start()
        with tempfile.TemporaryDirectory() as tmp:
            api = desktop.DesktopWindowAPI(
                data_dir=Path(tmp),
                server=_InflightServer(),
                confirm_quit_cb=lambda _s: True,
                persist_grace_sec=1.0,
            )
            win = _FakeWindow()
            api.attach(win)
            self.assertTrue(api.close())
            worker.join(timeout=1.0)
        self.assertEqual(state["shutdown_saw_remote_id"], "remote_task_abc")
        self.assertTrue(registry.is_sealed())

        # Sealed registry must reject subsequent subprocess registrations and terminate them
        fake_sub = mock.Mock()
        fake_sub.pid = 999999
        fake_sub.poll.return_value = 0
        fake_sub.stdin = None
        fake_sub.stdout = None
        fake_sub.stderr = None
        self.assertFalse(registry.register(fake_sub, kind="setup", job_id="late"))

        # 2. Bounded grace wait when videoSubmitting never clears
        registry.reset_for_testing()
        stuck_calls: list[float] = []

        class _StuckServer:
            def get_active_tasks_summary(self) -> dict:
                return {"video": 1, "videoSubmitting": 1}

            def shutdown_workers(self, timeout: float = 3.0) -> None:
                stuck_calls.append(time.monotonic())

        t0 = time.monotonic()
        desktop._graceful_shutdown_server(_StuckServer(), timeout=1.0, persist_grace_sec=0.12)
        self.assertEqual(len(stuck_calls), 1)
        self.assertGreaterEqual(stuck_calls[0] - t0, 0.1)
        self.assertTrue(registry.is_sealed())

        # 3. desktop.main() wires window.events.closing and seals registry even when webview.start() raises
        registry.reset_for_testing()

        class _FakeEvent:
            def __init__(self) -> None:
                self.handlers: list = []

            def __iadd__(self, fn):
                self.handlers.append(fn)
                return self

        class _FakeEvents:
            def __init__(self) -> None:
                self.closing = _FakeEvent()
                self.before_show = _FakeEvent()
                self.shown = _FakeEvent()

        class _HookedWindow(_FakeWindow):
            def __init__(self) -> None:
                super().__init__()
                self.events = _FakeEvents()

        created_windows: list[_HookedWindow] = []
        fake_webview = types.ModuleType("webview")
        fake_webview.settings = {}

        def _fake_create_window(**_kw):
            w = _HookedWindow()
            created_windows.append(w)
            return w

        def _fake_start(**_kw):
            raise RuntimeError("ui crash")

        fake_webview.create_window = _fake_create_window
        fake_webview.start = _fake_start

        class _AliveServer:
            server_address = ("127.0.0.1", 18788)

            def __init__(self) -> None:
                self._stop = threading.Event()
                self.shutdown_workers_calls = 0

            def serve_forever(self) -> None:
                self._stop.wait(timeout=2.0)

            def shutdown(self) -> None:
                self._stop.set()

            def shutdown_workers(self, timeout: float = 3.0) -> None:
                self.shutdown_workers_calls += 1

            def server_close(self) -> None:
                self._stop.set()

        live_srv = _AliveServer()
        with tempfile.TemporaryDirectory() as tmp:
            app_root = Path(tmp) / "app"
            dd = Path(tmp) / "data"
            app_root.mkdir()
            with (
                mock.patch.dict(sys.modules, {"webview": fake_webview}),
                mock.patch.object(desktop, "get_resource_root", return_value=app_root),
                mock.patch.object(desktop, "get_app_dir", return_value=app_root),
                mock.patch.object(desktop, "get_default_data_dir", return_value=dd),
                mock.patch.object(desktop, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(desktop, "_create_desktop_server", return_value=live_srv),
                mock.patch.object(desktop, "_report_fatal_error"),
            ):
                rc = desktop.main([])
        self.assertEqual(rc, 1)
        self.assertEqual(len(created_windows), 1)
        self.assertEqual(len(created_windows[0].events.closing.handlers), 1)
        self.assertEqual(live_srv.shutdown_workers_calls, 1)
        self.assertTrue(registry.is_sealed())

    def test_build_desktop_pyinstaller_includes_new_modules(self) -> None:
        import importlib
        import build_desktop

        # Both new modules must be cleanly importable
        for mod_name in ("app.process_registry", "app.cloud_image_profiles"):
            self.assertIsNotNone(importlib.import_module(mod_name))

        captured_cmds: list[list[str]] = []

        with tempfile.TemporaryDirectory() as tmp:
            fake_dist = Path(tmp) / "dist_app"
            fake_dist.mkdir()
            (fake_dist / "NaiwaStudio.exe").write_bytes(b"MZ-MOCK")
            fake_ico = Path(tmp) / "icon.ico"
            fake_ico.write_bytes(b"ICO")
            fake_assets = Path(tmp) / "runtime_assets"
            fake_assets.mkdir()

            def _fake_run(cmd, cwd=None, check=False):
                captured_cmds.append(list(cmd))

            with (
                mock.patch.object(build_desktop, "DIST_APP_DIR", fake_dist),
                mock.patch.object(build_desktop, "ensure_app_icon", return_value=fake_ico),
                mock.patch.object(build_desktop, "_stage_runtime_assets", return_value=fake_assets),
                mock.patch.object(build_desktop, "_bundle_qil_if_available", return_value=False),
                mock.patch.object(build_desktop, "_bundle_sdcpp_if_available", return_value=False),
                mock.patch.object(build_desktop, "_write_license_notices"),
                mock.patch.object(build_desktop.subprocess, "run", side_effect=_fake_run),
            ):
                exe = build_desktop.build_exe(no_bundle_qil=True, no_bundle_sdcpp=True)

            self.assertEqual(exe, fake_dist / "NaiwaStudio.exe")
            self.assertEqual(len(captured_cmds), 1)
            cmd = captured_cmds[0]
            hidden_pairs = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--hidden-import" and i + 1 < len(cmd)]
            for required_mod in (
                "start",
                "app.process_registry",
                "app.cloud_image_profiles",
                "socks",
                "urllib3.contrib.socks",
                "truststore",
                "brotli",
                "zstandard",
            ):
                self.assertIn(required_mod, hidden_pairs, f"Missing --hidden-import {required_mod}: {hidden_pairs}")

    def test_concurrent_handle_closing_and_close_single_flight(self) -> None:
        import threading
        from app.process_registry import get_global_process_registry

        registry = get_global_process_registry()
        self.addCleanup(registry.reset_for_testing)

        class _LocalFakeWindow:
            def __init__(self) -> None:
                self.destroyed = False

            def destroy(self) -> None:
                self.destroyed = True

        class _LocalFakeServer:
            def __init__(self, summary: dict) -> None:
                self._summary = summary
                self.shutdown_calls = 0

            def get_active_tasks_summary(self) -> dict:
                return dict(self._summary)

            def shutdown_workers(self, timeout: float = 3.0) -> None:
                self.shutdown_calls += 1

        for choice in (False, True):
            with self.subTest(choice=choice):
                registry.reset_for_testing()
                dialog_calls: list[str] = []
                dialog_entered = threading.Event()
                release_dialog = threading.Event()

                def _confirm(_summary: dict) -> bool:
                    dialog_calls.append(threading.current_thread().name)
                    dialog_entered.set()
                    release_dialog.wait(timeout=10.0)
                    return choice

                srv = _LocalFakeServer({"video": 1})
                with tempfile.TemporaryDirectory() as tmp:
                    api = desktop.DesktopWindowAPI(
                        data_dir=Path(tmp),
                        server=srv,
                        confirm_quit_cb=_confirm,
                        persist_grace_sec=0.0,
                    )
                    win = _LocalFakeWindow()
                    api.attach(win)
                    results: dict[str, bool] = {}

                    t1 = threading.Thread(target=lambda: results.__setitem__("closing", api.handle_closing()), name="closing-event")
                    t2 = threading.Thread(target=lambda: results.__setitem__("close", api.close()), name="api-close")
                    t1.start()
                    self.assertTrue(dialog_entered.wait(timeout=10.0))
                    t2.start()
                    release_dialog.set()
                    t1.join(timeout=10.0)
                    t2.join(timeout=10.0)
                    self.assertFalse(t1.is_alive(), "closing-event thread did not finish")
                    self.assertFalse(t2.is_alive(), "api-close thread did not finish")

                    self.assertEqual(len(dialog_calls), 1, f"Expected 1 dialog, got {dialog_calls}")
                    self.assertEqual(results["closing"], choice)
                    self.assertEqual(results["close"], choice)
                    self.assertEqual(win.destroyed, choice)
                    self.assertEqual(srv.shutdown_calls, 1 if choice else 0)

    def test_up06_single_instance_lock_same_dir_vs_different_dirs(self) -> None:
        import types

        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            d1 = Path(tmp1) / "data"
            d2 = Path(tmp2) / "data"
            d1.mkdir()
            d2.mkdir()

            # Different data_dirs acquire concurrently without blocking
            lock1 = desktop._SingleInstanceLock(d1)
            lock2 = desktop._SingleInstanceLock(d2)
            self.assertTrue(lock1.acquire())
            try:
                self.assertTrue(lock2.acquire())
                try:
                    # Same data_dir (including case difference on Windows) is rejected while held
                    d1_dup = Path(str(d1).upper()) if os.name == "nt" else d1
                    lock1_dup = desktop._SingleInstanceLock(d1_dup)
                    self.assertFalse(lock1_dup.acquire())

                    # desktop.main() notifies existing instance and exits 0 without starting a server
                    fake_webview = types.ModuleType("webview")
                    fake_webview.settings = {}
                    with (
                        mock.patch.dict(sys.modules, {"webview": fake_webview}),
                        mock.patch.object(desktop, "get_resource_root", return_value=REPO_ROOT),
                        mock.patch.object(desktop, "get_app_dir", return_value=REPO_ROOT),
                        mock.patch.object(desktop, "get_default_data_dir", return_value=d1),
                        mock.patch.object(desktop, "get_dotenv_candidates", return_value=[]),
                        mock.patch.object(desktop, "_notify_already_running") as m_notify,
                        mock.patch.object(desktop, "_create_desktop_server") as m_srv,
                    ):
                        rc = desktop.main([])
                    self.assertEqual(rc, 0)
                    m_notify.assert_called_once()
                    m_srv.assert_not_called()
                finally:
                    lock2.release()
            finally:
                lock1.release()

            # Re-acquiring after release succeeds cleanly
            lock1_re = desktop._SingleInstanceLock(d1)
            self.assertTrue(lock1_re.acquire())
            lock1_re.release()

        # _notify_already_running skips MessageBox when existing window is found & activated
        with (
            mock.patch.object(desktop, "_activate_existing_window", return_value=True),
            mock.patch("ctypes.windll.user32.MessageBoxW") if os.name == "nt" else mock.MagicMock() as m_box,
        ):
            desktop._notify_already_running()
            if os.name == "nt":
                m_box.assert_not_called()

    def test_up55_confirm_quit_owner_hwnd_destroy_guard_and_ui_thread_maximize(self) -> None:
        import threading
        from app.process_registry import get_global_process_registry

        registry = get_global_process_registry()
        self.addCleanup(registry.reset_for_testing)
        registry.reset_for_testing()

        # 1. query_native_maximized marshals form.Handle + IsZoomed onto UI thread
        class _FakeHandle:
            def __init__(self, val: int) -> None:
                self._val = val

            def ToInt64(self) -> int:
                return self._val

        class _FakeForm:
            def __init__(self, hwnd: int) -> None:
                self.Handle = _FakeHandle(hwnd)
                self.IsDisposed = False
                self.Disposing = False
                self.InvokeRequired = True

        fake_form = _FakeForm(0x1234)
        fake_user32 = mock.Mock()
        fake_user32.IsZoomed.return_value = True
        invoked_calls: list[int] = []

        def _fake_invoke(form, fn):
            invoked_calls.append(id(form))
            fn()
            return True

        with (
            mock.patch.object(os, "name", "nt"),
            mock.patch.object(win_native_frame, "get_winforms_instance", return_value=fake_form),
            mock.patch.object(win_native_frame, "_configure_win32_apis", return_value=(fake_user32, mock.Mock())),
            mock.patch.object(win_native_frame, "_invoke_on_ui_thread", side_effect=_fake_invoke),
        ):
            self.assertIs(win_native_frame.query_native_maximized(_FakeWindow()), True)
            self.assertEqual(invoked_calls, [id(fake_form)])
            fake_user32.IsZoomed.assert_called_once_with(0x1234)

        # If _invoke_on_ui_thread fails (e.g. form disposed), return None without reading Handle
        with (
            mock.patch.object(os, "name", "nt"),
            mock.patch.object(win_native_frame, "get_winforms_instance", return_value=fake_form),
            mock.patch.object(win_native_frame, "_invoke_on_ui_thread", return_value=False),
        ):
            self.assertIsNone(win_native_frame.query_native_maximized(_FakeWindow()))

        # 2. _default_confirm_quit_dialog passes owner hwnd on Windows via UI thread
        if os.name == "nt":
            captured_owner: list[int | None] = []

            def _fake_msgbox(owner, _msg, _title, _flags):
                captured_owner.append(owner)
                return 6  # IDYES

            with (
                mock.patch.object(win_native_frame, "get_winforms_instance", return_value=fake_form),
                mock.patch.object(
                    win_native_frame,
                    "invoke_on_window_ui_thread",
                    side_effect=lambda _win, fn: (True, fn(0xABCD)),
                ),
                mock.patch("ctypes.windll.user32.MessageBoxW", side_effect=_fake_msgbox),
            ):
                self.assertTrue(desktop._default_confirm_quit_dialog({"message": "确认？"}, window=_FakeWindow()))
            self.assertEqual(captured_owner, [0xABCD])

        # 3. With a native WinForms form, FormClosing path suppresses concurrent window.destroy()
        dialog_entered = threading.Event()
        release_dialog = threading.Event()

        class _NativeDestroySpy(_FakeWindow):
            def __init__(self) -> None:
                super().__init__()
                self.destroy_calls = 0

            def destroy(self) -> None:
                self.destroy_calls += 1
                self.destroyed = True

        class _BusyServer:
            def get_active_tasks_summary(self) -> dict:
                return {"video": 1}

            def shutdown_workers(self, timeout: float = 3.0) -> None:
                return None

        def _slow_confirm(_summary: dict) -> bool:
            dialog_entered.set()
            release_dialog.wait(timeout=3.0)
            return True

        with tempfile.TemporaryDirectory() as tmp:
            api = desktop.DesktopWindowAPI(
                data_dir=Path(tmp),
                server=_BusyServer(),
                confirm_quit_cb=_slow_confirm,
                persist_grace_sec=0.0,
            )
            spy_win = _NativeDestroySpy()
            api.attach(spy_win)
            res: dict[str, bool] = {}
            with (
                mock.patch.object(win_native_frame, "get_winforms_instance", return_value=fake_form),
                mock.patch.object(win_native_frame, "is_window_disposing", return_value=False),
            ):
                t_form = threading.Thread(target=lambda: res.__setitem__("closing", api.handle_closing()))
                t_api = threading.Thread(target=lambda: res.__setitem__("close", api.close()))
                t_form.start()
                self.assertTrue(dialog_entered.wait(timeout=3.0))
                t_api.start()
                release_dialog.set()
                t_form.join(timeout=3.0)
                t_api.join(timeout=3.0)
            self.assertTrue(res["closing"])
            self.assertTrue(res["close"])
            self.assertEqual(spy_win.destroy_calls, 0)

        # 4. Outside FormClosing, repeated api.close() calls destroy() at most once
        with tempfile.TemporaryDirectory() as tmp:
            api2 = desktop.DesktopWindowAPI(data_dir=Path(tmp))
            spy2 = _NativeDestroySpy()
            api2.attach(spy2)
            self.assertTrue(api2.close())
            self.assertTrue(api2.close())
            self.assertEqual(spy2.destroy_calls, 1)

    @unittest.skipUnless(sys.platform == "win32", "uses Windows-only ctypes.windll MessageBoxW")
    def test_up55_ui_thread_modal_reentrant_handle_closing_no_deadlock(self) -> None:
        import threading
        from app.process_registry import get_global_process_registry

        registry = get_global_process_registry()
        self.addCleanup(registry.reset_for_testing)
        registry.reset_for_testing()

        class _FakeForm:
            IsDisposed = False
            Disposing = False

        class _BusyServer:
            def get_active_tasks_summary(self) -> dict:
                return {"video": 1}

            def shutdown_workers(self, timeout: float = 3.0) -> None:
                return None

        class _DestroySpy(_FakeWindow):
            def __init__(self) -> None:
                super().__init__()
                self.destroy_calls = 0

            def destroy(self) -> None:
                self.destroy_calls += 1
                self.destroyed = True

        with tempfile.TemporaryDirectory() as tmp:
            api = desktop.DesktopWindowAPI(
                data_dir=Path(tmp),
                server=_BusyServer(),
                persist_grace_sec=0.0,
            )
            spy = _DestroySpy()
            api.attach(spy)
            reentrant_results: list[bool] = []
            close_results: list[bool] = []

            def _run_on_fake_ui_thread(_win, fn):
                ui_holder: list[int] = []

                def _ui_body() -> None:
                    ui_holder.append(fn(0xBEEF))

                ui_thread = threading.Thread(target=_ui_body, name="fake-winforms-ui")
                ui_thread.start()
                ui_thread.join(timeout=2.0)
                if ui_thread.is_alive():
                    raise RuntimeError("fake UI thread deadlocked")
                return True, ui_holder[0] if ui_holder else None

            def _reentrant_msgbox(_owner, _msg, _title, _flags):
                reentrant_results.append(api.handle_closing())
                return 6  # IDYES

            with (
                mock.patch.object(os, "name", "nt"),
                mock.patch.object(win_native_frame, "get_winforms_instance", return_value=_FakeForm()),
                mock.patch.object(win_native_frame, "is_window_disposing", return_value=False),
                mock.patch.object(win_native_frame, "invoke_on_window_ui_thread", side_effect=_run_on_fake_ui_thread),
                mock.patch("ctypes.windll.user32.MessageBoxW", side_effect=_reentrant_msgbox),
            ):
                t_close = threading.Thread(target=lambda: close_results.append(api.close()), name="js-api-close")
                t_close.start()
                t_close.join(timeout=3.0)
                self.assertFalse(t_close.is_alive(), "api.close() deadlocked on reentrant handle_closing()")

            self.assertEqual(reentrant_results, [False])
            self.assertEqual(close_results, [True])
            self.assertEqual(spy.destroy_calls, 1)

    def test_launcher_bat_checks_all_requirements_and_venv_and_encoding(self) -> None:
        import re
        import subprocess

        bat_path = REPO_ROOT / "启动NaiwaStudio.bat"
        raw = bat_path.read_bytes()
        # Must be UTF-8 without BOM and strictly CRLF (enforced across Windows/Linux/ZIP via .gitattributes)
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BAT file must not start with UTF-8 BOM")
        self.assertEqual(raw.count(b"\n") - raw.count(b"\r\n"), 0, "BAT file must use CRLF line endings")
        gitattributes = (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8")
        self.assertRegex(gitattributes, r"(?m)^\*\.bat\s+text\s+eol=crlf\s*$")

        text = raw.decode("utf-8")
        self.assertIn(r".venv\Scripts\python.exe", text)
        self.assertNotIn("if not errorlevel 1", text.lower(), "Use && instead of 'if not errorlevel 1' to catch negative crash codes")
        self.assertNotIn("if errorlevel 1", text.lower(), "Use || / flag instead of 'if errorlevel 1' to catch negative crash codes")
        for mod in ("PIL", "requests", "socks", "truststore", "brotli", "zstandard"):
            self.assertIn(mod, text, f"Launcher BAT missing runtime dependency check for {mod}")

        # Execute the exact embedded Python dependency check snippet from the BAT script
        m = re.search(r'-c "(import importlib\.metadata[^"]+)"', text)
        self.assertIsNotNone(m, "Could not locate embedded dependency check in 启动NaiwaStudio.bat")
        assert m is not None
        res = subprocess.run(
            [sys.executable, "-c", m.group(1)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        self.assertEqual(res.returncode, 0, f"Embedded BAT dep check failed: {res.stderr}")

        # On Windows, execute the actual BAT script via cmd.exe inside a folder containing spaces & parens
        if sys.platform == "win32":
            import shutil

            with tempfile.TemporaryDirectory(prefix="naiwa space (bat) ") as tmp:
                tdir = Path(tmp)
                shutil.copy2(bat_path, tdir / "启动NaiwaStudio.bat")
                shutil.copy2(REPO_ROOT / "requirements.txt", tdir / "requirements.txt")
                (tdir / "start.py").write_text(
                    "import sys; print('START_OK', sys.argv[1:]); raise SystemExit(42)\n",
                    encoding="utf-8",
                )
                (tdir / "desktop.py").write_text(
                    "import sys; print('DESKTOP_OK', sys.argv[1:]); raise SystemExit(43)\n",
                    encoding="utf-8",
                )
                env = os.environ.copy()
                env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
                r_browser = subprocess.run(
                    ["cmd.exe", "/d", "/c", str(tdir / "启动NaiwaStudio.bat"), "--browser", "--port", "9000", "--no-browser"],
                    input="\r\n",
                    text=True,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=str(tdir),
                    timeout=30,
                    check=False,
                )
                self.assertEqual(r_browser.returncode, 42, f"BAT --browser failed: {r_browser.stdout}\n{r_browser.stderr}")
                self.assertIn("START_OK ['--port', '9000', '--no-browser']", r_browser.stdout)

                # R1-329: --browser after other flags, >9 args preserved, and --debug routed to desktop.py
                r_browser_late = subprocess.run(
                    [
                        "cmd.exe",
                        "/d",
                        "/c",
                        str(tdir / "启动NaiwaStudio.bat"),
                        "--port",
                        "9000",
                        "--browser",
                        "a1",
                        "a2",
                        "a3",
                        "a4",
                        "a5",
                        "a6",
                        "a7",
                        "a8",
                        "a9",
                        "a10",
                    ],
                    input="\r\n",
                    text=True,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=str(tdir),
                    timeout=30,
                    check=False,
                )
                self.assertEqual(r_browser_late.returncode, 42, f"BAT late --browser failed: {r_browser_late.stdout}\n{r_browser_late.stderr}")
                self.assertIn("a10", r_browser_late.stdout)
                self.assertNotIn("--browser", r_browser_late.stdout)

                # R2-071: --browser --debug fails cleanly with Chinese error (rc=1)
                r_conflict = subprocess.run(
                    ["cmd.exe", "/d", "/c", str(tdir / "启动NaiwaStudio.bat"), "--browser", "--debug"],
                    input="\r\n",
                    text=True,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=str(tdir),
                    timeout=30,
                    check=False,
                )
                self.assertEqual(r_conflict.returncode, 1, f"BAT --browser --debug should exit 1: {r_conflict.stdout}\n{r_conflict.stderr}")
                self.assertIn("不能与 --browser 同时使用", r_conflict.stdout)
                self.assertNotIn("START_OK", r_conflict.stdout)
                self.assertNotIn("DESKTOP_OK", r_conflict.stdout)

                # R2-071: cmd metacharacters like --bad^|x are rejected cleanly without executing `x`
                bat_quoted = str(tdir / "启动NaiwaStudio.bat")
                r_inject = subprocess.run(
                    f'cmd.exe /d /c ""{bat_quoted}" --browser --bad^|x"',
                    input="\r\n",
                    text=True,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=str(tdir),
                    timeout=30,
                    check=False,
                )
                self.assertEqual(r_inject.returncode, 1, f"BAT injection should exit 1: {r_inject.stdout}\n{r_inject.stderr}")
                self.assertNotIn("is not recognized", r_inject.stderr)
                self.assertNotIn("START_OK", r_inject.stdout)
                self.assertNotIn("DESKTOP_OK", r_inject.stdout)

                r_default = subprocess.run(
                    ["cmd.exe", "/d", "/c", str(tdir / "启动NaiwaStudio.bat")],
                    input="\r\n",
                    text=True,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=str(tdir),
                    timeout=30,
                    check=False,
                )
                import importlib.util

                if importlib.util.find_spec("webview") is not None:
                    self.assertEqual(r_default.returncode, 43, f"BAT default failed: {r_default.stdout}\n{r_default.stderr}")
                    self.assertIn("DESKTOP_OK []", r_default.stdout)
                    # Non-zero desktop.py exit must NEVER fall through to start.py
                    self.assertNotIn("START_OK", r_default.stdout)

                    r_debug = subprocess.run(
                        ["cmd.exe", "/d", "/c", str(tdir / "启动NaiwaStudio.bat"), "--debug", "--port", "18766"],
                        input="\r\n",
                        text=True,
                        capture_output=True,
                        encoding="utf-8",
                        errors="replace",
                        env=env,
                        cwd=str(tdir),
                        timeout=30,
                        check=False,
                    )
                    self.assertEqual(r_debug.returncode, 43, f"BAT --debug failed: {r_debug.stdout}\n{r_debug.stderr}")
                    self.assertIn("DESKTOP_OK ['--debug', '--port', '18766']", r_debug.stdout)
                else:
                    self.assertEqual(r_default.returncode, 42, f"BAT default failed: {r_default.stdout}\n{r_default.stderr}")
                    self.assertIn("START_OK []", r_default.stdout)

                # Negative Windows NTSTATUS crash code from `import webview` must fall back to start.py
                bat_neg = tdir / "neg_crash.bat"
                bat_neg.write_bytes(
                    raw.replace(b'import webview', b'import sys; sys.exit(-1073741819)')
                )
                r_neg = subprocess.run(
                    ["cmd.exe", "/d", "/c", str(bat_neg)],
                    input="\r\n",
                    text=True,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=str(tdir),
                    timeout=30,
                    check=False,
                )
                self.assertEqual(r_neg.returncode, 42, f"Negative crash exit should fall back to start.py: {r_neg.stdout}\n{r_neg.stderr}")
                self.assertIn("START_OK []", r_neg.stdout)
                self.assertNotIn("DESKTOP_OK", r_neg.stdout)

    def test_security_hardening_release_url_dotenv_comments_and_lifecycle_cleanup(self) -> None:
        import threading
        import types
        import build_desktop
        import start as launcher
        from app.process_registry import get_global_process_registry

        registry = get_global_process_registry()
        self.addCleanup(registry.reset_for_testing)

        # 1. open_release_page rejects path traversal, prefix spoofing, backslashes, and control chars
        with tempfile.TemporaryDirectory() as tmp:
            api = desktop.DesktopWindowAPI(data_dir=Path(tmp))
            with mock.patch("desktop.webbrowser.open", return_value=True) as m_open:
                for bad_url in (
                    "https://github.com/Fu-Jumping/naiwa-studio/releases/../../evil/repo",
                    "https://github.com/Fu-Jumping/naiwa-studio/releases/%2e%2e/evil",
                    "https://github.com/Fu-Jumping/naiwa-studio/releases-evil/tag/v1",
                    "https://github.com/Fu-Jumping/naiwa-studio/releases\\tag\\v1",
                    "https://github.com/Fu-Jumping/naiwa-studio/releases/latest\nfoo",
                    "https://user@github.com/Fu-Jumping/naiwa-studio/releases/latest",
                    "http://github.com/Fu-Jumping/naiwa-studio/releases/latest",
                ):
                    self.assertFalse(api.open_release_page(bad_url), f"Should reject URL: {bad_url!r}")
                m_open.assert_not_called()

                for good_url in (
                    "https://github.com/Fu-Jumping/naiwa-studio/releases",
                    "https://github.com/Fu-Jumping/naiwa-studio/releases/latest",
                    "https://github.com/Fu-Jumping/naiwa-studio/releases/tag/v0.1.3",
                ):
                    self.assertTrue(api.open_release_page(good_url), f"Should allow URL: {good_url!r}")
                self.assertEqual(m_open.call_count, 3)

            # open_data_folder catches mkdir OSError instead of raising across JS bridge
            with mock.patch.object(Path, "mkdir", side_effect=OSError("disk gone")):
                self.assertFalse(api.open_data_folder())

        # 2. start.parse_dotenv_text strips BOM, comment-only unquoted values, and whitespace keys
        parsed = launcher.parse_dotenv_text(
            "\ufeffNAIWA_PORT= # optional port\n"
            "NAIWA_CLOUD_API_KEY=# fill me in\n"
            "BAD KEY=ignored\n"
            'QUOTED_HASH="#ffaa00"\n'
            "KEEP_INLINE=abc#def # trailing\n"
        )
        self.assertNotIn("NAIWA_PORT", parsed)
        self.assertNotIn("NAIWA_CLOUD_API_KEY", parsed)
        self.assertNotIn("BAD KEY", parsed)
        self.assertEqual(parsed["QUOTED_HASH"], "#ffaa00")
        self.assertEqual(parsed["KEEP_INLINE"], "abc#def")

        # 3. desktop.main() cleans up server & seals registry even if webview.create_window raises
        registry.reset_for_testing()

        class _CleanupServer:
            server_address = ("127.0.0.1", 18799)

            def __init__(self) -> None:
                self._stop = threading.Event()
                self.shutdown_workers_calls = 0
                self.shutdown_calls = 0
                self.closed = False

            def serve_forever(self) -> None:
                self._stop.wait(timeout=2.0)

            def shutdown(self) -> None:
                self.shutdown_calls += 1
                self._stop.set()

            def shutdown_workers(self, timeout: float = 3.0) -> None:
                self.shutdown_workers_calls += 1

            def server_close(self) -> None:
                self.closed = True
                self._stop.set()

        fake_webview = types.ModuleType("webview")
        fake_webview.settings = {}
        fake_webview.create_window = mock.Mock(side_effect=RuntimeError("webview2 init failed"))
        srv = _CleanupServer()
        with tempfile.TemporaryDirectory() as tmp:
            app_root = Path(tmp) / "app"
            dd = Path(tmp) / "data"
            app_root.mkdir()
            with (
                mock.patch.dict(sys.modules, {"webview": fake_webview}),
                mock.patch.object(desktop, "get_resource_root", return_value=app_root),
                mock.patch.object(desktop, "get_app_dir", return_value=app_root),
                mock.patch.object(desktop, "get_default_data_dir", return_value=dd),
                mock.patch.object(desktop, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(desktop, "_create_desktop_server", return_value=srv),
                mock.patch.object(desktop, "_report_fatal_error") as m_rep,
            ):
                rc = desktop.main([])
        self.assertEqual(rc, 1)
        m_rep.assert_called_once()
        self.assertEqual(srv.shutdown_workers_calls, 1)
        self.assertEqual(srv.shutdown_calls, 1)
        self.assertTrue(srv.closed)
        self.assertTrue(registry.is_sealed())

        # 4. build_desktop._download_verified_zip blocks HTTPS->HTTP downgrade & aborts oversized stream early
        class _DowngradeResp:
            url = "http://insecure.example/file.zip"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def raise_for_status(self) -> None:
                return None

            def iter_content(self, chunk_size: int = 65536):
                yield b"1234"

        chunks_read = [0]

        class _OversizedResp:
            url = "https://github.com/example/file.zip"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def raise_for_status(self) -> None:
                return None

            def iter_content(self, chunk_size: int = 65536):
                for _ in range(10):
                    chunks_read[0] += 1
                    yield b"x" * 100

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(build_desktop.requests, "get", return_value=_DowngradeResp()),
                self.assertRaises(ValueError),
            ):
                build_desktop._download_verified_zip("https://github.com/a/b.zip", Path(tmp) / "a.zip", 4, "test")

            with (
                mock.patch.object(build_desktop.requests, "get", return_value=_OversizedResp()),
                self.assertRaises(ValueError),
            ):
                build_desktop._download_verified_zip("https://github.com/a/b.zip", Path(tmp) / "b.zip", 150, "test")
            self.assertEqual(chunks_read[0], 2, "Oversized download should abort as soon as limit is exceeded")

            with (
                mock.patch.object(build_desktop, "DIST_APP_DIR", Path(tmp) / "nonexistent_dist"),
                self.assertRaises(FileNotFoundError),
            ):
                build_desktop.create_portable_zip()

        # 5. win_native_frame guards zero HWND and failed GetCursorPos in drag/resize helpers
        class _ZeroHandle:
            def ToInt64(self) -> int:
                return 0

        class _ZeroForm:
            Handle = _ZeroHandle()
            IsDisposed = False
            Disposing = False
            InvokeRequired = False

        fake_user32 = mock.Mock()
        with (
            mock.patch.object(os, "name", "nt"),
            mock.patch.object(win_native_frame, "get_winforms_instance", return_value=_ZeroForm()),
            mock.patch.object(win_native_frame, "_configure_win32_apis", return_value=(fake_user32, mock.Mock())),
        ):
            self.assertFalse(win_native_frame.begin_native_drag(_FakeWindow()))
            self.assertFalse(win_native_frame.begin_native_resize(_FakeWindow(), "top"))
            fake_user32.PostMessageW.assert_not_called()

    def test_wave2_win_native_frame_autohide_taskbar_monitor_rect_and_32bit_wndproc(self) -> None:
        import ctypes
        import build_desktop

        # 1. _compute_maximized_work_rect queries MonitorFromRect (destination monitor) and insets auto-hide taskbar edge
        class _MockUser32:
            def __init__(self, work: tuple[int, int, int, int], mon: tuple[int, int, int, int], flags: int = 1) -> None:
                self._work = work
                self._mon = mon
                self._flags = flags
                self.mon_from_rect_calls = 0
                self.mon_from_win_calls = 0

            def MonitorFromRect(self, _rect_ptr, _flags: int) -> int:
                self.mon_from_rect_calls += 1
                return 0x2222

            def MonitorFromWindow(self, _hwnd: int, _flags: int) -> int:
                self.mon_from_win_calls += 1
                return 0x1111

            def GetMonitorInfoW(self, hmon: int, mi_ptr) -> int:
                if hmon != 0x2222:
                    return 0
                mi = ctypes.cast(mi_ptr, ctypes.POINTER(win_native_frame._MONITORINFO)).contents
                mi.rcMonitor.left, mi.rcMonitor.top, mi.rcMonitor.right, mi.rcMonitor.bottom = self._mon
                mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom = self._work
                mi.dwFlags = self._flags
                return 1

        class _MockShell32:
            def __init__(self, autohide: bool, active_edges: set[int]) -> None:
                self._autohide = autohide
                self._active_edges = active_edges

            def SHAppBarMessage(self, msg: int, abd_ptr) -> int:
                if msg == win_native_frame.ABM_GETSTATE:
                    return win_native_frame.ABS_AUTOHIDE if self._autohide else 0
                abd = ctypes.cast(abd_ptr, ctypes.POINTER(win_native_frame._APPBARDATA)).contents
                if msg == win_native_frame.ABM_GETAUTOHIDEBAREX and int(abd.uEdge) in self._active_edges:
                    return 0x9999
                return 0

        proposed = win_native_frame._RECT(1920, 0, 4480, 1440)
        # Auto-hide taskbar on bottom edge: rcWork == rcMonitor -> bottom inset by 1px
        u32_ah = _MockUser32((1920, 0, 4480, 1440), (1920, 0, 4480, 1440))
        sh_bottom = _MockShell32(autohide=True, active_edges={win_native_frame.ABE_BOTTOM})
        rect_bottom = win_native_frame._compute_maximized_work_rect(u32_ah, 0x100, proposed, shell32=sh_bottom)
        self.assertEqual(rect_bottom, (1920, 0, 4480, 1439))
        self.assertEqual(u32_ah.mon_from_rect_calls, 1)
        self.assertEqual(u32_ah.mon_from_win_calls, 0)

        # Auto-hide taskbar on left edge -> left inset by 1px
        sh_left = _MockShell32(autohide=True, active_edges={win_native_frame.ABE_LEFT})
        rect_left = win_native_frame._compute_maximized_work_rect(u32_ah, 0x100, proposed, shell32=sh_left)
        self.assertEqual(rect_left, (1921, 0, 4480, 1440))

        # Secondary monitor without taskbar when auto-hide enabled -> no inset
        u32_sec = _MockUser32((1920, 0, 4480, 1440), (1920, 0, 4480, 1440), flags=0)
        sh_none = _MockShell32(autohide=True, active_edges=set())
        rect_sec = win_native_frame._compute_maximized_work_rect(u32_sec, 0x100, proposed, shell32=sh_none)
        self.assertEqual(rect_sec, (1920, 0, 4480, 1440))

        # Normal docked taskbar (rcWork != rcMonitor) -> exact rcWork, no extra inset
        u32_docked = _MockUser32((0, 0, 1920, 1040), (0, 0, 1920, 1080))
        rect_docked = win_native_frame._compute_maximized_work_rect(u32_docked, 0x100, proposed, shell32=sh_bottom)
        self.assertEqual(rect_docked, (0, 0, 1920, 1040))

        # 2. 32-bit _get_wndproc / _set_wndproc return unsigned 32-bit addresses matching c_void_p.value
        class _User32x86:
            def GetWindowLongW(self, _hwnd: int, _idx: int) -> int:
                return -0x7EDCBA99  # signed 32-bit representation of 0x81234567

            def SetWindowLongW(self, _hwnd: int, _idx: int, _val: int) -> int:
                return -0x7EDCBA99

        with mock.patch.object(win_native_frame.ctypes, "sizeof", return_value=4):
            self.assertEqual(win_native_frame._get_wndproc(_User32x86(), 1), 0x81234567)
            self.assertEqual(win_native_frame._set_wndproc(_User32x86(), 1, 0x81234567), 0x81234567)

        # 3. _download_verified_zip blocks intermediate HTTPS -> HTTP -> HTTPS redirect downgrade
        class _Hop:
            def __init__(self, url: str, location: str = "") -> None:
                self.url = url
                self.headers = {"Location": location} if location else {}

        class _MidDowngradeResp:
            url = "https://cdn.example/final.zip"
            history = [_Hop("https://github.com/a/b.zip", "http://insecure.example/hop"), _Hop("http://insecure.example/hop", "https://cdn.example/final.zip")]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def raise_for_status(self) -> None:
                return None

            def iter_content(self, chunk_size: int = 65536):
                yield b"1234"

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(build_desktop.requests, "get", return_value=_MidDowngradeResp()),
                self.assertRaises(ValueError),
            ):
                build_desktop._download_verified_zip("https://github.com/a/b.zip", Path(tmp) / "mid.zip", 4, "mid-test")

            # 4. File/folder pickers log warnings cleanly in --windowed builds where sys.stderr is None
            api = desktop.DesktopWindowAPI(data_dir=Path(tmp))
            bad_win = _FakeWindow()
            bad_win.create_file_dialog = mock.Mock(side_effect=RuntimeError("dialog fail"))
            api.attach(bad_win)
            with mock.patch.object(sys, "stderr", None), self.assertLogs("naiwa.desktop", level="WARNING") as cm:
                self.assertEqual(api.pick_qil_file(), "")
                self.assertEqual(api.pick_folder(), "")
            self.assertGreaterEqual(len(cm.output), 2)

    def test_wave3_js_bridge_isolation_and_edge_hardening(self) -> None:
        import ctypes
        import io
        import shutil
        import subprocess
        import threading
        import types
        import build_desktop
        import start as launcher
        from app.process_registry import get_global_process_registry

        registry = get_global_process_registry()
        self.addCleanup(registry.reset_for_testing)

        # 1. R2-087: _expose_js_bridge + _LockedEmptyJSAPI expose ONLY the 15 allowlisted functions and block traversal
        with tempfile.TemporaryDirectory() as tmp:
            api = desktop.DesktopWindowAPI(data_dir=Path(tmp))
            win = _FakeWindow()
            api.attach(win)
            empty_api = desktop._LockedEmptyJSAPI()
            self.assertEqual(dir(empty_api), [])
            self.assertTrue(desktop._expose_js_bridge(win, api))
            exposed_map = {fn.__name__: fn for fn in win.exposed_functions}

            exposed = sorted(exposed_map.keys())
            self.assertEqual(
                exposed,
                [
                    "close",
                    "get_active_tasks",
                    "get_window_state",
                    "is_desktop",
                    "minimize",
                    "open_data_folder",
                    "open_release_page",
                    "pick_ffmpeg_file",
                    "pick_folder",
                    "pick_lora_file",
                    "pick_qil_file",
                    "pick_sdcpp_file",
                    "start_drag",
                    "start_resize",
                    "toggle_maximize",
                ],
            )
            for forbidden_attr in (
                "attach",
                "attach_server",
                "handle_closing",
                "_window",
                "_server",
                "_data_dir",
                "_run_graceful_shutdown_once",
                "_destroy_window_once",
            ):
                self.assertFalse(hasattr(empty_api, forbidden_attr), f"Locked empty JS API must not expose {forbidden_attr}")
                self.assertNotIn(forbidden_attr, exposed_map)
            self.assertTrue(exposed_map["is_desktop"]())
            self.assertTrue(exposed_map["minimize"]())
            self.assertTrue(win.minimized)

            # Non-string args and percent-encoded control chars are rejected safely
            with mock.patch("desktop.webbrowser.open", return_value=True) as m_open:
                for bad_arg in (
                    None,
                    123,
                    ["https://github.com/Fu-Jumping/naiwa-studio/releases/latest"],
                    "https://github.com/Fu-Jumping/naiwa-studio/releases/tag/v0.1.3%00",
                    "https://github.com/Fu-Jumping/naiwa-studio/releases/latest?a=%0d%0a",
                ):
                    self.assertFalse(api.open_release_page(bad_arg), f"Should reject {bad_arg!r}")
                m_open.assert_not_called()
            self.assertFalse(api.start_resize(None))
            self.assertFalse(api.start_resize(123))
            self.assertFalse(api.start_resize(["top"]))

        # Verify desktop.main() hands the isolated bridge (not raw DesktopWindowAPI) to webview.create_window
        captured_js_apis: list[object] = []

        class _FakeEvent:
            def __iadd__(self, _fn):
                return self

        class _FakeEvents:
            closing = _FakeEvent()
            before_show = _FakeEvent()
            shown = _FakeEvent()

        class _SpyWindow(_FakeWindow):
            events = _FakeEvents()

        class _QuickServer:
            server_address = ("127.0.0.1", 18791)

            def __init__(self) -> None:
                self._stop = threading.Event()

            def serve_forever(self) -> None:
                self._stop.wait(timeout=2.0)

            def shutdown(self) -> None:
                self._stop.set()

            def shutdown_workers(self, timeout: float = 3.0) -> None:
                return None

            def server_close(self) -> None:
                self._stop.set()

        fake_webview = types.ModuleType("webview")
        fake_webview.settings = {}

        def _capture_create_window(**kw):
            captured_js_apis.append(kw.get("js_api"))
            return _SpyWindow()

        fake_webview.create_window = _capture_create_window
        fake_webview.start = lambda **_kw: None
        registry.reset_for_testing()
        with tempfile.TemporaryDirectory() as tmp:
            app_root = Path(tmp) / "app"
            dd = Path(tmp) / "data"
            app_root.mkdir()
            with (
                mock.patch.dict(sys.modules, {"webview": fake_webview}),
                mock.patch.object(desktop, "get_resource_root", return_value=app_root),
                mock.patch.object(desktop, "get_app_dir", return_value=app_root),
                mock.patch.object(desktop, "get_default_data_dir", return_value=dd),
                mock.patch.object(desktop, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(desktop, "_create_desktop_server", return_value=_QuickServer()),
            ):
                rc = desktop.main([])
        self.assertEqual(rc, 0)
        self.assertEqual(len(captured_js_apis), 1)
        self.assertNotIsInstance(captured_js_apis[0], desktop.DesktopWindowAPI)
        self.assertFalse(hasattr(captured_js_apis[0], "attach_server"))
        self.assertFalse(hasattr(captured_js_apis[0], "_server"))

        # 2. win_native_frame negative-coordinate secondary monitor & mixed docked-toolbar + auto-hide taskbar
        class _NegUser32:
            def __init__(self, work: tuple[int, int, int, int], mon: tuple[int, int, int, int]) -> None:
                self._work = work
                self._mon = mon

            def MonitorFromRect(self, _rect_ptr, _flags: int) -> int:
                return 0x3333

            def MonitorFromWindow(self, _hwnd: int, _flags: int) -> int:
                return 0x3333

            def GetMonitorInfoW(self, _hmon: int, mi_ptr) -> int:
                mi = ctypes.cast(mi_ptr, ctypes.POINTER(win_native_frame._MONITORINFO)).contents
                mi.rcMonitor.left, mi.rcMonitor.top, mi.rcMonitor.right, mi.rcMonitor.bottom = self._mon
                mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom = self._work
                mi.dwFlags = 0
                return 1

        class _EdgeShell32:
            def __init__(self, edges: set[int]) -> None:
                self._edges = edges

            def SHAppBarMessage(self, msg: int, abd_ptr) -> int:
                if msg == win_native_frame.ABM_GETSTATE:
                    return win_native_frame.ABS_AUTOHIDE
                abd = ctypes.cast(abd_ptr, ctypes.POINTER(win_native_frame._APPBARDATA)).contents
                if msg == win_native_frame.ABM_GETAUTOHIDEBAREX and int(abd.uEdge) in self._edges:
                    return 0x7777
                return 0

        neg_proposed = win_native_frame._RECT(-1928, -1088, 8, 8)
        u32_neg = _NegUser32((-1920, -1080, 0, 0), (-1920, -1080, 0, 0))
        self.assertEqual(
            win_native_frame._compute_maximized_work_rect(u32_neg, 1, neg_proposed, shell32=_EdgeShell32({win_native_frame.ABE_LEFT})),
            (-1919, -1080, 0, 0),
        )
        self.assertEqual(
            win_native_frame._compute_maximized_work_rect(u32_neg, 1, neg_proposed, shell32=_EdgeShell32({win_native_frame.ABE_TOP})),
            (-1920, -1079, 0, 0),
        )
        self.assertEqual(
            win_native_frame._compute_maximized_work_rect(u32_neg, 1, neg_proposed, shell32=_EdgeShell32({win_native_frame.ABE_RIGHT})),
            (-1920, -1080, -1, 0),
        )
        self.assertEqual(
            win_native_frame._compute_maximized_work_rect(u32_neg, 1, neg_proposed, shell32=_EdgeShell32({win_native_frame.ABE_BOTTOM})),
            (-1920, -1080, 0, -1),
        )
        # Docked top bar (top=32) + auto-hide bottom taskbar (bottom==mon.bottom): bottom still gets 1px inset
        u32_mixed = _NegUser32((0, 32, 1920, 1080), (0, 0, 1920, 1080))
        self.assertEqual(
            win_native_frame._compute_maximized_work_rect(u32_mixed, 1, win_native_frame._RECT(0, 0, 1920, 1080), shell32=_EdgeShell32({win_native_frame.ABE_BOTTOM})),
            (0, 32, 1920, 1079),
        )

        # 3. build_desktop._download_verified_zip blocks ftp://, file://, whitespace-padded & lowercase location headers
        class _BadHop:
            def __init__(self, url: str, headers: dict[str, str]) -> None:
                self.url = url
                self.headers = headers

        class _RedirectResp:
            def __init__(self, history: list[_BadHop], final_url: str = "https://cdn.example/f.zip") -> None:
                self.history = history
                self.url = final_url

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def raise_for_status(self) -> None:
                return None

            def iter_content(self, chunk_size: int = 65536):
                yield b"1234"

        with tempfile.TemporaryDirectory() as tmp:
            for bad_headers in (
                {"location": "  http://evil.example/hop"},
                {"Location": "ftp://evil.example/file.zip"},
                {"Location": "file:///etc/passwd"},
            ):
                resp = _RedirectResp([_BadHop("https://github.com/a/b.zip", bad_headers)])
                with (
                    mock.patch.object(build_desktop.requests, "get", return_value=resp),
                    self.assertRaises(ValueError, msg=f"Should reject headers={bad_headers}"),
                ):
                    build_desktop._download_verified_zip("https://github.com/a/b.zip", Path(tmp) / "x.zip", 4, "bad-loc")

            # Valid relative redirect on HTTPS stays allowed
            rel_resp = _RedirectResp([_BadHop("https://github.com/a/b.zip", {"location": "/releases/c.zip"})])
            with mock.patch.object(build_desktop.requests, "get", return_value=rel_resp):
                digest = build_desktop._download_verified_zip("https://github.com/a/b.zip", Path(tmp) / "ok.zip", 4, "ok-rel")
            self.assertEqual(len(digest), 64)

        # 4. start.py: stderr=None never leaks dotenv warnings to stdout, and _open_browser_safe handles exceptions
        with tempfile.TemporaryDirectory() as tmp:
            bad_env = Path(tmp) / "bad.env"
            bad_env.write_bytes(b"BAD=\xff\xfe\x80\x81\n")
            out_buf = io.StringIO()
            with (
                mock.patch.object(sys, "stdout", out_buf),
                mock.patch.object(sys, "stderr", None),
                self.assertLogs("naiwa.startup", level="WARNING") as cm_env,
            ):
                launcher.load_dotenv(bad_env)
            self.assertEqual(out_buf.getvalue(), "")
            self.assertGreaterEqual(len(cm_env.output), 1)

            with (
                mock.patch.object(launcher.webbrowser, "open", side_effect=RuntimeError("no browser")),
                mock.patch.object(sys, "stderr", None),
                self.assertLogs("naiwa.startup", level="WARNING") as cm_br,
            ):
                launcher._open_browser_safe("http://127.0.0.1:8765")
            self.assertGreaterEqual(len(cm_br.output), 1)

        # 5. On Windows, BAT executes cleanly inside a folder containing Chinese, spaces, parens, &, and !
        if sys.platform == "win32":
            bat_path = REPO_ROOT / "启动NaiwaStudio.bat"
            with tempfile.TemporaryDirectory(prefix="naiwa_edge_") as tmp:
                special_dir = Path(tmp) / "奶蛙 & Studio (v2) ! test"
                special_dir.mkdir()
                shutil.copy2(bat_path, special_dir / "启动NaiwaStudio.bat")
                shutil.copy2(REPO_ROOT / "requirements.txt", special_dir / "requirements.txt")
                (special_dir / "start.py").write_text(
                    "import sys; print('SPECIAL_OK', sys.argv[1:]); raise SystemExit(42)\n",
                    encoding="utf-8",
                )
                env = os.environ.copy()
                env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
                cmdline = f'cmd.exe /d /c ""{special_dir / "启动NaiwaStudio.bat"}" --browser --port 9007"'
                r_sp = subprocess.run(
                    cmdline,
                    input="\r\n",
                    text=True,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=str(Path(tmp)),
                    timeout=30,
                    check=False,
                )
                self.assertEqual(r_sp.returncode, 42, f"Special path BAT failed: {r_sp.stdout}\n{r_sp.stderr}")
                self.assertIn("SPECIAL_OK ['--port', '9007']", r_sp.stdout)

    def test_wave4_live_pywebview_bridge_isolation_and_dpi_ordering(self) -> None:
        import ctypes
        import json
        import re
        import threading

        # 1. R2-087: Verify _LockedEmptyJSAPI & _expose_js_bridge functions block dunder/__globals__/__builtins__/__class__ traversal
        with tempfile.TemporaryDirectory() as tmp:
            api = desktop.DesktopWindowAPI(data_dir=Path(tmp))
            empty_api = desktop._LockedEmptyJSAPI()
            exposed_funcs = {fn.__name__: fn for fn in desktop._create_js_bridge_functions(api)}

            def _resolve_nested(obj: object, path: str) -> object:
                cur: object = obj
                for part in path.split("."):
                    cur = getattr(cur, part, None)
                    if cur is None:
                        return None
                return cur

            traversal_attacks = (
                "attach",
                "attach_server",
                "handle_closing",
                "_server",
                "_window",
                "_data_dir",
                "__class__",
                "__class__.__base__.__subclasses__",
                "is_desktop.__globals__.get",
                "is_desktop.__globals__.update",
                "is_desktop.__globals__.pop",
                "is_desktop.__globals__.clear",
                "is_desktop.__builtins__.get",
                "is_desktop.__builtins__.update",
                "is_desktop.__builtins__.clear",
                "is_desktop.__func__.__globals__.get",
                "is_desktop.__func__.__builtins__.get",
                "is_desktop.__self__._server",
                "is_desktop.__self__.__class__",
            )
            for attack in traversal_attacks:
                self.assertIsNone(_resolve_nested(empty_api, attack), f"_LockedEmptyJSAPI must block traversal: {attack}")
            for fn in exposed_funcs.values():
                for g_attr in ("get", "update", "pop", "clear", "__getitem__"):
                    self.assertIsNone(getattr(fn.__globals__, g_attr, None))
                self.assertIsNone(_resolve_nested(fn, "__globals__.__builtins__.get"))

            # When real pywebview is installed (Windows & Ubuntu CI), verify live inject_pywebview & js_bridge_call
            try:
                import webview.util as wu  # type: ignore[import-not-found]
                from webview.window import Window  # type: ignore[import-not-found]
            except ImportError:
                wu = None
                Window = None

            if wu is not None and Window is not None:
                win = Window(uid="master", title="test", url="http://127.0.0.1:18765/", js_api=desktop._LockedEmptyJSAPI())
                self.assertTrue(desktop._expose_js_bridge(win, api))
                win.js_api_endpoint = None
                run_js_calls: list[str] = []
                eval_js_calls: list[str] = []
                eval_ev = threading.Event()
                win.run_js = lambda code: run_js_calls.append(code)
                win.evaluate_js = lambda code: (eval_js_calls.append(code), eval_ev.set())

                wu.inject_pywebview("edgechromium", win)
                self.assertTrue(win.events.loaded.wait(3.0), "Real pywebview inject_pywebview timed out")
                finish_call = run_js_calls[-1]
                m = re.search(r"_createApi\(JSON\.parse\('(.*?)'\)\)", finish_call)
                self.assertIsNotNone(m, f"Expected _createApi payload in inject_pywebview: {finish_call[:240]}")
                assert m is not None
                exported = sorted((item["func"], item["params"]) for item in json.loads(m.group(1)))
                self.assertEqual(
                    exported,
                    [
                        ("close", []),
                        ("get_active_tasks", []),
                        ("get_window_state", []),
                        ("is_desktop", []),
                        ("minimize", []),
                        ("open_data_folder", []),
                        ("open_release_page", ["url"]),
                        ("pick_ffmpeg_file", []),
                        ("pick_folder", []),
                        ("pick_lora_file", []),
                        ("pick_qil_file", []),
                        ("pick_sdcpp_file", []),
                        ("start_drag", []),
                        ("start_resize", ["edge"]),
                        ("toggle_maximize", []),
                    ],
                )

                # Legitimate js_bridge_call works end-to-end
                wu.js_bridge_call(win, "is_desktop", [], "ok1")
                self.assertTrue(eval_ev.wait(2.0))
                self.assertIn("true", eval_js_calls[-1])

                # Live traversal exploit attempts (including bound-function __dict__/__func__/__code__/__closure__)
                # must never execute, disclose paths, or mutate bridge functions / desktop globals
                orig_cb = desktop._confirm_quit_cb
                live_attacks = traversal_attacks + (
                    "is_desktop.__dict__.update",
                    "open_release_page.__func__.__setattr__",
                    "is_desktop.__code__.co_filename.__str__",
                    "is_desktop.__closure__.__repr__",
                    "is_desktop.__class__.__base__.__subclasses__",
                )
                spawned_threads: list[threading.Thread] = []
                real_thread_cls = getattr(wu, "Thread", threading.Thread)

                def _tracking_thread(*args: object, **kwargs: object) -> threading.Thread:
                    t = real_thread_cls(*args, **kwargs)
                    spawned_threads.append(t)
                    return t

                patch_target = (wu, "Thread") if hasattr(wu, "Thread") else (threading, "Thread")
                with mock.patch.object(*patch_target, side_effect=_tracking_thread):
                    for attack in live_attacks:
                        eval_ev.clear()
                        wu.js_bridge_call(win, attack, [{"_confirm_quit_cb": "PWNED", "_serializable": False}], "atk")
                for t in spawned_threads:
                    t.join(timeout=3.0)
                    self.assertFalse(t.is_alive(), f"Bridge attack thread hung: {t.name}")
                self.assertEqual(
                    len(eval_js_calls),
                    1,
                    f"Live js_bridge_call executed attack(s): {eval_js_calls[1:]}",
                )
                self.assertIs(desktop._confirm_quit_cb, orig_cb)
                self.assertNotIn("_serializable", win._functions["is_desktop"].__dict__)

        # 2. Verify WM_DPICHANGED scales MinimumSize BEFORE SetWindowPos and refreshes layout AFTER
        self.assertEqual(win_native_frame._scale_min_size_for_dpi(820, 620, 192), (1640, 1240))
        self.assertEqual(win_native_frame._scale_min_size_for_dpi(820, 620, 96), (820, 620))
        self.assertEqual(win_native_frame._scale_min_size_for_dpi(820, 620, 0), (820, 620))

        events_log: list[tuple[str, object]] = []

        class _DpiUser32:
            def __init__(self, zoomed: bool = False) -> None:
                self._zoomed = zoomed

            def CallWindowProcW(self, _orig: int, _hwnd: int, _msg: int, _wp: int, _lp: int) -> int:
                events_log.append(("orig", _wp))
                return 0

            def IsZoomed(self, _hwnd: int) -> int:
                return 1 if self._zoomed else 0

            def SetWindowPos(self, _hwnd: int, _after: int, x: int, y: int, w: int, h: int, flags: int) -> int:
                events_log.append(("set_window_pos", (x, y, w, h, flags)))
                return 1

        # High-DPI (192) -> Low-DPI (96) non-zoomed drag: apply_min_size(96) must precede SetWindowPos
        suggested = win_native_frame._RECT(100, 120, 1060, 800)
        lp_suggested = ctypes.addressof(suggested)
        rc = win_native_frame._handle_dpi_changed(
            _DpiUser32(zoomed=False),
            0x5555,
            0x100,
            win_native_frame.WM_DPICHANGED,
            (96 << 16) | 96,
            lp_suggested,
            apply_min_size=lambda dpi: events_log.append(("apply_min_size", dpi)),
            refresh_layout=lambda: events_log.append(("refresh_layout", True)),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [name for name, _ in events_log],
            ["orig", "apply_min_size", "set_window_pos", "refresh_layout"],
        )
        self.assertEqual(events_log[1], ("apply_min_size", 96))
        self.assertEqual(events_log[2][1][:4], (100, 120, 960, 680))

        # Zoomed monitor DPI change: apply_min_size still precedes SetWindowPos(SWP_FRAMECHANGED)
        events_log.clear()
        rc_z = win_native_frame._handle_dpi_changed(
            _DpiUser32(zoomed=True),
            0x5555,
            0x100,
            win_native_frame.WM_DPICHANGED,
            (144 << 16) | 144,
            0,
            apply_min_size=lambda dpi: events_log.append(("apply_min_size", dpi)),
            refresh_layout=lambda: events_log.append(("refresh_layout", True)),
        )
        self.assertEqual(rc_z, 0)
        self.assertEqual(
            [name for name, _ in events_log],
            ["orig", "apply_min_size", "set_window_pos", "refresh_layout"],
        )
        self.assertEqual(events_log[1], ("apply_min_size", 144))

    def test_r1_deadlock_shutdown_sync_probe_error_release_url_and_staging(self) -> None:
        import json
        import threading
        import time
        import build_desktop
        from app.process_registry import get_global_process_registry

        registry = get_global_process_registry()
        self.addCleanup(registry.reset_for_testing)

        # 1. R1-268: handle_closing() returns False immediately when api.close() holds _close_in_flight before dialog depth > 0
        registry.reset_for_testing()
        confirm_entered = threading.Event()
        ui_invoke_ready = threading.Event()

        class _BusySrv:
            def __init__(self) -> None:
                self.shutdown_calls = 0

            def get_active_tasks_summary(self) -> dict:
                return {"video": 1}

            def shutdown_workers(self, timeout: float = 3.0, *, seal_registry: bool = False) -> None:
                self.shutdown_calls += 1

        def _blocking_confirm(_summary: dict) -> bool:
            confirm_entered.set()
            # Wait until simulated UI thread has finished handle_closing() and runs our queued Invoke delegate
            self.assertTrue(ui_invoke_ready.wait(timeout=5.0), "UI thread deadlocked before running Invoke")
            return True

        with tempfile.TemporaryDirectory() as tmp:
            srv = _BusySrv()
            api = desktop.DesktopWindowAPI(
                data_dir=Path(tmp),
                server=srv,
                confirm_quit_cb=_blocking_confirm,
                persist_grace_sec=0.0,
            )
            win = _FakeWindow()
            api.attach(win)
            close_res: list[bool] = []
            t_close = threading.Thread(target=lambda: close_res.append(api.close()), name="r1-268-close")
            t_close.start()
            self.assertTrue(confirm_entered.wait(timeout=5.0))
            # _ui_confirm_dialog_depth is still 0, simulating the window before form.Invoke executes _show_modal
            self.assertEqual(api._ui_confirm_dialog_depth, 0)
            self.assertIs(api.handle_closing(), False)
            ui_invoke_ready.set()
            t_close.join(timeout=5.0)
            self.assertFalse(t_close.is_alive(), "api.close() deadlocked")
            self.assertEqual(close_res, [True])
            self.assertTrue(win.destroyed)
            self.assertEqual(srv.shutdown_calls, 1)

        # 2. R1-294: second caller of _run_graceful_shutdown_once blocks until owner finishes shutdown
        registry.reset_for_testing()
        sw_entered = threading.Event()
        sw_release = threading.Event()
        sw_done = threading.Event()

        class _SlowShutdownSrv:
            def __init__(self) -> None:
                self.calls = 0
                self.saw_seal = False

            def shutdown_workers(self, timeout: float = 3.0, *, seal_registry: bool = False) -> None:
                self.calls += 1
                self.saw_seal = seal_registry
                sw_entered.set()
                sw_release.wait(timeout=5.0)
                sw_done.set()

        with tempfile.TemporaryDirectory() as tmp:
            ssrv = _SlowShutdownSrv()
            api_sd = desktop.DesktopWindowAPI(data_dir=Path(tmp), server=ssrv, persist_grace_sec=0.0)
            second_returned = threading.Event()
            t_owner = threading.Thread(target=lambda: api_sd._run_graceful_shutdown_once(timeout=2.0))
            t_waiter = threading.Thread(
                target=lambda: (api_sd._run_graceful_shutdown_once(timeout=2.0), second_returned.set())
            )
            t_owner.start()
            self.assertTrue(sw_entered.wait(timeout=5.0))
            t_waiter.start()
            self.assertFalse(second_returned.wait(timeout=0.15), "Waiter returned before owner finished shutdown")
            sw_release.set()
            t_owner.join(timeout=5.0)
            t_waiter.join(timeout=5.0)
            self.assertFalse(t_owner.is_alive())
            self.assertFalse(t_waiter.is_alive())
            self.assertTrue(sw_done.is_set())
            self.assertTrue(second_returned.is_set())
            self.assertEqual(ssrv.calls, 1)
            self.assertTrue(ssrv.saw_seal)

        # 3. R1-293: _query_active_tasks_summary logs fallback errors and doesn't cut grace wait short
        registry.reset_for_testing()
        shutdown_at: list[float] = []

        class _BrokenProbeSrv:
            def get_active_tasks_summary(self) -> dict:
                raise RuntimeError("transient summary failure")

            def shutdown_workers(self, timeout: float = 3.0, *, seal_registry: bool = False) -> None:
                shutdown_at.append(time.monotonic())

        with self.assertLogs("naiwa.desktop", level="WARNING") as cm:
            t0 = time.monotonic()
            desktop._graceful_shutdown_server(_BrokenProbeSrv(), timeout=1.0, persist_grace_sec=0.15)
        self.assertEqual(len(shutdown_at), 1)
        self.assertGreaterEqual(shutdown_at[0] - t0, 0.12)
        self.assertTrue(cm.output)

        # 4. R1-318: open_release_page rejects malformed IPv6 URL and double-encoded traversal/backslash
        with tempfile.TemporaryDirectory() as tmp:
            api_url = desktop.DesktopWindowAPI(data_dir=Path(tmp))
            with mock.patch("desktop.webbrowser.open", return_value=True) as m_open:
                for bad in (
                    "https://[bad",
                    "https://github.com/Fu-Jumping/naiwa-studio/releases/%252e%252e/other",
                    "https://github.com/Fu-Jumping/naiwa-studio/releases/tag/v1%255cfoo",
                    "https://github.com:443/Fu-Jumping/naiwa-studio/releases/latest",
                ):
                    self.assertFalse(api_url.open_release_page(bad), f"Should reject {bad!r}")
                m_open.assert_not_called()

        # 5. R1-317: _stage_runtime_assets enforces is_relative_to + preserves subpaths; build_exe rejects os.pathsep
        with tempfile.TemporaryDirectory() as tmp:
            fake_repo = Path(tmp) / "repo"
            (fake_repo / "assets" / "showcase" / "sub").mkdir(parents=True)
            (fake_repo / "assets" / "showcase" / "sub" / "ok.png").write_bytes(b"PNG")
            (fake_repo / "presets").mkdir(parents=True)
            (fake_repo / "presets" / "styles.json").write_text(
                json.dumps({"styles": [{"sample_image": "assets/showcase/sub/ok.png"}]}),
                encoding="utf-8",
            )
            staged = build_desktop._stage_runtime_assets(fake_repo, Path(tmp) / "stage_ok")
            self.assertTrue((staged / "showcase" / "sub" / "ok.png").is_file())

            (fake_repo / "presets" / "styles.json").write_text(
                json.dumps({"styles": [{"sample_image": "assets/showcase/../../escape.png"}]}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                build_desktop._stage_runtime_assets(fake_repo, Path(tmp) / "stage_bad")

            bad_assets = Path(tmp) / f"bad{os.pathsep}dir"
            with (
                mock.patch.object(build_desktop, "ensure_app_icon", return_value=Path(tmp) / "a.ico"),
                mock.patch.object(build_desktop, "_stage_runtime_assets", return_value=bad_assets),
                self.assertRaises(ValueError),
            ):
                build_desktop.build_exe(no_bundle_qil=True, no_bundle_sdcpp=True)

    def test_r2_desktop_win_frame_build_start_and_visual_regression(self) -> None:
        import ctypes
        import io
        import subprocess
        import threading
        import types
        import zipfile
        import build_desktop
        import start as launcher
        from app.process_registry import get_global_process_registry
        from tools.visual_regression import run as vr_run

        registry = get_global_process_registry()
        self.addCleanup(registry.reset_for_testing)

        # 1. R2-081: WinForms helpers never access form.Handle when IsHandleCreated is False
        class _UncreatedForm:
            IsDisposed = False
            Disposing = False
            InvokeRequired = False
            IsHandleCreated = False

            @property
            def Handle(self):
                raise AssertionError("form.Handle must not be read before IsHandleCreated")

        with (
            mock.patch.object(os, "name", "nt"),
            mock.patch.object(win_native_frame, "get_winforms_instance", return_value=_UncreatedForm()),
        ):
            w = _FakeWindow()
            self.assertFalse(win_native_frame.begin_native_drag(w))
            self.assertFalse(win_native_frame.begin_native_resize(w, "top"))
            self.assertEqual(win_native_frame.get_window_hwnd(w), 0)
            self.assertEqual(win_native_frame.invoke_on_window_ui_thread(w, lambda hwnd: hwnd), (True, 0))
            self.assertIsNone(win_native_frame.query_native_maximized(w))

        # 2. R2-082: install_native_frameless_snap checks GetLastError when orig == 0
        if os.name == "nt":
            class _HandleObj:
                def __init__(self, val: int) -> None:
                    self._v = val

                def ToInt64(self) -> int:
                    return self._v

            class _ReadyForm:
                IsDisposed = False
                Disposing = False
                InvokeRequired = False
                IsHandleCreated = True

                def __init__(self, val: int) -> None:
                    self.Handle = _HandleObj(val)

            fake_hwnd_ok = 0x771122
            fake_hwnd_err = 0x771133
            self.addCleanup(lambda: win_native_frame._ACTIVE_HOOKS.pop(fake_hwnd_ok, None))
            self.addCleanup(lambda: win_native_frame._ACTIVE_HOOKS.pop(fake_hwnd_err, None))
            fake_u32 = mock.Mock()
            fake_u32.GetWindowLongW.return_value = 0
            fake_dwm = mock.Mock()
            with (
                mock.patch.object(win_native_frame, "_configure_win32_apis", return_value=(fake_u32, fake_dwm)),
                mock.patch.object(win_native_frame, "_set_wndproc", return_value=0),
                mock.patch.object(ctypes, "get_last_error", return_value=0),
                mock.patch.object(win_native_frame, "get_winforms_instance", return_value=_ReadyForm(fake_hwnd_ok)),
            ):
                self.assertTrue(win_native_frame.install_native_frameless_snap(_FakeWindow()))
                self.assertIn(fake_hwnd_ok, win_native_frame._ACTIVE_HOOKS)
            with (
                mock.patch.object(win_native_frame, "_configure_win32_apis", return_value=(fake_u32, fake_dwm)),
                mock.patch.object(win_native_frame, "_set_wndproc", return_value=0),
                mock.patch.object(ctypes, "get_last_error", return_value=5),
                mock.patch.object(win_native_frame, "get_winforms_instance", return_value=_ReadyForm(fake_hwnd_err)),
            ):
                self.assertFalse(win_native_frame.install_native_frameless_snap(_FakeWindow()))
                self.assertNotIn(fake_hwnd_err, win_native_frame._ACTIVE_HOOKS)

        # 3. R2-083: build_desktop 4 fixes
        self.assertEqual(
            build_desktop._RUNTIME_SHOWCASE_REF_RE.findall('x="assets/showcase/sub/card.png"'),
            ["assets/showcase/sub/card.png"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            # (a) fetch_thirdparty_binaries skips disabled downloads
            qil_buf = io.BytesIO()
            with zipfile.ZipFile(qil_buf, "w") as zf:
                zf.writestr("qil.exe", b"MZqil")
            seen_dl_urls: list[str] = []

            def _spy_dl(url, dest, exp_bytes, label):
                seen_dl_urls.append(url)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(qil_buf.getvalue())
                return "0" * 64

            with mock.patch.object(build_desktop, "_download_verified_zip", side_effect=_spy_dl):
                fq, fs = build_desktop.fetch_thirdparty_binaries(tp / "tp1", want_qil=True, want_sdcpp=False)
            self.assertIsNotNone(fq)
            self.assertIsNone(fs)
            self.assertEqual(len(seen_dl_urls), 1)
            self.assertIn("qil", seen_dl_urls[0])

            # (c) ensure_app_icon does not reuse stale ICON_OUT when src_png != ICON_SRC
            custom_png = tp / "custom.png"
            Image.new("RGB", (64, 64), (10, 200, 30)).save(custom_png, "PNG")
            out_ico = tp / "out.ico"
            Image.new("RGB", (64, 64), (200, 10, 10)).save(out_ico, "ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
            os.utime(custom_png, (1000, 1000))
            with mock.patch.object(build_desktop, "ICON_OUT", out_ico):
                old_bytes = out_ico.read_bytes()
                build_desktop.ensure_app_icon(src_png=custom_png, dst_ico=out_ico)
                self.assertNotEqual(out_ico.read_bytes(), old_bytes)

            # (d) _stage_runtime_assets refuses symlink/junction target
            with mock.patch.object(build_desktop, "_is_link_or_junction", return_value=True):
                with self.assertRaises(ValueError):
                    build_desktop._stage_runtime_assets(REPO_ROOT, tp / "link_stage")

        # 4. R2-085: _destroy_window_once resets _destroy_dispatched when destroy() raises transiently
        with tempfile.TemporaryDirectory() as tmp:
            class _FlakyDestroyWin(_FakeWindow):
                def __init__(self) -> None:
                    super().__init__()
                    self.attempts = 0

                def destroy(self) -> None:
                    self.attempts += 1
                    if self.attempts == 1:
                        raise RuntimeError("transient destroy failure")
                    self.destroyed = True

            api = desktop.DesktopWindowAPI(data_dir=Path(tmp))
            fwin = _FlakyDestroyWin()
            api.attach(fwin)
            with self.assertLogs("naiwa.desktop", level="WARNING"):
                self.assertTrue(api.close())
            self.assertFalse(fwin.destroyed)
            self.assertTrue(api.close())
            self.assertEqual(fwin.attempts, 2)
            self.assertTrue(fwin.destroyed)

        # 5. R2-086: POSIX open_data_folder detaches & reaps child cleanly
        with tempfile.TemporaryDirectory() as tmp:
            api = desktop.DesktopWindowAPI(data_dir=Path(tmp))
            fake_proc = mock.Mock()
            reaped = threading.Event()
            fake_proc.wait.side_effect = lambda: (reaped.set(), 0)[1]
            with (
                mock.patch.object(desktop.os, "name", "posix"),
                mock.patch.object(desktop.sys, "platform", "linux"),
                mock.patch.object(desktop.subprocess, "Popen", return_value=fake_proc) as m_popen,
            ):
                self.assertTrue(api.open_data_folder())
            self.assertTrue(reaped.wait(timeout=2.0))
            _, pkw = m_popen.call_args
            self.assertEqual(pkw.get("stdin"), subprocess.DEVNULL)
            self.assertEqual(pkw.get("stdout"), subprocess.DEVNULL)
            self.assertEqual(pkw.get("stderr"), subprocess.DEVNULL)
            self.assertTrue(pkw.get("start_new_session"))
            self.assertTrue(pkw.get("close_fds"))

        # 6. R2-087: _create_js_bridge removed & desktop.main() errors cleanly if window lacks expose()
        self.assertFalse(hasattr(desktop, "_create_js_bridge"))
        registry.reset_for_testing()

        class _NoExposeWin:
            uid = "no_expose"
            events = mock.Mock()

        class _QuickSrv87:
            server_address = ("127.0.0.1", 18792)

            def __init__(self) -> None:
                self._stop = threading.Event()

            def serve_forever(self) -> None:
                self._stop.wait(timeout=2.0)

            def shutdown(self) -> None:
                self._stop.set()

            def shutdown_workers(self, timeout: float = 3.0) -> None:
                return None

            def server_close(self) -> None:
                self._stop.set()

        fw_noexp = types.ModuleType("webview")
        fw_noexp.settings = {}
        fw_noexp.create_window = lambda **_kw: _NoExposeWin()
        fw_noexp.start = lambda **_kw: None
        with tempfile.TemporaryDirectory() as tmp:
            app_root = Path(tmp) / "app"
            dd = Path(tmp) / "data"
            app_root.mkdir()
            with (
                mock.patch.dict(sys.modules, {"webview": fw_noexp}),
                mock.patch.object(desktop, "get_resource_root", return_value=app_root),
                mock.patch.object(desktop, "get_app_dir", return_value=app_root),
                mock.patch.object(desktop, "get_default_data_dir", return_value=dd),
                mock.patch.object(desktop, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(desktop, "_create_desktop_server", return_value=_QuickSrv87()),
                mock.patch.object(desktop, "_report_fatal_error") as m_fatal,
            ):
                rc_noexp = desktop.main([])
        self.assertEqual(rc_noexp, 1)
        m_fatal.assert_called_once()
        self.assertIn("window.expose", m_fatal.call_args[0][0])

        # 7. R2-090: resolve_port rejects 8_765 / +8765; dotenv rejects unclosed quote & trailing junk
        with mock.patch.dict(os.environ, {"NAIWA_PORT": "8_765"}, clear=False):
            with self.assertRaises(ValueError):
                launcher.resolve_port(None, default_port=8765)
        with mock.patch.dict(os.environ, {"NAIWA_PORT": "+8765"}, clear=False):
            with self.assertRaises(ValueError):
                launcher.resolve_port(None, default_port=8765)
        with mock.patch.object(sys, "stderr", io.StringIO()), self.assertLogs("naiwa.startup", level="WARNING"):
            parsed_env = launcher.parse_dotenv_text(
                'UNCLOSED="C:\\dir\\"\n'
                'TRAILING="abc"garbage\n'
                'UNQUOTED_WIN=C:\\qwen-image-local\\qil.exe\n'
                'OK_COMMENT="abc" # inline comment\n'
            )
        self.assertNotIn("UNCLOSED", parsed_env)
        self.assertNotIn("TRAILING", parsed_env)
        self.assertEqual(parsed_env["UNQUOTED_WIN"], r"C:\qwen-image-local\qil.exe")
        self.assertEqual(parsed_env["OK_COMMENT"], "abc")

        # 8. R2-091: start.main() seals process registry even if server.shutdown_workers raises
        registry.reset_for_testing()

        class _BoomShutdownSrv:
            server_address = ("127.0.0.1", 19998)
            closed = False

            def serve_forever(self) -> None:
                return None

            def shutdown_workers(self, timeout: float = 3.0) -> None:
                raise RuntimeError("shutdown_workers boom")

            def server_close(self) -> None:
                self.closed = True

        boom_srv = _BoomShutdownSrv()
        with tempfile.TemporaryDirectory() as tmp:
            app_root = Path(tmp) / "app"
            app_root.mkdir()
            with (
                mock.patch.object(launcher, "get_resource_root", return_value=app_root),
                mock.patch.object(launcher, "get_app_dir", return_value=app_root),
                mock.patch.object(launcher, "get_default_data_dir", return_value=Path(tmp) / "data"),
                mock.patch.object(launcher, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(launcher, "create_server", return_value=boom_srv),
            ):
                rc_start = launcher.main(["--port", "0", "--no-browser"])
        self.assertEqual(rc_start, 0)
        self.assertTrue(boom_srv.closed)
        self.assertTrue(registry.is_sealed())

        # 9. R2-093: visual_regression/run.py non-dry-run refuses to run StudioStorage when lock is held
        with tempfile.TemporaryDirectory() as tmp:
            dd_lock = Path(tmp) / "locked_studio_data"
            dd_lock.mkdir()
            held_lock = desktop._SingleInstanceLock(dd_lock)
            self.assertTrue(held_lock.acquire())
            try:
                err_buf = io.StringIO()
                with (
                    mock.patch.object(vr_run, "get_default_data_dir", return_value=dd_lock),
                    mock.patch.object(vr_run, "StudioStorage", side_effect=AssertionError("must not construct StudioStorage while locked")),
                    mock.patch.object(sys, "stderr", err_buf),
                ):
                    rc_vr = vr_run.main(["--limit", "1", "--out", str(Path(tmp) / "vr_out")])
                self.assertEqual(rc_vr, 1)
                self.assertIn("正在使用数据目录", err_buf.getvalue())
            finally:
                held_lock.release()

    def test_r3_visual_regression_and_bat_embedded_quotes(self) -> None:
        import shutil
        import subprocess
        from tools.visual_regression import run as vr_run

        # 1. R3-058: _render_compare_html never renders green "提示词一致" when current or previous run errored
        h_both_err = vr_run._render_compare_html(
            {"runId": "r2", "cases": [{"id": "c1", "items": [{"label": "a", "instruction": "", "error": "boom2"}]}]},
            Path("r1"),
            {"runId": "r1", "cases": [{"id": "c1", "items": [{"label": "a", "instruction": "", "error": "boom1"}]}]},
        )
        self.assertNotIn("提示词一致", h_both_err)
        self.assertIn("存在失败", h_both_err)

        h_prev_err = vr_run._render_compare_html(
            {"runId": "r2", "cases": [{"id": "c1", "items": [{"label": "a", "instruction": "same", "image": "ok.png"}]}]},
            Path("r1"),
            {"runId": "r1", "cases": [{"id": "c1", "items": [{"label": "a", "instruction": "same", "error": "prev_err"}]}]},
        )
        self.assertNotIn("提示词一致", h_prev_err)
        self.assertIn("上一轮存在失败", h_prev_err)

        h_both_ok = vr_run._render_compare_html(
            {"runId": "r2", "cases": [{"id": "c1", "items": [{"label": "a", "instruction": "same", "image": "ok2.png"}]}]},
            Path("r1"),
            {"runId": "r1", "cases": [{"id": "c1", "items": [{"label": "a", "instruction": "same", "image": "ok1.png"}]}]},
        )
        self.assertIn("提示词一致", h_both_ok)

        # 2. R3-059: visual_regression cloud_ref passes data_dir=storage.data_dir to CloudRefBackend
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            dd = tp / "vr_data"
            out_dir = tp / "vr_out"
            captured_cloud_kwargs: list[dict[str, object]] = []

            class _FakeCloudRefBackend:
                def __init__(self, settings, *, tmp_dir=None, data_dir=None) -> None:
                    captured_cloud_kwargs.append({"tmp_dir": tmp_dir, "data_dir": data_dir})

                def generate(self, *_a, **_kw):
                    raise RuntimeError("stop after init")

            with (
                mock.patch.object(vr_run, "get_default_data_dir", return_value=dd),
                mock.patch.object(vr_run, "CloudRefBackend", _FakeCloudRefBackend),
            ):
                rc_59 = vr_run.main(["--channel", "cloud_ref", "--limit", "0", "--out", str(out_dir)])
            self.assertEqual(rc_59, 0)
            self.assertEqual(len(captured_cloud_kwargs), 1)
            self.assertEqual(captured_cloud_kwargs[0]["data_dir"], dd.resolve())

        # 3. R3-060: 启动NaiwaStudio.bat rejects embedded double quotes cleanly with rc=1 & Chinese message (no rc=255 crash)
        if sys.platform == "win32":
            bat_src = REPO_ROOT / "启动NaiwaStudio.bat"
            with tempfile.TemporaryDirectory(prefix="naiwa_r3_bat_") as tmp:
                tdir = Path(tmp)
                bat = tdir / "启动NaiwaStudio.bat"
                shutil.copy2(bat_src, bat)
                shutil.copy2(REPO_ROOT / "requirements.txt", tdir / "requirements.txt")
                (tdir / "start.py").write_text(
                    "import sys; print('START_OK', sys.argv[1:]); raise SystemExit(42)\n",
                    encoding="utf-8",
                )
                (tdir / "desktop.py").write_text(
                    "import sys; print('DESKTOP_OK', sys.argv[1:]); raise SystemExit(43)\n",
                    encoding="utf-8",
                )
                env = os.environ.copy()
                env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"

                bad_cmds = [
                    ("embed_ab", f'cmd.exe /d /c ""{bat}" --a"b"'),
                    ("embed_browser", f'cmd.exe /d /c ""{bat}" "--bro"wser"'),
                    ("embed_dbl_port", f'cmd.exe /d /c ""{bat}" ""--port=9000"'),
                    ("embed_pwn", f'cmd.exe /d /c ""{bat}" --a"b&echo PWN_SP2"'),
                    ("embed_eq", f'cmd.exe /d /c ""{bat}" --browser --a=b"c"'),
                    ("direct_embed", [str(bat), '--a"b']),
                ]
                for label, cmd in bad_cmds:
                    r_bad = subprocess.run(
                        cmd,
                        input="\r\n",
                        text=True,
                        capture_output=True,
                        encoding="utf-8",
                        errors="replace",
                        env=env,
                        cwd=str(tdir),
                        timeout=30,
                        check=False,
                    )
                    self.assertEqual(
                        r_bad.returncode,
                        1,
                        f"[{label}] expected rc=1, got {r_bad.returncode}: out={r_bad.stdout!r} err={r_bad.stderr!r}",
                    )
                    self.assertIn("启动参数包含不支持的特殊字符", r_bad.stdout, f"[{label}] missing Chinese error: {r_bad.stdout!r}")
                    self.assertNotIn("PWN_SP2", r_bad.stdout, f"[{label}] command injection detected!")
                    self.assertNotIn("START_OK", r_bad.stdout)
                    self.assertNotIn("DESKTOP_OK", r_bad.stdout)

                # R2-095 routing & cleanly quoted valid args remain intact
                r_port = subprocess.run(
                    f'cmd.exe /d /c ""{bat}" --port 9000"',
                    input="\r\n",
                    text=True,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=str(tdir),
                    timeout=30,
                    check=False,
                )
                self.assertEqual(r_port.returncode, 42, f"BAT --port 9000 failed: {r_port.stdout}\n{r_port.stderr}")
                self.assertIn("START_OK ['--port', '9000']", r_port.stdout)

                r_quoted_ok = subprocess.run(
                    f'cmd.exe /d /c ""{bat}" "--browser" "--port=9000""',
                    input="\r\n",
                    text=True,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=str(tdir),
                    timeout=30,
                    check=False,
                )
                self.assertEqual(r_quoted_ok.returncode, 42, f"BAT quoted args failed: {r_quoted_ok.stdout}\n{r_quoted_ok.stderr}")
                self.assertIn("START_OK ['--port=9000']", r_quoted_ok.stdout)

    def test_r4_final_seal_close_pipes_and_bat_cmdline_guard(self) -> None:
        import shutil
        import subprocess
        import start as launcher
        from app.process_registry import get_global_process_registry

        registry = get_global_process_registry()
        self.addCleanup(registry.reset_for_testing)

        # 1. R4-006: desktop._graceful_shutdown_server() and start.main() pass close_pipes=False on final seal
        registry.reset_for_testing()
        with mock.patch.object(registry, "seal_and_terminate_all") as m_desk_seal:
            desktop._graceful_shutdown_server(None, timeout=0.5, persist_grace_sec=0.0)
        m_desk_seal.assert_called_once_with(grace_sec=1.0, close_pipes=False)

        registry.reset_for_testing()

        class _NoopSrv:
            server_address = ("127.0.0.1", 19997)
            closed = False

            def serve_forever(self) -> None:
                return None

            def shutdown_workers(self, timeout: float = 3.0, *, seal_registry: bool = False) -> None:
                return None

            def server_close(self) -> None:
                self.closed = True

        noop_srv = _NoopSrv()
        with tempfile.TemporaryDirectory() as tmp:
            app_root = Path(tmp) / "app"
            app_root.mkdir()
            with (
                mock.patch.object(launcher, "get_resource_root", return_value=app_root),
                mock.patch.object(launcher, "get_app_dir", return_value=app_root),
                mock.patch.object(launcher, "get_default_data_dir", return_value=Path(tmp) / "data"),
                mock.patch.object(launcher, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(launcher, "create_server", return_value=noop_srv),
                mock.patch.object(registry, "seal_and_terminate_all") as m_start_seal,
            ):
                rc_st = launcher.main(["--port", "0", "--no-browser"])
        self.assertEqual(rc_st, 0)
        self.assertTrue(noop_srv.closed)
        m_start_seal.assert_called_once_with(grace_sec=1.0, close_pipes=False)

        # 2. R4-044: 启动NaiwaStudio.bat CMDCMDLINE guard handles ,;= delimiters, leading space/@/call, and chained segments
        if sys.platform == "win32":
            bat_src = REPO_ROOT / "启动NaiwaStudio.bat"
            with tempfile.TemporaryDirectory(prefix="naiwa_r4_bat_") as tmp:
                tdir = Path(tmp)
                bat = tdir / "启动NaiwaStudio.bat"
                shutil.copy2(bat_src, bat)
                shutil.copy2(REPO_ROOT / "requirements.txt", tdir / "requirements.txt")
                (tdir / "start.py").write_text(
                    "import sys; print('START_OK', sys.argv[1:]); raise SystemExit(42)\n",
                    encoding="utf-8",
                )
                (tdir / "desktop.py").write_text(
                    "import sys; print('DESKTOP_OK', sys.argv[1:]); raise SystemExit(43)\n",
                    encoding="utf-8",
                )
                env = os.environ.copy()
                env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"

                bad_r4_cmds = [
                    ("comma_bad", f'cmd.exe /d /c ""{bat}",--a"b"'),
                    ("semi_bad", f'cmd.exe /d /c ""{bat}";--a"b"'),
                    ("eq_bad", f'cmd.exe /d /c ""{bat}"=--a"b"'),
                    ("lead_space_bad", f'cmd.exe /d /c "  "{bat}" --a"b"'),
                    ("at_prefix_bad", f'cmd.exe /d /c "@"{bat}" --a"b"'),
                    ("at_call_bad", f'cmd.exe /d /c "@call "{bat}" --a"b"'),
                    ("echo_amp_bad", f'cmd.exe /d /c "echo HI & "{bat}" --a"b"'),
                    ("cd_and_bad", f'cmd.exe /d /c "cd /d "{tdir}" && 启动NaiwaStudio.bat --a"b"'),
                    ("chain_second_bad", f'cmd.exe /d /c ""{bat}" --port=9000 & "{bat}" --a"b"'),
                    ("pipe_bad", f'cmd.exe /d /c "echo HI | "{bat}" --a"b"'),
                ]
                for label, cmd in bad_r4_cmds:
                    r_bad = subprocess.run(
                        cmd,
                        input="\r\n\r\n",
                        text=True,
                        capture_output=True,
                        encoding="utf-8",
                        errors="replace",
                        env=env,
                        cwd=str(tdir),
                        timeout=30,
                        check=False,
                    )
                    self.assertEqual(
                        r_bad.returncode,
                        1,
                        f"[{label}] expected rc=1, got {r_bad.returncode}: out={r_bad.stdout!r} err={r_bad.stderr!r}",
                    )
                    self.assertIn(
                        "启动参数包含不支持的特殊字符",
                        r_bad.stdout,
                        f"[{label}] missing Chinese error: {r_bad.stdout!r}",
                    )
                    self.assertNotIn("START_OK", r_bad.stdout, f"[{label}] must not run start.py")
                    self.assertNotIn("DESKTOP_OK", r_bad.stdout, f"[{label}] must not run desktop.py")

                # Valid comma/semicolon-delimited invocations and wrapper `call` continue working cleanly
                for label, cmd in (
                    ("comma_ok", f'cmd.exe /d /c ""{bat}",--port=9000"'),
                    ("semi_ok", f'cmd.exe /d /c ""{bat}";--port=9000"'),
                    ("if_ok", f'cmd.exe /d /c "if 1==1 "{bat}" --port=9000"'),
                    ("if_paren_ok", f'cmd.exe /d /c "if 1==1 ("{bat}" --port=9000)"'),
                    ("for_ok", 'cmd.exe /d /c "for %i in (1) do 启动NaiwaStudio.bat --port=9000"'),
                    ("caret_call_ok", 'cmd.exe /d /c "c^all 启动NaiwaStudio.bat --port=9000"'),
                ):
                    r_ok = subprocess.run(
                        cmd,
                        input="\r\n",
                        text=True,
                        capture_output=True,
                        encoding="utf-8",
                        errors="replace",
                        env=env,
                        cwd=str(tdir),
                        timeout=30,
                        check=False,
                    )
                    self.assertEqual(
                        r_ok.returncode,
                        42,
                        f"[{label}] expected rc=42, got {r_ok.returncode}: out={r_ok.stdout!r} err={r_ok.stderr!r}",
                    )
                    self.assertIn("START_OK ['--port', '9000']", r_ok.stdout)

                # R5-039: caret-escaped and if/for-prefixed direct cmd.exe /d /c invocations are rejected cleanly (rc=1, no injection, no rc=255)
                bad_r5_cmds = [
                    ("caret_call", 'cmd.exe /d /c "c^all 启动NaiwaStudio.bat a"=="a" echo PWN_CARETCALL & rem "', "PWN_CARETCALL"),
                    ("caret_bat", 'cmd.exe /d /c "^启动NaiwaStudio.bat a"=="a" echo PWN_CARETBAT & rem "', "PWN_CARETBAT"),
                    ("caret_qbat", f'cmd.exe /d /c "^"{bat}^" a"=="a" echo PWN_QCARET & rem "', "PWN_QCARET"),
                    ("echo_caret", 'cmd.exe /d /c "echo hi & ^启动NaiwaStudio.bat a"=="a" echo PWN_ECHOCARET & rem "', "PWN_ECHOCARET"),
                    ("if_eq", 'cmd.exe /d /c "if 1==1 启动NaiwaStudio.bat a"=="a" echo PWN_IF & rem "', "PWN_IF"),
                    ("if_exist", f'cmd.exe /d /c "if exist "{bat}" "{bat}" a"=="a" echo PWN_IFEX & rem "', "PWN_IFEX"),
                    ("for_do", 'cmd.exe /d /c "for %i in (1) do 启动NaiwaStudio.bat a"=="a" echo PWN_FOR & rem "', "PWN_FOR"),
                    ("if_embed_q", f'cmd.exe /d /c if 1==1 "{bat}" --a"b"', "START_OK"),
                ]
                for label, cmd, forbidden in bad_r5_cmds:
                    r_bad = subprocess.run(
                        cmd,
                        input="\r\n\r\n",
                        text=True,
                        capture_output=True,
                        encoding="utf-8",
                        errors="replace",
                        env=env,
                        cwd=str(tdir),
                        timeout=30,
                        check=False,
                    )
                    self.assertEqual(
                        r_bad.returncode,
                        1,
                        f"[{label}] expected rc=1, got {r_bad.returncode}: out={r_bad.stdout!r} err={r_bad.stderr!r}",
                    )
                    self.assertIn(
                        "启动参数包含不支持的特殊字符",
                        r_bad.stdout,
                        f"[{label}] missing Chinese error: {r_bad.stdout!r}",
                    )
                    after_banner = r_bad.stdout.split("启动中...", 1)[-1]
                    self.assertNotIn(
                        forbidden,
                        after_banner,
                        f"[{label}] command injection output detected: {after_banner!r}",
                    )
                    self.assertNotIn("START_OK", r_bad.stdout, f"[{label}] must not run start.py")
                    self.assertNotIn("DESKTOP_OK", r_bad.stdout, f"[{label}] must not run desktop.py")

                wrapper = tdir / "wrap.bat"
                wrapper.write_text(f'@echo off\r\ncall "{bat}" --port=9000\r\n', encoding="utf-8")
                r_wrap = subprocess.run(
                    f'cmd.exe /d /c ""{wrapper}""',
                    input="\r\n",
                    text=True,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=str(tdir),
                    timeout=30,
                    check=False,
                )
                self.assertEqual(r_wrap.returncode, 42, f"Wrapper call failed: {r_wrap.stdout}\n{r_wrap.stderr}")
                self.assertIn("START_OK ['--port', '9000']", r_wrap.stdout)


if __name__ == "__main__":
    unittest.main()
