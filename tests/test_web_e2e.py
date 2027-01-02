from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

from app.server import create_server
from tests._mock_cloud import LocalMockCloudServer

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestWebE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_upd_disable = os.environ.get("NAIWA_DISABLE_UPDATE_CHECK")
        os.environ["NAIWA_DISABLE_UPDATE_CHECK"] = "1"

        def _restore_env() -> None:
            if self._prev_upd_disable is None:
                os.environ.pop("NAIWA_DISABLE_UPDATE_CHECK", None)
            else:
                os.environ["NAIWA_DISABLE_UPDATE_CHECK"] = self._prev_upd_disable

        self.addCleanup(_restore_env)

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

        self.server = create_server(
            host="127.0.0.1",
            port=0,
            repo_root=REPO_ROOT,
            data_dir=Path(self._tmp.name) / "studio_data",
        )
        self.addCleanup(self.server.server_close)

        self.mock_cloud = LocalMockCloudServer().start()
        self.addCleanup(self.mock_cloud.stop)
        self.addCleanup(self.server.shutdown_workers, 3.0)
        self.mock_cloud.configure_server(self.server)

        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 3.0)
        self.addCleanup(self.server.shutdown)

    def test_empty_scene_shows_auto_and_records_picked_background(self) -> None:
        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 900}, color_scheme="dark")
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on("response", lambda r: failed_reqs.append(f"{r.status} {r.url}") if r.status >= 400 else None)
                page.goto(self.url, wait_until="networkidle")
                # Fresh launch opens a blank creation (no preselected scene) while demo sessions stay in history
                page.wait_for_function(
                    "() => document.querySelector('#chip-scene-preset-label')?.textContent.trim() === '自动场景'",
                    timeout=5000,
                )
                count_js = "() => fetch('/api/bootstrap').then(r => r.json()).then(b => b.sessions)"
                boot_sessions = page.evaluate(count_js)
                self.assertTrue(boot_sessions[0]["title"].startswith("新创作"))
                self.assertFalse(any(r.get("items") for r in boot_sessions[0].get("runs", [])))
                self.assertTrue(any(s["id"] == "s_rainy" for s in boot_sessions))
                # Reloading reuses the untouched blank creation instead of piling up empty ones
                page.reload(wait_until="networkidle")
                page.wait_for_timeout(300)
                self.assertEqual(len(page.evaluate(count_js)), len(boot_sessions))

                page.locator(".sidebar-nav [data-view='studio']").click()
                page.locator("#titlebar-layout-switch [data-layout='workbench']").click()
                page.locator("#new-creation-btn").click()
                page.wait_for_function(
                    "() => document.querySelector('#wb-scene-preset-label')?.textContent.trim() === '自动场景'",
                    timeout=5000,
                )
                self.assertEqual(page.locator("#chip-scene-preset-label").inner_text().strip(), "自动场景")

                # Typing a description switches the slot back to free description; clearing returns to auto
                page.locator("#wb-scene-input").fill("在海边堆沙堡")
                page.wait_for_function(
                    "() => document.querySelector('#wb-scene-preset-label')?.textContent.trim() === '自由描述'",
                    timeout=5000,
                )
                page.locator("#wb-scene-input").fill("")
                page.wait_for_function(
                    "() => document.querySelector('#wb-scene-preset-label')?.textContent.trim() === '自动场景'",
                    timeout=5000,
                )

                # Impressionist oil + bamboo fishing rod with no scene should land on the waterside pond scene
                page.locator("#wb-world-grid [data-world-id='impressionist_oil']").click()
                page.locator("#wb-outfit-preset-trigger").click()
                page.wait_for_timeout(120)
                page.locator("#wb-outfit-preset-list [data-outfit-id='fishing_rod']").click()
                self.assertEqual(page.locator("#wb-scene-preset-label").inner_text().strip(), "自动场景")
                page.locator("#wb-channel-select").select_option("cloud_ref")
                page.locator("#wb-count-seg [data-gen-count='1']").click()
                before = page.evaluate("() => fetch('/api/bootstrap').then(r => r.json()).then(b => (b.sessions || []).reduce((n, s) => n + s.runs.reduce((m, r) => m + r.items.length, 0), 0))")
                page.locator("#wb-generate-btn").click()
                page.wait_for_function(
                    """(prev) => fetch('/api/bootstrap').then(r => r.json()).then(b =>
                      (b.sessions || []).reduce((n, s) => n + s.runs.reduce((m, r) => m + r.items.length, 0), 0) > prev)""",
                    arg=before,
                    timeout=15000,
                )
                page.locator(".sidebar-nav [data-view='works']").click()
                # The grid renders from the page's polled session state; wait until the new work has been
                # merged (card count grew) before clicking, otherwise we may open an older seeded work.
                page.wait_for_function(
                    "(n) => document.querySelectorAll('#works-grid .work-card').length > n",
                    arg=before,
                    timeout=10000,
                )
                page.locator("#works-grid .work-card-media").first.click()
                page.wait_for_function("() => document.querySelector('#work-detail-dialog')?.open === true", timeout=5000)
                meta = page.locator("#work-detail-meta").inner_text()
                self.assertIn("睡莲池塘小木桥（自动）", meta)
                self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
                self.assertEqual(page_errors, [])
                self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")
            finally:
                browser.close()

    def test_studio_assets_works_and_multi_gen_end_to_end(self) -> None:
        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = None
            try:
                ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
                page = ctx.new_page()
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on("response", lambda r: failed_reqs.append(f"{r.status} {r.url}") if r.status >= 400 else None)

                page.goto(self.url, wait_until="networkidle")
                page.wait_for_timeout(300)

                # 1. Verify Asset Library (8 chars + 18 styles + category filters)
                styles_cfg = json.loads((REPO_ROOT / "presets" / "styles.json").read_text(encoding="utf-8"))["styles"]
                expected_styles_count = len(styles_cfg)
                expected_painting_count = sum(1 for s in styles_cfg if s.get("category") == "painting")
                self.assertEqual(expected_styles_count, 18)
                self.assertEqual(expected_painting_count, 4)

                page.locator(".sidebar-nav [data-view='assets']").click()
                page.wait_for_timeout(200)
                self.assertEqual(page.locator("#characters-grid .char-card").count(), 8)
                page.locator("#assets-tab-seg [data-asset-tab='styles']").click()
                page.wait_for_timeout(200)
                self.assertEqual(page.locator("#worlds-grid .world-card").count(), expected_styles_count)
                page.locator("#style-cat-bar [data-style-cat='painting']").click()
                self.assertEqual(page.locator("#worlds-grid .world-card").count(), expected_painting_count)
                page.locator("#style-cat-bar [data-style-cat='all']").click()

                # 2. Switch to Studio Workbench, verify Generate button has no icon, style-scoped scenes & independent actions!
                page.locator(".sidebar-nav [data-view='studio']").click()
                page.locator("#titlebar-layout-switch [data-layout='workbench']").click()
                page.wait_for_timeout(200)

                self.assertEqual(page.locator("#generate-submit-btn i").count(), 0)
                self.assertEqual(page.locator("#wb-generate-btn i").count(), 0)

                # Switching styles updates style-scoped scenes without touching chosen character, action or outfit preset
                page.locator("#wb-action-preset-trigger").click()
                page.wait_for_timeout(120)
                page.locator("#wb-action-preset-list [data-action-id='hands_on_hips']").click()
                self.assertEqual(page.locator("#wb-action-label").inner_text().strip(), "双手叉腰")

                page.locator("#wb-outfit-preset-trigger").click()
                page.wait_for_timeout(120)
                page.locator("#wb-outfit-preset-list [data-outfit-id='cool_sunglasses']").click()
                self.assertEqual(page.locator("#wb-outfit-label").inner_text().strip(), "酷黑墨镜")

                page.locator("#wb-world-grid [data-world-id='shuimo_ink']").click()
                page.wait_for_timeout(120)
                page.locator("#wb-scene-preset-trigger").click()
                page.wait_for_timeout(120)
                self.assertIn("写意水墨", page.locator("#wb-scene-popover-title").inner_text())
                self.assertEqual(page.locator("#wb-scene-preset-list [data-preset-id='shuimo_mountain']").count(), 1)
                self.assertEqual(page.locator("#wb-scene-preset-list [data-preset-id='rainy_store']").count(), 0)
                page.locator("#wb-scene-preset-list [data-preset-id='shuimo_mountain']").click()
                # Action & outfit stay completely independent after picking a style-scoped scene!
                self.assertEqual(page.locator("#wb-action-label").inner_text().strip(), "双手叉腰")
                self.assertEqual(page.locator("#wb-outfit-label").inner_text().strip(), "酷黑墨镜")

                # Switching workbench creation type to pure-white sticker hides style/scene & defaults ratio to 1:1
                page.locator("#wb-creation-type-seg [data-creation-type='sticker']").click()
                page.wait_for_timeout(120)
                self.assertTrue(page.locator("#wb-style-section").is_hidden())
                self.assertTrue(page.locator("#wb-scene-section").is_hidden())
                self.assertEqual(page.locator("#wb-ratio-select").input_value(), "1:1")
                page.locator("#wb-creation-type-seg [data-creation-type='scene']").click()
                page.wait_for_timeout(120)
                self.assertFalse(page.locator("#wb-style-section").is_hidden())
                self.assertEqual(page.locator("#wb-ratio-select").input_value(), "3:4")

                page.locator("#wb-channel-select").select_option("cloud_ref")
                page.locator("#wb-count-seg [data-gen-count='2']").click()
                page.locator("#wb-generate-btn").click()

                # Wait for 2 real generated cards to appear
                page.wait_for_function(
                    "() => document.querySelectorAll('#batch-stage-grid .batch-item-card:not(.pending-slot)').length === 2",
                    timeout=15000,
                )
                page.wait_for_timeout(300)

                # Switch to Focus View
                page.locator("#multi-view-seg [data-multi-view='focus']").click()
                self.assertFalse(page.locator("#multi-focus-stage").is_hidden())

                # 3. Verify Works Library renders all artworks without broken images
                page.locator(".sidebar-nav [data-view='works']").click()
                page.wait_for_timeout(250)
                self.assertGreaterEqual(page.locator("#works-grid .work-card").count(), 12)

                # Wait for visible artworks in viewport to finish decoding before asserting zero broken images
                page.wait_for_function(
                    """() => [...document.querySelectorAll('#works-grid img')]
                      .filter(i => i.offsetParent !== null && i.getBoundingClientRect().top < window.innerHeight)
                      .every(i => i.complete && i.naturalWidth > 0)""",
                    timeout=10000,
                )
                broken = page.evaluate("""() => [...document.querySelectorAll('img')]
                  .filter(i => i.offsetParent !== null && i.getBoundingClientRect().top < window.innerHeight && (!i.complete || i.naturalWidth === 0))
                  .map(i => i.getAttribute('src'))""")
                self.assertEqual(broken, [])

                # 4. Works batch selection contrast & hidden-selection pruning on filter switch
                page.locator("#works-batch-toggle-btn").click()
                page.wait_for_timeout(150)
                page.locator("#works-grid .work-card-media").first.click()
                page.wait_for_timeout(120)
                self.assertIn("已选 1 张", page.locator("#works-selected-count").inner_text())
                badge_colors = page.evaluate("""() => {
                  const b = document.querySelector('#works-grid .work-card.selected .work-select-badge');
                  if (!b) return null;
                  const cs = getComputedStyle(b);
                  return { color: cs.color, bg: cs.backgroundColor };
                }""")
                self.assertIsNotNone(badge_colors)
                self.assertNotEqual(badge_colors["color"], badge_colors["bg"], "Selected checkmark invisible on badge!")

                # Switching filter to something with no matching selected work MUST prune hidden selection to 0!
                page.locator("#works-search-input").fill("绝对搜不到的关键词xyz999")
                page.wait_for_function(
                    "() => document.querySelector('#works-selected-count')?.textContent?.includes('已选 0 张')",
                    timeout=5000,
                )
                page.locator("#works-search-input").fill("")
                page.wait_for_function("() => document.querySelectorAll('#works-grid .work-card').length >= 1", timeout=5000)
                page.locator("#works-batch-toggle-btn").click()

                # 5. Works detail prev/next navigation + nested dialog top-layer toast parenting
                page.locator("#works-grid .work-card-media").first.click()
                page.wait_for_function("() => document.querySelector('#work-detail-dialog')?.open === true", timeout=5000)
                first_title = page.locator("#work-detail-title").inner_text()
                first_img_src = page.locator("#work-detail-img").get_attribute("src") or ""
                self.assertNotEqual(first_title, "")
                page.locator("#work-next-btn").click()
                page.wait_for_function(
                    """([prevTitle, prevSrc]) => {
                      const t = document.querySelector('#work-detail-title')?.textContent || '';
                      const s = document.querySelector('#work-detail-img')?.getAttribute('src') || '';
                      return t !== prevTitle || s !== prevSrc;
                    }""",
                    arg=[first_title, first_img_src],
                    timeout=5000,
                )
                next_title = page.locator("#work-detail-title").inner_text()
                next_img_src = page.locator("#work-detail-img").get_attribute("src") or ""
                self.assertTrue(
                    next_title != first_title or next_img_src != first_img_src,
                    "Expected #work-next-btn to advance to a different work item",
                )
                page.locator("#work-prev-btn").click()
                page.wait_for_function(
                    """([prevTitle, prevSrc]) => {
                      const t = document.querySelector('#work-detail-title')?.textContent || '';
                      const s = document.querySelector('#work-detail-img')?.getAttribute('src') || '';
                      return t === prevTitle && s === prevSrc;
                    }""",
                    arg=[first_title, first_img_src],
                    timeout=5000,
                )
                # Open nested Post-Caption dialog on top of Work Detail -> toast host MUST be post-caption-dialog!
                page.locator("#work-detail-caption-btn").click()
                page.wait_for_timeout(180)
                toast_parent_id = page.evaluate("() => document.querySelector('#app-toast')?.parentElement?.id || ''")
                self.assertEqual(toast_parent_id, "post-caption-dialog")
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)

                # 6. Custom Character 4-card single row + two-step create & delete
                page.locator(".sidebar-nav [data-view='assets']").click()
                page.wait_for_timeout(150)
                page.locator("#assets-tab-seg [data-asset-tab='characters']").click()
                page.locator("#open-custom-char-btn").click()
                page.wait_for_timeout(180)
                base_tops = page.evaluate("""() => [...document.querySelectorAll('#cc-base-grid .base-char-btn')]
                  .map(c => Math.round(c.getBoundingClientRect().top))""")
                self.assertEqual(len(set(base_tops)), 1, f"Base char cards wrapped unevenly: {base_tops}")

                page.locator("#new-char-name").fill("水豚")
                page.locator("#new-char-trait").fill("头顶小橘子淡定眯眼")
                # Pressing Escape must immediately reset Custom Character Creator back to Step 1
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)
                self.assertEqual(page.locator("#new-char-name").input_value(), "")
                page.locator("#open-custom-char-btn").click()
                page.wait_for_timeout(150)
                page.locator("#new-char-name").fill("水豚")
                page.locator("#new-char-trait").fill("头顶小橘子淡定眯眼")
                page.locator("#custom-char-step1 button[type='submit']").click()
                page.wait_for_function(
                    "() => !document.querySelector('#custom-char-step2').hidden && !document.querySelector('#cc-preview-sheet').hidden",
                    timeout=10000,
                )
                page.locator("#cc-confirm-save-btn").click()
                page.wait_for_function(
                    """() => {
                      const dlg = document.querySelector('#custom-char-dialog');
                      const studio = document.querySelector('#view-studio');
                      return Boolean(dlg && !dlg.open && studio && !studio.hidden);
                    }""",
                    timeout=10000,
                )
                page.locator(".sidebar-nav [data-view='assets']").click()
                page.locator("#assets-tab-seg [data-asset-tab='characters']").click()
                page.wait_for_function(
                    """() => {
                      const cards = document.querySelectorAll('#characters-grid .char-card');
                      const delBtn = document.querySelector('#characters-grid [data-del-custom-char]');
                      return cards.length === 9 && Boolean(delBtn && delBtn.offsetParent !== null);
                    }""",
                    timeout=10000,
                )
                self.assertEqual(page.locator("#characters-grid .char-card").count(), 9)

                # Delete newly created custom char with confirm dialog accepted
                page.once("dialog", lambda d: d.accept())
                page.locator("#characters-grid [data-del-custom-char]").first.click()
                page.wait_for_function(
                    "() => document.querySelectorAll('#characters-grid .char-card').length === 8",
                    timeout=10000,
                )
                self.assertEqual(page.locator("#characters-grid .char-card").count(), 8)

                # 7. Settings dialog search, empty state, exact active tab restore, & Engine setup UI checks
                page.locator("#open-settings-btn").click()
                page.wait_for_timeout(180)
                page.locator(".settings-nav [data-settings-tab='engine']").click()
                page.wait_for_timeout(120)
                # Test local engine mode switcher (auto / qil / sdcpp) persists cleanly without hiding #test-engine-btn
                page.locator("#setting-local-engine-seg [data-local-engine='sdcpp']").click()
                page.wait_for_function(
                    "() => !document.querySelector('#sdcpp-settings-group').hidden && document.querySelector('#local-qil-path-row').hidden",
                    timeout=5000,
                )
                self.assertFalse(page.locator("#test-engine-btn").is_hidden())
                page.locator("#setting-local-engine-seg [data-local-engine='qil']").click()
                page.wait_for_function(
                    "() => document.querySelector('#sdcpp-settings-group').hidden && !document.querySelector('#local-qil-path-row').hidden",
                    timeout=5000,
                )
                page.locator("#setting-local-engine-seg [data-local-engine='auto']").click()
                page.wait_for_function(
                    "() => !document.querySelector('#sdcpp-settings-group').hidden && !document.querySelector('#local-qil-path-row').hidden",
                    timeout=5000,
                )
                # Test local engine detection button runs cleanly without errors
                with page.expect_response("**/api/setup/test-engine", timeout=10000):
                    page.locator("#test-engine-btn").click()
                page.wait_for_function(
                    """() => {
                      const btn = document.querySelector('#test-engine-btn');
                      const badge = document.querySelector('#setting-local-badge');
                      return btn && !btn.disabled && badge && badge.textContent.trim().length > 0;
                    }""",
                    timeout=10000,
                )
                # Clear stored key first so client-side empty-key check fires with zero HTTP 400, then restore mock cloud config
                page.once("dialog", lambda d: d.accept())
                page.locator("#clear-cloud-key-btn").click()
                page.wait_for_function("() => document.querySelector('#clear-cloud-key-btn')?.hidden === true", timeout=5000)
                page.locator("#cloud-url-input").fill("https://api.openai.com/v1")
                page.locator("#cloud-key-input").fill("")
                page.locator("#test-cloud-btn").click()
                page.wait_for_function(
                    """() => {
                      const box = document.querySelector('#cloud-test-result');
                      return box && !box.hidden && box.classList.contains('err') && box.textContent.includes('API Key');
                    }""",
                    timeout=5000,
                )
                self.assertFalse(page.locator("#cloud-test-result").is_hidden())
                self.assertIn("API Key", page.locator("#cloud-test-result").inner_text())

                # Reconnect mock cloud through real UI test + save
                page.locator("#cloud-url-input").fill(self.mock_cloud.api_base)
                page.locator("#cloud-model-input").fill("mock-image-edit")
                page.locator("#cloud-key-input").fill(self.mock_cloud.expected_key)
                page.locator("#test-cloud-btn").click()
                page.wait_for_function("() => document.querySelector('#cloud-test-result')?.classList.contains('ok')", timeout=5000)
                page.locator("#save-engine-settings-btn").click()
                page.wait_for_function("() => document.querySelector('#clear-cloud-key-btn')?.hidden === false", timeout=5000)

                page.locator("#settings-search").fill("完全不存在的设置项zzz")
                page.wait_for_timeout(120)
                self.assertFalse(page.locator("#settings-empty-state").is_hidden())
                page.locator("#settings-search").fill("")
                page.wait_for_timeout(120)
                self.assertTrue(page.locator("#settings-empty-state").is_hidden())
                self.assertEqual(page.locator("#settings-section-title").inner_text(), "生图引擎")
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)

                # 7b. Verify v0.1.3 label, 2 single-line engine cards, & 2-route Onboarding Wizard
                page.locator("#open-settings-btn").click()
                page.wait_for_timeout(120)
                page.locator(".settings-nav [data-settings-tab='engine']").click()
                page.wait_for_timeout(120)
                self.assertIn("v0.1.3", page.locator("#settings-dialog").inner_text())
                self.assertEqual(page.locator("[data-engine-choice]").count(), 2)
                title_heights = page.evaluate("""() => [...document.querySelectorAll('[data-engine-choice] strong')]
                  .map(el => Math.round(el.getBoundingClientRect().height))""")
                self.assertTrue(all(h <= 26 for h in title_heights), f"Engine card titles wrapped: {title_heights}")
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)

                with page.expect_response("**/api/setup/inspect", timeout=10000):
                    page.locator("#open-onboarding-btn").click()
                self.assertEqual(page.locator("[data-onboard-route]").count(), 2)
                page.locator("[data-onboard-route='cloud']").click()
                page.locator("#start-onboard-btn").click()
                page.wait_for_function("() => !document.querySelector('#onboarding-dialog').open", timeout=10000)
                self.assertEqual(page.locator("#engine-label").inner_text().strip(), "云端接口")
                self.assertFalse(page.locator("#engine-status-dot").evaluate("el => el.classList.contains('warn')"))

                # Low-VRAM onboarding regression: local route must guide sd-cli low-VRAM setup instead of qil.exe
                from unittest import mock as _mock
                from app import setup_manager as _sm

                fake_1650 = {"detected": True, "vendor": "nvidia", "name": "NVIDIA GTX 1650", "vram_gb": 4.0, "free_vram_gb": 3.5, "driver_version": "536.23"}
                with (
                    _mock.patch.object(_sm, "_detect_gpu", return_value=fake_1650),
                    _mock.patch.object(_sm, "_detect_non_nvidia_gpus", return_value=[]),
                    _mock.patch.object(_sm, "find_qil_executable", return_value=None),
                    _mock.patch.object(_sm, "find_sdcpp_executable", return_value=None),
                    _mock.patch.object(_sm, "collect_sdcpp_model_search_dirs", return_value=[]),
                ):
                    with page.expect_response("**/api/setup/inspect", timeout=10000):
                        page.locator("#open-onboarding-btn").click()
                    page.locator("[data-onboard-route='local']").click()
                    page.locator("#start-onboard-btn").click()
                    page.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=8000)
                    toast_1650 = page.locator("#app-toast").inner_text().strip()
                    self.assertIn("低显存", toast_1650)
                    self.assertNotIn("qil.exe", toast_1650)
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(150)

                # Switch back to configured cloud_ref for Step 8
                self.mock_cloud.configure_server(self.server)
                with page.expect_response("**/api/setup/inspect", timeout=10000):
                    page.locator("#open-onboarding-btn").click()
                page.locator("[data-onboard-route='cloud']").click()
                page.locator("#start-onboard-btn").click()
                page.wait_for_function("() => !document.querySelector('#onboarding-dialog').open", timeout=10000)

                # 8. New creation starts genuinely EMPTY (zero pre-filled sample artwork), then conflict override works
                page.locator(".sidebar-nav [data-view='studio']").click()
                page.locator("#titlebar-layout-switch [data-layout='chat']").click()
                page.locator("#new-creation-btn").click()
                page.wait_for_timeout(200)
                self.assertFalse(page.locator("#empty-stage-placeholder").is_hidden())
                self.assertTrue(page.locator("#artwork-frame").is_hidden())
                self.assertTrue(page.locator("#single-artwork-actions").is_hidden())
                self.assertEqual(page.locator("#version-rail-count").inner_text().strip(), "版本 0")

                page.locator("#count-trigger").click()
                page.wait_for_function("() => document.querySelector('#spec-bundle-popover')?.matches(':popover-open') === true", timeout=5000)
                page.locator("#ratio-list [data-ratio='16:9']").click()
                page.locator("#chat-speed-seg [data-speed='turbo']").click()
                page.locator("#count-list [data-gen-count='2']").click()
                self.assertIn("16:9", page.locator("#chat-spec-bundle-label").inner_text())
                self.assertIn("快速模式", page.locator("#chat-spec-bundle-label").inner_text())
                self.assertIn("2 张", page.locator("#chat-spec-bundle-label").inner_text())
                self.assertTrue(page.locator("#wb-speed-seg [data-speed='turbo']").evaluate("el => el.classList.contains('active')"))

                # Zero nested buttons anywhere on page
                self.assertEqual(page.evaluate("() => document.querySelectorAll('button button').length"), 0)

                # Composer deck collapse & summary expand
                page.locator("#composer-deck-toggle-btn").click()
                self.assertTrue(page.locator("#composer-deck-grid").is_hidden())
                self.assertFalse(page.locator("#composer-deck-summary").is_hidden())
                page.locator("#composer-deck-summary").click()
                self.assertFalse(page.locator("#composer-deck-grid").is_hidden())

                # Action & outfit preset clear buttons, chat creation-type dropdown, and mode popover multi-character card strip
                page.locator("#action-picker-trigger").click()
                page.wait_for_function("() => document.querySelector('#action-popover')?.matches(':popover-open') === true", timeout=5000)
                page.locator("#action-preset-list [data-action-id='wave_hello']").click()
                self.assertFalse(page.locator("#clear-action-preset-btn").is_hidden())
                page.locator("#clear-action-preset-btn").click()
                self.assertEqual(page.locator("#chip-action-label").inner_text().strip(), "动作与表情")

                page.locator("#outfit-picker-trigger").click()
                page.wait_for_function("() => document.querySelector('#outfit-popover')?.matches(':popover-open') === true", timeout=5000)
                page.locator("#outfit-preset-list [data-outfit-id='hot_drink']").click()
                self.assertFalse(page.locator("#clear-outfit-preset-btn").is_hidden())
                page.locator("#clear-outfit-preset-btn").click()
                self.assertEqual(page.locator("#chip-outfit-label").inner_text().strip(), "装扮与道具")

                # Chat toolbar collapsible dropdown toggles sticker mode cleanly (2 slots, hides style/scene/enhance, 1:1)
                page.locator("#creation-type-trigger").click()
                page.wait_for_function("() => document.querySelector('#creation-type-popover')?.matches(':popover-open') === true", timeout=5000)
                page.locator("#creation-type-popover [data-creation-type='sticker']").click()
                page.wait_for_timeout(120)
                self.assertEqual(page.locator("#chat-creation-type-label").inner_text().strip(), "纯白表情包")
                self.assertTrue(page.locator("#composer-slot-style").is_hidden())
                self.assertTrue(page.locator("#composer-slot-scene").is_hidden())
                self.assertTrue(page.locator("#enhance-btn").is_hidden())
                self.assertIn("1:1", page.locator("#chat-spec-bundle-label").inner_text())

                # Auto-caption lives in bottom toolbar and stays accessible in sticker mode
                page.locator("#auto-caption-trigger").click()
                page.wait_for_function("() => document.querySelector('#auto-caption-popover')?.matches(':popover-open') === true", timeout=5000)
                page.locator("#auto-caption-popover [data-auto-cap-style='redbar']").click()
                self.assertFalse(page.locator("#clear-auto-cap-slot-btn").is_hidden())
                page.locator("#clear-auto-cap-slot-btn").click()
                self.assertTrue(page.locator("#clear-auto-cap-slot-btn").is_hidden())

                # Switch back to scene mode via collapsible dropdown
                page.locator("#creation-type-trigger").click()
                page.wait_for_function("() => document.querySelector('#creation-type-popover')?.matches(':popover-open') === true", timeout=5000)
                page.locator("#creation-type-popover [data-creation-type='scene']").click()
                page.wait_for_timeout(120)
                self.assertFalse(page.locator("#composer-slot-style").is_hidden())
                self.assertFalse(page.locator("#enhance-btn").is_hidden())

                page.locator("#mode-trigger").click()
                page.wait_for_function("() => document.querySelector('#mode-popover')?.matches(':popover-open') === true", timeout=5000)
                page.locator("#mode-list [data-gen-mode='group']").click()
                self.assertGreaterEqual(page.locator("#composer-char-strip .char-ref-card").count(), 2)
                page.locator("#composer-char-strip .char-ref-remove").first.click()
                self.assertEqual(page.locator("#composer-char-strip .char-ref-card").count(), 1)
                self.assertEqual(page.locator("#chat-mode-label").inner_text().strip(), "单图")

                # Reset ratio/count/scene for single-image generation check
                page.locator("#count-trigger").click()
                page.locator("#ratio-list [data-ratio='3:4']").click()
                page.locator("#count-list [data-gen-count='1']").click()
                page.locator("#channel-trigger").click()
                page.locator("#channel-list [data-channel='cloud_ref']").click()
                page.locator("#style-picker-trigger").click()
                page.locator("#popover-world-list [data-world-id='azure_horizon']").click()
                page.locator("#scene-preset-trigger").click()
                page.wait_for_function("() => document.querySelector('#scene-preset-popover')?.matches(':popover-open') === true", timeout=5000)
                page.locator("#scene-preset-list [data-preset-id='azure_lake']").click()
                self.assertFalse(page.locator("#clear-scene-preset-btn").is_hidden())
                page.locator("#clear-scene-preset-btn").click()
                self.assertEqual(page.locator("#chip-scene-preset-label").inner_text().strip(), "场景")
                page.locator("#scene-input").fill("深夜在路灯下喝热豆浆")
                page.locator("#generate-submit-btn").click()
                page.wait_for_function(
                    "() => !document.querySelector('#studio-conflict-banner').hidden && !document.querySelector('#artwork-frame').hidden",
                    timeout=10000,
                )
                page.wait_for_function(
                    "() => document.querySelector('#gen-progress-overlay').hidden && !document.querySelector('#single-artwork-actions').hidden",
                    timeout=10000,
                )
                self.assertTrue(page.locator("#empty-stage-placeholder").is_hidden())
                self.assertFalse(page.locator("#studio-conflict-banner").is_hidden())
                self.assertEqual(page.locator("#version-rail-count").inner_text().strip(), "版本 1")

                # 9. Post-caption burn-in and clear back to none
                page.locator("#open-post-caption-btn").click()
                page.wait_for_function("() => document.querySelector('#post-caption-dialog')?.open === true", timeout=5000)
                page.locator("#post-caption-style-row [data-post-cap='redbar']").click()
                page.locator("#post-caption-input").fill("打工人永不认输")
                page.locator("#apply-post-caption-btn").click()
                page.wait_for_function(
                    """() => {
                      const dlg = document.querySelector('#post-caption-dialog');
                      const src = document.querySelector('#stage-image')?.getAttribute('src') || '';
                      return dlg && !dlg.open && src.includes('data/captioned/');
                    }""",
                    timeout=10000,
                )
                self.assertIn("data/captioned/", page.locator("#stage-image").get_attribute("src") or "")

                page.locator("#open-post-caption-btn").click()
                page.wait_for_function("() => document.querySelector('#post-caption-dialog')?.open === true", timeout=5000)
                page.locator("#post-caption-style-row [data-post-cap='none']").click()
                page.locator("#apply-post-caption-btn").click()
                page.wait_for_function(
                    """() => {
                      const dlg = document.querySelector('#post-caption-dialog');
                      const src = document.querySelector('#stage-image')?.getAttribute('src') || '';
                      return dlg && !dlg.open && !src.includes('data/captioned/');
                    }""",
                    timeout=10000,
                )
                self.assertNotIn("data/captioned/", page.locator("#stage-image").get_attribute("src") or "")

                # 10. Single-image empty stage preserves full progress frame size (NEVER collapses to 2x2!)
                empty_frame_size = page.evaluate("""() => {
                  const f = document.querySelector('#artwork-frame');
                  const img = document.querySelector('#stage-image');
                  const prevHidden = img.hidden;
                  img.hidden = true;
                  f.classList.add('is-empty-stage');
                  const r = f.getBoundingClientRect();
                  img.hidden = prevHidden;
                  f.classList.remove('is-empty-stage');
                  return { w: Math.round(r.width), h: Math.round(r.height) };
                }""")
                self.assertGreaterEqual(empty_frame_size["w"], 250, f"Empty stage collapsed horizontally: {empty_frame_size}")
                self.assertGreaterEqual(empty_frame_size["h"], 260, f"Empty stage collapsed vertically: {empty_frame_size}")

                # 11. Narrow viewport (860x720) has zero horizontal overflow & usable settings dialog + 560px single-col grid
                page.set_viewport_size({"width": 860, "height": 720})
                page.wait_for_timeout(200)
                ov = page.evaluate("() => ({sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth})")
                self.assertLessEqual(ov["sw"], ov["cw"] + 2, f"Narrow viewport overflow: {ov}")
                page.locator("#open-settings-btn").click()
                page.wait_for_timeout(180)
                s_rect = page.evaluate("""() => {
                  const d = document.querySelector('#settings-dialog').getBoundingClientRect();
                  return { bottom: d.bottom, vh: window.innerHeight, w: d.width, vw: window.innerWidth };
                }""")
                self.assertLessEqual(s_rect["bottom"], s_rect["vh"] + 4)
                self.assertLessEqual(s_rect["w"], s_rect["vw"] + 4)
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)

                # Verify @container canvas (max-width: 520px) collapses 4-card grid cleanly to 1 column
                page.set_viewport_size({"width": 560, "height": 720})
                page.wait_for_timeout(180)
                narrow_cols = page.evaluate("""() => {
                  const g = document.querySelector('#batch-stage-grid');
                  const st = document.querySelector('#batch-artwork-stage');
                  const prevHidden = st.hidden;
                  st.hidden = false;
                  g.dataset.count = '4';
                  const cols = getComputedStyle(g).gridTemplateColumns.trim().split(/\\s+/).length;
                  st.hidden = prevHidden;
                  return cols;
                }""")
                self.assertEqual(narrow_cols, 1, f"4-card grid failed to collapse on narrow canvas: {narrow_cols} cols")
            finally:
                if ctx is not None:
                    ctx.close()
                browser.close()

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")

    def test_caption_studio_stage2_regressions(self) -> None:
        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = None
            try:
                ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
                page = ctx.new_page()
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on("response", lambda r: failed_reqs.append(f"{r.status} {r.url}") if r.status >= 400 else None)

                page.goto(self.url, wait_until="networkidle")
                # Launch opens a blank creation; reopen the demo session that already has a generated image
                page.locator("#history-list [data-session-id='s_rainy']").click()
                page.locator("#open-post-caption-btn").click()
                page.wait_for_function("() => document.querySelector('#post-caption-dialog')?.open === true", timeout=5000)

                # FE-02 & FE-11: style switch resets bgOpacity and updates aria-pressed
                page.locator("#post-caption-style-row [data-post-cap='redbar']").click()
                self.assertEqual(page.locator("#post-caption-style-row [data-post-cap='redbar']").get_attribute("aria-pressed"), "true")
                self.assertEqual(page.locator("#post-caption-opacity").input_value(), "96")
                page.locator("#post-caption-style-row [data-post-cap='bottom_sub']").click()
                self.assertEqual(page.locator("#post-caption-style-row [data-post-cap='redbar']").get_attribute("aria-pressed"), "false")
                self.assertEqual(page.locator("#post-caption-style-row [data-post-cap='bottom_sub']").get_attribute("aria-pressed"), "true")
                self.assertEqual(page.locator("#post-caption-opacity").input_value(), "0")
                page.locator("#post-caption-style-row [data-post-cap='redbar']").click()
                self.assertEqual(page.locator("#post-caption-opacity").input_value(), "96")

                # FE-10: stroke slider supports backend 250% max
                self.assertEqual(page.locator("#post-caption-stroke").get_attribute("max"), "250")
                page.locator("#post-caption-stroke").fill("250")
                page.locator("#post-caption-stroke").dispatch_event("input")
                self.assertEqual(page.locator("#post-caption-stroke-val").inner_text().strip(), "250%")

                # FE-04 & FE-11: HSV picker preserves Hue from pure white and updates aria-valuetext
                page.locator("#text-color-picker-trigger").click()
                page.locator("#post-caption-text-color-grid [data-cap-swatch='#FFFFFF']").click()
                page.locator("#text-color-picker-trigger").click()
                page.locator("#text-color-custom-toggle").click()
                page.locator("#text-color-hue-range").fill("200")
                page.locator("#text-color-hue-range").dispatch_event("input")
                pad_bg = page.evaluate("() => getComputedStyle(document.querySelector('#text-color-sv-pad')).backgroundColor")
                self.assertNotEqual(pad_bg, "rgb(255, 0, 0)", f"Hue reset to red from white: {pad_bg}")
                self.assertIn("200°", page.locator("#text-color-sv-pad").get_attribute("aria-valuetext") or "")
                page.locator("#text-color-picker-trigger").click()

                # FE-03: deleting layer 0 preserves promoted layer's fontBold
                page.locator("#post-caption-input").fill("第一层")
                page.locator("#add-caption-layer-btn").click()
                page.locator("#post-caption-style-row [data-post-cap='bubble']").click()
                page.locator("#post-caption-input").fill("第二层加粗")
                page.locator("#post-caption-bold-btn").click()
                self.assertEqual(page.locator("#post-caption-bold-btn").get_attribute("aria-pressed"), "true")
                page.locator("#post-caption-layers-bar .caption-layer-pill").first.click()
                self.assertEqual(page.locator("#post-caption-bold-btn").get_attribute("aria-pressed"), "false")
                page.locator("#del-caption-layer-btn").click()
                self.assertEqual(page.locator("#post-caption-bold-btn").get_attribute("aria-pressed"), "true")

                # FE-09: sticker-only work detail displays active sticker style instead of 无配字
                page.locator("#post-caption-style-row [data-post-cap='bubble']").click()
                page.locator("#add-caption-layer-btn").click()
                page.locator("#post-caption-style-row [data-post-cap='burst']").click()
                page.locator("#post-caption-input").fill("爆炸贴纸")
                page.locator("#post-caption-layers-bar .caption-layer-pill").first.click()
                page.locator("#post-caption-style-row [data-post-cap='none']").click()
                page.locator("#apply-post-caption-btn").click()
                page.wait_for_function("() => !document.querySelector('#post-caption-dialog').open", timeout=10000)
                page.locator(".sidebar-nav [data-view='works']").click()
                page.locator("#works-type-filter").select_option("captioned")
                page.wait_for_function("() => document.querySelectorAll('#works-grid .work-card').length >= 1", timeout=5000)
                page.locator("#works-grid .work-card-media").first.click()
                page.wait_for_function("() => document.querySelector('#work-detail-dialog')?.open === true", timeout=5000)
                detail_meta = page.locator("#work-detail-meta").inner_text()
                self.assertIn("配字：爆炸框", detail_meta)
                self.assertNotIn("配字：无配字", detail_meta)
                page.keyboard.press("Escape")

                # FE-11: titlebar layout switch hidden below 960px
                page.locator(".sidebar-nav [data-view='studio']").click()
                page.set_viewport_size({"width": 860, "height": 720})
                page.wait_for_timeout(150)
                self.assertTrue(page.locator("#titlebar-layout-switch").is_hidden())
            finally:
                if ctx is not None:
                    ctx.close()
                browser.close()

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")

    def test_video_ui_settings_modal_playback_and_clip_gif(self) -> None:
        import subprocess
        import urllib.parse
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from app.video_transcoder import find_ffmpeg_executable

        ffmpeg_exe = find_ffmpeg_executable()
        if ffmpeg_exe is None:
            self.skipTest("Local ffmpeg executable not available")

        mp4_path = Path(self._tmp.name) / "e2e_vid.mp4"
        res = subprocess.run(
            [
                str(ffmpeg_exe), "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                "-t", "2", "-c:v", "mpeg4", "-q:v", "4", "-c:a", "aac", "-b:a", "64k", "-shortest",
                str(mp4_path),
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        mp4_bytes = mp4_path.read_bytes()

        class _VideoMockHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _send_json(self, code: int, obj: dict) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/api/v1/tasks/naiwa-connectivity-probe":
                    self._send_json(404, {"code": "TaskNotFound", "message": "not found"})
                    return
                if parsed.path.startswith("/api/v1/tasks/"):
                    port = self.server.server_address[1]
                    self._send_json(
                        200,
                        {"output": {"task_status": "SUCCEEDED", "video_url": f"http://127.0.0.1:{port}/media/e2e.mp4"}},
                    )
                    return
                if parsed.path == "/media/e2e.mp4":
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(mp4_bytes)))
                    self.end_headers()
                    self.wfile.write(mp4_bytes)
                    return
                self._send_json(404, {"message": "not found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                if length > 0:
                    self.rfile.read(length)
                self._send_json(200, {"output": {"task_id": "ds-e2e-1", "task_status": "PENDING"}})

        vmock = ThreadingHTTPServer(("127.0.0.1", 0), _VideoMockHandler)
        vbase = f"http://127.0.0.1:{vmock.server_address[1]}/api/v1"
        vthread = threading.Thread(target=vmock.serve_forever, daemon=True)
        vthread.start()

        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                ctx = None
                try:
                    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
                    page = ctx.new_page()
                    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                    page.on("pageerror", lambda e: page_errors.append(str(e)))
                    page.on("response", lambda r: failed_reqs.append(f"{r.status} {r.url}") if r.status >= 400 else None)

                    page.goto(self.url, wait_until="networkidle")
                    page.wait_for_timeout(300)
                    # Launch opens a blank creation; reopen the demo session that already has generated images
                    page.locator("#history-list [data-session-id='s_rainy']").click()

                    # 1. Settings -> Video Interface: 4 providers, happywan public-domain warning, test & save
                    page.locator("#open-engine-btn").click()
                    page.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)
                    self.assertEqual(page.locator("#video-provider-select option").count(), 4)
                    page.locator("#video-provider-select").select_option("dashscope_wan")
                    page.locator("#video-model-select").select_option("happywan")
                    self.assertFalse(page.locator("#video-domain-warn").is_hidden())
                    # D9: empty workspace URL keeps domain warning visible
                    page.locator("#video-region-select").select_option("workspace")
                    self.assertFalse(page.locator("#video-domain-warn").is_hidden())
                    page.locator("#video-model-select").select_option("wan2.6-i2v-flash")
                    self.assertTrue(page.locator("#video-domain-warn").is_hidden())
                    page.locator("#video-url-input").fill(vbase)
                    page.locator("#video-key-input").fill("sk-e2e-video-123456")
                    page.locator("#test-video-btn").click()
                    page.wait_for_function(
                        "() => document.querySelector('#video-test-result')?.classList.contains('ok')",
                        timeout=8000,
                    )
                    # Verify C10: saving video settings does not wipe unsaved Cloud Image URL edits
                    page.locator("#cloud-url-input").fill("https://unsaved-cloud.example.com/v1")
                    page.locator("#save-video-settings-btn").click()
                    page.wait_for_function(
                        "() => document.querySelector('#setting-video-badge')?.textContent?.trim() === '已配置'",
                        timeout=5000,
                    )
                    self.assertEqual(
                        page.locator("#cloud-url-input").input_value(),
                        "https://unsaved-cloud.example.com/v1",
                    )
                    # CS-UX-21: unsaved #cloud-url-input triggers confirmation dialog before closing Settings
                    page.once("dialog", lambda d: d.accept())
                    page.keyboard.press("Escape")
                    page.wait_for_function("() => !document.querySelector('#settings-dialog')?.open", timeout=5000)

                    # 2. Open "转视频" modal: B3 cross-provider mismatch, B4 r2v ref tag, dynamic duration & cost warning
                    page.locator("#open-video-gen-stage-btn").click()
                    page.wait_for_function("() => document.querySelector('#video-gen-dialog')?.open === true", timeout=5000)
                    # B3: switching provider without saving in Settings warns & disables submit
                    page.locator("#vgen-provider-select").select_option("minimax_video")
                    self.assertFalse(page.locator("#vgen-domain-warn").is_hidden())
                    self.assertTrue(page.locator("#vgen-submit-btn").is_disabled())
                    page.locator("#vgen-provider-select").select_option("dashscope_wan")
                    page.locator("#vgen-model-select").select_option("wan2.6-i2v-flash")
                    self.assertTrue(page.locator("#vgen-domain-warn").is_hidden())
                    self.assertFalse(page.locator("#vgen-submit-btn").is_disabled())
                    # B4: r2v mode labels displayed artwork as "参考图" and shows checked ref item
                    page.locator("#vgen-model-select").select_option("happywan")
                    self.assertEqual(page.locator("#vgen-dur-range").get_attribute("max"), "45")
                    page.locator("#vgen-mode-seg [data-vgen-mode='r2v']").click()
                    self.assertEqual(page.locator("#vgen-first-frame-tag").inner_text().strip(), "参考图（已选 1 张）")
                    self.assertFalse(page.locator("#vgen-r2v-refs-list").is_hidden())
                    self.assertGreaterEqual(page.locator("#vgen-r2v-refs-list input[type='checkbox']:checked").count(), 1)
                    page.locator("#vgen-model-select").select_option("wan2.6-i2v-flash")
                    self.assertEqual(page.locator("#vgen-dur-range").get_attribute("max"), "15")
                    # D5: typing 0 clamps to minD (2) without losing focus
                    dur_input = page.locator("#vgen-dur-input")
                    dur_input.focus()
                    dur_input.fill("0")
                    dur_input.dispatch_event("change")
                    self.assertEqual(dur_input.input_value(), "2")
                    self.assertEqual(page.evaluate("() => document.activeElement?.id"), "vgen-dur-input")
                    dur_input.fill("15")
                    dur_input.dispatch_event("change")
                    self.assertTrue("warn" in (page.locator("#vgen-cost-bar").get_attribute("class") or ""))

                    # Set 5s and submit video generation
                    page.locator("#vgen-dur-input").fill("5")
                    page.locator("#vgen-dur-input").dispatch_event("change")
                    page.locator("#vgen-submit-btn").click()

                    # Wait for <video id="stage-video"> to become visible with real .mp4 src & download name
                    page.wait_for_function(
                        "() => { const v = document.querySelector('#stage-video'); return v && !v.hidden && (v.getAttribute('src') || '').endsWith('.mp4'); }",
                        timeout=30000,
                    )
                    # E2E-01: progress overlay & cancel button must disappear and stay hidden after completion
                    page.wait_for_function(
                        """() => {
                          const ov = document.querySelector('#gen-progress-overlay');
                          const btn = document.querySelector('#single-cancel-gen-btn');
                          return Boolean(ov && ov.hidden && getComputedStyle(ov).display === 'none'
                            && (!btn || btn.offsetParent === null || getComputedStyle(btn).display === 'none'));
                        }""",
                        timeout=8000,
                    )
                    page.wait_for_timeout(600)
                    ov_after = page.evaluate(
                        """() => {
                          const ov = document.querySelector('#gen-progress-overlay');
                          return { hidden: Boolean(ov?.hidden), display: ov ? getComputedStyle(ov).display : '' };
                        }"""
                    )
                    self.assertTrue(
                        ov_after["hidden"] and ov_after["display"] == "none",
                        f"Progress overlay stuck visible after video completion: {ov_after}",
                    )
                    dl_name = page.locator("#download-stage-btn").get_attribute("download") or ""
                    self.assertTrue(dl_name.endswith(".mp4"), f"Expected .mp4 download name, got {dl_name}")

                    # 3. C8 pause #stage-video when switching to Works -> "video" filter -> open Detail -> toggle GIF -> clip GIF
                    page.evaluate("() => { const v = document.querySelector('#stage-video'); if (v) v.play().catch(() => {}); }")
                    page.locator(".sidebar-nav [data-view='works']").click()
                    self.assertTrue(page.evaluate("() => Boolean(document.querySelector('#stage-video')?.paused)"))
                    page.locator("#works-type-filter").select_option("video")
                    page.wait_for_function("() => document.querySelectorAll('#works-grid .work-card').length >= 1", timeout=5000)
                    # D7: Works search matches videoModel (allow 150ms debounce to settle)
                    page.locator("#works-search-input").fill("wan2.6-i2v-flash")
                    page.wait_for_timeout(300)
                    page.wait_for_function("() => document.querySelectorAll('#works-grid .work-card').length >= 1", timeout=5000)
                    page.locator("#works-search-input").fill("")
                    page.wait_for_timeout(300)
                    page.wait_for_function("() => document.querySelectorAll('#works-grid .work-card').length >= 1", timeout=5000)
                    page.locator("#works-grid .work-card-media").first.click()
                    page.wait_for_function("() => document.querySelector('#work-detail-dialog')?.open === true", timeout=5000)
                    self.assertFalse(page.locator("#work-detail-video-bar").is_hidden())
                    self.assertTrue((page.locator("#work-detail-download-btn").get_attribute("download") or "").endswith(".mp4"))
                    self.assertTrue((page.locator("#work-detail-download-gif-btn").get_attribute("download") or "").endswith(".gif"))

                    # Clip segment 0.3 -> 1.1s to GIF
                    page.locator("#clip-start-input").fill("0.3")
                    page.locator("#clip-end-input").fill("1.1")
                    page.locator("#clip-gif-submit-btn").click()
                    page.wait_for_function(
                        "() => { const i = document.querySelector('#work-detail-img'); return i && !i.hidden && (i.getAttribute('src') || '').endsWith('.gif'); }",
                        timeout=20000,
                    )
                    page.keyboard.press("Escape")
                finally:
                    if ctx is not None:
                        ctx.close()
                    browser.close()
        finally:
            vmock.shutdown()
            vmock.server_close()
            vthread.join(timeout=2.0)

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")

    def test_cloud_protocol_preview_and_active_video_recovery(self) -> None:
        """Cover UI-02 (protocol switch), UI-03 (no double-path preview), E2E-04 (cancel video), and reload recovery."""
        import urllib.parse
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _RunningVideoMockHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _send_json(self, code: int, obj: dict) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/api/v1/tasks/naiwa-connectivity-probe":
                    self._send_json(404, {"code": "TaskNotFound", "message": "not found"})
                    return
                if parsed.path.startswith("/api/v1/tasks/"):
                    self._send_json(200, {"output": {"task_status": "RUNNING"}})
                    return
                self._send_json(404, {"message": "not found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                if length > 0:
                    self.rfile.read(length)
                self._send_json(200, {"output": {"task_id": "ds-recover-1", "task_status": "PENDING"}})

        vmock = ThreadingHTTPServer(("127.0.0.1", 0), _RunningVideoMockHandler)
        vbase = f"http://127.0.0.1:{vmock.server_address[1]}/api/v1"
        vthread = threading.Thread(target=vmock.serve_forever, daemon=True)
        vthread.start()

        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                ctx = None
                try:
                    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
                    page = ctx.new_page()
                    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                    page.on("pageerror", lambda e: page_errors.append(str(e)))
                    page.on("response", lambda r: failed_reqs.append(f"{r.status} {r.url}") if r.status >= 400 else None)

                    page.goto(self.url, wait_until="networkidle")
                    page.locator("#open-engine-btn").click()
                    page.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)

                    # UI-02: switching cloud image protocols must not throw ReferenceError and should populate defaults
                    # Clear the local mock URL first so intentional preservation of custom relay URLs does not mask auto-fill.
                    page.locator("#cloud-url-input").fill("")
                    for proto, expected_host in (
                        ("openai_chat", "openrouter.ai"),
                        ("gemini_native", "generativelanguage.googleapis.com"),
                        ("dashscope_image", "dashscope.aliyuncs.com"),
                        ("pollinations", "pollinations.ai"),
                        ("comfyui", "127.0.0.1:8188"),
                        ("auto", "api.openai.com"),
                    ):
                        page.locator("#cloud-protocol-select").select_option(proto)
                        page.wait_for_timeout(80)
                        cur_url = page.locator("#cloud-url-input").input_value()
                        self.assertIn(expected_host, cur_url, f"Protocol {proto} did not fill expected default host: {cur_url}")

                    # UI-03: endpoint preview must never double-append paths or percent-encode {prompt}
                    page.locator("#cloud-protocol-select").select_option("auto")
                    page.locator("#cloud-url-input").fill("https://relay.example.com/v1/images/generations")
                    page.locator("#cloud-url-input").dispatch_event("input")
                    page.locator("#cloud-model-input").fill("flux-dev")
                    page.locator("#cloud-model-input").dispatch_event("input")
                    page.wait_for_function(
                        "() => { const el = document.querySelector('#cloud-endpoint-preview'); return el && !el.hidden && el.textContent.trim().length > 0; }",
                        timeout=5000,
                    )
                    preview_gen = page.locator("#cloud-endpoint-preview").inner_text()
                    self.assertIn("https://relay.example.com/v1/images/generations", preview_gen)
                    self.assertNotIn("/images/generations/v1/", preview_gen)
                    self.assertNotIn("/images/generations/images/", preview_gen)
                    self.assertNotIn("/v1/images/edits", preview_gen)

                    page.locator("#cloud-protocol-select").select_option("pollinations")
                    page.locator("#cloud-url-input").fill("https://gen.pollinations.ai")
                    page.locator("#cloud-url-input").dispatch_event("input")
                    page.locator("#cloud-model-input").fill("flux")
                    page.locator("#cloud-model-input").dispatch_event("input")
                    page.wait_for_function(
                        "() => (document.querySelector('#cloud-endpoint-preview')?.textContent || '').includes('pollinations.ai')",
                        timeout=5000,
                    )
                    preview_poll = page.locator("#cloud-endpoint-preview").inner_text()
                    self.assertNotIn("%7Bprompt%7D", preview_poll)

                    page.locator("#cloud-protocol-select").select_option("auto")
                    page.locator("#cloud-url-input").fill("https://relay.example.com")
                    page.locator("#cloud-url-input").dispatch_event("input")
                    page.locator("#cloud-model-input").fill("gemini-2.5-flash-image")
                    page.locator("#cloud-model-input").dispatch_event("input")
                    page.wait_for_function(
                        "() => (document.querySelector('#cloud-endpoint-preview')?.textContent || '').includes(':generateContent')",
                        timeout=5000,
                    )
                    self.assertNotIn("/v1/images/edits", page.locator("#cloud-endpoint-preview").inner_text())

                    # Configure local mock video backend (no ffmpeg needed for active job recovery + cancel)
                    page.locator("#video-provider-select").select_option("dashscope_wan")
                    page.locator("#video-model-select").select_option("wan2.6-i2v-flash")
                    page.locator("#video-url-input").fill(vbase)
                    page.locator("#video-key-input").fill("sk-e2e-recover-123456")
                    page.locator("#test-video-btn").click()
                    page.wait_for_function(
                        "() => document.querySelector('#video-test-result')?.classList.contains('ok')",
                        timeout=8000,
                    )
                    page.locator("#save-video-settings-btn").click()
                    page.wait_for_function(
                        "() => document.querySelector('#setting-video-badge')?.textContent?.trim() === '已配置'",
                        timeout=5000,
                    )
                    # Unsaved cloud preview edits may trigger CS-UX-21 discard confirmation on Escape
                    def _accept_once(d: object) -> None:
                        d.accept()  # type: ignore[attr-defined]

                    page.on("dialog", _accept_once)
                    try:
                        page.keyboard.press("Escape")
                        page.wait_for_function("() => !document.querySelector('#settings-dialog')?.open", timeout=5000)
                    finally:
                        page.remove_listener("dialog", _accept_once)

                    # Start a mock RUNNING video task and verify reload restores active job + overlay
                    page.locator("#history-list [data-session-id='s_rainy']").click()
                    page.locator("#open-video-gen-stage-btn").click()
                    page.wait_for_function("() => document.querySelector('#video-gen-dialog')?.open === true", timeout=5000)
                    page.locator("#vgen-submit-btn").click()
                    page.wait_for_function(
                        """() => fetch('/api/bootstrap').then(r => r.json()).then(b => (b.activeVideoJobs || []).length >= 1)""",
                        timeout=10000,
                    )
                    page.wait_for_function(
                        "() => { const ov = document.querySelector('#gen-progress-overlay'); return Boolean(ov && !ov.hidden); }",
                        timeout=10000,
                    )

                    page.reload(wait_until="networkidle")
                    page.wait_for_function(
                        """() => fetch('/api/bootstrap').then(r => r.json()).then(b => (b.activeVideoJobs || []).length >= 1)""",
                        timeout=10000,
                    )
                    page.locator("#history-list [data-session-id='s_rainy']").click()
                    page.wait_for_function(
                        """() => {
                          const ov = document.querySelector('#gen-progress-overlay');
                          const btn = document.querySelector('#single-cancel-gen-btn');
                          return Boolean(ov && !ov.hidden && btn && !btn.hidden);
                        }""",
                        timeout=10000,
                    )

                    # E2E-04: cancel the recovered active video task and confirm overlay & cancel button clear cleanly
                    page.locator("#single-cancel-gen-btn").click()
                    page.wait_for_function(
                        """() => fetch('/api/bootstrap').then(r => r.json()).then(b => (b.activeVideoJobs || []).length === 0)""",
                        timeout=10000,
                    )
                    page.wait_for_function(
                        """() => {
                          const ov = document.querySelector('#gen-progress-overlay');
                          return Boolean(ov && ov.hidden && getComputedStyle(ov).display === 'none');
                        }""",
                        timeout=10000,
                    )
                finally:
                    if ctx is not None:
                        ctx.close()
                    browser.close()
        finally:
            vmock.shutdown()
            vmock.server_close()
            vthread.join(timeout=2.0)

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")

    def test_fe_e2e_audit_regressions(self) -> None:
        """Cover all 8 fixes from audit-fe-e2e: multi-key manager, cross-tab sync, video import, recovery retry, popover Escape, toast geometry, and P3 checks."""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _MultiKeyCloudHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                auth = self.headers.get("Authorization") or ""
                if "sk-bad-" in auth:
                    raw = json.dumps({"error": {"message": "invalid key"}}).encode("utf-8")
                    self.send_response(401)
                else:
                    raw = json.dumps({"data": [{"id": "gpt-image-1"}]}).encode("utf-8")
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        kmock = ThreadingHTTPServer(("127.0.0.1", 0), _MultiKeyCloudHandler)
        kbase = f"http://127.0.0.1:{kmock.server_address[1]}/v1"
        kthread = threading.Thread(target=kmock.serve_forever, daemon=True)
        kthread.start()

        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                ctx = None
                try:
                    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
                    tab1 = ctx.new_page()
                    tab2 = ctx.new_page()
                    for pg in (tab1, tab2):
                        pg.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                        pg.on("pageerror", lambda e: page_errors.append(str(e)))
                        pg.on("response", lambda r: failed_reqs.append(f"{r.status} {r.url}") if r.status >= 400 else None)

                    tab1.goto(self.url, wait_until="networkidle")
                    tab2.goto(self.url, wait_until="networkidle")

                    # Seed saved DashScope video provider + key for video import tests
                    self.server.storage.update_settings(
                        {
                            "video_provider": "dashscope_wan",
                            "video_api_base": "https://dashscope.aliyuncs.com/api/v1",
                            "video_model": "wan2.6-i2v-flash",
                            "video_api_key": "sk-old-dashscope-key",
                        }
                    )
                    tab1.reload(wait_until="networkidle")
                    tab2.reload(wait_until="networkidle")

                    # --- Fix 1 & Fix 3: Multi-key manager (duplicates, uncheck/recheck order, delete, add, check_all_keys, clear meta) ---
                    tab1.locator("#open-engine-btn").click()
                    tab1.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)
                    tab1.locator("#cloud-key-manager-btn").click()
                    tab1.locator("#cloud-url-input").fill(kbase)
                    tab1.locator("#cloud-key-input").fill("sk-dup-aaaa1111, sk-dup-aaaa1111, sk-other-bbbb2222")
                    tab1.locator("#cloud-key-input").dispatch_event("input")

                    rows = tab1.locator("#cloud-key-manager-panel .key-manager-row")
                    self.assertEqual(rows.count(), 3)
                    self.assertIn("重复", rows.nth(1).inner_text())

                    # Uncheck row #1 -> only row #1 disabled, duplicate row #2 remains active in #cloud-key-input
                    rows.nth(0).locator("input[type='checkbox']").uncheck()
                    self.assertEqual(tab1.locator("#cloud-key-input").input_value(), "sk-dup-aaaa1111, sk-other-bbbb2222")
                    self.assertIn("已停用", rows.nth(0).inner_text())
                    # Recheck row #1 -> restores exact original position
                    rows.nth(0).locator("input[type='checkbox']").check()
                    self.assertEqual(
                        tab1.locator("#cloud-key-input").input_value(),
                        "sk-dup-aaaa1111, sk-dup-aaaa1111, sk-other-bbbb2222",
                    )
                    # Delete row #1 -> no pageerror, only 1 duplicate removed
                    rows.nth(0).locator("button[aria-label^='移除密钥']").click()
                    self.assertEqual(tab1.locator("#cloud-key-input").input_value(), "sk-dup-aaaa1111, sk-other-bbbb2222")
                    self.assertEqual(page_errors, [])
                    # Add a key via panel add input -> no pageerror
                    tab1.locator("#cloud-key-manager-panel input[type='password']").fill("sk-good-33333333")
                    tab1.locator("#cloud-key-manager-panel button", has_text="添加").click()
                    self.assertEqual(
                        tab1.locator("#cloud-key-input").input_value(),
                        "sk-dup-aaaa1111, sk-other-bbbb2222, sk-good-33333333",
                    )
                    self.assertEqual(page_errors, [])

                    # Probe all keys via #cloud-check-all-keys-switch
                    tab1.locator("#cloud-key-input").fill("sk-bad-99999999, sk-good-22222222")
                    tab1.locator("#cloud-key-input").dispatch_event("input")
                    tab1.locator("#cloud-check-all-keys-switch").check()
                    captured_cloud_req: list[dict] = []
                    def _cap_cloud(route):
                        try:
                            captured_cloud_req.append(json.loads(route.request.post_data or "{}"))
                        except Exception:
                            pass
                        route.continue_()
                    tab1.route("**/api/setup/test-cloud", _cap_cloud)
                    try:
                        tab1.locator("#test-cloud-btn").click()
                        tab1.wait_for_function(
                            "() => (document.querySelector('#cloud-test-result')?.textContent || '').includes('共检测 2 把密钥')",
                            timeout=8000,
                        )
                    finally:
                        tab1.unroute("**/api/setup/test-cloud", _cap_cloud)
                    self.assertTrue(captured_cloud_req and captured_cloud_req[-1].get("check_all_keys") is True)
                    self.assertIn("异常", tab1.locator("#cloud-key-manager-panel .key-manager-row").nth(0).inner_text())
                    self.assertIn("正常", tab1.locator("#cloud-key-manager-panel .key-manager-row").nth(1).inner_text())
                    # Uncheck #1 before saving -> save -> close/reopen -> no lingering plaintext meta
                    tab1.locator("#cloud-key-manager-panel .key-manager-row").nth(0).locator("input[type='checkbox']").uncheck()
                    tab1.locator("#save-engine-settings-btn").click()
                    tab1.wait_for_function(
                        "() => document.querySelector('#cloud-key-input')?.value === ''",
                        timeout=5000,
                    )
                    tab1.locator("#close-settings-btn").click()
                    tab1.wait_for_function("() => !document.querySelector('#settings-dialog')?.open", timeout=5000)
                    tab1.locator("#open-engine-btn").click()
                    tab1.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)
                    tab1.locator("#cloud-key-manager-btn").click()
                    self.assertEqual(tab1.locator("#cloud-key-manager-panel .key-manager-row").count(), 0)

                    # Verify video #video-check-all-keys-switch sends check_all_keys: true
                    tab1.locator("#video-check-all-keys-switch").check()
                    captured_vid_req: list[dict] = []
                    def _cap_vid(route):
                        try:
                            captured_vid_req.append(json.loads(route.request.post_data or "{}"))
                        except Exception:
                            pass
                        route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "message": "mock ok"}))
                    tab1.route("**/api/setup/test-video", _cap_vid)
                    try:
                        tab1.locator("#test-video-btn").click()
                        tab1.wait_for_function(
                            "() => (document.querySelector('#video-test-result')?.textContent || '').includes('mock ok')",
                            timeout=5000,
                        )
                    finally:
                        tab1.unroute("**/api/setup/test-video", _cap_vid)
                    self.assertTrue(captured_vid_req and captured_vid_req[-1].get("check_all_keys") is True)

                    # --- Fix 2: Cross-tab BroadcastChannel + visibilitychange hydrate clean tab without losing updates ---
                    tab1.locator("#cloud-advanced-details > summary").click()
                    tab1.locator("#video-advanced-details > summary").click()
                    tab2.locator("#open-engine-btn").click()
                    tab2.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)
                    tab2.locator("#cloud-advanced-details > summary").click()
                    tab2.locator("#video-advanced-details > summary").click()
                    tab1.locator("#cloud-custom-headers-input").fill('{"X-Tenant":"demo-a"}')
                    tab1.locator("#video-custom-headers-input").fill('{"X-Video-Tenant":"vid-a"}')
                    tab1.locator("#save-engine-settings-btn").click()
                    tab2.wait_for_function(
                        "() => (document.querySelector('#cloud-custom-headers-input')?.value || '').includes('demo-a')",
                        timeout=8000,
                    )
                    # Saving engine settings must NOT have wiped unsaved video custom headers in tab1
                    self.assertIn("vid-a", tab1.locator("#video-custom-headers-input").input_value())
                    tab1.locator("#save-video-settings-btn").click()
                    tab2.wait_for_function(
                        "() => (document.querySelector('#video-custom-headers-input')?.value || '').includes('vid-a')",
                        timeout=8000,
                    )
                    # Direct server update (no BroadcastChannel) + visibilitychange bypassing 3s throttle deterministically
                    self.server.storage.update_settings({"cloud_custom_headers": {"X-Tenant": "demo-b"}})
                    with tab2.expect_response("**/api/settings", timeout=5000):
                        tab2.evaluate(
                            """() => {
                              const realNow = Date.now;
                              Date.now = () => realNow.call(Date) + 4000;
                              try { document.dispatchEvent(new Event('visibilitychange')); }
                              finally { Date.now = realNow; }
                            }"""
                        )
                    tab2.wait_for_function(
                        "() => (document.querySelector('#cloud-custom-headers-input')?.value || '').includes('demo-b')",
                        timeout=8000,
                    )
                    # Dirty tab2 must NOT get clobbered by cross-tab update
                    tab2.locator("#cloud-model-input").fill("unsaved-model-local")
                    self.server.storage.update_settings({"cloud_custom_headers": {"X-Tenant": "demo-c"}})
                    with tab2.expect_response("**/api/settings", timeout=5000):
                        tab2.evaluate(
                            """() => {
                              const realNow = Date.now;
                              Date.now = () => realNow.call(Date) + 8000;
                              try { document.dispatchEvent(new Event('visibilitychange')); }
                              finally { Date.now = realNow; }
                            }"""
                        )
                    tab2.evaluate("() => new Promise((r) => setTimeout(r, 50))")
                    self.assertEqual(tab2.locator("#cloud-model-input").input_value(), "unsaved-model-local")

                    # --- Fix 4: Video paste import (no stale model/key/dialect, keeps exact_url & /video/generations) ---
                    tab1.locator("#toggle-video-import-btn").click()
                    tab1.locator("#video-import-textarea").fill("https://api.minimaxi.com/v1")
                    tab1.locator("#apply-video-import-btn").click()
                    tab1.wait_for_function(
                        "() => document.querySelector('#video-provider-select')?.value === 'minimax_video'",
                        timeout=5000,
                    )
                    self.assertTrue(tab1.locator("#video-custom-model-input").is_hidden())
                    self.assertNotIn("wan2.6-i2v-flash", tab1.locator("#video-custom-model-input").input_value())
                    self.assertTrue(tab1.locator("#clear-video-key-btn").is_hidden())
                    self.assertIn("切换平台", tab1.locator("#video-key-input").get_attribute("placeholder") or "")

                    # Switch to openai_video + kling_video, then import /video/generations relay
                    tab1.locator("#video-provider-select").select_option("openai_video")
                    tab1.locator("#video-dialect-select").select_option("kling_video")
                    tab1.locator("#toggle-video-import-btn").click()
                    tab1.locator("#video-import-textarea").fill("https://relay.example.com/v1/video/generations")
                    tab1.locator("#apply-video-import-btn").click()
                    tab1.wait_for_function(
                        "() => document.querySelector('#video-dialect-select')?.value === 'newapi_video'",
                        timeout=5000,
                    )
                    tab1.wait_for_function(
                        "() => (document.querySelector('#video-endpoint-preview')?.textContent || '').includes('/video/generations')",
                        timeout=5000,
                    )
                    self.assertNotIn("image2video", tab1.locator("#video-endpoint-preview").inner_text())

                    # Trailing '#' keeps exact_url checked even if parse-import strips '#'
                    tab1.locator("#toggle-video-import-btn").click()
                    tab1.locator("#video-import-textarea").fill("https://dashscope.aliyuncs.com/api/v1#")
                    tab1.locator("#apply-video-import-btn").click()
                    tab1.wait_for_function(
                        "() => document.querySelector('#video-exact-url-switch')?.checked === true",
                        timeout=5000,
                    )

                    # --- Fix 5: Pending video recovery retry starts polling bare 202 job object ---
                    recovery_polls: list[str] = []
                    tab1.route(
                        "**/api/video/recovery-jobs",
                        lambda r: r.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps(
                                {
                                    "jobs": [
                                        {
                                            "jobId": "rec_live_002",
                                            "label": "恢复测试视频",
                                            "model": "wan2.6-i2v-flash",
                                            "provider": "dashscope_wan",
                                            "resolution": "720p",
                                            "submittedAt": 1700000000,
                                        }
                                    ]
                                }
                            ),
                        ),
                    )
                    tab1.route(
                        "**/api/video/recovery-jobs/rec_live_002/retry",
                        lambda r: r.fulfill(
                            status=202,
                            content_type="application/json",
                            body=json.dumps(
                                {
                                    "id": "rec_live_002",
                                    "sessionId": "s_rainy",
                                    "runId": "r_1",
                                    "status": "running",
                                    "label": "恢复测试视频",
                                }
                            ),
                        ),
                    )
                    def _poll_rec(route):
                        recovery_polls.append(route.request.url)
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"id": "rec_live_002", "status": "running"}),
                        )
                    tab1.route("**/api/jobs/rec_live_002", _poll_rec)
                    try:
                        tab1.locator("#open-recovery-jobs-btn").click()
                        with tab1.expect_response("**/api/jobs/rec_live_002", timeout=5000):
                            tab1.locator("#recovery-jobs-list button", has_text="重试恢复").click()
                        self.assertTrue(any("rec_live_002" in u for u in recovery_polls), f"Expected poll for rec_live_002, got {recovery_polls}")
                    finally:
                        tab1.unroute("**/api/jobs/rec_live_002", _poll_rec)
                    tab1.route(
                        "**/api/jobs/rec_live_002",
                        lambda r: r.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"id": "rec_live_002", "status": "cancelled"}),
                        ),
                    )

                    # --- Fix 6: Escape with open popover='auto' inside #settings-dialog does NOT close settings ---
                    tab1.evaluate("() => document.querySelector('#channel-popover')?.showPopover()")
                    self.assertTrue(tab1.evaluate("() => document.querySelector('#channel-popover')?.matches(':popover-open')"))
                    tab1.keyboard.press("Escape")
                    tab1.wait_for_timeout(150)
                    self.assertFalse(tab1.evaluate("() => document.querySelector('#channel-popover')?.matches(':popover-open')"))
                    self.assertTrue(tab1.evaluate("() => document.querySelector('#settings-dialog')?.open"))
                    def _accept_once(d: object) -> None:
                        d.accept()  # type: ignore[attr-defined]
                    tab1.on("dialog", _accept_once)
                    try:
                        tab1.keyboard.press("Escape")
                        tab1.wait_for_function("() => !document.querySelector('#settings-dialog')?.open", timeout=5000)
                    finally:
                        tab1.remove_listener("dialog", _accept_once)

                    # --- Fix 8: isSettingsDirty("video") detects non-default model even when serverSettings.video_model is empty ---
                    def _blank_video_model(route):
                        resp = route.fetch()
                        data = resp.json()
                        data["video_model"] = ""
                        route.fulfill(response=resp, body=json.dumps(data))

                    def _blank_video_model_boot(route):
                        resp = route.fetch()
                        data = resp.json()
                        if isinstance(data.get("settings"), dict):
                            data["settings"]["video_model"] = ""
                        route.fulfill(response=resp, body=json.dumps(data))

                    tab1.route("**/api/settings", _blank_video_model)
                    tab1.route("**/api/bootstrap", _blank_video_model_boot)
                    try:
                        tab1.reload(wait_until="networkidle")
                    finally:
                        tab1.unroute("**/api/settings", _blank_video_model)
                        tab1.unroute("**/api/bootstrap", _blank_video_model_boot)
                    tab1.locator("#open-engine-btn").click()
                    tab1.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)
                    tab1.locator("#video-model-select").select_option("__custom__")
                    tab1.locator("#video-custom-model-input").fill("custom-non-default-model")
                    tab1.locator("#video-custom-model-input").dispatch_event("input")
                    # Close button should trigger unsaved confirm dialog because video model changed while serverSettings.video_model was ""
                    confirm_msgs: list[str] = []
                    def _record_dismiss(d: object) -> None:
                        confirm_msgs.append(getattr(d, "message", ""))
                        d.accept()  # type: ignore[attr-defined]
                    tab1.on("dialog", _record_dismiss)
                    try:
                        tab1.locator("#close-settings-btn").click()
                        tab1.wait_for_function("() => !document.querySelector('#settings-dialog')?.open", timeout=5000)
                    finally:
                        tab1.remove_listener("dialog", _record_dismiss)
                    self.assertTrue(any("尚未保存" in m for m in confirm_msgs), f"Expected unsaved confirm when video_model was empty, got {confirm_msgs}")

                    # --- Fix 7: Toast position at 1440x900 & 860x720 has ZERO overlap with #update-banner, submit button, or #studio-error-card ---
                    def _rects_overlap(a: dict, b: dict) -> bool:
                        return not (a["right"] <= b["left"] or a["left"] >= b["right"] or a["bottom"] <= b["top"] or a["top"] >= b["bottom"])

                    for w, h in ((1440, 900), (860, 720)):
                        tab1.set_viewport_size({"width": w, "height": h})
                        tab1.wait_for_timeout(150)
                        rects = tab1.evaluate(
                            """() => {
                              const ub = document.querySelector('#update-banner');
                              if (ub) ub.hidden = false;
                              const ec = document.querySelector('#studio-error-card');
                              const em = document.querySelector('#studio-error-msg');
                              if (ec) ec.hidden = false;
                              if (em) em.textContent = '模拟错误卡片用于检查不遮挡';
                              const t = document.querySelector('#app-toast');
                              const tm = document.querySelector('#toast-message');
                              if (tm) tm.textContent = '右上角提示消息检查';
                              if (t && !t.matches(':popover-open')) t.showPopover();
                              return true;
                            }"""
                        )
                        tab1.wait_for_timeout(280)
                        rects = tab1.evaluate(
                            """() => {
                              const grab = (sel) => {
                                const el = document.querySelector(sel);
                                if (!el) return null;
                                const r = el.getBoundingClientRect();
                                return { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height };
                              };
                              return {
                                toast: grab('#app-toast'),
                                banner: grab('#update-banner'),
                                submit: grab('#composer-form button[type="submit"]'),
                                errCard: grab('#studio-error-card'),
                              };
                            }"""
                        )
                        self.assertIsNotNone(rects["toast"])
                        self.assertGreater(rects["toast"]["height"], 0)
                        self.assertFalse(_rects_overlap(rects["toast"], rects["banner"]), f"{w}x{h} toast overlaps update-banner: {rects}")
                        self.assertFalse(_rects_overlap(rects["toast"], rects["submit"]), f"{w}x{h} toast overlaps submit button: {rects}")
                        self.assertFalse(_rects_overlap(rects["toast"], rects["errCard"]), f"{w}x{h} toast overlaps studio-error-card: {rects}")
                finally:
                    if ctx is not None:
                        ctx.close()
                    browser.close()
        finally:
            kmock.shutdown()
            kmock.server_close()
            kthread.join(timeout=2.0)

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")

    def test_video_overlay_immediate_cross_session_xss_and_sync_regressions(self) -> None:
        """Cover cross-session video overlay recovery under stale /api/sessions, XSS/URL guards, ctrl-enter cross-tab sync, and caption click no-refetch."""
        import urllib.parse
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _RunningVideoMockHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _send_json(self, code: int, obj: dict) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path.startswith("/api/v1/tasks/"):
                    self._send_json(200, {"output": {"task_status": "RUNNING"}})
                    return
                self._send_json(404, {"message": "not found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                if length > 0:
                    self.rfile.read(length)
                self._send_json(200, {"output": {"task_id": "ds-cross-1", "task_status": "PENDING"}})

        vmock = ThreadingHTTPServer(("127.0.0.1", 0), _RunningVideoMockHandler)
        vbase = f"http://127.0.0.1:{vmock.server_address[1]}/api/v1"
        vthread = threading.Thread(target=vmock.serve_forever, daemon=True)
        vthread.start()

        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []
        try:
            self.server.storage.update_settings(
                {
                    "video_provider": "dashscope_wan",
                    "video_api_base": vbase,
                    "video_model": "wan2.6-i2v-flash",
                    "video_api_key": "sk-e2e-cross-123456",
                }
            )
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                ctx = None
                try:
                    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
                    tab1 = ctx.new_page()
                    tab2 = ctx.new_page()
                    for pg in (tab1, tab2):
                        pg.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                        pg.on("pageerror", lambda e: page_errors.append(str(e)))
                        pg.on("response", lambda r: failed_reqs.append(f"{r.status} {r.url}") if r.status >= 400 else None)

                    tab1.goto(self.url, wait_until="networkidle")
                    tab2.goto(self.url, wait_until="networkidle")

                    # 1. Cross-session video submission (from Works view while active session is blank creation)
                    #    AND stale /api/sessions snapshot missing the new run: overlay MUST still show immediately & survive stale merge!
                    stale_sessions_snapshot = tab1.evaluate("() => fetch('/api/sessions').then(r => r.json())")
                    stale_served = {"count": 0}

                    def _serve_stale_sessions(route):
                        stale_served["count"] += 1
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps(stale_sessions_snapshot),
                        )

                    tab1.locator(".sidebar-nav [data-view='works']").click()
                    tab1.wait_for_function(
                        "() => document.querySelectorAll('#works-grid [data-work-video]').length > 0",
                        timeout=5000,
                    )
                    # Pick a work belonging to s_rainy while activeSessionId is the blank creation session
                    rainy_work_id = tab1.evaluate(
                        """() => fetch('/api/sessions').then(r => r.json()).then(d => {
                          const s = (d.sessions || []).find(x => x.id === 's_rainy');
                          return s?.runs?.[0]?.items?.[0]?.id || '';
                        })"""
                    )
                    self.assertTrue(rainy_work_id)
                    tab1.locator(f"#works-grid [data-work-video='{rainy_work_id}']").click()
                    tab1.wait_for_function("() => document.querySelector('#video-gen-dialog')?.open === true", timeout=5000)

                    tab1.route("**/api/sessions", _serve_stale_sessions)
                    try:
                        tab1.locator("#vgen-submit-btn").click()
                        tab1.wait_for_function(
                            """() => {
                              const ov = document.querySelector('#gen-progress-overlay');
                              const btn = document.querySelector('#single-cancel-gen-btn');
                              return Boolean(ov && !ov.hidden && btn && !btn.hidden);
                            }""",
                            timeout=10000,
                        )
                        # Wait briefly for the stale /api/sessions response to arrive and verify overlay stays visible
                        tab1.wait_for_function(
                            "() => fetch('/api/bootstrap').then(r => r.json()).then(b => (b.activeVideoJobs || []).length >= 1)",
                            timeout=5000,
                        )
                        tab1.wait_for_timeout(350)
                        self.assertGreaterEqual(stale_served["count"], 1)
                        self.assertTrue(
                            tab1.evaluate("() => { const ov = document.querySelector('#gen-progress-overlay'); return Boolean(ov && !ov.hidden); }"),
                            "Stale /api/sessions response wiped out the optimistic video progress overlay",
                        )
                    finally:
                        tab1.unroute("**/api/sessions", _serve_stale_sessions)

                    # Cancel video task cleanly
                    tab1.locator("#single-cancel-gen-btn").click()
                    tab1.wait_for_function(
                        "() => fetch('/api/bootstrap').then(r => r.json()).then(b => (b.activeVideoJobs || []).length === 0)",
                        timeout=10000,
                    )
                    tab1.wait_for_function(
                        "() => { const ov = document.querySelector('#gen-progress-overlay'); return Boolean(ov && ov.hidden); }",
                        timeout=10000,
                    )

                    # 2. XSS & unsafe URL scheme protections
                    url_checks = tab1.evaluate(
                        """() => ({
                          jsAsset: safeAssetUrl('javascript:alert(1)', 'fallback.png'),
                          protoRelAsset: safeAssetUrl('//evil.example/x.png', 'fallback.png'),
                          travAsset: safeAssetUrl('assets/../secret.png', 'fallback.png'),
                          okAsset: safeAssetUrl('data/outputs/ok_1.png', 'fallback.png'),
                          jsHttp: safeHttpUrl('javascript:alert(1)'),
                          dataHttp: safeHttpUrl('data:text/html,<script>alert(1)</script>'),
                          okHttps: safeHttpUrl('https://github.com/Fu-Jumping/naiwa-studio/releases'),
                          badIcon: safeIconClass('ph-x" onclick="alert(1)', 'ph-sparkle'),
                          okIcon: safeIconClass('ph-film-strip', 'ph-sparkle'),
                          badPreview: safePreviewImageUrl('javascript:alert(1)', ''),
                          badSvgPreview: safePreviewImageUrl('data:text/html;base64,PHNjcmlwdD4=', ''),
                          okPngPreview: safePreviewImageUrl('data:image/png;base64,iVBORw0KGgo=', ''),
                        })"""
                    )
                    self.assertEqual(url_checks["jsAsset"], "fallback.png")
                    self.assertEqual(url_checks["protoRelAsset"], "fallback.png")
                    self.assertEqual(url_checks["travAsset"], "fallback.png")
                    self.assertEqual(url_checks["okAsset"], "data/outputs/ok_1.png")
                    self.assertEqual(url_checks["jsHttp"], "")
                    self.assertEqual(url_checks["dataHttp"], "")
                    self.assertTrue(url_checks["okHttps"].startswith("https://github.com/"))
                    self.assertEqual(url_checks["badIcon"], "ph-sparkle")
                    self.assertEqual(url_checks["okIcon"], "ph-film-strip")
                    self.assertEqual(url_checks["badPreview"], "")
                    self.assertEqual(url_checks["badSvgPreview"], "")
                    self.assertTrue(url_checks["okPngPreview"].startswith("data:image/png;base64,"))

                    # Update banner must ignore javascript: URLs from /api/update-check
                    tab1.route(
                        "**/api/update-check",
                        lambda r: r.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "enabled": True,
                                "hasUpdate": True,
                                "latest": "9.9.9",
                                "url": "javascript:alert(1)",
                            }),
                        ),
                    )
                    try:
                        tab1.evaluate("() => checkForUpdates()")
                        tab1.wait_for_timeout(200)
                        self.assertTrue(tab1.locator("#update-banner").is_hidden())
                    finally:
                        tab1.unroute("**/api/update-check")

                    # Malicious HTML payload in session title must render as escaped text with zero script execution
                    xss_title = '<img src=x onerror=window.__xss=1>'
                    xss_ok = tab1.evaluate(
                        """async (title) => {
                          window.__xss = 0;
                          const created = await apiJson('/api/sessions', {
                            method: 'POST',
                            body: JSON.stringify({ title, charIds: ['naiwa'] }),
                          });
                          sessions.unshift(created);
                          renderHistory();
                          const el = document.querySelector(`#history-list [data-session-id="${created.id}"] .history-title`);
                          return {
                            triggered: window.__xss,
                            hasImg: Boolean(el?.querySelector('img')),
                            text: el?.textContent || '',
                          };
                        }""",
                        xss_title,
                    )
                    self.assertEqual(xss_ok["triggered"], 0)
                    self.assertFalse(xss_ok["hasImg"])
                    self.assertEqual(xss_ok["text"], xss_title)

                    # 3. Cross-tab submit_key="ctrl-enter" synchronization (previously broken by ctrl_enter typo)
                    tab1.locator("#open-settings-btn").click()
                    tab1.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)
                    tab1.locator("#setting-submit-key-seg [data-submit-key='ctrl-enter']").click()
                    tab2.wait_for_function(
                        "() => document.querySelector('#setting-submit-key-seg [data-submit-key=\"ctrl-enter\"]')?.classList.contains('active') === true",
                        timeout=8000,
                    )
                    tab1.locator("#close-settings-btn").click()
                    tab1.wait_for_function("() => !document.querySelector('#settings-dialog')?.open", timeout=5000)

                    # 4. Caption Workshop: stationary click on drag box after preview completes must NOT fire redundant preview
                    tab1.locator("#history-list [data-session-id='s_rainy']").click()
                    tab1.locator("#version-strip .ver-thumb-btn").first.click()
                    tab1.locator("#open-post-caption-btn").click()
                    tab1.wait_for_function("() => document.querySelector('#post-caption-dialog')?.open === true", timeout=5000)
                    tab1.locator("[data-post-cap='topstroke']").click()
                    tab1.wait_for_function(
                        "() => document.querySelectorAll('#post-caption-hitboxes .caption-drag-box').length >= 1 && document.querySelector('#post-caption-loading')?.hidden === true",
                        timeout=8000,
                    )
                    preview_hits = {"n": 0}

                    def _count_preview(route):
                        preview_hits["n"] += 1
                        route.continue_()

                    tab1.route("**/caption-preview", _count_preview)
                    try:
                        tab1.locator("#post-caption-hitboxes .caption-drag-box").first.click()
                        tab1.wait_for_timeout(350)
                    finally:
                        tab1.unroute("**/caption-preview", _count_preview)
                    self.assertEqual(preview_hits["n"], 0, f"Expected 0 redundant caption-preview requests on stationary click, got {preview_hits['n']}")
                    tab1.keyboard.press("Escape")
                finally:
                    if ctx is not None:
                        ctx.close()
                    browser.close()
        finally:
            vmock.shutdown()
            vmock.server_close()
            vthread.join(timeout=2.0)

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")

    def test_wave2_css_tokens_safe_url_optimistic_cleanup_and_preview_cancel(self) -> None:
        """Cover Wave-2 fixes: CSS light-dark shadow tokens, undefined CSS vars, light-mode update banner, safeAssetUrl query/Chinese encoding, optimistic run cleanup/prune race, endpoint preview cancel on clear, and a11y labels."""
        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for vp, scheme in [
                    ({"width": 1440, "height": 900}, "light"),
                    ({"width": 960, "height": 720}, "dark"),
                ]:
                    ctx = browser.new_context(viewport=vp, color_scheme=scheme)
                    try:
                        page = ctx.new_page()
                        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                        page.on("pageerror", lambda e: page_errors.append(str(e)))
                        page.on("response", lambda r: failed_reqs.append(f"{r.status} {r.url}") if r.status >= 400 else None)

                        page.goto(self.url, wait_until="networkidle")
                        page.wait_for_function("() => document.querySelector('#history-list .history-item') !== null", timeout=8000)

                        # 1. CSS computed checks: valid light-dark shadows, no transparent undefined var(--bg), theme-aware #update-banner, disabled .icon-btn, 0 [hidden] leaks, 0 overflow, a11y labels
                        css_check = page.evaluate(
                            """() => {
                              const ub = document.querySelector('#update-banner');
                              const wasHidden = ub.hidden;
                              ub.hidden = false;
                              const ubCs = getComputedStyle(ub);
                              const ubBg = ubCs.backgroundColor;
                              const ubColor = ubCs.color;
                              ub.hidden = wasHidden;

                              const mainCanvas = document.querySelector('.main-canvas');
                              const segActive = document.querySelector('#titlebar-layout-switch .mini-seg-btn.active');
                              const vgenImg = document.querySelector('.vgen-frame-card img');
                              const clipInput = document.querySelector('.clip-num-input');

                              const probeIcon = document.createElement('a');
                              probeIcon.className = 'icon-btn icon-btn-sm disabled';
                              probeIcon.setAttribute('aria-disabled', 'true');
                              document.body.appendChild(probeIcon);
                              const iconCs = getComputedStyle(probeIcon);
                              const iconDisabled = { pe: iconCs.pointerEvents, op: parseFloat(iconCs.opacity) };
                              probeIcon.remove();

                              const hiddenLeaks = [];
                              document.querySelectorAll('[hidden]').forEach((el) => {
                                if (getComputedStyle(el).display !== 'none') hiddenLeaks.push(el.id || el.tagName);
                              });

                              const labels = ['wb-custom-style-input', 'video-custom-model-input', 'vgen-custom-motion']
                                .map((id) => (document.getElementById(id)?.getAttribute('aria-label') || '').trim());

                              return {
                                mainShadow: mainCanvas ? getComputedStyle(mainCanvas).boxShadow : 'none',
                                segShadow: segActive ? getComputedStyle(segActive).boxShadow : 'none',
                                vgenImgBg: vgenImg ? getComputedStyle(vgenImg).backgroundColor : 'rgba(0, 0, 0, 0)',
                                clipInputBg: clipInput ? getComputedStyle(clipInput).backgroundColor : 'rgba(0, 0, 0, 0)',
                                ubBg,
                                ubColor,
                                iconDisabled,
                                hiddenLeaks,
                                overflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                                labels,
                              };
                            }"""
                        )
                        self.assertNotEqual(css_check["mainShadow"], "none", f"main-canvas shadow invalid in {scheme}")
                        self.assertNotEqual(css_check["segShadow"], "none", f"seg active shadow invalid in {scheme}")
                        self.assertNotEqual(css_check["vgenImgBg"], "rgba(0, 0, 0, 0)")
                        self.assertNotEqual(css_check["clipInputBg"], "rgba(0, 0, 0, 0)")
                        if scheme == "light":
                            self.assertEqual(css_check["ubBg"], "rgb(255, 255, 255)")
                        else:
                            self.assertEqual(css_check["ubBg"], "rgb(22, 26, 31)")
                        self.assertEqual(css_check["iconDisabled"]["pe"], "none")
                        self.assertLess(css_check["iconDisabled"]["op"], 0.6)
                        self.assertEqual(css_check["hiddenLeaks"], [])
                        self.assertLessEqual(css_check["overflowX"], 0)
                        self.assertTrue(all(css_check["labels"]), f"Missing aria-labels: {css_check['labels']}")

                        if scheme == "light":
                            # 2. safeAssetUrl: allow ?v= query strings & URL-encoded Chinese filenames while blocking encoded traversal/XSS
                            url_res = page.evaluate(
                                """() => ({
                                  withQuery: safeAssetUrl('data/outputs/ok_1.png?v=123', 'fb.png'),
                                  zhEncoded: safeAssetUrl('data/uploads/%E5%A5%B6%E8%9B%99.png', 'fb.png'),
                                  zhQuery: safeAssetUrl('data/uploads/%E5%A5%B6%E8%9B%99.png?v=2&t=9', 'fb.png'),
                                  encTrav: safeAssetUrl('assets/%2e%2e/secret.png', 'fb.png'),
                                  encSlash: safeAssetUrl('assets/a%2fb.png', 'fb.png'),
                                  encBackslash: safeAssetUrl('data/uploads/a%5cb.png', 'fb.png'),
                                  encNull: safeAssetUrl('data/uploads/a%00.png', 'fb.png'),
                                  badQuery: safeAssetUrl('assets/a.png?v=1" onclick="alert(1)', 'fb.png'),
                                  badPct: safeAssetUrl('data/uploads/%GG.png', 'fb.png'),
                                  emptyQuery: safeAssetUrl('data/outputs/a.png?', 'fb.png'),
                                })"""
                            )
                            self.assertEqual(url_res["withQuery"], "data/outputs/ok_1.png?v=123")
                            self.assertEqual(url_res["zhEncoded"], "data/uploads/%E5%A5%B6%E8%9B%99.png")
                            self.assertEqual(url_res["zhQuery"], "data/uploads/%E5%A5%B6%E8%9B%99.png?v=2&t=9")
                            self.assertEqual(url_res["encTrav"], "fb.png")
                            self.assertEqual(url_res["encSlash"], "fb.png")
                            self.assertEqual(url_res["encBackslash"], "fb.png")
                            self.assertEqual(url_res["encNull"], "fb.png")
                            self.assertEqual(url_res["badQuery"], "fb.png")
                            self.assertEqual(url_res["badPct"], "fb.png")
                            self.assertEqual(url_res["emptyQuery"], "fb.png")

                            # 3. Optimistic run guards: ignore terminal job, preserve fresh running job during stale cross-tab prune, clean up empty optimistic run on poll drop
                            opt_res = page.evaluate(
                                """() => {
                                  const s = sessions.find((x) => x.id === 's_rainy');
                                  const initLen = s.runs.length;
                                  const initIdx = Number.isInteger(s.activeRunIndex) ? s.activeRunIndex : 0;

                                  const ignored = ensureOptimisticRunInSession(
                                    { id: 'j_done', sessionId: 's_rainy', runId: 'r_done', status: 'completed', jobType: 'video' },
                                    { kind: 'video', focus: true }
                                  );
                                  const lenAfterCompleted = s.runs.length;

                                  const freshJob = {
                                    id: 'j_vid_fresh',
                                    sessionId: 's_rainy',
                                    runId: 'r_vid_fresh',
                                    status: 'running',
                                    jobType: 'video',
                                    createdAt: Date.now() / 1000,
                                  };
                                  trackVideoJob(freshJob, Date.now());
                                  ensureOptimisticRunInSession(freshJob, { kind: 'video', focus: true });
                                  const lenAfterAdd = s.runs.length;

                                  // Stale snapshot (lacking r_vid_fresh) during cross-tab works_deleted must NOT kill fresh running job
                                  const staleSnap = JSON.parse(JSON.stringify(sessions.map((x) => ({
                                    ...x,
                                    runs: (x.runs || []).filter((r) => r.id !== 'r_vid_fresh'),
                                  }))));
                                  pruneDeletedRunAndWorkState(['w_unrelated'], staleSnap);
                                  const survivedStalePrune = state.activeVideoJobs.has('j_vid_fresh');

                                  // Deleting the whole session MUST still prune the job
                                  const withoutSess = staleSnap.filter((x) => x.id !== 's_rainy');
                                  pruneDeletedRunAndWorkState([], withoutSess);
                                  const prunedWhenSessGone = !state.activeVideoJobs.has('j_vid_fresh');

                                  // Cleanup removes empty optimistic run and restores activeRunIndex
                                  const cleaned = cleanupOptimisticRunInSession('s_rainy', 'r_vid_fresh');
                                  const lenAfterCleanup = s.runs.length;
                                  const idxAfterCleanup = s.activeRunIndex;

                                  return {
                                    ignored: ignored === null,
                                    lenAfterCompleted: lenAfterCompleted === initLen,
                                    lenAfterAdd: lenAfterAdd === initLen + 1,
                                    survivedStalePrune,
                                    prunedWhenSessGone,
                                    cleaned,
                                    lenAfterCleanup: lenAfterCleanup === initLen,
                                    idxRestored: idxAfterCleanup === initIdx,
                                  };
                                }"""
                            )
                            for k, v in opt_res.items():
                                self.assertTrue(v, f"Optimistic run assertion failed: {k} -> {opt_res}")

                            # 4. Settings endpoint preview: clearing URL immediately cancels pending preview timer (0 stale image requests & stays hidden)
                            page.locator("#open-engine-btn").click()
                            page.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)
                            page.wait_for_timeout(260)
                            preview_calls = {"n": 0}

                            def _track_preview(route):
                                try:
                                    body = route.request.post_data_json or {}
                                except Exception:
                                    body = {}
                                if body.get("mode") == "image":
                                    preview_calls["n"] += 1
                                route.continue_()

                            page.route("**/api/setup/preview-endpoint", _track_preview)
                            try:
                                page.evaluate(
                                    """() => {
                                      const inp = document.querySelector('#cloud-url-input');
                                      inp.value = 'https://api.example.com/v1';
                                      inp.dispatchEvent(new Event('input', { bubbles: true }));
                                      inp.value = '';
                                      inp.dispatchEvent(new Event('input', { bubbles: true }));
                                    }"""
                                )
                                page.wait_for_timeout(350)
                            finally:
                                page.unroute("**/api/setup/preview-endpoint", _track_preview)
                            self.assertEqual(preview_calls["n"], 0, "Clearing URL failed to cancel pending image endpoint preview request")
                            self.assertTrue(page.locator("#cloud-endpoint-preview").is_hidden())
                            page.once("dialog", lambda d: d.accept())
                            page.locator("#close-settings-btn").click()
                            page.wait_for_function("() => !document.querySelector('#settings-dialog')?.open", timeout=5000)
                    finally:
                        ctx.close()
            finally:
                browser.close()

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")

    def test_wave3_redteam_safe_url_optimistic_ime_caption_and_upload_regressions(self) -> None:
        """Cover Wave-3 red-team & deep-edge fixes: safeAssetUrl multi-encoding/dot/colon, concurrent optimistic run restoration & clamping, cross-tab sync seq/scheme, IME Escape/Enter guards, caption workshop drag/defaults/preview-error recovery, and dropzone upload."""
        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []
        expect_mock_preview_err = {"active": False}

        def _on_console(m) -> None:
            if m.type == "error":
                if expect_mock_preview_err["active"] and ("status of 500" in m.text or "Failed to load resource" in m.text):
                    return
                console_errors.append(m.text)

        def _on_response(r) -> None:
            if r.status >= 400:
                if expect_mock_preview_err["active"] and "/caption-preview" in r.url and r.status == 500:
                    return
                failed_reqs.append(f"{r.status} {r.url}")

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for vp, scheme in [
                    ({"width": 1440, "height": 900}, "light"),
                    ({"width": 960, "height": 720}, "dark"),
                ]:
                    ctx = browser.new_context(viewport=vp, color_scheme=scheme)
                    try:
                        page = ctx.new_page()
                        page.on("console", _on_console)
                        page.on("pageerror", lambda e: page_errors.append(str(e)))
                        page.on("response", _on_response)

                        page.goto(self.url, wait_until="networkidle")
                        page.wait_for_function("() => document.querySelector('#history-list .history-item') !== null", timeout=8000)

                        # 1. Color-scheme consistency in both OS light and OS dark, including manual override flip
                        opposite = "dark" if scheme == "light" else "light"
                        theme_res = page.evaluate(
                            """(opp) => {
                              const readTheme = () => ({
                                meta: document.querySelector('meta[name="color-scheme"]')?.content || '',
                                cs: getComputedStyle(document.documentElement).colorScheme,
                                bodyBg: getComputedStyle(document.body).backgroundColor,
                                canvasBg: getComputedStyle(document.querySelector('.main-canvas')).backgroundColor,
                                canvasShadow: getComputedStyle(document.querySelector('.main-canvas')).boxShadow,
                              });
                              const init = readTheme();
                              applyScheme(opp, false, { broadcast: false });
                              const flipped = readTheme();
                              applyScheme('light dark', false, { broadcast: false });
                              const restored = readTheme();
                              return { init, flipped, restored };
                            }""",
                            opposite,
                        )
                        self.assertNotEqual(theme_res["init"]["bodyBg"], theme_res["flipped"]["bodyBg"])
                        self.assertNotEqual(theme_res["init"]["canvasBg"], theme_res["flipped"]["canvasBg"])
                        self.assertNotEqual(theme_res["flipped"]["canvasShadow"], "none")
                        self.assertEqual(theme_res["restored"]["meta"], "light dark")

                        # Modal & view smoke in both desktop/light and compact/dark: settings, video-gen, assets + custom-char IME guard, caption workshop
                        page.locator("#open-settings-btn").click()
                        page.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)
                        page.locator("#close-settings-btn").click()
                        page.wait_for_function("() => !document.querySelector('#settings-dialog')?.open", timeout=5000)

                        if vp["width"] > 960:
                            page.locator('#history-list .history-item[data-session-id="s_rainy"]').click()
                            page.wait_for_function("() => !document.querySelector('#open-video-gen-stage-btn')?.hidden", timeout=5000)
                            page.locator("#open-video-gen-stage-btn").click()
                        else:
                            page.locator("#blank-t2v-btn").click()
                        page.wait_for_function("() => document.querySelector('#video-gen-dialog')?.open === true", timeout=5000)
                        page.locator('#video-gen-dialog [data-close-dialog="video-gen-dialog"]').first.click()
                        page.wait_for_function("() => !document.querySelector('#video-gen-dialog')?.open", timeout=5000)

                        page.locator('.sidebar-nav [data-view="assets"]').click()
                        page.wait_for_function("() => !document.querySelector('#view-assets')?.hidden", timeout=5000)
                        page.locator("#open-custom-char-btn").click()
                        page.wait_for_function("() => document.querySelector('#custom-char-dialog')?.open === true", timeout=5000)
                        cc_ime_ok = page.evaluate(
                            """() => {
                              const inp = document.querySelector('#new-char-name');
                              const trait = document.querySelector('#new-char-trait');
                              inp.value = '企鹅';
                              trait.value = '小翅膀';
                              inp.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
                              document.querySelector('#custom-char-step1').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
                              const stayedStep1 = !document.querySelector('#custom-char-step1').hidden;
                              inp.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }));
                              return stayedStep1;
                            }"""
                        )
                        self.assertTrue(cc_ime_ok, "IME composition submit accidentally advanced custom-char modal")
                        page.locator('#custom-char-dialog [data-close-dialog="custom-char-dialog"]').first.click()
                        page.wait_for_function("() => !document.querySelector('#custom-char-dialog')?.open", timeout=5000)

                        if vp["width"] <= 960:
                            page.locator('.sidebar-nav [data-view="works"]').click()
                            page.wait_for_function("() => document.querySelectorAll('#works-grid [data-work-caption]').length > 0", timeout=5000)
                            page.locator('#works-grid [data-work-caption]').first.click()
                            page.wait_for_function("() => document.querySelector('#post-caption-dialog')?.open === true", timeout=5000)
                            page.locator('#post-caption-dialog [data-close-dialog="post-caption-dialog"]').first.click()
                            page.wait_for_function("() => !document.querySelector('#post-caption-dialog')?.open", timeout=5000)

                        page.locator('.sidebar-nav [data-view="studio"]').click()
                        page.wait_for_function("() => !document.querySelector('#view-studio')?.hidden", timeout=5000)
                        self.assertLessEqual(
                            page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth"),
                            0,
                            f"Horizontal overflow in {vp} {scheme}",
                        )

                        if scheme == "light":
                            # 2. safeAssetUrl red-team: double/triple-encoded traversal, colon, dot segment, query fragment, invalid UTF-8, uppercase escapes
                            url_res = page.evaluate(
                                """() => ({
                                  dblDot: safeAssetUrl('data/uploads/%252e%252e/secret.png', 'FB'),
                                  dblSlash: safeAssetUrl('data/uploads/%252fsecret.png', 'FB'),
                                  dblBackslash: safeAssetUrl('data/uploads/%255csecret.png', 'FB'),
                                  dblNull: safeAssetUrl('data/uploads/%2500.png', 'FB'),
                                  triDot: safeAssetUrl('data/uploads/%25252e%25252e/x.png', 'FB'),
                                  colonEnc: safeAssetUrl('data/uploads/C%3A/a.png', 'FB'),
                                  dotSeg: safeAssetUrl('data/./a.png', 'FB'),
                                  queryFrag: safeAssetUrl('data/a?v=1#frag', 'FB'),
                                  invalidUtf8: safeAssetUrl('data/a/%FF.png', 'FB'),
                                  upperDot: safeAssetUrl('assets/%2E%2E/a.png', 'FB'),
                                  upperSlash: safeAssetUrl('assets/a%2Fb.png', 'FB'),
                                  backslashEnc: safeAssetUrl('data/a%5cb.png', 'FB'),
                                  spaceEnc: safeAssetUrl('data/uploads/my%20file.png', 'FB'),
                                  pctLiteral: safeAssetUrl('data/uploads/100%25%E5%A5%B6.png', 'FB'),
                                })"""
                            )
                            for bad_k in (
                                "dblDot",
                                "dblSlash",
                                "dblBackslash",
                                "dblNull",
                                "triDot",
                                "colonEnc",
                                "dotSeg",
                                "queryFrag",
                                "invalidUtf8",
                                "upperDot",
                                "upperSlash",
                                "backslashEnc",
                            ):
                                self.assertEqual(url_res[bad_k], "FB", f"safeAssetUrl failed to block {bad_k}: {url_res[bad_k]}")
                            self.assertEqual(url_res["spaceEnc"], "data/uploads/my%20file.png")
                            self.assertEqual(url_res["pctLiteral"], "data/uploads/100%25%E5%A5%B6.png")

                            # 3. Concurrent optimistic runs + mergeSessionsFromServer + negative index clamp + session switch during drop
                            opt_res = page.evaluate(
                                """() => {
                                  const s = sessions.find((x) => x.id === 's_rainy');
                                  const origRuns = JSON.parse(JSON.stringify(s.runs));
                                  const origActiveSid = state.activeSessionId;
                                  if (s.runs.length < 2) {
                                    s.runs.push({ id: 'r_real_2', kind: 'single', items: [{ id: 'w_r2', image: 'assets/showcase/rainy_store_naiwa.png' }], createdAt: 1 });
                                  }
                                  s.activeRunIndex = 0;
                                  const j1 = { id: 'j_w3_1', sessionId: 's_rainy', runId: 'r_w3_1', status: 'running', jobType: 'video', createdAt: Date.now() / 1000 };
                                  const j2 = { id: 'j_w3_2', sessionId: 's_rainy', runId: 'r_w3_2', status: 'running', jobType: 'image', createdAt: Date.now() / 1000 };
                                  trackVideoJob(j1, Date.now());
                                  ensureOptimisticRunInSession(j1, { kind: 'video', focus: true });
                                  trackImageJob(j2, Date.now());
                                  ensureOptimisticRunInSession(j2, { kind: 'single', focus: true });

                                  const snapWithoutOpt = JSON.parse(JSON.stringify(sessions.map((x) => ({
                                    ...x,
                                    runs: (x.runs || []).filter((r) => !r._optimistic),
                                  }))));
                                  mergeSessionsFromServer(snapWithoutOpt);
                                  const sMerged = sessions.find((x) => x.id === 's_rainy');

                                  // Simulate user switching away to another session while both polls drop
                                  state.activeSessionId = origActiveSid;
                                  _dropTrackedVideoJob('j_w3_1');
                                  cleanupOptimisticRunInSession('s_rainy', 'r_w3_1');
                                  _dropTrackedImageJob('j_w3_2');
                                  cleanupOptimisticRunInSession('s_rainy', 'r_w3_2');
                                  const restoredIdx = sMerged.activeRunIndex;
                                  const stayedOnActiveSid = state.activeSessionId === origActiveSid;

                                  // Negative activeRunIndex clamping on cleanup
                                  const j3 = { id: 'j_w3_3', sessionId: 's_rainy', runId: 'r_w3_3', status: 'running', jobType: 'video', createdAt: Date.now() / 1000 };
                                  ensureOptimisticRunInSession(j3, { kind: 'video', focus: false });
                                  sMerged.activeRunIndex = -5;
                                  cleanupOptimisticRunInSession('s_rainy', 'r_w3_3');
                                  const clampedNegIdx = sMerged.activeRunIndex;

                                  sMerged.runs = origRuns;
                                  sMerged.activeRunIndex = 0;
                                  return { restoredIdx, stayedOnActiveSid, clampedNegIdx };
                                }"""
                            )
                            self.assertEqual(opt_res["restoredIdx"], 0, f"Concurrent optimistic cleanup lost original run index: {opt_res}")
                            self.assertTrue(opt_res["stayedOnActiveSid"])
                            self.assertEqual(opt_res["clampedNegIdx"], 0, f"Negative activeRunIndex not clamped: {opt_res}")

                            # 4. Cross-tab sync: scheme_changed persists in serverSettings across openSettingsAt, storage null restores light dark, same-ms seq dedup
                            sync_res = page.evaluate(
                                """() => {
                                  serverSettings.color_scheme = 'light';
                                  applyScheme('light', false, { broadcast: false });
                                  _processCrossTabSyncEvent({ type: 'scheme_changed', payload: { scheme: 'dark' } });
                                  const afterSync = document.querySelector('meta[name="color-scheme"]')?.content;
                                  document.querySelector('#open-settings-btn').click();
                                  const afterOpenSettings = document.querySelector('meta[name="color-scheme"]')?.content;
                                  document.querySelector('#close-settings-btn').click();

                                  // Storage event with newValue=null (another tab reset to follow system)
                                  window.dispatchEvent(new StorageEvent('storage', { key: 'nawa-v2-color-scheme', oldValue: 'dark', newValue: null }));
                                  const afterNullStorage = document.querySelector('meta[name="color-scheme"]')?.content;

                                  // Two same-millisecond events with distinct seq must both pass _recordSyncKey
                                  const ts = Date.now();
                                  const ok1 = _recordSyncKey({ sender: 'peer_tab', ts, seq: 101, type: 'scheme_changed' });
                                  const ok2 = _recordSyncKey({ sender: 'peer_tab', ts, seq: 102, type: 'scheme_changed' });
                                  const dup1 = _recordSyncKey({ sender: 'peer_tab', ts, seq: 101, type: 'scheme_changed' });
                                  return { afterSync, afterOpenSettings, afterNullStorage, ok1, ok2, dup1 };
                                }"""
                            )
                            self.assertEqual(sync_res["afterSync"], "dark")
                            self.assertEqual(sync_res["afterOpenSettings"], "dark")
                            self.assertEqual(sync_res["afterNullStorage"], "light dark")
                            self.assertTrue(sync_res["ok1"])
                            self.assertTrue(sync_res["ok2"])
                            self.assertFalse(sync_res["dup1"])

                            # 5. IME composition & keyboard shortcut guards
                            gen_calls = {"n": 0}

                            def _count_gen(route):
                                gen_calls["n"] += 1
                                route.abort("aborted")

                            page.route("**/api/generate", _count_gen)
                            try:
                                page.evaluate(
                                    """() => {
                                      const ta = document.querySelector('#scene-input');
                                      ta.focus();
                                      ta.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true, isComposing: true }));
                                      const ev229 = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true });
                                      Object.defineProperty(ev229, 'keyCode', { value: 229 });
                                      ta.dispatchEvent(ev229);
                                      const cs = document.querySelector('#custom-style-input');
                                      cs.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
                                      cs.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true, isComposing: true }));
                                      document.querySelector('#composer-form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
                                      cs.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }));
                                    }"""
                                )
                                page.wait_for_timeout(150)
                            finally:
                                page.unroute("**/api/generate", _count_gen)
                            self.assertEqual(gen_calls["n"], 0, "IME Enter accidentally submitted generation")

                            # Escape during IME inside #settings-dialog must NOT close settings
                            page.locator("#open-settings-btn").click()
                            page.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)
                            still_open_ime = page.evaluate(
                                """() => {
                                  const inp = document.querySelector('#settings-search');
                                  inp.focus();
                                  inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true, isComposing: true }));
                                  return Boolean(document.querySelector('#settings-dialog')?.open);
                                }"""
                            )
                            self.assertTrue(still_open_ime, "Escape during IME composition closed settings dialog")
                            page.keyboard.press("Escape")
                            page.wait_for_function("() => !document.querySelector('#settings-dialog')?.open", timeout=5000)

                            # 6. Caption Workshop: none->add/type defaults, popover Escape isolation, drag 0-size/NaN/outside-canvas safety, SV pad release, preview error recovery
                            page.locator('#history-list .history-item[data-session-id="s_rainy"]').click()
                            page.wait_for_function("() => !document.querySelector('#open-post-caption-btn')?.disabled", timeout=5000)
                            page.locator("#open-post-caption-btn").click()
                            page.wait_for_function("() => document.querySelector('#post-caption-dialog')?.open === true", timeout=5000)

                            cap_defaults = page.evaluate(
                                """() => {
                                  state.postCapDraft = cloneCaptionConfig(null, 'none', '');
                                  syncPostCaptionModal(false);
                                  document.querySelector('#add-caption-layer-btn').click();
                                  const afterAdd = { style: state.postCapDraft.style, strokeScale: state.postCapDraft.strokeScale };

                                  state.postCapDraft = cloneCaptionConfig(null, 'none', '');
                                  syncPostCaptionModal(false);
                                  const ta = document.querySelector('#post-caption-input');
                                  ta.value = '红底默认位置测试';
                                  ta.dispatchEvent(new Event('input', { bubbles: true }));
                                  const afterType = {
                                    style: state.postCapDraft.style,
                                    posX: state.postCapDraft.posX,
                                    posY: state.postCapDraft.posY,
                                    align: state.postCapDraft.align,
                                    bgOpacity: state.postCapDraft.bgOpacity,
                                  };
                                  return { afterAdd, afterType };
                                }"""
                            )
                            self.assertEqual(cap_defaults["afterAdd"]["style"], "topstroke")
                            self.assertEqual(cap_defaults["afterAdd"]["strokeScale"], 1.0)
                            self.assertEqual(cap_defaults["afterType"]["style"], "redbar")
                            self.assertEqual(cap_defaults["afterType"]["posX"], 0.0)
                            self.assertEqual(cap_defaults["afterType"]["posY"], 0.0)
                            self.assertEqual(cap_defaults["afterType"]["align"], "left")
                            self.assertAlmostEqual(cap_defaults["afterType"]["bgOpacity"], 0.96, places=2)

                            # Wait for real preview hitbox to render, then verify Escape on child popover keeps dialog open & SV pad releases cleanly on window blur
                            page.wait_for_function("() => document.querySelectorAll('#post-caption-hitboxes .caption-drag-box').length > 0", timeout=8000)
                            page.locator("#text-color-picker-trigger").click()
                            page.wait_for_function("() => document.querySelector('#text-color-popover').matches(':popover-open')", timeout=3000)
                            page.locator("#text-color-custom-toggle").click()
                            sv_ok = page.evaluate(
                                """() => {
                                  const pad = document.querySelector('#text-color-sv-pad');
                                  const r = pad.getBoundingClientRect();
                                  pad.dispatchEvent(new PointerEvent('pointerdown', { button: 0, pointerId: 7, clientX: r.left + r.width * 0.5, clientY: r.top + r.height * 0.5, bubbles: true }));
                                  window.dispatchEvent(new Event('blur'));
                                  const colorAfterBlur = state.postCapDraft.textColor;
                                  window.dispatchEvent(new PointerEvent('pointermove', { pointerId: 7, clientX: r.left + r.width * 0.9, clientY: r.top + r.height * 0.1, bubbles: true }));
                                  return colorAfterBlur === state.postCapDraft.textColor;
                                }"""
                            )
                            self.assertTrue(sv_ok, "HSV SV pad stayed stuck dragging after window blur")
                            page.keyboard.press("Escape")
                            page.wait_for_timeout(150)
                            self.assertFalse(page.evaluate("() => document.querySelector('#text-color-popover').matches(':popover-open')"))
                            self.assertTrue(page.evaluate("() => document.querySelector('#post-caption-dialog').open"))

                            # Drag hitbox with NaN move and outside-canvas window pointerup must stay finite and commit cleanly
                            drag_res = page.evaluate(
                                """() => {
                                  const box = document.querySelector('#post-caption-hitboxes .caption-drag-box');
                                  const r = box.getBoundingClientRect();
                                  box.dispatchEvent(new PointerEvent('pointerdown', { button: 0, pointerId: 11, clientX: r.left + 4, clientY: r.top + 4, bubbles: true }));
                                  window.dispatchEvent(new PointerEvent('pointermove', { pointerId: 11, clientX: r.left + 44, clientY: r.top + 24, bubbles: true }));
                                  // Other pointer's cancel must NOT cancel active drag
                                  box.dispatchEvent(new PointerEvent('pointercancel', { pointerId: 99, bubbles: true }));
                                  window.dispatchEvent(new PointerEvent('pointerup', { pointerId: 11, clientX: r.left + 44, clientY: r.top + 24, bubbles: true }));
                                  return {
                                    posX: state.postCapDraft.posX,
                                    posY: state.postCapDraft.posY,
                                    finite: Number.isFinite(state.postCapDraft.posX) && Number.isFinite(state.postCapDraft.posY),
                                  };
                                }"""
                            )
                            self.assertTrue(drag_res["finite"], f"Caption drag produced non-finite coordinates: {drag_res}")
                            self.assertGreater(drag_res["posX"], 0.0, "Outside-canvas window drag failed to move caption box")

                            # Stale preview error must clear automatically once a subsequent preview succeeds
                            fail_once = {"done": False}

                            def _fail_preview_once(route):
                                if not fail_once["done"]:
                                    fail_once["done"] = True
                                    route.fulfill(status=500, content_type="application/json", body='{"error":"模拟预览失败"}')
                                else:
                                    route.continue_()

                            expect_mock_preview_err["active"] = True
                            page.route("**/caption-preview", _fail_preview_once)
                            try:
                                with page.expect_response(lambda r: "/caption-preview" in r.url and r.status == 500, timeout=5000):
                                    page.evaluate("() => scheduleCaptionPreview(0)")
                                page.wait_for_function("() => !document.querySelector('#caption-inline-error')?.hidden", timeout=5000)
                                page.wait_for_timeout(50)
                            finally:
                                expect_mock_preview_err["active"] = False
                            try:
                                with page.expect_response(lambda r: "/caption-preview" in r.url and r.status == 200, timeout=8000):
                                    page.evaluate("() => scheduleCaptionPreview(0)")
                                page.wait_for_function("() => document.querySelector('#caption-inline-error')?.hidden === true", timeout=8000)
                            finally:
                                page.unroute("**/caption-preview", _fail_preview_once)

                            page.locator('#post-caption-dialog [data-close-dialog="post-caption-dialog"]').first.click()
                            page.wait_for_function("() => !document.querySelector('#post-caption-dialog')?.open", timeout=5000)

                            # 7. Style-ref dropzone rejects non-image/0-byte without page navigation & file input supports re-selecting same PNG twice
                            page.locator("#style-picker-trigger").click()
                            page.wait_for_function("() => document.querySelector('#style-popover').matches(':popover-open')", timeout=3000)
                            page.locator('#style-popover [data-style-mode="ref"]').click()
                            drop_reject_url_before = page.url
                            drop_res = page.evaluate(
                                """() => {
                                  const dz = document.querySelector('.upload-dropzone[for="style-ref-file"]');
                                  const dtBad = new DataTransfer();
                                  dtBad.items.add(new File(['hello'], 'notes.txt', { type: 'text/plain' }));
                                  dz.dispatchEvent(new DragEvent('drop', { dataTransfer: dtBad, bubbles: true, cancelable: true }));
                                  const toast1 = document.querySelector('#toast-message')?.textContent || '';

                                  const dtEmpty = new DataTransfer();
                                  dtEmpty.items.add(new File([], 'empty.png', { type: 'image/png' }));
                                  dz.dispatchEvent(new DragEvent('drop', { dataTransfer: dtEmpty, bubbles: true, cancelable: true }));
                                  const toast2 = document.querySelector('#app-toast')?.textContent || '';
                                  return { toast1, toast2 };
                                }"""
                            )
                            self.assertEqual(page.url, drop_reject_url_before)
                            self.assertIn("PNG", drop_res["toast1"])
                            self.assertIn("为空", drop_res["toast2"])

                            sample_png = REPO_ROOT / "assets" / "characters" / "naiwa" / "front.png"
                            prev_ref_url = ""
                            for attempt in range(2):
                                page.locator("#style-ref-file").set_input_files(str(sample_png))
                                page.wait_for_function(
                                    "(prev) => state.styleMode === 'ref' && state.styleRefUrl.startsWith('data/uploads/') && state.styleRefUrl !== prev",
                                    arg=prev_ref_url,
                                    timeout=8000,
                                )
                                prev_ref_url = page.evaluate("() => state.styleRefUrl")
                                self.assertEqual(page.evaluate("() => document.querySelector('#style-ref-file').value"), "", f"File input value not reset on attempt {attempt + 1}")
                    finally:
                        ctx.close()
            finally:
                browser.close()

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")

    def test_wave4_redteam_safe_url_ime_caption_works_and_settings_races(self) -> None:
        """Cover Wave-4 red-team & deep-edge fixes: safeAssetUrl spaces/Chinese/parens/quotes, post-compositionend IME guards across modals/forms, Caption Workshop video/append-overlay/dir/hex/layer-delete races, Works batch search-flush/ZIP/delete/trash-restore/reuse, and Settings stale async races/ComfyUI/discard reset."""
        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []
        expect_mock_err = {"caption_preview": False, "export_zip": False}

        def _on_console(m) -> None:
            if m.type == "error":
                is_net_err = "Failed to load resource" in m.text or "status of 500" in m.text or "status of 400" in m.text
                if (expect_mock_err["caption_preview"] or expect_mock_err["export_zip"]) and is_net_err:
                    return
                console_errors.append(m.text)

        def _on_response(r) -> None:
            if r.status >= 400:
                if expect_mock_err["caption_preview"] and "/caption-preview" in r.url and r.status in (400, 500):
                    return
                if expect_mock_err["export_zip"] and "/api/works/export-zip" in r.url and r.status == 500:
                    return
                failed_reqs.append(f"{r.status} {r.url}")

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = None
            try:
                ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
                page = ctx.new_page()
                page.on("console", _on_console)
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on("response", _on_response)

                page.goto(self.url, wait_until="networkidle")
                page.wait_for_function("() => document.querySelector('#history-list .history-item') !== null", timeout=8000)

                # 1. safeAssetUrl Wave-4 vectors: literal %2520, ?t=1&w=2, // in query, %3A, spaces/Chinese/parens, encoded HTML chars, trailing slash, copyImageToClipboard guard
                url_res = page.evaluate(
                    """() => ({
                      pct2520: safeAssetUrl('data/uploads/foo%2520bar.png', 'FB'),
                      queryTW: safeAssetUrl('data/outputs/a.png?t=1&w=2', 'FB'),
                      querySlashes: safeAssetUrl('data/outputs/a.png?u=//evil.com', 'FB'),
                      upper3A: safeAssetUrl('data/uploads/C%3A/a.png', 'FB'),
                      dbl3A: safeAssetUrl('data/uploads/C%253A/a.png', 'FB'),
                      rawSpace: safeAssetUrl('data/uploads/my file.png', 'FB'),
                      rawZhParens: safeAssetUrl('data/uploads/奶蛙 (1).png', 'FB'),
                      rawParens: safeAssetUrl('data/uploads/photo(1).png', 'FB'),
                      encQuote: safeAssetUrl('data/uploads/a%22b.png', 'FB'),
                      encLt: safeAssetUrl('data/uploads/a%3cb.png', 'FB'),
                      trailingSlash: safeAssetUrl('data/uploads/', 'FB'),
                      paddedDot: safeAssetUrl('data/uploads/.. /secret.png', 'FB'),
                    })"""
                )
                self.assertEqual(url_res["pct2520"], "data/uploads/foo%2520bar.png")
                self.assertEqual(url_res["queryTW"], "data/outputs/a.png?t=1&w=2")
                self.assertEqual(url_res["rawSpace"], "data/uploads/my file.png")
                self.assertEqual(url_res["rawZhParens"], "data/uploads/奶蛙 (1).png")
                self.assertEqual(url_res["rawParens"], "data/uploads/photo(1).png")
                for bad_k in ("querySlashes", "upper3A", "dbl3A", "encQuote", "encLt", "trailingSlash", "paddedDot"):
                    self.assertEqual(url_res[bad_k], "FB", f"safeAssetUrl failed to block {bad_k}: {url_res[bad_k]}")

                # copyImageToClipboard must reject unsafe URLs cleanly instead of falling back to showcase image
                copy_msg = page.evaluate(
                    """async () => {
                      await copyImageToClipboard('javascript:alert(1)');
                      return document.querySelector('#toast-message')?.textContent || '';
                    }"""
                )
                self.assertIn("无效", copy_msg)

                # 2. Post-compositionend Safari/WebView2 race guards across composer, custom-char, settings, caption, and video dialogs
                gen_hits = {"n": 0}

                def _count_gen(route):
                    gen_hits["n"] += 1
                    route.abort("aborted")

                page.route("**/api/generate", _count_gen)
                try:
                    ime_composer_ok = page.evaluate(
                        """() => {
                          const ta = document.querySelector('#scene-input');
                          ta.focus();
                          ta.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
                          ta.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }));
                          const ev1 = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true, isComposing: false });
                          ta.dispatchEvent(ev1);

                          const cs = document.querySelector('#custom-style-input');
                          cs.focus();
                          cs.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
                          cs.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }));
                          const ev2 = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true, isComposing: false });
                          cs.dispatchEvent(ev2);
                          document.querySelector('#composer-form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
                          return { ev1Prevented: ev1.defaultPrevented, ev2Prevented: ev2.defaultPrevented };
                        }"""
                    )
                    page.wait_for_timeout(120)
                finally:
                    page.unroute("**/api/generate", _count_gen)
                self.assertEqual(gen_hits["n"], 0, "Post-compositionend Enter accidentally triggered generation")
                self.assertTrue(ime_composer_ok["ev1Prevented"])
                self.assertTrue(ime_composer_ok["ev2Prevented"])

                # Custom Character Step 1 post-compositionend Enter/submit guard
                page.locator('.sidebar-nav [data-view="assets"]').click()
                page.locator("#open-custom-char-btn").click()
                page.wait_for_function("() => document.querySelector('#custom-char-dialog')?.open === true", timeout=5000)
                cc_post_ime = page.evaluate(
                    """() => {
                      const inp = document.querySelector('#new-char-name');
                      const trait = document.querySelector('#new-char-trait');
                      inp.value = '考拉';
                      trait.value = '圆耳朵';
                      inp.focus();
                      inp.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
                      inp.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }));
                      const kd = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true, isComposing: false });
                      inp.dispatchEvent(kd);
                      document.querySelector('#custom-char-step1').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
                      const cancelEv = new Event('cancel', { bubbles: false, cancelable: true });
                      document.querySelector('#custom-char-dialog').dispatchEvent(cancelEv);
                      return {
                        kdPrevented: kd.defaultPrevented,
                        stayedStep1: !document.querySelector('#custom-char-step1').hidden,
                        cancelBlocked: cancelEv.defaultPrevented,
                      };
                    }"""
                )
                self.assertTrue(cc_post_ime["kdPrevented"])
                self.assertTrue(cc_post_ime["stayedStep1"])
                self.assertTrue(cc_post_ime["cancelBlocked"])
                page.locator('#custom-char-dialog [data-close-dialog="custom-char-dialog"]').first.click()
                page.wait_for_function("() => !document.querySelector('#custom-char-dialog')?.open", timeout=5000)

                # Settings dialog post-compositionend Escape must NOT close settings
                page.locator("#open-settings-btn").click()
                page.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)
                settings_post_ime = page.evaluate(
                    """() => {
                      const inp = document.querySelector('#settings-search');
                      inp.focus();
                      inp.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
                      inp.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }));
                      inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true, isComposing: false }));
                      return Boolean(document.querySelector('#settings-dialog')?.open);
                    }"""
                )
                self.assertTrue(settings_post_ime, "Post-compositionend Escape closed settings dialog")

                # 3. Settings modal races: IME cancel guard (clean & dirty), ComfyUI preview normalization, stale model-list & video-probe abort, LAN switch dirty, discard reset
                page.locator(".settings-nav [data-settings-tab='engine']").click()
                page.wait_for_timeout(120)

                # Dispatching cancel on #settings-dialog during IME composition / post-compositionend
                # must trigger 0 confirm dialogs, keep transient UI & inputs intact, and keep dialog open.
                unexpected_confirms: list[str] = []

                def _catch_unexpected_confirm(dlg) -> None:
                    unexpected_confirms.append(dlg.message)
                    dlg.dismiss()

                page.on("dialog", _catch_unexpected_confirm)
                try:
                    ime_cancel_res = page.evaluate(
                        """() => {
                          const dlg = document.querySelector('#settings-dialog');
                          const keyInp = document.querySelector('#cloud-key-input');
                          const testRes = document.querySelector('#cloud-test-result');
                          testRes.textContent = '连接测试通过（保留）';
                          testRes.hidden = false;

                          // Clean state: active IME composition + post-compositionend cancel must NOT wipe transient UI
                          const cleanBefore = !isSettingsDirty('all');
                          keyInp.focus();
                          keyInp.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
                          const cleanActiveEv = new Event('cancel', { bubbles: false, cancelable: true });
                          dlg.dispatchEvent(cleanActiveEv);
                          keyInp.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }));
                          const cleanPostEv = new Event('cancel', { bubbles: false, cancelable: true });
                          dlg.dispatchEvent(cleanPostEv);
                          const cleanKeptTransient = !testRes.hidden && testRes.textContent === '连接测试通过（保留）';
                          const cleanStayedOpen = Boolean(dlg.open);

                          // Dirty state: active IME composition + post-compositionend cancel must NOT pop confirm or wipe input
                          keyInp.value = 'sk-ime-typing';
                          keyInp.dispatchEvent(new Event('input', { bubbles: true }));
                          const dirtyBefore = isSettingsDirty('all');
                          keyInp.focus();
                          keyInp.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
                          const dirtyActiveEv = new Event('cancel', { bubbles: false, cancelable: true });
                          dlg.dispatchEvent(dirtyActiveEv);
                          keyInp.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }));
                          const dirtyPostEv = new Event('cancel', { bubbles: false, cancelable: true });
                          dlg.dispatchEvent(dirtyPostEv);
                          const dirtyKeptInput = keyInp.value;
                          const dirtyKeptTransient = !testRes.hidden && testRes.textContent === '连接测试通过（保留）';
                          const dirtyStayedOpen = Boolean(dlg.open);

                          // Restore clean state before subsequent checks
                          keyInp.value = '';
                          keyInp.dispatchEvent(new Event('input', { bubbles: true }));
                          testRes.textContent = '';
                          testRes.hidden = true;

                          return {
                            cleanBefore,
                            cleanActiveBlocked: cleanActiveEv.defaultPrevented,
                            cleanPostBlocked: cleanPostEv.defaultPrevented,
                            cleanKeptTransient,
                            cleanStayedOpen,
                            dirtyBefore,
                            dirtyActiveBlocked: dirtyActiveEv.defaultPrevented,
                            dirtyPostBlocked: dirtyPostEv.defaultPrevented,
                            dirtyKeptInput,
                            dirtyKeptTransient,
                            dirtyStayedOpen,
                          };
                        }"""
                    )
                finally:
                    page.remove_listener("dialog", _catch_unexpected_confirm)
                self.assertEqual(unexpected_confirms, [], f"IME cancel on #settings-dialog triggered confirm: {unexpected_confirms}")
                self.assertTrue(ime_cancel_res["cleanBefore"])
                self.assertTrue(ime_cancel_res["cleanActiveBlocked"])
                self.assertTrue(ime_cancel_res["cleanPostBlocked"])
                self.assertTrue(ime_cancel_res["cleanKeptTransient"], "IME cancel wiped #cloud-test-result in clean state")
                self.assertTrue(ime_cancel_res["cleanStayedOpen"])
                self.assertTrue(ime_cancel_res["dirtyBefore"])
                self.assertTrue(ime_cancel_res["dirtyActiveBlocked"])
                self.assertTrue(ime_cancel_res["dirtyPostBlocked"])
                self.assertEqual(ime_cancel_res["dirtyKeptInput"], "sk-ime-typing")
                self.assertTrue(ime_cancel_res["dirtyKeptTransient"], "IME cancel wiped #cloud-test-result in dirty state")
                self.assertTrue(ime_cancel_res["dirtyStayedOpen"])

                page.locator("#cloud-protocol-select").select_option("comfyui")
                page.locator("#cloud-url-input").fill("http://127.0.0.1:8188/")
                page.locator("#cloud-url-input").dispatch_event("input")
                comfy_prev_1 = page.locator("#cloud-endpoint-preview").inner_text()
                self.assertIn("http://127.0.0.1:8188/prompt", comfy_prev_1)
                self.assertNotIn("//prompt", comfy_prev_1)
                page.locator("#cloud-url-input").fill("http://127.0.0.1:8188/prompt")
                page.locator("#cloud-url-input").dispatch_event("input")
                comfy_prev_2 = page.locator("#cloud-endpoint-preview").inner_text()
                self.assertNotIn("/prompt/prompt", comfy_prev_2)

                import time as _w4_time
                # Stale model-list race: start fetch under openai_edits, switch to pollinations while response is genuinely in flight
                held_model_routes: list[object] = []

                def _slow_models(route):
                    held_model_routes.append(route)

                page.route("**/api/setup/list-models", _slow_models)
                try:
                    page.locator("#cloud-protocol-select").select_option("openai_edits")
                    page.locator("#cloud-url-input").fill("https://api.openai.com/v1")
                    with page.expect_request("**/api/setup/list-models", timeout=5000):
                        page.locator("#fetch-cloud-models-btn").click()
                    page.wait_for_function("() => document.querySelector('#fetch-cloud-models-btn')?.disabled === true", timeout=3000)
                    deadline_m = _w4_time.monotonic() + 5.0
                    while not held_model_routes and _w4_time.monotonic() < deadline_m:
                        page.wait_for_timeout(30)
                    self.assertEqual(len(held_model_routes), 1, "Expected /api/setup/list-models request to be in flight")
                    page.locator("#cloud-protocol-select").select_option("pollinations")
                    page.wait_for_function("() => document.querySelector('#fetch-cloud-models-btn')?.disabled === false", timeout=3000)
                finally:
                    for r in held_model_routes:
                        try:
                            r.fulfill(  # type: ignore[attr-defined]
                                status=200,
                                content_type="application/json",
                                body=json.dumps({
                                    "ok": True,
                                    "supported": True,
                                    "model_count": 1,
                                    "models": ["stale-openai-model"],
                                    "model_buckets": {"image": ["stale-openai-model"], "video": [], "chat": []},
                                }),
                            )
                        except Exception:
                            pass
                    page.unroute("**/api/setup/list-models", _slow_models)
                page.wait_for_timeout(180)
                stale_opts = page.evaluate("() => [...document.querySelectorAll('#cloud-models-datalist option')].map(o => o.value)")
                self.assertNotIn("stale-openai-model", stale_opts, f"Stale model list leaked after protocol switch: {stale_opts}")

                # Stale video probe race: start test-video on dashscope_wan, switch to minimax_video while probe is genuinely in flight
                held_video_routes: list[object] = []

                def _slow_video_test(route):
                    held_video_routes.append(route)

                page.route("**/api/setup/test-video", _slow_video_test)
                try:
                    page.locator("#video-provider-select").select_option("dashscope_wan")
                    page.locator("#video-key-input").fill("sk-slow-video-probe")
                    with page.expect_request("**/api/setup/test-video", timeout=5000):
                        page.locator("#test-video-btn").click()
                    page.wait_for_function("() => document.querySelector('#test-video-btn')?.disabled === true", timeout=3000)
                    deadline_v = _w4_time.monotonic() + 5.0
                    while not held_video_routes and _w4_time.monotonic() < deadline_v:
                        page.wait_for_timeout(30)
                    self.assertEqual(len(held_video_routes), 1, "Expected /api/setup/test-video request to be in flight")
                    page.locator("#video-provider-select").select_option("minimax_video")
                    page.wait_for_function("() => document.querySelector('#test-video-btn')?.disabled === false", timeout=3000)
                finally:
                    for r in held_video_routes:
                        try:
                            r.fulfill(  # type: ignore[attr-defined]
                                status=200,
                                content_type="application/json",
                                body=json.dumps({"ok": True, "message": "stale dashscope ok"}),
                            )
                        except Exception:
                            pass
                    page.unroute("**/api/setup/test-video", _slow_video_test)
                page.wait_for_timeout(180)
                self.assertTrue(page.locator("#video-test-result").is_hidden(), "Stale video probe polluted result box after provider switch")

                # Stale cloud parse-import race (1): switching cloud protocol aborts in-flight import so stale key cannot overwrite DOM
                held_import_routes: list[object] = []

                def _slow_import(route):
                    held_import_routes.append(route)

                page.route("**/api/setup/parse-import", _slow_import)
                try:
                    page.locator("#toggle-cloud-import-btn").click()
                    page.locator("#cloud-import-textarea").fill("OPENAI_API_KEY=sk-stale-import-leak")
                    with page.expect_request("**/api/setup/parse-import", timeout=5000):
                        page.locator("#apply-cloud-import-btn").click()
                    deadline_imp = _w4_time.monotonic() + 5.0
                    while not held_import_routes and _w4_time.monotonic() < deadline_imp:
                        page.wait_for_timeout(30)
                    self.assertEqual(len(held_import_routes), 1)
                    page.locator("#cloud-protocol-select").select_option("openai_edits")
                finally:
                    for r in held_import_routes:
                        try:
                            r.fulfill(  # type: ignore[attr-defined]
                                status=200,
                                content_type="application/json",
                                body=json.dumps({"api_base": "https://stale.example.com/v1", "api_key": "sk-stale-import-leak"}),
                            )
                        except Exception:
                            pass
                    page.unroute("**/api/setup/parse-import", _slow_import)
                page.wait_for_timeout(150)
                self.assertNotEqual(page.locator("#cloud-key-input").input_value(), "sk-stale-import-leak")

                # Cross-tab trash_changed coalescing must union restoredWorkIds instead of overwriting earlier IDs
                coalesce_ok = page.evaluate(
                    """() => {
                      const prevDrain = typeof _drainCrossTabSyncQueue === 'function';
                      state.deletedWorkIds.add('w_coalesce_1');
                      state.deletedWorkIds.add('w_coalesce_2');
                      _handleCrossTabSync({ type: 'trash_changed', payload: { restoredWorkIds: ['w_coalesce_1'] }, sender: 'other_tab', ts: Date.now() + 1001 });
                      _handleCrossTabSync({ type: 'trash_changed', payload: { restoredWorkIds: ['w_coalesce_2'] }, sender: 'other_tab', ts: Date.now() + 1002 });
                      return prevDrain;
                    }"""
                )
                self.assertTrue(coalesce_ok)
                page.wait_for_function(
                    "() => !state.deletedWorkIds.has('w_coalesce_1') && !state.deletedWorkIds.has('w_coalesce_2')",
                    timeout=5000,
                )

                # video LAN relay switch must mark isSettingsDirty('video') true, and discard close must wipe plaintext keys & dirty state
                page.locator("#cloud-key-input").fill("sk-unsaved-secret-should-wipe")
                page.locator("#cloud-model-input").fill("unsaved-discard-model")
                page.locator("#video-advanced-details > summary").click()
                lan_was = page.locator("#video-allow-private-relay-switch").is_checked()
                page.locator("#video-allow-private-relay-switch").click()
                self.assertTrue(page.evaluate("() => isSettingsDirty('video')"), "Toggling #video-allow-private-relay-switch did not mark video settings dirty")
                page.once("dialog", lambda d: d.accept())
                page.locator("#close-settings-btn").click()
                page.wait_for_function("() => !document.querySelector('#settings-dialog')?.open", timeout=5000)
                after_discard = page.evaluate(
                    """() => ({
                      cloudKey: document.querySelector('#cloud-key-input')?.value || '',
                      videoKey: document.querySelector('#video-key-input')?.value || '',
                      dirtyAll: isSettingsDirty('all'),
                      lanChecked: Boolean(document.querySelector('#video-allow-private-relay-switch')?.checked),
                    })"""
                )
                self.assertEqual(after_discard["cloudKey"], "")
                self.assertEqual(after_discard["videoKey"], "")
                self.assertFalse(after_discard["dirtyAll"], "Discarded settings remained dirty after closing dialog")
                self.assertEqual(after_discard["lanChecked"], lan_was)

                # Stale cloud parse-import race (2): closing Settings via #close-settings-btn aborts in-flight import so plaintext key cannot leak into closed DOM
                page.locator("#open-engine-btn").click()
                page.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)
                held_close_import_routes: list[object] = []

                def _slow_close_import(route):
                    held_close_import_routes.append(route)

                page.route("**/api/setup/parse-import", _slow_close_import)
                try:
                    page.locator("#toggle-cloud-import-btn").click()
                    page.locator("#cloud-import-textarea").fill("OPENAI_API_KEY=sk-stale-close-leak")
                    with page.expect_request("**/api/setup/parse-import", timeout=5000):
                        page.locator("#apply-cloud-import-btn").click()
                    deadline_imp2 = _w4_time.monotonic() + 5.0
                    while not held_close_import_routes and _w4_time.monotonic() < deadline_imp2:
                        page.wait_for_timeout(30)
                    self.assertEqual(len(held_close_import_routes), 1)
                    page.locator("#close-settings-btn").click()
                    page.wait_for_function("() => !document.querySelector('#settings-dialog')?.open", timeout=5000)
                finally:
                    for r in held_close_import_routes:
                        try:
                            r.fulfill(  # type: ignore[attr-defined]
                                status=200,
                                content_type="application/json",
                                body=json.dumps({"api_base": "https://stale-close.example.com/v1", "api_key": "sk-stale-close-leak"}),
                            )
                        except Exception:
                            pass
                    page.unroute("**/api/setup/parse-import", _slow_close_import)
                page.wait_for_timeout(150)
                self.assertFalse(page.evaluate("() => Boolean(document.querySelector('#settings-dialog')?.open)"))
                self.assertNotEqual(page.locator("#cloud-key-input").input_value(), "sk-stale-close-leak")

                # 4. Caption Workshop: IMAGE vs VIDEO work, append<->overlay, horizontal<->vertical, hex #fff & invalid recovery, layer-delete hitbox race, preview error clear on none/orig
                page.locator('.sidebar-nav [data-view="studio"]').click()
                page.locator('#history-list .history-item[data-session-id="s_rainy"]').click()
                page.wait_for_function("() => !document.querySelector('#open-post-caption-btn')?.disabled", timeout=5000)
                page.locator("#open-post-caption-btn").click()
                page.wait_for_function("() => document.querySelector('#post-caption-dialog')?.open === true", timeout=5000)
                self.assertEqual(page.locator("#apply-post-caption-btn").inner_text().strip(), "应用到图片")

                # Switch frameMode append <-> overlay on whitebar
                page.locator("#post-caption-style-row [data-post-cap='whitebar']").click()
                page.locator("#post-caption-frame-mode-row [data-cap-frame-mode='overlay']").click()
                self.assertEqual(page.evaluate("() => state.postCapDraft.frameMode"), "overlay")
                self.assertEqual(page.locator("#post-caption-frame-mode-row [data-cap-frame-mode='overlay']").get_attribute("aria-pressed"), "true")
                page.locator("#post-caption-frame-mode-row [data-cap-frame-mode='append']").click()
                self.assertEqual(page.evaluate("() => state.postCapDraft.frameMode"), "append")

                # Switch horizontal <-> vertical on redbar
                page.locator("#post-caption-style-row [data-post-cap='redbar']").click()
                page.locator("#post-caption-dir-btn").click()
                self.assertEqual(page.evaluate("() => state.postCapDraft.textDir"), "vertical")
                self.assertEqual(page.locator("#post-caption-dir-btn").get_attribute("aria-pressed"), "true")
                page.locator("#post-caption-dir-btn").click()
                self.assertEqual(page.evaluate("() => state.postCapDraft.textDir"), "horizontal")

                # Hex color input validation: #fff expansion + invalid hex aria-invalid & blur recovery
                page.locator("#text-color-picker-trigger").click()
                page.wait_for_function("() => document.querySelector('#text-color-popover').matches(':popover-open')", timeout=3000)
                page.locator("#text-color-custom-toggle").click()
                hex_res = page.evaluate(
                    """() => {
                      const inp = document.querySelector('#text-color-hex-input');
                      inp.focus();
                      inp.value = '#0f8';
                      inp.dispatchEvent(new Event('change', { bubbles: true }));
                      const afterShort = { val: inp.value, draftColor: state.postCapDraft.textColor };
                      inp.value = '#ZZZZZZ';
                      inp.dispatchEvent(new Event('input', { bubbles: true }));
                      const invalidAttr = inp.getAttribute('aria-invalid');
                      inp.dispatchEvent(new Event('blur', { bubbles: true }));
                      return {
                        afterShort,
                        invalidAttr,
                        recoveredVal: inp.value,
                        invalidAfterBlur: inp.getAttribute('aria-invalid'),
                        finalColor: state.postCapDraft.textColor,
                      };
                    }"""
                )
                self.assertEqual(hex_res["afterShort"]["val"], "#00FF88")
                self.assertEqual(hex_res["afterShort"]["draftColor"], "#00FF88")
                self.assertEqual(hex_res["invalidAttr"], "true")
                self.assertEqual(hex_res["recoveredVal"], "#00FF88")
                self.assertIsNone(hex_res["invalidAfterBlur"])
                self.assertEqual(hex_res["finalColor"], "#00FF88")
                page.keyboard.press("Escape")
                page.wait_for_timeout(120)

                # Multi-layer add + delete race: deleting layer MUST immediately clear stale hitboxes while preview is in flight
                page.locator("#add-caption-layer-btn").click()
                page.wait_for_function("() => document.querySelectorAll('#post-caption-hitboxes .caption-drag-box').length === 2", timeout=8000)
                held_del_routes: list[object] = []

                def _delay_once(route):
                    held_del_routes.append(route)

                page.route("**/caption-preview", _delay_once)
                try:
                    with page.expect_request("**/caption-preview", timeout=5000):
                        page.locator("#del-caption-layer-btn").click()
                    deadline_d = _w4_time.monotonic() + 5.0
                    while not held_del_routes and _w4_time.monotonic() < deadline_d:
                        page.wait_for_timeout(30)
                    mid_delete = page.evaluate(
                        """() => ({
                          boxesCount: document.querySelectorAll('#post-caption-hitboxes .caption-drag-box').length,
                          activeIdx: state.postCapActiveLayerIndex,
                          extraLen: state.postCapDraft.extraLayers.length,
                        })"""
                    )
                finally:
                    for r in held_del_routes:
                        try:
                            r.continue_()  # type: ignore[attr-defined]
                        except Exception:
                            pass
                    page.unroute("**/caption-preview", _delay_once)
                self.assertEqual(mid_delete["boxesCount"], 0, "Stale hitboxes lingered in DOM after layer deletion")
                self.assertEqual(mid_delete["activeIdx"], 0)
                self.assertEqual(mid_delete["extraLen"], 0)
                page.wait_for_function("() => document.querySelectorAll('#post-caption-hitboxes .caption-drag-box').length === 1", timeout=8000)

                # Stale preview error clears immediately when switching to style='none'
                expect_mock_err["caption_preview"] = True
                page.route("**/caption-preview", lambda r: r.fulfill(status=500, content_type="application/json", body='{"error":"模拟错误"}'))
                try:
                    with page.expect_response(lambda r: "/caption-preview" in r.url and r.status == 500, timeout=5000):
                        page.evaluate("() => scheduleCaptionPreview(0)")
                    page.wait_for_function("() => !document.querySelector('#caption-inline-error')?.hidden", timeout=5000)
                    page.wait_for_timeout(50)
                finally:
                    page.unroute("**/caption-preview")
                    expect_mock_err["caption_preview"] = False
                page.locator("#post-caption-style-row [data-post-cap='none']").click()
                page.wait_for_function("() => document.querySelector('#caption-inline-error')?.hidden === true", timeout=5000)
                page.locator('#post-caption-dialog [data-close-dialog="post-caption-dialog"]').first.click()
                page.wait_for_function("() => !document.querySelector('#post-caption-dialog')?.open", timeout=5000)

                # Caption Workshop opened on a VIDEO work without poster: label = 应用到视频 & orig toggle clears 暂无封面帧 error
                expect_mock_err["caption_preview"] = True
                page.route(
                    "**/api/works/w_vid_noposter/caption-preview",
                    lambda r: r.fulfill(
                        status=400,
                        content_type="application/json",
                        body='{"error":"该纯文生视频尚未生成封面帧，请先在「设置」中安装 FFmpeg 后再预览配字"}',
                    ),
                )
                try:
                    page.evaluate(
                        """() => {
                          const s = sessions.find((x) => x.id === 's_rainy');
                          s.runs.push({
                            id: 'r_vid_noposter',
                            kind: 'video',
                            createdAt: Math.floor(Date.now() / 1000),
                            items: [{ id: 'w_vid_noposter', mediaType: 'video', video: 'data/outputs/missing.mp4', poster: '', image: '', charId: 'naiwa' }],
                          });
                          openPostCaptionFor('w_vid_noposter');
                        }"""
                    )
                    page.wait_for_function("() => document.querySelector('#post-caption-dialog')?.open === true", timeout=5000)
                    self.assertEqual(page.locator("#apply-post-caption-btn").inner_text().strip(), "应用到视频")
                    with page.expect_response(lambda r: "/api/works/w_vid_noposter/caption-preview" in r.url and r.status == 400, timeout=5000):
                        page.locator("#post-caption-style-row [data-post-cap='redbar']").click()
                    page.wait_for_function("() => !document.querySelector('#caption-inline-error')?.hidden", timeout=5000)
                    self.assertIn("暂无封面帧", page.locator("#caption-inline-error").inner_text())
                    page.wait_for_timeout(50)
                finally:
                    page.unroute("**/api/works/w_vid_noposter/caption-preview")
                    expect_mock_err["caption_preview"] = False
                page.locator("#toggle-caption-orig-btn").click()
                page.wait_for_function("() => document.querySelector('#caption-inline-error')?.hidden === true", timeout=5000)
                page.locator('#post-caption-dialog [data-close-dialog="post-caption-dialog"]').first.click()
                page.wait_for_function("() => !document.querySelector('#post-caption-dialog')?.open", timeout=5000)
                # Remove synthetic in-memory video run
                page.evaluate(
                    """() => {
                      const s = sessions.find((x) => x.id === 's_rainy');
                      s.runs = s.runs.filter((r) => r.id !== 'r_vid_noposter');
                      s.activeRunIndex = 0;
                    }"""
                )

                # 5. Works Library: search debounce flush before batch op, ZIP export double-click & 500 error recovery, reuseWorkInStudio ignores saved draft, batch delete & trash restore clears deletedWorkIds
                page.locator('.sidebar-nav [data-view="works"]').click()
                page.wait_for_function("() => document.querySelectorAll('#works-grid .work-card').length >= 2", timeout=5000)

                # reuseWorkInStudio must NOT be hijacked by saved draft snapshot on target session
                reuse_ok = page.evaluate(
                    """() => {
                      const s = sessions.find((x) => x.id === 's_rainy');
                      const wid = s?.runs?.[0]?.items?.[0]?.id || '';
                      state.draftBySessionId.set('s_rainy', { isDraftRun: true, sceneText: '未发送草稿' });
                      reuseWorkInStudio(wid);
                      return {
                        activeSid: state.activeSessionId,
                        runId: getActiveRun()?.id || '',
                        draftSid: state.draftVersionSessionId,
                      };
                    }"""
                )
                self.assertEqual(reuse_ok["activeSid"], "s_rainy")
                self.assertNotEqual(reuse_ok["runId"], "draft")
                self.assertIsNone(reuse_ok["draftSid"])

                page.locator('.sidebar-nav [data-view="works"]').click()
                page.locator("#works-batch-toggle-btn").click()
                page.locator("#works-grid .work-card-media").first.click()
                self.assertIn("已选 1 张", page.locator("#works-selected-count").inner_text())

                # Immediately filter via search + click batch export BEFORE 150ms debounce fires -> must send 0 ZIP requests!
                zip_reqs = {"n": 0}
                held_zip_routes: list[object] = []

                def _track_zip(route):
                    zip_reqs["n"] += 1
                    held_zip_routes.append(route)

                page.route("**/api/works/export-zip", _track_zip)
                page.locator("#works-search-input").fill("绝对不会匹配的词qwe999")
                page.locator("#works-batch-export-btn").click()
                page.wait_for_timeout(120)
                self.assertEqual(zip_reqs["n"], 0, "Batch export fired on stale pre-debounce search selection")
                self.assertIn("已选 0 张", page.locator("#works-selected-count").inner_text())

                # Clear search, select 1 work, double-click export -> only 1 in-flight request + clean error recovery
                page.locator("#works-search-input").fill("")
                page.wait_for_function("() => document.querySelectorAll('#works-grid .work-card').length >= 2", timeout=5000)
                page.locator("#works-grid .work-card-media").first.click()
                expect_mock_err["export_zip"] = True
                try:
                    with page.expect_request("**/api/works/export-zip", timeout=5000):
                        page.evaluate(
                            """() => {
                              document.querySelector('#works-batch-export-btn').click();
                              document.querySelector('#works-batch-export-btn').click();
                            }"""
                        )
                    page.wait_for_function("() => document.querySelector('#works-batch-export-btn')?.disabled === true", timeout=3000)
                    deadline_z = _w4_time.monotonic() + 5.0
                    while not held_zip_routes and _w4_time.monotonic() < deadline_z:
                        page.wait_for_timeout(30)
                    self.assertEqual(len(held_zip_routes), 1)
                    held_zip_routes.pop(0).fulfill(  # type: ignore[attr-defined]
                        status=500,
                        content_type="application/json",
                        body='{"error":"模拟打包失败"}',
                    )
                    page.wait_for_function("() => document.querySelector('#works-batch-export-btn')?.disabled === false", timeout=5000)
                    page.wait_for_timeout(50)
                finally:
                    for r in held_zip_routes:
                        try:
                            r.fulfill(  # type: ignore[attr-defined]
                                status=500,
                                content_type="application/json",
                                body='{"error":"模拟打包失败"}',
                            )
                        except Exception:
                            pass
                    page.unroute("**/api/works/export-zip", _track_zip)
                    expect_mock_err["export_zip"] = False
                self.assertEqual(zip_reqs["n"], 1, f"Rapid double-click fired {zip_reqs['n']} ZIP export requests")

                # Batch delete 1 work -> open Trash -> restore -> deletedWorkIds must NOT retain restored workId!
                deleted_wid = page.evaluate("() => [...state.worksSelectedIds][0] || ''")
                self.assertTrue(deleted_wid)
                page.once("dialog", lambda d: d.accept())
                page.locator("#works-batch-delete-btn").click()
                page.wait_for_function(
                    "(wid) => state.deletedWorkIds.has(wid)",
                    arg=deleted_wid,
                    timeout=8000,
                )
                page.locator("#open-trash-btn").click()
                page.wait_for_function("() => document.querySelectorAll('#trash-list .trash-item-row').length >= 1", timeout=5000)
                page.locator("#trash-list .trash-item-row button", has_text="恢复").first.click()
                page.wait_for_function(
                    "(wid) => !state.deletedWorkIds.has(wid) && Boolean(findWorkById(wid))",
                    arg=deleted_wid,
                    timeout=8000,
                )
            finally:
                if ctx is not None:
                    ctx.close()
                browser.close()

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")

    def test_wave5_lora_ui_a11y_contrast_and_race_regressions(self) -> None:
        import time as _w5_time

        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []
        expect_mock_err: dict[str, bool] = {"patch": False}

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = None
            try:
                ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="light")
                page = ctx.new_page()
                page.on(
                    "console",
                    lambda m: console_errors.append(m.text)
                    if m.type == "error" and not (expect_mock_err["patch"] and ("status of 500" in m.text or "Failed to load resource" in m.text))
                    else None,
                )
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on(
                    "response",
                    lambda r: failed_reqs.append(f"{r.status} {r.url}")
                    if r.status >= 400 and not (expect_mock_err["patch"] and r.status == 500 and "/api/settings" in r.url)
                    else None,
                )

                page.goto(self.url, wait_until="networkidle")
                page.wait_for_function(
                    "() => typeof state !== 'undefined' && typeof environment !== 'undefined' && Boolean(environment)",
                    timeout=8000,
                )

                # 1. HTML semantics: 7 mini-seg groups have role="group"+aria-label, LoRA controls annotated, zero empty href=""
                a11y = page.evaluate(
                    """() => {
                      const segIds = [
                        'wb-speed-seg', 'setting-queue-seg', 'setting-submit-key-seg',
                        'setting-scheme-seg', 'setting-local-engine-seg', 'setting-speed-seg',
                        'setting-local-lora-seg'
                      ];
                      const badSegs = segIds.filter((id) => {
                        const el = document.getElementById(id);
                        return !el || el.getAttribute('role') !== 'group' || !(el.getAttribute('aria-label') || '').trim();
                      });
                      const emptyHrefs = [...document.querySelectorAll('a[href=""]')].map((a) => a.id);
                      const loraStatusLive = document.getElementById('setting-lora-status-text')?.getAttribute('aria-live');
                      const loraInputLabel = document.getElementById('lora-file-input')?.getAttribute('aria-label') || '';
                      const loraPressed = [...document.querySelectorAll('#setting-local-lora-seg .mini-seg-btn')].map((b) => [b.dataset.localLora, b.getAttribute('aria-pressed')]);
                      return { badSegs, emptyHrefs, loraStatusLive, loraInputLabel, loraPressed };
                    }"""
                )
                self.assertEqual(a11y["badSegs"], [])
                self.assertEqual(a11y["emptyHrefs"], [])
                self.assertEqual(a11y["loraStatusLive"], "polite")
                self.assertTrue(a11y["loraInputLabel"].strip())
                self.assertEqual(dict(a11y["loraPressed"]), {"auto": "true", "off": "false"})

                # 2. Light-mode .status-pill.ok contrast >= 4.5:1 (Settings Engine tab + Onboarding)
                page.locator("#open-engine-btn").click()
                page.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)
                page.locator('[data-settings-tab="engine"]').click()
                page.wait_for_function("() => !document.querySelector('[data-settings-pane=\"engine\"]')?.hidden", timeout=5000)
                contrast_info = page.evaluate(
                    """() => {
                      const parseRgb = (s) => {
                        const m = String(s || '').match(/rgba?\\((\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?)(?:,\\s*(\\d+(?:\\.\\d+)?))?\\)/);
                        return m ? { r: +m[1], g: +m[2], b: +m[3], a: m[4] === undefined ? 1 : +m[4] } : null;
                      };
                      const blend = (fg, bg) => ({
                        r: fg.r * fg.a + bg.r * (1 - fg.a),
                        g: fg.g * fg.a + bg.g * (1 - fg.a),
                        b: fg.b * fg.a + bg.b * (1 - fg.a),
                        a: 1,
                      });
                      const lum = (c) => {
                        const ch = (v) => {
                          const s = v / 255;
                          return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
                        };
                        return 0.2126 * ch(c.r) + 0.7152 * ch(c.g) + 0.0722 * ch(c.b);
                      };
                      const pill = document.querySelector('[data-settings-pane="engine"] .status-pill.ok');
                      if (!pill) return { missing: true };
                      const fg = parseRgb(getComputedStyle(pill).color);
                      let bg = { r: 255, g: 255, b: 255, a: 1 };
                      const chain = [];
                      let el = pill;
                      while (el && el.nodeType === 1) {
                        chain.push(el);
                        el = el.parentElement;
                      }
                      for (const node of chain.reverse()) {
                        const c = parseRgb(getComputedStyle(node).backgroundColor);
                        if (c && c.a > 0) bg = blend(c, bg);
                      }
                      const l1 = Math.max(lum(fg), lum(bg));
                      const l2 = Math.min(lum(fg), lum(bg));
                      return { missing: false, fg, bg, ratio: (l1 + 0.05) / (l2 + 0.05) };
                    }"""
                )
                self.assertFalse(contrast_info["missing"])
                self.assertGreaterEqual(contrast_info["ratio"], 4.5, f"Light .status-pill.ok contrast too low: {contrast_info}")

                # 3. Character LoRA status hydration order & non-misleading empty+off text + engine switch refresh
                lora_sync = page.evaluate(
                    """() => {
                      const prevEnv = { ...environment };
                      const prevMode = serverSettings.local_lora_mode;
                      environment = { ...environment, installed_loras: {}, lora_total_variants: 8, sdcpp_ready: true };
                      serverSettings.local_lora_mode = 'off';
                      syncEnvironmentUI({ hydrateLocal: true, hydrateCloud: false, hydrateVideo: false });
                      const emptyOffText = document.querySelector('#setting-lora-status-text')?.textContent || '';
                      const emptyOffBadge = document.querySelector('#setting-lora-badge')?.textContent || '';
                      const emptyOffPressed = document.querySelector('#setting-local-lora-seg [data-local-lora="off"]')?.getAttribute('aria-pressed');
                      environment = {
                        ...environment,
                        installed_loras: { naiwa: { char_id: 'naiwa', char_name: '大奶蛙', filename: 'naiwa.safetensors' } },
                        sdcpp_ready: true,
                      };
                      serverSettings.local_lora_mode = 'auto';
                      syncEnvironmentUI({ hydrateLocal: true, hydrateCloud: false, hydrateVideo: false });
                      syncLocalEngineModeVisibility('qil');
                      const qilText = document.querySelector('#setting-lora-status-text')?.textContent || '';
                      const qilBadge = document.querySelector('#setting-lora-badge')?.textContent || '';
                      syncLocalEngineModeVisibility('sdcpp');
                      const sdReadyBadge = document.querySelector('#setting-lora-badge')?.textContent || '';
                      const sdReadyOk = document.querySelector('#setting-lora-badge')?.classList.contains('ok');
                      // Restore
                      environment = prevEnv;
                      serverSettings.local_lora_mode = prevMode;
                      syncEnvironmentUI({ hydrateLocal: true, hydrateCloud: false, hydrateVideo: false });
                      return { emptyOffText, emptyOffBadge, emptyOffPressed, qilText, qilBadge, sdReadyBadge, sdReadyOk };
                    }"""
                )
                self.assertIn("暂未安装补丁", lora_sync["emptyOffText"])
                self.assertIn("仅用参考图", lora_sync["emptyOffText"])
                self.assertEqual(lora_sync["emptyOffBadge"], "未安装")
                self.assertEqual(lora_sync["emptyOffPressed"], "true")
                self.assertIn("自动推荐", lora_sync["qilText"])
                self.assertIn("已导入 1/8", lora_sync["qilBadge"])
                self.assertEqual(lora_sync["sdReadyBadge"], "已就绪 1/8")
                self.assertTrue(lora_sync["sdReadyOk"])

                # 4. Rapid-click coalescing on #setting-local-lora-seg & #setting-local-engine-seg (final click MUST probe final engine!)
                orig_settings = page.evaluate("() => ({ ...serverSettings })")
                engine_probes: list[str] = []
                lora_puts: list[str] = []
                held_settings: list[object] = []

                def _intercept_settings(route):
                    req = route.request
                    if req.method == "PUT":
                        try:
                            body = json.loads(req.post_data or "{}")
                        except Exception:
                            body = {}
                        if "local_lora_mode" in body:
                            lora_puts.append(str(body["local_lora_mode"]))
                            route.fulfill(
                                status=200,
                                content_type="application/json",
                                body=json.dumps({**orig_settings, **body}),
                            )
                            return
                        if "local_backend_mode" in body:
                            held_settings.append((route, body))
                            return
                    route.continue_()

                def _intercept_probe(route):
                    try:
                        body = json.loads(route.request.post_data or "{}")
                    except Exception:
                        body = {}
                    engine_probes.append(str(body.get("local_backend_mode", "")))
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"ok": True, "local_backend_mode": body.get("local_backend_mode", "auto")}),
                    )

                page.route("**/api/settings", _intercept_settings)
                page.route("**/api/setup/test-engine", _intercept_probe)
                try:
                    page.evaluate(
                        """() => {
                          document.querySelector('#setting-local-lora-seg [data-local-lora="off"]').click();
                          document.querySelector('#setting-local-lora-seg [data-local-lora="auto"]').click();
                        }"""
                    )
                    page.wait_for_function(
                        "() => document.querySelector('#setting-local-lora-seg [data-local-lora=\"auto\"]')?.getAttribute('aria-pressed') === 'true'",
                        timeout=5000,
                    )
                    deadline_lora = _w5_time.monotonic() + 5.0
                    while (len(lora_puts) < 2 or lora_puts[-1] != "auto") and _w5_time.monotonic() < deadline_lora:
                        page.wait_for_timeout(20)

                    # Rapid engine clicks: sdcpp -> qil while first PUT is held
                    page.locator('#setting-local-engine-seg [data-local-engine="sdcpp"]').click()
                    deadline_s = _w5_time.monotonic() + 5.0
                    while not held_settings and _w5_time.monotonic() < deadline_s:
                        page.wait_for_timeout(20)
                    page.locator('#setting-local-engine-seg [data-local-engine="qil"]').click()
                    # Release first PUT (sdcpp), then fulfill second PUT (qil)
                    r1, b1 = held_settings.pop(0)
                    r1.fulfill(status=200, content_type="application/json", body=json.dumps({**orig_settings, **b1}))
                    deadline_s2 = _w5_time.monotonic() + 5.0
                    while not held_settings and _w5_time.monotonic() < deadline_s2:
                        page.wait_for_timeout(20)
                    r2, b2 = held_settings.pop(0)
                    r2.fulfill(status=200, content_type="application/json", body=json.dumps({**orig_settings, **b2}))
                    deadline_p = _w5_time.monotonic() + 5.0
                    while not engine_probes and _w5_time.monotonic() < deadline_p:
                        page.wait_for_timeout(20)
                finally:
                    for r, _b in held_settings:
                        try:
                            r.continue_()
                        except Exception:
                            pass
                    page.unroute("**/api/settings", _intercept_settings)
                    page.unroute("**/api/setup/test-engine", _intercept_probe)
                self.assertEqual(engine_probes, ["qil"], f"Final engine click must trigger probe for 'qil', got {engine_probes}")
                self.assertIn("off", lora_puts)
                self.assertEqual(lora_puts[-1], "auto")

                # 5. LoRA file input invalid extension guard (client-side rejects without POST)
                lora_req_cnt = {"n": 0}
                page.route("**/api/setup/import-lora", lambda r: (lora_req_cnt.__setitem__("n", lora_req_cnt["n"] + 1), r.abort()))
                try:
                    page.locator("#lora-file-input").set_input_files(
                        {"name": "bad_patch.txt", "mimeType": "text/plain", "buffer": b"hello"}
                    )
                    page.wait_for_function(
                        "() => (document.querySelector('#app-toast')?.textContent || '').includes('.safetensors')",
                        timeout=4000,
                    )
                finally:
                    page.unroute("**/api/setup/import-lora")
                self.assertEqual(lora_req_cnt["n"], 0)

                # 6. Plaintext API key must NOT appear in state.lastCloudTestSig / computeCloudConfigSignature()
                sig_check = page.evaluate(
                    """() => {
                      const prev = document.querySelector('#cloud-key-input')?.value || '';
                      document.querySelector('#cloud-key-input').value = 'sk-super-secret-w5-token-999';
                      const sig = computeCloudConfigSignature('image');
                      document.querySelector('#cloud-key-input').value = prev;
                      return { hasPlain: sig.includes('sk-super-secret-w5-token-999'), sigLen: sig.length };
                    }"""
                )
                self.assertFalse(sig_check["hasPlain"])
                self.assertGreater(sig_check["sigLen"], 20)

                # 7. persistSettingPatch key-scoped rollback: older failure MUST NOT clobber newer confirmed key
                expect_mock_err["patch"] = True
                held_patch: list[object] = []

                def _patch_race(route):
                    req = route.request
                    if req.method == "PUT":
                        body = json.loads(req.post_data or "{}")
                        if "keep_versions" in body:
                            held_patch.append(route)
                            return
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({**orig_settings, "keep_versions": False, "prevent_sleep": False, **body}),
                        )
                        return
                    route.continue_()

                page.route("**/api/settings", _patch_race)
                try:
                    page.evaluate(
                        """() => {
                          window._w5OldRollback = false;
                          serverSettings.keep_versions = true;
                          serverSettings.prevent_sleep = true;
                          window._w5P1 = persistSettingPatch({ keep_versions: false }, () => { window._w5OldRollback = true; });
                          window._w5P2 = persistSettingPatch({ prevent_sleep: false });
                        }"""
                    )
                    deadline_pr = _w5_time.monotonic() + 5.0
                    while not held_patch and _w5_time.monotonic() < deadline_pr:
                        page.wait_for_timeout(20)
                    page.evaluate("() => window._w5P2")
                    held_patch.pop(0).fulfill(status=500, content_type="application/json", body='{"error":"模拟保存失败"}')
                    page.evaluate("() => Promise.allSettled([window._w5P1, window._w5P2])")
                    page.wait_for_timeout(50)
                    race_res = page.evaluate(
                        "() => ({ keep: serverSettings.keep_versions, sleep: serverSettings.prevent_sleep, rb: window._w5OldRollback })"
                    )
                finally:
                    for r in held_patch:
                        try:
                            r.continue_()
                        except Exception:
                            pass
                    page.unroute("**/api/settings", _patch_race)
                    expect_mock_err["patch"] = False
                self.assertTrue(race_res["keep"])
                self.assertFalse(race_res["sleep"], "Older failed patch clobbered newer confirmed key")
                self.assertTrue(race_res["rb"])
                page.evaluate("(orig) => { serverSettings = { ...orig }; applyServerSettingsToUI(); syncEnvironmentUI({ hydrateLocal: true, hydrateCloud: true, hydrateVideo: true }); }", orig_settings)

                page.locator("#close-settings-btn").click()
                page.wait_for_function("() => !document.querySelector('#settings-dialog')?.open", timeout=5000)

                # 8. Work Detail lightbox renders Character LoRA metadata + tooltip title
                detail_lora = page.evaluate(
                    """() => {
                      const s = sessions.find((x) => x.id === 's_rainy');
                      const it = s.runs[0].items[0];
                      const prev = it.loraUsed;
                      it.loraUsed = { charName: '大奶蛙', filename: 'naiwa_v2.safetensors', weight: 0.85 };
                      openWorkDetail(it.id);
                      const meta = document.querySelector('#work-detail-meta');
                      const html = meta?.innerHTML || '';
                      const title = meta?.querySelector('span[title*="naiwa_v2.safetensors"]')?.getAttribute('title') || '';
                      it.loraUsed = prev;
                      return { html, title };
                    }"""
                )
                self.assertIn("大奶蛙专属增强（零参考图）", detail_lora["html"])
                self.assertIn("naiwa_v2.safetensors", detail_lora["title"])
                self.assertIn("0.85", detail_lora["title"])
                page.locator('#work-detail-dialog [data-close-dialog="work-detail-dialog"]').first.click()
                page.wait_for_function("() => !document.querySelector('#work-detail-dialog')?.open", timeout=5000)

                # 9. Compact 1024x700 workbench zero overflow + landscape video artwork-frame not shrunk
                page.set_viewport_size({"width": 1024, "height": 700})
                page.locator("#history-list [data-session-id='s_rainy']").click()
                page.evaluate("() => { switchView('studio'); setStudioLayout('workbench', false); }")
                page.wait_for_function("() => { const f = document.querySelector('#artwork-frame'); return Boolean(f && !f.hidden && f.getBoundingClientRect().width > 0); }", timeout=5000)
                page.wait_for_timeout(120)
                compact_overflow = page.evaluate("() => document.documentElement.scrollWidth > document.documentElement.clientWidth")
                self.assertFalse(compact_overflow, "Horizontal overflow on 1024x700 workbench")

                page.set_viewport_size({"width": 1440, "height": 900})
                page.wait_for_timeout(80)
                layout_check = page.evaluate(
                    """() => {
                      const frame = document.querySelector('#artwork-frame');
                      const img = document.querySelector('#stage-image');
                      const vid = document.querySelector('#stage-video');
                      const prevImgH = img?.hidden, prevVidH = vid?.hidden, prevVidW = vid?.style.width || '', prevCls = frame?.classList.contains('is-empty-stage');
                      frame?.classList.remove('is-empty-stage');
                      if (img) img.hidden = true;
                      if (vid) { vid.hidden = false; vid.style.width = '640px'; }
                      const vidModeMatchesEmpty = frame ? frame.matches(':has(#stage-image[hidden]):has(#stage-video[hidden])') : true;
                      const vidModeWidth = frame ? frame.getBoundingClientRect().width : 0;
                      if (vid) { vid.style.width = prevVidW; vid.hidden = true; }
                      const emptyModeMatches = frame ? frame.matches(':has(#stage-image[hidden]):has(#stage-video[hidden])') : false;
                      const emptyModeHeight = frame ? frame.getBoundingClientRect().height : 0;
                      if (img) img.hidden = prevImgH;
                      if (vid) vid.hidden = prevVidH;
                      if (prevCls) frame?.classList.add('is-empty-stage');
                      return { vidModeMatchesEmpty, vidModeWidth, emptyModeMatches, emptyModeHeight };
                    }"""
                )
                self.assertFalse(layout_check["vidModeMatchesEmpty"], "Video-visible stage must not match empty-stage rule")
                self.assertGreater(layout_check["vidModeWidth"], 500, f"Landscape video frame shrunk to empty-stage box: {layout_check}")
                self.assertTrue(layout_check["emptyModeMatches"])
                self.assertGreater(layout_check["emptyModeHeight"], 100)
            finally:
                if ctx is not None:
                    ctx.close()
                browser.close()

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")

    def test_round2_p5_regressions(self) -> None:
        """Round 2 regression suite for r2_pkg05_web_site_docs CSS & JS fixes."""
        import time as _r2_time

        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []
        expect_mock_err = {"flag": False}

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = None
            try:
                ctx = browser.new_context(viewport={"width": 1280, "height": 860}, color_scheme="light")
                page = ctx.new_page()
                page.on(
                    "console",
                    lambda m: console_errors.append(m.text)
                    if m.type == "error" and not (expect_mock_err["flag"] and "status of 500" in m.text)
                    else None,
                )
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on(
                    "response",
                    lambda r: failed_reqs.append(f"{r.status} {r.url}")
                    if r.status >= 400 and not (expect_mock_err["flag"] and r.status == 500)
                    else None,
                )
                page.goto(self.url, wait_until="networkidle")
                page.wait_for_function("() => state.bootReady === true", timeout=8000)

                # R2-096: Active popover option icons use --brand-yellow (#f2cf5b -> rgb(242, 207, 91)) in light mode
                r2_096 = page.evaluate(
                    """() => {
                      applyScheme('light', false, { broadcast: false });
                      const cIcon = document.querySelector('#creation-type-list .popover-option.active .ph');
                      const mIcon = document.querySelector('#mode-list .popover-option.active .ph');
                      return {
                        creationColor: cIcon ? getComputedStyle(cIcon).color : '',
                        modeColor: mIcon ? getComputedStyle(mIcon).color : '',
                      };
                    }"""
                )
                self.assertEqual(r2_096["creationColor"], "rgb(242, 207, 91)", r2_096)
                self.assertEqual(r2_096["modeColor"], "rgb(242, 207, 91)", r2_096)

                # R2-098: Custom character preview placeholder text & spinner stay legible on white box in dark mode
                r2_098 = page.evaluate(
                    """() => {
                      applyScheme('dark', false, { broadcast: false });
                      const dlg = document.querySelector('#custom-char-dialog');
                      openDialogModal(dlg);
                      setCustomCharStep(2);
                      const ph = document.querySelector('#cc-preview-placeholder');
                      if (ph) ph.hidden = false;
                      const sp = ph?.querySelector('.spinner-sm');
                      const res = {
                        textColor: ph ? getComputedStyle(ph).color : '',
                        spinnerTop: sp ? getComputedStyle(sp).borderTopColor : '',
                        spinnerTrack: sp ? getComputedStyle(sp).borderBottomColor : '',
                      };
                      dlg.close();
                      applyScheme('light', false, { broadcast: false });
                      return res;
                    }"""
                )
                self.assertEqual(r2_098["textColor"], "rgb(92, 102, 119)", r2_098)
                self.assertEqual(r2_098["spinnerTop"], "rgb(140, 98, 0)", r2_098)
                self.assertEqual(r2_098["spinnerTrack"], "rgba(15, 23, 42, 0.46)", r2_098)

                # R2-097: Settings LoRA row actions stay unclipped at 360px narrow viewport
                page.set_viewport_size({"width": 360, "height": 760})
                page.locator("#open-settings-btn").click()
                page.wait_for_function("() => document.querySelector('#settings-dialog')?.open", timeout=5000)
                page.evaluate("() => switchSettingsTab('engine')")
                page.wait_for_timeout(80)
                r2_097 = page.evaluate(
                    """() => {
                      const actions = document.querySelector('#setting-lora-badge')?.closest('.settings-row-actions');
                      const card = actions?.closest('.settings-card-group');
                      if (!actions || !card) return null;
                      const cardRect = card.getBoundingClientRect();
                      const children = [...actions.children].filter((el) => !el.hidden && getComputedStyle(el).display !== 'none');
                      const maxChildRight = Math.max(...children.map((el) => el.getBoundingClientRect().right));
                      return { cardRight: cardRect.right, maxChildRight, actionsRight: actions.getBoundingClientRect().right };
                    }"""
                )
                self.assertIsNotNone(r2_097)
                self.assertLessEqual(r2_097["maxChildRight"], r2_097["cardRight"] + 1.5, r2_097)
                page.set_viewport_size({"width": 1280, "height": 860})

                # R2-106: Pressing Escape in non-empty #settings-search clears search without closing dialog
                search_loc = page.locator("#settings-search")
                search_loc.fill("引擎")
                search_loc.focus()
                page.keyboard.press("Escape")
                page.wait_for_timeout(60)
                self.assertTrue(page.evaluate("() => Boolean(document.querySelector('#settings-dialog')?.open)"))
                self.assertEqual(search_loc.input_value(), "")

                # R2-112: _localJoinEndpointPreview normalizes trailing dot on Google Gemini host
                r2_112 = page.evaluate(
                    """() => _localJoinEndpointPreview(
                      'https://generativelanguage.googleapis.com./v1beta',
                      '/v1/images/generations',
                      { protocol: 'openai_generations' }
                    )"""
                )
                self.assertEqual(r2_112, "https://generativelanguage.googleapis.com./v1beta/openai/images/generations")

                # R2-113: fetchCloudModelList expands parent <details> and sets aria-invalid on invalid headers
                r2_113 = page.evaluate(
                    """async () => {
                      const urlIn = document.querySelector('#cloud-url-input');
                      const hdrIn = document.querySelector('#cloud-custom-headers-input');
                      const det = hdrIn.closest('details');
                      const prevUrl = urlIn.value;
                      urlIn.value = 'https://api.openai.com/v1';
                      hdrIn.value = '{bad-json';
                      hdrIn.removeAttribute('aria-invalid');
                      det.open = false;
                      await fetchCloudModelList('image');
                      const out = { detOpen: det.open, ariaInvalid: hdrIn.getAttribute('aria-invalid') };
                      hdrIn.value = '';
                      hdrIn.removeAttribute('aria-invalid');
                      det.open = false;
                      urlIn.value = prevUrl;
                      return out;
                    }"""
                )
                self.assertTrue(r2_113["detOpen"])
                self.assertEqual(r2_113["ariaInvalid"], "true")

                # R2-114: fetchCloudModelList('video') includes video_model in POST payload
                vid_list_payloads: list[dict] = []

                def _mock_list_models(route):
                    vid_list_payloads.append(json.loads(route.request.post_data or "{}"))
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"ok": True, "supported": True, "models": ["veo-3.0-generate-preview"], "model_buckets": {"video": ["veo-3.0-generate-preview"]}}),
                    )

                page.route("**/api/setup/list-models", _mock_list_models)
                try:
                    page.evaluate(
                        """async () => {
                          const prov = document.querySelector('#video-provider-select');
                          const urlIn = document.querySelector('#video-url-input');
                          const modelSel = document.querySelector('#video-model-select');
                          const customIn = document.querySelector('#video-custom-model-input');
                          prov.value = 'openai_video';
                          syncVideoSettingsProviderControls({ keepBase: false, keepModel: false });
                          urlIn.value = 'https://relay.example.com/v1';
                          modelSel.value = '__custom__';
                          customIn.hidden = false;
                          customIn.value = 'veo-3.0-generate-preview';
                          await fetchCloudModelList('video');
                        }"""
                    )
                finally:
                    page.unroute("**/api/setup/list-models", _mock_list_models)
                self.assertEqual(len(vid_list_payloads), 1)
                self.assertEqual(vid_list_payloads[0].get("video_model"), "veo-3.0-generate-preview")

                # R2-115: Discarding video model edit resets cleanly when serverSettings.video_model is empty
                r2_115 = page.evaluate(
                    """() => {
                      const prev = serverSettings.video_model;
                      serverSettings.video_model = '';
                      hydrateVideoSettingsInputs();
                      const sel = document.querySelector('#video-model-select');
                      const altOpt = [...sel.options].find((o) => o.value && o.value !== sel.value && o.value !== '__custom__');
                      if (altOpt) sel.value = altOpt.value;
                      const dirtyBefore = isSettingsDirty('video');
                      hydrateVideoSettingsInputs();
                      const dirtyAfter = isSettingsDirty('video');
                      serverSettings.video_model = prev;
                      hydrateVideoSettingsInputs();
                      return { dirtyBefore, dirtyAfter };
                    }"""
                )
                self.assertTrue(r2_115["dirtyBefore"])
                self.assertFalse(r2_115["dirtyAfter"])

                # R2-121 & R2-122: Changing cloud URL clears fetched models/datalist; toggling pool mode re-renders key manager
                r2_121_122 = page.evaluate(
                    """() => {
                      state.lastFetchedCloudModels = ['gpt-image-1'];
                      const dl = document.querySelector('#cloud-models-datalist');
                      if (dl) { dl.innerHTML = '<option value="gpt-image-1"></option>'; }
                      const urlIn = document.querySelector('#cloud-url-input');
                      const prevUrl = urlIn.value;
                      urlIn.value = 'https://other-host.example.com/v1';
                      urlIn.dispatchEvent(new Event('input', { bubbles: true }));
                      const clearedLen = state.lastFetchedCloudModels.length;
                      const clearedOpts = dl ? dl.children.length : -1;
                      urlIn.value = prevUrl;

                      const keyIn = document.querySelector('#cloud-key-input');
                      const poolSel = document.querySelector('#cloud-key-pool-mode-select');
                      const kmPanel = document.querySelector('#cloud-key-manager-panel');
                      keyIn.value = 'sk-aaa,sk-bbb';
                      poolSel.value = 'client_rotate';
                      kmPanel.hidden = false;
                      renderKeyManagerPanel('image');
                      const rowsBefore = kmPanel.querySelectorAll('.key-manager-row').length;
                      poolSel.value = 'raw_passthrough';
                      poolSel.dispatchEvent(new Event('change', { bubbles: true }));
                      const rowsAfter = kmPanel.querySelectorAll('.key-manager-row').length;
                      keyIn.value = '';
                      poolSel.value = 'client_rotate';
                      kmPanel.hidden = true;
                      return { clearedLen, clearedOpts, rowsBefore, rowsAfter };
                    }"""
                )
                self.assertEqual(r2_121_122["clearedLen"], 0)
                self.assertEqual(r2_121_122["clearedOpts"], 0)
                self.assertGreaterEqual(r2_121_122["rowsBefore"], 2)
                self.assertEqual(r2_121_122["rowsAfter"], 1)

                # R2-104/105: Input-only keys not written to serverSettings; failing putServerSettingsSequenced does not block earlier persistSettingPatch rollback
                expect_mock_err["flag"] = True
                held_puts: list[tuple[object, dict]] = []

                def _mock_put_settings(route):
                    if route.request.method == "PUT":
                        body = json.loads(route.request.post_data or "{}")
                        if "local_qil_path" in body:
                            route.fulfill(
                                status=200,
                                content_type="application/json",
                                body=json.dumps({**server_snap, "saved_local_qil_path": body["local_qil_path"]}),
                            )
                            return
                        held_puts.append((route, body))
                        return
                    route.continue_()

                server_snap = page.evaluate("() => ({ ...serverSettings })")
                page.route("**/api/settings", _mock_put_settings)
                try:
                    no_input_leak = page.evaluate(
                        """async () => {
                          const prevLocalQil = serverSettings.local_qil_path;
                          const p = persistSettingPatch({ local_qil_path: 'C:\\\\fake\\\\qil.exe', clear_cloud_api_key: true });
                          const mutatedDuring = serverSettings.local_qil_path !== prevLocalQil;
                          const clearKeyDuring = Object.prototype.hasOwnProperty.call(serverSettings, 'clear_cloud_api_key');
                          await p;
                          const clearKeyAfter = Object.prototype.hasOwnProperty.call(serverSettings, 'clear_cloud_api_key');
                          const savedVal = serverSettings.saved_local_qil_path;
                          return { mutatedDuring, clearKeyDuring, clearKeyAfter, savedVal };
                        }"""
                    )
                    self.assertFalse(no_input_leak["mutatedDuring"])
                    self.assertFalse(no_input_leak["clearKeyDuring"])
                    self.assertFalse(no_input_leak["clearKeyAfter"])
                    self.assertEqual(no_input_leak["savedVal"], r"C:\fake\qil.exe")

                    page.evaluate(
                        """() => {
                          serverSettings.keep_versions = true;
                          window._r2Rb = false;
                          window._r2P1 = persistSettingPatch({ keep_versions: false }, () => { window._r2Rb = true; });
                          window._r2P2 = putServerSettingsSequenced({ keep_versions: false }).catch(() => 'failed');
                        }"""
                    )
                    dl_ts = _r2_time.monotonic() + 5.0
                    while len(held_puts) < 2 and _r2_time.monotonic() < dl_ts:
                        page.wait_for_timeout(20)
                    self.assertEqual(len(held_puts), 2)
                    # Fail seq=2 (putServerSettingsSequenced) first, then fail seq=1 (persistSettingPatch)
                    held_puts[1][0].fulfill(status=500, content_type="application/json", body='{"error":"seq2 fail"}')
                    page.evaluate("() => window._r2P2")
                    held_puts[0][0].fulfill(status=500, content_type="application/json", body='{"error":"seq1 fail"}')
                    page.evaluate("() => window._r2P1")
                    rb_res = page.evaluate("() => ({ keep: serverSettings.keep_versions, rb: window._r2Rb })")
                finally:
                    for r, _ in held_puts:
                        try:
                            r.continue_()
                        except Exception:
                            pass
                    page.unroute("**/api/settings", _mock_put_settings)
                    expect_mock_err["flag"] = False
                self.assertTrue(rb_res["keep"], "Failed putServerSettingsSequenced prevented rollback of earlier persistSettingPatch")
                self.assertTrue(rb_res["rb"])
                page.evaluate("(orig) => { serverSettings = { ...orig }; hydrateEngineInputsFromSettings(); hydrateVideoSettingsInputs(); }", server_snap)

                # Close settings dialog cleanly
                page.locator("#close-settings-btn").click()
                page.wait_for_function("() => !document.querySelector('#settings-dialog')?.open", timeout=5000)

                # R2-110 & R2-116: Compact clip selects not pinned to 158px & ultra-short video clip start step + error bound
                page.route(
                    "**/data/outputs/fake_r2.mp4*",
                    lambda r: r.fulfill(status=200, content_type="video/mp4", body=b""),
                )
                r2_110_116 = page.evaluate(
                    """async () => {
                      const s = sessions.find((x) => x.id === 's_rainy');
                      const fakeVid = {
                        id: 'w_r2_ultrashort',
                        mediaType: 'video',
                        video: 'data/outputs/fake_r2.mp4',
                        poster: 'assets/showcase/rainy_store_naiwa.png',
                        durationSec: 0.04,
                        charName: '大奶蛙',
                        worldName: '测试',
                      };
                      const prevFfmpeg = environment?.ffmpeg_found;
                      if (environment) environment.ffmpeg_found = true;
                      s.runs[0].items.push(fakeVid);
                      openWorkDetail(fakeVid.id);
                      const wSel = document.querySelector('#clip-width-select');
                      const fSel = document.querySelector('#clip-fps-select');
                      const startIn = document.querySelector('#clip-start-input');
                      const endIn = document.querySelector('#clip-end-input');
                      const wWidth = wSel ? wSel.getBoundingClientRect().width : 999;
                      const fWidth = fSel ? fSel.getBoundingClientRect().width : 999;
                      const startStep = startIn?.step || '';
                      startIn.value = '0';
                      endIn.value = '0.5';
                      await clipWorkToGif(fakeVid.id);
                      const errText = document.querySelector('#clip-gif-inline-error')?.textContent || '';
                      const dVid = document.querySelector('#work-detail-video');
                      if (dVid) { dVid.removeAttribute('src'); dVid.load(); }
                      document.querySelector('#work-detail-dialog')?.close();
                      s.runs[0].items.pop();
                      if (environment) environment.ffmpeg_found = prevFfmpeg;
                      return { wWidth, fWidth, startStep, errText };
                    }"""
                )
                self.assertLess(r2_110_116["wWidth"], 158, r2_110_116)
                self.assertLess(r2_110_116["fWidth"], 158, r2_110_116)
                self.assertEqual(r2_110_116["startStep"], "0.05", r2_110_116)
                self.assertIn("0–0.05", r2_110_116["errText"], r2_110_116)

                # R2-111: getWorkDisplayUrl & getWorkDownloadInfo skip invalid captionedImage and fall back to valid image
                r2_111 = page.evaluate(
                    """() => ({
                      disp: getWorkDisplayUrl({ captionedImage: 'data/captioned/bad.svg', image: 'data/outputs/ok.png' }),
                      dl: getWorkDownloadInfo({ id: 'w1', captionedImage: 'data/captioned/bad.svg', image: 'data/outputs/ok.png' }),
                    })"""
                )
                self.assertEqual(r2_111["disp"], "data/outputs/ok.png")
                self.assertEqual(r2_111["dl"]["href"], "data/outputs/ok.png")
                self.assertEqual(r2_111["dl"]["label"], "下载原图")

                # R2-120: switchView / switchSettingsTab reject Object.prototype keys
                r2_120 = page.evaluate(
                    """() => {
                      switchView('toString');
                      const v = state.view;
                      switchSettingsTab('constructor');
                      const t = state.activeSettingsTab;
                      return { v, t };
                    }"""
                )
                self.assertEqual(r2_120["v"], "studio")
                self.assertEqual(r2_120["t"], "general")

                # R2-101: Unapplied newer sessions sync seq does NOT supersede an earlier terminal seq
                r2_101 = page.evaluate(
                    """() => {
                      const s1 = nextSessionsSyncSeq();
                      const s2 = nextSessionsSyncSeq(); // e.g. visibilitychange fails -> never marked applied
                      const supBefore = isSessionsSyncSuperseded(s1);
                      markSessionsSyncApplied(s2);
                      const supAfter = isSessionsSyncSuperseded(s1);
                      return { supBefore, supAfter };
                    }"""
                )
                self.assertFalse(r2_101["supBefore"])
                self.assertTrue(r2_101["supAfter"])
            finally:
                if ctx is not None:
                    ctx.close()
                browser.close()

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")

    def test_round3_p4_regressions(self) -> None:
        """Round 3 regression suite for r3_pkg04_web_site_docs (R3-001, R3-062..R3-067, R3-069..R3-071)."""
        import time as _r3_time

        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []
        expect_mock_err = {"flag": False}

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = None
            try:
                ctx = browser.new_context(viewport={"width": 1280, "height": 860}, color_scheme="light")
                page = ctx.new_page()
                page.on(
                    "console",
                    lambda m: console_errors.append(m.text)
                    if m.type == "error" and not (expect_mock_err["flag"] and "status of 500" in m.text)
                    else None,
                )
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on(
                    "response",
                    lambda r: failed_reqs.append(f"{r.status} {r.url}")
                    if r.status >= 400 and not (expect_mock_err["flag"] and r.status == 500)
                    else None,
                )
                page.goto(self.url, wait_until="networkidle")
                page.wait_for_function("() => state.bootReady === true", timeout=8000)

                # R3-001: interrupted video job is NOT running and _handleVideoJobTerminal renders error card & cross-session toast
                r3_001 = page.evaluate(
                    """async () => {
                      const interruptedRunning = isJobRunningStatus({ id: 'vj_int', status: 'interrupted' });
                      const origSid = state.activeSessionId;
                      state.activeSessionId = 's_rainy';
                      const fakeJob = {
                        id: 'vj_int_1',
                        jobType: 'video',
                        sessionId: 's_rainy',
                        runId: 'r_int_1',
                        status: 'running',
                        createdAt: Date.now() / 1000,
                      };
                      trackVideoJob(fakeJob, Date.now());
                      const myEpoch = (videoPollEpochs.get(fakeJob.id) || 0) + 1;
                      videoPollEpochs.set(fakeJob.id, myEpoch);
                      await _handleVideoJobTerminal({
                        ...fakeJob,
                        status: 'interrupted',
                        error: '视频接口地址已变更，暂停恢复',
                        errorCategory: 'config',
                      }, myEpoch);
                      const errObj = getSessionError('s_rainy');
                      const cardHidden = Boolean(document.querySelector('#studio-error-card')?.hidden);
                      const cardText = document.querySelector('#studio-error-card')?.textContent || '';
                      const stillTracked = state.activeVideoJobs.has(fakeJob.id);
                      const longRunning = hasAnyLongRunningTask();

                      // Also verify cross-session interrupted job shows toast with "去查看"
                      const otherSess = sessions.find((s) => s.id !== 's_rainy');
                      state.activeSessionId = otherSess ? otherSess.id : origSid;
                      const fakeJob2 = { ...fakeJob, id: 'vj_int_2' };
                      trackVideoJob(fakeJob2, Date.now());
                      const myEpoch2 = (videoPollEpochs.get(fakeJob2.id) || 0) + 1;
                      videoPollEpochs.set(fakeJob2.id, myEpoch2);
                      await _handleVideoJobTerminal({
                        ...fakeJob2,
                        status: 'interrupted',
                        error: '视频接口密钥变更，请重试恢复',
                        errorCategory: 'config',
                      }, myEpoch2);
                      const toastText = document.querySelector('#app-toast')?.textContent || '';
                      const toastAction = document.querySelector('#app-toast')?.textContent?.includes('去查看') ? '去查看' : '';

                      setSessionError('s_rainy', null);
                      renderErrorDiagnosticCard();
                      state.activeSessionId = origSid;
                      return { interruptedRunning, errObj, cardHidden, cardText, toastText, toastAction, stillTracked, longRunning };
                    }"""
                )
                self.assertFalse(r3_001["interruptedRunning"])
                self.assertFalse(r3_001["stillTracked"])
                self.assertFalse(r3_001["longRunning"])
                self.assertEqual(r3_001["errObj"]["category"], "config")
                self.assertIn("视频接口地址已变更", r3_001["errObj"]["message"])
                self.assertFalse(r3_001["cardHidden"])
                self.assertIn("视频接口地址已变更", r3_001["cardText"])
                self.assertIn("视频接口密钥变更", r3_001["toastText"])
                self.assertEqual(r3_001["toastAction"], "去查看")

                # R3-062, R3-065, R3-066: Video dialog geometry on 390px, 480px, 560px, 720px viewports
                page.locator("#blank-t2v-btn").click()
                page.wait_for_function("() => document.querySelector('#video-gen-dialog')?.open === true", timeout=5000)
                for vw in (720, 560, 480, 390):
                    page.set_viewport_size({"width": vw, "height": 840})
                    page.wait_for_timeout(50)
                    geom = page.evaluate(
                        """() => {
                          const dlg = document.querySelector('#video-gen-dialog');
                          const prov = document.querySelector('#vgen-provider-select');
                          const model = document.querySelector('#vgen-model-select');
                          const provField = prov.closest('.vgen-field');
                          const modelField = model.closest('.vgen-field');
                          const warnBox = document.querySelector('#vgen-domain-warn');
                          const warnText = document.querySelector('#vgen-domain-warn-text');
                          const warnBtn = document.querySelector('#vgen-warn-open-settings-btn');
                          const seg = document.querySelector('#vgen-mode-seg');
                          const prevHidden = warnBox.hidden;
                          const prevTxt = warnText.textContent;
                          warnText.textContent = '当前视频模型需要配置专属接口地址（例如阿里云百炼或专属代理域名），否则无法正常发起视频任务。';
                          warnBox.hidden = false;
                          const dlgR = dlg.getBoundingClientRect();
                          const provR = prov.getBoundingClientRect();
                          const modelR = model.getBoundingClientRect();
                          const btnR = warnBtn.getBoundingClientRect();
                          const segCs = getComputedStyle(seg);
                          const res = {
                            dlgSw: dlg.scrollWidth,
                            dlgCw: dlg.clientWidth,
                            provFieldSw: provField.scrollWidth,
                            provFieldCw: provField.clientWidth,
                            modelFieldSw: modelField.scrollWidth,
                            modelFieldCw: modelField.clientWidth,
                            provRight: provR.right,
                            modelLeft: modelR.left,
                            modelRight: modelR.right,
                            dlgRight: dlgR.right,
                            btnHeight: btnR.height,
                            btnWidth: btnR.width,
                            btnRight: btnR.right,
                            segRadius: segCs.borderTopLeftRadius,
                            pickerIconW: getComputedStyle(prov, '::picker-icon').width,
                          };
                          warnBox.hidden = prevHidden;
                          warnText.textContent = prevTxt;
                          return res;
                        }"""
                    )
                    self.assertLessEqual(geom["dlgSw"], geom["dlgCw"] + 1, f"vw={vw}: {geom}")
                    self.assertLessEqual(geom["provFieldSw"], geom["provFieldCw"] + 1, f"vw={vw}: {geom}")
                    self.assertLessEqual(geom["modelFieldSw"], geom["modelFieldCw"] + 1, f"vw={vw}: {geom}")
                    self.assertLessEqual(geom["provRight"], geom["modelLeft"] + 1, f"vw={vw}: {geom}")
                    self.assertLessEqual(geom["modelRight"], geom["dlgRight"] + 1, f"vw={vw}: {geom}")
                    self.assertLess(geom["btnHeight"], 42, f"warn btn collapsed vertically at vw={vw}: {geom}")
                    self.assertGreater(geom["btnWidth"], 60, f"warn btn too narrow at vw={vw}: {geom}")
                    self.assertLessEqual(geom["btnRight"], geom["dlgRight"] + 1, f"vw={vw}: {geom}")
                    self.assertEqual(geom["segRadius"], "16px", f"mini-seg-4 pill radius not overridden at vw={vw}: {geom}")

                page.locator('#video-gen-dialog [data-close-dialog="video-gen-dialog"]').first.click()
                page.wait_for_function("() => !document.querySelector('#video-gen-dialog')?.open", timeout=5000)
                page.set_viewport_size({"width": 1280, "height": 860})

                # R3-063: startBlankCreation does NOT supersede terminal refresh, and superseded terminal refresh preserves optimistic run + resyncs
                held_sess_routes: list[object] = []
                sess_call_idx = {"n": 0}

                def _intercept_r3_063_sessions(route):
                    if route.request.method == "GET":
                        sess_call_idx["n"] += 1
                        if sess_call_idx["n"] == 1:
                            held_sess_routes.append(route)
                            return
                    route.continue_()

                page.route("**/api/sessions", _intercept_r3_063_sessions)
                try:
                    page.evaluate(
                        """() => {
                          const job = {
                            id: 'j_r3_063_img',
                            sessionId: 's_rainy',
                            runId: 'r_r3_063_done',
                            channel: 'local_qwen',
                            status: 'running',
                            totalCount: 1,
                            completedCount: 1,
                            createdAt: Date.now() / 1000,
                          };
                          trackImageJob(job, Date.now());
                          ensureOptimisticRunInSession(job, { kind: 'single', focus: true });
                          window._r3_063_termP = _handleImageJobTerminal({ ...job, status: 'completed' }, 1);
                        }"""
                    )
                    dl = _r3_time.monotonic() + 5.0
                    while len(held_sess_routes) < 1 and _r3_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    self.assertEqual(len(held_sess_routes), 1)
                    # Click + 新创作 while terminal GET /api/sessions is in flight
                    new_sid = page.evaluate("async () => { await startBlankCreation(); return state.activeSessionId; }")
                    self.assertTrue(new_sid)
                    # Release held terminal GET /api/sessions with a snapshot predating new_sid but containing completed run
                    snap_with_done = page.evaluate(
                        """(skipId) => sessions
                          .filter((s) => s.id !== skipId)
                          .map((s) => s.id === 's_rainy' ? {
                            ...s,
                            runs: [
                              ...(s.runs || []).filter((r) => !r._optimistic),
                              { id: 'r_r3_063_done', kind: 'single', items: [{ id: 'w_r3_063_done', image: 'assets/showcase/rainy_store_naiwa.png' }], createdAt: 9999999999 },
                            ],
                          } : s)""",
                        new_sid,
                    )
                    held_sess_routes[0].fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"sessions": snap_with_done}),
                    )
                    r3_063_a = page.evaluate(
                        """async (nsid) => {
                          await window._r3_063_termP;
                          const sRainy = sessions.find((s) => s.id === 's_rainy');
                          const hasDoneRun = Boolean(sRainy?.runs?.some((r) => r.id === 'r_r3_063_done' && (r.items || []).length === 1));
                          const hasNewSess = sessions.some((s) => s.id === nsid);
                          const toastText = document.querySelector('#app-toast')?.textContent || '';
                          return { hasDoneRun, hasNewSess, activeSid: state.activeSessionId, toastText };
                        }""",
                        new_sid,
                    )
                    self.assertTrue(r3_063_a["hasDoneRun"], r3_063_a)
                    self.assertTrue(r3_063_a["hasNewSess"], r3_063_a)
                    self.assertEqual(r3_063_a["activeSid"], new_sid, r3_063_a)
                    self.assertNotIn("列表刷新失败", r3_063_a["toastText"])
                finally:
                    for rt in held_sess_routes:
                        try:
                            rt.continue_()
                        except Exception:
                            pass
                    page.unroute("**/api/sessions", _intercept_r3_063_sessions)

                # R3-063 part (b): If terminal GET /api/sessions IS genuinely superseded, keep optimistic run & schedule follow-up refresh without false error toast
                held_sup: list[object] = []
                follow_seen = {"n": 0}

                def _intercept_superseded_term(route):
                    if route.request.method == "GET":
                        if len(held_sup) == 0:
                            held_sup.append(route)
                            return
                        follow_seen["n"] += 1
                    route.continue_()

                page.route("**/api/sessions", _intercept_superseded_term)
                try:
                    page.evaluate(
                        """() => {
                          state.activeSessionId = 's_rainy';
                          const job = {
                            id: 'j_r3_063_sup',
                            sessionId: 's_rainy',
                            runId: 'r_r3_063_sup',
                            channel: 'local_qwen',
                            status: 'running',
                            totalCount: 1,
                            completedCount: 1,
                            createdAt: Date.now() / 1000,
                          };
                          trackImageJob(job, Date.now());
                          ensureOptimisticRunInSession(job, { kind: 'single', focus: true });
                          window._r3_063_supP = _handleImageJobTerminal({ ...job, status: 'completed' }, 1);
                        }"""
                    )
                    dl = _r3_time.monotonic() + 5.0
                    while len(held_sup) < 1 and _r3_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    self.assertEqual(len(held_sup), 1)
                    # Supersede termSessionsSeq while GET /api/sessions is in flight
                    page.evaluate("() => { const s = nextSessionsSyncSeq(); markSessionsSyncApplied(s); }")
                    held_sup[0].fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"sessions": page.evaluate("() => sessions")}),
                    )
                    r3_063_b = page.evaluate(
                        """async () => {
                          await window._r3_063_supP;
                          return {
                            toastText: document.querySelector('#app-toast')?.textContent || '',
                          };
                        }"""
                    )
                    dl = _r3_time.monotonic() + 5.0
                    while follow_seen["n"] < 1 and _r3_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    self.assertGreaterEqual(follow_seen["n"], 1, "Superseded terminal refresh did not schedule follow-up GET /api/sessions")
                    self.assertNotIn("列表刷新失败", r3_063_b["toastText"])
                finally:
                    for rt in held_sup:
                        try:
                            rt.continue_()
                        except Exception:
                            pass
                    page.unroute("**/api/sessions", _intercept_superseded_term)

                # R3-067: deleteWorkItem mints seq BEFORE await; superseded delete does not overwrite newer sessions & triggers follow-up refresh
                held_del: list[object] = []
                del_follow_seen = {"n": 0}

                def _hold_del_work(route):
                    if route.request.method == "DELETE":
                        held_del.append(route)
                        return
                    route.continue_()

                def _count_del_follow(route):
                    if route.request.method == "GET":
                        del_follow_seen["n"] += 1
                    route.continue_()

                page.route("**/api/works/w_fake_r3_067*", _hold_del_work)
                page.route("**/api/sessions", _count_del_follow)
                try:
                    page.evaluate("() => { window._r3_067_delP = deleteWorkItem('w_fake_r3_067'); }")
                    dl = _r3_time.monotonic() + 5.0
                    while len(held_del) < 1 and _r3_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    self.assertEqual(len(held_del), 1)
                    # Simulate newer sync landing while DELETE is in flight
                    page.evaluate(
                        """() => {
                          const newer = nextSessionsSyncSeq();
                          markSessionsSyncApplied(newer);
                          window._r3_067_markerBefore = sessions.map((s) => s.id);
                        }"""
                    )
                    # Stale DELETE response tries to return an empty sessions array
                    held_del[0].fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"deleted": True, "sessions": []}),
                    )
                    r3_067 = page.evaluate(
                        """async () => {
                          await window._r3_067_delP;
                          return {
                            notWiped: sessions.length > 0,
                            deletedMarked: state.deletedWorkIds.has('w_fake_r3_067'),
                          };
                        }"""
                    )
                    dl = _r3_time.monotonic() + 5.0
                    while del_follow_seen["n"] < 1 and _r3_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    self.assertTrue(r3_067["notWiped"], "Superseded DELETE response overwrote newer sessions")
                    self.assertTrue(r3_067["deletedMarked"])
                    self.assertGreaterEqual(del_follow_seen["n"], 1, "Superseded DELETE did not trigger follow-up refresh")
                finally:
                    for rt in held_del:
                        try:
                            rt.continue_()
                        except Exception:
                            pass
                    page.unroute("**/api/works/w_fake_r3_067*", _hold_del_work)
                    page.unroute("**/api/sessions", _count_del_follow)

                # R3-069: #works-batch-delete-btn does NOT clobber switched session B's draft when titles differ
                held_batch: list[object] = []

                def _hold_batch_del(route):
                    held_batch.append(route)

                page.route("**/api/works/batch-delete", _hold_batch_del)
                try:
                    page.evaluate(
                        """() => {
                          const sRainy = sessions.find((s) => s.id === 's_rainy');
                          const other = sessions.find((s) => s.id !== 's_rainy');
                          state.activeSessionId = sRainy.id;
                          loadSessionIntoState(sRainy);
                          const realWork = getFilteredWorks()[0];
                          window._r3_069_workId = realWork.id;
                          state.worksSelectedIds = new Set([realWork.id]);
                          window._origConfirmR3 = window.confirm;
                          window.confirm = () => true;
                          window._r3_069_otherId = other.id;
                          document.querySelector('#works-batch-delete-btn').click();
                        }"""
                    )
                    dl = _r3_time.monotonic() + 5.0
                    while len(held_batch) < 1 and _r3_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    self.assertEqual(len(held_batch), 1)
                    # Switch to session B and edit its composer prompt while batch delete is in flight
                    page.evaluate(
                        """() => {
                          const other = sessions.find((s) => s.id === window._r3_069_otherId);
                          state.activeSessionId = other.id;
                          loadSessionIntoState(other);
                          const inp = document.querySelector('#scene-input');
                          inp.value = '保留中的新会话草稿文本_R3_069';
                          state.scene = inp.value;
                        }"""
                    )
                    held_batch[0].fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"deleted": 1, "sessions": page.evaluate("() => sessions")}),
                    )
                    page.wait_for_function("() => !document.querySelector('#works-batch-delete-btn')?.disabled", timeout=5000)
                    r3_069 = page.evaluate(
                        """() => {
                          window.confirm = window._origConfirmR3;
                          if (window._r3_069_workId) state.deletedWorkIds.delete(window._r3_069_workId);
                          return {
                            activeSid: state.activeSessionId,
                            otherId: window._r3_069_otherId,
                            sceneVal: document.querySelector('#scene-input')?.value || '',
                          };
                        }"""
                    )
                    self.assertEqual(r3_069["activeSid"], r3_069["otherId"])
                    self.assertEqual(r3_069["sceneVal"], "保留中的新会话草稿文本_R3_069")
                finally:
                    for rt in held_batch:
                        try:
                            rt.continue_()
                        except Exception:
                            pass
                    page.unroute("**/api/works/batch-delete", _hold_batch_del)

                # R3-070: #work-detail-delete-btn does NOT close lightbox if user stepped to another work during delete
                held_detail_del: list[object] = []

                def _hold_detail_del(route):
                    if route.request.method == "DELETE":
                        held_detail_del.append(route)
                        return
                    route.continue_()

                page.route("**/api/works/w_detail_a*", _hold_detail_del)
                try:
                    page.evaluate(
                        """() => {
                          const s = sessions.find((x) => x.id === 's_rainy');
                          const wA = { id: 'w_detail_a', image: 'assets/showcase/rainy_store_naiwa.png', charName: '大奶蛙', worldName: '测试' };
                          const wB = { id: 'w_detail_b', image: 'assets/showcase/rainy_store_naiwa.png', charName: '小奶蛙', worldName: '测试' };
                          s.runs[0].items.push(wA, wB);
                          openWorkDetail('w_detail_a', ['w_detail_a', 'w_detail_b']);
                          document.querySelector('#work-detail-delete-btn').click();
                        }"""
                    )
                    dl = _r3_time.monotonic() + 5.0
                    while len(held_detail_del) < 1 and _r3_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    self.assertEqual(len(held_detail_del), 1)
                    # Step to Work B while Work A delete is in flight
                    page.locator("#work-next-btn").click()
                    page.wait_for_function("() => state.activeDetailWorkId === 'w_detail_b'", timeout=3000)
                    snap_without_a = page.evaluate(
                        """() => sessions.map((s) => ({
                          ...s,
                          runs: (s.runs || []).map((r) => ({
                            ...r,
                            items: (r.items || []).filter((it) => it.id !== 'w_detail_a'),
                          })),
                        }))"""
                    )
                    held_detail_del[0].fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"deleted": True, "sessions": snap_without_a}),
                    )
                    page.wait_for_function("() => !document.querySelector('#work-detail-delete-btn')?.disabled", timeout=5000)
                    r3_070 = page.evaluate(
                        """() => {
                          const dlg = document.querySelector('#work-detail-dialog');
                          const open = Boolean(dlg?.open);
                          const activeId = state.activeDetailWorkId;
                          if (dlg?.open) dlg.close();
                          const s = sessions.find((x) => x.id === 's_rainy');
                          s.runs[0].items = s.runs[0].items.filter((it) => it.id !== 'w_detail_a' && it.id !== 'w_detail_b');
                          return { open, activeId };
                        }"""
                    )
                    self.assertTrue(r3_070["open"], "Lightbox closed even though user stepped to Work B")
                    self.assertEqual(r3_070["activeId"], "w_detail_b")
                finally:
                    for rt in held_detail_del:
                        try:
                            rt.continue_()
                        except Exception:
                            pass
                    page.unroute("**/api/works/w_detail_a*", _hold_detail_del)

                # R3-064 & R3-071: Settings save / folder-pick still sync readiness, clear keys, and show partial-success toast when inspect/probe fails
                expect_mock_err["flag"] = True
                orig_settings = page.evaluate("() => ({ ...serverSettings })")
                orig_env = page.evaluate("() => ({ ...environment })")

                def _fail_inspect(route):
                    route.fulfill(status=500, content_type="application/json", body='{"error":"inspect down"}')

                def _fail_test_engine(route):
                    route.fulfill(status=500, content_type="application/json", body='{"error":"probe down"}')

                def _ok_put_settings(route):
                    if route.request.method == "PUT":
                        body = json.loads(route.request.post_data or "{}")
                        merged = {**orig_settings, **body}
                        if body.get("video_api_key"):
                            merged["video_api_key_set"] = True
                            merged.pop("video_api_key", None)
                        if "ffmpeg_path" in body:
                            merged["saved_ffmpeg_path"] = body["ffmpeg_path"]
                        if "local_sdcpp_models_dir" in body:
                            merged["saved_local_sdcpp_models_dir"] = body["local_sdcpp_models_dir"]
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(merged))
                        return
                    route.continue_()

                page.route("**/api/setup/inspect", _fail_inspect)
                page.route("**/api/setup/test-engine", _fail_test_engine)
                page.route("**/api/settings", _ok_put_settings)
                try:
                    page.locator("#open-settings-btn").click()
                    page.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)

                    # R3-064: Video settings save with ffmpegChanged + failing /api/setup/inspect
                    page.evaluate(
                        """() => {
                          environment.video_configured = false;
                          serverSettings.video_api_key_set = false;
                          serverSettings.saved_ffmpeg_path = '';
                          document.querySelector('#video-provider-select').value = 'openai_video';
                          syncVideoSettingsProviderControls({ keepBase: false, keepModel: false });
                          document.querySelector('#video-url-input').value = 'https://video-relay.example.com/v1';
                          document.querySelector('#video-key-input').value = 'sk-r3-064-secret';
                          document.querySelector('#ffmpeg-path-input').value = 'C:\\\\tools\\\\ffmpeg.exe';
                          document.querySelector('#save-video-settings-btn').click();
                        }"""
                    )
                    page.wait_for_function("() => !document.querySelector('#save-video-settings-btn')?.disabled", timeout=5000)
                    r3_064 = page.evaluate(
                        """() => ({
                          videoConfigured: Boolean(environment?.video_configured),
                          keyInputVal: document.querySelector('#video-key-input')?.value || '',
                          badgeText: document.querySelector('#setting-video-badge')?.textContent || '',
                          toastText: document.querySelector('#app-toast')?.textContent || '',
                        })"""
                    )
                    self.assertTrue(r3_064["videoConfigured"], r3_064)
                    self.assertEqual(r3_064["keyInputVal"], "", r3_064)
                    self.assertEqual(r3_064["badgeText"], "已配置", r3_064)
                    self.assertIn("已保存视频接口配置", r3_064["toastText"])
                    self.assertIn("重新检测失败", r3_064["toastText"])

                    # R3-071 (a): Local engine save with failing /api/setup/inspect
                    page.evaluate("() => { document.querySelector('#save-local-settings-btn').click(); }")
                    page.wait_for_function("() => !document.querySelector('#save-local-settings-btn')?.disabled", timeout=5000)
                    r3_071_a = page.evaluate("() => document.querySelector('#app-toast')?.textContent || ''")
                    self.assertIn("已保存本地引擎设置", r3_071_a)
                    self.assertIn("重新检测失败", r3_071_a)

                    # R3-071 (b): #browse-sdcpp-models-btn with failing /api/setup/test-engine
                    page.evaluate(
                        """() => {
                          window._origPywvR3 = window.pywebview;
                          window.pywebview = { api: { pick_folder: async () => 'D:\\\\fake_sdcpp_models' } };
                          const btn = document.querySelector('#browse-sdcpp-models-btn');
                          btn.hidden = false;
                          btn.click();
                        }"""
                    )
                    page.wait_for_function(
                        "() => (document.querySelector('#app-toast')?.textContent || '').includes('已更新模型权重目录')",
                        timeout=5000,
                    )
                    r3_071_b = page.evaluate(
                        """() => {
                          window.pywebview = window._origPywvR3;
                          return {
                            toastText: document.querySelector('#app-toast')?.textContent || '',
                            val: document.querySelector('#local-sdcpp-models-dir-input')?.value || '',
                          };
                        }"""
                    )
                    self.assertIn("重新检测失败", r3_071_b["toastText"])
                    self.assertEqual(r3_071_b["val"], r"D:\fake_sdcpp_models")
                finally:
                    page.unroute("**/api/setup/inspect", _fail_inspect)
                    page.unroute("**/api/setup/test-engine", _fail_test_engine)
                    page.unroute("**/api/settings", _ok_put_settings)
                    expect_mock_err["flag"] = False
                    page.evaluate(
                        "([s, e]) => { serverSettings = s; environment = e; hydrateEngineInputsFromSettings(); hydrateVideoSettingsInputs(); document.querySelector('#settings-dialog')?.close(); }",
                        [orig_settings, orig_env],
                    )
            finally:
                if ctx is not None:
                    ctx.close()
                browser.close()

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")

    def test_round4_p4_regressions(self) -> None:
        """Round 4 regression suite for r4_pkg04_web_site_docs (R4-014..R4-019, R4-045, R4-046, R4-048)."""
        import time as _r4_time

        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []
        expect_mock_err = {"flag": False}

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = None
            try:
                ctx = browser.new_context(viewport={"width": 1280, "height": 860}, color_scheme="light")
                page = ctx.new_page()
                page.on(
                    "console",
                    lambda m: console_errors.append(m.text)
                    if m.type == "error"
                    and not (expect_mock_err["flag"] and ("status of 400" in m.text or "status of 500" in m.text))
                    else None,
                )
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on(
                    "response",
                    lambda r: failed_reqs.append(f"{r.status} {r.url}")
                    if r.status >= 400 and not (expect_mock_err["flag"] and r.status in (400, 500))
                    else None,
                )
                page.goto(self.url, wait_until="networkidle")
                page.wait_for_function("() => state.bootReady === true", timeout=8000)

                # R4-014: Switching from a playing video run to a multi-image run pauses and resets #stage-video
                page.route(
                    "**/data/r4_014_test.mp4",
                    lambda rt: rt.fulfill(status=200, content_type="video/mp4", body=b""),
                )
                try:
                    r4_014 = page.evaluate(
                        """() => {
                          const s = sessions.find((x) => x.id === 's_rainy');
                          const origRuns = [...(s.runs || [])];
                          const origIdx = s.activeRunIndex;
                          const origSid = state.activeSessionId;
                          s.runs = [
                            {
                              id: 'r_r4_014_vid',
                              kind: 'video',
                              items: [{ id: 'w_r4_014_vid', mediaType: 'video', video: 'data/r4_014_test.mp4' }],
                              createdAt: 1,
                            },
                            {
                              id: 'r_r4_014_multi',
                              kind: 'multi',
                              items: [
                                { id: 'w_r4_014_m1', image: 'assets/showcase/rainy_store_naiwa.png' },
                                { id: 'w_r4_014_m2', image: 'assets/showcase/rainy_store_naiwa.png' },
                              ],
                              createdAt: 2,
                            },
                          ];
                          s.activeRunIndex = 0;
                          state.activeSessionId = s.id;
                          syncStudioUI();
                          const vid = document.querySelector('#stage-video');
                          const beforeHidden = Boolean(vid.hidden);
                          const beforeSrc = vid.getAttribute('src') || '';
                          let pauseCount = 0;
                          let loadCount = 0;
                          const origPause = vid.pause.bind(vid);
                          const origLoad = vid.load.bind(vid);
                          vid.pause = () => { pauseCount += 1; return origPause(); };
                          vid.load = () => { loadCount += 1; return origLoad(); };
                          switchRunInActiveSession(1);
                          const after = {
                            beforeHidden,
                            beforeSrc,
                            pauseCount,
                            loadCount,
                            afterHidden: Boolean(vid.hidden),
                            afterSrc: vid.getAttribute('src'),
                            afterDataSrc: vid.dataset.currentSrc || '',
                            singleCardHidden: Boolean(document.querySelector('#single-artwork-card')?.hidden),
                            batchStageHidden: Boolean(document.querySelector('#batch-artwork-stage')?.hidden),
                          };
                          vid.pause = origPause;
                          vid.load = origLoad;
                          s.runs = origRuns;
                          s.activeRunIndex = origIdx;
                          state.activeSessionId = origSid;
                          syncStudioUI();
                          return after;
                        }"""
                    )
                finally:
                    page.unroute("**/data/r4_014_test.mp4")
                self.assertFalse(r4_014["beforeHidden"], r4_014)
                self.assertTrue(r4_014["beforeSrc"], r4_014)
                self.assertGreaterEqual(r4_014["pauseCount"], 1, r4_014)
                self.assertGreaterEqual(r4_014["loadCount"], 1, r4_014)
                self.assertTrue(r4_014["afterHidden"], r4_014)
                self.assertIsNone(r4_014["afterSrc"], r4_014)
                self.assertEqual(r4_014["afterDataSrc"], "", r4_014)
                self.assertTrue(r4_014["singleCardHidden"], r4_014)
                self.assertFalse(r4_014["batchStageHidden"], r4_014)

                # R4-015: Cloud & Video save handlers keep backup URL input on PUT /api/settings failure and clear only after success
                expect_mock_err["flag"] = True
                orig_settings = page.evaluate("() => ({ ...serverSettings })")
                orig_env = page.evaluate("() => ({ ...environment })")
                put_mode = {"fail": True, "bodies": []}

                def _mock_put_r4_015(route):
                    if route.request.method == "PUT":
                        body = json.loads(route.request.post_data or "{}")
                        put_mode["bodies"].append(body)
                        if put_mode["fail"]:
                            route.fulfill(status=400, content_type="application/json", body='{"error":"模拟参数校验失败"}')
                            return
                        merged = {**orig_settings, **body}
                        if "cloud_api_base" in body and "cloud_backup_base" not in body:
                            merged["cloud_backup_base"] = ""
                        if "video_api_base" in body and "video_backup_base" not in body:
                            merged["video_backup_base"] = ""
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(merged))
                        return
                    route.continue_()

                page.route("**/api/settings", _mock_put_r4_015)
                try:
                    page.locator("#open-settings-btn").click()
                    page.wait_for_function("() => document.querySelector('#settings-dialog')?.open === true", timeout=5000)

                    # Cloud save failure preserves backup input
                    prev_puts = len(put_mode["bodies"])
                    page.evaluate(
                        """() => {
                          serverSettings.cloud_api_base = 'https://old-cloud.example.com/v1';
                          serverSettings.cloud_backup_base = 'https://old-cloud-bak.example.com/v1';
                          hydrateEngineInputsFromSettings();
                          document.querySelector('#cloud-url-input').value = 'https://new-cloud.example.com/v1';
                          document.querySelector('#save-engine-settings-btn').click();
                        }"""
                    )
                    dl = _r4_time.monotonic() + 5.0
                    while len(put_mode["bodies"]) <= prev_puts and _r4_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    page.wait_for_function("() => !document.querySelector('#save-engine-settings-btn')?.disabled", timeout=5000)
                    cloud_after_fail = page.locator("#cloud-backup-url-input").input_value()
                    self.assertEqual(cloud_after_fail, "https://old-cloud-bak.example.com/v1")
                    self.assertNotIn("cloud_backup_base", put_mode["bodies"][-1])

                    # Cloud save success clears backup input
                    put_mode["fail"] = False
                    prev_puts = len(put_mode["bodies"])
                    page.evaluate("() => { document.querySelector('#save-engine-settings-btn').click(); }")
                    dl = _r4_time.monotonic() + 5.0
                    while len(put_mode["bodies"]) <= prev_puts and _r4_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    page.wait_for_function("() => !document.querySelector('#save-engine-settings-btn')?.disabled", timeout=5000)
                    self.assertEqual(page.locator("#cloud-backup-url-input").input_value(), "")

                    # Video save failure preserves backup input
                    put_mode["fail"] = True
                    prev_puts = len(put_mode["bodies"])
                    page.evaluate(
                        """() => {
                          serverSettings.video_provider = 'openai_video';
                          serverSettings.video_api_base = 'https://old-vid.example.com/v1';
                          serverSettings.video_backup_base = 'https://old-vid-bak.example.com/v1';
                          serverSettings.video_model = 'sora-2';
                          hydrateVideoSettingsInputs();
                          document.querySelector('#video-url-input').value = 'https://new-vid.example.com/v1';
                          document.querySelector('#save-video-settings-btn').click();
                        }"""
                    )
                    dl = _r4_time.monotonic() + 5.0
                    while len(put_mode["bodies"]) <= prev_puts and _r4_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    page.wait_for_function("() => !document.querySelector('#save-video-settings-btn')?.disabled", timeout=5000)
                    vid_after_fail = page.locator("#video-backup-url-input").input_value()
                    self.assertEqual(vid_after_fail, "https://old-vid-bak.example.com/v1")
                    self.assertNotIn("video_backup_base", put_mode["bodies"][-1])

                    # Video save success clears backup input
                    put_mode["fail"] = False
                    prev_puts = len(put_mode["bodies"])
                    page.evaluate("() => { document.querySelector('#save-video-settings-btn').click(); }")
                    dl = _r4_time.monotonic() + 5.0
                    while len(put_mode["bodies"]) <= prev_puts and _r4_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    page.wait_for_function("() => !document.querySelector('#save-video-settings-btn')?.disabled", timeout=5000)
                    self.assertEqual(page.locator("#video-backup-url-input").input_value(), "")
                finally:
                    page.unroute("**/api/settings", _mock_put_r4_015)
                    expect_mock_err["flag"] = False
                    page.evaluate(
                        "([s, e]) => { serverSettings = s; environment = e; hydrateEngineInputsFromSettings(); hydrateVideoSettingsInputs(); }",
                        [orig_settings, orig_env],
                    )

                # R4-016: pollFfmpegInstall hands off to pollLocalInstall when another engine install is running and re-enables buttons on finish
                install_calls = {"n": 0}
                held_local_poll: list[object] = []

                def _mock_start_ffmpeg(route):
                    route.fulfill(status=200, content_type="application/json", body='{"started":true}')

                def _mock_install_status(route):
                    install_calls["n"] += 1
                    if install_calls["n"] == 1:
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "running": True,
                                "engine": "qil",
                                "progressPct": 42,
                                "stageText": "正在下载千问权重_R4_016",
                                "downloadedGb": 1.5,
                            }),
                        )
                        return
                    held_local_poll.append(route)

                page.route("**/api/setup/install-ffmpeg", _mock_start_ffmpeg)
                page.route("**/api/setup/install-status", _mock_install_status)
                try:
                    page.evaluate("() => { state.isLocalInstallRunning = false; document.querySelector('#install-ffmpeg-btn').disabled = false; document.querySelector('#install-ffmpeg-btn').click(); }")
                    dl = _r4_time.monotonic() + 5.0
                    while len(held_local_poll) < 1 and _r4_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    self.assertGreaterEqual(len(held_local_poll), 1, "pollFfmpegInstall did not hand off to pollLocalInstall")
                    mid_state = page.evaluate(
                        """() => ({
                          localWrapHidden: Boolean(document.querySelector('#local-install-progress-wrap')?.hidden),
                          localText: document.querySelector('#local-install-status-text')?.textContent || '',
                          localCancelHidden: Boolean(document.querySelector('#cancel-local-install-btn')?.hidden),
                          ffCancelHidden: Boolean(document.querySelector('#cancel-ffmpeg-install-btn')?.hidden),
                          localBtnDisabled: Boolean(document.querySelector('#install-local-models-btn')?.disabled),
                          ffBtnDisabled: Boolean(document.querySelector('#install-ffmpeg-btn')?.disabled),
                        })"""
                    )
                    self.assertFalse(mid_state["localWrapHidden"], mid_state)
                    self.assertIn("正在下载千问权重_R4_016", mid_state["localText"])
                    self.assertFalse(mid_state["localCancelHidden"], mid_state)
                    self.assertTrue(mid_state["ffCancelHidden"], mid_state)
                    self.assertTrue(mid_state["localBtnDisabled"], mid_state)
                    self.assertTrue(mid_state["ffBtnDisabled"], mid_state)

                    # Complete the handed-off local install poll and verify buttons re-enable
                    held_local_poll[0].fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({
                            "running": False,
                            "engine": "qil",
                            "status": "cancelled",
                            "progressPct": 42,
                            "stageText": "已取消本地安装_R4_016",
                        }),
                    )
                    page.wait_for_function(
                        "() => !document.querySelector('#install-ffmpeg-btn')?.disabled && !document.querySelector('#install-local-models-btn')?.disabled && state.isLocalInstallRunning === false",
                        timeout=5000,
                    )
                finally:
                    for rt in held_local_poll:
                        try:
                            rt.fulfill(status=200, content_type="application/json", body='{"running":false,"engine":""}')
                        except Exception:
                            pass
                    page.unroute("**/api/setup/install-ffmpeg", _mock_start_ffmpeg)
                    page.unroute("**/api/setup/install-status", _mock_install_status)
                    page.evaluate("() => { document.querySelector('#settings-dialog')?.close(); }")

                # R4-017: submitVideoGeneration rejects HTTP 200 {} without bumping seq, clearing session error, or closing dialog
                def _mock_bad_vid_gen(route):
                    route.fulfill(status=200, content_type="application/json", body="{}")

                page.route("**/api/video/generate", _mock_bad_vid_gen)
                try:
                    r4_017 = page.evaluate(
                        """async () => {
                          const prevSettings = { ...serverSettings };
                          const prevEnv = { ...environment };
                          serverSettings.video_provider = 'openai_video';
                          serverSettings.video_api_base = 'https://video-ok.example.com/v1';
                          serverSettings.video_api_key_set = true;
                          serverSettings.video_model = 'sora-2';
                          environment.video_configured = true;
                          state.activeSessionId = 's_rainy';
                          setSessionError('s_rainy', {
                            sessionId: 's_rainy',
                            category: 'config',
                            message: '保留的既有错误_R4_017',
                          });
                          openVideoGenDialog(null);
                          const beforeSeq = nextSessionsSyncSeq();
                          await submitVideoGeneration();
                          const afterSeq = nextSessionsSyncSeq();
                          const res = {
                            dialogOpen: Boolean(document.querySelector('#video-gen-dialog')?.open),
                            inlineErrHidden: Boolean(document.querySelector('#video-gen-inline-error')?.hidden),
                            inlineErrText: document.querySelector('#video-gen-inline-error')?.textContent || '',
                            toastText: document.querySelector('#app-toast')?.textContent || '',
                            keptErrMsg: getSessionError('s_rainy')?.message || '',
                            activeVidSize: state.activeVideoJobs.size,
                            seqDelta: afterSeq - beforeSeq,
                          };
                          document.querySelector('#video-gen-dialog')?.close();
                          setSessionError('s_rainy', null);
                          renderErrorDiagnosticCard();
                          serverSettings = prevSettings;
                          environment = prevEnv;
                          return res;
                        }"""
                    )
                    self.assertTrue(r4_017["dialogOpen"], r4_017)
                    self.assertFalse(r4_017["inlineErrHidden"], r4_017)
                    self.assertIn("未返回有效任务编号", r4_017["inlineErrText"])
                    self.assertIn("未返回有效任务编号", r4_017["toastText"])
                    self.assertEqual(r4_017["keptErrMsg"], "保留的既有错误_R4_017", r4_017)
                    self.assertEqual(r4_017["activeVidSize"], 0, r4_017)
                    self.assertEqual(r4_017["seqDelta"], 1, r4_017)
                finally:
                    page.unroute("**/api/video/generate", _mock_bad_vid_gen)

                # R4-018: updateLiveProgressOnly ignores interrupted job, and reload recovery renders interrupted video error on #studio-error-card
                r4_018_live = page.evaluate(
                    """() => {
                      const run = getActiveRun();
                      const ov = document.querySelector('#gen-progress-overlay');
                      const stepEl = document.querySelector('#progress-step');
                      if (ov) ov.hidden = true;
                      if (stepEl) stepEl.textContent = 'IDLE_STEP';
                      updateLiveProgressOnly({
                        id: 'vj_r4_018_live',
                        jobType: 'video',
                        runId: run.id,
                        status: 'interrupted',
                        stageText: 'SHOULD_NOT_APPEAR',
                        totalCount: 1,
                      });
                      return {
                        ovHidden: Boolean(ov?.hidden),
                        stepText: stepEl?.textContent || '',
                      };
                    }"""
                )
                self.assertTrue(r4_018_live["ovHidden"], r4_018_live)
                self.assertEqual(r4_018_live["stepText"], "IDLE_STEP", r4_018_live)

                tab_key = page.evaluate("() => TAB_SESSION_STORAGE_KEY")
                page_r4_018 = ctx.new_page()
                try:
                    page_r4_018.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                    page_r4_018.on("pageerror", lambda e: page_errors.append(str(e)))
                    page_r4_018.on("response", lambda r: failed_reqs.append(f"{r.status} {r.url}") if r.status >= 400 else None)
                    page_r4_018.add_init_script(
                        f"sessionStorage.setItem({json.dumps(tab_key)}, {json.dumps(json.dumps({'activeSessionId': 's_rainy', 'pendingJobIds': ['vj_r4_018_reload'], 'savedAt': 1}))});"
                    )
                    page_r4_018.route(
                        "**/api/jobs/vj_r4_018_reload",
                        lambda route: route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "id": "vj_r4_018_reload",
                                "jobType": "video",
                                "sessionId": "s_rainy",
                                "status": "interrupted",
                                "stageText": "视频任务已中断_R4_018_阶段文案",
                            }),
                        ),
                    )
                    page_r4_018.goto(self.url, wait_until="networkidle")
                    page_r4_018.wait_for_function("() => state.bootReady === true", timeout=8000)
                    r4_018_boot = page_r4_018.evaluate(
                        """() => ({
                          cardHidden: Boolean(document.querySelector('#studio-error-card')?.hidden),
                          badge: document.querySelector('#studio-error-badge')?.textContent || '',
                          msg: document.querySelector('#studio-error-msg')?.textContent || '',
                          activeVidSize: state.activeVideoJobs.size,
                        })"""
                    )
                    self.assertFalse(r4_018_boot["cardHidden"], r4_018_boot)
                    self.assertEqual(r4_018_boot["badge"], "配置有误", r4_018_boot)
                    self.assertIn("视频任务已中断_R4_018_阶段文案", r4_018_boot["msg"])
                    self.assertEqual(r4_018_boot["activeVidSize"], 0, r4_018_boot)
                finally:
                    page_r4_018.close()

                # R4-019: Caption drag hitbox ignores Alt/Ctrl/Meta+Arrow while plain Arrow still nudges
                r4_019 = page.evaluate(
                    """async () => {
                      const s = sessions.find((x) => x.id === 's_rainy');
                      const w = (s?.runs || []).flatMap((r) => r.items || []).find((it) => !isVideoWork(it));
                      openPostCaptionFor(w.id);
                      state.postCapDraft.style = 'top_white';
                      state.postCapDraft.text = '快捷键测试';
                      state.postCapDraft.posX = 0.5;
                      state.postCapDraft.posY = 0.5;
                      renderCaptionHitboxes([{ layerIndex: 0, draggable: true, x: 0.2, y: 0.2, w: 0.4, h: 0.15, mx: 0.02, my: 0.02 }]);
                      const btn = document.querySelector('#post-caption-hitboxes button');
                      btn.focus();
                      const fire = (init) => {
                        const ev = new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ...init });
                        btn.dispatchEvent(ev);
                        return ev.defaultPrevented;
                      };
                      const altPrevented = fire({ key: 'ArrowLeft', altKey: true });
                      const ctrlPrevented = fire({ key: 'ArrowRight', ctrlKey: true });
                      const metaPrevented = fire({ key: 'ArrowUp', metaKey: true });
                      const posAfterMods = { x: state.postCapDraft.posX, y: state.postCapDraft.posY };
                      const plainPrevented = fire({ key: 'ArrowLeft' });
                      const posAfterPlain = { x: state.postCapDraft.posX, y: state.postCapDraft.posY };
                      document.querySelector('#post-caption-dialog')?.close();
                      releaseCaptionDialogMemory();
                      return { altPrevented, ctrlPrevented, metaPrevented, posAfterMods, plainPrevented, posAfterPlain };
                    }"""
                )
                self.assertFalse(r4_019["altPrevented"], r4_019)
                self.assertFalse(r4_019["ctrlPrevented"], r4_019)
                self.assertFalse(r4_019["metaPrevented"], r4_019)
                self.assertEqual(r4_019["posAfterMods"], {"x": 0.5, "y": 0.5}, r4_019)
                self.assertTrue(r4_019["plainPrevented"], r4_019)
                self.assertLess(r4_019["posAfterPlain"]["x"], 0.5, r4_019)

                # R4-045: Superseded terminal refresh awaits follow-up; genuine failure warns & cleans up optimistic run, newer-sync win returns true without false warning
                expect_mock_err["flag"] = True
                r4_045_held: list[object] = []
                r4_045_mode = {"failFollow": True}

                def _mock_r4_045_sessions(route):
                    if route.request.method == "GET":
                        if len(r4_045_held) == 0:
                            r4_045_held.append(route)
                            return
                        if r4_045_mode["failFollow"]:
                            route.fulfill(status=500, content_type="application/json", body='{"error":"follow-up down"}')
                            return
                        r4_045_held.append(route)
                        return
                    route.continue_()

                page.route("**/api/sessions", _mock_r4_045_sessions)
                try:
                    # (a) Image terminal superseded + follow-up 500
                    page.evaluate(
                        """() => {
                          toastItems.splice(0).forEach((t) => clearTimeout(t.timer));
                          _renderToastStack();
                          state.activeSessionId = 's_rainy';
                          const job = { id: 'j_r4_045_img', sessionId: 's_rainy', runId: 'r_r4_045_img', channel: 'local_qwen', status: 'running', totalCount: 1, completedCount: 1, createdAt: Date.now() / 1000 };
                          trackImageJob(job, Date.now());
                          ensureOptimisticRunInSession(job, { kind: 'single', focus: true });
                          window._r4_045_imgP = _handleImageJobTerminal({ ...job, status: 'completed' }, 1);
                        }"""
                    )
                    dl = _r4_time.monotonic() + 5.0
                    while len(r4_045_held) < 1 and _r4_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    page.evaluate("() => { markSessionsSyncApplied(nextSessionsSyncSeq()); }")
                    r4_045_held[0].fulfill(status=200, content_type="application/json", body=json.dumps({"sessions": page.evaluate("() => sessions")}))
                    r4_045_img = page.evaluate(
                        """async () => {
                          await window._r4_045_imgP;
                          const s = sessions.find((x) => x.id === 's_rainy');
                          return {
                            toast: document.querySelector('#app-toast')?.textContent || '',
                            optStillExists: Boolean(s?.runs?.some((r) => r.id === 'r_r4_045_img')),
                          };
                        }"""
                    )
                    self.assertIn("列表刷新失败，请稍后刷新查看", r4_045_img["toast"])
                    self.assertFalse(r4_045_img["optStillExists"], r4_045_img)

                    # (b) Video terminal superseded + follow-up 500
                    r4_045_held.clear()
                    page.evaluate(
                        """() => {
                          toastItems.splice(0).forEach((t) => clearTimeout(t.timer));
                          _renderToastStack();
                          state.activeSessionId = 's_rainy';
                          const vj = { id: 'vj_r4_045_vid', jobType: 'video', sessionId: 's_rainy', runId: 'r_r4_045_vid', status: 'running', createdAt: Date.now() / 1000 };
                          trackVideoJob(vj, Date.now());
                          ensureOptimisticRunInSession(vj, { kind: 'video', focus: true });
                          const ep = (videoPollEpochs.get(vj.id) || 0) + 1;
                          videoPollEpochs.set(vj.id, ep);
                          window._r4_045_vidP = _handleVideoJobTerminal({ ...vj, status: 'completed' }, ep);
                        }"""
                    )
                    dl = _r4_time.monotonic() + 5.0
                    while len(r4_045_held) < 1 and _r4_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    page.evaluate("() => { markSessionsSyncApplied(nextSessionsSyncSeq()); }")
                    r4_045_held[0].fulfill(status=200, content_type="application/json", body=json.dumps({"sessions": page.evaluate("() => sessions")}))
                    r4_045_vid = page.evaluate(
                        """async () => {
                          await window._r4_045_vidP;
                          const s = sessions.find((x) => x.id === 's_rainy');
                          return {
                            toast: document.querySelector('#app-toast')?.textContent || '',
                            optStillExists: Boolean(s?.runs?.some((r) => r.id === 'r_r4_045_vid')),
                          };
                        }"""
                    )
                    self.assertIn("视频已生成完毕", r4_045_vid["toast"])
                    self.assertIn("列表刷新失败，请稍后刷新查看", r4_045_vid["toast"])
                    self.assertFalse(r4_045_vid["optStillExists"], r4_045_vid)

                    # (c) Follow-up superseded by newer applied sync returns true (no false warning)
                    r4_045_held.clear()
                    r4_045_mode["failFollow"] = False
                    page.evaluate("() => { window._r4_045_followP = scheduleFollowUpSessionsRefresh(); }")
                    dl = _r4_time.monotonic() + 5.0
                    while len(r4_045_held) < 1 and _r4_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    page.evaluate("() => { markSessionsSyncApplied(nextSessionsSyncSeq()); }")
                    r4_045_held[0].fulfill(status=200, content_type="application/json", body=json.dumps({"sessions": page.evaluate("() => sessions")}))
                    follow_sup_ok = page.evaluate("async () => await window._r4_045_followP")
                    self.assertTrue(follow_sup_ok, "Superseded follow-up should return true when newer snapshot already won")
                finally:
                    for rt in r4_045_held:
                        try:
                            rt.continue_()
                        except Exception:
                            pass
                    page.unroute("**/api/sessions", _mock_r4_045_sessions)
                    expect_mock_err["flag"] = False

                # R4-046: Superseded deleteWorkItem / deleteRun / batch-delete / trash restore await follow-up, exclude deleted run, and warn on follow-up failure
                expect_mock_err["flag"] = True
                held_mut: list[object] = []

                def _fail_follow_sessions(route):
                    if route.request.method == "GET":
                        route.fulfill(status=500, content_type="application/json", body='{"error":"sessions down"}')
                        return
                    route.continue_()

                page.route("**/api/sessions", _fail_follow_sessions)
                # (a) deleteWorkItem superseded + follow-up failure
                page.route("**/api/works/w_r4_046_del*", lambda rt: held_mut.append(rt) if rt.request.method == "DELETE" else rt.continue_())
                try:
                    page.evaluate("() => { toastItems.splice(0).forEach((t) => clearTimeout(t.timer)); _renderToastStack(); window._r4_046_wP = deleteWorkItem('w_r4_046_del'); }")
                    dl = _r4_time.monotonic() + 5.0
                    while len(held_mut) < 1 and _r4_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    page.evaluate("() => { markSessionsSyncApplied(nextSessionsSyncSeq()); }")
                    held_mut[0].fulfill(status=200, content_type="application/json", body=json.dumps({"deleted": True, "sessions": []}))
                    toast_w = page.evaluate("async () => { await window._r4_046_wP; return document.querySelector('#app-toast')?.textContent || ''; }")
                    self.assertIn("列表刷新失败，请稍后刷新查看", toast_w)
                finally:
                    held_mut.clear()
                    page.unroute("**/api/works/w_r4_046_del*")

                # (b) deleteCurrentRun superseded + follow-up failure excludes deletingRunId so switchRunInActiveSession cannot re-select it, and clears pending session
                page.route("**/api/sessions/s_r4_046_pend/runs/r_r4_046_del", lambda rt: held_mut.append(rt) if rt.request.method == "DELETE" else rt.continue_())
                try:
                    page.evaluate(
                        """() => {
                          toastItems.splice(0).forEach((t) => clearTimeout(t.timer));
                          _renderToastStack();
                          const pSess = {
                            id: 's_r4_046_pend',
                            title: '待删版本会话',
                            activeRunIndex: 1,
                            runs: [
                              { id: 'r_r4_046_keep', kind: 'single', items: [{ id: 'w_r4_046_keep', image: 'assets/showcase/rainy_store_naiwa.png' }], createdAt: 1 },
                              { id: 'r_r4_046_del', kind: 'single', items: [{ id: 'w_r4_046_delrun', image: 'assets/showcase/rainy_store_naiwa.png' }], createdAt: 2 },
                            ],
                          };
                          registerPendingLocalSession(pSess);
                          sessions.unshift(pSess);
                          state.activeSessionId = pSess.id;
                          syncStudioUI();
                          document.querySelector('#delete-run-btn').click();
                        }"""
                    )
                    dl = _r4_time.monotonic() + 5.0
                    while len(held_mut) < 1 and _r4_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    page.evaluate("() => { markSessionsSyncApplied(nextSessionsSyncSeq()); }")
                    # Response omits s_r4_046_pend so pending session should also be cleared (R4-048)
                    held_mut[0].fulfill(status=200, content_type="application/json", body=json.dumps({"deleted": True, "sessions": []}))
                    page.wait_for_function("() => !document.querySelector('#delete-run-btn')?.disabled", timeout=5000)
                    r4_046_run = page.evaluate(
                        """() => {
                          const res = {
                            activeRunId: getActiveRun()?.id || '',
                            toast: document.querySelector('#app-toast')?.textContent || '',
                            pendingStillHas: _pendingLocalSessions.has('s_r4_046_pend'),
                          };
                          sessions = sessions.filter((s) => s.id !== 's_r4_046_pend');
                          state.activeSessionId = 's_rainy';
                          syncStudioUI();
                          return res;
                        }"""
                    )
                    self.assertNotEqual(r4_046_run["activeRunId"], "r_r4_046_del", r4_046_run)
                    self.assertEqual(r4_046_run["activeRunId"], "r_r4_046_keep", r4_046_run)
                    self.assertIn("列表刷新失败，请稍后刷新查看", r4_046_run["toast"])
                    self.assertFalse(r4_046_run["pendingStillHas"], r4_046_run)
                finally:
                    held_mut.clear()
                    page.unroute("**/api/sessions/s_r4_046_pend/runs/r_r4_046_del")

                # (c) #works-batch-delete-btn superseded + follow-up failure
                page.route("**/api/works/batch-delete", lambda rt: held_mut.append(rt))
                try:
                    page.evaluate(
                        """() => {
                          toastItems.splice(0).forEach((t) => clearTimeout(t.timer));
                          _renderToastStack();
                          const realWork = getFilteredWorks()[0];
                          window._r4_046_bwId = realWork.id;
                          state.worksSelectedIds = new Set([realWork.id]);
                          window._origConfirmR4 = window.confirm;
                          window.confirm = () => true;
                          document.querySelector('#works-batch-delete-btn').click();
                        }"""
                    )
                    dl = _r4_time.monotonic() + 5.0
                    while len(held_mut) < 1 and _r4_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    page.evaluate("() => { markSessionsSyncApplied(nextSessionsSyncSeq()); }")
                    held_mut[0].fulfill(status=200, content_type="application/json", body=json.dumps({"deleted": 1, "sessions": page.evaluate("() => sessions")}))
                    page.wait_for_function("() => !document.querySelector('#works-batch-delete-btn')?.disabled", timeout=5000)
                    toast_batch = page.evaluate(
                        """() => {
                          window.confirm = window._origConfirmR4;
                          if (window._r4_046_bwId) state.deletedWorkIds.delete(window._r4_046_bwId);
                          return document.querySelector('#app-toast')?.textContent || '';
                        }"""
                    )
                    self.assertIn("列表刷新失败，请稍后刷新查看", toast_batch)
                finally:
                    held_mut.clear()
                    page.unroute("**/api/works/batch-delete")

                # (d) Trash restore superseded + follow-up failure
                page.route(
                    "**/api/trash",
                    lambda rt: rt.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({
                            "items": [{
                                "id": "tr_r4_046",
                                "kind": "work",
                                "sessionTitle": "测试会话",
                                "deletedAt": int(_r4_time.time()),
                                "items": [{"id": "w_r4_046_rest", "image": "assets/showcase/rainy_store_naiwa.png", "label": "已删作品"}],
                            }]
                        }),
                    ),
                )
                page.route("**/api/trash/tr_r4_046/restore", lambda rt: held_mut.append(rt))
                try:
                    page.evaluate("async () => { toastItems.splice(0).forEach((t) => clearTimeout(t.timer)); _renderToastStack(); switchView('works'); document.querySelector('#trash-panel').hidden = false; await loadTrashItems({ silent: true }); document.querySelector('#trash-list button.pill-btn-accent').click(); }")
                    dl = _r4_time.monotonic() + 5.0
                    while len(held_mut) < 1 and _r4_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    page.evaluate("() => { markSessionsSyncApplied(nextSessionsSyncSeq()); }")
                    held_mut[0].fulfill(status=200, content_type="application/json", body=json.dumps({"restored": True, "sessions": page.evaluate("() => sessions")}))
                    page.wait_for_function("() => (document.querySelector('#app-toast')?.textContent || '').includes('已恢复到原创作会话')", timeout=5000)
                    toast_restore = page.evaluate("() => { document.querySelector('#trash-panel').hidden = true; switchView('studio'); return document.querySelector('#app-toast')?.textContent || ''; }")
                    self.assertIn("列表刷新失败，请稍后刷新查看", toast_restore)
                finally:
                    held_mut.clear()
                    page.unroute("**/api/trash")
                    page.unroute("**/api/trash/tr_r4_046/restore")
                    page.unroute("**/api/sessions", _fail_follow_sessions)
                    expect_mock_err["flag"] = False

                # R4-048: Cross-tab works_deleted sessionIds hint + coalescing evicts deleted pending local session even when local items are empty, while preserving unrelated pending session
                held_48: list[object] = []

                def _hold_first_48_sessions(route):
                    if route.request.method == "GET" and len(held_48) == 0:
                        held_48.append(route)
                        return
                    route.continue_()

                page.route("**/api/sessions", _hold_first_48_sessions)
                try:
                    page.evaluate(
                        """() => {
                          const sGone1 = { id: 's_r4_048_gone_1', title: '新会话A1', runs: [], activeRunIndex: 0 };
                          const sGone2 = { id: 's_r4_048_gone_2', title: '新会话A2', runs: [], activeRunIndex: 0 };
                          const sKeep = { id: 's_r4_048_keep', title: '新会话B', runs: [], activeRunIndex: 0 };
                          registerPendingLocalSession(sGone1);
                          registerPendingLocalSession(sGone2);
                          registerPendingLocalSession(sKeep);
                          sessions.unshift(sKeep, sGone2, sGone1);
                          // First event holds the drain loop so the next two works_deleted events genuinely coalesce in syncEventQueue
                          _handleCrossTabSync({
                            type: 'sessions_changed',
                            payload: {},
                            sender: 'other-tab-1',
                            ts: Date.now(),
                            seq: 9000,
                          });
                        }"""
                    )
                    dl = _r4_time.monotonic() + 5.0
                    while len(held_48) < 1 and _r4_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    coalesced_info = page.evaluate(
                        """() => {
                          _handleCrossTabSync({
                            type: 'works_deleted',
                            payload: { workIds: ['w_tab_b_1'], sessionIds: ['s_r4_048_gone_1'] },
                            sender: 'other-tab-1',
                            ts: Date.now() + 1,
                            seq: 9001,
                          });
                          _handleCrossTabSync({
                            type: 'works_deleted',
                            payload: { workIds: ['w_tab_b_2'], sessionIds: ['s_r4_048_gone_2'] },
                            sender: 'other-tab-1',
                            ts: Date.now() + 2,
                            seq: 9002,
                          });
                          const wdEntries = syncEventQueue.filter((m) => m.type === 'works_deleted');
                          return {
                            queueWdCount: wdEntries.length,
                            mergedSessionIds: wdEntries[0]?.payload?.sessionIds || [],
                            mergedWorkIds: wdEntries[0]?.payload?.workIds || [],
                          };
                        }"""
                    )
                    self.assertEqual(coalesced_info["queueWdCount"], 1, coalesced_info)
                    self.assertEqual(set(coalesced_info["mergedSessionIds"]), {"s_r4_048_gone_1", "s_r4_048_gone_2"}, coalesced_info)
                    self.assertEqual(set(coalesced_info["mergedWorkIds"]), {"w_tab_b_1", "w_tab_b_2"}, coalesced_info)
                    held_48[0].continue_()
                    r4_048 = page.evaluate(
                        """async () => {
                          for (let i = 0; i < 60 && (isSyncQueueDraining || syncEventQueue.length > 0); i++) {
                            await new Promise((r) => setTimeout(r, 50));
                          }
                          const res = {
                            gone1InSessions: sessions.some((s) => s.id === 's_r4_048_gone_1'),
                            gone1InPending: _pendingLocalSessions.has('s_r4_048_gone_1'),
                            gone2InSessions: sessions.some((s) => s.id === 's_r4_048_gone_2'),
                            gone2InPending: _pendingLocalSessions.has('s_r4_048_gone_2'),
                            keepInSessions: sessions.some((s) => s.id === 's_r4_048_keep'),
                            keepInPending: _pendingLocalSessions.has('s_r4_048_keep'),
                          };
                          clearPendingLocalSession('s_r4_048_keep');
                          sessions = sessions.filter((s) => !['s_r4_048_keep', 's_r4_048_gone_1', 's_r4_048_gone_2'].includes(s.id));
                          return res;
                        }"""
                    )
                    self.assertFalse(r4_048["gone1InSessions"], r4_048)
                    self.assertFalse(r4_048["gone1InPending"], r4_048)
                    self.assertFalse(r4_048["gone2InSessions"], r4_048)
                    self.assertFalse(r4_048["gone2InPending"], r4_048)
                    self.assertTrue(r4_048["keepInSessions"], r4_048)
                    self.assertTrue(r4_048["keepInPending"], r4_048)
                finally:
                    for rt in held_48:
                        try:
                            rt.continue_()
                        except Exception:
                            pass
                    page.unroute("**/api/sessions", _hold_first_48_sessions)
            finally:
                if ctx is not None:
                    ctx.close()
                browser.close()

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")

    def test_round5_p4_regressions(self) -> None:
        """Round 5 regression suite for r5_pkg04_web_site_docs (R5-015, R5-040)."""
        import time as _r5_time

        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_reqs: list[str] = []
        expect_mock_err = {"flag": False}

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = None
            try:
                ctx = browser.new_context(viewport={"width": 1280, "height": 860}, color_scheme="light")
                page = ctx.new_page()
                page.on(
                    "console",
                    lambda m: console_errors.append(m.text)
                    if m.type == "error"
                    and not (expect_mock_err["flag"] and ("status of 400" in m.text or "status of 500" in m.text))
                    else None,
                )
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on(
                    "response",
                    lambda r: failed_reqs.append(f"{r.status} {r.url}")
                    if r.status >= 400 and not (expect_mock_err["flag"] and r.status in (400, 500))
                    else None,
                )
                page.goto(self.url, wait_until="networkidle")
                page.wait_for_function("() => state.bootReady === true", timeout=8000)

                # R5-015: Install-status probe failure re-enables both install buttons while keeping isLocalInstallRunning=true,
                # and ensureBackgroundInstallWatcher re-enables both buttons when background install finishes.
                expect_mock_err["flag"] = True
                probe_mode = {"state": "fail", "local_post_hits": 0, "ff_post_hits": 0}
                held_polls: list[object] = []

                def _r5_015_status(route):
                    st = probe_mode["state"]
                    if st == "fail":
                        route.fulfill(status=500, content_type="application/json", body='{"error":"probe failed"}')
                    elif st == "running_then_hold":
                        probe_mode["state"] = "hold"
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "running": True,
                                "engine": "qil",
                                "progressPct": 25,
                                "stageText": "正在下载_R5_015",
                                "downloadedGb": 0.8,
                            }),
                        )
                    elif st == "hold":
                        held_polls.append(route)
                    elif st == "bg_done":
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "running": False,
                                "engine": "qil",
                                "status": "cancelled",
                                "progressPct": 25,
                                "stageText": "后台安装已结束_R5_015",
                            }),
                        )
                    else:
                        route.fulfill(status=200, content_type="application/json", body='{"running":false,"status":"idle"}')

                def _r5_015_local_post(route):
                    probe_mode["local_post_hits"] += 1
                    route.fulfill(status=200, content_type="application/json", body='{"started":true}')

                def _r5_015_ff_post(route):
                    probe_mode["ff_post_hits"] += 1
                    route.fulfill(status=200, content_type="application/json", body='{"started":true}')

                page.route("**/api/setup/install-status", _r5_015_status)
                page.route("**/api/setup/install-local", _r5_015_local_post)
                page.route("**/api/setup/install-ffmpeg", _r5_015_ff_post)
                try:
                    # (a) #install-local-models-btn probe failure re-enables both buttons and keeps state.isLocalInstallRunning=true
                    page.evaluate(
                        """() => {
                          toastItems.splice(0).forEach((t) => clearTimeout(t.timer));
                          _renderToastStack();
                          document.querySelector('#settings-dialog')?.showModal?.();
                          state.isLocalInstallRunning = true;
                          syncInstallButtonsState(false);
                          document.querySelector('#install-local-models-btn').click();
                        }"""
                    )
                    page.wait_for_function(
                        "() => (document.querySelector('#app-toast')?.textContent || '').includes('无法确认当前安装状态')",
                        timeout=5000,
                    )
                    r5_015_a = page.evaluate(
                        """() => ({
                          localDisabled: Boolean(document.querySelector('#install-local-models-btn')?.disabled),
                          ffDisabled: Boolean(document.querySelector('#install-ffmpeg-btn')?.disabled),
                          isRunning: Boolean(state.isLocalInstallRunning),
                        })"""
                    )
                    self.assertFalse(r5_015_a["localDisabled"], r5_015_a)
                    self.assertFalse(r5_015_a["ffDisabled"], r5_015_a)
                    self.assertTrue(r5_015_a["isRunning"], r5_015_a)
                    self.assertEqual(probe_mode["local_post_hits"], 0)

                    # (b) #install-ffmpeg-btn probe failure also re-enables both buttons and keeps state.isLocalInstallRunning=true
                    page.evaluate(
                        """() => {
                          toastItems.splice(0).forEach((t) => clearTimeout(t.timer));
                          _renderToastStack();
                          document.querySelector('#install-ffmpeg-btn').click();
                        }"""
                    )
                    page.wait_for_function(
                        "() => (document.querySelector('#app-toast')?.textContent || '').includes('无法确认当前安装状态')",
                        timeout=5000,
                    )
                    r5_015_b = page.evaluate(
                        """() => ({
                          localDisabled: Boolean(document.querySelector('#install-local-models-btn')?.disabled),
                          ffDisabled: Boolean(document.querySelector('#install-ffmpeg-btn')?.disabled),
                          isRunning: Boolean(state.isLocalInstallRunning),
                        })"""
                    )
                    self.assertFalse(r5_015_b["localDisabled"], r5_015_b)
                    self.assertFalse(r5_015_b["ffDisabled"], r5_015_b)
                    self.assertTrue(r5_015_b["isRunning"], r5_015_b)
                    self.assertEqual(probe_mode["ff_post_hits"], 0)

                    # (c) Retry when install-status recovers to running=true attaches poll without POSTing a duplicate install
                    probe_mode["state"] = "running_then_hold"
                    page.evaluate(
                        """() => {
                          toastItems.splice(0).forEach((t) => clearTimeout(t.timer));
                          _renderToastStack();
                          document.querySelector('#install-local-models-btn').click();
                        }"""
                    )
                    dl = _r5_time.monotonic() + 5.0
                    while len(held_polls) < 1 and _r5_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    self.assertGreaterEqual(len(held_polls), 1, "Retry click did not attach pollLocalInstall")
                    r5_015_c = page.evaluate(
                        """() => ({
                          localDisabled: Boolean(document.querySelector('#install-local-models-btn')?.disabled),
                          ffDisabled: Boolean(document.querySelector('#install-ffmpeg-btn')?.disabled),
                          toast: document.querySelector('#app-toast')?.textContent || '',
                        })"""
                    )
                    self.assertTrue(r5_015_c["localDisabled"], r5_015_c)
                    self.assertTrue(r5_015_c["ffDisabled"], r5_015_c)
                    self.assertIn("已有本地组件安装任务正在运行", r5_015_c["toast"])
                    self.assertEqual(probe_mode["local_post_hits"], 0)
                    held_polls.pop(0).fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({
                            "running": False,
                            "engine": "qil",
                            "status": "cancelled",
                            "progressPct": 25,
                            "stageText": "已取消_R5_015",
                        }),
                    )
                    page.wait_for_function(
                        "() => !document.querySelector('#install-local-models-btn')?.disabled && !document.querySelector('#install-ffmpeg-btn')?.disabled && state.isLocalInstallRunning === false",
                        timeout=5000,
                    )

                    # (d) ensureBackgroundInstallWatcher re-enables both install buttons when background install ends
                    probe_mode["state"] = "bg_done"
                    page.evaluate(
                        """() => {
                          document.querySelector('#settings-dialog')?.close?.();
                          stopBackgroundInstallWatcher();
                          state.isLocalInstallRunning = true;
                          syncInstallButtonsState(true);
                          ensureBackgroundInstallWatcher();
                        }"""
                    )
                    page.wait_for_function(
                        "() => state.isLocalInstallRunning === false && !document.querySelector('#install-local-models-btn')?.disabled && !document.querySelector('#install-ffmpeg-btn')?.disabled",
                        timeout=8000,
                    )
                finally:
                    for rt in held_polls:
                        try:
                            rt.fulfill(status=200, content_type="application/json", body='{"running":false,"status":"idle"}')
                        except Exception:
                            pass
                    page.unroute("**/api/setup/install-status", _r5_015_status)
                    page.unroute("**/api/setup/install-local", _r5_015_local_post)
                    page.unroute("**/api/setup/install-ffmpeg", _r5_015_ff_post)
                    page.evaluate("() => { stopBackgroundInstallWatcher(); state.isLocalInstallRunning = false; syncInstallButtonsState(false); document.querySelector('#settings-dialog')?.close?.(); }")
                    expect_mock_err["flag"] = False

                # R5-040: Superseded single/batch delete with follow-up failure (or missing res.sessions)
                # removes deleted works locally from sessions, Studio stage, and Works gallery while preserving empty runs.
                expect_mock_err["flag"] = True
                held_del: list[object] = []

                def _r5_040_fail_sessions(route):
                    if route.request.method == "GET":
                        route.fulfill(status=500, content_type="application/json", body='{"error":"sessions down"}')
                        return
                    route.continue_()

                page.route("**/api/sessions", _r5_040_fail_sessions)
                page.route("**/api/works/w_r5_040_solo*", lambda rt: held_del.append(rt) if rt.request.method == "DELETE" else rt.continue_())
                page.route(
                    "**/api/works/w_r5_040_m1*",
                    lambda rt: rt.fulfill(status=200, content_type="application/json", body=json.dumps({"deleted": True}))
                    if rt.request.method == "DELETE"
                    else rt.continue_(),
                )
                page.route("**/api/works/batch-delete", lambda rt: held_del.append(rt))
                try:
                    # (a) Single delete superseded + follow-up failure removes work & emptied run, clamps activeRunIndex, preserves pre-existing empty run
                    page.evaluate(
                        """() => {
                          toastItems.splice(0).forEach((t) => clearTimeout(t.timer));
                          _renderToastStack();
                          const s = {
                            id: 's_r5_040_single',
                            title: 'R5单删会话',
                            activeRunIndex: 2,
                            runs: [
                              { id: 'r_r5_040_empty', kind: 'single', items: [], createdAt: 1 },
                              {
                                id: 'r_r5_040_multi',
                                kind: 'multi',
                                items: [
                                  { id: 'w_r5_040_m1', image: 'assets/showcase/rainy_store_naiwa.png' },
                                  { id: 'w_r5_040_m2', image: 'assets/showcase/rainy_store_naiwa.png' },
                                ],
                                createdAt: 2,
                              },
                              {
                                id: 'r_r5_040_solo',
                                kind: 'single',
                                items: [{ id: 'w_r5_040_solo', image: 'assets/showcase/rainy_store_naiwa.png' }],
                                createdAt: 3,
                              },
                            ],
                          };
                          sessions.unshift(s);
                          state.activeSessionId = s.id;
                          switchView('works');
                          renderWorksView();
                          window._r5_040_singleP = deleteWorkItem('w_r5_040_solo');
                        }"""
                    )
                    dl = _r5_time.monotonic() + 5.0
                    while len(held_del) < 1 and _r5_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    page.evaluate("() => { markSessionsSyncApplied(nextSessionsSyncSeq()); }")
                    held_del.pop(0).fulfill(status=200, content_type="application/json", body=json.dumps({"deleted": True, "sessions": []}))
                    r5_040_a = page.evaluate(
                        """async () => {
                          await window._r5_040_singleP;
                          const s = sessions.find((x) => x.id === 's_r5_040_single');
                          return {
                            toast: document.querySelector('#app-toast')?.textContent || '',
                            workStillInAll: getAllWorks().some((w) => w.id === 'w_r5_040_solo'),
                            workCardInDom: Boolean(document.querySelector('[data-work-id="w_r5_040_solo"]')),
                            runIds: (s?.runs || []).map((r) => r.id),
                            activeRunIndex: s?.activeRunIndex,
                          };
                        }"""
                    )
                    self.assertIn("列表刷新失败，请稍后刷新查看", r5_040_a["toast"])
                    self.assertFalse(r5_040_a["workStillInAll"], r5_040_a)
                    self.assertFalse(r5_040_a["workCardInDom"], r5_040_a)
                    self.assertEqual(r5_040_a["runIds"], ["r_r5_040_empty", "r_r5_040_multi"], r5_040_a)
                    self.assertEqual(r5_040_a["activeRunIndex"], 1, r5_040_a)

                    # (b) Single delete when res.sessions is omitted still removes w_r5_040_m1 while keeping w_r5_040_m2 and r_r5_040_multi
                    r5_040_b = page.evaluate(
                        """async () => {
                          await deleteWorkItem('w_r5_040_m1');
                          const s = sessions.find((x) => x.id === 's_r5_040_single');
                          const multiRun = (s?.runs || []).find((r) => r.id === 'r_r5_040_multi');
                          return {
                            m1Present: getAllWorks().some((w) => w.id === 'w_r5_040_m1'),
                            m2Present: getAllWorks().some((w) => w.id === 'w_r5_040_m2'),
                            multiItemIds: (multiRun?.items || []).map((it) => it.id),
                            emptyPreserved: (s?.runs || []).some((r) => r.id === 'r_r5_040_empty'),
                          };
                        }"""
                    )
                    self.assertFalse(r5_040_b["m1Present"], r5_040_b)
                    self.assertTrue(r5_040_b["m2Present"], r5_040_b)
                    self.assertEqual(r5_040_b["multiItemIds"], ["w_r5_040_m2"], r5_040_b)
                    self.assertTrue(r5_040_b["emptyPreserved"], r5_040_b)

                    # (c) Batch delete superseded + follow-up failure removes deleted works from UI and drops emptied non-last session
                    page.evaluate(
                        """() => {
                          toastItems.splice(0).forEach((t) => clearTimeout(t.timer));
                          _renderToastStack();
                          const bSess = {
                            id: 's_r5_040_batch',
                            title: 'R5批删会话',
                            activeRunIndex: 0,
                            runs: [{
                              id: 'r_r5_040_batch',
                              kind: 'multi',
                              items: [
                                { id: 'w_r5_040_b1', image: 'assets/showcase/rainy_store_naiwa.png' },
                                { id: 'w_r5_040_b2', image: 'assets/showcase/rainy_store_naiwa.png' },
                              ],
                              createdAt: 4,
                            }],
                          };
                          registerPendingLocalSession(bSess);
                          sessions.unshift(bSess);
                          state.activeSessionId = bSess.id;
                          switchView('works');
                          state.worksSelectedIds = new Set(['w_r5_040_b1', 'w_r5_040_b2']);
                          renderWorksView();
                          window._origConfirmR5 = window.confirm;
                          window.confirm = () => true;
                          document.querySelector('#works-batch-delete-btn').click();
                        }"""
                    )
                    dl = _r5_time.monotonic() + 5.0
                    while len(held_del) < 1 and _r5_time.monotonic() < dl:
                        page.wait_for_timeout(20)
                    page.evaluate("() => { markSessionsSyncApplied(nextSessionsSyncSeq()); }")
                    held_del.pop(0).fulfill(status=200, content_type="application/json", body=json.dumps({"deleted": 2, "sessions": []}))
                    page.wait_for_function("() => !document.querySelector('#works-batch-delete-btn')?.disabled", timeout=5000)
                    r5_040_c = page.evaluate(
                        """() => {
                          window.confirm = window._origConfirmR5;
                          return {
                            toast: document.querySelector('#app-toast')?.textContent || '',
                            b1InAll: getAllWorks().some((w) => w.id === 'w_r5_040_b1'),
                            b2InAll: getAllWorks().some((w) => w.id === 'w_r5_040_b2'),
                            b1InDom: Boolean(document.querySelector('[data-work-id="w_r5_040_b1"]')),
                            b2InDom: Boolean(document.querySelector('[data-work-id="w_r5_040_b2"]')),
                            sessStillExists: sessions.some((s) => s.id === 's_r5_040_batch'),
                            pendingStillHas: _pendingLocalSessions.has('s_r5_040_batch'),
                            activeSessionSwitched: state.activeSessionId !== 's_r5_040_batch',
                          };
                        }"""
                    )
                    self.assertIn("列表刷新失败，请稍后刷新查看", r5_040_c["toast"])
                    self.assertFalse(r5_040_c["b1InAll"], r5_040_c)
                    self.assertFalse(r5_040_c["b2InAll"], r5_040_c)
                    self.assertFalse(r5_040_c["b1InDom"], r5_040_c)
                    self.assertFalse(r5_040_c["b2InDom"], r5_040_c)
                    self.assertFalse(r5_040_c["sessStillExists"], r5_040_c)
                    self.assertFalse(r5_040_c["pendingStillHas"], r5_040_c)
                    self.assertTrue(r5_040_c["activeSessionSwitched"], r5_040_c)

                    # (d) Last remaining session becomes empty canvas (runs=[], activeRunIndex=0)
                    r5_040_d = page.evaluate(
                        """() => {
                          const saved = sessions;
                          sessions = [{
                            id: 's_r5_040_last',
                            title: '最后会话',
                            activeRunIndex: 0,
                            runs: [{
                              id: 'r_r5_040_last',
                              kind: 'single',
                              items: [{ id: 'w_r5_040_last', image: 'assets/showcase/rainy_store_naiwa.png' }],
                              createdAt: 5,
                            }],
                          }];
                          const removed = excludeDeletedWorksLocally(['w_r5_040_last']);
                          const res = {
                            removed,
                            sessCount: sessions.length,
                            sessId: sessions[0]?.id,
                            runsLen: sessions[0]?.runs?.length,
                            activeRunIndex: sessions[0]?.activeRunIndex,
                          };
                          sessions = saved.filter((s) => s.id !== 's_r5_040_single' && s.id !== 's_r5_040_batch');
                          ['w_r5_040_solo', 'w_r5_040_m1', 'w_r5_040_b1', 'w_r5_040_b2'].forEach((id) => state.deletedWorkIds.delete(id));
                          state.activeSessionId = 's_rainy';
                          switchView('studio');
                          syncStudioUI();
                          return res;
                        }"""
                    )
                    self.assertEqual(r5_040_d["removed"], 1, r5_040_d)
                    self.assertEqual(r5_040_d["sessCount"], 1, r5_040_d)
                    self.assertEqual(r5_040_d["sessId"], "s_r5_040_last", r5_040_d)
                    self.assertEqual(r5_040_d["runsLen"], 0, r5_040_d)
                    self.assertEqual(r5_040_d["activeRunIndex"], 0, r5_040_d)
                finally:
                    held_del.clear()
                    page.unroute("**/api/works/w_r5_040_solo*")
                    page.unroute("**/api/works/w_r5_040_m1*")
                    page.unroute("**/api/works/batch-delete")
                    page.unroute("**/api/sessions", _r5_040_fail_sessions)
                    expect_mock_err["flag"] = False
            finally:
                if ctx is not None:
                    ctx.close()
                browser.close()

        self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(failed_reqs, [], f"HTTP >=400 requests: {failed_reqs}")


if __name__ == "__main__":
    unittest.main()
