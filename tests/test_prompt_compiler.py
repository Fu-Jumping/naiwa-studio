from __future__ import annotations

import unittest
from pathlib import Path

from app.presets_loader import load_presets
from app.prompt_compiler import CompileRequest, compile_generation_tasks, enhance_scene_prompt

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

        # Verify all 8 character identity anchors rely on 3-view sheets rather than conflicting eye-color essays
        for v in self.presets.variants:
            anc = v["identity_anchor"]
            self.assertNotIn("绿色圆眼", anc, f"Hardcoded eye essay in {v['id']} breaks sunglasses/closed-eye prompts")
            self.assertNotIn("浅绿圆眼", anc)
            self.assertNotIn("绿色大眼", anc)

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


if __name__ == "__main__":
    unittest.main()
