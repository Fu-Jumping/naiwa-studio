from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from app import APP_VERSION
from tools import build_site as site_builder

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestSiteBuild(unittest.TestCase):
    def test_build_site_generates_complete_verified_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "site_out"
            summary = site_builder.build_site(out_dir)

            self.assertEqual(summary["version"], APP_VERSION)
            self.assertTrue((out_dir / ".nojekyll").is_file())
            self.assertTrue((out_dir / "index.html").is_file())
            self.assertTrue((out_dir / "styles.css").is_file())
            self.assertTrue((out_dir / "main.js").is_file())
            self.assertTrue((out_dir / "assets" / "favicon.ico").is_file())
            self.assertTrue((out_dir / "assets" / "favicon-192.png").is_file())
            self.assertTrue((out_dir / "assets" / "og-banner.jpg").is_file())

            # Expect 1 hero + 3 ui previews + 9 showcase + 8 character avatars = 21 WebP files
            webp_files = sorted((out_dir / "assets").rglob("*.webp"))
            self.assertEqual(len(webp_files), 21, f"Expected 21 WebP files, got {len(webp_files)}")
            for img_path in [*webp_files, out_dir / "assets" / "og-banner.jpg", out_dir / "assets" / "favicon-192.png"]:
                with Image.open(img_path) as im:
                    im.verify()

            # Verify no unresolved placeholders and no broken local references
            site_builder.verify_built_site(out_dir)

            # Verify version substitution and official GitHub links, zero external CDNs
            html_text = (out_dir / "index.html").read_text(encoding="utf-8")
            css_text = (out_dir / "styles.css").read_text(encoding="utf-8")
            js_text = (out_dir / "main.js").read_text(encoding="utf-8")

            self.assertIn(f"v{APP_VERSION}", html_text)
            self.assertIn(f'data-version="{APP_VERSION}"', html_text)
            self.assertIn("https://github.com/Fu-Jumping/naiwa-studio/releases/latest", html_text)
            self.assertIn("https://github.com/Fu-Jumping/naiwa-studio", html_text)

            for name, content in (("index.html", html_text), ("styles.css", css_text), ("main.js", js_text)):
                self.assertNotIn("{{", content, f"Residual template placeholder in {name}")
                low = content.lower()
                for cdn in ("googleapis", "jsdelivr", "unpkg", "cdnjs"):
                    self.assertNotIn(cdn, low, f"External CDN {cdn} must not appear in {name}")

            # Verify strict CSS rules (no transition: all, no 100vw)
            self.assertNotIn("transition: all", css_text.lower())
            self.assertNotIn("100vw", css_text.lower())

    def test_site_main_js_syntax_with_node(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        js_path = REPO_ROOT / "site" / "main.js"
        res = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, f"JS syntax error: {res.stderr}")

    def test_site_i18n_keys_complete_and_out_dir_safety(self) -> None:
        import re

        html = (REPO_ROOT / "site" / "index.html").read_text(encoding="utf-8")
        js = (REPO_ROOT / "site" / "main.js").read_text(encoding="utf-8")

        html_keys = set(re.findall(r'data-i18n="([^"]+)"', html))
        for attr_spec in re.findall(r'data-i18n-attr="([^"]+)"', html):
            for pair in attr_spec.split(","):
                html_keys.add(pair.split(":")[1].strip())

        zh_block = js.split("zh: {", 1)[1].split("    },\n    en: {", 1)[0]
        en_block = js.split("    en: {", 1)[1].split("    },\n  };", 1)[0]
        zh_keys = set(re.findall(r'"([^"]+)":', zh_block))
        en_keys = set(re.findall(r'"([^"]+)":', en_block))

        self.assertEqual(html_keys - zh_keys, set(), f"Missing zh i18n keys: {html_keys - zh_keys}")
        self.assertEqual(html_keys - en_keys, set(), f"Missing en i18n keys: {html_keys - en_keys}")
        self.assertEqual(zh_keys, en_keys, "zh and en i18n key sets diverged")

        # _safe_prepare_out_dir must refuse repo root, tracked subdirs, and existing regular files
        with self.assertRaises(ValueError):
            site_builder._safe_prepare_out_dir(REPO_ROOT)
        with self.assertRaises(ValueError):
            site_builder._safe_prepare_out_dir(REPO_ROOT / "site")
        with tempfile.TemporaryDirectory() as tmp:
            file_target = Path(tmp) / "not_a_dir"
            file_target.write_text("x", encoding="utf-8")
            with self.assertRaises(ValueError):
                site_builder._safe_prepare_out_dir(file_target)
            real_dir = Path(tmp) / "real_target"
            real_dir.mkdir()
            (real_dir / "keep.txt").write_text("important", encoding="utf-8")
            link_dir = Path(tmp) / "link_out"
            linked = False
            try:
                link_dir.symlink_to(real_dir, target_is_directory=True)
                linked = True
            except OSError:
                if shutil.which("cmd.exe"):
                    res_j = subprocess.run(
                        ["cmd.exe", "/c", "mklink", "/J", str(link_dir), str(real_dir)],
                        capture_output=True,
                        check=False,
                    )
                    linked = res_j.returncode == 0
            if linked:
                try:
                    with self.assertRaises(ValueError):
                        site_builder._safe_prepare_out_dir(link_dir)
                    self.assertTrue((real_dir / "keep.txt").is_file(), "Target directory must remain untouched")
                finally:
                    if link_dir.is_symlink():
                        link_dir.unlink()
                    elif shutil.which("cmd.exe"):
                        subprocess.run(["cmd.exe", "/c", "rmdir", str(link_dir)], capture_output=True, check=False)

        # Header GitHub icon link hides its label text on mobile (<=767px), so it must carry an aria-label
        self.assertRegex(
            html,
            r'class="btn btn-outline btn-header-repo"[^>]*aria-label="GitHub"',
            "Mobile header repo button must declare aria-label for screen readers",
        )
        # Lightbox DOM must stay language-synced even after closing and toggling language,
        # and keyboard navigation must trap Tab inside the dialog and support Home/End
        self.assertIn("lightbox.open || (lightboxCaption && lightboxCaption.textContent)", js)
        self.assertIn('ev.key === "Tab"', js)
        self.assertIn("lightboxFocusable.indexOf(active) === -1", js)
        self.assertIn('ev.key === "Home"', js)
        self.assertIn('ev.key === "End"', js)


    def test_wave1_w05_out_dir_ancestor_symlink_marker_and_atomic_swap(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # 1. Refuse wiping existing non-empty external directory lacking .naiwa-site-build marker
            ext_user_dir = tdir / "Documents_like"
            ext_user_dir.mkdir()
            (ext_user_dir / "precious.txt").write_text("do not delete", encoding="utf-8")
            with self.assertRaises(ValueError):
                site_builder._safe_prepare_out_dir(ext_user_dir)
            with self.assertRaises(ValueError):
                site_builder.build_site(ext_user_dir)
            self.assertTrue((ext_user_dir / "precious.txt").is_file())

            # Explicit force_clean=True allows cleaning and writes marker for subsequent rebuilds
            summary1 = site_builder.build_site(ext_user_dir, force_clean=True)
            self.assertEqual(summary1["version"], APP_VERSION)
            self.assertTrue((ext_user_dir / site_builder.SITE_BUILD_MARKER).is_file())
            self.assertFalse((ext_user_dir / "precious.txt").exists())

            # Subsequent rebuild succeeds without force_clean because marker is present
            summary2 = site_builder.build_site(ext_user_dir)
            self.assertEqual(summary2["version"], APP_VERSION)

            # Mid-build error preserves previous valid built site intact
            with mock.patch.object(site_builder, "verify_built_site", side_effect=RuntimeError("verify boom")):
                with self.assertRaisesRegex(RuntimeError, "verify boom"):
                    site_builder.build_site(ext_user_dir)
            self.assertTrue((ext_user_dir / "index.html").is_file())
            self.assertTrue((ext_user_dir / site_builder.SITE_BUILD_MARKER).is_file())

            # 2. Ancestor symlink / junction in path (`link_parent/sub/out`) MUST be rejected
            real_ext = tdir / "real_ext"
            real_ext.mkdir()
            (real_ext / "keep.txt").write_text("safe", encoding="utf-8")
            link_parent = tdir / "link_parent"
            linked = False
            try:
                link_parent.symlink_to(real_ext, target_is_directory=True)
                linked = True
            except OSError:
                if shutil.which("cmd.exe"):
                    res_j = subprocess.run(
                        ["cmd.exe", "/c", "mklink", "/J", str(link_parent), str(real_ext)],
                        capture_output=True,
                        check=False,
                    )
                    linked = res_j.returncode == 0
            if linked:
                try:
                    with self.assertRaises(ValueError):
                        site_builder._safe_prepare_out_dir(link_parent / "nested" / "out")
                    self.assertTrue((real_ext / "keep.txt").is_file())
                finally:
                    if link_parent.is_symlink():
                        link_parent.unlink()
                    elif shutil.which("cmd.exe"):
                        subprocess.run(["cmd.exe", "/c", "rmdir", str(link_parent)], capture_output=True, check=False)


if __name__ == "__main__":
    unittest.main()
