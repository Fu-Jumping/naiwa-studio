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

        # Painterly art style + night conflict keeps oil brushwork board while yielding daytime lighting
        req_oil = CompileRequest(
            char_ids=["naigou"],
            gen_mode="single",
            scene_text="深夜暴雨打着透明雨伞在路灯下等公交车",
            style_mode="world",
            style_id="impressionist_oil",
            ratio="3:4",
        )
        t_oil = compile_generation_tasks(req_oil, self.presets)[0]
        self.assertEqual(t_oil.reference_strategy, "blank_canvas_first")
        self.assertEqual(len(t_oil.reference_images), 2)
        self.assertIn("完全放弃 <image3> 原有的白天晴空光照", t_oil.instruction)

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

    def test_solid_bg_yields_to_scene_location_unless_forced(self) -> None:
        req_yield = CompileRequest(
            char_ids=["naidan"],
            scene_text="在便利店门口喝热饮",
            solid_bg=True,
            force_solid_bg=False,
            ratio="1:1",
        )
        t_yield = compile_generation_tasks(req_yield, self.presets)[0]
        self.assertNotEqual(t_yield.reference_strategy, "solid_white_canvas")
        self.assertTrue(any(c["type"] == "solid_bg_yielded" for c in t_yield.conflicts_resolved))

        req_force = CompileRequest(
            char_ids=["naidan"],
            scene_text="在便利店门口喝热饮",
            solid_bg=True,
            force_solid_bg=True,
            ratio="1:1",
        )
        t_force = compile_generation_tasks(req_force, self.presets)[0]
        self.assertEqual(t_force.reference_strategy, "solid_white_canvas")
        self.assertEqual(t_force.canvas_color, (255, 255, 255))
        self.assertEqual(t_force.canvas_size, (1024, 1024))
        self.assertIn("绝对严禁长出任何手臂", t_force.instruction)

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

    def test_solid_bg_edge_cases_and_anatomy_guardrails(self) -> None:
        # solid_bg + style_mode="ref" without file MUST still raise ValueError
        with self.assertRaises(ValueError):
            compile_generation_tasks(
                CompileRequest(char_ids=["naiwa"], solid_bg=True, style_mode="ref", style_ref_path=None),
                self.presets,
            )

        # neon_rain_cyber must NOT inject neon rain texture onto pure-white sticker
        t_white_neon = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], solid_bg=True, style_mode="world", style_id="neon_rain_cyber"),
            self.presets,
        )[0]
        self.assertEqual(t_white_neon.reference_strategy, "solid_white_canvas")
        self.assertNotIn("霓虹", t_white_neon.instruction)

        # Flat ink style on solid_bg avoids studio-lighting contradiction
        t_white_ink = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], solid_bg=True, style_mode="world", style_id="shuimo_ink"),
            self.presets,
        )[0]
        self.assertNotIn("柔和立体影棚光影", t_white_ink.instruction)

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

    def test_orthogonal_action_presets_combine_with_style_scenes_and_anatomy_guardrails(self) -> None:
        # Style-scoped scene (shuimo_ink -> shuimo_mountain) + independent Action (cool_sunglasses)
        shuimo_text = next(p["text"] for p in self.presets.scenes if p["id"] == "shuimo_mountain")
        t_mix = compile_generation_tasks(
            CompileRequest(
                char_ids=["xiaonaiwa"],
                scene_preset_id="shuimo_mountain",
                scene_text=shuimo_text,
                action_preset_id="cool_sunglasses",
                style_mode="world",
                style_id="shuimo_ink",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertIn("黑色墨镜", t_mix.instruction)
        self.assertIn("青松奇石", t_mix.instruction)
        self.assertEqual(t_mix.slots_used.get("action"), "戴墨镜叉腰")
        # Must NOT force visible green eyes or non-existent cream belly on xiaonaiwa when wearing sunglasses!
        self.assertNotIn("绿色圆眼", t_mix.instruction)
        self.assertNotIn("浅米白圆肚皮", t_mix.instruction)
        self.assertIn("绝对严禁在镜框上方额外画出一双露出的眼睛", t_mix.instruction)

        # Verify all 8 character identity anchors rely on 3-view sheets rather than conflicting eye/expression essays
        for v in self.presets.variants:
            anc = v["identity_anchor"]
            self.assertNotIn("绿色圆眼", anc, f"Hardcoded eye essay in {v['id']} breaks sunglasses/closed-eye prompts")
            self.assertNotIn("浅绿圆眼", anc)
            self.assertNotIn("绿色大眼", anc)
            self.assertNotIn("弯月眯眼", anc, f"Hardcoded expression in {v['id']} breaks sunglasses/sleeping/sad prompts")
            self.assertNotIn("开心笑嘴", anc, f"Hardcoded smile in {v['id']} breaks sad/crying prompts")

        # Action preset alone on pure-white sticker mode MUST NOT trigger location yield
        t_sticker = compile_generation_tasks(
            CompileRequest(
                char_ids=["naidan"],
                scene_text="",
                action_preset_id="hold_hot_drink",
                solid_bg=True,
                ratio="1:1",
            ),
            self.presets,
        )[0]
        self.assertEqual(t_sticker.reference_strategy, "solid_white_canvas")
        self.assertIn("温热饮品", t_sticker.instruction)
        # Armless guardrail triggers from action_preset_id even when scene_text is empty!
        self.assertIn("绝对严禁长出任何手臂", t_sticker.instruction)
        self.assertNotIn("双手捧着", t_sticker.instruction)
        self.assertIn("身前地面稳稳放着", t_sticker.instruction)

        # Quadruped + eat_noodles action MUST use quadruped_text (zero chopsticks!)
        t_cat_noodle = compile_generation_tasks(
            CompileRequest(
                char_ids=["naimao"],
                scene_text="",
                action_preset_id="eat_noodles",
                style_mode="world",
                style_id="ukiyoe_woodblock",
                ratio="16:9",
            ),
            self.presets,
        )[0]
        self.assertNotIn("举起筷子", t_cat_noodle.instruction)
        self.assertIn("趴在碗边低头大口嗦面", t_cat_noodle.instruction)
        # Naimao non-sleeping action MUST lock its iconic wide-set open green eyes & forbid generic cat nose/whiskers!
        self.assertIn("宽眼距绿色圆眼", t_cat_noodle.instruction)
        self.assertIn("绝对不要画成闭眼普通卡通猫", t_cat_noodle.instruction)

        # When naimao explicitly sleeps (doze_blanket), open-eye lock yields cleanly so sleeping works!
        t_cat_sleep = compile_generation_tasks(
            CompileRequest(
                char_ids=["naimao"],
                action_preset_id="doze_blanket",
                style_mode="world",
                style_id="pastel_mist",
            ),
            self.presets,
        )[0]
        self.assertNotIn("宽眼距绿色圆眼", t_cat_sleep.instruction)
        self.assertIn("无三角形猫鼻头", t_cat_sleep.instruction)

        # Quadruped + hold_umbrella action preset uses quadruped adaptation (zero floating umbrella!)
        t_cat_umb = compile_generation_tasks(
            CompileRequest(
                char_ids=["naimao"],
                scene_text="",
                action_preset_id="hold_umbrella",
                style_mode="world",
                style_id="pastel_mist",
                ratio="3:4",
            ),
            self.presets,
        )[0]
        self.assertIn("透明小雨帽", t_cat_umb.instruction)
        self.assertNotIn("撑着一把", t_cat_umb.instruction)

        # Mixed-anatomy group (biped + armless) splits action phrasing cleanly per anatomy!
        t_mix_grp = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa", "naidan"],
                gen_mode="group",
                action_preset_id="hug_gift_box",
                style_mode="world",
                style_id="pastel_mist",
                ratio="3:2",
            ),
            self.presets,
        )[0]
        self.assertIn("大奶蛙双手开心地抱着", t_mix_grp.instruction)
        self.assertIn("奶蛋身前紧贴着稳稳放有", t_mix_grp.instruction)

        # Unknown action_preset_id strictly rejected
        with self.assertRaises(ValueError):
            compile_generation_tasks(
                CompileRequest(char_ids=["naiwa"], action_preset_id="nonexistent_action"),
                self.presets,
            )

    def test_creative_free_text_guardrails_ref_transfer_and_explicit_text_intent(self) -> None:
        # 1. Armless free-text hand verbs are rewritten cleanly without losing user props/emotions
        t_naidan = compile_generation_tasks(
            CompileRequest(
                char_ids=["naidan"],
                scene_text="头戴金色迷你小皇冠，双手高高举着一座闪亮金奖杯开心欢呼庆祝",
                solid_bg=True,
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

        # 3. style_mode="ref" elevates artistic medium transformation to prevent 3D photoreal fallback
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
        self.assertIn("彻底转化并严格复刻 <image3>", t_ref.instruction)
        self.assertIn("彻底脱离角色参考图原本的3D软胶影棚写实质感", t_ref.instruction)
        self.assertIn("简单微笑嘴型", t_ref.instruction)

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
        # 1. luminous_watercolor keeps blank_canvas_first with board; clay_stopmotion & needle_felt_craft
        #    drop scenery boards on new scenes (custom_single_canvas) while still yielding lighting cleanly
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
        self.assertEqual(t_wc_night.reference_strategy, "blank_canvas_first")
        self.assertTrue(t_wc_night.style_ref_is_board)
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

    def test_six_new_orthogonal_actions_across_all_anatomies(self) -> None:
        new_actions = [
            ("facepalm_sigh", "捂住额头", "闭眼皱眉", "垂下耳朵"),
            ("thumbs_up_wink", "竖起大拇指", "挺起光滑圆润身板", "轻扬尾巴"),
            ("point_dramatic", "单手指向前方", "微微前倾", "绝不长出多余手臂或人类手指"),
            ("magnifying_clue", "手里拿着一把复古圆框放大镜", "身旁立架稳稳架着", "身旁地面支架稳稳立着"),
            ("propeller_cap_blank", "竹蜻蜓", "无手臂光滑圆润体态", "四足乖巧蹲坐"),
            ("chef_hat_pan", "熟练颠锅", "身前灶台稳稳放着", "台面稳稳放着"),
        ]
        for action_id, biped_tok, armless_tok, quad_tok in new_actions:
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

    def test_h2_solid_bg_yields_on_official_environment_scenes(self) -> None:
        # Official non-"free" environment scenes auto-yield solid_bg even if keyword matching varies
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
                    scene_preset_id=scene_id,
                    scene_text=sc_text,
                    style_mode="world",
                    style_id=style_id,
                    solid_bg=True,
                    force_solid_bg=False,
                    ratio="3:4",
                ),
                self.presets,
            )[0]
            self.assertNotEqual(t.reference_strategy, "solid_white_canvas", f"{scene_id} failed to yield solid_bg")
            self.assertTrue(any(c["type"] == "solid_bg_yielded" for c in t.conflicts_resolved))

        # Action-only on "free" scene with empty scene_text preserves solid_white_canvas
        t_keep = compile_generation_tasks(
            CompileRequest(
                char_ids=["naidan"],
                scene_preset_id="free",
                scene_text="",
                action_preset_id="thumbs_up_wink",
                solid_bg=True,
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

        # L20: retro_ccd_flash removed from LIGHTING_BOARD_DROP_STYLES & solid_bg handles style_id=None fallback
        self.assertNotIn("retro_ccd_flash", LIGHTING_BOARD_DROP_STYLES)
        t_solid_default = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                solid_bg=True,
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
            _mutate_json("variants.json", lambda d: d["variants"][0].__setitem__("default_style", "unknown_style"))
            _mutate_json("params.json", lambda d: d["defaults"].__setitem__("scene_id", "unknown_scene"))

    def test_naigou_face_guardrail_and_craft_material_board_drop(self) -> None:
        # Normal rainy night scene keeps naigou's no-nose + crescent eyes + visible happy mouth + anti-profile lock
        t_rain = compile_generation_tasks(
            CompileRequest(
                char_ids=["naigou"],
                scene_text="深夜下着小雨的便利店门口湿漉漉人行道上",
                action_preset_id="raincoat_snack",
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
        # CP-01: naigou sunglasses / sleep / headphones omit crescent smile and crying wording
        for aid in ("cool_sunglasses", "doze_blanket", "wear_headphones"):
            t = compile_generation_tasks(
                CompileRequest(char_ids=["naigou"], action_preset_id=aid, style_id="pastel_mist"),
                self.presets,
            )[0]
            self.assertNotIn("弯月眯眼", t.instruction, aid)
            self.assertNotIn("开心笑嘴", t.instruction, aid)
            self.assertNotIn("开心张嘴笑嘴型", t.instruction, aid)
            self.assertNotIn("即使表达委屈、流泪等情绪", t.instruction, aid)
            self.assertIn("无黑色狗鼻子", t.instruction, aid)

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
            for solid in (False, True):
                t = compile_generation_tasks(
                    CompileRequest(
                        char_ids=["custom_empty_hint"], style_mode=sm, style_id="amber_noir_film",
                        style_ref_path=ref_board if sm == "ref" else None, scene_text="", solid_bg=solid,
                    ),
                    self.presets,
                    custom_chars=custom_empty,
                )[0]
                self.assertNotIn("；；", t.instruction, f"{sm}/solid={solid}")
                self.assertNotIn("；，", t.instruction, f"{sm}/solid={solid}")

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


if __name__ == "__main__":
    unittest.main()
