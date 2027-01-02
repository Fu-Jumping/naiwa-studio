from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from app.presets_loader import load_presets
from app.prompt_compiler import (
    LIGHTING_BOARD_DROP_STYLES,
    CompileRequest,
    compile_generation_tasks,
    enhance_scene_prompt,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestPromptCompiler(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.presets = load_presets(REPO_ROOT)

    def test_blank_canvas_first_prevents_background_lock_in_for_new_scene(self) -> None:
        # Picking ukiyoe_woodblock (ocean cliff board) while asking for a ramen shop MUST use blank_canvas_first
        req = CompileRequest(
            char_ids=["naiwa"],
            gen_mode="single",
            scene_text="坐在深夜街头拉面摊木质吧台前大口吃拉面",
            style_mode="world",
            style_id="ukiyoe_woodblock",
            ratio="3:4",
        )
        tasks = compile_generation_tasks(req, self.presets)
        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertEqual(t.reference_strategy, "blank_canvas_first")
        self.assertEqual(t.canvas_size, (896, 1184))
        self.assertIn("绝对不要沿用 <image3>", t.instruction)
        self.assertIn("<image1>", t.instruction)
        self.assertEqual(len(t.reference_images), 2)  # [char_sheet, style_board]; blank canvas prepended by backend

    def test_blank_canvas_first_enforced_for_non_3x4_ratios(self) -> None:
        # Even matching affinity scene MUST use blank_canvas_first when ratio is 16:9 or 1:1
        req = CompileRequest(
            char_ids=["xiaonaiwa"],
            gen_mode="single",
            scene_text="晴空白云浅水湖面坐着听歌",
            style_mode="world",
            style_id="azure_horizon",
            ratio="16:9",
        )
        tasks = compile_generation_tasks(req, self.presets)
        self.assertEqual(tasks[0].reference_strategy, "blank_canvas_first")
        self.assertEqual(tasks[0].canvas_size, (1344, 768))

    def test_direct_style_embed_only_for_explicit_native_preset_or_empty_scene(self) -> None:
        # Arbitrary user text containing "茶" MUST NOT accidentally lock onto shuimo_ink mountain backdrop!
        req_tea = CompileRequest(
            char_ids=["naiwa"],
            gen_mode="single",
            scene_text="在奶茶店买珍珠奶茶",
            scene_preset_id="free",
            style_mode="world",
            style_id="shuimo_ink",
            ratio="3:4",
        )
        self.assertEqual(compile_generation_tasks(req_tea, self.presets)[0].reference_strategy, "blank_canvas_first")

        # Explicit native_embed scene preset at 3:4 uses fast direct embed
        pond_text = next(p["text"] for p in self.presets.scenes if p["id"] == "pond_fishing")
        req_preset = CompileRequest(
            char_ids=["naiwa"],
            gen_mode="single",
            scene_text=pond_text,
            scene_preset_id="pond_fishing",
            style_mode="world",
            style_id="impressionist_oil",
            ratio="3:4",
        )
        tasks = compile_generation_tasks(req_preset, self.presets)
        self.assertEqual(tasks[0].reference_strategy, "direct_style_embed")
        self.assertEqual(tasks[0].reference_images[0].name, "impressionist_oil.jpg")

    def test_enhance_prompt_is_idempotent_and_respects_night_scenes(self) -> None:
        style = self.presets.get_style("azure_horizon")
        once = enhance_scene_prompt("晚上吃烧烤", style=style)
        self.assertNotIn("晴空日光", once)
        twice = enhance_scene_prompt(once, style=style)
        self.assertEqual(once, twice)

    def test_lighting_conflict_auto_yields_daytime_style_and_breaks_layout_lock(self) -> None:
        # Photographic style + night conflict drops daytime photo board completely (prevents blue-sky bleed & halves VRAM!)
        req = CompileRequest(
            char_ids=["naigou"],
            gen_mode="single",
            scene_text="深夜暴雨打着透明雨伞在路灯下等公交车",
            style_mode="world",
            style_id="azure_horizon",
            ratio="3:4",
        )
        tasks = compile_generation_tasks(req, self.presets)
        t = tasks[0]
        self.assertEqual(t.reference_strategy, "custom_single_canvas")
        self.assertEqual(len(t.reference_images), 1)  # Daytime photo board dropped!
        self.assertTrue(any(c["type"] == "lighting_yielded" for c in t.conflicts_resolved))
        self.assertIn("不要出现违和的白天晴空蓝天", t.instruction)
        # Quadruped anti-floating-prop guardrail
        self.assertIn("四足", t.instruction)
        self.assertIn("绝对不要悬空漂浮", t.instruction)

        # Painterly art style + night conflict drops daylight scenery board (SYS-03) while keeping strong oil medium cues
        req_oil = CompileRequest(
            char_ids=["naigou"],
            gen_mode="single",
            scene_text="深夜暴雨打着透明雨伞在路灯下等公交车",
            style_mode="world",
            style_id="impressionist_oil",
            ratio="3:4",
        )
        t_oil = compile_generation_tasks(req_oil, self.presets)[0]
        self.assertEqual(t_oil.reference_strategy, "custom_single_canvas")
        self.assertFalse(t_oil.style_ref_is_board)
        self.assertEqual(len(t_oil.reference_images), 1)
        self.assertIn("亚麻画布", t_oil.instruction)
        self.assertIn("绝不退回3D写实照片", t_oil.instruction)

        # Night photo style + daytime prompt yields night lighting cleanly without contradictory wording
        req_day = CompileRequest(
            char_ids=["naigou"],
            gen_mode="single",
            scene_text="大晴天在草地上烤棉花糖",
            style_mode="world",
            style_id="amber_noir_film",
            ratio="3:4",
        )
        t_day = compile_generation_tasks(req_day, self.presets)[0]
        self.assertEqual(t_day.reference_strategy, "custom_single_canvas")
        self.assertIn("不要出现违和的暗夜霓虹", t_day.instruction)
        self.assertNotIn("不要出现违和的白天蓝天", t_day.instruction)
        # Quadruped guardrail without umbrella in scene must NOT inject umbrella hat!
        self.assertNotIn("雨帽", t_day.instruction)

        # style_mode="ref" without uploaded image fails cleanly instead of silent fallback
        with self.assertRaises(ValueError):
            compile_generation_tasks(
                CompileRequest(char_ids=["naiwa"], style_mode="ref", style_ref_path=None),
                self.presets,
            )

    def test_sticker_mode_ignores_scene_locations_and_all_styles(self) -> None:
        # Even with a concrete scene location word and an uploaded style_mode="ref" missing file,
        # sticker mode ALWAYS locks pure white background (#FFFFFF) and uses character sheet(s) only!
        t_loc = compile_generation_tasks(
            CompileRequest(
                char_ids=["naidan"],
                creation_type="sticker",
                scene_text="在便利店门口喝热饮",
                style_mode="ref",
                style_ref_path=None,
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_loc.reference_strategy, "solid_white_canvas")
        self.assertEqual(t_loc.canvas_color, (255, 255, 255))
        self.assertEqual(t_loc.canvas_size, (1024, 1024))
        self.assertEqual(len(t_loc.reference_images), 1)
        self.assertEqual(t_loc.style_name, "纯白表情包")
        self.assertEqual(t_loc.conflicts_resolved, [])
        self.assertIn("严格忽略上述文字中的地点、建筑或环境背景", t_loc.instruction)
        self.assertIn("绝不套用其他画风滤镜", t_loc.instruction)
        self.assertIn("绝对严禁长出任何手臂", t_loc.instruction)

        # World styles (neon / shuimo) must NOT leak onto pure-white sticker images
        for sid, forbidden in (("neon_rain_cyber", "霓虹"), ("shuimo_ink", "宣纸")):
            t_st = compile_generation_tasks(
                CompileRequest(
                    char_ids=["naiwa"],
                    creation_type="sticker",
                    style_mode="world",
                    style_id=sid,
                    ratio="1:1",
                ),
                self.presets,
            )[0]
            self.assertEqual(t_st.reference_strategy, "solid_white_canvas")
            self.assertEqual(len(t_st.reference_images), 1)
            self.assertNotIn(forbidden, t_st.instruction)
            self.assertIn("柔和立体影棚光影", t_st.instruction)

    def test_batch_and_group_multi_character_modes(self) -> None:
        req_batch = CompileRequest(
            char_ids=["naiwa", "xiaonaiwa", "naidan"],
            gen_mode="batch",
            scene_text="在雪地里堆雪人",
            style_mode="world",
            style_id="pastel_mist",
            ratio="3:4",
        )
        batch_tasks = compile_generation_tasks(req_batch, self.presets)
        self.assertEqual(len(batch_tasks), 3)
        self.assertEqual([t.label for t in batch_tasks], ["大奶蛙", "小奶蛙", "奶蛋"])

        req_group = CompileRequest(
            char_ids=["naiwa", "naifen", "naidan"],
            gen_mode="group",
            scene_text="三只并排坐在草地上野餐碰杯",
            style_mode="world",
            style_id="pastel_mist",
            ratio="3:4",
        )
        group_tasks = compile_generation_tasks(req_group, self.presets)
        self.assertEqual(len(group_tasks), 1)
        self.assertEqual(len(group_tasks[0].target_char_ids), 3)
        self.assertIn("总共恰好只有 3 只角色同框", group_tasks[0].instruction)
        self.assertIn("左侧唯一一只", group_tasks[0].instruction)
        self.assertIn("中间唯一一只", group_tasks[0].instruction)
        self.assertIn("右侧唯一一只", group_tasks[0].instruction)
        self.assertIn("不串色", group_tasks[0].instruction)

    def test_custom_style_mode_isolates_preset_style(self) -> None:
        req = CompileRequest(
            char_ids=["naidou"],
            style_mode="custom",
            custom_style_text="乐高积木拼搭微距玩具质感",
            scene_text="摆在阳光木桌上",
            ratio="4:3",
        )
        t = compile_generation_tasks(req, self.presets)[0]
        self.assertEqual(t.reference_strategy, "custom_single_canvas")
        self.assertEqual(t.canvas_size, (1184, 896))
        self.assertEqual(len(t.reference_images), 1)
        self.assertIn("乐高积木拼搭微距玩具质感", t.instruction)

    def test_prompt_enhancer_expands_short_prompts(self) -> None:
        enhanced = enhance_scene_prompt("吃火锅")
        self.assertIn("火锅", enhanced)
        self.assertGreater(len(enhanced), 20)
        # Strictly idempotent across short templates, English prompts, and long text
        self.assertEqual(enhanced, enhance_scene_prompt(enhanced))
        for kw in ("加班", "摸鱼", "喝奶茶", "露营", "滑雪", "看海", "睡觉"):
            once = enhance_scene_prompt(kw)
            self.assertEqual(once, enhance_scene_prompt(once))
        en_once = enhance_scene_prompt("drinking hot coffee by a rainy window")
        self.assertNotIn("，", en_once)
        self.assertEqual(en_once, enhance_scene_prompt(en_once))
        long_text = "一只奶蛙安静地坐在" + "古镇青石板路旁的竹椅上喝茶看细雨打湿屋檐" * 8
        self.assertEqual(long_text, enhance_scene_prompt(long_text))

    def test_compound_lighting_and_style_board_rules(self) -> None:
        # "晴朗的夜晚" -> night wins over ambient "晴朗" -> daytime azure_horizon yields!
        t_clear_night = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="在晴朗的夜晚仰望星空露营",
                style_mode="world",
                style_id="azure_horizon",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_clear_night.reference_strategy, "custom_single_canvas")
        self.assertEqual(t_clear_night.canvas_color, (24, 28, 36))
        self.assertTrue(any(c["type"] == "lighting_yielded" for c in t_clear_night.conflicts_resolved))

        # "白天逛霓虹街" -> explicit day wins over ambient "霓虹" -> neon_rain_cyber drops clashing neon board!
        t_day_neon = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="白天在热闹的霓虹灯招牌街头逛街吃冰淇淋",
                style_mode="world",
                style_id="neon_rain_cyber",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_day_neon.reference_strategy, "custom_single_canvas")
        self.assertEqual(len(t_day_neon.reference_images), 1)
        self.assertIn("不要出现违和的暗夜霓虹", t_day_neon.instruction)

        # pastel_mist natively has morning mist -> 大雾 must NOT conflict
        t_mist = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="在大雾弥漫的森林小径散步",
                style_mode="world",
                style_id="pastel_mist",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertFalse(any(c["type"] == "lighting_yielded" for c in t_mist.conflicts_resolved))

        # retro_ccd_flash works in rainy scenes without dropping board
        t_ccd = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="下雪天在街角自拍比耶",
                style_mode="world",
                style_id="retro_ccd_flash",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_ccd.reference_strategy, "blank_canvas_first")
        self.assertFalse(any(c["type"] == "lighting_yielded" for c in t_ccd.conflicts_resolved))

    def test_sticker_edge_cases_and_anatomy_guardrails(self) -> None:
        # sticker mode + style_mode="ref" without file succeeds cleanly (ignores style_mode completely)
        t_ref_ignored = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], creation_type="sticker", style_mode="ref", style_ref_path=None),
            self.presets,
        )[0]
        self.assertEqual(t_ref_ignored.reference_strategy, "solid_white_canvas")
        self.assertEqual(len(t_ref_ignored.reference_images), 1)

        # sticker mode with invalid creation_type raises ValueError
        with self.assertRaises(ValueError):
            compile_generation_tasks(
                CompileRequest(char_ids=["naiwa"], creation_type="invalid_type"),
                self.presets,
            )

        # sticker mode + world style ignores style board & studio/ink differences
        t_white_ink = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], creation_type="sticker", style_mode="world", style_id="shuimo_ink"),
            self.presets,
        )[0]
        self.assertEqual(t_white_ink.reference_strategy, "solid_white_canvas")
        self.assertIn("柔和立体影棚光影", t_white_ink.instruction)

        # Armless character with headwear + held prop keeps headwear natural and grounds held prop
        t_egg = compile_generation_tasks(
            CompileRequest(char_ids=["naidan"], scene_text="戴着草帽喝珍珠奶茶", style_id="pastel_mist"),
            self.presets,
        )[0]
        self.assertIn("头饰、头盔或眼镜自然佩戴在头部", t_egg.instruction)
        self.assertIn("自然平放在身前地面或桌面上", t_egg.instruction)

        # Quadruped naimao preserves cat tail even when both umbrella and prop are present
        t_cat = compile_generation_tasks(
            CompileRequest(char_ids=["naimao"], scene_text="雨天打着雨伞端着热牛奶", style_id="pastel_mist"),
            self.presets,
        )[0]
        self.assertIn("猫尾", t_cat.instruction)
        self.assertIn("雨帽", t_cat.instruction)
        self.assertIn("用嘴自然轻衔", t_cat.instruction)

        # Editing native_embed preset text disables direct_style_embed so new details aren't locked out
        t_edited_preset = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_preset_id="pond_fishing",
                scene_text="在睡莲池塘边开着红色小跑车漂移",
                style_mode="world",
                style_id="impressionist_oil",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_edited_preset.reference_strategy, "blank_canvas_first")

        # Duplicate char IDs deduplicated & invalid IDs strictly rejected
        t_dedup = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa", "naiwa"], gen_mode="group", scene_text="开心散步"),
            self.presets,
        )
        self.assertEqual(t_dedup[0].target_char_ids, ["naiwa"])
        with self.assertRaises(ValueError):
            compile_generation_tasks(CompileRequest(char_ids=["not_a_real_char"]), self.presets)
        with self.assertRaises(ValueError):
            compile_generation_tasks(CompileRequest(char_ids=["naiwa"], ratio="99:1"), self.presets)

    def test_split_action_and_outfit_presets_combine_and_prevent_hand_conflicts(self) -> None:
        # Style-scoped scene (shuimo_ink -> shuimo_mountain) + action (hands_on_hips) + outfit (cool_sunglasses)
        shuimo_text = next(p["text"] for p in self.presets.scenes if p["id"] == "shuimo_mountain")
        t_mix = compile_generation_tasks(
            CompileRequest(
                char_ids=["xiaonaiwa"],
                scene_preset_id="shuimo_mountain",
                scene_text=shuimo_text,
                action_preset_id="hands_on_hips",
                outfit_preset_id="cool_sunglasses",
                style_mode="world",
                style_id="shuimo_ink",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertIn("黑色墨镜", t_mix.instruction)
        self.assertIn("双手叉腰", t_mix.instruction)
        self.assertIn("青松奇石", t_mix.instruction)
        self.assertEqual(t_mix.slots_used.get("action"), "双手叉腰")
        self.assertEqual(t_mix.slots_used.get("outfit"), "酷黑墨镜")
        self.assertNotIn("绿色圆眼", t_mix.instruction)
        self.assertIn("绝对严禁在镜框上方额外画出一双露出的眼睛", t_mix.instruction)

        # Hand conflict coordination for biped:
        # 1. two-hand action (hands_behind) + one-hand prop (milk_tea) -> placed_text!
        t_two_plus_one = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                creation_type="sticker",
                action_preset_id="hands_behind",
                outfit_preset_id="milk_tea",
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertIn("身前稳稳放着一杯插着吸管的珍珠奶茶", t_two_plus_one.instruction)
        self.assertNotIn("手捧一杯", t_two_plus_one.instruction)

        # 2. one-hand action (wave_hello) + one-hand prop (umbrella) -> single-hand coordination clause!
        t_one_plus_one = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                creation_type="sticker",
                action_preset_id="wave_hello",
                outfit_preset_id="umbrella",
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertIn("另一只手", t_one_plus_one.instruction)
        self.assertIn("绝不长出多余手臂", t_one_plus_one.instruction)

        # 3. one-hand action (wave_hello) + two-hand prop (ramen_bowl) -> placed_text!
        t_one_plus_two = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                creation_type="sticker",
                action_preset_id="wave_hello",
                outfit_preset_id="ramen_bowl",
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertIn("身前稳稳摆着一大碗热气腾腾的拉面", t_one_plus_two.instruction)

        # Verify all 8 character identity anchors rely on 3-view sheets rather than conflicting eye/expression essays
        for v in self.presets.variants:
            anc = v["identity_anchor"]
            self.assertNotIn("绿色圆眼", anc, f"Hardcoded eye essay in {v['id']} breaks sunglasses/closed-eye prompts")
            self.assertNotIn("浅绿圆眼", anc)
            self.assertNotIn("绿色大眼", anc)
            self.assertNotIn("弯月眯眼", anc, f"Hardcoded expression in {v['id']} breaks sunglasses/sleeping/sad prompts")
            self.assertNotIn("开心笑嘴", anc, f"Hardcoded smile in {v['id']} breaks sad/crying prompts")

        # Sticker mode with outfit alone triggers armless guardrail cleanly
        t_sticker = compile_generation_tasks(
            CompileRequest(
                char_ids=["naidan"],
                creation_type="sticker",
                scene_text="",
                outfit_preset_id="hot_drink",
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_sticker.reference_strategy, "solid_white_canvas")
        self.assertIn("温热饮品", t_sticker.instruction)
        self.assertIn("绝对严禁长出任何手臂", t_sticker.instruction)
        self.assertNotIn("双手捧着", t_sticker.instruction)
        self.assertIn("身前地面稳稳放着", t_sticker.instruction)

        # Quadruped + ramen_bowl outfit MUST use quadruped_text (zero chopsticks!)
        t_cat_noodle = compile_generation_tasks(
            CompileRequest(
                char_ids=["naimao"],
                scene_text="",
                outfit_preset_id="ramen_bowl",
                style_mode="world",
                style_id="ukiyoe_woodblock",
                ratio="16:9",
            ),
            self.presets,
        )[0]
        self.assertNotIn("举起筷子", t_cat_noodle.instruction)
        self.assertIn("面条留在碗里绝不垂挂出口腔", t_cat_noodle.instruction)
        self.assertIn("宽眼距绿色圆眼", t_cat_noodle.instruction)
        self.assertIn("绝对不要画成闭眼普通卡通猫", t_cat_noodle.instruction)

        # When naimao sleeps (sleepy_doze + soft_blanket), open-eye lock yields cleanly!
        t_cat_sleep = compile_generation_tasks(
            CompileRequest(
                char_ids=["naimao"],
                action_preset_id="sleepy_doze",
                outfit_preset_id="soft_blanket",
                style_mode="world",
                style_id="pastel_mist",
            ),
            self.presets,
        )[0]
        self.assertNotIn("宽眼距绿色圆眼", t_cat_sleep.instruction)
        self.assertIn("无三角形猫鼻头", t_cat_sleep.instruction)

        # Quadruped + umbrella outfit uses quadruped adaptation (rain hat + leaning umbrella on ground)
        t_cat_umb = compile_generation_tasks(
            CompileRequest(
                char_ids=["naimao"],
                scene_text="",
                outfit_preset_id="umbrella",
                style_mode="world",
                style_id="pastel_mist",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertIn("透明小雨帽", t_cat_umb.instruction)
        self.assertNotIn("撑着一把", t_cat_umb.instruction)

        # Mixed-anatomy group (biped + armless) splits outfit phrasing cleanly per anatomy!
        t_mix_grp = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa", "naidan"],
                gen_mode="group",
                outfit_preset_id="gift_box",
                style_mode="world",
                style_id="pastel_mist",
                ratio="3:2",
            ),
            self.presets,
        )[0]
        self.assertIn("大奶蛙双手开心地抱着", t_mix_grp.instruction)
        self.assertIn("奶蛋身前紧贴着稳稳放有", t_mix_grp.instruction)

        # Unknown action_preset_id / outfit_preset_id strictly rejected
        with self.assertRaises(ValueError):
            compile_generation_tasks(
                CompileRequest(char_ids=["naiwa"], action_preset_id="nonexistent_action"),
                self.presets,
            )
        with self.assertRaises(ValueError):
            compile_generation_tasks(
                CompileRequest(char_ids=["naiwa"], outfit_preset_id="nonexistent_outfit"),
                self.presets,
            )

    def test_creative_free_text_guardrails_ref_transfer_and_explicit_text_intent(self) -> None:
        # 1. Armless free-text hand verbs are rewritten cleanly without losing user props/emotions
        t_naidan = compile_generation_tasks(
            CompileRequest(
                char_ids=["naidan"],
                creation_type="sticker",
                scene_text="头戴金色迷你小皇冠，双手高高举着一座闪亮金奖杯开心欢呼庆祝",
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertNotIn("双手高高举着", t_naidan.instruction)
        self.assertIn("金奖杯", t_naidan.instruction)
        self.assertIn("小皇冠", t_naidan.instruction)
        self.assertIn("身旁紧挨着稳稳放着", t_naidan.instruction)
        self.assertTrue(any(c["type"] == "anatomy_action_adapted" for c in t_naidan.conflicts_resolved))

        # 2. Quadruped naigou locks anti-black-nose & brown-paw identity even during crying scenes,
        #    and indoor desk scene adapts impressionist_oil's outdoor sunlight slot cleanly!
        t_naigou = compile_generation_tasks(
            CompileRequest(
                char_ids=["naigou"],
                scene_text="午后阳光洒进木质书房书桌，奶狗趴在书桌前对着空白试卷委屈巴巴眼眶泛泪发愁",
                style_mode="world",
                style_id="impressionist_oil",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertIn("无黑色狗鼻子", t_naigou.instruction)
        self.assertIn("棕褐色爪尖", t_naigou.instruction)
        self.assertIn("室内窗边", t_naigou.instruction)
        self.assertNotIn("印象派户外斑驳阳光", t_naigou.instruction)

        # 3. style_mode="ref" prioritizes the new scene before borrowing <image3> palette & texture
        ref_board = REPO_ROOT / "assets" / "styles" / "shuimo_ink.jpg"
        t_ref = compile_generation_tasks(
            CompileRequest(
                char_ids=["naimao"],
                scene_text="竹林石桌旁品茶赏竹",
                style_mode="ref",
                style_ref_path=ref_board,
                ratio="4:3",
            ),
            self.presets,
        )[0]
        self.assertIn("色调与媒介仅借用 <image3> 的艺术配色与纸张/笔触纹理", t_ref.instruction)
        self.assertLess(t_ref.instruction.index("竹林石桌旁品茶赏竹"), t_ref.instruction.index("<image3>"))
        self.assertIn("安静闭嘴一字微笑不露舌", t_ref.instruction)

        # 4. Biped hand-prop scenes forbid head-to-keychain fusion artifacts
        t_subway = compile_generation_tasks(
            CompileRequest(
                char_ids=["xiaonaiwa"],
                scene_text="早高峰地铁车厢里抓着头顶金属拉环站着灵魂出窍",
                style_mode="world",
                style_id="shuimo_ink",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertIn("绝不把头顶变成挂环吊饰", t_subway.instruction)

        # 5. Explicit user text intent suspends conflicting "no text" bans even on shuimo_ink!
        t_text = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="双手举着一幅宣纸条幅，上面清楚写着“带薪摸鱼”四个大字",
                style_mode="world",
                style_id="shuimo_ink",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertNotIn("绝对无书法文字", t_text.instruction)
        self.assertNotIn("绝对无任何文字", t_text.instruction)
        self.assertIn("清晰、笔画准确地呈现出画面中的指定文字内容", t_text.instruction)

        # Normal scene without text intent still strictly blocks garbled text/seals
        t_notext = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="站在江南雨巷青石桥上发呆看细雨",
                style_mode="world",
                style_id="shuimo_ink",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertIn("绝对无任何文字、字母、印章或水印", t_notext.instruction)

    def test_six_new_styles_lighting_flatness_and_no_text_clauses(self) -> None:
        # 1. luminous_watercolor, clay_stopmotion & needle_felt_craft drop daylight/scenery boards on night conflicts
        #    (custom_single_canvas, style_ref_is_board=False) while retaining strong medium cues and yielding lighting
        t_wc_night = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="深夜在河边木桥上看月亮",
                style_mode="world",
                style_id="luminous_watercolor",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_wc_night.reference_strategy, "custom_single_canvas")
        self.assertFalse(t_wc_night.style_ref_is_board)
        self.assertEqual(len(t_wc_night.reference_images), 1)
        self.assertIn("冷压全棉水彩纸", t_wc_night.instruction)
        self.assertIn("绝不退回3D写实照片", t_wc_night.instruction)
        self.assertTrue(any(c["type"] == "lighting_yielded" for c in t_wc_night.conflicts_resolved))
        self.assertEqual(t_wc_night.canvas_color, (24, 28, 36))

        for sid in ("clay_stopmotion", "needle_felt_craft"):
            t_night = compile_generation_tasks(
                CompileRequest(
                    char_ids=["naiwa"],
                    scene_text="深夜在河边木桥上看月亮",
                    style_mode="world",
                    style_id=sid,
                    ratio="3:4",
                ),
                self.presets,
            )[0]
            self.assertEqual(t_night.reference_strategy, "custom_single_canvas")
            self.assertFalse(t_night.style_ref_is_board)
            self.assertTrue(any(c["type"] == "lighting_yielded" for c in t_night.conflicts_resolved))
            self.assertEqual(t_night.canvas_color, (24, 28, 36))

        # 2. baroque_chiaroscuro yields dramatic dark lighting on daytime prompts WITHOUT mentioning "霓虹"
        t_baroque_day = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="大晴天午后在阳光草地上吃草莓蛋糕",
                style_mode="world",
                style_id="baroque_chiaroscuro",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_baroque_day.reference_strategy, "blank_canvas_first")
        self.assertTrue(t_baroque_day.style_ref_is_board)
        self.assertTrue(any(c["type"] == "lighting_yielded" for c in t_baroque_day.conflicts_resolved))
        self.assertIn("暗调戏剧聚光", t_baroque_day.instruction)
        self.assertNotIn("霓虹", t_baroque_day.instruction)

        # 3. cyanotype_blueprint, art_nouveau_litho, pixel_16bit are lighting-neutral & flat-media
        for sid in ("cyanotype_blueprint", "art_nouveau_litho", "pixel_16bit"):
            for scene_txt in ("大晴天在花园散步", "深夜在海岸灯塔下看星空"):
                t_neu = compile_generation_tasks(
                    CompileRequest(
                        char_ids=["xiaonaiwa"],
                        scene_text=scene_txt,
                        style_mode="world",
                        style_id=sid,
                        ratio="3:4",
                    ),
                    self.presets,
                )[0]
                self.assertEqual(t_neu.reference_strategy, "blank_canvas_first")
                self.assertTrue(t_neu.style_ref_is_board)
                self.assertFalse(any(c["type"] == "lighting_yielded" for c in t_neu.conflicts_resolved))

        # Flat-media styles strip "绝对无..." clauses when explicit user text is requested
        for sid in (
            "luminous_watercolor",
            "baroque_chiaroscuro",
            "cyanotype_blueprint",
            "art_nouveau_litho",
            "clay_stopmotion",
            "pixel_16bit",
        ):
            t_txt = compile_generation_tasks(
                CompileRequest(
                    char_ids=["naiwa"],
                    scene_text="举着一块木牌，上面写着“今日摸鱼”四个大字",
                    style_mode="world",
                    style_id=sid,
                    ratio="3:4",
                ),
                self.presets,
            )[0]
            self.assertNotIn("绝对无任何文字", t_txt.instruction, f"{sid} leaked no-text clause when text requested")
            self.assertNotIn("绝对无界面血条", t_txt.instruction)
            self.assertIn("清晰、笔画准确地呈现出画面中的指定文字内容", t_txt.instruction)

    def test_split_actions_and_outfits_across_all_anatomies(self) -> None:
        action_cases = [
            ("facepalm_sigh", "捂住额头", "闭眼皱眉", "垂下耳朵"),
            ("thumbs_up_wink", "竖起大拇指", "挺起光滑圆润身板", "轻扬尾巴"),
            ("point_dramatic", "单手指向前方", "微微前倾", "绝不长出多余手臂或人类手指"),
            ("hands_on_hips", "双手叉腰", "挺直光滑圆润身板", "四足稳稳挺立"),
            ("happy_cheer", "高高举起双手欢呼", "欢快地蹦跳", "四足轻快小跳"),
            ("tired_slump", "双臂无力摊在身前", "安稳软塌塌靠躺着", "四足软趴趴伏在平面上"),
        ]
        for action_id, biped_tok, armless_tok, quad_tok in action_cases:
            t_bi = compile_generation_tasks(
                CompileRequest(char_ids=["naiwa"], action_preset_id=action_id, style_id="pastel_mist"),
                self.presets,
            )[0]
            self.assertIn(biped_tok, t_bi.instruction, f"{action_id} missing biped text")

            t_arm = compile_generation_tasks(
                CompileRequest(char_ids=["naidan"], action_preset_id=action_id, style_id="pastel_mist"),
                self.presets,
            )[0]
            self.assertIn(armless_tok, t_arm.instruction, f"{action_id} missing armless text")
            self.assertIn("绝对严禁长出任何手臂", t_arm.instruction)

            t_quad = compile_generation_tasks(
                CompileRequest(char_ids=["naigou"], action_preset_id=action_id, style_id="pastel_mist"),
                self.presets,
            )[0]
            self.assertIn(quad_tok, t_quad.instruction, f"{action_id} missing quadruped text")
            self.assertIn("四足", t_quad.instruction)

        outfit_cases = [
            ("magnifier", "手里拿着一把复古圆框放大镜", "身旁立架稳稳架着", "身旁地面支架稳稳立着"),
            ("propeller_cap", "竹蜻蜓", "头顶稳稳戴着", "头顶稳稳戴着"),
            ("frying_pan", "手握一口黑色平底锅", "身前稳稳放着一口热气腾腾的黑色平底锅", "身前地面稳稳放着一口热气腾腾的黑色平底锅"),
        ]
        for outfit_id, biped_tok, armless_tok, quad_tok in outfit_cases:
            t_bi = compile_generation_tasks(
                CompileRequest(char_ids=["naiwa"], outfit_preset_id=outfit_id, style_id="pastel_mist"),
                self.presets,
            )[0]
            self.assertIn(biped_tok, t_bi.instruction, f"{outfit_id} missing biped text")

            t_arm = compile_generation_tasks(
                CompileRequest(char_ids=["naidan"], outfit_preset_id=outfit_id, style_id="pastel_mist"),
                self.presets,
            )[0]
            self.assertIn(armless_tok, t_arm.instruction, f"{outfit_id} missing armless text")
            self.assertIn("绝对严禁长出任何手臂", t_arm.instruction)

            t_quad = compile_generation_tasks(
                CompileRequest(char_ids=["naigou"], outfit_preset_id=outfit_id, style_id="pastel_mist"),
                self.presets,
            )[0]
            self.assertIn(quad_tok, t_quad.instruction, f"{outfit_id} missing quadruped text")

    def test_sticker_never_yields_on_official_or_free_scenes(self) -> None:
        for scene_id, style_id in (
            ("oil_garden", "impressionist_oil"),
            ("ukiyoe_waves", "ukiyoe_woodblock"),
            ("cyber_rain", "neon_rain_cyber"),
            ("wc_greenhouse", "luminous_watercolor"),
        ):
            sc_text = next(sc["text"] for sc in self.presets.scenes if sc["id"] == scene_id)
            t = compile_generation_tasks(
                CompileRequest(
                    char_ids=["naidan"],
                    creation_type="sticker",
                    scene_preset_id=scene_id,
                    scene_text=sc_text,
                    style_mode="world",
                    style_id=style_id,
                    ratio="1:1",
                ),
                self.presets,
            )[0]
            self.assertEqual(t.reference_strategy, "solid_white_canvas", f"{scene_id} should stay pure white")
            self.assertEqual(len(t.reference_images), 1)
            self.assertFalse(any(c["type"] == "solid_bg_yielded" for c in t.conflicts_resolved))

        t_keep = compile_generation_tasks(
            CompileRequest(
                char_ids=["naidan"],
                creation_type="sticker",
                scene_preset_id="free",
                scene_text="",
                action_preset_id="thumbs_up_wink",
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_keep.reference_strategy, "solid_white_canvas")

    def test_h3_mixed_anatomy_group_free_text_adaptation(self) -> None:
        # 1. Armless + Quadruped mixed group rewrites positive hand verbs via NON_BIPED_MIXED_HAND_VERB_RULES
        t_non_biped = compile_generation_tasks(
            CompileRequest(
                char_ids=["naidan", "naigou"],
                gen_mode="group",
                scene_text="在草地上双手举着奖杯开心合影",
                style_id="pastel_mist",
            ),
            self.presets,
        )[0]
        self.assertNotIn("双手举着", t_non_biped.instruction)
        self.assertIn("身旁紧挨着稳稳摆放着", t_non_biped.instruction)
        self.assertTrue(any(c["type"] == "anatomy_action_adapted" for c in t_non_biped.conflicts_resolved))

        # 2. Biped + Armless mixed group keeps bipeds' hand action while adding scoped grounding clause for armless
        t_mixed = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa", "naidan"],
                gen_mode="group",
                scene_text="一起举着小彩旗在草地上欢呼",
                style_id="pastel_mist",
            ),
            self.presets,
        )[0]
        self.assertIn("大奶蛙可正常做出手部动作", t_mixed.instruction)
        self.assertIn("奶蛋严格保持无手臂原貌", t_mixed.instruction)
        self.assertIn("绝不长出多余手臂或让道具悬空", t_mixed.instruction)
        self.assertTrue(any(c["type"] == "anatomy_action_adapted" for c in t_mixed.conflicts_resolved))

    def test_m12_quadruped_hand_verb_rules_ordering_and_coverage(self) -> None:
        # 1. Chopsticks matched BEFORE generic "举起" -> zero "摆放着筷子" leak
        t_chopsticks = compile_generation_tasks(
            CompileRequest(
                char_ids=["naimao"],
                scene_text="举起筷子大口吃拉面",
                style_id="ukiyoe_woodblock",
            ),
            self.presets,
        )[0]
        self.assertNotIn("举起筷子", t_chopsticks.instruction)
        self.assertNotIn("摆放着筷子", t_chopsticks.instruction)
        self.assertIn("四足乖巧趴在碗边低头", t_chopsticks.instruction)

        # 2. Umbrella matched BEFORE generic hand verbs
        t_umb = compile_generation_tasks(
            CompileRequest(
                char_ids=["naigou"],
                scene_text="雨夜撑着透明雨伞在路灯下等车",
                style_id="amber_noir_film",
            ),
            self.presets,
        )[0]
        self.assertNotIn("撑着透明雨伞", t_umb.instruction)
        self.assertIn("头戴小雨帽且身旁地面稳稳斜靠着", t_umb.instruction)

        # 3. Omitted-subject hand verb ("举着") + wave ("挥手") adapted cleanly
        t_wave = compile_generation_tasks(
            CompileRequest(
                char_ids=["naigou"],
                scene_text="举着小红旗热情挥手打招呼",
                style_id="pastel_mist",
            ),
            self.presets,
        )[0]
        self.assertNotIn("举着小红旗", t_wave.instruction)
        self.assertIn("四足乖巧待在旁边，身前稳稳摆放着", t_wave.instruction)
        self.assertIn("四足乖巧坐好并轻抬小前爪互动", t_wave.instruction)

    def test_m13_l20_style_ref_is_board_ccd_and_solid_default_fallback(self) -> None:
        # M13: style_ref_is_board=True for world blank_canvas_first vs False for style_mode="ref"
        t_world = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="坐在咖啡馆木桌旁发呆",
                style_mode="world",
                style_id="impressionist_oil",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_world.reference_strategy, "blank_canvas_first")
        self.assertTrue(t_world.style_ref_is_board)

        ref_board = REPO_ROOT / "assets" / "styles" / "shuimo_ink.jpg"
        t_user_ref = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="坐在咖啡馆木桌旁发呆",
                style_mode="ref",
                style_ref_path=ref_board,
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_user_ref.reference_strategy, "blank_canvas_first")
        self.assertFalse(t_user_ref.style_ref_is_board)

        # L20: retro_ccd_flash removed from LIGHTING_BOARD_DROP_STYLES & sticker handles style_id=None fallback
        self.assertNotIn("retro_ccd_flash", LIGHTING_BOARD_DROP_STYLES)
        t_solid_default = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                creation_type="sticker",
                style_mode="world",
                style_id=None,
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_solid_default.reference_strategy, "solid_white_canvas")

    def test_l21_presets_loader_cross_reference_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            shutil.copytree(REPO_ROOT / "presets", tmp_root / "presets")

            # Valid copy loads cleanly
            bundle = load_presets(tmp_root)
            self.assertEqual(len(bundle.styles), 18)

            def _mutate_json(fname: str, mutator) -> None:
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

            _mutate_json("styles.json", lambda d: d["styles"][0]["slots"].__setitem__("texture", "   "))
            _mutate_json("scenes.json", lambda d: d["scenes"][0].__setitem__("id", "not_free"))
            _mutate_json("scenes.json", lambda d: d["scenes"][1].__setitem__("style_id", "unknown_style"))
            _mutate_json("actions.json", lambda d: d["actions"][0].__setitem__("id", "not_none"))
            _mutate_json("outfits.json", lambda d: d["outfits"][0].__setitem__("id", "not_none"))
            _mutate_json("outfits.json", lambda d: d["outfits"][1].__setitem__("style_id", "amber_noir_film"))
            _mutate_json("variants.json", lambda d: d["variants"][0].__setitem__("default_style", "unknown_style"))
            _mutate_json("params.json", lambda d: d["defaults"].__setitem__("scene_id", "unknown_scene"))
            _mutate_json("params.json", lambda d: d["defaults"].__setitem__("outfit_id", "unknown_outfit"))
            _mutate_json("params.json", lambda d: d["defaults"].__setitem__("creation_type", "unknown_type"))

    def test_naigou_face_guardrail_and_craft_material_board_drop(self) -> None:
        # Normal rainy night scene keeps naigou's no-nose + crescent eyes + visible happy mouth + anti-profile lock
        t_rain = compile_generation_tasks(
            CompileRequest(
                char_ids=["naigou"],
                scene_text="深夜下着小雨的便利店门口湿漉漉人行道上",
                outfit_preset_id="raincoat",
                style_mode="world",
                style_id="azure_horizon",
                ratio="4:3",
            ),
            self.presets,
        )[0]
        self.assertIn("无黑色狗鼻子", t_rain.instruction)
        self.assertIn("弯月眯眼", t_rain.instruction)
        self.assertIn("笑嘴", t_rain.instruction)
        self.assertIn("纯侧面", t_rain.instruction)

        # Sad/crying scene MUST NOT force a happy open smile, while still forbidding black/brown noses & pure profiles
        t_sad = compile_generation_tasks(
            CompileRequest(
                char_ids=["naigou"],
                scene_text="坐在窗边委屈巴巴眼眶泛泪叹气",
                style_mode="world",
                style_id="amber_noir_film",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertIn("无黑色狗鼻子", t_sad.instruction)
        self.assertIn("纯侧面", t_sad.instruction)
        self.assertNotIn("开心张嘴笑嘴型", t_sad.instruction)

        # Craft styles drop studio wording in slots.json & drop scenery boards on free group scenes
        for sid in ("clay_stopmotion", "needle_felt_craft"):
            st = self.presets.get_style(sid, strict=True)
            self.assertNotIn("影棚", st["slots"]["lighting"])
            self.assertNotIn("摄影棚", st["slots"]["lighting"])

        t_clay = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa", "naidan", "naimao"],
                gen_mode="group",
                style_mode="world",
                style_id="clay_stopmotion",
                scene_text="三位好朋友一起围在野餐红白格子布上分享切开的大西瓜，大奶蛙开心举起一块西瓜，阳光明媚的草地公园",
                ratio="16:9",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_clay.reference_strategy, "custom_single_canvas")
        self.assertFalse(t_clay.style_ref_is_board)
        self.assertEqual(len(t_clay.reference_images), 3)
        self.assertIn("四条短腿稳稳着地绝不抬爪抱物", t_clay.instruction)
        self.assertIn("绝不是纯色摄影棚背景墙", t_clay.instruction)
        self.assertIn("圆顶无动物耳", t_clay.instruction)
        self.assertLess(len(t_clay.instruction), 780)

    def test_earless_vs_eared_group_guardrail(self) -> None:
        # Earless chars sharing a group frame with an eared char (naimao/naigou/naishu) get "圆顶无动物耳"
        t_mixed = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa", "naidan", "naimao"],
                gen_mode="group",
                scene_text="三位好朋友一起坐在草地公园吃水果",
                style_mode="world",
                style_id="pastel_mist",
                ratio="16:9",
            ),
            self.presets,
        )[0]
        self.assertIn("，圆顶无动物耳", t_mixed.instruction)
        self.assertGreaterEqual(t_mixed.instruction.count("圆顶无动物耳"), 2)

        # Pure earless group MUST omit the extra clause
        t_earless = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa", "naidan"],
                gen_mode="group",
                scene_text="两位好朋友一起坐在草地公园喝水",
                style_mode="world",
                style_id="pastel_mist",
                ratio="16:9",
            ),
            self.presets,
        )[0]
        self.assertNotIn("圆顶无动物耳", t_earless.instruction)

    def test_stage2_compiler_and_presets_regressions(self) -> None:
        # CP-01: naigou sunglasses / sleep / sleep+headphones omit crescent smile and crying wording
        for aid, oid in (("none", "cool_sunglasses"), ("sleepy_doze", "soft_blanket"), ("sleepy_doze", "headphones")):
            t = compile_generation_tasks(
                CompileRequest(char_ids=["naigou"], action_preset_id=aid, outfit_preset_id=oid, style_id="pastel_mist"),
                self.presets,
            )[0]
            self.assertNotIn("弯月眯眼", t.instruction, f"{aid}+{oid}")
            self.assertNotIn("开心笑嘴", t.instruction, f"{aid}+{oid}")
            self.assertNotIn("开心张嘴笑嘴型", t.instruction, f"{aid}+{oid}")
            self.assertNotIn("即使表达委屈、流泪等情绪", t.instruction, f"{aid}+{oid}")
            self.assertIn("无黑色狗鼻子", t.instruction, f"{aid}+{oid}")

        # CP-02: craft material board-drop does not ban pine/mushrooms when requested by preset or free text
        woodland_text = next(sc["text"] for sc in self.presets.scenes if sc["id"] == "clay_woodland")
        felt_cottage_text = next(sc["text"] for sc in self.presets.scenes if sc["id"] == "felt_cottage")
        for sid, sc_id, sc_txt, ratio in (
            ("clay_stopmotion", "clay_woodland", woodland_text, "16:9"),
            ("needle_felt_craft", "felt_cottage", felt_cottage_text, "3:4"),
            ("clay_stopmotion", "free", "在松树林里采蘑菇", "3:4"),
        ):
            t = compile_generation_tasks(
                CompileRequest(char_ids=["naiwa"], style_id=sid, scene_preset_id=sc_id, scene_text=sc_txt, ratio=ratio),
                self.presets,
            )[0]
            self.assertNotIn("无松树蘑菇", t.instruction, f"{sid}/{sc_id}")
            self.assertIn("不要照搬无关背景装饰物", t.instruction, f"{sid}/{sc_id}")

        # CP-03: hand-verb regex edge cases
        t_chop_passive = compile_generation_tasks(
            CompileRequest(char_ids=["naigou"], scene_text="桌上摆着一双筷子", style_id="pastel_mist"),
            self.presets,
        )[0]
        self.assertIn("桌上摆着一双筷子", t_chop_passive.instruction)

        t_chop_long = compile_generation_tasks(
            CompileRequest(char_ids=["naigou"], scene_text="用右手拿着一双长长的木质筷子", style_id="pastel_mist"),
            self.presets,
        )[0]
        self.assertNotIn("拿着", t_chop_long.instruction)
        self.assertIn("四足乖巧趴在碗边低头", t_chop_long.instruction)

        for ch_id in ("naidan", "naigou"):
            t_neg_umb = compile_generation_tasks(
                CompileRequest(char_ids=[ch_id], scene_text="不打伞在屋檐下躲雨", style_id="pastel_mist"),
                self.presets,
            )[0]
            self.assertIn("不打伞在屋檐下躲雨", t_neg_umb.instruction, ch_id)

        t_abs_hold = compile_generation_tasks(
            CompileRequest(char_ids=["naidan"], scene_text="抱着希望看向远方", style_id="pastel_mist"),
            self.presets,
        )[0]
        self.assertIn("抱着希望看向远方", t_abs_hold.instruction)

        t_arm_chop = compile_generation_tasks(
            CompileRequest(char_ids=["naidan"], scene_text="举起筷子吃拉面", style_id="pastel_mist"),
            self.presets,
        )[0]
        self.assertIn("身旁放着筷子并低头凑近碗边", t_arm_chop.instruction)

        t_arm_pick = compile_generation_tasks(
            CompileRequest(char_ids=["naidan"], scene_text="拿起咖啡杯", style_id="pastel_mist"),
            self.presets,
        )[0]
        self.assertNotIn("拿起咖啡杯", t_arm_pick.instruction)
        self.assertIn("身旁紧挨着稳稳放着咖啡杯", t_arm_pick.instruction)

        t_mix_passive = compile_generation_tasks(
            CompileRequest(char_ids=["naidan", "naigou"], gen_mode="group", scene_text="放着筷子在地上", style_id="pastel_mist"),
            self.presets,
        )[0]
        self.assertIn("放着筷子在地上", t_mix_passive.instruction)

        # CP-04: custom biped with empty anatomy_hint produces zero double punctuation
        custom_empty = [{
            "id": "custom_empty_hint", "name": "奶测试", "en_name": "custom_empty_hint",
            "anatomy": "biped", "sheet_path": "assets/characters/naiwa/sheet.png",
            "thumb_path": "assets/characters/naiwa/front.png", "sample_image": "assets/characters/naiwa/front.png",
            "identity_anchor": "名为奶测试的自创角色", "anatomy_hint": "", "default_style": "amber_noir_film",
            "is_custom": True,
        }]
        ref_board = REPO_ROOT / "assets" / "styles" / "shuimo_ink.jpg"
        for sm in ("world", "custom", "ref"):
            for ct in ("scene", "sticker"):
                t = compile_generation_tasks(
                    CompileRequest(
                        char_ids=["custom_empty_hint"], style_mode=sm, style_id="amber_noir_film",
                        style_ref_path=ref_board if sm == "ref" else None, scene_text="", creation_type=ct,
                    ),
                    self.presets,
                    custom_chars=custom_empty,
                )[0]
                self.assertNotIn("；；", t.instruction, f"{sm}/ct={ct}")
                self.assertNotIn("；，", t.instruction, f"{sm}/ct={ct}")

        # CP-06: strict compiler input validation & whitespace style_id normalization
        with self.assertRaises(ValueError):
            compile_generation_tasks(CompileRequest(char_ids=["naiwa"], style_mode="bogus"), self.presets)
        with self.assertRaises(ValueError):
            compile_generation_tasks(CompileRequest(char_ids=["naiwa"], gen_mode="bogus"), self.presets)
        with self.assertRaises(ValueError):
            compile_generation_tasks(
                CompileRequest(char_ids=["naiwa", "xiaonaiwa", "naidan", "naishu", "naidou"], gen_mode="group"),
                self.presets,
            )
        t_ws_style = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], style_mode="world", style_id="   "),
            self.presets,
        )[0]
        self.assertEqual(t_ws_style.style_name, self.presets.get_style(self.presets.defaults["style_id"])["name"])

        # CP-08: indoor craft styles avoid duplicating "室内"
        for sid in ("needle_felt_craft", "clay_stopmotion"):
            t_in = compile_generation_tasks(
                CompileRequest(char_ids=["naiwa"], style_id=sid, scene_text="坐在室内书桌前发呆"),
                self.presets,
            )[0]
            self.assertNotIn("室内窗边日光或室内", t_in.instruction, sid)
        t_oil_in = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], style_id="impressionist_oil", scene_text="坐在室内书桌前发呆"),
            self.presets,
        )[0]
        self.assertIn("室内窗边", t_oil_in.instruction)

        # CP-10: bare 火锅店 avoids hand-prop guardrail; group anchors trim duplicate name & dangling suffix
        t_shop = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], scene_text="在火锅店门口拍照", style_id="pastel_mist"),
            self.presets,
        )[0]
        self.assertNotIn("双臂自然持物动作", t_shop.instruction)
        t_grp = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa", "naidan", "naigou"], gen_mode="group", scene_text="坐在草地上", style_id="pastel_mist"),
            self.presets,
        )[0]
        self.assertNotIn("大奶蛙（大奶蛙", t_grp.instruction)
        self.assertNotIn("五官位置）", t_grp.instruction)

        # CP-11: bare 牌匾 does not trigger explicit text intent, while 牌匾上写 does
        t_plaque_bg = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], scene_text="在牌匾下站着拍照", style_id="shuimo_ink"),
            self.presets,
        )[0]
        self.assertIn("绝对无任何文字、字母、印章或水印", t_plaque_bg.instruction)
        t_plaque_txt = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], scene_text="牌匾上写着“茶馆”", style_id="shuimo_ink"),
            self.presets,
        )[0]
        self.assertIn("清晰、笔画准确地呈现出画面中的指定文字内容", t_plaque_txt.instruction)

    def test_cp05_presets_loader_mutation_safety_and_strict_validation(self) -> None:
        fresh = load_presets(REPO_ROOT)
        pub = fresh.to_public_dict()
        pub["variants"][0]["name"] = "MUTATED"
        pub["custom_template"]["base_options"].append("evil")
        self.assertNotEqual(fresh.variants[0]["name"], "MUTATED")
        self.assertNotIn("evil", fresh.custom_template["base_options"])
        got = fresh.get_variant("naiwa")
        got["name"] = "MUTATED_GET"
        self.assertNotEqual(fresh.get_variant("naiwa")["name"], "MUTATED_GET")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            shutil.copytree(REPO_ROOT / "presets", tmp_root / "presets")

            def _write_raw(fname: str, content: str, expect_exc=ValueError) -> None:
                p = tmp_root / "presets" / fname
                orig = p.read_text(encoding="utf-8")
                try:
                    p.write_text(content, encoding="utf-8")
                    with self.assertRaises(expect_exc, msg=f"Expected {expect_exc.__name__} for {fname}"):
                        load_presets(tmp_root)
                finally:
                    p.write_text(orig, encoding="utf-8")

            def _mutate(fname: str, mutator) -> None:
                p = tmp_root / "presets" / fname
                data = json.loads(p.read_text(encoding="utf-8"))
                mutator(data)
                _write_raw(fname, json.dumps(data, ensure_ascii=False))

            _write_raw("params.json", "[]")
            _write_raw("scenes.json", json.dumps({"schema_version": "2.0", "scenes": []}, ensure_ascii=False))
            _mutate("variants.json", lambda d: d["variants"][0].__setitem__("anatomy", "centaur"))
            _mutate("variants.json", lambda d: d["variants"][1].__setitem__("id", d["variants"][0]["id"]))
            _mutate("scenes.json", lambda d: d["scenes"][1].__setitem__("char_id", "naiwa"))
            _mutate("scenes.json", lambda d: d["scenes"][1].__setitem__("text", "   "))
            _mutate("actions.json", lambda d: d["actions"][1].__setitem__("style_id", "amber_noir_film"))
            _mutate("actions.json", lambda d: d["actions"][1].__setitem__("char_id", "naiwa"))
            _mutate("actions.json", lambda d: d["actions"][1].__setitem__("id", d["actions"][0]["id"]))
            _mutate("params.json", lambda d: d["aspect_ratios"][0].__setitem__("width", True))
            _mutate("params.json", lambda d: d.__setitem__("generation_counts", []))
            _mutate("params.json", lambda d: d["defaults"].__setitem__("channel", "unknown_channel"))
            _mutate("params.json", lambda d: d["defaults"].__setitem__("gen_count", 99))
            _mutate("params.json", lambda d: d["defaults"].pop("char_id"))

    def test_e2e_swarm_anatomy_and_quality_advisory_regressions(self) -> None:
        # A-01 / A-02: single-char earless & biped humanization guardrails without leaking "圆顶无动物耳"
        t_c06 = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="夜晚街角温暖的小书店橱窗前观察橱窗里的复古地球仪",
                outfit_preset_id="magnifier",
                style_mode="ref",
                style_ref_path=REPO_ROOT / "assets" / "styles" / "cyanotype_blueprint.jpg",
                ratio="2:3",
            ),
            self.presets,
        )[0]
        # R3 (R-C03) + R4 (monochrome ref omits "浅绿" while keeping positive cartoon geometry lock)
        self.assertIn("保持参考图标志性宽眼距圆圈眼、简洁平面一字小嘴与圆润光滑卡通面部", t_c06.instruction)
        self.assertNotIn("浅绿圆圈眼", t_c06.instruction)
        self.assertIn("光头圆顶无发无服饰", t_c06.instruction)
        self.assertNotIn("鼻子", t_c06.instruction)
        self.assertNotIn("鼻孔", t_c06.instruction)
        self.assertNotIn("粗眉", t_c06.instruction)
        self.assertNotIn("写实眼皮", t_c06.instruction)
        self.assertNotIn("人类头发", t_c06.instruction)
        self.assertNotIn("圆顶无动物耳", t_c06.instruction)
        self.assertIn("复古圆框放大镜", t_c06.instruction)
        self.assertNotIn("小侦探", t_c06.instruction)

        # Explicitly mentioning hair or clothing suppresses the matching positive clause
        t_hair_cloth = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="戴着假发穿着雨衣在雨中散步",
                style_mode="world",
                style_id="pastel_mist",
            ),
            self.presets,
        )[0]
        self.assertNotIn("光头圆顶无发", t_hair_cloth.instruction)
        self.assertNotIn("无服饰", t_hair_cloth.instruction)
        self.assertIn("保持参考图标志性宽眼距浅绿圆圈眼", t_hair_cloth.instruction)

        # Eye occlusion/change omits green circle eyes while keeping smooth noseless cartoon lock
        t_closed = compile_generation_tasks(
            CompileRequest(
                char_ids=["naifen"],
                action_preset_id="sleepy_doze",
                outfit_preset_id="soft_blanket",
                scene_text="在沙发上打盹",
                style_id="pastel_mist",
            ),
            self.presets,
        )[0]
        self.assertNotIn("浅绿圆圈眼", t_closed.instruction)
        self.assertIn("光滑无鼻卡通脸", t_closed.instruction)
        self.assertIn("光头圆顶无发", t_closed.instruction)

        # Eared single biped (naishu) omits bald lock while still guarding cartoon face without forcing flat mouth
        t_naishu = compile_generation_tasks(
            CompileRequest(char_ids=["naishu"], scene_text="在图书馆看书", style_id="pastel_mist"),
            self.presets,
        )[0]
        self.assertNotIn("光头圆顶无发", t_naishu.instruction)
        self.assertIn("圆润光滑卡通面部", t_naishu.instruction)
        self.assertNotIn("简洁平面一字小嘴", t_naishu.instruction)

        # A-02: strong emotion on turbo emits non-blocking quality_advisory; base omits it
        t_adv_action = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                action_preset_id="facepalm_sigh",
                scene_text="在咖啡馆坐着",
                style_id="pastel_mist",
                quality="turbo",
            ),
            self.presets,
        )[0]
        adv = [c for c in t_adv_action.conflicts_resolved if c["type"] == "quality_advisory"]
        self.assertEqual(len(adv), 1)
        self.assertEqual(adv[0]["override_key"], "use_base_quality")
        self.assertEqual(adv[0]["override_label"], "改用标准精绘")

        t_adv_kw = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="雨夜崩溃大哭",
                style_id="pastel_mist",
                quality="turbo",
            ),
            self.presets,
        )[0]
        self.assertTrue(any(c["type"] == "quality_advisory" for c in t_adv_kw.conflicts_resolved))

        t_adv_base = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                action_preset_id="facepalm_sigh",
                scene_text="在咖啡馆坐着",
                style_id="pastel_mist",
                quality="base",
            ),
            self.presets,
        )[0]
        self.assertFalse(any(c["type"] == "quality_advisory" for c in t_adv_base.conflicts_resolved))

        # A-03 & R3 (R-C11): custom 3-view sheet template decouples body color & separates frontal / 45° / 90° profile
        tpl_pat = self.presets.custom_template["sheet_prompt_pattern"]
        self.assertIn("不要沿用 <image1> 原有体色", tpl_pat)
        self.assertIn("全身主色与外形特征：{trait}", tpl_pat)
        self.assertIn("45°", tpl_pat)
        self.assertIn("严禁复制右侧图片", tpl_pat)
        self.assertIn("90°", tpl_pat)

        # A-04: hands_behind does not trigger hand-prop guardrail
        t_behind = compile_generation_tasks(
            CompileRequest(
                char_ids=["xiaonaiwa"],
                action_preset_id="hands_behind",
                scene_text="站在山坡上看云",
                style_id="shuimo_ink",
            ),
            self.presets,
        )[0]
        self.assertNotIn("双臂自然持物动作", t_behind.instruction)

        # A-05 + SYS-10: armless wave removes duplicate mood adverbs, omits redundant item clause,
        # and creation_type="sticker" explicitly instructs ignoring location backgrounds
        t_c02 = compile_generation_tasks(
            CompileRequest(
                char_ids=["naidan"],
                creation_type="sticker",
                action_preset_id="wave_hello",
                outfit_preset_id="cool_sunglasses",
                scene_text="站在便利店门口开心挥手",
                style_id="pixel_16bit",
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertNotIn("开心欢快地", t_c02.instruction)
        self.assertIn("欢快地微微侧倾圆润身子", t_c02.instruction)
        self.assertNotIn("物品自然平放在身前地面或桌面上", t_c02.instruction)
        self.assertIn("严格忽略上述文字中的地点、建筑或环境背景", t_c02.instruction)
        self.assertIn("绝不绘制门窗、店铺", t_c02.instruction)

        # SYS-10: ramen_bowl + hotpot rewrites "拉面" to "热腾腾的火锅与面条"
        for cid in ("naiwa", "naidan", "naimao"):
            t_hp = compile_generation_tasks(
                CompileRequest(
                    char_ids=[cid],
                    outfit_preset_id="ramen_bowl",
                    scene_text="在热气腾腾的火锅店桌前聚餐",
                    style_id="retro_ccd_flash",
                ),
                self.presets,
            )[0]
            self.assertIn("热腾腾的火锅与面条", t_hp.instruction, cid)
            self.assertNotIn("拉面", t_hp.instruction, cid)

        # A-07 / A-12: naigou normal smile locks clean white teeth bands; A-11: naimao locks matte flat eyes & closed smile
        t_ng_smile = compile_generation_tasks(
            CompileRequest(char_ids=["naigou"], scene_text="在草地开心散步", style_id="pastel_mist"),
            self.presets,
        )[0]
        self.assertIn("上下两排简洁白牙带配小舌头，绝不画成密集网格状牙齿", t_ng_smile.instruction)

        t_nm_grp = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa", "naigou", "naimao"],
                gen_mode="group",
                scene_text="一起在公园草地上合影",
                style_id="pastel_mist",
                ratio="16:9",
            ),
            self.presets,
        )[0]
        self.assertIn("宽眼距绿色圆眼", t_nm_grp.instruction)
        self.assertIn("哑光浅绿圆圈眼配纯黑瞳孔（无写实高光）、安静闭嘴一字微笑不露舌", t_nm_grp.instruction)
        self.assertIn("绝对不要画成闭眼普通卡通猫", t_nm_grp.instruction)

        # A-08: umbrella on armless/quadruped keeps rain hat + leaning umbrella on ground
        for cid in ("naidan", "naigou"):
            t_umb = compile_generation_tasks(
                CompileRequest(
                    char_ids=[cid],
                    outfit_preset_id="umbrella",
                    scene_text="夜晚站在屋檐下避雨",
                    style_id="ukiyoe_woodblock",
                ),
                self.presets,
            )[0]
            self.assertIn("透明小雨帽", t_umb.instruction, cid)

        # milk_tea keeps open wide-set green eyes
        t_tea = compile_generation_tasks(
            CompileRequest(char_ids=["naifen"], outfit_preset_id="milk_tea", style_id="pastel_mist"),
            self.presets,
        )[0]
        self.assertIn("珍珠奶茶", t_tea.instruction)
        self.assertNotIn("闭眼弯月眯眼", t_tea.instruction)
        self.assertIn("保持参考图标志性宽眼距浅绿圆圈眼", t_tea.instruction)

        # soft_blanket & headphones with sleepy_doze keep clean armless/quadruped phrasing
        for oid in ("soft_blanket", "headphones"):
            t_arm = compile_generation_tasks(
                CompileRequest(char_ids=["naidan"], action_preset_id="sleepy_doze", outfit_preset_id=oid, style_id="pastel_mist"),
                self.presets,
            )[0]
            t_quad = compile_generation_tasks(
                CompileRequest(char_ids=["naigou"], action_preset_id="sleepy_doze", outfit_preset_id=oid, style_id="pastel_mist"),
                self.presets,
            )[0]
            self.assertIn("无手臂光滑圆润体态", t_arm.instruction, oid)
            self.assertIn("四足", t_quad.instruction, oid)

        # Closed-eye guardrail: enforces symmetrical closed curved lines, omits on wink or sunglasses
        t_sleep_sticker = compile_generation_tasks(
            CompileRequest(
                char_ids=["naidan"],
                creation_type="sticker",
                action_preset_id="sleepy_doze",
                outfit_preset_id="headphones",
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertIn("左右双眼必须同时完全闭合为两条对称简洁的深色下弯弧线", t_sleep_sticker.instruction)
        self.assertIn("睁一只眼闭一只眼", t_sleep_sticker.instruction)
        self.assertIn("残留绿圈眼珠", t_sleep_sticker.instruction)

        t_wink = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                creation_type="sticker",
                action_preset_id="thumbs_up_wink",
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertNotIn("左右双眼必须同时完全闭合", t_wink.instruction)

        t_sleep_sunglasses = compile_generation_tasks(
            CompileRequest(
                char_ids=["naidan"],
                creation_type="sticker",
                action_preset_id="sleepy_doze",
                outfit_preset_id="cool_sunglasses",
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertNotIn("左右双眼必须同时完全闭合", t_sleep_sunglasses.instruction)
        self.assertIn("墨镜或眼部护具必须端正", t_sleep_sunglasses.instruction)

    def test_sys02_ref_visual_cues_and_sys03_painting_board_drop(self) -> None:
        # SYS-02 / R3 (R-C06): cyanotype_blueprint.jpg prioritizes new scene before borrowing duo-tone texture,
        # keeps style_ref_is_board=False, avoids over-banning words and avoids leaking scenery nouns
        cyano_path = REPO_ROOT / "assets" / "styles" / "cyanotype_blueprint.jpg"
        t_cyano = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="夜晚街角温暖的小书店橱窗前观察橱窗里的复古地球仪",
                style_mode="ref",
                style_ref_path=cyano_path,
                ratio="2:3",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_cyano.reference_strategy, "blank_canvas_first")
        self.assertFalse(t_cyano.style_ref_is_board)
        self.assertIn("普鲁士深蓝与象牙白双色蓝晒套印及粗纹棉纸肌理表现", t_cyano.instruction)
        self.assertIn("构图严格服从新场景描述", t_cyano.instruction)
        self.assertIn("色调与媒介仅借用 <image3>", t_cyano.instruction)
        self.assertLess(t_cyano.instruction.index("复古地球仪"), t_cyano.instruction.index("<image3>"))
        self.assertNotIn("绝不退回全彩", t_cyano.instruction)
        self.assertNotIn("蕨类", t_cyano.instruction)
        self.assertTrue(t_cyano.slots_used.get("style_cues"))

        # Monochrome ink ref also produces monochrome cues; nonexistent/corrupt path fails gracefully in cue extractor
        shuimo_path = REPO_ROOT / "assets" / "styles" / "shuimo_ink.jpg"
        t_ink = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="竹林品茶",
                style_mode="ref",
                style_ref_path=shuimo_path,
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertIn("黑白水墨", t_ink.instruction)

        # SYS-03: watercolor & oil drop daylight boards ONLY when lighting yields; non-conflict keeps board
        for sid, cue in (
            ("luminous_watercolor", "冷压全棉水彩纸"),
            ("impressionist_oil", "亚麻画布"),
        ):
            t_conflict = compile_generation_tasks(
                CompileRequest(
                    char_ids=["naiwa"],
                    scene_text="雨后傍晚的街角咖啡馆外木桌旁",
                    style_mode="world",
                    style_id=sid,
                    ratio="3:4",
                ),
                self.presets,
            )[0]
            self.assertEqual(t_conflict.reference_strategy, "custom_single_canvas", sid)
            self.assertFalse(t_conflict.style_ref_is_board, sid)
            self.assertEqual(len(t_conflict.reference_images), 1, sid)
            self.assertIn(cue, t_conflict.instruction, sid)
            self.assertIn("绝不退回3D写实照片", t_conflict.instruction, sid)
            self.assertTrue(any(c["type"] == "lighting_yielded" for c in t_conflict.conflicts_resolved), sid)

            t_harmonious = compile_generation_tasks(
                CompileRequest(
                    char_ids=["naiwa"],
                    scene_text="在阳光明媚的花园木桌旁看书",
                    style_mode="world",
                    style_id=sid,
                    ratio="3:4",
                ),
                self.presets,
            )[0]
            self.assertEqual(t_harmonious.reference_strategy, "blank_canvas_first", sid)
            self.assertTrue(t_harmonious.style_ref_is_board, sid)
            self.assertEqual(len(t_harmonious.reference_images), 2, sid)

    def test_r4_watercolor_sunset_mono_ref_character_and_custom_scene_richness(self) -> None:
        # 1. R3-C08b: luminous_watercolor sunset conflict removes blank-paper phrase and uses muted dusk canvas
        t_wc_sunset = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="雨后傍晚的街角咖啡馆外木桌旁，桌上放着一杯热拿铁和一块草莓蛋糕",
                style_mode="world",
                style_id="luminous_watercolor",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_wc_sunset.reference_strategy, "custom_single_canvas")
        self.assertEqual(t_wc_sunset.canvas_color, (168, 138, 128))
        self.assertNotIn("纸白留白", t_wc_sunset.instruction)
        self.assertIn("完整铺满画幅的丰富水彩环境背景与建筑街景光影层次", t_wc_sunset.instruction)

        # Night conflict still keeps dark navy canvas (24, 28, 36)
        t_wc_night = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="深夜在河边木桥上看月亮",
                style_mode="world",
                style_id="luminous_watercolor",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_wc_night.canvas_color, (24, 28, 36))

        # 2. R3-C06: monochrome cyanotype uploaded ref converts character body colors into Prussian blue & ivory
        cyano_path = REPO_ROOT / "assets" / "styles" / "cyanotype_blueprint.jpg"
        t_cyano = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="夜晚街角温暖的小书店橱窗前观察橱窗里的复古地球仪",
                style_mode="ref",
                style_ref_path=cyano_path,
                ratio="2:3",
            ),
            self.presets,
        )[0]
        self.assertIn("角色全身（包括躯干、肚皮、手脚与双眼）必须与整幅背景一起彻底转为参考图的普鲁士深蓝与象牙白双色印画阶调", t_cyano.instruction)
        self.assertIn("不保留原图暖黄或彩色皮肤", t_cyano.instruction)
        self.assertIn("宽眼距圆圈眼", t_cyano.instruction)
        self.assertNotIn("浅绿圆圈眼", t_cyano.instruction)

        # Generic monochrome ref (shuimo_ink) uses generic monochrome tone wording
        shuimo_path = REPO_ROOT / "assets" / "styles" / "shuimo_ink.jpg"
        t_ink = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="竹林品茶",
                style_mode="ref",
                style_ref_path=shuimo_path,
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertIn("彻底转为上述单色/双色印画阶调", t_ink.instruction)
        self.assertNotIn("浅绿圆圈眼", t_ink.instruction)

        # Color uploaded ref keeps normal character color anchors and "浅绿圆圈眼"
        color_ref = REPO_ROOT / "assets" / "styles" / "risograph_zine.jpg"
        t_color_ref = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="在公园野餐",
                style_mode="ref",
                style_ref_path=color_ref,
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertNotIn("不保留原图暖黄或彩色皮肤", t_color_ref.instruction)
        self.assertIn("浅绿圆圈眼", t_color_ref.instruction)

        # 3. C05a/C05b: armless guardrail no longer suppresses scene props; custom style enriches scene props
        t_picnic = compile_generation_tasks(
            CompileRequest(
                char_ids=["naidou"],
                style_mode="custom",
                custom_style_text="清新手绘赛璐璐动画质感",
                scene_text="阳光明媚的草坡野餐",
                ratio="4:3",
            ),
            self.presets,
        )[0]
        self.assertNotIn("不添未提及物品", t_picnic.instruction)
        self.assertIn("角色身上不添多余手持或穿戴配件", t_picnic.instruction)
        self.assertIn("场景环境与配套生活道具（紧扣上述场景主题）自然丰富完整", t_picnic.instruction)

    def test_r5_naifen_doll_face_and_oil_face_softening(self) -> None:
        # R5 (R3-C03): pure positive matte doll-face lock + background/face texture separation for oil styles
        t_c03 = compile_generation_tasks(
            CompileRequest(
                char_ids=["naifen"],
                scene_text="正午阳光明媚的户外海边木栈道，微风吹拂海浪闪亮",
                outfit_preset_id="milk_tea",
                style_mode="world",
                style_id="baroque_chiaroscuro",
                ratio="9:16",
            ),
            self.presets,
        )[0]
        self.assertIn("严格保持柔粉色皮肤与深灰色手脚不串色", t_c03.instruction)
        self.assertIn("面部如洁净哑光粉彩盲盒小玩偶般平滑柔和", t_c03.instruction)
        self.assertIn("两只小巧哑光浅绿圆圈眼（眼内带有清晰圆润的纯黑瞳孔）贴近头部两侧宽眼距平贴排列", t_c03.instruction)
        self.assertIn("保持参考图标志性宽眼距浅绿圆圈眼、简洁平面一字小嘴与圆润光滑卡通面部", t_c03.instruction)
        self.assertIn("背景与环境展现古典油画笔触肌理，主角身躯与面部采用柔和平滑的绘本平涂哑光粉彩质地，保持简洁软萌卡通玩偶神态", t_c03.instruction)
        for forbidden in ("眼窝", "下巴", "肉感", "人鼻", "鼻子", "鼻孔", "粗眉", "写实眼皮"):
            self.assertNotIn(forbidden, t_c03.instruction)

        # impressionist_oil board-drop (lighting conflict) and blank_canvas_first (no conflict) both include softening clause
        t_oil_drop = compile_generation_tasks(
            CompileRequest(
                char_ids=["naifen"],
                scene_text="雨后傍晚街角咖啡馆外坐着喝茶",
                style_mode="world",
                style_id="impressionist_oil",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_oil_drop.reference_strategy, "custom_single_canvas")
        self.assertIn("主角身躯与面部采用柔和平滑的绘本平涂哑光粉彩质地", t_oil_drop.instruction)

        t_oil_keep = compile_generation_tasks(
            CompileRequest(
                char_ids=["naifen"],
                scene_text="正午花园阳光下散步",
                style_mode="world",
                style_id="impressionist_oil",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_oil_keep.reference_strategy, "blank_canvas_first")
        self.assertIn("主角身躯与面部采用柔和平滑的绘本平涂哑光粉彩质地", t_oil_keep.instruction)

        # Eye-change (sleep/sunglasses) & monochrome uploaded ref omit naifen's color doll-eye lock
        t_naifen_sleep = compile_generation_tasks(
            CompileRequest(
                char_ids=["naifen"],
                action_preset_id="sleepy_doze",
                outfit_preset_id="soft_blanket",
                scene_text="在沙发上打盹",
                style_id="pastel_mist",
            ),
            self.presets,
        )[0]
        self.assertNotIn("纯黑瞳孔", t_naifen_sleep.instruction)
        self.assertNotIn("主角身躯与面部采用柔和平滑的绘本平涂哑光粉彩质地", t_naifen_sleep.instruction)

        t_naifen_mono = compile_generation_tasks(
            CompileRequest(
                char_ids=["naifen"],
                scene_text="夜晚书店观察地球仪",
                style_mode="ref",
                style_ref_path=REPO_ROOT / "assets" / "styles" / "cyanotype_blueprint.jpg",
                ratio="2:3",
            ),
            self.presets,
        )[0]
        self.assertNotIn("纯黑瞳孔", t_naifen_mono.instruction)

        # S01: Naifen closed-eye facepalm keeps mouth clearly visible
        t_s01 = compile_generation_tasks(
            CompileRequest(
                char_ids=["naifen"],
                creation_type="sticker",
                action_preset_id="facepalm_sigh",
                outfit_preset_id="chef_hat",
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertIn("嘴部轮廓清晰可见绝不漏画嘴巴", t_s01.instruction)
        self.assertIn("小嘴清晰可见地微微下撇叹气", t_s01.instruction)

        # S07: Naifen free-text shy smile includes explicit black pupils and relaxes flat mouth lock
        t_s07 = compile_generation_tasks(
            CompileRequest(
                char_ids=["naifen"],
                creation_type="sticker",
                scene_text="双手比心，头顶戴着迷你金色皇冠，脸颊红扑扑害羞微笑",
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertIn("眼内带有清晰圆润的纯黑瞳孔", t_s07.instruction)
        self.assertNotIn("简洁平面一字小嘴", t_s07.instruction)

        # S08: Happy free-text relaxes flat mouth lock
        t_s08 = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                creation_type="sticker",
                outfit_preset_id="gift_box",
                scene_text="暴雪夜里站在霓虹闪烁的便利店门口街道上，开心地送出礼物",
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertNotIn("简洁平面一字小嘴", t_s08.instruction)
        self.assertIn("纯黑圆瞳孔外围整片眼底均匀铺满哑光浅草绿色", t_s08.instruction)
        self.assertIn("自然微弯的简洁平面小嘴", t_s08.instruction)
        self.assertNotIn("白色眼白", t_s08.instruction)

        # M4: Group happy cheer + propeller cap drops contradictory naimao mouth/hat/ground-prop locks
        t_m4 = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa", "naimao"],
                gen_mode="group",
                creation_type="sticker",
                action_preset_id="happy_cheer",
                outfit_preset_id="propeller_cap",
                ratio="4:3",
            ),
            self.presets,
        )[0]
        self.assertNotIn("不添未提及帽子或雨伞", t_m4.instruction)
        self.assertNotIn("物品稳放地面", t_m4.instruction)
        self.assertNotIn("安静闭嘴一字微笑不露舌", t_m4.instruction)

    def test_img12_and_img15_cloud_instruction_rewriting(self) -> None:
        from app.prompt_compiler import compile_cloud_instruction

        # IMG-15: sticker, craft, ref, world, custom, board-drop never leak "目标画幅" or "<image1>"
        cases = [
            CompileRequest(char_ids=["naiwa"], creation_type="sticker", scene_text="开心吃火锅", ratio="1:1"),
            CompileRequest(char_ids=["naiwa", "naidan"], gen_mode="group", creation_type="sticker", ratio="4:3"),
            CompileRequest(char_ids=["naiwa"], style_mode="world", style_id="clay_stopmotion", scene_text="在咖啡馆喝拿铁", ratio="3:4"),
            CompileRequest(char_ids=["naidou"], style_mode="custom", custom_style_text="乐高积木质感", scene_text="阳光木桌", ratio="4:3"),
            CompileRequest(char_ids=["naiwa"], style_mode="ref", style_ref_path=REPO_ROOT / "assets" / "styles" / "shuimo_ink.jpg", scene_text="竹林品茶", ratio="4:3"),
            CompileRequest(char_ids=["naiwa"], style_mode="world", style_id="ukiyoe_woodblock", scene_text="深夜拉面摊吃拉面", ratio="3:4"),
            CompileRequest(
                char_ids=["naiwa"],
                style_mode="world",
                style_id="impressionist_oil",
                scene_preset_id="pond_fishing",
                scene_text=next(p["text"] for p in self.presets.scenes if p["id"] == "pond_fishing"),
                ratio="3:4",
            ),
        ]
        for req in cases:
            task = compile_generation_tasks(req, self.presets)[0]
            dropped = compile_cloud_instruction(task, protocol="openai_edits", dropped_blank_canvas=True)
            self.assertNotIn("目标画幅", dropped, task.reference_strategy)
            self.assertNotIn("<image", dropped, task.reference_strategy)
            self.assertNotIn("参考 的【", dropped, task.reference_strategy)

            # IMG-12: pure text-to-image (supports_refs=False) strips all ref-image numbering & 3-view cues
            noref = compile_cloud_instruction(
                task,
                protocol="openai_generations",
                dropped_blank_canvas=True,
                supports_refs=False,
                char_anchors=["暖黄圆润卡通奶蛙，浅米白肚皮"],
            )
            for forbidden in ("<image", "目标画幅", "第 1 张", "第 2 张", "参考图", "三视图", "严格忠实）"):
                self.assertNotIn(forbidden, noref, f"Unexpected {forbidden!r} in {noref}")
            self.assertIn("暖黄圆润卡通奶蛙，浅米白肚皮", noref)
            self.assertIn("纯文字描述", noref)

        # P3: dashscope_image + dropped_blank_canvas=True + supports_refs=True also strips `<image1>`
        # consistently with backends._compile_cloud_prompt_safe.
        sample_task = compile_generation_tasks(cases[0], self.presets)[0]
        ds_dropped = compile_cloud_instruction(
            sample_task,
            protocol="dashscope_image",
            dropped_blank_canvas=True,
        )
        self.assertNotIn("<image", ds_dropped)
        self.assertNotIn("目标画幅", ds_dropped)
        # supports_refs=True with dropped_blank_canvas=False keeps instruction untouched
        self.assertEqual(
            compile_cloud_instruction(sample_task, protocol="dashscope_image", dropped_blank_canvas=False),
            sample_task.instruction,
        )
        # supports_refs=False still rewrites even when protocol="dashscope_image" and dropped_blank_canvas=False
        ds_noref = compile_cloud_instruction(
            sample_task,
            protocol="dashscope_image",
            dropped_blank_canvas=False,
            supports_refs=False,
        )
        self.assertNotIn("<image", ds_noref)
        self.assertNotIn("参考图", ds_noref)

    def test_be_contract_06_image_models_required_and_validated(self) -> None:
        from app.presets_loader import VALID_AUTH_MODES, VALID_CLOUD_PROTOCOLS, VALID_KEY_POOL_MODES
        from app.storage import (
            VALID_AUTH_MODES as STORAGE_AUTH_MODES,
            VALID_CLOUD_PROTOCOLS as STORAGE_CLOUD_PROTOCOLS,
            VALID_KEY_POOL_MODES as STORAGE_KEY_POOL_MODES,
        )

        # Keep loader validation sets strictly aligned with app.storage
        self.assertEqual(set(VALID_CLOUD_PROTOCOLS), set(STORAGE_CLOUD_PROTOCOLS))
        self.assertEqual(set(VALID_AUTH_MODES), set(STORAGE_AUTH_MODES))
        self.assertEqual(set(VALID_KEY_POOL_MODES), set(STORAGE_KEY_POOL_MODES))

        # IMG-19 / CS-IMG-03 / CS-IMG-06 metadata present in image_models.json
        protos = {p["id"]: p for p in self.presets.image_models["protocols"]}
        self.assertIn("multimodal-generation/generation", protos["dashscope_image"]["endpoint_hint"])
        self.assertIn("qwen-image-max", protos["dashscope_image"]["endpoint_hint"])
        self.assertIn("z-image-turbo", protos["dashscope_image"]["endpoint_hint"])
        self.assertIn("wan2.7-image", protos["dashscope_image"]["endpoint_hint"])
        self.assertIn("/image/{text}", protos["pollinations"]["endpoint_hint"])
        self.assertIn("nano-banana", protos["gemini_native"].get("model_aliases", []))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            shutil.copytree(REPO_ROOT / "presets", tmp_root / "presets")
            img_path = tmp_root / "presets" / "image_models.json"
            orig = img_path.read_text(encoding="utf-8")

            # Missing image_models.json MUST fail loudly at load time
            img_path.unlink()
            with self.assertRaises(FileNotFoundError):
                load_presets(tmp_root)

            def _expect_img_fail(mutator) -> None:
                data = json.loads(orig)
                mutator(data)
                img_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_presets(tmp_root)

            _expect_img_fail(lambda d: d.__setitem__("schema_version", "1.0"))
            _expect_img_fail(lambda d: d.pop("defaults"))
            _expect_img_fail(lambda d: d["defaults"].__setitem__("protocol", "nonexistent_proto"))
            _expect_img_fail(lambda d: d["defaults"].__setitem__("auth_mode", "bad_auth"))
            _expect_img_fail(lambda d: d["defaults"].__setitem__("key_pool_mode", "bad_pool"))
            _expect_img_fail(lambda d: d["protocols"][0].__setitem__("id", "unknown_proto"))
            _expect_img_fail(lambda d: d["protocols"][0].__setitem__("default_auth_mode", "bad_auth"))
            _expect_img_fail(lambda d: d["protocols"][0].__setitem__("default_api_base", "ftp://bad.example"))

    def test_vid08_vid17_and_vid23_video_catalog_metadata(self) -> None:
        vm = self.presets.video_models
        r2v_models = []
        audio_models = []
        for prov in vm["providers"]:
            for m in prov["models"]:
                if "r2v" in m.get("modes", []):
                    r2v_models.append((prov["id"], m["id"], m.get("max_ref_images")))
                if m.get("supports_audio_toggle"):
                    audio_models.append((prov["id"], m))
                if prov["id"] == "volc_seedance":
                    # VID-17: lowercase 4k and explicit supported_ratios (21:9 yes, 2:3 no)
                    self.assertNotIn("4K", m["resolutions"], m["id"])
                    self.assertNotIn("4K", m["pricing"]["rates"], m["id"])
                    ratios = m.get("supported_ratios") or []
                    self.assertIn("21:9", ratios, m["id"])
                    self.assertNotIn("2:3", ratios, m["id"])

        # VID-08: all 20 r2v models declare positive integer max_ref_images (S2V-01 == 1)
        self.assertEqual(len(r2v_models), 20)
        for pid, mid, cap in r2v_models:
            self.assertIsInstance(cap, int, f"{pid}/{mid} missing max_ref_images")
            self.assertGreater(cap, 0, f"{pid}/{mid} invalid max_ref_images={cap}")
            if mid == "S2V-01":
                self.assertEqual(cap, 1)

        # VID-23: all 27 audio-toggle models define _silent & _audio plus backward-compatible base keys
        self.assertEqual(len(audio_models), 27)
        for pid, m in audio_models:
            rates = m["pricing"]["rates"]
            for res in m["resolutions"]:
                self.assertIn(f"{res}_silent", rates, f"{pid}/{m['id']} missing {res}_silent")
                self.assertIn(f"{res}_audio", rates, f"{pid}/{m['id']} missing {res}_audio")
                if m["id"] != "wan2.6-i2v-flash":
                    self.assertIn(res, rates, f"{pid}/{m['id']} dropped legacy base key {res}")
            if m["id"] == "doubao-seedance-1-5-pro-251215":
                self.assertLess(rates["720p_silent"], rates["720p_audio"])

        # Loader strictly rejects missing max_ref_images on r2v or missing audio split rates
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            shutil.copytree(REPO_ROOT / "presets", tmp_root / "presets")
            vm_path = tmp_root / "presets" / "video_models.json"
            orig = vm_path.read_text(encoding="utf-8")

            def _expect_vm_fail(mutator) -> None:
                data = json.loads(orig)
                mutator(data)
                vm_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_presets(tmp_root)

            _expect_vm_fail(lambda d: d["providers"][0]["models"][1].pop("max_ref_images"))
            _expect_vm_fail(lambda d: d["providers"][0]["models"][1]["pricing"]["rates"].pop("720P_silent"))

    def test_presets_loader_hardened_schema_and_path_validation(self) -> None:
        # resolve_path rejects empty/whitespace and out-of-repo paths; get_variant ignores malformed custom entries
        with self.assertRaises(ValueError):
            self.presets.resolve_path("")
        with self.assertRaises(ValueError):
            self.presets.resolve_path("   ")
        with self.assertRaises(ValueError):
            self.presets.resolve_path("../outside.png")
        self.assertEqual(
            self.presets.get_variant("naiwa", custom_chars=["bad_entry", {"no_id": 1}])["id"],  # type: ignore[list-item]
            "naiwa",
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            shutil.copytree(REPO_ROOT / "presets", tmp_root / "presets")

            # Malformed JSON includes filename in ValueError
            bad_p = tmp_root / "presets" / "styles.json"
            orig_styles = bad_p.read_text(encoding="utf-8")
            try:
                bad_p.write_text("{broken json", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "styles\\.json"):
                    load_presets(tmp_root)
            finally:
                bad_p.write_text(orig_styles, encoding="utf-8")

            def _expect_fail(fname: str, mutator) -> None:
                p = tmp_root / "presets" / fname
                orig = p.read_text(encoding="utf-8")
                try:
                    data = json.loads(orig)
                    mutator(data)
                    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                    with self.assertRaises(ValueError, msg=f"Expected ValueError for {fname}"):
                        load_presets(tmp_root)
                finally:
                    p.write_text(orig, encoding="utf-8")

            _expect_fail("variants.json", lambda d: d["variants"][0].__setitem__("sheet_path", "   "))
            _expect_fail("variants.json", lambda d: d["custom_template"].__setitem__("base_options", ["ghost_char"]))
            _expect_fail("variants.json", lambda d: d["custom_template"].__setitem__("sheet_prompt_pattern", "missing placeholders"))
            _expect_fail("styles.json", lambda d: d["styles"][0].__setitem__("board_path", ""))
            _expect_fail("styles.json", lambda d: d["styles"][0].__setitem__("recommended_ratio", "99:1"))
            _expect_fail("actions.json", lambda d: d["actions"][1].__setitem__("hand_use", "three"))
            _expect_fail("actions.json", lambda d: d["actions"][1].pop("armless_text"))
            _expect_fail("actions.json", lambda d: d["actions"][1].pop("quadruped_text"))
            _expect_fail("actions.json", lambda d: d["actions"][1].__setitem__("category", "bad_cat"))
            _expect_fail("outfits.json", lambda d: next(o for o in d["outfits"] if o.get("needs_hands") != "none").pop("placed_text"))
            _expect_fail("outfits.json", lambda d: next(o for o in d["outfits"] if o.get("needs_hands") != "none").pop("armless_text"))
            _expect_fail("outfits.json", lambda d: d["outfits"][1].__setitem__("category", "bad_cat"))
            _expect_fail("params.json", lambda d: d["creation_types"][0].__setitem__("default_ratio", "7:7"))
            _expect_fail("params.json", lambda d: d["caption_styles"][1].__setitem__("mode", "bogus"))
            _expect_fail("params.json", lambda d: d["defaults"].__setitem__("gen_mode", "bogus"))
            _expect_fail("params.json", lambda d: d["defaults"].__setitem__("scene_id", "azure_lake"))

    def test_compiler_input_robustness_video_prompt_and_visual_regression_cli(self) -> None:
        from PIL import Image
        from app.prompt_compiler import compile_cloud_instruction, compile_video_prompt
        from tools.visual_regression import run as vr_run

        # 1. custom_style_text=None falls back cleanly instead of AttributeError
        t_none_custom = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], style_mode="custom", custom_style_text=None),  # type: ignore[arg-type]
            self.presets,
        )[0]
        self.assertEqual(t_none_custom.reference_strategy, "custom_single_canvas")
        self.assertIn("自然高清摄影质感", t_none_custom.instruction)

        # 2. Non-string request fields and bare-string/non-list char_ids raise clean ValueError (not AttributeError/TypeError)
        for bad_req in (
            CompileRequest(char_ids="naiwa"),  # type: ignore[arg-type]
            CompileRequest(char_ids=123),  # type: ignore[arg-type]
            CompileRequest(char_ids=[123]),  # type: ignore[list-item]
            CompileRequest(char_ids=["naiwa"], scene_text=123),  # type: ignore[arg-type]
            CompileRequest(char_ids=["naiwa"], style_id=123),  # type: ignore[arg-type]
            CompileRequest(char_ids=["naiwa"], action_preset_id=123),  # type: ignore[arg-type]
            CompileRequest(char_ids=["naiwa"], outfit_preset_id=123),  # type: ignore[arg-type]
            CompileRequest(char_ids=["naiwa"], scene_preset_id=123),  # type: ignore[arg-type]
            CompileRequest(char_ids=["naiwa"], ratio=123),  # type: ignore[arg-type]
            CompileRequest(char_ids=["naiwa"], quality=123),  # type: ignore[arg-type]
        ):
            with self.assertRaises(ValueError):
                compile_generation_tasks(bad_req, self.presets)

        # 3. enhance_scene_prompt punctuation-only input has no leading comma and stays idempotent; non-str raises ValueError
        for punct in ("...!", "！？", "，，。"):
            e1 = enhance_scene_prompt(punct)
            self.assertFalse(e1.startswith("，"), f"Leading comma for {punct!r}: {e1!r}")
            self.assertEqual(e1, enhance_scene_prompt(e1))
        with self.assertRaises(ValueError):
            enhance_scene_prompt(123)  # type: ignore[arg-type]

        # 4. compile_video_prompt skips None (no accidental "None" -> naiwa injection), rejects bare str & non-str args
        v_none = compile_video_prompt(self.presets, ["naidan", None], strict=False)  # type: ignore[list-item]
        self.assertIn("无手臂光滑圆润体态", v_none["prompt"])
        self.assertIn("hands", v_none["negative_prompt"])  # pure armless, NOT polluted by fallback biped naiwa!
        with self.assertRaises(ValueError):
            compile_video_prompt(self.presets, ["naidan", None], strict=True)  # type: ignore[list-item]
        with self.assertRaises(ValueError):
            compile_video_prompt(self.presets, "naidan", strict=False)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            compile_video_prompt(self.presets, ["naiwa"], mode=123)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            compile_video_prompt(self.presets, ["naiwa"], custom_motion=123)  # type: ignore[arg-type]

        # 5. compile_cloud_instruction supports_refs=False strips ref-mode "绝对不要照搬 ... 的构图或原有景物"
        t_ref = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                style_mode="ref",
                style_ref_path=REPO_ROOT / "assets" / "styles" / "shuimo_ink.jpg",
                scene_text="竹林品茶",
                ratio="4:3",
            ),
            self.presets,
        )[0]
        noref_txt = compile_cloud_instruction(t_ref, protocol="openai_generations", dropped_blank_canvas=True, supports_refs=False)
        self.assertNotIn("绝对不要照搬", noref_txt)

        # 6. _describe_style_ref_visual_cues scales 16-bit grayscale ref accurately (dark gray != bright white)
        with tempfile.TemporaryDirectory() as tmp:
            p16 = Path(tmp) / "ref16.png"
            Image.new("I;16", (64, 64), 16000).save(p16)
            t16 = compile_generation_tasks(
                CompileRequest(char_ids=["naiwa"], style_mode="ref", style_ref_path=p16, scene_text="散步"),
                self.presets,
            )[0]
            self.assertIn("黑白灰单色", t16.slots_used.get("style_cues", ""))
            self.assertNotIn("留白浅底", t16.slots_used.get("style_cues", ""))

            # 7. visual_regression/run.py CLI validation, non-colliding dry-run, and error exit codes
            out_root = Path(tmp) / "vr_out"
            rc1 = vr_run.main(["--dry-run", "--limit", "2", "--out", str(out_root)])
            rc2 = vr_run.main(["--dry-run", "--limit", "1", "--out", str(out_root)])
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            run_dirs = sorted(p for p in out_root.iterdir() if p.is_dir())
            self.assertEqual(len(run_dirs), 2, "Back-to-back dry runs should not collide")
            self.assertTrue((run_dirs[0] / "manifest.json").is_file())
            self.assertTrue((run_dirs[0] / "index.html").is_file())
            self.assertEqual(vr_run.main(["--dry-run", "--cases", "does_not_exist", "--out", str(out_root)]), 2)
            self.assertEqual(vr_run.main(["--dry-run", "--limit", "-1", "--out", str(out_root)]), 2)
            self.assertEqual(vr_run.main(["--dry-run", "--quality", "bogus", "--out", str(out_root)]), 2)

            # Dry-run must not initialize StudioStorage, and compile errors must return non-zero exit code 1
            from unittest import mock

            with mock.patch.object(vr_run, "StudioStorage", side_effect=AssertionError("dry-run touched StudioStorage")):
                self.assertEqual(vr_run.main(["--dry-run", "--limit", "1", "--out", str(out_root)]), 0)
            with mock.patch.object(vr_run, "compile_generation_tasks", side_effect=ValueError("simulated compile error")):
                self.assertEqual(vr_run.main(["--dry-run", "--limit", "1", "--out", str(out_root)]), 1)

    def test_wave2_ref_modes_legacy_custom_char_and_vr_regressions(self) -> None:
        from unittest import mock
        from PIL import Image
        from app.prompt_compiler import _describe_style_ref_visual_cues
        from tools.visual_regression import run as vr_run

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)

            # 1. _describe_style_ref_visual_cues scales 32-bit int (I), 32-bit float (F), and La accurately
            p_i32 = td / "ref_i32.tiff"
            Image.new("I", (32, 32), 32768).save(p_i32)
            cues_i32 = _describe_style_ref_visual_cues(p_i32)
            self.assertIn("黑白灰单色", cues_i32)
            self.assertNotIn("留白浅底", cues_i32)

            p_f32 = td / "ref_f32_bright.tiff"
            Image.new("F", (32, 32), 0.9).save(p_f32)
            cues_f32 = _describe_style_ref_visual_cues(p_f32)
            self.assertIn("留白浅底", cues_f32)

            im_la = Image.new("LA", (32, 32), (100, 128)).convert("La")
            with mock.patch("PIL.Image.open", return_value=im_la):
                cues_la = _describe_style_ref_visual_cues(td / "fake_la.png")
                self.assertTrue(bool(cues_la), "La premultiplied grayscale ref should produce visual cues")

            # 2. Non-str/non-Path style_ref_path raises ValueError (not TypeError)
            with self.assertRaises(ValueError):
                compile_generation_tasks(
                    CompileRequest(char_ids=["naiwa"], style_mode="ref", style_ref_path=123),  # type: ignore[arg-type]
                    self.presets,
                )

            # 3. Legacy custom character dict without identity_anchor compiles cleanly; missing sheet_path raises ValueError
            legacy_ok = [{"id": "custom_legacy", "name": "奶旧版", "sheet_path": "assets/characters/naiwa/sheet.png"}]
            t_leg = compile_generation_tasks(
                CompileRequest(char_ids=["custom_legacy"], scene_text="海边散步"),
                self.presets,
                custom_chars=legacy_ok,
            )[0]
            self.assertIn("奶旧版", t_leg.instruction)
            legacy_no_sheet = [{"id": "custom_nosheet", "name": "奶缺图"}]
            with self.assertRaises(ValueError):
                compile_generation_tasks(
                    CompileRequest(char_ids=["custom_nosheet"], scene_text="海边散步"),
                    self.presets,
                    custom_chars=legacy_no_sheet,
                )

            # 4. visual_regression/run.py numeric suffix ordering, empty --cases rejection, seed=0 & backslash URL fix
            ord_root = td / "vr_ord"
            for name in ("20261231-004410", "20261231-004410_1", "20261231-004410_2", "20261231-004410_10"):
                d = ord_root / name
                d.mkdir(parents=True)
                (d / "manifest.json").write_text('{"cases": []}', encoding="utf-8")
            cur_d = ord_root / "20261231-004410_11"
            cur_d.mkdir()
            prev = vr_run._find_previous_run(ord_root, cur_d)
            self.assertIsNotNone(prev)
            self.assertEqual(prev[0].name, "20261231-004410_10")

            self.assertEqual(vr_run.main(["--dry-run", "--cases", "", "--out", str(td / "vr_empty")]), 2)
            self.assertEqual(vr_run.main(["--dry-run", "--cases", " , , ", "--out", str(td / "vr_commas")]), 2)

            bad_cases = td / "bad_cases.json"
            bad_cases.write_text("{broken", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "cases\\.json"):
                vr_run._load_cases(bad_cases)

            html_text = vr_run._render_compare_html(
                {
                    "runId": "r0",
                    "version": "1.0",
                    "gitHead": "abc",
                    "channel": "local_qwen",
                    "quality": "turbo",
                    "dryRun": False,
                    "cases": [
                        {
                            "id": "c0",
                            "desc": "seed zero",
                            "seed": 0,
                            "items": [
                                {
                                    "label": "t",
                                    "instruction": "hi",
                                    "image": "sub\\c0_0.png",
                                    "elapsedSec": 0.5,
                                    "error": None,
                                }
                            ],
                        }
                    ],
                },
                None,
                None,
            )
            self.assertIn("种子 0 ", html_text)
            self.assertIn('src="sub/c0_0.png"', html_text)

    def test_wave3_control_chars_legacy_char_vr_ordering_and_cases_validation(self) -> None:
        import struct
        from unittest import mock
        from PIL import Image
        from app.prompt_compiler import _describe_style_ref_visual_cues, compile_video_prompt, resolve_auto_scene
        from tools.visual_regression import run as vr_run

        # 1. Control chars (NUL/ESC/BEL) & raw newlines are sanitized across image, video, enhance, and auto_scene
        t_ctrl = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                style_mode="custom",
                scene_text="海边\x00散步\r\n看日落\x1b[31m",
                custom_style_text="水彩\x00\n油画\x07",
            ),
            self.presets,
        )[0]
        for bad_ch in ("\x00", "\r", "\n", "\x1b", "\x07"):
            self.assertNotIn(bad_ch, t_ctrl.instruction)
            self.assertNotIn(bad_ch, t_ctrl.style_name)
        self.assertIn("海边散步 看日落[31m", t_ctrl.instruction)
        self.assertIn("水彩 油画", t_ctrl.style_name)

        _, auto_ctrl = resolve_auto_scene(
            CompileRequest(char_ids=["naiwa"], style_id="azure_horizon", scene_text="\x00\r\n\x07"),
            self.presets,
        )
        self.assertIsNotNone(auto_ctrl)
        self.assertEqual(auto_ctrl["id"], "azure_lake")

        v_ctrl = compile_video_prompt(self.presets, ["naiwa"], custom_motion="微笑\x00\r\n挥手\x1b")
        for bad_ch in ("\x00", "\r", "\n", "\x1b"):
            self.assertNotIn(bad_ch, v_ctrl["prompt"])
        enh_ctrl = enhance_scene_prompt("吃火锅\x00\r\n")
        self.assertNotIn("\x00", enh_ctrl)
        self.assertNotIn("\n", enh_ctrl)
        self.assertIn("川味火锅店", enh_ctrl)

        # 2. Legacy custom char missing `name` compiles cleanly in single, group, batch, ref-mono, and video modes
        legacy_no_name = [{"id": "custom_nn", "sheet_path": "assets/characters/naiwa/sheet.png"}]
        t_s = compile_generation_tasks(
            CompileRequest(char_ids=["custom_nn"], scene_text="海边拿着杯子"),
            self.presets,
            custom_chars=legacy_no_name,
        )[0]
        self.assertIn("custom_nn", t_s.instruction)
        t_g = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa", "custom_nn", "naidan", "naigou"],
                gen_mode="group",
                scene_text="在公园拿着奶茶",
                action_preset_id="wave_hello",
                outfit_preset_id="milk_tea",
            ),
            self.presets,
            custom_chars=legacy_no_name,
        )[0]
        self.assertIn("custom_nn", t_g.instruction)
        v_nn = compile_video_prompt(self.presets, ["custom_nn"], mode="t2v", custom_chars=legacy_no_name)
        self.assertIn("custom_nn", v_nn["prompt"])

        # 3. Duplicate char_ids deduplicated cleanly; 5 unique chars rejected in group; mixed anatomy keeps non-bipeds safe
        t_dup = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa", "naiwa", "naidan", "naigou", "naimao"],
                gen_mode="group",
                action_preset_id="happy_cheer",
                outfit_preset_id="gift_box",
            ),
            self.presets,
        )
        self.assertEqual(t_dup[0].target_char_ids, ["naiwa", "naidan", "naigou", "naimao"])
        with self.assertRaises(ValueError):
            compile_generation_tasks(
                CompileRequest(char_ids=["naiwa", "xiaonaiwa", "naidan", "naigou", "naimao"], gen_mode="group"),
                self.presets,
            )

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)

            # 4. _describe_style_ref_visual_cues handles I;16B+2-byte tRNS, F+NaN/Inf, CMYK, P+tRNS, 1x1, and corrupt
            im_16b = Image.frombytes("I;16B", (16, 16), struct.pack(">H", 0x0102) * 128 + struct.pack(">H", 0x4000) * 128)
            im_16b.info["transparency"] = struct.pack(">H", 0x0102)
            with mock.patch("PIL.Image.open", return_value=im_16b):
                cues_16b = _describe_style_ref_visual_cues(td / "fake_16b.png")
                self.assertTrue(bool(cues_16b))

            p_f_nan = td / "ref_f_nan.tiff"
            im_fn = Image.new("F", (16, 16), float("nan"))
            im_fn.putpixel((0, 0), float("inf"))
            im_fn.save(p_f_nan)
            self.assertTrue(bool(_describe_style_ref_visual_cues(p_f_nan)))

            p_cmyk = td / "ref_cmyk.jpg"
            Image.new("CMYK", (16, 16), (0, 255, 255, 0)).save(p_cmyk)
            self.assertTrue(bool(_describe_style_ref_visual_cues(p_cmyk)))

            p_ptrns = td / "ref_p_trns.png"
            im_p = Image.new("P", (16, 16), 0)
            im_p.putpalette([255, 0, 0, 0, 60, 180] + [0] * (768 - 6))
            im_p.save(p_ptrns, transparency=0)
            self.assertTrue(bool(_describe_style_ref_visual_cues(p_ptrns)))

            p_tiny = td / "ref_1x1.png"
            Image.new("RGB", (1, 1), (0, 50, 120)).save(p_tiny)
            self.assertTrue(bool(_describe_style_ref_visual_cues(p_tiny)))

            p_corrupt = td / "ref_corrupt.png"
            p_corrupt.write_bytes(b"not-a-valid-image")
            self.assertEqual(_describe_style_ref_visual_cues(p_corrupt), "")

            # 5. visual_regression _find_previous_run prioritizes timestamp runs over custom/non-numeric dirs
            mix_root = td / "vr_mix"
            for name in ("20261231-004410", "20261231-004410_2", "20261231-004410_10", "baseline", "notes_2026", "z_old_backup"):
                d = mix_root / name
                d.mkdir(parents=True)
                (d / "manifest.json").write_text('{"cases": []}', encoding="utf-8")
            cur_mix = mix_root / "20261231-004411"
            cur_mix.mkdir()
            prev_mix = vr_run._find_previous_run(mix_root, cur_mix)
            self.assertIsNotNone(prev_mix)
            self.assertEqual(prev_mix[0].name, "20261231-004410_10")

            # 6. cases.json validation rejects non-str char_ids, case-insensitive dup IDs, bad optional types; null optional fields work cleanly
            for bad_payload in (
                '[{"id": "c1", "seed": 1, "char_ids": [123]}]',
                '[{"id": "c1", "seed": 1, "char_ids": [""]}]',
                '[{"id": "CaseA", "seed": 1, "char_ids": ["naiwa"]}, {"id": "casea", "seed": 2, "char_ids": ["naiwa"]}]',
                '[{"id": "c1", "seed": 1, "char_ids": ["naiwa"], "scene_text": 123}]',
            ):
                p_bad = td / "bad_c.json"
                p_bad.write_text(bad_payload, encoding="utf-8")
                with self.assertRaises(ValueError):
                    vr_run._load_cases(p_bad)

            null_cases = td / "null_opt_cases.json"
            null_cases.write_text(
                '[{"id": "c_null", "seed": 0, "char_ids": ["naiwa"], "scene_text": null, "gen_mode": null, "creation_type": null, "style_mode": null, "ratio": null}]',
                encoding="utf-8",
            )
            out_null = td / "vr_null_out"
            with mock.patch.object(vr_run, "CASES_PATH", null_cases):
                self.assertEqual(vr_run.main(["--dry-run", "--out", str(out_null)]), 0)
            manifests = list(out_null.glob("*/manifest.json"))
            self.assertEqual(len(manifests), 1)
            inst_null = manifests[0].read_text(encoding="utf-8")
            self.assertNotIn("None", inst_null)

    def test_wave4_bidi_zerowidth_nel_sanitization_and_vr_bool_validation(self) -> None:
        from unittest import mock
        from app.prompt_compiler import _sanitize_prompt_text, compile_video_prompt, resolve_auto_scene
        from tools.visual_regression import run as vr_run

        # 1. Bidi overrides/isolates, zero-width chars, soft hyphens stripped; line breaks (incl. NEL \x85) -> single space
        self.assertEqual(_sanitize_prompt_text("a\nb"), "a b")
        self.assertEqual(_sanitize_prompt_text("a \n b"), "a b")
        self.assertEqual(_sanitize_prompt_text("a\x85b"), "a b")
        self.assertEqual(_sanitize_prompt_text("海边\u202e散步\u2066看日落\u2069\u200b\ufeff\u2060\u00ad"), "海边散步看日落")

        # Zero-width/Bidi-only inputs act as empty so auto-scene triggers instead of emitting invisible text
        for empty_like in ("\u200b", "\u202e", "\ufeff", "\u2066\u2069", "\u200e\u200f\u061c"):
            _, auto = resolve_auto_scene(
                CompileRequest(char_ids=["naiwa"], style_id="azure_horizon", scene_text=empty_like),
                self.presets,
            )
            self.assertIsNotNone(auto, f"Expected auto-scene for {empty_like!r}")
            self.assertEqual(auto["id"], "azure_lake")

        # Zero-width chars embedded inside keywords cannot bypass lighting-yield or anatomy guardrails
        t_night = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                style_id="azure_horizon",
                scene_text="深\u200b夜海边\u202e散步\u2066看星\u2069",
            ),
            self.presets,
        )[0]
        self.assertTrue(any(c["type"] == "lighting_yielded" for c in t_night.conflicts_resolved))
        for bad_c in ("\u200b", "\u202e", "\u2066", "\u2069"):
            self.assertNotIn(bad_c, t_night.instruction)

        t_arm = compile_generation_tasks(
            CompileRequest(char_ids=["naidan"], style_id="pastel_mist", scene_text="拿\u200b着咖啡杯"),
            self.presets,
        )[0]
        self.assertTrue(any(c["type"] == "anatomy_action_adapted" for c in t_arm.conflicts_resolved))
        self.assertNotIn("拿着", t_arm.instruction)

        # Custom char name/identity_anchor and video custom_motion also strip Bidi/zero-width/NEL
        dirty_custom = [{
            "id": "custom_dirty",
            "name": "奶\u202e蛙\x00\n怪",
            "sheet_path": "assets/characters/naiwa/sheet.png",
            "identity_anchor": "圆润\u200b奶蛙\x85角色",
        }]
        t_dirty = compile_generation_tasks(
            CompileRequest(char_ids=["custom_dirty"], scene_text="a\x85b"),
            self.presets,
            custom_chars=dirty_custom,
        )[0]
        self.assertIn("奶蛙 怪", t_dirty.instruction)
        self.assertIn("圆润奶蛙 角色", t_dirty.instruction)
        self.assertIn("a b", t_dirty.instruction)
        for bad_c in ("\u202e", "\u200b", "\x00", "\n", "\x85"):
            self.assertNotIn(bad_c, t_dirty.instruction)

        v_bidi = compile_video_prompt(self.presets, ["naiwa"], custom_motion="微笑\u202e\x85挥手\u2066")
        self.assertIn("微笑 挥手", v_bidi["prompt"])
        for bad_c in ("\u202e", "\u2066", "\x85"):
            self.assertNotIn(bad_c, v_bidi["prompt"])

        # Group anchor, anatomy_hint, and video t2v/r2v anchor paths MUST also strip control/Bidi/zero-width chars
        dirty_quad = [
            {
                "id": "custom_quad_dirty",
                "name": "奶猫\u202e甲",
                "anatomy": "quadruped",
                "identity_anchor": "奶猫\u200b锚点\x00\x85\n细节",
                "anatomy_hint": "四足\u202e趴着\u200b\x00\n不穿鞋",
                "sheet_path": "assets/characters/naiwa/sheet.png",
            }
        ]
        t_grp_dirty = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa", "custom_quad_dirty"], gen_mode="group", scene_text="草坪"),
            self.presets,
            custom_chars=dirty_quad,
        )[0]
        t_quad_dirty = compile_generation_tasks(
            CompileRequest(char_ids=["custom_quad_dirty"], gen_mode="single", scene_text="草坪"),
            self.presets,
            custom_chars=dirty_quad,
        )[0]
        v_t2v_dirty = compile_video_prompt(self.presets, ["custom_quad_dirty"], mode="t2v", custom_chars=dirty_quad)
        for txt in (t_grp_dirty.instruction, t_quad_dirty.instruction, v_t2v_dirty["prompt"]):
            for bad_c in ("\u202e", "\u200b", "\x00", "\n", "\x85", "\ufeff"):
                self.assertNotIn(bad_c, txt)

        # 2. visual_regression _load_cases validates bool fields and preserves default=True when auto_yield_light is null
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            for bad_bool_json in (
                '[{"id": "c1", "seed": 1, "char_ids": ["naiwa"], "force_preset_lighting": "false"}]',
                '[{"id": "c1", "seed": 1, "char_ids": ["naiwa"], "auto_yield_light": 1}]',
            ):
                p_bad = td / "bad_bool.json"
                p_bad.write_text(bad_bool_json, encoding="utf-8")
                with self.assertRaises(ValueError):
                    vr_run._load_cases(p_bad)

            null_bool_cases = td / "null_bool_cases.json"
            null_bool_cases.write_text(
                '[{"id": "c_nb", "seed": 1, "char_ids": ["naiwa"], "style_id": "azure_horizon", '
                '"scene_text": "深夜海边", "auto_yield_light": null, "force_preset_lighting": null}]',
                encoding="utf-8",
            )
            out_nb = td / "vr_nb_out"
            with mock.patch.object(vr_run, "CASES_PATH", null_bool_cases):
                self.assertEqual(vr_run.main(["--dry-run", "--out", str(out_nb)]), 0)
            manifest = json.loads(next(out_nb.glob("*/manifest.json")).read_text(encoding="utf-8"))
            self.assertEqual(manifest["cases"][0]["items"][0]["referenceStrategy"], "custom_single_canvas")

    def test_r1_presets_loader_edge_validation(self) -> None:
        from dataclasses import replace as dc_replace
        from app.presets_loader import VALID_GEN_MODES
        from app.prompt_compiler import _VALID_GEN_MODES

        # R1-232: cross-module VALID_GEN_MODES equality
        self.assertEqual(VALID_GEN_MODES, _VALID_GEN_MODES)

        # R1-233: unresolved repo_root and NUL byte in resolve_path
        rel_bundle = dc_replace(self.presets, repo_root=Path("."))
        resolved = rel_bundle.resolve_path("presets/styles.json")
        self.assertTrue(resolved.is_file())
        with self.assertRaises(ValueError):
            self.presets.resolve_path("presets/styles.json\x00")

        # R1-235: get_action and get_outfit honor defaults when strict=False
        custom_defaults = dict(self.presets.defaults, action_id="wave_hello", outfit_id="cool_sunglasses")
        def_bundle = dc_replace(self.presets, defaults=custom_defaults)
        self.assertEqual(def_bundle.get_action("nonexistent_act")["id"], "wave_hello")
        self.assertEqual(def_bundle.get_outfit("nonexistent_out")["id"], "cool_sunglasses")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            shutil.copytree(REPO_ROOT / "presets", tmp_root / "presets")

            # R1-233: UTF-8 BOM JSON file loads cleanly
            styles_p = tmp_root / "presets" / "styles.json"
            orig_styles = styles_p.read_text(encoding="utf-8")
            try:
                styles_p.write_text(orig_styles, encoding="utf-8-sig")
                bom_bundle = load_presets(tmp_root)
                self.assertEqual(len(bom_bundle.styles), len(self.presets.styles))
            finally:
                styles_p.write_text(orig_styles, encoding="utf-8")

            def _expect_fail(fname: str, mutator, label: str = "") -> None:
                p = tmp_root / "presets" / fname
                orig = p.read_text(encoding="utf-8")
                try:
                    data = json.loads(orig)
                    mutator(data)
                    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                    with self.assertRaises(ValueError, msg=f"Expected ValueError ({label}) for {fname}"):
                        load_presets(tmp_root)
                finally:
                    p.write_text(orig, encoding="utf-8")

            # R1-208: image_models strict case/padding & non-empty netloc
            _expect_fail("image_models.json", lambda d: d["protocols"][0].__setitem__("id", " auto "), "padded proto id")
            _expect_fail("image_models.json", lambda d: d["protocols"][0].__setitem__("default_auth_mode", "BEARER"), "upper auth")
            _expect_fail("image_models.json", lambda d: d["protocols"][0].__setitem__("default_api_base", "http://"), "empty netloc")
            _expect_fail("image_models.json", lambda d: d["defaults"].__setitem__("protocol", "AUTO"), "upper default proto")
            _expect_fail("image_models.json", lambda d: d["defaults"].__setitem__("api_base", "https://"), "default empty netloc")

            # R1-209: video_models padded default IDs rejected
            _expect_fail("video_models.json", lambda d: d["providers"][0].__setitem__("default_model", " wan2.6-i2v-flash "), "padded default_model")
            _expect_fail("video_models.json", lambda d: d["defaults"].__setitem__("provider", " dashscope_wan "), "padded default provider")
            _expect_fail("video_models.json", lambda d: d["defaults"].__setitem__("model", " wan2.6-i2v-flash "), "padded default model")
            _expect_fail("video_models.json", lambda d: d["defaults"].__setitem__("motion_preset_id", " gentle_blink "), "padded default motion")

            # R1-210: video_models.defaults 4 cross-field checks against def_vspec
            _expect_fail("video_models.json", lambda d: d["defaults"].__setitem__("mode", "t2v"), "mode not supported by wan2.6-i2v-flash")
            def _mut_mdr(d: dict) -> None:
                d["defaults"]["provider"] = "minimax_video"
                d["defaults"]["model"] = "MiniMax-Hailuo-2.3"
                d["defaults"]["resolution"] = "1080P"
                d["defaults"]["duration_sec"] = 10
            _expect_fail("video_models.json", _mut_mdr, "duration exceeds max_duration_by_resolution")
            def _mut_ratio(d: dict) -> None:
                d["defaults"]["provider"] = "volc_seedance"
                d["defaults"]["model"] = "doubao-seedance-1-5-pro-251215"
                d["defaults"]["resolution"] = "720p"
                d["defaults"]["ratio"] = "2:3"
            _expect_fail("video_models.json", _mut_ratio, "ratio not in supported_ratios")
            _expect_fail("video_models.json", lambda d: d["defaults"].__setitem__("generate_audio", "false"), "non-bool generate_audio")
            def _mut_audio_unsupported(d: dict) -> None:
                d["defaults"]["model"] = "wan2.2-i2v-flash"
                d["defaults"]["resolution"] = "480P"
                d["defaults"]["duration_sec"] = 5
                d["defaults"]["generate_audio"] = True
            _expect_fail("video_models.json", _mut_audio_unsupported, "generate_audio true without toggle support")

            # R1-211: sheet_prompt_pattern .format() validation
            _expect_fail(
                "variants.json",
                lambda d: d["custom_template"].__setitem__("sheet_prompt_pattern", "{name}{trait}{unknown}"),
                "extra placeholder",
            )
            _expect_fail(
                "variants.json",
                lambda d: d["custom_template"].__setitem__("sheet_prompt_pattern", "{name}{trait}{stray"),
                "stray brace",
            )

            # R1-234: padded IDs, case-colliding video model IDs, duplicate resolutions
            _expect_fail("variants.json", lambda d: d["variants"][0].__setitem__("id", " naiwa "), "padded variant id")
            def _mut_dup_vm(d: dict) -> None:
                clone = dict(d["providers"][0]["models"][0])
                clone["id"] = clone["id"].upper()
                d["providers"][0]["models"].append(clone)
            _expect_fail("video_models.json", _mut_dup_vm, "case-colliding video model id")
            def _mut_dup_res(d: dict) -> None:
                d["providers"][0]["models"][0]["resolutions"] = ["720P", "720p"]
            _expect_fail("video_models.json", _mut_dup_res, "case-colliding resolutions")

            # R1-236 & R1-237: slots non-str, falsy non-list categories, index-0 checks, missing category, unhashable enum values
            _expect_fail("styles.json", lambda d: d["styles"][0]["slots"].__setitem__("lighting", 123), "non-str slot")
            _expect_fail("actions.json", lambda d: d.__setitem__("categories", False), "falsy non-list categories")
            _expect_fail("outfits.json", lambda d: d.__setitem__("categories", ""), "empty string categories")
            _expect_fail("actions.json", lambda d: d["actions"][0].__setitem__("style_id", "azure_horizon"), "actions[0] style_id")
            _expect_fail("outfits.json", lambda d: d["outfits"][0].__setitem__("char_id", "naiwa"), "outfits[0] char_id")
            _expect_fail("actions.json", lambda d: d["actions"][1].pop("category"), "missing action category")
            _expect_fail("outfits.json", lambda d: d["outfits"][1].pop("category"), "missing outfit category")
            _expect_fail("params.json", lambda d: d["defaults"].__setitem__("gen_mode", []), "unhashable gen_mode")
            _expect_fail("params.json", lambda d: d["defaults"].__setitem__("channel", {}), "unhashable channel")

            # R1-240: asset path traversal & lora.file_prefixes traversal
            _expect_fail("styles.json", lambda d: d["styles"][0].__setitem__("board_path", "../escape.jpg"), "board_path traversal")
            _expect_fail("styles.json", lambda d: d["styles"][0].__setitem__("sample_image", "../escape.png"), "style sample_image traversal")
            _expect_fail("variants.json", lambda d: d["variants"][0].__setitem__("thumb_path", "../escape.png"), "thumb_path traversal")
            _expect_fail("variants.json", lambda d: d["variants"][0]["lora"].__setitem__("file_prefixes", ["../evil"]), "lora prefix traversal")

    def test_r1_prompt_compiler_regressions(self) -> None:
        from app import prompt_compiler as pc
        from app.prompt_compiler import (
            _adapt_scene_text_for_anatomy,
            compile_cloud_instruction,
            compile_local_lora_instruction,
            compile_video_prompt,
        )

        # R1-243: unused constants removed
        for removed in ("NIGHT_LIGHTING_KEYWORDS", "DAY_LIGHTING_KEYWORDS", "FLAT_MEDIA_STYLES", "NON_PHOTO_MATERIAL_STYLES"):
            self.assertFalse(hasattr(pc, removed), f"Unused constant {removed} should be removed")

        # R1-213: compile_video_prompt(mode="t2v") strips reference-image wording
        v_t2v = compile_video_prompt(self.presets, ["naiwa"], mode="t2v")
        self.assertNotIn("参考图", v_t2v["prompt"])
        self.assertNotIn("严格忠实参考图", v_t2v["prompt"])

        # R1-214 & R1-241: mixed biped + armless fl2v scopes tail clause to specific character
        v_fl2v = compile_video_prompt(self.presets, ["naiwa", "naidan"], mode="fl2v", motion_preset_id="happy_bounce")
        self.assertIn("奶蛋严格保持无手臂光滑圆润体态", v_fl2v["prompt"])
        self.assertNotIn("，严格保持无手臂光滑圆润体态", v_fl2v["prompt"])

        # R1-215: compile_cloud_instruction(supports_refs=False) deduplicates & strips ref wording in char_anchors
        naiwa = self.presets.get_variant("naiwa", strict=True)
        t_cloud = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], scene_text="海边散步", style_id="azure_horizon"),
            self.presets,
        )[0]
        cloud_p = compile_cloud_instruction(
            t_cloud,
            protocol="openai_generations",
            supports_refs=False,
            char_anchors=[naiwa["identity_anchor"]],
        )
        self.assertNotIn("严格忠实参考图", cloud_p)
        self.assertNotIn("参考图", cloud_p)
        self.assertNotIn("角色外观特征：", cloud_p)

        # R1-216, R1-250, R1-251 & R1-241: compile_local_lora_instruction
        t_clay_back = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], scene_text="背影站在海边", style_id="clay_stopmotion"),
            self.presets,
        )[0]
        p_clay_back = compile_local_lora_instruction(
            t_clay_back,
            trigger_word="naiwa_frog\r\n\x00\u202e",
            char_anchor=naiwa["identity_anchor"] + "\n\x00\u200b",
        )
        self.assertIn("背影轮廓", p_clay_back)
        self.assertNotIn("\r", p_clay_back)
        self.assertNotIn("\n", p_clay_back)
        self.assertNotIn("\x00", p_clay_back)
        self.assertNotIn("\u202e", p_clay_back)
        self.assertNotIn("\u200b", p_clay_back)

        t_closed_back = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], scene_text="背影闭眼站在海边", style_id="amber_noir_film"),
            self.presets,
        )[0]
        p_closed_back = compile_local_lora_instruction(
            t_closed_back,
            trigger_word="naiwa_frog",
            char_anchor=naiwa["identity_anchor"],
        )
        self.assertIn("背影轮廓", p_closed_back)
        self.assertNotIn("可爱小嘴表情", p_closed_back)

        t_16bit = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                style_mode="custom",
                custom_style_text="16-bit pixel art style",
                scene_text="海边散步",
            ),
            self.presets,
        )[0]
        p_16bit = compile_local_lora_instruction(t_16bit, trigger_word="naiwa_frog")
        self.assertNotIn("圆润光滑卡通面部", p_16bit)

        # R1-241: clay_stopmotion + clay_campsite yields night lighting & drops contradictory 无松树蘑菇
        campsite_txt = next(sc["text"] for sc in self.presets.scenes if sc["id"] == "clay_campsite")
        t_camp = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                style_mode="world",
                style_id="clay_stopmotion",
                scene_preset_id="clay_campsite",
                scene_text=campsite_txt,
            ),
            self.presets,
        )[0]
        self.assertEqual(t_camp.reference_strategy, "custom_single_canvas")
        self.assertEqual(t_camp.canvas_color, (24, 28, 36))
        self.assertNotIn("无松树蘑菇", t_camp.instruction)

        # R1-242: sticker mode no longer flags bare 咖啡 or 标本 as scene locations
        t_coffee = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], creation_type="sticker", scene_text="手里端着冰咖啡微笑"),
            self.presets,
        )[0]
        self.assertNotIn("严格忽略上述文字中的地点", t_coffee.instruction)

        # R1-244: hand-verb rewrite negation guards
        naidan = self.presets.get_variant("naidan", strict=True)
        for neg_txt in ("没有拿着杯子", "不想打伞", "没有双手拿着杯子", "不要手里撑着伞"):
            adapted, notices = _adapt_scene_text_for_anatomy(neg_txt, [naidan])
            self.assertEqual(adapted, neg_txt)
            self.assertEqual(notices, [])

        # R1-245: naimao + ramen_bowl does not suggest carrying hot bowl in mouth
        t_cat_ramen = compile_generation_tasks(
            CompileRequest(char_ids=["naimao"], outfit_preset_id="ramen_bowl", style_id="ukiyoe_woodblock"),
            self.presets,
        )[0]
        self.assertIn("物品稳放地面不悬空", t_cat_ramen.instruction)
        self.assertNotIn("用嘴自然轻衔", t_cat_ramen.instruction)

        # R1-247: monochrome ref wording matches character anatomy
        cyano_ref = REPO_ROOT / "assets" / "styles" / "cyanotype_blueprint.jpg"
        t_mono_arm = compile_generation_tasks(
            CompileRequest(char_ids=["naidan"], style_mode="ref", style_ref_path=cyano_ref, scene_text="草地散步"),
            self.presets,
        )[0]
        self.assertNotIn("手脚", t_mono_arm.instruction)
        self.assertIn("包括躯干、肚皮与双眼", t_mono_arm.instruction)

        t_mono_quad = compile_generation_tasks(
            CompileRequest(char_ids=["naigou"], style_mode="ref", style_ref_path=cyano_ref, scene_text="草地散步"),
            self.presets,
        )[0]
        self.assertNotIn("手脚", t_mono_quad.instruction)
        self.assertIn("包括躯干、肚皮、四肢与双眼", t_mono_quad.instruction)

        # R2-009: non-prop body-part raises must NOT become detached limbs for armless/quadruped chars,
        # while real props ("举起杯子", "高高举起奖杯") keep rewriting cleanly.
        naimao = self.presets.get_variant("naimao", strict=True)
        naigou = self.presets.get_variant("naigou", strict=True)
        for pose_txt in ("举起双手欢呼", "高高举起双手欢呼", "举起双臂", "举起左手", "举起右手", "举起一只手", "举起两手"):
            arm_adapted, _ = _adapt_scene_text_for_anatomy(pose_txt, [naidan])
            self.assertNotIn("放着双手", arm_adapted)
            self.assertNotIn("放着双臂", arm_adapted)
            self.assertNotIn("放着左手", arm_adapted)
            self.assertNotIn("放着右手", arm_adapted)
            self.assertNotIn("放着一只手", arm_adapted)
            self.assertNotIn("放着两手", arm_adapted)
            for quad_ch in (naimao, naigou):
                quad_adapted, _ = _adapt_scene_text_for_anatomy(pose_txt, [quad_ch])
                self.assertNotIn("摆放着双手", quad_adapted)
                self.assertNotIn("摆放着双臂", quad_adapted)
                self.assertNotIn("摆放着左手", quad_adapted)
                self.assertNotIn("摆放着右手", quad_adapted)
                self.assertNotIn("摆放着一只手", quad_adapted)
                self.assertNotIn("摆放着两手", quad_adapted)
        prop_adapted, prop_notices = _adapt_scene_text_for_anatomy("举起杯子庆祝", [naidan])
        self.assertIn("身旁紧挨着稳稳放着杯子", prop_adapted)
        self.assertEqual(len(prop_notices), 1)
        trophy_adapted, _ = _adapt_scene_text_for_anatomy("高高举起奖杯", [naigou])
        self.assertIn("身前稳稳摆放着奖杯", trophy_adapted)

        # R2-010: extended _NEG_GUARD protects 不能/不会/不用/没用/不想用/不要用/没有用 & nested verb anchors
        for neg_txt in (
            "不用筷子吃饭",
            "不想用筷子吃面",
            "没用双手捧着碗",
            "不能高高举起牌子",
            "不会打伞",
            "不要用双手捧着碗",
            "没有用双手捧着碗",
            "不能高举着牌子",
            "不使用筷子吃饭",
            "不要使用筷子",
            "不能举起双手",
        ):
            adapted, notices = _adapt_scene_text_for_anatomy(neg_txt, [naidan])
            self.assertEqual(adapted, neg_txt, f"negated phrase corrupted: {neg_txt} -> {adapted}")
            self.assertEqual(notices, [])

        # R3-002: clause-scoped negation protects modifier-separated 筷子 / 右手打伞 / 塑料雨伞打伞 phrases
        # in single non-biped and mixed-anatomy modes, while preserving positive clauses after delimiters/conjunctions.
        naiwa = self.presets.get_variant("naiwa", strict=True)
        for neg_txt in (
            "不使用竹筷子吃面",
            "不能用这双筷子吃",
            "不用木筷子吃饭",
            "不要用长筷子夹菜",
            "不要拿这双筷子吃",
            "没有用木筷子夹菜",
            "没拿着竹筷子吃",
            "别拿竹筷子吃",
            "不敢用筷子吃饭",
            "不要握起筷子吃",
            "别夹着木筷子吃",
            "不能用右手打伞",
            "不使用塑料雨伞打伞",
            "不要撑着红伞",
            "不打伞",
        ):
            for grp in ([naidan], [naigou], [naiwa, naidan]):
                adapted, notices = _adapt_scene_text_for_anatomy(neg_txt, grp)
                self.assertEqual(adapted, neg_txt, f"negated phrase corrupted ({[c['id'] for c in grp]}): {neg_txt} -> {adapted}")
                self.assertEqual(notices, [], f"unexpected notice for negated phrase: {neg_txt}")

        # Positive clauses after comma or contrastive conjunctions still adapt cleanly
        for pos_after_neg, keep_part, expect_adapted in (
            ("不要撑着红伞，拿着杯子", "不要撑着红伞", "身旁紧挨着稳稳放着杯子"),
            ("不用木筷子吃面，举起杯子喝汤", "不用木筷子吃面", "身旁紧挨着稳稳放着杯子"),
            ("不用竹筷子吃面但拿着勺子", "不用竹筷子吃面", "身旁紧挨着稳稳放着勺子"),
            ("不能用右手打伞却举起奖杯", "不能用右手打伞", "身旁紧挨着稳稳放着奖杯"),
            ("不使用塑料雨伞打伞而是捧着茶杯", "不使用塑料雨伞打伞", "身旁紧挨着稳稳放着茶杯"),
        ):
            adapted, notices = _adapt_scene_text_for_anatomy(pos_after_neg, [naidan])
            self.assertIn(keep_part, adapted)
            self.assertIn(expect_adapted, adapted)
            self.assertEqual(len(notices), 1)

        # Mixed-anatomy group still grounds positive clause after comma while skipping negated clause
        mix_adapted, mix_notices = _adapt_scene_text_for_anatomy("不用木筷子吃面，举起杯子庆祝", [naiwa, naidan])
        self.assertEqual(len(mix_notices), 1)
        self.assertIn("举起", mix_notices[0]["message"])
        self.assertNotIn("筷子", mix_notices[0]["message"])
        self.assertIn("绝不长出多余手臂", mix_adapted)

        # Non-negating lexical compounds (特别/迫不及待/未来/不停/不高兴地/在没有人的街上) must NOT suppress adaptation
        for pos_txt in (
            "特别开心地举起杯子",
            "迫不及待地拿起筷子吃拉面",
            "在未来城市里捧着咖啡",
            "不停地挥手",
            "不高兴地拿着杯子",
            "在没有人的街上打伞",
        ):
            adapted, notices = _adapt_scene_text_for_anatomy(pos_txt, [naidan])
            self.assertNotEqual(adapted, pos_txt, f"positive phrase wrongly suppressed: {pos_txt}")
            self.assertEqual(len(notices), 1)

        # R4-034: positive idioms & non-governing attributive/adverbial/prior-clause modifiers must still adapt
        for pos_r4 in (
            "恨不得立刻打伞",
            "舍不得地抱着玩偶",
            "不得了地挥手",
            "无所不能地举起奖杯",
            "不要紧地挥手",
            "不要紧地举起杯子",
            "不敢相信地捧着咖啡",
            "绝不认输地挥手",
            "不会儿就举起杯子",
            "在禁止通行的路口打伞",
            "拒绝别人后拿着杯子",
            "把不要钱的赠品捧着",
            "不用说他正拿着杯子",
            "不用担心地捧着茶杯",
            "不用客气地拿起杯子",
            "不在乎地挥手",
        ):
            adapted, notices = _adapt_scene_text_for_anatomy(pos_r4, [naidan])
            self.assertNotEqual(adapted, pos_r4, f"R4-034 positive phrase wrongly suppressed: {pos_r4}")
            self.assertEqual(len(notices), 1, f"R4-034 missing notice for {pos_r4}")
        for pos_mix in ("恨不得立刻打伞", "不要紧地举起杯子", "不用说他正拿着杯子", "绝不认输地挥手"):
            mix_a, mix_n = _adapt_scene_text_for_anatomy(pos_mix, [naiwa, naidan])
            self.assertEqual(len(mix_n), 1, f"R4-034 mixed mode missed notice for {pos_mix}")
            self.assertIn("绝不长出多余手臂", mix_a)

        # R4-035: negated locative/prepositional clauses stay negated in single & mixed modes
        for neg_loc in (
            "不要在下雨的屋檐下撑着伞",
            "不能在晴朗的湖边打伞",
            "别在拥挤的地铁里举手",
            "不要在雨中的街道上打伞",
            "请勿在教室的走廊里挥手",
            "禁止在拥挤的车厢内举起双手",
            "不要在没有人的屋檐下撑着伞",
            "不能从桌上的碗里拿筷子",
            "不要对着门前的镜子挥手",
        ):
            for grp in ([naidan], [naigou], [naiwa, naidan]):
                adapted, notices = _adapt_scene_text_for_anatomy(neg_loc, grp)
                self.assertEqual(
                    adapted,
                    neg_loc,
                    f"R4-035 negated locative corrupted ({[c['id'] for c in grp]}): {neg_loc} -> {adapted}",
                )
                self.assertEqual(notices, [], f"R4-035 unexpected notice for {neg_loc}")

        # R5-022: real negated 不用提.../不用管... clauses stay negated while positive idioms still adapt
        for neg_r5022 in (
            "不用提着重物挥手",
            "不用提着袋子打伞",
            "不用提着水桶举手",
            "不用提前拿起杯子",
            "不用管子拿着杯子",
            "不用提着重物打伞",
        ):
            for grp in ([naidan], [naigou], [naiwa, naidan]):
                adapted, notices = _adapt_scene_text_for_anatomy(neg_r5022, grp)
                self.assertEqual(
                    adapted,
                    neg_r5022,
                    f"R5-022 negated clause corrupted ({[c['id'] for c in grp]}): {neg_r5022} -> {adapted}",
                )
                self.assertEqual(notices, [], f"R5-022 unexpected notice for {neg_r5022}")
        for pos_r5022 in (
            "不用提他正拿着杯子",
            "不用管他直接打伞",
            "不用说他正拿着杯子",
        ):
            adapted, notices = _adapt_scene_text_for_anatomy(pos_r5022, [naidan])
            self.assertNotEqual(adapted, pos_r5022, f"R5-022 positive idiom wrongly suppressed: {pos_r5022}")
            self.assertEqual(len(notices), 1, f"R5-022 missing notice for {pos_r5022}")

        # R5-023: clause-leading strong prohibitions with 的/地/后 stay negated; prepositional-lead & non-prohibitions still adapt
        for neg_r5023 in (
            "不要让我的猫打伞",
            "不能用别人的杯子举手",
            "禁止让你的宠物拿着杯子",
            "严禁拿别人的东西挥手",
            "请勿触碰别人的伞打伞",
            "切勿把我的杯子举起",
            "不允许拿别人的筷子吃面",
            "禁止进入禁地打伞",
            "不要站在湿地挥手",
            "严禁踩踏草地举手",
            "请勿在原地挥手",
            "不能在空地打伞",
            "禁止雨后打伞",
            "不要退后挥手",
            "严禁背后挥手",
            "请勿饭后拿着杯子",
            "不准在雨后打伞",
            "不许之后举起杯子",
        ):
            for grp in ([naidan], [naiwa, naidan]):
                adapted, notices = _adapt_scene_text_for_anatomy(neg_r5023, grp)
                self.assertEqual(
                    adapted,
                    neg_r5023,
                    f"R5-023 prohibition corrupted ({[c['id'] for c in grp]}): {neg_r5023} -> {adapted}",
                )
                self.assertEqual(notices, [], f"R5-023 unexpected notice for {neg_r5023}")
        for pos_r5023 in (
            "在禁止通行的路口打伞",
            "把禁止带走的道具捧着",
            "绝不认输地挥手",
            "拒绝别人后拿着杯子",
        ):
            adapted, notices = _adapt_scene_text_for_anatomy(pos_r5023, [naidan])
            self.assertNotEqual(adapted, pos_r5023, f"R5-023 positive modifier wrongly suppressed: {pos_r5023}")
            self.assertEqual(len(notices), 1, f"R5-023 missing notice for {pos_r5023}")

        # Non-biped mixed rewrite ("不用手") must NOT falsely negate subsequent positive verbs in same clause
        nb_adapted, nb_notices = _adapt_scene_text_for_anatomy("用筷子吃面还拿着杯子", [naidan, naigou])
        self.assertIn("低头凑近碗边不用手", nb_adapted)
        self.assertIn("身旁紧挨着稳稳摆放着杯子", nb_adapted)
        self.assertEqual(len(nb_notices), 1)

        # R2-011: padded gen_mode / creation_type / style_mode are stripped consistently
        t_padded = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                gen_mode=" single ",
                creation_type=" scene ",
                style_mode=" world ",
                style_id="pastel_mist",
                scene_text="草地散步",
            ),
            self.presets,
        )
        self.assertEqual(len(t_padded), 1)
        self.assertIn("草地散步", t_padded[0].instruction)
        t_padded_custom = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa", "naidan"],
                gen_mode=" batch ",
                creation_type=" scene ",
                style_mode=" custom ",
                custom_style_text="手绘水彩",
                scene_text="阳光草地",
            ),
            self.presets,
        )
        self.assertEqual(len(t_padded_custom), 2)
        self.assertIn("手绘水彩", t_padded_custom[0].instruction)

        # R2-012: back-view belly_pat strips only character anchor prefix, preserving user scene clause verbatim
        t_back = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                style_mode="world",
                style_id="pastel_mist",
                scene_text="背影，保持浅米白肚皮",
            ),
            self.presets,
        )[0]
        p_back = compile_local_lora_instruction(
            t_back,
            trigger_word="naiwa_frog",
            char_anchor="大奶蛙，浅米白肚皮，圆润体型",
        )
        self.assertIn("画面环境与场景：背影，保持浅米白肚皮", p_back)
        head_before_scene = p_back.split("；画面环境与场景：", 1)[0]
        self.assertNotIn("浅米白肚皮", head_before_scene)
        self.assertIn("梨形背影轮廓", p_back)

        # R2-022: unpaired UTF-16 surrogates are stripped by _sanitize_prompt_text
        from app.prompt_compiler import _sanitize_prompt_text

        self.assertEqual(_sanitize_prompt_text("abc\ud800def\udfffghi"), "abcdefghi")
        t_surr = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                style_mode="world",
                style_id="pastel_mist",
                scene_text="在草地\ud800散步",
            ),
            self.presets,
        )[0]
        self.assertIn("在草地散步", t_surr.instruction)
        t_surr.instruction.encode("utf-8")

    def test_r1_storage_core_regressions(self) -> None:
        import io
        import threading
        from unittest import mock
        from PIL import Image
        from app import storage as st_mod
        from app.storage import StudioStorage, _normalize_ref_url, _unlink_link_or_junction

        # R1-254: _normalize_ref_url normalizes backslashes before lstrip
        self.assertEqual(_normalize_ref_url(r"\data\outputs\a.png"), "data/outputs/a.png")

        # R1-217: _unlink_link_or_junction falls back to rmdir on Windows directory symlinks
        fake_link = mock.MagicMock(spec=Path)
        fake_link.__fspath__.return_value = "C:\\fake\\dirlink"
        fake_link.unlink.side_effect = PermissionError("Access denied")
        with (
            mock.patch.object(st_mod.os, "name", "nt"),
            mock.patch.object(st_mod.os.path, "islink", return_value=True),
            mock.patch.object(st_mod.os.path, "isjunction", return_value=False, create=True),
        ):
            _unlink_link_or_junction(fake_link)
        fake_link.rmdir.assert_called_once()

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            storage = StudioStorage(REPO_ROOT, self.presets, data_dir=td)

            # R1-219: get_run_index scans directly without calling get_session
            s0 = storage.list_sessions()[0]
            r0_id = s0["runs"][0]["id"]
            with mock.patch.object(storage, "get_session", side_effect=AssertionError("must not deepcopy")):
                self.assertEqual(storage.get_run_index(s0["id"], r0_id), 0)
                self.assertIsNone(storage.get_run_index(s0["id"], "missing_run"))

            # R1-258: get_internal_settings deepcopies nested custom dicts; save_uploaded_style_ref writes atomically
            eff1 = storage.get_internal_settings()
            eff1["cloud_custom_headers"]["X-Mutated"] = "bad"
            self.assertEqual(storage.get_internal_settings()["cloud_custom_headers"], {})
            buf = io.BytesIO()
            Image.new("RGB", (32, 32), (10, 20, 30)).save(buf, "PNG")
            up = storage.save_uploaded_style_ref("ref.png", buf.getvalue())
            self.assertTrue(up["url"].startswith("data/uploads/ref_"))
            self.assertIsNotNone(storage.resolve_media_url(up["url"]))

            # R1-263: toggle_work_star returns deep copy
            w_id = s0["runs"][0]["items"][0]["id"]
            starred_copy = storage.toggle_work_star(w_id, True)
            assert starred_copy is not None
            starred_copy["label"] = "MUTATED"
            self.assertNotEqual(storage.find_work(w_id)[2]["label"], "MUTATED")

            # R1-012, R1-221 & R1-222: replace_work_image copies/pops loraUsed AND renders caption outside _lock
            new_img = storage.outputs_dir / "r1_reroll.png"
            Image.new("RGB", (64, 64), (100, 150, 200)).save(new_img, "PNG")
            storage.apply_work_caption(w_id, "burst", "测试字幕")
            lock_free_in_render: list[bool] = []
            orig_render = st_mod.render_captioned_image

            def _wrapped_render(*args, **kwargs):
                probe: list[bool] = []
                def _try_lock() -> None:
                    acquired = storage._lock.acquire(blocking=False)
                    if acquired:
                        storage._lock.release()
                    probe.append(acquired)
                t = threading.Thread(target=_try_lock)
                t.start()
                t.join(timeout=2)
                lock_free_in_render.append(bool(probe and probe[0]))
                return orig_render(*args, **kwargs)

            lora_meta = {"charId": "naiwa", "weight": 0.8}
            with mock.patch.object(st_mod, "render_captioned_image", side_effect=_wrapped_render):
                res1 = storage.replace_work_image(
                    w_id,
                    "data/outputs/r1_reroll.png",
                    extra_fields={"loraUsed": lora_meta},
                )
            assert res1 is not None
            self.assertEqual(lock_free_in_render, [True], "replace_work_image must render outside storage._lock")
            self.assertEqual(res1["loraUsed"], {"charId": "naiwa", "weight": 0.8})
            lora_meta["weight"] = 999
            self.assertEqual(storage.find_work(w_id)[2]["loraUsed"]["weight"], 0.8)

            new_img2 = storage.outputs_dir / "r1_reroll2.png"
            Image.new("RGB", (64, 64), (120, 130, 140)).save(new_img2, "PNG")
            res2 = storage.replace_work_image(
                w_id,
                "data/outputs/r1_reroll2.png",
                extra_fields={"loraUsed": None},
            )
            assert res2 is not None
            self.assertNotIn("loraUsed", res2)

            # R1-266: _render_caption_locked tolerates missing "image" key
            orphan_item = {"id": "w_no_img", "captionStyle": "burst", "captionText": "hi"}
            self.assertIsNone(storage._render_caption_locked(orphan_item))
            self.assertEqual(orphan_item["captionedImage"], "")

            # R1-263: save_custom_character returns deep copy
            preview_sheet = storage.tmp_dir / "custom_preview_sheet.png"
            Image.new("RGB", (300, 100), (245, 245, 245)).save(preview_sheet, "PNG")
            saved_char = storage.save_custom_character("奶测试", "测试花纹", "naiwa", preview_sheet)
            saved_char["name"] = "MUTATED_CHAR"
            self.assertTrue(all(c["name"] != "MUTATED_CHAR" for c in storage.list_custom_characters()))

            # R1-254: _prune_stale_orphan_outputs fails closed when active-job provider raises
            old_orphan = storage.outputs_dir / "old_orphan_check.png"
            old_orphan.write_bytes(b"png")
            old_ts = 1_000_000.0
            st_mod.os.utime(old_orphan, (old_ts, old_ts))
            storage.set_extra_referenced_urls_provider(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
            try:
                self.assertEqual(storage._prune_stale_orphan_outputs(max_age_sec=60), 0)
                self.assertTrue(old_orphan.exists())
            finally:
                storage.set_extra_referenced_urls_provider(None)

            # R1-260: update_settings resolves cloud_key_pool_mode before validating cloud_api_key
            pub_set = storage.update_settings({"cloud_key_pool_mode": "raw_passthrough", "cloud_api_key": "sk-test-123456"})
            self.assertEqual(pub_set["cloud_key_pool_mode"], "raw_passthrough")
            self.assertTrue(pub_set["cloud_api_key_set"])

            # R1-218: tampered custom_characters.json with "." / "a/.." rejected & delete_custom_character(".") blocked
            keep_dir = storage.custom_chars_dir / "custom_vid_char"
            keep_dir.mkdir(parents=True, exist_ok=True)
            (keep_dir / "front.png").write_bytes(b"ok")
            storage._custom_chars_file.write_text(
                json.dumps([
                    {"id": ".", "name": "dot"},
                    {"id": "a/..", "name": "slash"},
                    {"id": "custom_vid_char", "name": "有效角色"},
                ]),
                encoding="utf-8",
            )
            reloaded = StudioStorage(REPO_ROOT, self.presets, data_dir=td)
            self.assertEqual([c["id"] for c in reloaded.list_custom_characters()], ["custom_vid_char"])
            self.assertFalse(reloaded.delete_custom_character("."))
            self.assertTrue((keep_dir / "front.png").is_file())

            # R1-256: _backup_corrupt_file refuses symlink/junction and marks read-only
            fake_json = td / "fake.json"
            fake_json.write_text("{}", encoding="utf-8")
            with (
                mock.patch.object(st_mod, "_is_link_or_junction", return_value=True),
                mock.patch.object(st_mod.shutil, "copy2", side_effect=AssertionError("must not copy link")),
            ):
                self.assertIsNone(storage._backup_corrupt_file(fake_json, "corrupt"))
                self.assertIn(fake_json, storage._readonly_files)

            # R1-257: sidecar .json preserved when sibling image exists
            sib_png = storage.outputs_dir / "shared_stem.png"
            sib_jpg = storage.outputs_dir / "shared_stem.jpg"
            sib_json = storage.outputs_dir / "shared_stem.json"
            sib_png.write_bytes(b"png")
            sib_jpg.write_bytes(b"jpg")
            sib_json.write_text("{}", encoding="utf-8")
            with storage._lock:
                storage._safe_unlink_data_urls_locked(["data/outputs/shared_stem.png"])
            self.assertFalse(sib_png.exists())
            self.assertTrue(sib_json.exists(), "sidecar .json must stay while sibling .jpg exists")
            with storage._lock:
                storage._safe_unlink_data_urls_locked(["data/outputs/shared_stem.jpg"])
            self.assertFalse(sib_json.exists(), "sidecar .json removed after last sibling image unlinked")

            # R1-261 & R1-262: quarantine failure preserves cloud_video_jobs.json; whitespace job_id ignored & UnicodeEncodeError safe
            storage.save_cloud_video_job({"job_id": "   ", "task_id": "t0"})
            self.assertEqual(storage.list_cloud_video_jobs(), [])
            ue = UnicodeEncodeError("utf-8", "x", 0, 1, "bad")
            with mock.patch.object(storage, "_atomic_write_json", side_effect=ue):
                with self.assertRaisesRegex(ValueError, "tid_unicode"):
                    storage.save_cloud_video_job({"job_id": "vj1", "task_id": "tid_unicode"})

            raw_jobs = [{"bad": 1}, {"job_id": "vj_ok", "task_id": "t1"}]
            storage._cloud_video_jobs_file.write_text(json.dumps(raw_jobs), encoding="utf-8")
            with mock.patch.object(storage, "_quarantine_video_job_records", return_value=False):
                storage._load_cloud_video_jobs()
            self.assertEqual(json.loads(storage._cloud_video_jobs_file.read_text(encoding="utf-8")), raw_jobs)

            # R1-223: apply_work_caption and batch_apply_work_caption CAS-check gif & gifClipWindow
            vid_file = storage.outputs_dir / "vid_cas.mp4"
            vid_file.write_bytes(b"mp4")
            gif_file = storage.outputs_dir / "vid_cas_1.gif"
            gif_file.write_bytes(b"gif")
            sid_v, rid_v, _, _ = storage.begin_run_in_session(s0["id"], {"kind": "video"})
            storage.append_item_to_run(
                sid_v,
                rid_v,
                {
                    "id": "wv_cas_1",
                    "mediaType": "video",
                    "video": "data/outputs/vid_cas.mp4",
                    "gif": "data/outputs/vid_cas_1.gif",
                    "gifClipWindow": {"startSec": 0.0, "endSec": 2.0},
                    "image": "",
                },
            )
            created_during_cas: list[Path] = []
            cas_step = [0]

            def _fake_vid_render(work_id, src_mp4, norm, **kwargs):
                cas_step[0] += 1
                p_mp4 = storage.captioned_dir / f"cap_{work_id}_cas.mp4"
                p_gif = storage.captioned_dir / f"cap_{work_id}_cas.gif"
                p_png = storage.captioned_dir / f"cap_{work_id}_cas.png"
                for p in (p_mp4, p_gif, p_png):
                    p.write_bytes(b"x")
                created_during_cas.extend([p_mp4, p_gif, p_png])
                # Simulate concurrent _post_video_clip_gif updating gifClipWindow during Phase 2
                storage.update_work_media_fields(
                    work_id,
                    {"gifClipWindow": {"startSec": float(cas_step[0]), "endSec": float(cas_step[0] + 2)}},
                )
                return p_mp4, p_gif, p_png

            with mock.patch.object(storage, "_render_video_caption_files", side_effect=_fake_vid_render):
                with self.assertRaisesRegex(ValueError, "动图或截取片段"):
                    storage.apply_work_caption("wv_cas_1", "burst", "字幕")
            self.assertTrue(all(not p.exists() for p in created_during_cas))

            created_during_cas.clear()
            with mock.patch.object(storage, "_render_video_caption_files", side_effect=_fake_vid_render):
                updated, skipped = storage.batch_apply_work_caption(["wv_cas_1"], "burst", "字幕")
            self.assertEqual(updated, [])
            self.assertEqual(skipped, ["wv_cas_1"])
            self.assertTrue(all(not p.exists() for p in created_during_cas))


if __name__ == "__main__":
    unittest.main()
