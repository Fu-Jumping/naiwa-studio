"""Tests for app/fs_utils.py, app/runtime_paths.py, start.py, presets_loader.py, .gitignore & launcher BAT."""

from __future__ import annotations

import errno
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import start as launcher
from app import fs_utils, presets_loader, runtime_paths

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestFsUtils(unittest.TestCase):
    def test_replace_and_unlink_retry_on_windows_locks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            src = tdir / "src.tmp"
            dst = tdir / "dst.json"
            src.write_text("hello", encoding="utf-8")

            real_replace = os.replace
            calls = {"n": 0}

            def _flaky_replace(s, d):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise PermissionError("WinError 32 locked")
                return real_replace(s, d)

            with mock.patch("app.fs_utils.os.replace", side_effect=_flaky_replace):
                fs_utils.replace_file_with_retry(src, dst, retries=5, base_delay=0.001)
            self.assertEqual(calls["n"], 3)
            self.assertEqual(dst.read_text(encoding="utf-8"), "hello")

            # unlink_file_with_retry recovers from transient lock and supports ignore_errors=True
            ucalls = {"n": 0}
            real_unlink = Path.unlink

            def _flaky_unlink(p_self: Path, *args, **kwargs):
                ucalls["n"] += 1
                if ucalls["n"] < 2:
                    raise PermissionError("WinError 32 locked")
                return real_unlink(p_self, *args, **kwargs)

            with mock.patch.object(Path, "unlink", _flaky_unlink):
                self.assertTrue(fs_utils.unlink_file_with_retry(dst, retries=4, base_delay=0.001))
            self.assertFalse(dst.exists())

            locked = tdir / "locked.tmp"
            locked.write_bytes(b"123")
            with mock.patch.object(Path, "unlink", side_effect=PermissionError("permanently locked")):
                with self.assertLogs("naiwa.fs", level="WARNING"):
                    ok = fs_utils.unlink_file_with_retry(locked, retries=2, base_delay=0.001, ignore_errors=True)
            self.assertFalse(ok)
            self.assertTrue(locked.exists())

            # missing_ok=True returns True when already absent
            self.assertTrue(fs_utils.unlink_file_with_retry(tdir / "missing.tmp", missing_ok=True))

    def test_cross_drive_atomic_move_exdev_and_locked_source_unlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            src = tdir / "from_c" / "video.mp4"
            dst = tdir / "to_d" / "final.mp4"
            src.parent.mkdir()
            src.write_bytes(b"MP4-PAYLOAD-1234567890")

            real_replace = os.replace

            def _exdev_on_src(s, d):
                if Path(s) == src:
                    raise OSError(errno.EXDEV, "Invalid cross-device link")
                return real_replace(s, d)

            # Even if source unlink stays locked after commit, target MUST succeed cleanly!
            with (
                mock.patch("app.fs_utils.os.replace", side_effect=_exdev_on_src),
                mock.patch("app.fs_utils.unlink_file_with_retry", return_value=False) as m_unlink,
            ):
                fs_utils.cross_drive_atomic_move(src, dst, retries=3)
            self.assertEqual(dst.read_bytes(), b"MP4-PAYLOAD-1234567890")
            m_unlink.assert_called_once()
            self.assertTrue(m_unlink.call_args.kwargs.get("ignore_errors"))

            # Non-EXDEV error (e.g. ENOENT) propagates immediately without copying
            with self.assertRaises(FileNotFoundError):
                fs_utils.cross_drive_atomic_move(tdir / "missing.bin", tdir / "out.bin", retries=2)

    def test_atomic_write_and_cleanup_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            target = tdir / "nested" / "config.json"
            fs_utils.atomic_write_text(target, '{"ok": true}\n')
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}\n')

            with mock.patch("app.fs_utils.replace_file_with_retry", side_effect=PermissionError("blocked")):
                with self.assertRaises(PermissionError):
                    fs_utils.atomic_write_bytes(target, b"corrupt")
            # Original file preserved and zero .tmp leftovers
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}\n')
            self.assertEqual(list(target.parent.glob("*.tmp")), [])

    def test_probe_dir_writable_and_short_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ok, reason = fs_utils.probe_dir_writable(tdir, create=False)
            self.assertTrue(ok)
            self.assertEqual(reason, "")
            self.assertEqual(list(tdir.glob(".naiwa_write_probe_*.tmp")), [])

            # create=False MUST NOT silently create missing directory
            missing = tdir / "missing_dir"
            ok_m, msg_m = fs_utils.probe_dir_writable(missing, create=False)
            self.assertFalse(ok_m)
            self.assertFalse(missing.exists())
            self.assertIn("不存在", msg_m)

            # create=True creates and probes cleanly
            ok_c, msg_c = fs_utils.probe_dir_writable(missing, create=True)
            self.assertTrue(ok_c)
            self.assertEqual(msg_c, "")
            self.assertTrue(missing.is_dir())

            # File blocking directory returns clear Chinese reason
            blocker = tdir / "not_a_dir"
            blocker.write_text("file", encoding="utf-8")
            ok_b, msg_b = fs_utils.probe_dir_writable(blocker, create=True)
            self.assertFalse(ok_b)
            self.assertIn("同名文件", msg_b)

            # ENOSPC vs PermissionError produce distinct plain-Chinese messages
            with mock.patch("app.fs_utils.os.open", side_effect=OSError(errno.ENOSPC, "full")):
                ok_sp, msg_sp = fs_utils.probe_dir_writable(tdir, create=False)
            self.assertFalse(ok_sp)
            self.assertIn("空间已满", msg_sp)

            with mock.patch("app.fs_utils.os.open", side_effect=PermissionError("denied")):
                ok_pe, msg_pe = fs_utils.probe_dir_writable(tdir, create=False)
            self.assertFalse(ok_pe)
            self.assertIn("权限", msg_pe)

            # get_windows_short_path returns non-empty string for existing & original for missing
            sp = fs_utils.get_windows_short_path(tdir)
            self.assertTrue(sp)
            miss_p = tdir / "does_not_exist"
            self.assertEqual(fs_utils.get_windows_short_path(miss_p), str(miss_p))


