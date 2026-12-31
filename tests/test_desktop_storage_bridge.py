"""Unit tests for Wave 2 desktop.py P0/P1/P2 startup, two-root, recovery, and JS storage bridge."""

from __future__ import annotations

import errno
import json
import os
import re
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from app import runtime_paths
from app.process_registry import get_global_process_registry
import desktop

REPO_ROOT = Path(__file__).resolve().parent.parent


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


class _MockWindow:
    def __init__(self) -> None:
        self.uid = "mock_desktop_win"
        self.destroyed = False
        self.minimized = False
        self.maximized = False
        self.events = _FakeEvents()
        self.dialog_calls: list[dict] = []
        self.dialog_result: object = None

    def minimize(self) -> None:
        self.minimized = True

    def maximize(self) -> None:
        self.maximized = True

    def restore(self) -> None:
        self.maximized = False

    def destroy(self) -> None:
        self.destroyed = True

    def create_file_dialog(self, dialog_type, **kwargs):
        self.dialog_calls.append({"dialog_type": dialog_type, "kwargs": dict(kwargs)})
        if callable(self.dialog_result):
            return self.dialog_result(dialog_type, kwargs)
        return self.dialog_result


class _QuickServer:
    server_address = ("127.0.0.1", 18793)

    def __init__(self, works_dir: Path | None = None, state_dir: Path | None = None) -> None:
        self._stop = threading.Event()
        self.shutdown_workers_calls = 0
        self.shutdown_calls = 0
        self.closed = False
        self.storage = types.SimpleNamespace(
            data_dir=works_dir,
            state_dir=state_dir,
        )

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


