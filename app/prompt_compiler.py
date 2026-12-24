"""V2 Five-Layer Prompt Compiler, Two-Layer Anti-Conflict Engine & Blank-Canvas-First Router.

Key architectural principles validated by local Qwen-Image-2.1 benchmarks:
1. Character identity is locked via clean 3-view reference sheets, NOT verbose anatomy essays.
2. Blank target-ratio canvas placed at <image1> unlocks all 8 aspect ratios AND prevents style
   reference boards from locking the background composition when the user describes a new scene.
3. Two-layer conflict resolution:
   - Layer 1 (Structural mutual exclusion): style mode (world/custom/ref) isolates branches;
     solid white background is OFF by default.
   - Layer 2 (Chinese intent detection + 4-slot yielding): lighting/time conflicts yield only the
     style's `lighting` slot while keeping texture/medium/palette; scene location conflicts yield
     `solid_bg` unless explicitly forced.
4. Anatomy-aware guardrails protect armless (奶蛋/奶豆) and quadruped (奶狗/奶猫) characters from
   floating props or hallucinated limbs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.presets_loader import PresetBundle

SCENE_LOCATION_KEYWORDS: tuple[str, ...] = (
    "便利店", "地铁", "海边", "雪地", "超市", "后厨", "厨房", "咖啡", "咖啡馆", "湖面",
    "街头", "街角", "教室", "工位", "办公室", "走廊", "公园", "山坡", "草地", "屋檐",
    "车厢", "火锅", "餐馆", "拉面", "拉面摊", "书桌", "卧室", "阳台", "露营", "篝火",
    "公交", "站台", "石桥", "江南", "温泉", "森林", "操场", "图书馆", "沙漠", "雪山",
    "商场", "酒吧", "电影院", "机场", "高铁", "海滩", "太空", "月球", "火星", "池塘",
    "夜市", "天台", "电梯", "菜市场", "游乐场", "花海", "竹林", "木屋", "客厅", "窗边",
    "书房", "游轮", "甲板", "宇宙", "空间站", "宿舍", "奶茶店", "甜品店", "书店", "医院",
    "学校", "教堂", "古堡", "草原", "泳池", "飞机", "火车", "舞台", "雪道", "滑雪场", "网吧", "游艇",
)

NIGHT_LIGHTING_KEYWORDS: tuple[str, ...] = (
    "深夜", "午夜", "凌晨", "夜晚", "黑夜", "晚上", "夜里", "雨夜", "星空", "繁星", "月光",
    "夜景", "路灯", "霓虹", "篝火", "暗夜",
)

SUNSET_LIGHTING_KEYWORDS: tuple[str, ...] = (
    "傍晚", "黄昏", "日落", "夕阳", "晚霞", "暮色",
)

DAY_LIGHTING_KEYWORDS: tuple[str, ...] = (
    "晴天", "艳阳", "正午", "大太阳", "清晨", "早晨", "烈日", "晴朗", "阳光明媚", "白天",
    "午后", "下午", "中午", "上午", "阳光", "日光", "日出", "蓝天",
)

WEATHER_KEYWORDS: tuple[str, ...] = (
    "暴雨", "大雨", "小雨", "下雨", "雨夜", "暴雪", "大雪", "飘雪", "下雪", "雷雨", "大雾", "阴天",
)

NIGHT_STYLES = {"amber_noir_film", "neon_rain_cyber"}
DAY_STYLES = {"azure_horizon", "pastel_mist", "impressionist_oil", "needle_felt_craft", "risograph_zine"}

PROP_HAND_KEYWORDS: tuple[str, ...] = (
    "拿着", "举着", "举起", "捧着", "撑着", "打着", "打伞", "端着", "握着", "提着", "拎着",
    "双手", "手里", "挥着", "筷子", "碰杯", "抱着", "抓着", "钓鱼", "写代码", "喝", "吃", "烤",
)


@dataclass
class CompileRequest:
    char_ids: list[str]
    gen_mode: str = "single"  # "single" | "batch" | "group"
    scene_text: str = ""
    scene_preset_id: str = "free"
    style_mode: str = "world"  # "world" | "custom" | "ref"
    style_id: str | None = None
    custom_style_text: str = ""
    style_ref_path: Path | None = None
    ratio: str = "3:4"
    solid_bg: bool = False
    force_solid_bg: bool = False
    force_preset_lighting: bool = False
    auto_yield_bg: bool = True
    auto_yield_light: bool = True
    allow_direct_scene_embed: bool = True
    quality: str = "turbo"


@dataclass
class CompiledTask:
    target_char_ids: list[str]
    label: str
    reference_strategy: str  # "blank_canvas_first" | "direct_style_embed" | "solid_white_canvas" | "custom_single_canvas"
    canvas_size: tuple[int, int]
    canvas_color: tuple[int, int, int]
    reference_images: list[Path]
    instruction: str
    conflicts_resolved: list[dict[str, str]] = field(default_factory=list)
    slots_used: dict[str, str] = field(default_factory=dict)
    style_name: str = ""


def _first_match(text: str, keywords: tuple[str, ...]) -> str | None:
    for kw in keywords:
        if kw in text:
            return kw
    return None


def _detect_lighting_conflict(scene_text: str, style_id: str | None) -> tuple[bool, str | None]:
    if not scene_text or not style_id:
        return False, None
    night_hit = _first_match(scene_text, NIGHT_LIGHTING_KEYWORDS)
    sunset_hit = _first_match(scene_text, SUNSET_LIGHTING_KEYWORDS)
    day_hit = _first_match(scene_text, DAY_LIGHTING_KEYWORDS)
    weather_hit = _first_match(scene_text, WEATHER_KEYWORDS)

    if style_id in DAY_STYLES and (night_hit or sunset_hit or weather_hit):
        return True, night_hit or sunset_hit or weather_hit
    if style_id in NIGHT_STYLES and (day_hit or sunset_hit):
        return True, day_hit or sunset_hit
    if style_id in {"cobalt_gallery", "biscuit_softbox", "retro_ccd_flash"} and (night_hit or sunset_hit or day_hit or weather_hit):
        return True, night_hit or sunset_hit or day_hit or weather_hit
    return False, None


def _is_explicit_native_preset(req: CompileRequest, style: dict[str, Any], presets: PresetBundle) -> bool:
    """Only allow fast direct-embed when scene is completely empty OR user selected an explicit native_embed preset matching the same style."""
    cleaned = (req.scene_text or "").strip()
    if not cleaned:
        return True
    if not req.scene_preset_id or req.scene_preset_id == "free":
        return False
    preset = next((p for p in presets.scenes if p["id"] == req.scene_preset_id), None)
    if not preset or not preset.get("native_embed"):
        return False
    if preset.get("style_id") != style["id"]:
        return False
    # Ensure user didn't heavily rewrite the preset text into a completely different scene
    preset_txt = (preset.get("text") or "").strip()
    return bool(preset_txt and (cleaned == preset_txt or preset_txt[:10] in cleaned))


def _anatomy_guardrail(chars: list[dict[str, Any]], scene_text: str) -> str:
    hints: list[str] = []
    has_hand_prop = _first_match(scene_text, PROP_HAND_KEYWORDS) is not None
    mentions_umbrella = "伞" in scene_text
    for ch in chars:
        anatomy = ch.get("anatomy", "biped")
        name = ch["name"]
        extra = (ch.get("anatomy_hint") or "").strip()
        if anatomy == "armless":
            base_rule = extra or "严格保持无手臂光滑圆润体态"
            hints.append(
                f"{name}{base_rule}，身体两侧必须保持完全平滑连续的圆润弧线，绝对严禁长出任何手臂、圆球小手或短爪；"
                f"若场景中有随身物品，必须自然平放在身前地面或桌面上由它低头观看或靠在旁边，绝不要凭空添加未提及的配饰或物品"
            )
        elif anatomy == "quadruped":
            if mentions_umbrella:
                hints.append(
                    f"{name}严格保持四足圆润体态与清晰自然的上翘尾巴，雨伞可改为自然戴在头顶的雨帽或稳稳立在身旁地面，绝对不要悬空漂浮"
                )
            elif has_hand_prop:
                hints.append(
                    f"{name}严格保持四足圆润体态与清晰自然的上翘尾巴，场景中涉及的物品必须稳稳立在身旁地面或用嘴自然轻衔贴合，绝对不要悬空漂浮，也不要凭空添加未提及的帽子或雨伞"
                )
            else:
                hints.append(f"{name}{extra or '严格保持四足圆润体态与清晰自然的上翘尾巴'}")
        else:
            # For biped characters, avoid forcing a static standing/sitting pose when user wrote a concrete action scene
            if scene_text:
                if ch["id"] == "xiaonaiwa":
                    hints.append(f"{name}严格做出用户描述的动作与手持道具互动，保持娇小圆胖比例且无多余尾巴")
                elif ch["id"] == "naishu":
                    hints.append(f"{name}严格做出用户描述的动作与手持道具互动，保持大圆鼠耳、门牙笑与自然上翘的暖黄细尾巴")
                elif ch["id"] == "naifen":
                    hints.append(f"{name}严格做出用户描述的动作与手持道具互动，严格保持柔粉色皮肤与深灰色手脚不串色")
                else:
                    hints.append(f"{name}严格做出用户描述的动作与手持道具互动，不要僵硬照搬三视图的静止站姿或坐姿")
            elif extra:
                hints.append(f"{name}{extra}")
    return "；".join(hints)


def enhance_scene_prompt(
    scene_text: str,
    style: dict[str, Any] | None = None,
    chars: list[dict[str, Any]] | None = None,
) -> str:
    """Expand sparse user prompts into vivid, concrete plain-Chinese scene descriptions (idempotent)."""
    raw = (scene_text or "").strip()
    if not raw:
        return "傍晚温暖柔光下坐在窗边木桌前发呆，桌上放着一杯冒着热气的饮品，柔和空气氛围与自然景深构图"

    short_templates = {
        "吃火锅": "坐在热气腾腾的川味火锅店木桌前开心吃红油火锅，桌上摆着肥牛、毛肚、青菜和蘸料小碗，温暖喧闹的餐馆灯光与真实生活氛围",
        "加班": "深夜独自坐在空荡荡的办公室工位电脑前加班，眼下略带疲惫，桌上放着咖啡杯和一摞文件，落地窗外是模糊的城市夜色灯光",
        "摸鱼": "下午阳光斜照的办公室工位上偷偷靠在椅背上喝奶茶发呆摸鱼，电脑屏幕微亮，桌面摆着小绿植和便签纸",
        "喝奶茶": "午后惬意地坐在街角奶茶店窗边高脚凳上喝一杯珍珠奶茶，窗外是温暖的街景与柔和自然光",
        "露营": "傍晚在开阔草地露营帐篷旁围着温暖的橘色篝火烤棉花糖，头顶是深蓝渐暗的暮色微风与点点星光",
        "滑雪": "戴着毛线护耳帽和护目镜在阳光灿烂的洁白雪道上开心滑雪，身后扬起细碎雪雾，远处是蓝天雪山",
        "看海": "站在微风轻拂的海岸木栈道上安静眺望波光粼粼的蔚蓝大海，头顶飘着蓬松白云，清透自然日光",
        "睡觉": "窝在柔软蓬松的米白色大被窝里盖着小被子香甜打瞌睡，床头台灯洒下柔和暖光，治愈松弛氛围",
    }
    for key, expanded in short_templates.items():
        if raw == key:
            return expanded

    additions: list[str] = []
    if len(raw) <= 10:
        additions.append("前景与环境细节清晰完整")
    has_light = any(
        w in raw
        for w in ("光", "影", "氛围", "日落", "夕阳", "傍晚", "黄昏", "深夜", "夜晚", "晚上", "午夜", "凌晨", "清晨", "阳光", "霓虹", "星空")
    )
    if not has_light:
        if style and style.get("slots", {}).get("lighting"):
            additions.append(style["slots"]["lighting"].split("，")[0])
        else:
            additions.append("柔和自然的环境光影与细腻空气氛围")
    if not any(w in raw for w in ("景深", "构图", "镜头", "留白", "质感", "自然融合")):
        additions.append("主体突出且与环境构图自然融合")

    if not additions:
        return raw
    sep = "" if raw.endswith(("，", "。", "！", "？")) else "，"
    return f"{raw}{sep}{'，'.join(additions)}"


def _compile_single_slice(
    req: CompileRequest,
    target_chars: list[dict[str, Any]],
    presets: PresetBundle,
    label: str,
    media_resolver: Any | None = None,
) -> CompiledTask:
    ratio_cfg = presets.get_ratio(req.ratio)
    canvas_size = (int(ratio_cfg["width"]), int(ratio_cfg["height"]))
    scene_text = (req.scene_text or "").strip()
    conflicts: list[dict[str, str]] = []
    slots_used: dict[str, str] = {}

    # Layer 1 & Layer 2 conflict check: solid white background vs explicit scene description
    matched_loc = _first_match(scene_text, SCENE_LOCATION_KEYWORDS)
    effective_solid_bg = bool(req.solid_bg)
    if effective_solid_bg and matched_loc and req.auto_yield_bg and not req.force_solid_bg:
        effective_solid_bg = False
        conflicts.append(
            {
                "type": "solid_bg_yielded",
                "message": f"检测到场景词“{matched_loc}”，已自动让位关闭纯白底以渲染完整环境",
                "override_key": "force_solid_bg",
                "override_label": "强制纯白底",
            }
        )

    def _resolve_char_sheet(ch: dict[str, Any]) -> Path:
        raw_p = str(ch["sheet_path"])
        if media_resolver is not None:
            resolved = media_resolver(raw_p)
            if resolved is not None:
                return resolved
        return presets.resolve_path(raw_p)

    char_paths = [_resolve_char_sheet(ch) for ch in target_chars]
    anatomy_clause = _anatomy_guardrail(target_chars, scene_text)
    is_group = len(target_chars) >= 2

    # Helper describing character binding by dynamic <imageK> indices
    def describe_char_refs(start_idx: int) -> str:
        if not is_group:
            ch = target_chars[0]
            return (
                f"主角严格采用 <image{start_idx}> 中的{ch['name']}（{ch['identity_anchor']}），"
                f"画面中只保留一只完整角色自然融入场景，绝对不要保留白底三视图或多只并排"
            )
        parts = [
            f"<image{start_idx + i}> 中的{ch['name']}（{ch['identity_anchor']}）"
            for i, ch in enumerate(target_chars)
        ]
        return (
            f"画面同框呈现 {'、'.join(parts)} 共 {len(target_chars)} 位角色，"
            f"每位角色各只保留一只完整身体自然互动，严格保持各自肤色与外貌特征不串色，绝对不要保留白底三视图"
        )

    # ---- CASE 1: Solid Pure White Sticker / Cutout Mode ----
    if effective_solid_bg:
        style_desc = ""
        ref_imgs = list(char_paths)
        if req.style_mode == "custom" and req.custom_style_text.strip():
            style_desc = f"，画面质感与笔触参考：{req.custom_style_text.strip()}"
        elif req.style_mode == "ref" and req.style_ref_path and Path(req.style_ref_path).is_file():
            style_idx = 2 + len(char_paths)
            ref_imgs.append(Path(req.style_ref_path))
            style_desc = f"，主体笔触与材质风格参考 <image{style_idx}>，但完全去掉其原有背景只保留纯白底"
        elif req.style_mode == "world" and req.style_id:
            st = presets.get_style(req.style_id)
            if st["category"] in ("painting", "print", "craft"):
                style_desc = f"，主体材质与笔触呈现{st['name']}风格（{st['slots']['texture']}）"

        scene_clause = f"动作与表情：{scene_text}" if scene_text else "正面可爱生动表情全身居中特写"
        instruction = (
            f"在 <image1> 的纯净纯白色画布上居中绘制单幅高清表情包立绘："
            f"{describe_char_refs(2)}；{scene_clause}；{anatomy_clause}{style_desc}；"
            f"背景必须保持绝对纯净无杂物的纯白色（#FFFFFF），柔和立体影棚光影，画面无任何文字或水印。"
        )
        return CompiledTask(
            target_char_ids=[c["id"] for c in target_chars],
            label=label,
            reference_strategy="solid_white_canvas",
            canvas_size=canvas_size,
            canvas_color=(255, 255, 255),
            reference_images=ref_imgs,
            instruction=instruction,
            conflicts_resolved=conflicts,
            slots_used={"background": "纯净纯白底 (#FFFFFF)"},
            style_name="纯白底",
        )

    # ---- CASE 2: User Custom Free-Text Style (No Style Board — Blank Canvas First!) ----
    if req.style_mode == "custom":
        custom_style = req.custom_style_text.strip() or "自然高清摄影质感，细腻真实光影"
        scene_clause = scene_text or "在轻松治愈的日常环境里自然放松"
        instruction = (
            f"在 <image1> 的画布上全新创作一幅完整画面："
            f"{describe_char_refs(2)}；"
            f"画面内容：{scene_clause}；"
            f"画面风格与材质完全按用户要求表现：{custom_style}；"
            f"{anatomy_clause}；"
            f"主体与场景光影真实融合，构图饱满协调，画面无杂乱文字或水印。"
        )
        return CompiledTask(
            target_char_ids=[c["id"] for c in target_chars],
            label=label,
            reference_strategy="custom_single_canvas",
            canvas_size=canvas_size,
            canvas_color=(226, 224, 218),
            reference_images=char_paths,
            instruction=instruction,
            conflicts_resolved=conflicts,
            slots_used={"custom_style": custom_style},
            style_name=f"自定义：{custom_style[:12]}",
        )

    # ---- CASE 3: User Uploaded Style Reference Image (Always Blank Canvas First!) ----
    if req.style_mode == "ref":
        if not req.style_ref_path or not Path(req.style_ref_path).is_file():
            raise ValueError("请先上传一张风格参考图，或切换到「风格库 / 自定义画风」后再生成。")
        style_idx = 2 + len(char_paths)
        scene_clause = scene_text or "在符合参考图色调与氛围的环境中悠闲停留"
        instruction = (
            f"在 <image1> 的画布上全新构图创作："
            f"{describe_char_refs(2)}；"
            f"画面内容：{scene_clause}；"
            f"画风、色彩体系与媒介质感严格学习 <image{style_idx}>，但完全按上述画面内容重新搭建场景构图（不要照搬 <image{style_idx}> 原有的具体物体或人物）；"
            f"{anatomy_clause}；"
            f"画面无杂乱文字或水印。"
        )
        return CompiledTask(
            target_char_ids=[c["id"] for c in target_chars],
            label=label,
            reference_strategy="blank_canvas_first",
            canvas_size=canvas_size,
            canvas_color=(226, 224, 218),
            reference_images=[*char_paths, Path(req.style_ref_path)],
            instruction=instruction,
            conflicts_resolved=conflicts,
            slots_used={"style_ref": Path(req.style_ref_path).name},
            style_name="风格参考图",
        )

    # ---- CASE 4: Curated 12 Original Desensitized Style Library ----
    style = presets.get_style(req.style_id or presets.defaults["style_id"])
    board_path = presets.resolve_path(style["board_path"])
    slots = dict(style["slots"])

    # Layer 2 conflict check: lighting / time conflict yielding
    light_conflict, light_kw = _detect_lighting_conflict(scene_text, style["id"])
    yield_lighting = bool(light_conflict and req.auto_yield_light and not req.force_preset_lighting)
    if yield_lighting:
        conflicts.append(
            {
                "type": "lighting_yielded",
                "message": f"检测到“{light_kw}”光线描述，已让位【{style['name']}】原有光照，仅保留笔触与质感",
                "override_key": "force_preset_lighting",
                "override_label": "恢复风格原光线",
            }
        )

    # Safe inverted default: ALWAYS use Blank-Canvas-First for ANY custom user-written scene so
    # style boards NEVER lock background composition! Only use fast direct 2-ref embed when
    # scene is empty OR user picked an explicit native_embed preset matching the same 3:4 style.
    native_scene = _is_explicit_native_preset(req, style, presets)
    use_direct_embed = (
        req.allow_direct_scene_embed
        and not is_group
        and req.ratio == "3:4"
        and not yield_lighting
        and native_scene
    )

    if use_direct_embed:
        # [style_board (<image1>), char_sheet(s) (<image2..>)]
        scene_clause = scene_text or f"在{style['name']}风格的画面环境中自然放松停留"
        slots_used = {
            "lighting": slots["lighting"],
            "palette": slots["palette"],
            "texture": slots["texture"],
            "composition": slots["composition"],
        }
        instruction = (
            f"参考 <image1> 的【{style['name']}】视觉风格、色彩体系与媒介质感（{slots['texture']}；{slots['palette']}），"
            f"{describe_char_refs(2)}；"
            f"画面内容：{scene_clause}；"
            f"光影氛围：{slots['lighting']}；"
            f"{anatomy_clause}；"
            f"角色自然融入环境光影与笔触质感，画面无任何文字、印章或水印。"
        )
        return CompiledTask(
            target_char_ids=[c["id"] for c in target_chars],
            label=label,
            reference_strategy="direct_style_embed",
            canvas_size=canvas_size,
            canvas_color=(226, 224, 218),
            reference_images=[board_path, *char_paths],
            instruction=instruction,
            conflicts_resolved=conflicts,
            slots_used=slots_used,
            style_name=style["name"],
        )

    # DEFAULT & UNIVERSAL ROUTE: Blank-Canvas-First!
    # Optimization validated on real 8 GB GPU runs: when a *photographic* style board has
    # contradictory lighting/weather (e.g., bright daytime azure beach vs. midnight campfire),
    # dropping the photo board avoids daytime sky bleed AND cuts 8 GB VRAM latency in half,
    # while keeping its lens/color-film texture in text! Non-photo art media (painting/print/craft)
    # keep the board for physical brushwork/material transfer.
    scene_clause = scene_text or f"展现{style['name']}艺术氛围的轻松治愈日常场景"
    if yield_lighting and style.get("category") == "photo":
        is_night_req = _first_match(scene_text, NIGHT_LIGHTING_KEYWORDS) is not None
        is_day_req = _first_match(scene_text, DAY_LIGHTING_KEYWORDS) is not None and not is_night_req
        avoid_light = "不要出现违和的暗夜霓虹或棚拍暗光" if is_day_req else "不要出现违和的白天蓝天或棚拍强光"
        slots_used = {
            "lighting": f"已让位给用户描述（{light_kw}）",
            "palette": f"按“{light_kw}”实景自然调色",
            "texture": slots["texture"],
            "composition": "按新场景自由构图",
        }
        instruction = (
            f"在 <image1> 的画布上全新构图创作一幅完整实景画面："
            f"{describe_char_refs(2)}；"
            f"画面内容：{scene_clause}；"
            f"画面严格按用户描述的“{light_kw}”环境真实布光与氛围调色，{avoid_light}；"
            f"镜头与画质保留【{style['name']}】摄影质感（{slots['texture']}）；"
            f"{anatomy_clause}；"
            f"主体与场景光影自然融合，画面干净完整，绝对无任何文字、字母、印章或水印。"
        )
        return CompiledTask(
            target_char_ids=[c["id"] for c in target_chars],
            label=label,
            reference_strategy="custom_single_canvas",
            canvas_size=canvas_size,
            canvas_color=(24, 28, 36) if is_night_req else (226, 224, 218),
            reference_images=char_paths,
            instruction=instruction,
            conflicts_resolved=conflicts,
            slots_used=slots_used,
            style_name=style["name"],
        )

    # [blank_canvas(W,H) (<image1>), char_sheet(s) (<image2..N>), style_board (<imageN+1>)]
    style_idx = 2 + len(char_paths)
    if yield_lighting:
        light_clause = (
            f"完全放弃 <image{style_idx}> 原有的白天或预设光照，严格按用户描述的“{light_kw}”环境重新布光"
        )
        slots_used = {
            "lighting": f"已让位给用户描述（{light_kw}）",
            "palette": slots["palette"],
            "texture": slots["texture"],
            "composition": "按新场景自由构图",
        }
    else:
        light_clause = f"光影参考：{slots['lighting']}"
        slots_used = {
            "lighting": slots["lighting"],
            "palette": slots["palette"],
            "texture": slots["texture"],
            "composition": "按新场景自由构图",
        }

    instruction = (
        f"在 <image1> 的画布上全新构图创作一幅完整场景："
        f"{describe_char_refs(2)}；"
        f"画面内容：{scene_clause}；"
        f"画风与媒介严格继承 <image{style_idx}> 的【{style['name']}】质感（{slots['texture']}；配色参考：{slots['palette']}），"
        f"绝对不要沿用 <image{style_idx}> 原有的风景、建筑或空背景构图，必须 100% 按用户描述重新搭建全新场景；"
        f"{light_clause}；"
        f"{anatomy_clause}；"
        f"画面干净完整，绝对无任何文字、字母、印章或水印。"
    )
    return CompiledTask(
        target_char_ids=[c["id"] for c in target_chars],
        label=label,
        reference_strategy="blank_canvas_first",
        canvas_size=canvas_size,
        canvas_color=(226, 224, 218),
        reference_images=[*char_paths, board_path],
        instruction=instruction,
        conflicts_resolved=conflicts,
        slots_used=slots_used,
        style_name=style["name"],
    )


def compile_generation_tasks(
    req: CompileRequest,
    presets: PresetBundle,
    custom_chars: list[dict[str, Any]] | None = None,
    media_resolver: Any | None = None,
) -> list[CompiledTask]:
    """Compile a user request into one or more atomic generation tasks (single / batch / group)."""
    unique_ids: list[str] = []
    for cid in req.char_ids or [presets.defaults["char_id"]]:
        if cid not in unique_ids:
            unique_ids.append(cid)
        if len(unique_ids) >= 8:
            break  # Max 8 chars (+1 blank canvas +1 style board = 10 max Qwen-Image-2.1 inputs)
    chars = [presets.get_variant(cid, custom_chars) for cid in unique_ids]

    if req.gen_mode == "batch" and len(chars) >= 2:
        return [_compile_single_slice(req, [ch], presets, label=ch["name"], media_resolver=media_resolver) for ch in chars]

    if req.gen_mode == "group" and len(chars) >= 2:
        # Cap group composition to max 4 co-starring characters for reliable framing
        group_chars = chars[:4]
        label = " + ".join(c["name"] for c in group_chars[:2]) + (f" 等{len(group_chars)}位" if len(group_chars) > 2 else "")
        return [_compile_single_slice(req, group_chars, presets, label=label, media_resolver=media_resolver)]

    ch = chars[0]
    return [_compile_single_slice(req, [ch], presets, label=ch["name"], media_resolver=media_resolver)]
