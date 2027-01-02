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

            # favicon-192.png must be composited onto an opaque canvas (no transparent left-edge strip)
            with Image.open(out_dir / "assets" / "favicon-192.png") as fav:
                fav_rgba = fav.convert("RGBA")
                for y in range(0, fav_rgba.height, 16):
                    self.assertEqual(fav_rgba.getpixel((0, y))[3], 255, f"Transparent left edge in favicon-192.png at y={y}")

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
        res = subprocess.run(
            [node, "--check", str(js_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        self.assertEqual(res.returncode, 0, f"JS syntax error: {res.stderr}")

    def test_site_verify_placeholders_and_server_url_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "site_out"
            site_builder.build_site(out_dir)

            # Legitimate nested braces in JS must NOT trip placeholder verification
            js_path = out_dir / "main.js"
            orig_js = js_path.read_text(encoding="utf-8")
            js_path.write_text(orig_js + "\n/* fn({a:{b:1}}) */\n", encoding="utf-8")
            site_builder.verify_built_site(out_dir)

            # Unresolved {{TOKEN}} placeholder MUST still fail verification
            js_path.write_text(orig_js + "\n/* {{UNRESOLVED_TOKEN}} */\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                site_builder.verify_built_site(out_dir)
            js_path.write_text(orig_js, encoding="utf-8")

            # Port 0 binds an ephemeral port and IPv6 host formats with brackets
            import http.client
            import http.server
            import threading

            orig_ext_map = dict(http.server.SimpleHTTPRequestHandler.extensions_map)
            with site_builder._create_site_server(out_dir, host="127.0.0.1", port=0) as httpd:
                bound_host, bound_port = httpd.server_address[:2]
                self.assertGreater(int(bound_port), 0)
                self.assertEqual(site_builder._format_site_url(str(bound_host), int(bound_port)), f"http://{bound_host}:{bound_port}/")

                # R3-057: .webp assets must be served as image/webp without mutating stdlib extensions_map
                srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
                srv_thread.start()
                try:
                    webp_rel = next((out_dir / "assets").rglob("*.webp")).relative_to(out_dir).as_posix()
                    conn = http.client.HTTPConnection(str(bound_host), int(bound_port), timeout=5)
                    try:
                        conn.request("GET", f"/{webp_rel}")
                        resp = conn.getresponse()
                        resp.read()
                        self.assertEqual(resp.status, 200)
                        self.assertEqual(resp.headers.get_content_type(), "image/webp")
                    finally:
                        conn.close()
                finally:
                    httpd.shutdown()
                    srv_thread.join(timeout=2.0)

            self.assertEqual(http.server.SimpleHTTPRequestHandler.extensions_map, orig_ext_map)
            self.assertEqual(site_builder._format_site_url("::1", 4173), "http://[::1]:4173/")

    def test_site_i18n_keys_complete_and_out_dir_safety(self) -> None:
        import json
        import re

        html = (REPO_ROOT / "site" / "index.html").read_text(encoding="utf-8")
        js = (REPO_ROOT / "site" / "main.js").read_text(encoding="utf-8")

        html_keys = set(re.findall(r'data-i18n="([^"]+)"', html))
        for attr_spec in re.findall(r'data-i18n-attr="([^"]+)"', html):
            for pair in attr_spec.split(","):
                html_keys.add(pair.split(":")[1].strip())

        node = shutil.which("node")
        zh_keys: set[str]
        en_keys: set[str]
        if node:
            i18n_match = re.search(r"const\s+I18N\s*=\s*(\{.*?\n\s*\});", js, re.DOTALL)
            self.assertIsNotNone(i18n_match, "Could not locate I18N object literal in site/main.js")
            script = (
                'const appVersion = "0.0.0";\n'
                f"const I18N = {i18n_match.group(1)};\n"
                "console.log(JSON.stringify({ zh: Object.keys(I18N.zh), en: Object.keys(I18N.en) }));\n"
            )
            res = subprocess.run(
                [node, "-e", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"Failed to parse I18N via node: {res.stderr}")
            parsed = json.loads(res.stdout)
            zh_keys = set(parsed["zh"])
            en_keys = set(parsed["en"])
        else:
            zh_match = re.search(r"\bzh\s*:\s*\{(.*?)\n\s*\}\s*,\s*\ben\s*:\s*\{", js, re.DOTALL)
            en_match = re.search(r"\ben\s*:\s*\{(.*?)\n\s*\}\s*,?\s*\n\s*\};", js, re.DOTALL)
            self.assertIsNotNone(zh_match)
            self.assertIsNotNone(en_match)
            zh_keys = set(re.findall(r'^\s*"([^"]+)"\s*:', zh_match.group(1), re.MULTILINE))
            en_keys = set(re.findall(r'^\s*"([^"]+)"\s*:', en_match.group(1), re.MULTILINE))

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

        # Accessibility & responsive lightbox hardening (skip link, aria-modal, scroll-lock, short-screen rule, bilingual alts)
        css = (REPO_ROOT / "site" / "styles.css").read_text(encoding="utf-8")
        self.assertIn('class="skip-link"', html)
        self.assertIn('aria-modal="true"', html)
        self.assertIn("is-lightbox-open", js)
        self.assertIn("html.is-lightbox-open", css)
        self.assertIn("max-height: 520px", css)
        for idx in range(9):
            key = f"gallery.g{idx}Alt"
            self.assertIn(key, zh_keys)
            self.assertIn(key, en_keys)
            self.assertIn(f'alt:{key}', html)
        self.assertIn("preview.alt0", zh_keys)
        self.assertIn("preview.alt0", en_keys)
        self.assertIn("alt:preview.alt0", html)



if __name__ == "__main__":
    unittest.main()
