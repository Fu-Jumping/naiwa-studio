from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from app.presets_loader import VALID_SCENE_TAGS, load_presets
from app.prompt_compiler import (
    CUSTOM_MINIMAL_BACKDROP,
    REF_MINIMAL_BACKDROP,
    CompileRequest,
    compile_generation_tasks,
    resolve_auto_scene,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _scene(presets, scene_id: str) -> dict:
    return next(sc for sc in presets.scenes if sc["id"] == scene_id)


class TestAutoScene(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.presets = load_presets(REPO_ROOT)

    def _req(self, **kw) -> CompileRequest:
        base = {
            "char_ids": ["naiwa"],
            "gen_mode": "single",
            "scene_text": "",
            "scene_preset_id": "free",
            "style_mode": "world",
            "style_id": "amber_noir_film",
            "ratio": "3:4",
        }
        base.update(kw)
        return CompileRequest(**base)

    def test_defaults_no_longer_preselect_a_scene(self) -> None:
        self.assertEqual(self.presets.defaults["scene_id"], "free")
        core_js = (REPO_ROOT / "app" / "web" / "js" / "00-core.js").read_text(encoding="utf-8")
        self.assertIn('scenePresetId: "free"', core_js)
        self.assertNotIn('scenePresetId: "rainy_store"', core_js)

    def test_every_style_declares_own_signature_scene(self) -> None:
        for st in self.presets.styles:
            sig = self.presets.get_default_scene_for_style(st["id"])
            self.assertIsNotNone(sig, st["id"])
            self.assertEqual(sig["style_id"], st["id"])
        for sc in self.presets.scenes[1:]:
            self.assertTrue(set(sc["tags"]) <= VALID_SCENE_TAGS, sc["id"])

    def test_empty_scene_uses_signature_scene_without_board_embed(self) -> None:
        for st in self.presets.styles:
            req = self._req(style_id=st["id"])
            tasks = compile_generation_tasks(req, self.presets)
            sig = self.presets.get_default_scene_for_style(st["id"])
            t = tasks[0]
            self.assertEqual(t.auto_scene["id"], sig["id"], st["id"])
            self.assertEqual(t.auto_scene["reason"], "风格招牌场景")
            self.assertNotEqual(t.reference_strategy, "direct_style_embed", st["id"])
            self.assertFalse(any(c["type"] == "lighting_yielded" for c in t.conflicts_resolved), st["id"])
            self.assertIn(sig["text"][:8], t.instruction, st["id"])

    def test_outfit_and_action_hints_pick_matching_style_scene(self) -> None:
        cases = (
            ("impressionist_oil", "fishing_rod", "none", "pond_fishing", "竹钓竿"),
            ("ukiyoe_woodblock", "ramen_bowl", "none", "ukiyoe_ramen", "热腾腾拉面"),
            ("retro_ccd_flash", "ramen_bowl", "none", "ccd_hotpot", "热腾腾拉面"),
            ("amber_noir_film", "laptop_coffee", "none", "office_overtime", "电脑与冰美式"),
            ("neon_rain_cyber", "umbrella", "none", "cyber_rain", "透明雨伞"),
            ("baroque_chiaroscuro", "magnifier", "none", "baroque_library", "复古放大镜"),
            ("pastel_mist", "none", "hands_behind", "pastel_picnic", None),
            ("azure_horizon", "none", "hands_behind", "azure_boardwalk", "背手望远方"),
            ("retro_ccd_flash", "none", "sleepy_doze", "ccd_living_room", "闭眼打盹"),
        )
        for style_id, outfit_id, action_id, expected, hint_label in cases:
            req = self._req(style_id=style_id, outfit_preset_id=outfit_id, action_preset_id=action_id)
            _, auto = resolve_auto_scene(req, self.presets)
            self.assertEqual(auto["id"], expected, f"{style_id}+{outfit_id}+{action_id}")
            if hint_label:
                self.assertIn(hint_label, auto["reason"])
            else:
                self.assertEqual(auto["reason"], "风格招牌场景")

    def test_unmatched_hint_falls_back_to_signature(self) -> None:
        req = self._req(style_id="shuimo_ink", outfit_preset_id="gift_box")
        _, auto = resolve_auto_scene(req, self.presets)
        self.assertEqual(auto["id"], "shuimo_mountain")
        self.assertEqual(auto["reason"], "风格招牌场景")

    def test_group_and_batch_share_one_background(self) -> None:
        req = self._req(char_ids=["naiwa", "naifen"], gen_mode="group", outfit_preset_id="hot_drink")
        tasks = compile_generation_tasks(req, self.presets)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].auto_scene["id"], "rainy_store")
        req_b = self._req(char_ids=["naiwa", "naidan", "naigou"], gen_mode="batch")
        ids = {t.auto_scene["id"] for t in compile_generation_tasks(req_b, self.presets)}
        self.assertEqual(ids, {"rainy_store"})

    def test_user_text_or_explicit_preset_is_never_overridden(self) -> None:
        req = self._req(scene_text="在海边堆沙堡", outfit_preset_id="fishing_rod")
        t = compile_generation_tasks(req, self.presets)[0]
        self.assertIsNone(t.auto_scene)
        self.assertIn("在海边堆沙堡", t.instruction)

        # Explicit preset of the current style with an empty box draws that preset, not an auto pick
        pond = _scene(self.presets, "pond_fishing")
        req_p = self._req(style_id="impressionist_oil", scene_preset_id="oil_wheatfield", outfit_preset_id="fishing_rod")
        t_p = compile_generation_tasks(req_p, self.presets)[0]
        self.assertIsNone(t_p.auto_scene)
        self.assertIn(_scene(self.presets, "oil_wheatfield")["text"][:8], t_p.instruction)
        self.assertNotIn(pond["text"][:8], t_p.instruction)

        # A preset that belongs to another style is ignored and the auto rule applies
        req_x = self._req(style_id="impressionist_oil", scene_preset_id="rainy_store")
        t_x = compile_generation_tasks(req_x, self.presets)[0]
        self.assertEqual(t_x.auto_scene["id"], "pond_fishing")

    def test_sticker_custom_and_ref_modes_never_auto_pick(self) -> None:
        t_s = compile_generation_tasks(self._req(creation_type="sticker"), self.presets)[0]
        self.assertIsNone(t_s.auto_scene)
        self.assertEqual(t_s.reference_strategy, "solid_white_canvas")

        t_c = compile_generation_tasks(self._req(style_mode="custom", custom_style_text="复古胶片"), self.presets)[0]
        self.assertIsNone(t_c.auto_scene)
        self.assertIn(CUSTOM_MINIMAL_BACKDROP, t_c.instruction)
        self.assertNotIn("配套生活道具", t_c.instruction)

        t_c2 = compile_generation_tasks(
            self._req(style_mode="custom", custom_style_text="复古胶片", scene_text="在面包店门口"), self.presets
        )[0]
        self.assertIn("配套生活道具", t_c2.instruction)

        ref_path = REPO_ROOT / "assets" / "styles" / "amber_noir_film.jpg"
        t_r = compile_generation_tasks(self._req(style_mode="ref", style_ref_path=ref_path), self.presets)[0]
        self.assertIsNone(t_r.auto_scene)
        self.assertIn(REF_MINIMAL_BACKDROP, t_r.instruction)

    def test_loader_rejects_bad_signature_or_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            shutil.copytree(REPO_ROOT / "presets", tmp_root / "presets")
            load_presets(tmp_root)

            def _expect_fail(fname: str, mutator) -> None:
                p = tmp_root / "presets" / fname
                orig = p.read_text(encoding="utf-8")
                try:
                    data = json.loads(orig)
                    mutator(data)
                    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                    with self.assertRaises(ValueError, msg=f"Expected ValueError for mutated {fname}"):
                        load_presets(tmp_root)
                finally:
                    p.write_text(orig, encoding="utf-8")

            _expect_fail("styles.json", lambda d: d["styles"][0].pop("default_scene_id"))
            # Signature scene must belong to the same style
            _expect_fail("styles.json", lambda d: d["styles"][0].__setitem__("default_scene_id", "rainy_store"))
            _expect_fail("scenes.json", lambda d: d["scenes"][1].pop("tags"))
            _expect_fail("scenes.json", lambda d: d["scenes"][1].__setitem__("tags", ["unknown_tag"]))
            _expect_fail("outfits.json", lambda d: d["outfits"][1].__setitem__("scene_tags", ["unknown_tag"]))
            _expect_fail("actions.json", lambda d: d["actions"][1].__setitem__("scene_tags", "water"))


if __name__ == "__main__":
    unittest.main()