class TestRuntimePathsAndStart(unittest.TestCase):
    def test_extended_local_vs_unc_and_safe_home_dir(self) -> None:
        self.assertTrue(runtime_paths.is_extended_local_path(r"\\?\C:\Users\Alice\naiwa"))
        self.assertTrue(runtime_paths.is_extended_local_path(r"\\?\d:\data"))
        self.assertFalse(runtime_paths.is_extended_local_path(r"\\?\UNC\server\share\naiwa"))
        self.assertFalse(runtime_paths.is_extended_local_path(r"\\server\share\naiwa"))

        self.assertFalse(runtime_paths.is_unc_path(r"\\?\C:\Users\Alice\naiwa"))
        self.assertTrue(runtime_paths.is_unc_path(r"\\?\UNC\server\share\naiwa"))
        self.assertTrue(runtime_paths.is_unc_path(r"\\server\share\naiwa"))
        self.assertTrue(runtime_paths.is_unc_path(r"//server/share/naiwa"))
        self.assertFalse(runtime_paths.is_unc_path(r"D:\naiwa"))

        with (
            mock.patch.object(Path, "home", side_effect=RuntimeError("no home")),
            mock.patch.dict(os.environ, {"USERPROFILE": "", "HOME": ""}, clear=False),
        ):
            self.assertIsNone(runtime_paths.safe_home_dir())

    def test_two_root_state_pointer_precedence_portable_relative_and_dotenv_b01_b02(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            repo = tpath / "repo"
            repo.mkdir()
            # Source mode state root -> <repo>/_local/studio_state
            self.assertEqual(runtime_paths.get_app_state_root(repo), (repo / "_local" / "studio_state").resolve())

            # Frozen non-portable vs portable state root & dotenv candidates (B-01)
            meipass = tpath / "_internal"
            exe_dir = tpath / "app_exe"
            local_app = tpath / "LocalApp"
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
                state_std = runtime_paths.get_app_state_root()
                self.assertEqual(state_std, (local_app / "NaiwaStudio").resolve())

                # B-01: Frozen non-portable dotenv is STRICTLY [exe_dir/.env, state_root/.env] — NEVER custom dd.parent/.env!
                foreign_dd = tpath / "foreign_parent" / "my_data"
                envs_std = runtime_paths.get_dotenv_candidates(data_dir=foreign_dd)
                self.assertEqual(envs_std, [(exe_dir / ".env").resolve(), (state_std / ".env").resolve()])
                self.assertNotIn((foreign_dd.parent / ".env").resolve(), envs_std)

                # Storage pointer write/read + precedence (CLI > env > pointer > default)
                ptr_works = tpath / "custom_works"
                ptr_works.mkdir()
                runtime_paths.write_storage_pointer(
                    state_std,
                    {
                        "works_dir": str(ptr_works),
                        "recent_works_dirs": [str(tpath / f"r{i}") for i in range(8)],
                        "folder_layout": "monthly",
                        "naming_preset": "date_char_style_title_id",
                        "ask_save_as": True,
                    },
                )
                loaded_ptr = runtime_paths.read_storage_pointer(state_std)
                self.assertEqual(Path(loaded_ptr["works_dir"]).resolve(), ptr_works.resolve())
                self.assertEqual(len(loaded_ptr["recent_works_dirs"]), 5)
                self.assertEqual(loaded_ptr["folder_layout"], "monthly")
                self.assertTrue(loaded_ptr["ask_save_as"])

                info_ptr = runtime_paths.resolve_works_dir_info()
                self.assertEqual(info_ptr["works_dir"], ptr_works.resolve())
                self.assertEqual(info_ptr["source"], "pointer")
                self.assertFalse(info_ptr["pointer_missing"])
                self.assertFalse(info_ptr["managed_by_env"])

                # Missing pointer directory flagged without creating it
                missing_ptr = tpath / "unmounted_drive_works"
                runtime_paths.write_storage_pointer(state_std, {"works_dir": str(missing_ptr)})
                info_miss = runtime_paths.resolve_works_dir_info()
                self.assertEqual(info_miss["source"], "pointer")
                self.assertTrue(info_miss["pointer_missing"])
                self.assertFalse(missing_ptr.exists())

                # B-02: Quoted env path stripped & relative env path anchored to app_dir (NEVER os.getcwd()!)
                os.environ["NAIWA_DATA_DIR"] = '"rel_env_data"'
                info_env = runtime_paths.resolve_works_dir_info()
                self.assertEqual(info_env["source"], "env")
                self.assertTrue(info_env["managed_by_env"])
                self.assertEqual(info_env["works_dir"], (exe_dir / "rel_env_data").resolve())

                # CLI --data-dir beats env & pointer
                info_cli = runtime_paths.resolve_works_dir_info(cli_data_dir='"cli_rel_data"')
                self.assertEqual(info_cli["source"], "cli")
                self.assertEqual(info_cli["works_dir"], (exe_dir / "cli_rel_data").resolve())
                os.environ.pop("NAIWA_DATA_DIR", None)

                # Portable mode: state_root -> <exe_dir>/studio_local, dotenv -> ONLY [exe_dir/.env],
                # and storage.json stores in-exe works_dir relatively so drive-letter changes keep working!
                (exe_dir / "portable.flag").write_text("", encoding="utf-8")
                state_port = runtime_paths.get_app_state_root()
                self.assertEqual(state_port, (exe_dir / "studio_local").resolve())
                self.assertEqual(runtime_paths.get_dotenv_candidates(), [(exe_dir / ".env").resolve()])

                port_works = exe_dir / "my_portable_works"
                port_works.mkdir()
                ptr_file = runtime_paths.write_storage_pointer(state_port, {"works_dir": str(port_works)})
                raw_json = json.loads(ptr_file.read_text(encoding="utf-8"))
                self.assertEqual(raw_json["works_dir"], "my_portable_works")
                reloaded_port = runtime_paths.read_storage_pointer(state_port)
                self.assertEqual(Path(reloaded_port["works_dir"]), port_works.resolve())

    def test_single_instance_lock_matches_desktop_mutex_name(self) -> None:
        import desktop

        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            d1 = Path(tmp1) / "w1"
            d2 = Path(tmp2) / "w2"
            d1.mkdir()
            d2.mkdir()
            self.assertEqual(runtime_paths.instance_mutex_name(d1), desktop._instance_mutex_name(d1))

            lock_a = runtime_paths.SingleInstanceLock(d1)
            lock_b = runtime_paths.SingleInstanceLock(d1)
            lock_c = runtime_paths.SingleInstanceLock(d2)
            self.assertTrue(lock_a.acquire())
            try:
                self.assertFalse(lock_b.acquire())
                self.assertTrue(lock_c.acquire())
                lock_c.release()
            finally:
                lock_a.release()
            self.assertTrue(lock_b.acquire())
            lock_b.release()

    def test_filename_sanitizer_and_export_builder(self) -> None:
        # Illegal chars, BiDi/control chars, trailing dots/spaces, reserved names, max_len <= 64
        self.assertEqual(runtime_paths.sanitize_filename_stem("CON"), "naiwa_CON")
        self.assertEqual(runtime_paths.sanitize_filename_stem("nul.txt"), "naiwa_nul.txt")
        self.assertEqual(runtime_paths.sanitize_filename_stem("COM1 "), "naiwa_COM1")
        self.assertEqual(runtime_paths.sanitize_filename_stem("a<b>c:d/e\\f|g?h*i#j%k...  "), "a_b_c_d_e_f_g_h_i_j_k")
        self.assertEqual(runtime_paths.sanitize_filename_stem("hi\u202e\x07world"), "hiworld")
        long_stem = runtime_paths.sanitize_filename_stem("奶蛙" * 80, max_len=64)
        self.assertLessEqual(len(long_stem), 64)

        fn_orig = runtime_paths.build_work_export_filename(
            work_id="w_1234567890ab",
            ext=".jpg",
            preset="date_char_id",
            date_str="20261231",
            char_name="大奶蛙",
            variant_suffix="orig",
        )
        self.assertEqual(fn_orig, "20261231_大奶蛙_567890ab-orig.jpg")

        fn_cap = runtime_paths.build_work_export_filename(
            work_id="w_1234567890ab",
            ext="mp4",
            preset="date_char_id",
            date_str="20261231",
            char_name="大奶蛙",
            variant_suffix="-cap",
        )
        self.assertEqual(fn_cap, "20261231_大奶蛙_567890ab-cap.mp4")

        # Allowlisted custom template blocks attribute traversal and falls back cleanly if empty
        fn_custom = runtime_paths.build_work_export_filename(
            work_id="w_abcd1234",
            ext="png",
            preset="custom",
            custom_template="{date}-{id.__class__}-{char}-{unknown}",
            date_str="20261231",
            char_name="奶蛋",
        )
        self.assertNotIn("class", fn_custom)
        self.assertTrue(fn_custom.endswith(".png"))

        fn_empty_fb = runtime_paths.build_work_export_filename(
            work_id="w_efgh5678",
            ext="webp",
            preset="custom",
            custom_template="???***...",
            variant_suffix="orig",
        )
        self.assertEqual(fn_empty_fb, "naiwa_efgh5678-orig.webp")

    def test_start_dotenv_n04_windows_paths_and_utf32_bom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            env_win = tdir / "win.env"
            env_win.write_text(
                'WIN_TRAIL="D:\\NaiwaData\\"\n'
                'WIN_ROOT="D:\\"\n'
                'WIN_UNC="\\\\server\\share\\naiwa"\n'
                'WIN_EXT="\\\\?\\D:\\LongDir\\"\n'
                'WIN_TRAIL_COMMENT="D:\\NaiwaData\\" # trailing\n'
                "UNQ_HASH_PATH=D:\\Projects #1\\naiwa\n"
                "UNQ_HASH_LEAF=D:\\Projects #1\n"
                "UNQ_PATH_COMMENT=D:\\NaiwaData # inline comment\n"
                "SINGLE_APOS='D:\\Bob's Files\\naiwa'\n"
                "SINGLE_APOS_COMMENT='D:\\Bob's Files\\naiwa' # don't break\n"
                'ESC_NORMAL="say \\"hi\\"\\\\end"\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                launcher.load_dotenv(env_win)
                self.assertEqual(os.environ["WIN_TRAIL"], "D:\\NaiwaData\\")
                self.assertEqual(os.environ["WIN_ROOT"], "D:\\")
                self.assertEqual(os.environ["WIN_UNC"], r"\\server\share\naiwa")
                self.assertEqual(os.environ["WIN_EXT"], "\\\\?\\D:\\LongDir\\")
                self.assertEqual(os.environ["WIN_TRAIL_COMMENT"], "D:\\NaiwaData\\")
                self.assertEqual(os.environ["UNQ_HASH_PATH"], r"D:\Projects #1\naiwa")
                self.assertEqual(os.environ["UNQ_HASH_LEAF"], r"D:\Projects #1")
                self.assertEqual(os.environ["UNQ_PATH_COMMENT"], r"D:\NaiwaData")
                self.assertEqual(os.environ["SINGLE_APOS"], r"D:\Bob's Files\naiwa")
                self.assertEqual(os.environ["SINGLE_APOS_COMMENT"], r"D:\Bob's Files\naiwa")
                self.assertEqual(os.environ["ESC_NORMAL"], 'say "hi"\\end')

            # UTF-32-LE & UTF-32-BE BOMs must decode cleanly without embedded NUL crash!
            for enc_name in ("utf-32-le", "utf-32-be"):
                bom = b"\xff\xfe\x00\x00" if enc_name == "utf-32-le" else b"\x00\x00\xfe\xff"
                p32 = tdir / f"{enc_name}.env"
                p32.write_bytes(bom + "UTF32_OK=奶蛙32\n".encode(enc_name))
                with mock.patch.dict(os.environ, {}, clear=True):
                    launcher.load_dotenv(p32)
                    self.assertEqual(os.environ.get("UTF32_OK"), "奶蛙32")

    def test_start_main_env_order_cli_data_dir_lock_and_storage_errors(self) -> None:
        class _DummyServer:
            server_address = ("127.0.0.1", 19888)

            def serve_forever(self) -> None:
                return None

            def shutdown_workers(self, timeout: float = 3.0) -> None:
                return None

            def server_close(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            app_root = tpath / "app"
            state_dir = tpath / "state"
            app_root.mkdir()
            state_dir.mkdir()
            env_works = (tpath / "from_state_env").resolve()
            (state_dir / ".env").write_text(f'NAIWA_DATA_DIR="{env_works}"\n', encoding="utf-8")

            seen: list[Path] = []

            def _fake_create(host="127.0.0.1", port=8765, repo_root=None, data_dir=None):
                seen.append(data_dir)
                return _DummyServer()

            # B-01: state_root/.env sets NAIWA_DATA_DIR BEFORE resolving works_dir!
            with (
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch.object(launcher, "get_resource_root", return_value=app_root),
                mock.patch.object(launcher, "get_app_dir", return_value=app_root),
                mock.patch.object(launcher, "get_app_state_root", return_value=state_dir),
                mock.patch.object(launcher, "get_dotenv_candidates", return_value=[app_root / ".env", state_dir / ".env"]),
                mock.patch.object(launcher, "create_server", side_effect=_fake_create),
            ):
                os.environ.pop("NAIWA_DATA_DIR", None)
                rc = launcher.main(["--port", "0", "--no-browser"])
            self.assertEqual(rc, 0)
            self.assertEqual(seen, [env_works])

            # --data-dir overrides env
            cli_works = (tpath / "from_cli").resolve()
            seen.clear()
            with (
                mock.patch.dict(os.environ, {"NAIWA_DATA_DIR": str(env_works)}, clear=False),
                mock.patch.object(launcher, "get_resource_root", return_value=app_root),
                mock.patch.object(launcher, "get_app_dir", return_value=app_root),
                mock.patch.object(launcher, "get_app_state_root", return_value=state_dir),
                mock.patch.object(launcher, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(launcher, "create_server", side_effect=_fake_create),
            ):
                rc_cli = launcher.main(["--port", "0", "--no-browser", "--data-dir", str(cli_works)])
            self.assertEqual(rc_cli, 0)
            self.assertEqual(seen, [cli_works])

            # B-03: SingleInstanceLock rejects second start.py on same works_dir
            err_lock = io.StringIO()
            held_lock = runtime_paths.SingleInstanceLock(cli_works)
            self.assertTrue(held_lock.acquire())
            try:
                with (
                    mock.patch.object(sys, "stderr", err_lock),
                    mock.patch.object(launcher, "get_resource_root", return_value=app_root),
                    mock.patch.object(launcher, "get_app_dir", return_value=app_root),
                    mock.patch.object(launcher, "get_app_state_root", return_value=state_dir),
                    mock.patch.object(launcher, "get_dotenv_candidates", return_value=[]),
                    mock.patch.object(launcher, "create_server", side_effect=_fake_create) as m_srv,
                ):
                    rc_dup = launcher.main(["--port", "0", "--no-browser", "--data-dir", str(cli_works)])
                self.assertEqual(rc_dup, 1)
                self.assertIn("同一作品库目录", err_lock.getvalue())
                m_srv.assert_not_called()
            finally:
                held_lock.release()

            # B-04: Unwritable works_dir reports storage/permission error (NOT port occupied!)
            err_ro = io.StringIO()
            blocker_file = tpath / "file_blocking_works"
            blocker_file.write_text("not a dir", encoding="utf-8")
            with (
                mock.patch.object(sys, "stderr", err_ro),
                mock.patch.object(launcher, "get_resource_root", return_value=app_root),
                mock.patch.object(launcher, "get_app_dir", return_value=app_root),
                mock.patch.object(launcher, "get_app_state_root", return_value=state_dir),
                mock.patch.object(launcher, "get_dotenv_candidates", return_value=[]),
                mock.patch.object(launcher, "create_server", side_effect=_fake_create) as m_srv2,
            ):
                rc_ro = launcher.main(["--port", "0", "--no-browser", "--data-dir", str(blocker_file)])
            self.assertEqual(rc_ro, 1)
            self.assertIn("不可写入", err_ro.getvalue())
            self.assertNotIn("端口", err_ro.getvalue())
            m_srv2.assert_not_called()

    def test_presets_loader_utf8_bom_and_verify_assets(self) -> None:
        # Real repo passes verify_assets=True
        bundle = presets_loader.load_presets(REPO_ROOT, verify_assets=True)
        self.assertGreaterEqual(len(bundle.variants), 8)

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp) / "preset_bom_test"
            shutil.copytree(REPO_ROOT / "presets", troot / "presets")
            # Rewrite variants.json with UTF-8 BOM (Notepad-style)
            vpath = troot / "presets" / "variants.json"
            vpath.write_bytes(b"\xef\xbb\xbf" + vpath.read_bytes())
            # verify_assets=False succeeds on BOM JSON even without assets/ dir
            b_ok = presets_loader.load_presets(troot, verify_assets=False)
            self.assertEqual(len(b_ok.variants), len(bundle.variants))
            # verify_assets=True fails cleanly when asset files are missing
            with self.assertRaises(ValueError) as ctx_miss:
                presets_loader.load_presets(troot, verify_assets=True)
            self.assertIn("缺失", str(ctx_miss.exception))

    def test_gitignore_and_launcher_bat_hardening(self) -> None:
        # W-17: .gitignore ignores .env.*, /settings.json, storage.json while keeping .env.example unignored
        for ignored_probe in (".env", ".env.prod", ".env.bak", "settings.json", "storage.json"):
            res = subprocess.run(
                ["git", "check-ignore", "-q", ignored_probe],
                cwd=REPO_ROOT,
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"Expected .gitignore to ignore {ignored_probe}")
        res_ex = subprocess.run(
            ["git", "check-ignore", "-q", ".env.example"],
            cwd=REPO_ROOT,
            check=False,
        )
        self.assertNotEqual(res_ex.returncode, 0, ".env.example must NOT be ignored")

        # N-12 + W-17: Launcher BAT forwards >9 args, routes desktop args to desktop.py, supports --no-pause, creates .venv
        bat_path = REPO_ROOT / "启动NaiwaStudio.bat"
        bat_text = bat_path.read_text(encoding="utf-8")
        self.assertIn("ORIG_CP", bat_text)
        self.assertIn("-m venv", bat_text)
        if sys.platform == "win32":
            with tempfile.TemporaryDirectory(prefix="naiwa_bat_w1_") as tmp:
                tdir = Path(tmp)
                shutil.copy2(bat_path, tdir / "启动NaiwaStudio.bat")
                shutil.copy2(REPO_ROOT / "requirements.txt", tdir / "requirements.txt")
                (tdir / "start.py").write_text(
                    "import sys; print('START_ARGS', sys.argv[1:]); raise SystemExit(0)\n",
                    encoding="utf-8",
                )
                (tdir / "desktop.py").write_text(
                    "import sys; print('DESKTOP_ARGS', sys.argv[1:]); raise SystemExit(0)\n",
                    encoding="utf-8",
                )
                env = os.environ.copy()
                env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"

                # >9 args after --browser MUST NOT be truncated
                many_args = [f"--k{i}" for i in range(12)]
                r_many = subprocess.run(
                    ["cmd.exe", "/d", "/c", str(tdir / "启动NaiwaStudio.bat"), "--no-pause", "--browser", *many_args],
                    text=True,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=str(tdir),
                    check=False,
                )
                self.assertEqual(r_many.returncode, 0, f"{r_many.stdout}\n{r_many.stderr}")
                self.assertIn(f"START_ARGS {many_args!r}", r_many.stdout)

                # Non-browser desktop flags (--debug, --data-dir) route to desktop.py when webview is available
                import importlib.util

                r_desk = subprocess.run(
                    ["cmd.exe", "/d", "/c", str(tdir / "启动NaiwaStudio.bat"), "--no-pause", "--debug", "--data-dir", "D:\\My Data"],
                    text=True,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=str(tdir),
                    check=False,
                )
                self.assertEqual(r_desk.returncode, 0, f"{r_desk.stdout}\n{r_desk.stderr}")
                if importlib.util.find_spec("webview") is not None:
                    self.assertIn("DESKTOP_ARGS ['--debug', '--data-dir', 'D:\\\\My Data']", r_desk.stdout)
                else:
                    self.assertIn("START_ARGS ['--debug', '--data-dir', 'D:\\\\My Data']", r_desk.stdout)


if __name__ == "__main__":
    unittest.main()
