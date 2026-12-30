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
        self._tmp = tempfile.TemporaryDirectory()
        self.server = create_server(
            host="127.0.0.1",
            port=0,
            repo_root=REPO_ROOT,
            data_dir=Path(self._tmp.name) / "studio_data",
        )
        self.mock_cloud = LocalMockCloudServer().start()
        self.mock_cloud.configure_server(self.server)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.shutdown_workers(timeout=3.0)
        self.server.server_close()
        self.thread.join(timeout=3.0)
        self.mock_cloud.stop()
        self._tmp.cleanup()
        if self._prev_upd_disable is None:
            os.environ.pop("NAIWA_DISABLE_UPDATE_CHECK", None)
        else:
            os.environ["NAIWA_DISABLE_UPDATE_CHECK"] = self._prev_upd_disable

    def test_empty_scene_shows_auto_and_records_picked_background(self) -> None:
        page_errors: list[str] = []
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 900}, color_scheme="dark")
                page.on("pageerror", lambda e: page_errors.append(str(e)))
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
                self.assertEqual(page_errors, [])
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
                    "() => document.querySelectorAll('#characters-grid .char-card').length === 9",
                    timeout=10000,
                )
                self.assertEqual(page.locator("#characters-grid .char-card").count(), 9)

                # Delete newly created custom char with confirm dialog accepted
                page.once("dialog", lambda d: d.accept())
                page.locator("[data-del-custom-char]").first.click()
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
            capture_output=True, text=True, check=False,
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
        import urllib.parse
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
                    tab1.locator("#test-cloud-btn").click()
                    tab1.wait_for_function(
                        "() => (document.querySelector('#cloud-test-result')?.textContent || '').includes('共检测 2 把密钥')",
                        timeout=8000,
                    )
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
                    tab1.locator("#test-video-btn").click()
                    tab1.wait_for_function(
                        "() => (document.querySelector('#video-test-result')?.textContent || '').includes('mock ok')",
                        timeout=5000,
                    )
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
                    # Direct server update (no BroadcastChannel) + visibilitychange after throttle window
                    self.server.storage.update_settings({"cloud_custom_headers": {"X-Tenant": "demo-b"}})
                    tab2.wait_for_timeout(3150)
                    tab2.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
                    tab2.wait_for_function(
                        "() => (document.querySelector('#cloud-custom-headers-input')?.value || '').includes('demo-b')",
                        timeout=8000,
                    )
                    # Dirty tab2 must NOT get clobbered by cross-tab update
                    tab2.locator("#cloud-model-input").fill("unsaved-model-local")
                    self.server.storage.update_settings({"cloud_custom_headers": {"X-Tenant": "demo-c"}})
                    tab2.wait_for_timeout(3150)
                    tab2.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
                    tab2.wait_for_timeout(400)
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
                    tab1.locator("#open-recovery-jobs-btn").click()
                    tab1.locator("#recovery-jobs-list button", has_text="重试恢复").click()
                    tab1.wait_for_timeout(1200)
                    self.assertTrue(any("rec_live_002" in u for u in recovery_polls), f"Expected poll for rec_live_002, got {recovery_polls}")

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
                    tab1.reload(wait_until="networkidle")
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


if __name__ == "__main__":
    unittest.main()
