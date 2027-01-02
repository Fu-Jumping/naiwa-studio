from __future__ import annotations

import errno
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

import requests
from PIL import Image

from app.presets_loader import load_presets
from app.runtime_paths import SingleInstanceLock, read_storage_pointer, write_storage_pointer
from app.server import create_server
from app.storage import StudioStorage, WorkStateConflictError
from tests._mock_cloud import LocalMockCloudServer

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_png_bytes(color: tuple[int, int, int] = (80, 160, 220), size: tuple[int, int] = (64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


class TestTwoRootStorageCore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.presets = load_presets(REPO_ROOT)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_backwards_compat_single_root_vs_two_root_split_and_settings_migration(self) -> None:
        # 1. Backwards-compat: passing only data_dir keeps state_dir == data_dir
        iso_dir = self.root / "isolated"
        st_iso = StudioStorage(REPO_ROOT, self.presets, data_dir=iso_dir)
        self.assertEqual(st_iso.state_dir, st_iso.data_dir)
        self.assertEqual(st_iso.tmp_dir, (iso_dir / "tmp").resolve())
        self.assertEqual(st_iso._settings_file, (iso_dir / "settings.json").resolve())

        # 2. Two-root split + one-time legacy settings.json migration (B-16)
        works_dir = self.root / "works_drive"
        state_dir = self.root / "state_drive"
        works_dir.mkdir(parents=True)
        legacy_cfg = {
            "cloud_api_base": "https://api.openai.com/v1",
            "cloud_api_key": "sk-legacy-upgrade-key-99887766",
            "local_qil_runtime_dir": str(self.root / "qil_rt"),
            "composer_deck_collapsed": True,
            "dismissed_update_tag": "v2.9.9",
        }
        (works_dir / "settings.json").write_text(json.dumps(legacy_cfg), encoding="utf-8")

        st = StudioStorage(REPO_ROOT, self.presets, data_dir=works_dir, state_dir=state_dir)
        self.assertEqual(st.data_dir, works_dir.resolve())
        self.assertEqual(st.state_dir, state_dir.resolve())
        self.assertEqual(st.tmp_dir, (state_dir / "tmp").resolve())
        self.assertEqual(st.outputs_dir, (works_dir / "outputs").resolve())
        self.assertTrue((state_dir / "settings.json").is_file())
        internal = st.get_internal_settings()
        self.assertEqual(internal["cloud_api_key"], "sk-legacy-upgrade-key-99887766")
        self.assertEqual(internal["local_qil_runtime_dir"], str(self.root / "qil_rt"))
        self.assertTrue(internal["composer_deck_collapsed"])
        self.assertEqual(internal["dismissed_update_tag"], "v2.9.9")

        # 3. media_roots routes data/tmp/* to state_dir/tmp and data/outputs/* to works_dir/outputs
        tmp_img = state_dir / "tmp" / "cc_prev_two_root.png"
        tmp_img.write_bytes(_make_png_bytes())
        out_img = works_dir / "outputs" / "out_two_root.png"
        out_img.write_bytes(_make_png_bytes())
        self.assertEqual(st.resolve_media_url("data/tmp/cc_prev_two_root.png"), tmp_img.resolve())
        self.assertEqual(st.resolve_media_url("data/outputs/out_two_root.png"), out_img.resolve())

    def test_skip_startup_prune_seed_demo_and_readonly_sessions_init(self) -> None:
        # B-11: skip_startup_prune=True and seed_demo=False must NOT delete orphans or write demo sessions
        d = self.root / "inspect_only"
        (d / "outputs").mkdir(parents=True)
        orphan = d / "outputs" / "old_orphan.png"
        orphan.write_bytes(_make_png_bytes())
        old_ts = time.time() - 72 * 3600
        os.utime(orphan, (old_ts, old_ts))

        st_safe = StudioStorage(
            REPO_ROOT,
            self.presets,
            data_dir=d,
            skip_startup_prune=True,
            seed_demo=False,
        )
        self.assertTrue(orphan.is_file())
        self.assertEqual(st_safe.list_sessions(), [])
        self.assertFalse((d / "sessions.json").exists())

        # W-04: Read-only data_dir on initial sessions.json seed does NOT crash uncaught
        ro_dir = self.root / "ro_works"
        ro_dir.mkdir(parents=True)
        orig_atomic = StudioStorage._atomic_write_json

        def _fail_sessions_seed(self_st: StudioStorage, path: Path, payload: Any) -> None:
            if path.name == "sessions.json":
                raise PermissionError("read-only folder")
            return orig_atomic(self_st, path, payload)

        with mock.patch.object(StudioStorage, "_atomic_write_json", _fail_sessions_seed):
            st_ro = StudioStorage(REPO_ROOT, self.presets, data_dir=ro_dir)
        health = st_ro.get_storage_health()
        self.assertFalse(health["ok"])
        self.assertIn("sessions.json", health["readonlyFiles"])
        self.assertGreaterEqual(len(st_ro.list_sessions()), 1)

    def test_pair_write_enospc_preflight_retry_read_and_rollback_reload(self) -> None:
        d = self.root / "pair_test"
        st = StudioStorage(REPO_ROOT, self.presets, data_dir=d)
        orig_sessions = st._sessions_file.read_bytes()

        # 1. ENOSPC disk space check fails BEFORE writing either file
        tiny_usage = shutil._ntuple_diskusage(total=1000, used=999, free=1)
        with mock.patch("app.storage.shutil.disk_usage", return_value=tiny_usage):
            with self.assertRaises(OSError) as ctx:
                with st._lock:
                    st._atomic_write_pair_locked(
                        st._sessions_file,
                        [{"id": "s_should_not_write", "runs": []}],
                        st._trash_file,
                        [{"id": "tr_should_not_write"}],
                    )
        self.assertEqual(ctx.exception.errno, errno.ENOSPC)
        self.assertEqual(st._sessions_file.read_bytes(), orig_sessions)
        self.assertFalse(st._trash_file.exists())

        # 2. Transient WinError 32 on first_path.read_bytes() retries and succeeds
        orig_read_bytes = Path.read_bytes
        hits = {"n": 0}

        def _flaky_read_bytes(p_self: Path) -> bytes:
            if p_self == st._sessions_file and hits["n"] < 2:
                hits["n"] += 1
                err = PermissionError("sharing violation")
                err.winerror = 32  # type: ignore[attr-defined]
                raise err
            return orig_read_bytes(p_self)

        with mock.patch.object(Path, "read_bytes", _flaky_read_bytes):
            with st._lock:
                st._atomic_write_pair_locked(
                    st._sessions_file,
                    st._sessions,
                    st._trash_file,
                    [],
                )
        self.assertEqual(hits["n"], 2)

        # 3. Rollback failure reloads disk state rather than leaving silent memory/disk divergence
        disk_sessions_only = [{"id": "s_on_disk", "title": "磁盘真值", "runs": [], "activeRunIndex": 0}]
        from app import storage as _st_mod
        orig_awb = _st_mod.atomic_write_bytes
        awb_calls = {"n": 0}

        def _awb_fail_second_and_rollback(dst: Path, data: bytes, **kw: Any) -> None:
            awb_calls["n"] += 1
            if awb_calls["n"] == 1:
                # 1st call: writing first_path (sessions.json) succeeds on disk!
                return orig_awb(dst, data, **kw)
            # 2nd call (trash.json) AND 3rd call (rollback of sessions.json) both fail with ENOSPC!
            raise OSError(errno.ENOSPC, "disk full during second write / rollback")

        with mock.patch("app.storage.atomic_write_bytes", side_effect=_awb_fail_second_and_rollback):
            with self.assertRaises(OSError):
                with st._lock:
                    st._atomic_write_pair_locked(
                        st._sessions_file,
                        disk_sessions_only,
                        st._trash_file,
                        [{"id": "tr_1"}],
                    )
        self.assertGreaterEqual(awb_calls["n"], 3)
        # In-memory state was reloaded from disk (no silent divergence!)
        self.assertEqual([s["id"] for s in st.list_sessions()], ["s_on_disk"])

    def test_b20_ffmpeg_reanchor_and_w14_from_env_flags(self) -> None:
        works_dir = self.root / "w_ff"
        state_dir = self.root / "s_ff"
        managed_ff = state_dir / "tools" / "ffmpeg" / "ffmpeg.exe"
        managed_ff.parent.mkdir(parents=True, exist_ok=True)
        managed_ff.write_bytes(b"MZFAKEFF")

        # Old absolute path on missing drive E:\ -> auto-reanchors to state_dir/tools/ffmpeg/ffmpeg.exe
        (state_dir / "settings.json").write_text(
            json.dumps({"ffmpeg_path": r"Z:\old_usb\studio_local\tools\ffmpeg\ffmpeg.exe"}),
            encoding="utf-8",
        )
        st = StudioStorage(REPO_ROOT, self.presets, data_dir=works_dir, state_dir=state_dir)
        self.assertEqual(Path(st.get_internal_settings()["ffmpeg_path"]).resolve(), managed_ff.resolve())

        # W-14 *_from_env booleans
        with mock.patch.dict(
            os.environ,
            {
                "NAIWA_QIL_PATH": r"D:\env\qil.exe",
                "NAIWA_SDCPP_PATH": r"D:\env\sd-cli.exe",
                "NAIWA_SDCPP_MODELS_DIR": r"D:\env\models",
                "NAIWA_FFMPEG_PATH": r"D:\env\ffmpeg.exe",
            },
            clear=False,
        ):
            st_env = StudioStorage(REPO_ROOT, self.presets, data_dir=self.root / "env_flags")
            pub = st_env.get_public_settings()
            self.assertTrue(pub["local_qil_path_from_env"])
            self.assertTrue(pub["local_sdcpp_path_from_env"])
            self.assertTrue(pub["local_sdcpp_models_dir_from_env"])
            self.assertTrue(pub["ffmpeg_path_from_env"])

    def test_b05_sidecar_preserved_on_unlink_fail_and_custom_chars_orphan_sweep(self) -> None:
        d = self.root / "b05_test"
        st = StudioStorage(REPO_ROOT, self.presets, data_dir=d)
        img_p = st.outputs_dir / "locked_img.png"
        sc_p = st.outputs_dir / "locked_img.json"
        img_p.write_bytes(_make_png_bytes())
        sc_p.write_text('{"prompt": "keep"}', encoding="utf-8")

        # When primary unlink fails, .json sidecar MUST NOT be deleted
        with mock.patch("app.storage.unlink_file_with_retry", return_value=False):
            with st._lock:
                st._safe_unlink_data_urls_locked(["data/outputs/locked_img.png"])
        self.assertTrue(img_p.is_file())
        self.assertTrue(sc_p.is_file())

        # Orphan custom_chars/<cid>/ directory older than grace window is swept, live one kept
        orphan_cc = st.custom_chars_dir / "custom_orphan_old"
        orphan_cc.mkdir(parents=True)
        (orphan_cc / "sheet.png").write_bytes(_make_png_bytes())
        old_ts = time.time() - 72 * 3600
        os.utime(orphan_cc / "sheet.png", (old_ts, old_ts))
        os.utime(orphan_cc, (old_ts, old_ts))

        fresh_cc = st.custom_chars_dir / "custom_orphan_fresh"
        fresh_cc.mkdir(parents=True)
        (fresh_cc / "sheet.png").write_bytes(_make_png_bytes())

        removed = st._prune_stale_orphan_custom_chars(max_age_sec=24 * 3600)
        self.assertEqual(removed, 1)
        self.assertFalse(orphan_cc.exists())
        self.assertTrue(fresh_cc.is_dir())

    def test_b17_b29_orphan_sweep_with_pending_video_job_and_json_sidecar_sweep(self) -> None:
        d = self.root / "b17_test"
        st = StudioStorage(REPO_ROOT, self.presets, data_dir=d)
        old_ts = time.time() - 72 * 3600

        # Active pending cloud_video_jobs record referencing local_mp4_path
        kept_mp4 = st.outputs_dir / "vid_pending_keep.mp4"
        kept_mp4.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"0" * 64)
        os.utime(kept_mp4, (old_ts, old_ts))
        st.save_cloud_video_job(
            {
                "job_id": "vjob_keep_1",
                "task_id": "t_1",
                "provider": "dashscope_wan",
                "model": "wan2.6-i2v-flash",
                "local_mp4_path": "vid_pending_keep.mp4",
                "submitted_at": time.time(),
            }
        )

        # Unrelated stale orphan image + orphaned .json sidecar with no companion image
        stale_img = st.outputs_dir / "stale_orphan_out.png"
        stale_img.write_bytes(_make_png_bytes())
        os.utime(stale_img, (old_ts, old_ts))
        orphan_sc = st.outputs_dir / "dangling_sidecar.json"
        orphan_sc.write_text('{"orphan": true}', encoding="utf-8")
        os.utime(orphan_sc, (old_ts, old_ts))

        removed = st._prune_stale_orphan_outputs(max_age_sec=24 * 3600)
        self.assertGreaterEqual(removed, 2)
        self.assertTrue(kept_mp4.is_file(), "local_mp4_path from cloud_video_jobs must be protected!")
        self.assertFalse(stale_img.exists(), "Unrelated stale orphan must still be swept despite pending video job!")
        self.assertFalse(orphan_sc.exists(), "Orphaned .json sidecar without companion image must be swept!")

    def test_b22_partial_corrupt_rewrites_clean_and_caps_backups_at_5(self) -> None:
        d = self.root / "b22_test"
        d.mkdir(parents=True)
        (d / "sessions.json").write_text(
            json.dumps([{"bad": 1}, {"id": "s_clean", "title": "干净会话", "runs": [], "activeRunIndex": 0}]),
            encoding="utf-8",
        )
        st1 = StudioStorage(REPO_ROOT, self.presets, data_dir=d)
        self.assertEqual([s["id"] for s in st1.list_sessions()], ["s_clean"])
        baks_1 = list(d.glob("sessions.json.corrupt.*.bak"))
        self.assertEqual(len(baks_1), 1)

        # 2nd restart must NOT create another .corrupt.*.bak!
        st2 = StudioStorage(REPO_ROOT, self.presets, data_dir=d)
        self.assertEqual([s["id"] for s in st2.list_sessions()], ["s_clean"])
        baks_2 = list(d.glob("sessions.json.corrupt.*.bak"))
        self.assertEqual(len(baks_2), 1)

        # Backup rotation keeps at most 5 .corrupt.*.bak files per JSON file
        for i in range(8):
            st2._backup_corrupt_file(st2._sessions_file, f"test_{i}")
        baks_final = list(d.glob("sessions.json.corrupt.*.bak"))
        self.assertLessEqual(len(baks_final), 5)

    def test_p2_monthly_layout_recursive_orphan_sweep_and_export_helpers(self) -> None:
        works_dir = self.root / "p2_works"
        state_dir = self.root / "p2_state"
        st = StudioStorage(REPO_ROOT, self.presets, data_dir=works_dir, state_dir=state_dir)
        st.update_storage_preferences(
            {
                "folderLayout": "monthly",
                "namingPreset": "date_char_style_title_id",
            }
        )
        self.assertEqual(st.get_folder_layout(), "monthly")

        # Allocate in monthly layout -> outputs/YYYY-MM/<name>
        ym = time.strftime("%Y-%m")
        out_p, out_url = st.allocate_media_path("outputs", "gen_monthly_test.jpg")
        self.assertIn(f"/{ym}/", out_url)
        self.assertTrue(out_p.parent.name == ym)
        Image.new("RGB", (64, 64), (10, 200, 90)).save(out_p, "JPEG")
        out_sc = out_p.with_suffix(".json")
        out_sc.write_text('{"monthly": true}', encoding="utf-8")

        sess = st.create_session({"title": "月度整理测试", "charIds": ["naidan"], "worldId": "amber_noir_film"})
        _, rid, _, _ = st.begin_run_in_session(sess["id"], {"kind": "single", "charIds": ["naidan"]})
        st.append_item_to_run(
            sess["id"],
            rid,
            {
                "id": "w_mon_001",
                "charId": "naidan",
                "charName": "奶蛋",
                "label": "奶蛋",
                "image": out_url,
                "starred": False,
                "captionStyle": "none",
                "captionText": "",
                "captionConfig": None,
                "captionedImage": "",
            },
        )

        # Apply caption -> stored under captioned/YYYY-MM/ with 8-hex suffix
        cap_item = st.apply_work_caption("w_mon_001", "redbar", "按月归档")
        self.assertIsNotNone(cap_item)
        self.assertIn(f"data/captioned/{ym}/cap_w_mon_001_", cap_item["captionedImage"])

        # resolve_work_file_for_export preserves real .jpg extension + -orig/-cap suffix
        exp_orig = st.resolve_work_file_for_export("w_mon_001", prefer_orig=True)
        exp_cap = st.resolve_work_file_for_export("w_mon_001", prefer_orig=False)
        self.assertTrue(exp_orig["isOrig"])
        self.assertTrue(exp_orig["filename"].endswith("-orig.jpg"))
        self.assertEqual(exp_orig["mime"], "image/jpeg")
        self.assertFalse(exp_cap["isOrig"])
        self.assertTrue(exp_cap["filename"].endswith("-cap.png"))
        self.assertIn("奶蛋", exp_cap["filename"])

        # stream_works_zip_to_path writes directly & atomically with naming preset, checks ENOSPC & cancel_check
        dest_zip = self.root / "exported_pack.zip"
        z_res = st.stream_works_zip_to_path(["w_mon_001"], dest_zip)
        self.assertTrue(z_res["ok"])
        self.assertEqual(z_res["writtenCount"], 1)
        self.assertTrue(dest_zip.is_file())
        with zipfile.ZipFile(dest_zip, "r") as zf:
            names = zf.namelist()
            self.assertEqual(len(names), 1)
            self.assertTrue(names[0].endswith("-cap.png"))

        # cancel_check aborts cleanly and leaves no temp file
        cancel_zip = self.root / "cancelled_pack.zip"
        with self.assertRaises(InterruptedError):
            st.stream_works_zip_to_path(["w_mon_001"], cancel_zip, cancel_check=lambda: True)
        self.assertFalse(cancel_zip.exists())

        # W-11 disk space pre-check fails fast with ENOSPC before creating ZIP
        tiny_usage = shutil._ntuple_diskusage(total=1000, used=999, free=1)
        with mock.patch("app.storage.shutil.disk_usage", return_value=tiny_usage):
            with self.assertRaises(OSError) as z_exc:
                st.stream_works_zip_to_path(["w_mon_001"], self.root / "no_space.zip")
        self.assertEqual(z_exc.exception.errno, errno.ENOSPC)

        # Recursive orphan sweep inside outputs/YYYY-MM/ removes stale unreferenced files + sidecar, keeps live!
        stale_monthly = st.outputs_dir / ym / "stale_monthly_orphan.png"
        stale_monthly.write_bytes(_make_png_bytes())
        stale_monthly_sc = stale_monthly.with_suffix(".json")
        stale_monthly_sc.write_text('{"stale": 1}', encoding="utf-8")
        old_ts = time.time() - 72 * 3600
        os.utime(stale_monthly, (old_ts, old_ts))
        os.utime(stale_monthly_sc, (old_ts, old_ts))

        swept = st._prune_stale_orphan_outputs(max_age_sec=24 * 3600)
        self.assertGreaterEqual(swept, 1)
        self.assertFalse(stale_monthly.exists())
        self.assertFalse(stale_monthly_sc.exists())
        self.assertTrue(out_p.is_file(), "Live monthly work must be preserved")

        # Hard-deleting live monthly work also deletes its .json sidecar under outputs/YYYY-MM/
        st.delete_works(["w_mon_001"], hard=True)
        self.assertFalse(out_p.exists())
        self.assertFalse(out_sc.exists())

    def test_n11_delete_custom_character_rejects_dot_and_preserves_char_name(self) -> None:
        d = self.root / "n11_b21"
        st = StudioStorage(REPO_ROOT, self.presets, data_dir=d)
        prev = st.tmp_dir / "cc_prev_n11.png"
        prev.write_bytes(_make_png_bytes(size=(256, 256)))
        rec = st.save_custom_character("奶企鹅", "圆滚滚", "naiwa", prev)
        cid = rec["id"]

        # Inject a work referencing this custom character (WITHOUT pre-stamped charName)
        sess = st.create_session({"title": "自创测试", "charIds": [cid]})
        _, rid, _, _ = st.begin_run_in_session(sess["id"], {"kind": "single", "charIds": [cid]})
        img_p = st.outputs_dir / "cc_work.png"
        img_p.write_bytes(_make_png_bytes())
        st.append_item_to_run(
            sess["id"],
            rid,
            {"id": "w_cc_b21", "charId": cid, "label": "方案 #1", "image": "data/outputs/cc_work.png"},
        )

        # Malicious "." / ".." IDs are strictly rejected without touching custom_chars_dir
        self.assertFalse(st.delete_custom_character("."))
        self.assertFalse(st.delete_custom_character(".."))
        self.assertTrue(st.custom_chars_dir.is_dir())

        # Deleting valid custom char preserves "奶企鹅" snapshot so export never mislabels as "大奶蛙"!
        self.assertTrue(st.delete_custom_character(cid))
        exp = st.resolve_work_file_for_export("w_cc_b21")
        self.assertIn("奶企鹅", exp["filename"])
        self.assertNotIn("大奶蛙", exp["filename"])


class TestStorageCustomPathsHTTP(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_upd_disable = os.environ.get("NAIWA_DISABLE_UPDATE_CHECK")
        os.environ["NAIWA_DISABLE_UPDATE_CHECK"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.works_dir = self.root / "works_a"
        self.state_dir = self.root / "state_a"
        self.server = create_server(
            host="127.0.0.1",
            port=0,
            repo_root=REPO_ROOT,
            data_dir=self.works_dir,
            state_dir=self.state_dir,
            managed_by_env=False,
            works_dir_source="default",
        )
        self.mock_cloud = LocalMockCloudServer().start()
        self.mock_cloud.configure_server(self.server)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown_workers(timeout=3.0)
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)
        self.mock_cloud.stop()
        self._tmp.cleanup()
        if self._prev_upd_disable is None:
            os.environ.pop("NAIWA_DISABLE_UPDATE_CHECK", None)
        else:
            os.environ["NAIWA_DISABLE_UPDATE_CHECK"] = self._prev_upd_disable

    def _wait_switch(self, timeout: float = 15.0) -> dict[str, Any]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = requests.get(f"{self.base}/api/storage/switch-status", timeout=5).json()
            if not st.get("running") and st.get("status") in ("completed", "failed", "cancelled"):
                return st
            time.sleep(0.05)
        self.fail("Storage switch did not finish in time")

    def test_n05_data_double_unquote_and_two_root_tmp_serving(self) -> None:
        # File literally named `test%20img.png` requested as `/data/outputs/test%2520img.png` (N-05)
        lit_png = self.works_dir / "outputs" / "test%20img.png"
        lit_png.write_bytes(_make_png_bytes((255, 10, 10)))
        r = requests.get(f"{self.base}/data/outputs/test%2520img.png", timeout=5)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.content, lit_png.read_bytes())

        # File in state_dir/tmp served cleanly via /data/tmp/... with Cache-Control: no-store
        tmp_png = self.state_dir / "tmp" / "cc_prev_served.png"
        tmp_png.write_bytes(_make_png_bytes((10, 255, 10)))
        r_tmp = requests.get(f"{self.base}/data/tmp/cc_prev_served.png", timeout=5)
        self.assertEqual(r_tmp.status_code, 200, r_tmp.text)
        self.assertEqual(r_tmp.headers.get("Cache-Control"), "no-store")

    def test_storage_info_bootstrap_preferences_cleanup_and_open_folder(self) -> None:
        # 1. GET /api/bootstrap and /api/storage/info expose two-root info & storageHealth
        boot = requests.get(f"{self.base}/api/bootstrap", timeout=5).json()
        self.assertIn("storageInfo", boot)
        self.assertIn("storageHealth", boot)
        self.assertTrue(boot["storageHealth"]["ok"])
        info = requests.get(f"{self.base}/api/storage/info", timeout=5).json()
        self.assertEqual(Path(info["worksDir"]).resolve(), self.works_dir.resolve())
        self.assertEqual(Path(info["stateDir"]).resolve(), self.state_dir.resolve())
        self.assertFalse(info["managedByEnv"])
        self.assertIn("outputs", info["usage"])
        self.assertIn("driveFreeBytes", info["usage"])

        # 2. PUT /api/storage/preferences updates storage.json atomically & returns sampleFilename
        exp_dir = self.root / "exports_dir"
        exp_dir.mkdir()
        r_pref = requests.put(
            f"{self.base}/api/storage/preferences",
            json={
                "folderLayout": "monthly",
                "namingPreset": "custom",
                "customNamingTemplate": "{date}_{char}_{title}_{id}",
                "askSaveAs": True,
                "exportDir": str(exp_dir),
            },
            timeout=5,
        )
        self.assertEqual(r_pref.status_code, 200, r_pref.text)
        p_info = r_pref.json()
        self.assertEqual(p_info["folderLayout"], "monthly")
        self.assertEqual(p_info["namingPreset"], "custom")
        self.assertTrue(p_info["askSaveAs"])
        self.assertTrue(p_info["sampleFilename"].endswith(".png"))
        self.assertIn("大奶蛙", p_info["sampleFilename"])
        # Invalid folderLayout / dangerous exportDir rejected with 400
        self.assertEqual(
            requests.put(f"{self.base}/api/storage/preferences", json={"folderLayout": "yearly"}, timeout=5).status_code,
            400,
        )
        self.assertEqual(
            requests.put(f"{self.base}/api/storage/preferences", json={"exportDir": str(REPO_ROOT)}, timeout=5).status_code,
            400,
        )

        # 3. POST /api/storage/cleanup clears tmp & trash, and blocks tmp cleanup with 409 during active tasks/switch
        junk_tmp = self.state_dir / "tmp" / "junk_cache.png"
        junk_tmp.write_bytes(_make_png_bytes())
        with mock.patch.object(
            self.server,
            "get_active_tasks_summary",
            return_value={"hasActive": True, "message": "有正在进行的任务"},
        ):
            r_clean_busy = requests.post(f"{self.base}/api/storage/cleanup", json={"target": "tmp"}, timeout=5)
            self.assertEqual(r_clean_busy.status_code, 409)
            self.assertTrue(junk_tmp.is_file(), "tmp MUST NOT be deleted while active tasks exist!")
        with mock.patch.object(self.server.storage_switcher, "is_running", return_value=True):
            r_clean_sw = requests.post(f"{self.base}/api/storage/cleanup", json={"target": "tmp"}, timeout=5)
            self.assertEqual(r_clean_sw.status_code, 409)
            self.assertTrue(junk_tmp.is_file(), "tmp MUST NOT be deleted while storage switch is running!")
        r_clean_tmp = requests.post(f"{self.base}/api/storage/cleanup", json={"target": "tmp"}, timeout=5)
        self.assertEqual(r_clean_tmp.status_code, 200, r_clean_tmp.text)
        self.assertGreaterEqual(r_clean_tmp.json()["removedCount"], 1)
        self.assertFalse(junk_tmp.exists())

        # Soft-delete a work then empty trash via /api/storage/cleanup (trash cleanup remains allowed during active tasks)
        self.server.storage.delete_works(["w_seed_101"], hard=False)
        self.assertGreaterEqual(len(self.server.storage.list_trash_items()), 1)
        with mock.patch.object(
            self.server,
            "get_active_tasks_summary",
            return_value={"hasActive": True, "message": "有正在进行的任务"},
        ):
            r_clean_trash = requests.post(f"{self.base}/api/storage/cleanup", json={"target": "trash"}, timeout=5)
            self.assertEqual(r_clean_trash.status_code, 200, r_clean_trash.text)
        self.assertGreaterEqual(r_clean_trash.json()["removedCount"], 1)
        self.assertEqual(len(self.server.storage.list_trash_items()), 0)

        # 4. POST /api/system/open-folder enforces strict enum & never silently creates missing dirs
        self.assertEqual(
            requests.post(f"{self.base}/api/system/open-folder", json={"target": "C:\\Windows"}, timeout=5).status_code,
            400,
        )
        with mock.patch("os.startfile", create=True) as m_start:
            r_open = requests.post(f"{self.base}/api/system/open-folder", json={"target": "works"}, timeout=5)
            self.assertEqual(r_open.status_code, 200, r_open.text)
            self.assertTrue(r_open.json()["ok"])
            if os.name == "nt":
                m_start.assert_called_once_with(str(self.works_dir.resolve()), "explore")

        # Removing export_dir makes open-folder return 400 WITHOUT recreating it
        exp_dir.rmdir()
        r_open_miss = requests.post(f"{self.base}/api/system/open-folder", json={"target": "export"}, timeout=5)
        self.assertEqual(r_open_miss.status_code, 400)
        self.assertFalse(exp_dir.exists())

    def test_preflight_all_6_hard_blocks_and_5_soft_warnings_strictly_readonly(self) -> None:
        # 0. Strictly read-only on non-existent target (leaves zero stray folders!)
        non_exist = self.root / "brand_new_target"
        r_ok = requests.post(
            f"{self.base}/api/storage/preflight",
            json={"targetDir": f'"{non_exist}"', "mode": "migrate"},
            timeout=5,
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        pf_ok = r_ok.json()
        self.assertTrue(pf_ok["ok"], pf_ok)
        self.assertFalse(non_exist.exists(), "Preflight MUST be strictly read-only and never create targetDir!")

        # Hard Block 1: system / drive root / %TEMP%
        for bad_sys in (str(Path(self.root.anchor)), tempfile.gettempdir()):
            pf = requests.post(f"{self.base}/api/storage/preflight", json={"targetDir": bad_sys}, timeout=5).json()
            self.assertFalse(pf["ok"], f"Expected system dir blocked: {bad_sys}")
            self.assertTrue(any(b["code"] == "system_dir" for b in pf["hardBlocks"]), pf)

        # Hard Block 2: repo_root / app_dir / .git
        pf_repo = requests.post(
            f"{self.base}/api/storage/preflight",
            json={"targetDir": str(REPO_ROOT / "app")},
            timeout=5,
        ).json()
        self.assertFalse(pf_repo["ok"])
        self.assertTrue(any(b["code"] == "app_or_repo_dir" for b in pf_repo["hardBlocks"]), pf_repo)

        # Hard Block 3: overlap (same / descendant / ancestor of current works_dir)
        for ov in (self.works_dir, self.works_dir / "nested", self.works_dir.parent):
            pf_ov = requests.post(
                f"{self.base}/api/storage/preflight",
                json={"targetDir": str(ov)},
                timeout=5,
            ).json()
            self.assertFalse(pf_ov["ok"])
            self.assertTrue(any(b["code"] == "overlap_current" for b in pf_ov["hardBlocks"]), pf_ov)

        # Hard Block 3b: state_dir root & internal state subdirs blocked with `overlap_state`,
        # while `state_dir / "studio_data"` stays allowed so installed-mode users can switch back!
        for bad_st in (
            self.state_dir,
            self.state_dir / "webview_cache",
            self.state_dir / "logs",
            self.state_dir / "logs" / "nested",
            self.state_dir / "tmp",
            self.state_dir / "tools",
            self.state_dir / "tools" / "ffmpeg",
            self.state_dir / "runtime",
        ):
            pf_st = requests.post(
                f"{self.base}/api/storage/preflight",
                json={"targetDir": str(bad_st), "mode": "fresh"},
                timeout=5,
            ).json()
            self.assertFalse(pf_st["ok"], f"Expected overlap_state block for {bad_st}: {pf_st}")
            self.assertTrue(any(b["code"] == "overlap_state" for b in pf_st["hardBlocks"]), pf_st)

        pf_st_ok = requests.post(
            f"{self.base}/api/storage/preflight",
            json={"targetDir": str(self.state_dir / "studio_data"), "mode": "fresh"},
            timeout=5,
        ).json()
        self.assertTrue(pf_st_ok["ok"], f"state_dir/studio_data MUST be allowed: {pf_st_ok}")

        # Hard Block 4: invalid path / null / non-absolute / extended local path allowed
        for bad_p in ("relative/path", "D:\\bad\x00dir", ""):
            pf_bad = requests.post(
                f"{self.base}/api/storage/preflight",
                json={"targetDir": bad_p},
                timeout=5,
            ).json()
            self.assertFalse(pf_bad["ok"])
            self.assertTrue(any(b["code"] == "invalid_path" for b in pf_bad["hardBlocks"]), pf_bad)

        if os.name == "nt":
            ext_target = f"\\\\?\\{self.root / 'ext_local_works'}"
            pf_ext = requests.post(
                f"{self.base}/api/storage/preflight",
                json={"targetDir": ext_target, "mode": "fresh"},
                timeout=5,
            ).json()
            self.assertTrue(pf_ext["ok"], f"Extended local path \\\\?\\C:\\... must NOT be blocked: {pf_ext}")

            # Ancestor NTFS junction above target MUST NOT be blanket-banned, while junction INSIDE target IS blocked!
            import subprocess as _sp
            real_base = self.root / "real_junc_base"
            real_base.mkdir()
            junc_anc = self.root / "junc_ancestor"
            j_res = _sp.run(["cmd", "/c", "mklink", "/J", str(junc_anc), str(real_base)], capture_output=True)
            if j_res.returncode == 0 and junc_anc.exists():
                pf_anc = requests.post(
                    f"{self.base}/api/storage/preflight",
                    json={"targetDir": str(junc_anc / "works_child"), "mode": "fresh"},
                    timeout=5,
                ).json()
                self.assertTrue(pf_anc["ok"], f"Ancestor junction above works_dir must be allowed: {pf_anc}")

                # Junction INSIDE target subtree MUST be blocked!
                inner_parent = self.root / "has_inner_junc"
                inner_parent.mkdir()
                inner_junc = inner_parent / "outputs"
                _sp.run(["cmd", "/c", "mklink", "/J", str(inner_junc), str(real_base)], capture_output=True)
                if inner_junc.exists():
                    pf_in = requests.post(
                        f"{self.base}/api/storage/preflight",
                        json={"targetDir": str(inner_parent), "mode": "fresh"},
                        timeout=5,
                    ).json()
                    self.assertFalse(pf_in["ok"])
                    self.assertTrue(any(b["code"] == "symlink_inside_target" for b in pf_in["hardBlocks"]), pf_in)

        # Hard Block 5: unwritable directory
        ro_target = self.root / "ro_target_dir"
        ro_target.mkdir()
        with mock.patch("app.server.probe_dir_writable", return_value=(False, "目录只读")):
            pf_ro = requests.post(
                f"{self.base}/api/storage/preflight",
                json={"targetDir": str(ro_target)},
                timeout=5,
            ).json()
        self.assertFalse(pf_ro["ok"])
        self.assertTrue(any(b["code"] == "not_writable" for b in pf_ro["hardBlocks"]), pf_ro)

        # Hard Block 6: insufficient space for migrate (`free < current * 1.15 + 200 MB`)
        low_mig_usage = shutil._ntuple_diskusage(total=10**9, used=9 * 10**8, free=50 * 1024 * 1024)
        with mock.patch("app.server.shutil.disk_usage", return_value=low_mig_usage):
            pf_sp = requests.post(
                f"{self.base}/api/storage/preflight",
                json={"targetDir": str(self.root / "tight_disk"), "mode": "migrate"},
                timeout=5,
            ).json()
        self.assertFalse(pf_sp["ok"])
        self.assertTrue(any(b["code"] == "insufficient_space" for b in pf_sp["hardBlocks"]), pf_sp)

        # Soft Warning 1: low space on `fresh` (< 2 GB)
        low_fresh_usage = shutil._ntuple_diskusage(total=10**10, used=9 * 10**9, free=500 * 1024 * 1024)
        with mock.patch("app.server.shutil.disk_usage", return_value=low_fresh_usage):
            pf_w1 = requests.post(
                f"{self.base}/api/storage/preflight",
                json={"targetDir": str(self.root / "fresh_low"), "mode": "fresh"},
                timeout=5,
            ).json()
        self.assertTrue(pf_w1["ok"])
        self.assertTrue(any(w["code"] == "low_space" for w in pf_w1["warnings"]), pf_w1)

        # Soft Warning 2: non-empty non-Naiwa directory -> suggests NaiwaStudioData subdir
        non_empty = self.root / "desktop_like"
        non_empty.mkdir()
        (non_empty / "notes.txt").write_text("hello", encoding="utf-8")
        pf_w2 = requests.post(
            f"{self.base}/api/storage/preflight",
            json={"targetDir": str(non_empty), "mode": "migrate"},
            timeout=5,
        ).json()
        self.assertTrue(pf_w2["ok"])
        self.assertTrue(pf_w2["isNonEmpty"])
        self.assertEqual(Path(pf_w2["suggestedSubdir"]).resolve(), (non_empty / "NaiwaStudioData").resolve())
        self.assertTrue(any(w["code"] == "non_empty_dir" for w in pf_w2["warnings"]), pf_w2)

        # Soft Warning 3: cloud-sync path (OneDrive / 百度网盘)
        od_dir = self.root / "OneDrive" / "NaiwaData"
        pf_w3 = requests.post(
            f"{self.base}/api/storage/preflight",
            json={"targetDir": str(od_dir), "mode": "fresh"},
            timeout=5,
        ).json()
        self.assertTrue(any(w["code"] == "cloud_sync" for w in pf_w3["warnings"]), pf_w3)

        # Soft Warning 4: removable drive (mocked DRIVE_REMOVABLE)
        with mock.patch("app.server._win_drive_type_for_path", return_value=2):
            pf_w4 = requests.post(
                f"{self.base}/api/storage/preflight",
                json={"targetDir": str(self.root / "usb_works"), "mode": "fresh"},
                timeout=5,
            ).json()
        self.assertTrue(any(w["code"] == "removable_drive" for w in pf_w4["warnings"]), pf_w4)

        # Soft Warning 5: long Windows base path (> 140 chars)
        long_seg = "a" * 50
        long_dir = self.root / long_seg / long_seg / long_seg
        pf_w5 = requests.post(
            f"{self.base}/api/storage/preflight",
            json={"targetDir": str(long_dir), "mode": "fresh"},
            timeout=5,
        ).json()
        self.assertTrue(any(w["code"] == "long_path" for w in pf_w5["warnings"]), pf_w5)

        # Existing workspace detection (strictly read-only, does NOT touch old orphan!)
        ex_ws = self.root / "existing_ws"
        (ex_ws / "outputs").mkdir(parents=True)
        (ex_ws / "sessions.json").write_text("[]", encoding="utf-8")
        old_ex_orphan = ex_ws / "outputs" / "keep_me.png"
        old_ex_orphan.write_bytes(_make_png_bytes())
        old_ts = time.time() - 72 * 3600
        os.utime(old_ex_orphan, (old_ts, old_ts))
        pf_ex = requests.post(
            f"{self.base}/api/storage/preflight",
            json={"targetDir": str(ex_ws), "mode": "connect_existing"},
            timeout=5,
        ).json()
        self.assertTrue(pf_ex["ok"])
        self.assertTrue(pf_ex["existingWorkspace"])
        self.assertEqual(pf_ex["recommendedMode"], "connect_existing")
        self.assertTrue(old_ex_orphan.is_file())

    def test_switch_migrate_success_rollback_guards_fresh_and_connect_existing(self) -> None:
        # Prepare works data + files that MUST be skipped during migration (`tmp/`, `logs/`, `webview_cache/`, `tools/`)
        sample_out = self.works_dir / "outputs" / "work_mig_01.png"
        sample_out.write_bytes(_make_png_bytes((220, 120, 40)))
        sample_cap = self.works_dir / "captioned" / "cap_mig_01.png"
        sample_cap.write_bytes(_make_png_bytes((40, 120, 220)))
        (self.works_dir / "webview_cache").mkdir(exist_ok=True)
        (self.works_dir / "webview_cache" / "skip_me.db").write_bytes(b"BIGCACHE")
        (self.works_dir / "tools").mkdir(exist_ok=True)
        (self.works_dir / "tools" / "skip_tool.exe").write_bytes(b"TOOL")

        # 1. Guard: managed_by_env rejects with 409
        self.server.managed_by_env = True
        try:
            r_env = requests.post(
                f"{self.base}/api/storage/switch",
                json={"targetDir": str(self.root / "env_blocked"), "mode": "migrate"},
                timeout=5,
            )
            self.assertEqual(r_env.status_code, 409)
        finally:
            self.server.managed_by_env = False

        # 2. Guard: active tasks reject with 409
        with mock.patch.object(
            self.server,
            "get_active_tasks_summary",
            return_value={"hasActive": True, "message": "有活跃任务"},
        ):
            r_act = requests.post(
                f"{self.base}/api/storage/switch",
                json={"targetDir": str(self.root / "active_blocked"), "mode": "migrate"},
                timeout=5,
            )
            self.assertEqual(r_act.status_code, 409)

        # 3. Guard: SingleInstanceLock held by another process rejects with 409
        locked_target = self.root / "locked_by_other"
        locked_target.mkdir()
        other_lock = SingleInstanceLock(locked_target)
        self.assertTrue(other_lock.acquire())
        try:
            r_lock = requests.post(
                f"{self.base}/api/storage/switch",
                json={"targetDir": str(locked_target), "mode": "fresh"},
                timeout=5,
            )
            self.assertEqual(r_lock.status_code, 409)
        finally:
            other_lock.release()

        # 4. Rollback on mid-migration failure preserves pre-existing files and leaves storage.json untouched!
        rb_target = self.root / "rollback_target"
        rb_target.mkdir()
        preexisting = rb_target / "user_keep.txt"
        preexisting.write_text("do not delete me", encoding="utf-8")

        orig_copy = self.server.storage_switcher._copy_file_chunked
        copy_calls = {"n": 0}

        def _boom_on_second(src_f: Path, dst_f: Path) -> int:
            copy_calls["n"] += 1
            if copy_calls["n"] >= 2:
                raise OSError(errno.ENOSPC, "simulated disk full")
            return orig_copy(src_f, dst_f)

        with mock.patch.object(self.server.storage_switcher, "_copy_file_chunked", side_effect=_boom_on_second):
            r_rb = requests.post(
                f"{self.base}/api/storage/switch",
                json={"targetDir": str(rb_target), "mode": "migrate"},
                timeout=5,
            )
            self.assertEqual(r_rb.status_code, 202, r_rb.text)
            st_rb = self._wait_switch()
        self.assertEqual(st_rb["status"], "failed")
        self.assertFalse(st_rb["needsRestart"])
        self.assertTrue(preexisting.is_file(), "Pre-existing user file MUST survive rollback!")
        self.assertFalse((rb_target / ".naiwa_migrating.tmp").exists(), "Manifest MUST be removed on rollback!")
        self.assertFalse((rb_target / "outputs" / "work_mig_01.png").exists())
        self.assertEqual(read_storage_pointer(self.state_dir).get("works_dir"), None)
        self.assertTrue(sample_out.is_file(), "Original works_dir MUST stay intact!")

        # 4b. User cancel via POST /api/storage/switch-cancel cleanly rolls back created files and preserves pre-existing!
        cancel_target = self.root / "cancel_target"
        cancel_target.mkdir()
        cancel_keep = cancel_target / "keep_on_cancel.txt"
        cancel_keep.write_text("must survive cancel", encoding="utf-8")
        entered_copy = threading.Event()
        release_copy = threading.Event()

        def _slow_copy_for_cancel(src_f: Path, dst_f: Path) -> int:
            entered_copy.set()
            release_copy.wait(timeout=5.0)
            return orig_copy(src_f, dst_f)

        with mock.patch.object(self.server.storage_switcher, "_copy_file_chunked", side_effect=_slow_copy_for_cancel):
            r_sc = requests.post(
                f"{self.base}/api/storage/switch",
                json={"targetDir": str(cancel_target), "mode": "migrate"},
                timeout=5,
            )
            self.assertEqual(r_sc.status_code, 202)
            self.assertTrue(entered_copy.wait(timeout=3.0))
            r_can = requests.post(f"{self.base}/api/storage/switch-cancel", json={}, timeout=5)
            self.assertEqual(r_can.status_code, 200)
            self.assertTrue(r_can.json()["cancelled"])
            release_copy.set()
            st_can = self._wait_switch()
        self.assertEqual(st_can["status"], "cancelled")
        self.assertFalse(st_can["needsRestart"])
        self.assertTrue(cancel_keep.is_file())
        self.assertFalse((cancel_target / ".naiwa_migrating.tmp").exists())
        self.assertEqual(read_storage_pointer(self.state_dir).get("works_dir"), None)

        # 5. Successful migrate copies works + JSONs, skips cache/tools, commits storage.json & needsRestart=True
        mig_target = self.root / "migrated_works"
        r_mig = requests.post(
            f"{self.base}/api/storage/switch",
            json={"targetDir": str(mig_target), "mode": "migrate"},
            timeout=5,
        )
        self.assertEqual(r_mig.status_code, 202, r_mig.text)
        st_mig = self._wait_switch()
        self.assertEqual(st_mig["status"], "completed", st_mig)
        self.assertTrue(st_mig["needsRestart"])
        self.assertTrue((mig_target / "outputs" / "work_mig_01.png").is_file())
        self.assertTrue((mig_target / "captioned" / "cap_mig_01.png").is_file())
        self.assertTrue((mig_target / "sessions.json").is_file())
        self.assertFalse((mig_target / "webview_cache").exists())
        self.assertFalse((mig_target / "tools").exists())
        self.assertFalse((mig_target / ".naiwa_migrating.tmp").exists())
        self.assertTrue(sample_out.is_file(), "Old works_dir kept intact as backup!")

        ptr = read_storage_pointer(self.state_dir)
        self.assertEqual(Path(ptr["works_dir"]).resolve(), mig_target.resolve())
        self.assertIn(str(self.works_dir.resolve()), ptr["recent_works_dirs"])

        # 6. Mode `fresh` & `connect_existing` + existing-workspace overwrite protection & file-collision rollback
        # 6a. Refuses migrate/fresh onto a directory containing sessions.json (HTTP 400), while preflight still succeeds!
        victim_ws = self.root / "victim_existing_ws"
        victim_ws.mkdir()
        victim_sess = victim_ws / "sessions.json"
        victim_orig = '[{"id": "s_victim_keep", "title": "DO NOT OVERWRITE"}]'
        victim_sess.write_text(victim_orig, encoding="utf-8")

        pf_victim = requests.post(
            f"{self.base}/api/storage/preflight",
            json={"targetDir": str(victim_ws), "mode": "migrate"},
            timeout=5,
        ).json()
        self.assertTrue(pf_victim["ok"])
        self.assertTrue(pf_victim["existingWorkspace"])
        self.assertEqual(pf_victim["recommendedMode"], "connect_existing")

        for unsafe_mode in ("migrate", "fresh"):
            r_deny = requests.post(
                f"{self.base}/api/storage/switch",
                json={"targetDir": str(victim_ws), "mode": unsafe_mode, "createSubdir": False},
                timeout=5,
            )
            self.assertEqual(r_deny.status_code, 400, f"Expected 400 for {unsafe_mode} onto existing workspace")
            self.assertIn("sessions.json", r_deny.json()["error"])
        self.assertEqual(victim_sess.read_text(encoding="utf-8"), victim_orig)

        # 6b. `_run_migrate` refuses to overwrite a pre-existing colliding file (e.g. outputs/work_mig_01.png) and rolls back cleanly
        collide_target = self.root / "collide_file_target"
        (collide_target / "outputs").mkdir(parents=True)
        preexisting_out = collide_target / "outputs" / "work_mig_01.png"
        preexisting_bytes = b"PREEXISTING_VICTIM_BYTES"
        preexisting_out.write_bytes(preexisting_bytes)
        r_col = requests.post(
            f"{self.base}/api/storage/switch",
            json={"targetDir": str(collide_target), "mode": "migrate"},
            timeout=5,
        )
        self.assertEqual(r_col.status_code, 202, r_col.text)
        st_col = self._wait_switch()
        self.assertEqual(st_col["status"], "failed", st_col)
        self.assertFalse(st_col["needsRestart"])
        self.assertEqual(preexisting_out.read_bytes(), preexisting_bytes, "Colliding pre-existing file MUST NOT be clobbered!")
        self.assertFalse((collide_target / "sessions.json").exists(), "Earlier/later migrated files MUST be rolled back!")
        self.assertFalse((collide_target / ".naiwa_migrating.tmp").exists())

        fresh_target = self.root / "fresh_works"
        r_fr = requests.post(
            f"{self.base}/api/storage/switch",
            json={"targetDir": str(fresh_target), "mode": "fresh"},
            timeout=5,
        )
        self.assertEqual(r_fr.status_code, 202, r_fr.text)
        st_fr = self._wait_switch()
        self.assertEqual(st_fr["status"], "completed", st_fr)
        self.assertTrue((fresh_target / "outputs").is_dir())

        r_conn = requests.post(
            f"{self.base}/api/storage/switch",
            json={"targetDir": str(mig_target), "mode": "connect_existing"},
            timeout=5,
        )
        self.assertEqual(r_conn.status_code, 202, r_conn.text)
        st_conn = self._wait_switch()
        self.assertEqual(st_conn["status"], "completed", st_conn)
        self.assertTrue(st_conn["needsRestart"])

    def test_b09_w02_w07_http_error_mapping_and_diagnostics_state_dir(self) -> None:
        # B-09: ENOSPC -> HTTP 507, PermissionError -> HTTP 403, NEVER leaks home path
        with mock.patch.object(
            self.server.storage,
            "update_settings",
            side_effect=OSError(errno.ENOSPC, f"No space left at {Path.home()}\\secret"),
        ):
            r_507 = requests.put(f"{self.base}/api/settings", json={"layout": "workbench"}, timeout=5)
            self.assertEqual(r_507.status_code, 507)
            self.assertIn("磁盘空间不足", r_507.json()["error"])
            self.assertNotIn(str(Path.home()), r_507.text)

        with mock.patch.object(
            self.server.storage,
            "update_settings",
            side_effect=PermissionError(f"Denied {Path.home()}\\settings.json"),
        ):
            r_403 = requests.put(f"{self.base}/api/settings", json={"layout": "workbench"}, timeout=5)
            self.assertEqual(r_403.status_code, 403)
            self.assertNotIn(str(Path.home()), r_403.text)

        # W-02: disk-full during upload returns 507 (NOT 400 "无法读取上传图片文件") and leaks no home path
        with mock.patch("app.storage._save_pil_png_atomic", side_effect=OSError(errno.ENOSPC, str(Path.home()))):
            r_up_507 = requests.post(
                f"{self.base}/api/uploads/style-ref",
                files={"file": ("ok.png", _make_png_bytes(), "image/png")},
                timeout=5,
            )
            self.assertEqual(r_up_507.status_code, 507)
            self.assertNotIn(str(Path.home()), r_up_507.text)

        # W-07: installer endpoints reject non-string types, dangerous dirs, and works_dir
        self.assertEqual(
            requests.post(f"{self.base}/api/setup/install-ffmpeg", json={"installDir": 12345}, timeout=5).status_code,
            400,
        )
        self.assertEqual(
            requests.post(
                f"{self.base}/api/setup/install-ffmpeg",
                json={"installDir": str(self.works_dir / "tools_inside_works")},
                timeout=5,
            ).status_code,
            400,
        )
        self.assertEqual(
            requests.post(
                f"{self.base}/api/setup/install-local",
                json={"modelsDir": ["bad_list"]},
                timeout=5,
            ).status_code,
            400,
        )

        # B-16: diagnostics ZIP includes state_dir/logs/desktop_error.log & stateDir in system.json
        (self.state_dir / "logs" / "desktop_error.log").write_text(
            f"fatal err home={Path.home()} key=sk-DiagTwoRootSecret998877\n",
            encoding="utf-8",
        )
        r_diag = requests.post(f"{self.base}/api/diagnostics/export", json={}, timeout=10)
        self.assertEqual(r_diag.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(r_diag.content), "r") as zf:
            names = zf.namelist()
            self.assertIn("logs/desktop_error.log", names)
            err_txt = zf.read("logs/desktop_error.log").decode("utf-8")
            self.assertNotIn("sk-DiagTwoRootSecret998877", err_txt)
            self.assertNotIn(str(Path.home()), err_txt)
            sys_info = json.loads(zf.read("system.json").decode("utf-8"))
            self.assertIn("stateDir", sys_info)
            self.assertIn("storageHealth", sys_info)

        # P2 timestamped ZIP filename in POST /api/works/export-zip
        r_zip = requests.post(f"{self.base}/api/works/export-zip", json={"workIds": ["w_seed_101"]}, timeout=5)
        self.assertEqual(r_zip.status_code, 200)
        cd = r_zip.headers.get("Content-Disposition") or ""
        self.assertIn("naiwa-pack-", cd)
        self.assertTrue(cd.endswith('.zip"'))


if __name__ == "__main__":
    unittest.main()
