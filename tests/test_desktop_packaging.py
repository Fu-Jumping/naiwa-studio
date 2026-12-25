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
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            # Occupy preferred desktop port first -> second desktop server MUST fall back to ephemeral port cleanly!
            s1 = desktop._create_desktop_server(REPO_ROOT, Path(tmp1), requested_port=None)
            try:
                s2 = desktop._create_desktop_server(REPO_ROOT, Path(tmp2), requested_port=None)
                try:
                    self.assertNotEqual(s1.server_address[1], s2.server_address[1])
                    self.assertGreater(s2.server_address[1], 0)
                finally:
                    s2.server_close()
            finally:
                s1.server_close()

    def test_windows_app_icon_is_valid_multi_size_ico(self) -> None:
        ico_path = REPO_ROOT / "assets" / "naiwa_studio.ico"
        if not ico_path.is_file():
            import build_desktop

            build_desktop.ensure_app_icon()
        self.assertTrue(ico_path.is_file())
        with Image.open(ico_path) as im:
            self.assertEqual(im.format, "ICO")
            self.assertGreaterEqual(im.size[0], 128)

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


if __name__ == "__main__":
    unittest.main()