class TestDesktopTwoRootStartup(unittest.TestCase):
    def setUp(self) -> None:
        get_global_process_registry().reset_for_testing()
        self.addCleanup(get_global_process_registry().reset_for_testing)

    def test_b01_b12_dotenv_before_works_dir_cli_override_and_webview_cache_in_state_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            meipass = tmp_path / "_internal"
            exe_dir = tmp_path / "app_exe"
            local_app = tmp_path / "LocalAppData"
            env_works = (tmp_path / "from_state_dotenv_works").resolve()
            cli_works = (tmp_path / "from_cli_works").resolve()
            meipass.mkdir()
            exe_dir.mkdir()
            (local_app / "NaiwaStudio").mkdir(parents=True)
            fake_exe = exe_dir / "NaiwaStudio.exe"
            fake_exe.write_bytes(b"")

            # Place NAIWA_DATA_DIR inside %LOCALAPPDATA%\NaiwaStudio\.env (B-01: must load BEFORE resolving works_dir)
            (local_app / "NaiwaStudio" / ".env").write_text(f"NAIWA_DATA_DIR={env_works}\n", encoding="utf-8")

            seen_create_calls: list[dict] = []
            seen_start_kwargs: list[dict] = []

            fake_webview = types.ModuleType("webview")
            fake_webview.settings = {}
            fake_webview.create_window = lambda **_kw: _MockWindow()
            fake_webview.start = lambda **kw: seen_start_kwargs.append(dict(kw))

            def _capture_server(**kw):
                seen_create_calls.append(dict(kw))
                return _QuickServer(works_dir=kw["data_dir"], state_dir=kw.get("state_dir"))

            with (
                mock.patch.dict(sys.modules, {"webview": fake_webview}),
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "_MEIPASS", str(meipass), create=True),
                mock.patch.object(sys, "executable", str(fake_exe)),
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(local_app)}, clear=False),
                mock.patch.object(desktop, "_create_desktop_server", side_effect=_capture_server),
            ):
                os.environ.pop("NAIWA_DATA_DIR", None)
                rc = desktop.main([])

            self.assertEqual(rc, 0)
            self.assertEqual(len(seen_create_calls), 1)
            expected_state = (local_app / "NaiwaStudio").resolve()
            self.assertEqual(seen_create_calls[0]["data_dir"], env_works)
            self.assertEqual(seen_create_calls[0]["state_dir"], expected_state)
            self.assertTrue(seen_create_calls[0]["managed_by_env"])
            self.assertEqual(seen_create_calls[0]["works_dir_source"], "env")

            # B-12: WebView2 storage_path MUST live in state_root/webview_cache, NEVER inside works_dir
            self.assertEqual(len(seen_start_kwargs), 1)
            wv_cache = Path(seen_start_kwargs[0]["storage_path"]).resolve()
            self.assertEqual(wv_cache, (expected_state / "webview_cache").resolve())
            self.assertFalse((env_works / "webview_cache").exists())

            # CLI --data-dir overrides NAIWA_DATA_DIR from .env
            seen_create_calls.clear()
            seen_start_kwargs.clear()
            get_global_process_registry().reset_for_testing()
            with (
                mock.patch.dict(sys.modules, {"webview": fake_webview}),
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "_MEIPASS", str(meipass), create=True),
                mock.patch.object(sys, "executable", str(fake_exe)),
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(local_app)}, clear=False),
                mock.patch.object(desktop, "_create_desktop_server", side_effect=_capture_server),
            ):
                os.environ.pop("NAIWA_DATA_DIR", None)
                rc2 = desktop.main(["--data-dir", str(cli_works)])

            self.assertEqual(rc2, 0)
            self.assertEqual(seen_create_calls[0]["data_dir"], cli_works)
            self.assertTrue(seen_create_calls[0]["managed_by_env"])
            self.assertEqual(seen_create_calls[0]["works_dir_source"], "cli")

    def test_missing_pointer_recovery_exit_retry_and_fallback_never_creates_missing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app_root = tmp_path / "app"
            state_root = tmp_path / "state"
            app_root.mkdir()
            state_root.mkdir()
            missing_dir = (tmp_path / "unmounted_ext_drive" / "my_works").resolve()
            runtime_paths.write_storage_pointer(state_root, {"works_dir": str(missing_dir)}, app_dir=app_root)

            fake_webview = types.ModuleType("webview")
            fake_webview.settings = {}
            fake_webview.create_window = lambda **_kw: _MockWindow()
            fake_webview.start = lambda **_kw: None

            # 1. Exit choice: returns 1 and NEVER silently creates missing_dir
            with (
                mock.patch.dict(sys.modules, {"webview": fake_webview}),
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch.object(desktop, "get_resource_root", return_value=app_root),
                mock.patch.object(desktop, "get_app_dir", return_value=app_root),
                mock.patch.object(desktop, "get_app_state_root", return_value=state_root),
                mock.patch.object(desktop, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(desktop, "_missing_pointer_recovery_cb", side_effect=lambda _m, _f: "exit"),
                mock.patch.object(desktop, "_create_desktop_server") as m_srv,
            ):
                os.environ.pop("NAIWA_DATA_DIR", None)
                rc_exit = desktop.main([])
            self.assertEqual(rc_exit, 1)
            self.assertFalse(missing_dir.exists())
            m_srv.assert_not_called()

            # 2. Fallback choice: launches with mode default works dir without creating missing_dir
            seen_dirs: list[Path] = []

            def _cap_srv(**kw):
                seen_dirs.append(kw["data_dir"])
                return _QuickServer(works_dir=kw["data_dir"], state_dir=kw.get("state_dir"))

            with (
                mock.patch.dict(sys.modules, {"webview": fake_webview}),
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch.object(desktop, "get_resource_root", return_value=app_root),
                mock.patch.object(desktop, "get_app_dir", return_value=app_root),
                mock.patch.object(desktop, "get_app_state_root", return_value=state_root),
                mock.patch.object(desktop, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(desktop, "_missing_pointer_recovery_cb", side_effect=lambda _m, _f: "fallback"),
                mock.patch.object(desktop, "_create_desktop_server", side_effect=_cap_srv),
            ):
                os.environ.pop("NAIWA_DATA_DIR", None)
                rc_fb = desktop.main([])
            self.assertEqual(rc_fb, 0)
            self.assertFalse(missing_dir.exists())
            self.assertEqual(seen_dirs, [(app_root / "_local" / "studio_data").resolve()])

            # 3. Retry choice: user reconnects drive before retry -> succeeds with missing_dir
            get_global_process_registry().reset_for_testing()
            seen_dirs.clear()
            prompt_count = [0]

            def _reconnect_on_second_try(m_dir: Path, _f_dir: Path) -> str:
                prompt_count[0] += 1
                if prompt_count[0] == 2:
                    m_dir.mkdir(parents=True, exist_ok=True)
                return "retry"

            with (
                mock.patch.dict(sys.modules, {"webview": fake_webview}),
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch.object(desktop, "get_resource_root", return_value=app_root),
                mock.patch.object(desktop, "get_app_dir", return_value=app_root),
                mock.patch.object(desktop, "get_app_state_root", return_value=state_root),
                mock.patch.object(desktop, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(desktop, "_missing_pointer_recovery_cb", side_effect=_reconnect_on_second_try),
                mock.patch.object(desktop, "_create_desktop_server", side_effect=_cap_srv),
            ):
                os.environ.pop("NAIWA_DATA_DIR", None)
                rc_retry = desktop.main([])
            self.assertEqual(rc_retry, 0)
            self.assertEqual(prompt_count[0], 2)
            self.assertEqual(seen_dirs, [missing_dir])

            # 4. Win32 MessageBoxW return code mapping (IDYES=6, IDNO=7, IDCANCEL=2)
            if os.name == "nt":
                for code, expected in ((6, "retry"), (7, "fallback"), (2, "exit")):
                    fake_windll = mock.MagicMock()
                    fake_windll.user32.MessageBoxW.return_value = code
                    with (
                        mock.patch.object(desktop, "_missing_pointer_recovery_cb", None),
                        mock.patch("ctypes.windll", fake_windll, create=True),
                    ):
                        got = desktop._prompt_missing_pointer_recovery(missing_dir, app_root / "_local" / "studio_data")
                    self.assertEqual(got, expected)

    def test_b04_writability_probe_and_no_double_init_on_storage_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app_root = tmp_path / "app"
            state_root = tmp_path / "state"
            works_dir = tmp_path / "works"
            app_root.mkdir()
            fake_webview = types.ModuleType("webview")
            fake_webview.settings = {}
            fake_info = {
                "works_dir": works_dir,
                "state_root": state_root,
                "source": "default",
                "managed_by_env": False,
                "pointer_missing": False,
                "configured_raw": "",
            }

            # 1. Unwritable works_dir caught BEFORE create_server with clear storage error (NOT port error!)
            def _fail_works_probe(path: Path, *, create: bool = False):
                if Path(path).resolve() == works_dir.resolve():
                    return False, "目标目录没有写入权限"
                Path(path).mkdir(parents=True, exist_ok=True)
                return True, ""

            with (
                mock.patch.dict(sys.modules, {"webview": fake_webview}),
                mock.patch.object(desktop, "get_resource_root", return_value=app_root),
                mock.patch.object(desktop, "get_app_dir", return_value=app_root),
                mock.patch.object(desktop, "get_app_state_root", return_value=state_root),
                mock.patch.object(desktop, "resolve_works_dir_info", return_value=fake_info),
                mock.patch.object(desktop, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(desktop, "probe_dir_writable", side_effect=_fail_works_probe),
                mock.patch.object(desktop, "_create_desktop_server") as m_srv,
                mock.patch.object(desktop, "_report_fatal_error") as m_rep,
            ):
                rc = desktop.main([])
            self.assertEqual(rc, 1)
            m_srv.assert_not_called()
            m_rep.assert_called_once()
            err_msg = m_rep.call_args.args[0]
            self.assertIn("不可写入", err_msg)
            self.assertNotIn("端口", err_msg)

            # 2. _create_desktop_server MUST NOT retry port=0 on non-bind storage PermissionError / ENOSPC
            call_ports: list[int] = []

            def _storage_perm_fail(host="127.0.0.1", port=8765, repo_root=None, data_dir=None, **_kw):
                call_ports.append(port)
                raise PermissionError(errno.EACCES, "read-only data dir")

            with mock.patch.object(desktop, "create_server", side_effect=_storage_perm_fail):
                with self.assertRaises(PermissionError):
                    desktop._create_desktop_server(app_root, works_dir, requested_port=None, state_dir=state_root)
            self.assertEqual(call_ports, [desktop.PREFERRED_DESKTOP_PORT])

            # 3. _create_desktop_server DOES retry port=0 on WinError 10048 / 10013 or errno.EADDRINUSE
            for bind_exc in (
                OSError(errno.EADDRINUSE, "port busy"),
                OSError(10048, "WSAEADDRINUSE", None, 10048) if os.name == "nt" else OSError(errno.EADDRINUSE, "busy"),
                OSError(10013, "WSAEACCES", None, 10013) if os.name == "nt" else OSError(errno.EADDRNOTAVAIL, "bind"),
            ):
                seen: list[int] = []

                def _bind_fail_then_ok(host="127.0.0.1", port=8765, repo_root=None, data_dir=None, state_dir=None, managed_by_env=False, works_dir_source="default"):
                    seen.append(port)
                    if port == desktop.PREFERRED_DESKTOP_PORT:
                        raise bind_exc
                    return _QuickServer(works_dir=data_dir, state_dir=state_dir)

                with mock.patch.object(desktop, "create_server", side_effect=_bind_fail_then_ok):
                    srv = desktop._create_desktop_server(
                        app_root,
                        works_dir,
                        requested_port=None,
                        state_dir=state_root,
                        managed_by_env=True,
                        works_dir_source="env",
                    )
                self.assertEqual(seen, [desktop.PREFERRED_DESKTOP_PORT, 0])
                self.assertEqual(srv.storage.state_dir, state_root)

            # 4. In main(), non-bind OSError from _create_desktop_server NEVER says "端口可能已被占用"
            with (
                mock.patch.dict(sys.modules, {"webview": fake_webview}),
                mock.patch.object(desktop, "get_resource_root", return_value=app_root),
                mock.patch.object(desktop, "get_app_dir", return_value=app_root),
                mock.patch.object(desktop, "get_app_state_root", return_value=state_root),
                mock.patch.object(desktop, "resolve_works_dir_info", return_value=fake_info),
                mock.patch.object(desktop, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(desktop, "_create_desktop_server", side_effect=OSError(errno.ENOSPC, "no space")),
                mock.patch.object(desktop, "_report_fatal_error") as m_rep_enospc,
            ):
                rc_enospc = desktop.main([])
            self.assertEqual(rc_enospc, 1)
            msg_enospc = m_rep_enospc.call_args.args[0]
            self.assertIn("存储目录", msg_enospc)
            self.assertNotIn("端口", msg_enospc)

            # 5. _create_server_compat passes Wave 2 kwargs when supported & omits when legacy 4-arg callable
            captured_legacy: list[dict] = []

            def _legacy_create(host="127.0.0.1", port=8765, repo_root=None, data_dir=None):
                captured_legacy.append({"host": host, "port": port, "repo_root": repo_root, "data_dir": data_dir})
                return _QuickServer()

            with mock.patch.object(desktop, "create_server", side_effect=_legacy_create):
                desktop._create_server_compat(
                    host="127.0.0.1",
                    port=0,
                    repo_root=app_root,
                    data_dir=works_dir,
                    state_dir=state_root,
                    managed_by_env=True,
                    works_dir_source="cli",
                )
            self.assertEqual(len(captured_legacy), 1)

            captured_w2: list[dict] = []

            def _w2_create(host="127.0.0.1", port=8765, repo_root=None, data_dir=None, state_dir=None, managed_by_env=False, works_dir_source="default"):
                captured_w2.append(
                    {
                        "state_dir": state_dir,
                        "managed_by_env": managed_by_env,
                        "works_dir_source": works_dir_source,
                    }
                )
                return _QuickServer()

            with mock.patch.object(desktop, "create_server", side_effect=_w2_create):
                desktop._create_server_compat(
                    host="127.0.0.1",
                    port=0,
                    repo_root=app_root,
                    data_dir=works_dir,
                    state_dir=state_root,
                    managed_by_env=True,
                    works_dir_source="cli",
                )
            self.assertEqual(
                captured_w2,
                [{"state_dir": state_root, "managed_by_env": True, "works_dir_source": "cli"}],
            )

    def test_w12_desktop_error_log_redaction_home_scrub_and_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            home_str = str(Path.home())
            secret_msg = (
                f"fail at {home_str}\\secret_proj with sk-live-secret99887766 "
                "Authorization: Bearer my-bearer-token-abcdef https://api.example/v1?api_key=querySecret77"
            )
            with mock.patch.object(desktop, "is_frozen", return_value=False):
                desktop._report_fatal_error(secret_msg, title="启动失败", state_dir=state_dir)

            log_path = state_dir / "logs" / "desktop_error.log"
            self.assertTrue(log_path.is_file())
            self.assertFalse((state_dir / "desktop_error.log").exists())
            text = log_path.read_text(encoding="utf-8")
            self.assertNotIn("sk-live-secret99887766", text)
            self.assertNotIn("my-bearer-token-abcdef", text)
            self.assertNotIn("querySecret77", text)
            self.assertNotIn(home_str, text)
            self.assertIn("~", text)

            # Exceeding 1 MB rotates desktop_error.log -> desktop_error.log.1 via replace_file_with_retry
            log_path.write_bytes(b"X" * (desktop.DESKTOP_ERROR_LOG_MAX_BYTES + 128))
            with mock.patch.object(desktop, "replace_file_with_retry", wraps=desktop.replace_file_with_retry) as m_rep:
                desktop._write_desktop_error_log(state_dir, "Err2", "after rotation")
            m_rep.assert_called_once()
            backup_path = state_dir / "logs" / "desktop_error.log.1"
            self.assertTrue(backup_path.is_file())
            self.assertGreater(backup_path.stat().st_size, desktop.DESKTOP_ERROR_LOG_MAX_BYTES)
            new_text = log_path.read_text(encoding="utf-8")
            self.assertIn("after rotation", new_text)
            self.assertLess(log_path.stat().st_size, 1024)

    @unittest.skipUnless(os.name == "nt", "Win32 HWND activation test")
    def test_b30_per_workspace_window_activation_disambiguates_multiple_workspaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp) / "state"
            ws_a = Path(tmp) / "ws_a"
            ws_b = Path(tmp) / "ws_b"
            ws_a.mkdir()
            ws_b.mkdir()

            desktop._write_instance_meta(ws_a, state_root=state_root, pid=1001, hwnd=0xAAA1)
            desktop._write_instance_meta(ws_b, state_root=state_root, pid=2002, hwnd=0xBBB2)

            shown_hwnds: list[int] = []
            fg_hwnds: list[int] = []
            find_calls: list[str] = []

            class _FakeUser32:
                def __init__(self, hwnd_to_pid: dict[int, int]) -> None:
                    self._map = hwnd_to_pid
                    self.FindWindowW = mock.Mock(side_effect=lambda _cls, title: find_calls.append(title) or 0xAAA1)
                    self.IsWindow = mock.Mock(side_effect=lambda h: h in self._map)
                    self.IsIconic = mock.Mock(return_value=False)
                    self.ShowWindow = mock.Mock(side_effect=lambda h, _cmd: shown_hwnds.append(h) or 1)
                    self.SetForegroundWindow = mock.Mock(side_effect=lambda h: fg_hwnds.append(h) or 1)
                    self.GetWindowThreadProcessId = mock.Mock(side_effect=self._get_pid)

                def _get_pid(self, hwnd, pid_ptr):
                    pid_ptr._obj.value = self._map.get(int(hwnd), 0)
                    return 1

            fake_windll = types.SimpleNamespace(user32=_FakeUser32({0xAAA1: 1001, 0xBBB2: 2002}))
            with mock.patch("ctypes.windll", fake_windll, create=True):
                ok = desktop._activate_existing_window(works_dir=ws_b, state_root=state_root)
            self.assertTrue(ok)
            self.assertEqual(shown_hwnds, [0xBBB2])
            self.assertEqual(fg_hwnds, [0xBBB2])
            self.assertEqual(find_calls, [])

            # Recycled HWND owned by another PID (9999) must NOT activate wrong window; falls back to PID EnumWindows
            shown_hwnds.clear()
            fg_hwnds.clear()
            fake_windll_stale = types.SimpleNamespace(user32=_FakeUser32({0xBBB2: 9999}))
            with (
                mock.patch("ctypes.windll", fake_windll_stale, create=True),
                mock.patch.object(desktop, "_find_window_hwnd_for_pid", return_value=0xCCC3) as m_enum,
            ):
                ok2 = desktop._activate_existing_window(works_dir=ws_b, state_root=state_root)
            self.assertTrue(ok2)
            m_enum.assert_called_once()
            self.assertEqual(fg_hwnds, [0xCCC3])

            # Without workspace metadata, gracefully falls back to FindWindowW
            fg_hwnds.clear()
            find_calls.clear()
            with mock.patch("ctypes.windll", fake_windll, create=True):
                ok3 = desktop._activate_existing_window()
            self.assertTrue(ok3)
            self.assertEqual(len(find_calls), 1)
            self.assertEqual(fg_hwnds, [0xAAA1])


class TestDesktopStorageBridge(unittest.TestCase):
    def setUp(self) -> None:
        get_global_process_registry().reset_for_testing()
        self.addCleanup(get_global_process_registry().reset_for_testing)

    def test_w15_b14_dynamic_paths_window_state_and_open_managed_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            works1 = (tmp_path / "works1").resolve()
            works2 = (tmp_path / "works2").resolve()
            state_dir = (tmp_path / "state").resolve()
            logs_dir = state_dir / "logs"
            export_dir = (tmp_path / "exports").resolve()
            models_dir = (tmp_path / "models").resolve()
            for d in (works1, works2, state_dir, logs_dir, export_dir, models_dir):
                d.mkdir(parents=True, exist_ok=True)
            runtime_paths.write_storage_pointer(state_dir, {"export_dir": str(export_dir)})

            storage = types.SimpleNamespace(
                data_dir=works1,
                state_dir=state_dir,
                get_internal_settings=lambda: {"local_sdcpp_models_dir": str(models_dir)},
            )
            server = types.SimpleNamespace(storage=storage)
            api = desktop.DesktopWindowAPI(data_dir=works1, server=server, state_dir=state_dir)

            st1 = api.get_window_state()
            self.assertEqual(st1["dataDir"], str(works1))
            self.assertEqual(st1["stateDir"], str(state_dir))
            self.assertTrue(st1["canSaveAs"])
            self.assertTrue(st1["canRevealWork"])
            self.assertTrue(st1["canRestart"])

            # Mutating server.storage.data_dir reflects dynamically without stale frozen path
            storage.data_dir = works2
            st2 = api.get_window_state()
            self.assertEqual(st2["dataDir"], str(works2))

            # Reject unknown targets strictly
            for bad_target in ("", "system", "../works", "C:\\Windows", None, 123):
                res_bad = api.open_managed_folder(bad_target)
                self.assertFalse(res_bad["ok"], f"Should reject {bad_target!r}")
                self.assertTrue(res_bad["error"])
                self.assertFalse(api.open_data_folder(bad_target))

            # Never silently mkdir a missing/unmounted folder
            missing_works = tmp_path / "unmounted_works"
            storage.data_dir = missing_works
            res_missing = api.open_managed_folder("works")
            self.assertFalse(res_missing["ok"])
            self.assertIn("不存在", res_missing["error"])
            self.assertFalse(missing_works.exists())

            # Reject leaf symlink/junction
            storage.data_dir = works2
            with mock.patch.object(desktop, "_is_leaf_symlink_or_junction", return_value=True):
                res_link = api.open_managed_folder("works")
            self.assertFalse(res_link["ok"])
            self.assertIn("符号链接", res_link["error"])

            # Valid targets invoke os.startfile(path, "explore") on Windows (or open/xdg-open on POSIX)
            if os.name == "nt":
                with mock.patch("desktop.os.startfile") as m_start:
                    for target_name, expected_path in (
                        ("works", works2),
                        ("logs", logs_dir),
                        ("export", export_dir),
                        ("models", models_dir),
                    ):
                        r = api.open_managed_folder(target_name)
                        self.assertTrue(r["ok"], f"{target_name} failed: {r}")
                        self.assertEqual(r["path"], str(expected_path))
                        self.assertEqual(m_start.call_args.args, (str(expected_path), "explore"))
                    self.assertTrue(api.open_data_folder("works"))
            else:
                with mock.patch("desktop.subprocess.Popen") as m_popen:
                    r = api.open_managed_folder("works")
                    self.assertTrue(r["ok"])
                    m_popen.assert_called_once()

            # Delegates cleanly to server.open_managed_folder(target) -> tuple[bool, str] when implemented
            server.open_managed_folder = mock.Mock(return_value=(True, str(works2)))
            r_del = api.open_managed_folder("works")
            self.assertEqual(r_del, {"ok": True, "error": "", "path": str(works2)})
            server.open_managed_folder.assert_called_once_with("works")

            server.open_managed_folder = mock.Mock(return_value=(False, "磁盘未连接"))
            r_del_fail = api.open_managed_folder("works")
            self.assertFalse(r_del_fail["ok"])
            self.assertEqual(r_del_fail["error"], "磁盘未连接")
            self.assertFalse(api.open_data_folder("works"))

    def test_b27_native_pickers_pass_valid_initial_dir_and_fallback_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tools_dir = tmp_path / "tools"
            tools_dir.mkdir()
            fake_qil = tools_dir / "qil.exe"
            fake_qil.write_bytes(b"MZ")

            fake_webview = types.ModuleType("webview")
            fake_webview.FileDialog = types.SimpleNamespace(OPEN=10, FOLDER=20, SAVE=30)

            win = _MockWindow()
            win.dialog_result = (str(fake_qil),)
            api = desktop.DesktopWindowAPI(data_dir=tmp_path)
            api.attach(win)

            with mock.patch.dict(sys.modules, {"webview": fake_webview}):
                # Passing an existing file path opens its parent dir as initial directory
                picked_qil = api.pick_qil_file(str(fake_qil))
                self.assertEqual(picked_qil, str(fake_qil))
                self.assertEqual(win.dialog_calls[-1]["kwargs"].get("directory"), str(tools_dir))

                # Passing an existing dir passes directory= directly
                api.pick_sdcpp_file(str(tools_dir))
                self.assertEqual(win.dialog_calls[-1]["kwargs"].get("directory"), str(tools_dir))

                api.pick_ffmpeg_file(f'"{tools_dir}"')
                self.assertEqual(win.dialog_calls[-1]["kwargs"].get("directory"), str(tools_dir))

                win.dialog_result = (str(tools_dir),)
                picked_dir = api.pick_folder(str(tools_dir))
                self.assertEqual(picked_dir, str(tools_dir))
                self.assertEqual(win.dialog_calls[-1]["kwargs"].get("directory"), str(tools_dir))

                # Nonexistent / invalid / non-string initial_dir falls back cleanly (no directory kwarg)
                api.pick_folder(str(tmp_path / "totally_missing" / "deep"))
                self.assertNotIn("directory", win.dialog_calls[-1]["kwargs"])
                api.pick_qil_file(None)
                self.assertNotIn("directory", win.dialog_calls[-1]["kwargs"])

    def test_p1_restart_app_releases_lock_shuts_down_server_spawns_and_closes_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            works_dir = (tmp_path / "works").resolve()
            state_dir = (tmp_path / "state").resolve()
            works_dir.mkdir()
            state_dir.mkdir()

            # 1. Cancelled when active tasks exist and user declines quit confirmation
            busy_srv = _QuickServer(works_dir=works_dir, state_dir=state_dir)
            busy_srv.get_active_tasks_summary = lambda: {"video": 1}
            lock_busy = runtime_paths.SingleInstanceLock(works_dir)
            self.assertTrue(lock_busy.acquire())
            spawned: list[list[str]] = []
            try:
                win_busy = _MockWindow()
                api_busy = desktop.DesktopWindowAPI(
                    data_dir=works_dir,
                    server=busy_srv,
                    state_dir=state_dir,
                    instance_lock=lock_busy,
                    confirm_quit_cb=lambda _s: False,
                    spawn_process_cb=lambda cmd: spawned.append(cmd),
                )
                api_busy.attach(win_busy)
                res_cancel = api_busy.restart_app()
                self.assertFalse(res_cancel["ok"])
                self.assertTrue(res_cancel["cancelled"])
                self.assertEqual(spawned, [])
                self.assertFalse(win_busy.destroyed)
                self.assertTrue(lock_busy.is_acquired)
            finally:
                lock_busy.release()

            # 2. Successful restart sequence: shutdown -> release lock -> spawn -> destroy window
            events: list[str] = []
            srv = _QuickServer(works_dir=works_dir, state_dir=state_dir)
            lock = runtime_paths.SingleInstanceLock(works_dir)
            self.assertTrue(lock.acquire())
            desktop._write_instance_meta(works_dir, state_root=state_dir, pid=os.getpid(), hwnd=0x1234)

            def _shutdown_cb() -> None:
                events.append("shutdown")
                srv.shutdown_workers()
                srv.server_close()

            def _spawn_cb(cmd: list[str]) -> None:
                events.append("spawn")
                # Lock MUST already be released so the freshly spawned process can acquire it!
                probe_lock = runtime_paths.SingleInstanceLock(works_dir)
                self.assertTrue(probe_lock.acquire(), "SingleInstanceLock was still held when spawning restart process")
                probe_lock.release()
                spawned.append(cmd)

            win = _MockWindow()
            orig_destroy = win.destroy

            def _tracked_destroy() -> None:
                events.append("destroy")
                orig_destroy()

            win.destroy = _tracked_destroy  # type: ignore[method-assign]

            api = desktop.DesktopWindowAPI(
                data_dir=works_dir,
                server=srv,
                state_dir=state_dir,
                instance_lock=lock,
                launch_argv=["--debug", "--port", "18765", "--data-dir", str(works_dir)],
                shutdown_server_cb=_shutdown_cb,
                spawn_process_cb=_spawn_cb,
                persist_grace_sec=0.0,
            )
            api.attach(win)

            res = api.restart_app()
            self.assertTrue(res["ok"])
            self.assertTrue(res["restarting"])
            self.assertEqual(events, ["shutdown", "spawn", "destroy"])
            self.assertTrue(win.destroyed)
            self.assertFalse(lock.is_acquired)
            self.assertEqual(len(spawned), 1)
            cmd = spawned[0]
            self.assertEqual(cmd[0], sys.executable)
            self.assertEqual(Path(cmd[1]).resolve(), Path(desktop.__file__).resolve())
            self.assertIn("--debug", cmd)
            self.assertIn("--port", cmd)
            self.assertIn("18765", cmd)
            self.assertNotIn("--data-dir", cmd)

            # Second call is idempotent (does not spawn twice)
            res2 = api.restart_app()
            self.assertTrue(res2["ok"])
            self.assertEqual(len(spawned), 1)

            # Frozen build restart command uses [sys.executable] without desktop.py script path
            with mock.patch.object(desktop, "is_frozen", return_value=True):
                frozen_cmd = desktop._build_restart_command(["--debug", "--data-dir=D:\\old"])
            self.assertEqual(frozen_cmd, [sys.executable, "--debug"])

    def test_p2_reveal_work_validates_work_id_and_launches_explorer_select(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            works_dir = (tmp_path / "works").resolve()
            state_dir = (tmp_path / "state").resolve()
            out_dir = works_dir / "outputs"
            out_dir.mkdir(parents=True)
            state_dir.mkdir(parents=True)
            work_file = out_dir / "gen_20261231_abcd1234.png"
            work_file.write_bytes(b"\x89PNG\r\n\x1a\nPAYLOAD")

            outside_file = (tmp_path / "outside_secret.txt").resolve()
            outside_file.write_text("secret", encoding="utf-8")

            def _resolve(wid: str, prefer_orig: bool = False):
                if wid == "w_ok":
                    return {"path": work_file, "filename": "20261231_大奶蛙_w_ok.png", "mime": "image/png", "workId": wid, "isOrig": prefer_orig}
                if wid == "w_outside":
                    return {"path": outside_file, "filename": "outside.txt"}
                if wid == "w_missing":
                    return {"path": out_dir / "missing.png", "filename": "missing.png"}
                raise ValueError("找不到指定作品")

            server = types.SimpleNamespace(
                storage=types.SimpleNamespace(
                    data_dir=works_dir,
                    state_dir=state_dir,
                    resolve_work_file_for_export=_resolve,
                )
            )
            api = desktop.DesktopWindowAPI(data_dir=works_dir, server=server, state_dir=state_dir)

            # Reject raw paths & malformed work IDs before ever calling Popen
            with mock.patch("desktop.subprocess.Popen") as m_popen:
                for bad_id in ("", "  ", None, 123, "C:\\Windows\\notepad.exe", "../etc/passwd", "a/b", "bad\x00id"):
                    r = api.reveal_work(bad_id)
                    self.assertFalse(r["ok"], f"Should reject {bad_id!r}")
                self.assertFalse(api.reveal_work("w_outside")["ok"])
                self.assertFalse(api.reveal_work("w_missing")["ok"])
                self.assertFalse(api.reveal_work("w_unknown")["ok"])
                m_popen.assert_not_called()

            # Valid work_id launches explorer.exe /select,<resolved> without shell=True
            with mock.patch("desktop.subprocess.Popen") as m_popen:
                r_ok = api.reveal_work("w_ok", prefer_orig=True)
            self.assertTrue(r_ok["ok"])
            self.assertEqual(r_ok["path"], str(work_file.resolve()))
            m_popen.assert_called_once()
            cmd = m_popen.call_args.args[0]
            self.assertNotIn("shell", m_popen.call_args.kwargs)
            if os.name == "nt":
                self.assertEqual(cmd, ["explorer.exe", f"/select,{work_file.resolve()}"])
            elif sys.platform == "darwin":
                self.assertEqual(cmd, ["open", "-R", str(work_file.resolve())])
            else:
                self.assertEqual(cmd, ["xdg-open", str(work_file.resolve().parent)])

    def test_p2_save_work_as_dialog_direct_export_dedupe_and_error_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            works_dir = (tmp_path / "works").resolve()
            state_dir = (tmp_path / "state").resolve()
            export_dir = (tmp_path / "exports").resolve()
            out_dir = works_dir / "outputs"
            for d in (out_dir, state_dir, export_dir):
                d.mkdir(parents=True)

            payload = b"\x89PNG\r\n\x1a\n" + (b"NAIWA-DATA" * 4096)
            src_file = out_dir / "gen_test_01.png"
            src_file.write_bytes(payload)

            server = types.SimpleNamespace(
                storage=types.SimpleNamespace(
                    data_dir=works_dir,
                    state_dir=state_dir,
                    resolve_work_file_for_export=lambda wid, prefer_orig=False: {
                        "path": src_file,
                        "filename": "20261231_大奶蛙_01-orig.png" if prefer_orig else "20261231_大奶蛙_01-cap.png",
                        "mime": "image/png",
                        "workId": wid,
                        "isOrig": prefer_orig,
                    },
                )
            )
            fake_webview = types.ModuleType("webview")
            fake_webview.FileDialog = types.SimpleNamespace(OPEN=10, FOLDER=20, SAVE=30)

            win = _MockWindow()
            api = desktop.DesktopWindowAPI(data_dir=works_dir, server=server, state_dir=state_dir)
            api.attach(win)

            # 1. No export_dir configured -> opens Save-As dialog; empty selection -> cancelled=True
            win.dialog_result = None
            with mock.patch.dict(sys.modules, {"webview": fake_webview}):
                r_cancel = api.save_work_as("w1", prefer_orig=True)
            self.assertFalse(r_cancel["ok"])
            self.assertTrue(r_cancel["cancelled"])
            self.assertEqual(win.dialog_calls[-1]["dialog_type"], 30)
            self.assertEqual(win.dialog_calls[-1]["kwargs"]["save_filename"], "20261231_大奶蛙_01-orig.png")

            # 2. Save-As dialog returns destination -> atomic stream copy writes exact bytes
            chosen_dst = tmp_path / "picked_save" / "my_meme.png"
            win.dialog_result = str(chosen_dst)
            with mock.patch.dict(sys.modules, {"webview": fake_webview}):
                r_saved = api.save_work_as("w1", prefer_orig=False)
            self.assertTrue(r_saved["ok"])
            self.assertFalse(r_saved["cancelled"])
            self.assertEqual(Path(r_saved["savedPath"]), chosen_dst.resolve())
            self.assertEqual(chosen_dst.read_bytes(), payload)

            # 3. Direct save into export_dir when ask_save_as=False with auto-dedupe ` (1)`
            runtime_paths.write_storage_pointer(state_dir, {"export_dir": str(export_dir), "ask_save_as": False})
            win.dialog_calls.clear()
            r_dir1 = api.save_work_as("w1", prefer_orig=False)
            r_dir2 = api.save_work_as("w1", prefer_orig=False)
            self.assertEqual(win.dialog_calls, [], "Direct export_dir save must not open Save-As dialog")
            self.assertTrue(r_dir1["ok"])
            self.assertTrue(r_dir2["ok"])
            p1 = Path(r_dir1["savedPath"])
            p2 = Path(r_dir2["savedPath"])
            self.assertEqual(p1.name, "20261231_大奶蛙_01-cap.png")
            self.assertEqual(p2.name, "20261231_大奶蛙_01-cap (1).png")
            self.assertEqual(p1.read_bytes(), payload)
            self.assertEqual(p2.read_bytes(), payload)

            # 4. When ask_save_as=True even with export_dir set -> opens Save-As pre-filled with export_dir
            runtime_paths.write_storage_pointer(state_dir, {"export_dir": str(export_dir), "ask_save_as": True})
            win.dialog_result = None
            with mock.patch.dict(sys.modules, {"webview": fake_webview}):
                r_ask = api.save_work_as("w1")
            self.assertTrue(r_ask["cancelled"])
            self.assertEqual(win.dialog_calls[-1]["kwargs"].get("directory"), str(export_dir))

            # 5. Disk full (ENOSPC) returns clear Chinese error and leaves no stray temp files
            runtime_paths.write_storage_pointer(state_dir, {"export_dir": str(export_dir), "ask_save_as": False})
            with mock.patch.object(desktop, "_atomic_stream_copy_file", side_effect=OSError(errno.ENOSPC, "no space")):
                r_full = api.save_work_as("w1")
            self.assertFalse(r_full["ok"])
            self.assertFalse(r_full["cancelled"])
            self.assertIn("空间已满", r_full["error"])

    def test_p2_export_zip_as_validation_timestamp_and_python_streaming(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            works_dir = (tmp_path / "works").resolve()
            state_dir = (tmp_path / "state").resolve()
            export_dir = (tmp_path / "exports").resolve()
            for d in (works_dir, state_dir, export_dir):
                d.mkdir(parents=True)

            stream_calls: list[tuple[list[str], Path]] = []

            def _fake_stream_zip(work_ids: list[str], dest_path: Path):
                stream_calls.append((list(work_ids), Path(dest_path)))
                Path(dest_path).write_bytes(b"PK\x05\x06" + b"\x00" * 18)
                return {
                    "ok": True,
                    "path": str(dest_path),
                    "writtenCount": len(work_ids),
                    "skippedCount": 1,
                    "bytesSize": 22,
                }

            server = types.SimpleNamespace(
                storage=types.SimpleNamespace(
                    data_dir=works_dir,
                    state_dir=state_dir,
                    stream_works_zip_to_path=_fake_stream_zip,
                )
            )
            fake_webview = types.ModuleType("webview")
            fake_webview.FileDialog = types.SimpleNamespace(OPEN=10, FOLDER=20, SAVE=30)

            win = _MockWindow()
            api = desktop.DesktopWindowAPI(data_dir=works_dir, server=server, state_dir=state_dir)
            api.attach(win)

            # Validation rejects empty, >100, non-list, and invalid IDs
            for bad_ids in (None, "w1", [], [f"w{i}" for i in range(101)], ["w1", "../bad"]):
                r_bad = api.export_zip_as(bad_ids)
                self.assertFalse(r_bad["ok"], f"Should reject {bad_ids!r}")
            self.assertEqual(stream_calls, [])

            # Save-As dialog uses timestamped default name `naiwa-pack-YYYYMMDD-HHMMSS.zip`
            # and forwards StudioStorage.stream_works_zip_to_path exact metadata (`writtenCount`, `skippedCount`, `bytesSize`)
            out_zip = tmp_path / "chosen_pack.zip"
            win.dialog_result = str(out_zip)
            with mock.patch.dict(sys.modules, {"webview": fake_webview}):
                r_ok = api.export_zip_as(["w1", "w2", "w1"])
            self.assertTrue(r_ok["ok"])
            self.assertFalse(r_ok["cancelled"])
            self.assertEqual(r_ok["writtenCount"], 2)
            self.assertEqual(r_ok["skippedCount"], 1)
            self.assertEqual(r_ok["bytesSize"], 22)
            self.assertEqual(Path(r_ok["savedPath"]), out_zip.resolve())
            self.assertTrue(out_zip.is_file())
            self.assertRegex(win.dialog_calls[-1]["kwargs"]["save_filename"], r"^naiwa-pack-\d{8}-\d{6}\.zip$")
            self.assertEqual(stream_calls[-1][0], ["w1", "w2"])

            # Legacy/alternate keys (`count`/`skipped`/`totalBytes`) also normalize cleanly
            def _legacy_stream_zip(wids: list[str], dst: Path) -> dict:
                Path(dst).write_bytes(b"PK\x05\x06" + b"\x00" * 18)
                return {"count": len(wids), "skipped": 0, "totalBytes": 22}

            server.storage.stream_works_zip_to_path = _legacy_stream_zip
            runtime_paths.write_storage_pointer(state_dir, {"export_dir": str(export_dir), "ask_save_as": False})
            r_alias = api.export_zip_as(["w1"], default_name="legacy_keys")
            self.assertTrue(r_alias["ok"])
            self.assertEqual(r_alias["writtenCount"], 1)
            self.assertEqual(r_alias["skippedCount"], 0)
            self.assertEqual(r_alias["bytesSize"], 22)

            # Restore exact StudioStorage shape & verify direct export_dir dedupe collisions
            server.storage.stream_works_zip_to_path = _fake_stream_zip
            r_d1 = api.export_zip_as(["w1"], default_name="我的合集")
            r_d2 = api.export_zip_as(["w1"], default_name="我的合集.zip")
            self.assertTrue(r_d1["ok"])
            self.assertTrue(r_d2["ok"])
            self.assertEqual(r_d1["writtenCount"], 1)
            self.assertEqual(r_d1["bytesSize"], 22)
            self.assertEqual(Path(r_d1["savedPath"]).name, "我的合集.zip")
            self.assertEqual(Path(r_d2["savedPath"]).name, "我的合集 (1).zip")

    def test_js_bridge_exposes_new_methods_and_blocks_private_and_dunder_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            api = desktop.DesktopWindowAPI(data_dir=tmp_path)
            bridge = desktop._create_js_bridge(api)

            for new_method in ("open_managed_folder", "restart_app", "reveal_work", "save_work_as", "export_zip_as"):
                self.assertTrue(hasattr(bridge, new_method), f"Missing allowlisted bridge method: {new_method}")

            for forbidden in (
                "_fallback_works_dir",
                "_fallback_state_dir",
                "_instance_lock",
                "_shutdown_server_cb",
                "_spawn_process_cb",
                "_current_works_dir",
                "_current_state_dir",
                "_pick_save_path",
            ):
                self.assertFalse(hasattr(bridge, forbidden), f"Bridge must hide {forbidden}")

            # Verify dunder traversal blocked on every newly added method too
            for method_name in ("open_managed_folder", "restart_app", "reveal_work", "save_work_as", "export_zip_as"):
                fn = getattr(bridge, method_name)
                with self.assertRaises(AttributeError):
                    getattr(fn.__globals__, "get")
                with self.assertRaises(AttributeError):
                    getattr(fn.__builtins__, "get")

            # Verify exposed plain functions work cleanly with default args via _create_js_bridge_functions
            fn_map = {fn.__name__: fn for fn in desktop._create_js_bridge_functions(api)}
            self.assertEqual(set(fn_map.keys()), set(desktop._JS_BRIDGE_ALLOWED_METHODS))
            self.assertFalse(fn_map["open_managed_folder"]("invalid")["ok"])
            self.assertFalse(fn_map["reveal_work"]("../bad")["ok"])
            self.assertFalse(fn_map["save_work_as"]("")["ok"])
            self.assertFalse(fn_map["export_zip_as"]([])["ok"])

            # Verify live pywebview js_bridge_call works with default args & blocks traversal on new methods
            try:
                import webview.util as wu  # type: ignore[import-not-found]
                from webview.window import Window  # type: ignore[import-not-found]
            except ImportError:
                wu = None
                Window = None

            if wu is not None and Window is not None:
                live_win = Window(
                    uid="bridge_test",
                    title="test",
                    url="http://127.0.0.1:18765/",
                    js_api=desktop._LockedEmptyJSAPI(),
                )
                self.assertTrue(desktop._expose_js_bridge(live_win, api))
                live_win.js_api_endpoint = None
                eval_results: list[str] = []
                eval_ev = threading.Event()
                live_win.run_js = lambda _code: None
                live_win.evaluate_js = lambda code: (eval_results.append(code), eval_ev.set())

                for fn_name, call_args in (
                    ("open_managed_folder", ["invalid"]),
                    ("reveal_work", ["../bad"]),
                    ("save_work_as", [""]),
                    ("export_zip_as", [[]]),
                ):
                    eval_ev.clear()
                    wu.js_bridge_call(live_win, fn_name, call_args, "c1")
                    self.assertTrue(eval_ev.wait(2.0), f"js_bridge_call({fn_name}) timed out")
                    self.assertIn('"ok": false', eval_results[-1])

                for attack in (
                    "reveal_work.__globals__.get",
                    "save_work_as.__builtins__.get",
                    "export_zip_as.__closure__.__repr__",
                    "restart_app.__dict__.update",
                    "open_managed_folder.__class__.__base__.__subclasses__",
                ):
                    eval_ev.clear()
                    wu.js_bridge_call(live_win, attack, [], "atk2")
                    self.assertFalse(eval_ev.wait(0.03), f"Live js_bridge_call executed attack: {attack}")


if __name__ == "__main__":
    unittest.main()
