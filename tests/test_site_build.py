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


if __name__ == "__main__":
    unittest.main()
