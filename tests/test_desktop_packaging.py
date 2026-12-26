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
                import webview as real_webview  # type: ignore[import-not-found]
                selected = api.pick_qil_file()
                parse_fn = getattr(getattr(real_webview, "util", None), "parse_file_type", None)
                if callable(parse_fn):
                    for ft in pwin.captured_file_types:
                        parse_fn(ft)
            except ImportError:
                with mock.patch.dict(sys.modules, {"webview": fake_webview}):
                    selected = api.pick_qil_file()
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
            mode = win_native_frame.enable_per_monitor_dpi_awareness()
            self.assertIn(mode, ("per_monitor_v2", "per_monitor"))
            self.assertEqual(win_native_frame.query_process_dpi_awareness(), mode)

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
            (fake_sd_src_dir / "helper.dll").write_bytes(b"DLL")
            with mock.patch.object(build_desktop, "DIST_APP_DIR", fake_dist):
                bundled = build_desktop._bundle_sdcpp_if_available(explicit_sdcpp=str(fake_sd_exe))
                self.assertTrue(bundled)
                self.assertTrue((fake_dist / "sdcpp" / "sd-cli.exe").is_file())
                self.assertTrue((fake_dist / "sdcpp" / "helper.dll").is_file())
                build_desktop._write_license_notices(bundled_qil=True, bundled_sdcpp=True)
                notices = (fake_dist / "THIRD_PARTY_LICENSES.txt").read_text(encoding="utf-8")
                self.assertIn("Mats2208/qwen-image-local", notices)
                self.assertIn("leejet/stable-diffusion.cpp", notices)
                self.assertIn("ggml", notices)
                self.assertTrue((fake_dist / "LICENSE").is_file())
                self.assertIn("GNU AFFERO GENERAL PUBLIC LICENSE", (fake_dist / "LICENSE").read_text(encoding="utf-8")[:400])


if __name__ == "__main__":
    unittest.main()
