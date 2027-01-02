"""V2 Five-Layer Prompt Compiler, Two-Layer Anti-Conflict Engine & Blank-Canvas-First Router.

Key architectural principles validated by local Qwen-Image-2.1 benchmarks:
1. Character identity is locked via clean 3-view reference sheets, NOT verbose anatomy essays.
2. Blank target-ratio canvas placed at <image1> unlocks all 8 aspect ratios AND prevents style
   reference boards from locking the background composition when the user describes a new scene.
3. Two-layer conflict resolution:
   - Layer 1 (Structural mutual exclusion): creation_type ("scene" | "sticker") completely isolates
     pure-white meme sticker generation from style/scene presets; style mode (world/custom/ref)
     isolates scene branches.
   - Layer 2 (Chinese intent detection + 4-slot yielding): lighting/time conflicts yield only the
     style's `lighting` slot while keeping texture/medium/palette; photographic/neon lighting
     styles drop their clashing board cleanly.
4. Anatomy-aware guardrails protect armless (奶蛋/奶豆), quadruped (奶狗/奶猫), and biped
   characters without leaking unmentioned example props or overriding user action poses.
"""

from __future__ import annotations

import colorsys
from dataclasses import dataclass, field, replace
import logging
import math
from pathlib import Path
import re
from typing import Any

from app.presets_loader import PresetBundle

_log = logging.getLogger("naiwa.prompt_compiler")

SCENE_LOCATION_KEYWORDS: tuple[str, ...] = (
    "便利店", "地铁", "海边", "雪地", "超市", "后厨", "厨房", "咖啡馆", "咖啡座", "湖面", "湖畔",
    "街头", "街角", "教室", "工位", "办公室", "走廊", "公园", "山坡", "草坡", "草地", "屋檐",
    "车厢", "火锅", "餐馆", "拉面", "拉面摊", "书桌", "桌面", "卧室", "阳台", "露营", "营地", "篝火",
    "公交", "站台", "石桥", "小桥", "江南", "温泉", "森林", "林地", "操场", "图书馆", "书阁", "沙漠", "雪山",
    "商场", "酒吧", "电影院", "机场", "高铁", "海滩", "太空", "月球", "火星", "池塘",
    "夜市", "天台", "电梯", "菜市场", "游乐场", "游戏厅", "花海", "花园", "花架", "花房", "花厅",
    "竹林", "木屋", "客厅", "窗边", "书房", "游轮", "甲板", "宇宙", "空间站", "宿舍", "奶茶店",
    "甜品店", "书店", "面包铺", "医院", "学校", "教堂", "古堡", "草原", "麦田", "泳池", "飞机",
    "火车", "舞台", "雪道", "滑雪场", "网吧", "游艇", "木栈道", "栈桥", "展墙", "展台", "展示台",
    "画廊", "山巅", "崖畔", "悬崖", "海浪", "礁石", "山丘", "雨巷", "灯塔", "拱门", "壁龛",
    "河湾", "村庄", "小径", "长椅", "小院", "柜台", "沙发",
    "十字路口", "路口", "街道", "马路", "路灯", "广场", "小巷",
)

# Explicit time-of-day words outweigh ambient objects like "路灯" / "晴朗"
EXPLICIT_NIGHT_KEYWORDS: tuple[str, ...] = (
    "深夜", "午夜", "凌晨", "夜晚", "黑夜", "晚上", "夜里", "雨夜", "雪夜", "月夜", "半夜", "晚间", "入夜", "通宵", "暗夜",
)
AMBIENT_NIGHT_KEYWORDS: tuple[str, ...] = (
    "星空", "繁星", "月光", "夜空", "夜景", "篝火", "极光", "银河", "烟花", "路灯", "霓虹",
)

SUNSET_LIGHTING_KEYWORDS: tuple[str, ...] = (
    "傍晚", "黄昏", "日落", "夕阳", "晚霞", "暮色",
)

EXPLICIT_DAY_KEYWORDS: tuple[str, ...] = (
    "白天", "正午", "中午", "上午", "下午", "午后", "清晨", "早晨", "烈日", "艳阳", "大太阳", "晴天", "日出", "蓝天",
)
AMBIENT_DAY_KEYWORDS: tuple[str, ...] = (
    "晴朗", "阳光明媚", "阳光", "日光",
)

WEATHER_KEYWORDS: tuple[str, ...] = (
    "暴雨", "大雨", "小雨", "下雨", "雨夜", "暴雪", "大雪", "飘雪", "下雪", "雪夜", "雷雨", "大雾", "阴天",
)
INDOOR_SCENE_KEYWORDS: tuple[str, ...] = (
    "室内", "屋里", "房间", "书房", "书桌", "课桌", "教室", "办公室", "工位", "卧室", "客厅",
    "厨房", "后厨", "宿舍", "图书馆", "便利店", "超市", "咖啡馆", "奶茶店", "甜品店", "书店",
    "医院", "地铁车厢", "车厢", "电梯", "电影院", "网吧", "酒吧", "火锅店", "餐馆", "展厅",
)

NIGHT_STYLES = {"amber_noir_film", "neon_rain_cyber"}
DAY_STYLES = {
    "azure_horizon", "pastel_mist", "impressionist_oil", "needle_felt_craft",
    "risograph_zine", "luminous_watercolor", "clay_stopmotion",
}
DRAMATIC_DARK_STYLES = {"baroque_chiaroscuro"}
STUDIO_STYLES = {"cobalt_gallery", "biscuit_softbox"}
# Styles whose reference board carries strong real-world lighting rather than flat brushwork/craft texture
LIGHTING_BOARD_DROP_STYLES = {
    "azure_horizon", "amber_noir_film", "pastel_mist",
    "cobalt_gallery", "biscuit_softbox", "neon_rain_cyber",
}
# Pure craft/material styles whose reference boards contain concrete scenery (pine trees, mushrooms, hills)
# that bleed into unrelated user scenes or force studio backdrops; render via pure-text material cues on new scenes
CRAFT_MATERIAL_BOARD_DROP_STYLES = {"clay_stopmotion", "needle_felt_craft"}
# Painterly styles whose daylight scenery boards hijack night/sunset scenes even with text yielding;
# drop the clashing board on lighting conflict and anchor medium brushwork strongly in text
PAINTING_LIGHTING_BOARD_DROP_STYLES: frozenset[str] = frozenset({"luminous_watercolor", "impressionist_oil"})
PAINTING_MEDIUM_ANCHORS: dict[str, str] = {
    "luminous_watercolor": (
        "纯手绘冷压全棉水彩纸肌理、湿画法透明颜料晕染、自然水痕扩散边缘、透明叠色层次，"
        "完整铺满画幅的丰富水彩环境背景与建筑街景光影层次，水色晕染饱满，绝不留大面积空白纸底，"
        "角色本体与全部背景统一重绘为平面透明水彩笔触，绝不退回3D写实照片"
    ),
    "impressionist_oil": (
        "纯手绘印象派厚涂架上油画质感、清晰可见的短促油画笔触、画刀颜料堆叠与亚麻画布粗纹肌理，"
        "角色本体与全部背景统一重绘为厚重油画笔触，绝不退回3D写实照片"
    ),
}
OIL_FACE_SOFTENING_STYLES: frozenset[str] = frozenset({"baroque_chiaroscuro", "impressionist_oil"})
OIL_FACE_SOFTENING_CLAUSE = (
    "背景与环境展现古典油画笔触肌理，主角身躯与面部采用柔和平滑的绘本平涂哑光粉彩质地，保持简洁软萌卡通玩偶神态；"
)
EARED_CHAR_IDS: frozenset[str] = frozenset({"naimao", "naigou", "naishu"})
EARLESS_CHAR_IDS: frozenset[str] = frozenset({"naiwa", "xiaonaiwa", "naidan", "naidou", "naifen"})

HUMAN_HAIR_KEYWORDS: tuple[str, ...] = ("长发", "短发", "刘海", "辫子", "假发", "头发")
CLOTHING_KEYWORDS: tuple[str, ...] = (
    "雨衣", "衣服", "外套", "衬衫", "裙", "西装", "毛衣", "卫衣", "围裙", "斗篷", "披风", "汉服", "和服", "毛毯", "披裹", "礼服", "睡衣",
)
STRONG_EMOTION_ACTION_IDS: frozenset[str] = frozenset({"facepalm_sigh"})
STRONG_EMOTION_KEYWORDS: tuple[str, ...] = ("捂脸", "崩溃", "大哭", "痛哭", "哭丧", "扭曲")

PROP_HAND_KEYWORDS: tuple[str, ...] = (
    "拿着", "举着", "举起", "举杯", "捧着", "撑着", "打着", "打伞", "端着", "握着", "提着", "拎着",
    "托着", "双手", "单手", "手里", "挥着", "挥手", "比心", "筷子", "碰杯", "抱着", "抓着",
    "钓鱼", "写代码", "看书", "玩手机", "弹吉他", "烤",
    "捂脸", "竖起", "大拇指", "指着", "单手指向", "指向", "放大镜", "颠锅", "平底锅",
)
PHYSICAL_PROP_KEYWORDS: tuple[str, ...] = (
    "拿着", "举着", "举起", "举杯", "捧着", "撑着", "打着", "打伞", "端着", "握着", "提着", "拎着",
    "托着", "筷子", "碰杯", "抱着", "抓着", "钓鱼", "写代码", "看书", "玩手机", "弹吉他", "烤",
    "放大镜", "颠锅", "平底锅", "杯", "碗", "奶茶", "饮料", "咖啡", "酒", "礼盒", "奖杯", "伞",
)
_NON_PROP_POSE_RE = re.compile(r"(?:双手|两手|单手)?(?:悠然)?背在身后|背手|(?:高高)?举起(?:双手|两手|双臂|一只手|右手|左手)")
_HAND_PROP_EXTRA_RE = re.compile(
    r"(?<![小好难爱])吃(?!惊|醋|亏|苦|力|紧)|喝(?!彩|倒彩|西北风|斥|令|止|问)|(?<!火)锅(?!店|馆|摊)"
)
HEAD_WEAR_KEYWORDS: tuple[str, ...] = ("帽", "头盔", "眼镜", "墨镜", "耳机", "皇冠", "发箍", "头巾", "围巾", "竹蜻蜓", "厨师帽")
EYE_OCCLUSION_KEYWORDS: tuple[str, ...] = ("墨镜", "太阳镜", "护目镜", "眼罩", "蒙眼", "泳镜")
EYE_EXPRESSION_KEYWORDS: tuple[str, ...] = ("闭眼", "微闭", "闭合", "闭上眼", "闭着眼", "眯眼", "打瞌睡", "睡觉", "睡着", "打盹", "眨眼", "流泪", "大哭")
CLOSED_EYE_KEYWORDS: tuple[str, ...] = ("闭眼", "微闭", "闭上眼", "闭着眼", "闭合", "打瞌睡", "睡觉", "睡着", "打盹")
MOUTH_EXPRESSION_KEYWORDS: tuple[str, ...] = ("开心", "大笑", "欢呼", "灿烂笑意", "微笑", "害羞", "委屈", "叹气", "生气", "吃惊", "震惊", "嘟起", "抿嘴", "张嘴", "撇嘴")

EXPLICIT_TEXT_KEYWORDS: tuple[str, ...] = (
    "写着", "写有", "印着", "印有", "刻着", "挂着写有", "字样", "大字", "小字", "题字",
    "标语", "横幅", "对联", "春联", "条幅", "手举牌", "字牌", "牌匾上写", "牌子上写", "招牌上写",
    "黑板上写", "纸条上写", "卷轴上写", "slogan", "text reading", "sign reading", "written on",
)
EXPLICIT_QUOTED_TEXT_RE = re.compile(
    r"(?:写|印|刻|字|牌|幅|匾|联|标|语|纸|黑板|卷轴|sign|banner|word|text|says?|read(?:s|ing)?).{0,16}[“「『\"'].{1,28}[”」』\"']",
    re.IGNORECASE,
)
STYLE_NO_TEXT_RE = re.compile(
    r"[，,；;]\s*(?:"
    r"(?:画面)?绝对无(?:界面血条、对话框或)?(?:书法文字或红色印章|任何文字[、或](?:方章|签名或水印|签名|标签或字母|标题栏或字母|水印)|文字或字母|任何文字)"
    r"|背景灯箱纯色发光无杂乱乱码文字"
    r")"
)

_ABSTRACT_HOLD_OBJECT = r"(?!希望|梦想|期待|幻想|心态|想法|侥幸|目的|态度|信心|决心|怀疑|好奇|善意|恶意)"
_VALID_CREATION_TYPES = frozenset({"scene", "sticker"})
_VALID_STYLE_MODES = frozenset({"world", "custom", "ref"})
_VALID_GEN_MODES = frozenset({"single", "batch", "group"})
_NEG_GUARD = (
    r"(?<![不没未无])(?:(?<!别)|(?<=特别))"
    r"(?<!没有)(?<!不想)(?<!不要)(?<!不能)(?<!不会)(?<!不用)(?<!没用)(?<!别用)(?<!未用)"
    r"(?<!不想用)(?<!不要用)(?<!没有用)(?<!不能用)(?<!不会用)"
)
_CLAUSE_BREAK_RE = re.compile(
    r"[，,。；;！？!?、\n\r（）()：:]|但是|可是|不过|然而|而是|反而|却|(?<!不)但"
)
_STRONG_CLAUSE_NEG_RE = re.compile(
    r"不要(?!紧|钱|命|脸)|(?<!无所)不能|不会(?!儿)|不想|不敢(?!相信|置信)"
    r"|不用(?!说|担心|客气|慌|管(?![子道线口路理])|愁|急|怕|谢|提(?![着起前走来去供示醒出交升炼纯取]))"
    r"|不愿(?:意)?|不必|不可(?:以)?|(?<![恨舍了怪由算顾巴免少耐急怨])不得(?!了|已)|不再|不准|不许|不允许|不该|不应该"
    r"|没用|没能|没法|未用|未曾|切勿|请勿|禁止|严禁|拒绝|无需|无须|绝不|决不|而不是|而非"
)
_DIRECT_CLAUSE_NEG_RE = re.compile(
    r"(?:没有|不是"
    r"|(?<![迫忍情爱漫毫动小乐面义由禁免])不(?![停断少同错仅但只管论料愧凡俗朽亦紧慌知禁免时久远长短大小高矮胖瘦冷热]|用(?:说|担心|客气|慌|管(?![子道线口路理])|愁|急|怕|谢|提(?![着起前走来去供示醒出交升炼纯取])))"
    r"|(?<![淹沉隐出吞埋覆])没(?![关事问错准落收顶人])"
    r"|(?<![特告分区差性类级个送离道识辨判鉴甄])别(?![人致处样的墅院名称号具出开树离])"
    r"|未(?![来必免尝知定婚满成])"
    r"|勿)"
)
_PROHIBITION_NEG_WORDS = frozenset({"不要", "不能", "禁止", "严禁", "请勿", "切勿", "不允许", "不准", "不许"})
_PROHIBITION_PREP_LEAD_RE = re.compile(r"(?:在|把|对|给|往|向|朝|从|于|将)$")
_NEG_TAIL_ACTION_LEAD_RE = re.compile(
    r"^(?:使用|用|拿|握|夹|举|高举|撑|打|捧|端|托|提|拎|抓|抱"
    r"|双手|单手|两手|右手|左手|手里|手中|高高|紧紧|直接|再|去|把|以|靠|借"
    r"|在(?!乎|意)|于|从(?!容)|往|向|朝|对着|对(?!劲|等|称|立)|给(?!力))"
)
_NEG_TAIL_ATTRIBUTIVE_RE = re.compile(
    r"^(?:"
    r"[^，,。；;！？!?]{0,8}的[^，,。；;！？!?]+"
    r"|[^，,。；;！？!?]{1,8}(?<![原草雪平空湿工场营基当外内各陆田山沙泥盆高洼绿墓圣倒落跪])地(?:[^，,。；;！？!?]{0,4})?$"
    r"|[^，,。；;！？!?]{1,8}(?:(?:之|以)后|(?<![身背脑门窗墙桌椅树车屋房前后左右上下])后)(?:[^，,。；;！？!?]{0,4})?$"
    r")"
)
_HAND_PREFIX_NEG = r"(?<!双手)(?<!单手)(?<!两手)(?<!右手)(?<!左手)(?<!手里)(?<!手中)(?<!用)"
_HOLD_ADVERB_NEG = r"(?<!高高)(?<!紧紧)(?<!开心)(?<!轻轻)(?<!稳稳)(?<!高高地)(?<!紧紧地)(?<!开心地)(?<!轻轻地)(?<!稳稳地)(?<!高)"
_HOLD_OPT_PREFIX = (
    r"(?:(?:用)?(?:双手|单手|两手|右手|左手|手里|手中)(?:高高地?|紧紧地?|开心地?|轻轻地?|稳稳地?)?"
    rf"|{_HAND_PREFIX_NEG}(?:高高地?|紧紧地?|开心地?|轻轻地?|稳稳地?)"
    rf"|{_HAND_PREFIX_NEG}{_HOLD_ADVERB_NEG})"
)
_WAVE_ADVERB_NEG = r"(?<!开心)(?<!欢快)(?<!热情)(?<!高兴)(?<!开心地)(?<!欢快地)(?<!热情地)(?<!高兴地)"
_WAVE_OPT_PREFIX = (
    r"(?:(?:开心地?|欢快地?|热情地?|高兴地?)(?:高高地?)?"
    rf"|{_WAVE_ADVERB_NEG}(?:高高地?)"
    rf"|{_WAVE_ADVERB_NEG}(?<!高高)(?<!高高地)(?<!高))"
)
_NON_PROP_BODY_PART_NEG = r"(?!双手|两手|双臂|一只手|右手|左手)"
_CHOPSTICKS_RE = re.compile(
    rf"{_NEG_GUARD}(?:(?:用)?(?:双手|单手|两手|右手|左手|手里|手中)(?:高高地?)?"
    rf"|{_HAND_PREFIX_NEG}(?:高高地?)"
    rf"|{_HAND_PREFIX_NEG}(?<!高高)(?<!高高地)(?<!高))"
    r"(?:高举着|举着|举起|拿起|拿着|拿|握着|握|夹着|使用|(?<!使)用)[^，。；！？]{0,14}筷子"
)
_CHOPSTICKS_SHORT_RE = re.compile(
    rf"{_NEG_GUARD}(?:使用|夹着)筷子"
    rf"|{_NEG_GUARD}(?<!用)(?<!夹着)(?<!拿)(?<!拿着)(?<!拿起)(?<!握)(?<!握着)(?<!举着)(?<!举起)筷子(?=吃|夹|挑|嗦|捞)"
)
_UMBRELLA_HOLD_RE = re.compile(
    rf"{_NEG_GUARD}(?:(?:手里|手中)|(?<!手里)(?<!手中))(?:撑着|打着)(?=[^，。；！？]{{0,8}}伞)"
)
_UMBRELLA_SHORT_RE = re.compile(rf"{_NEG_GUARD}打伞")
_GENERAL_HOLD_RE = re.compile(
    rf"{_NEG_GUARD}{_HOLD_OPT_PREFIX}"
    rf"(?:(?:高举着|举着|举起){_NON_PROP_BODY_PART_NEG}|捧着|捧起|端着|端起|托着|托起|拿着|拿起|握着|握起|提着|提起|拎着|拎起|抓着|抓起|抱着{_ABSTRACT_HOLD_OBJECT}|抱起)"
)
_HIPS_RE = re.compile(rf"{_NEG_GUARD}(?:(?:双手|两手)|(?<!双手)(?<!两手))叉腰")
_WAVE_RE = re.compile(
    rf"{_NEG_GUARD}{_WAVE_OPT_PREFIX}(?:举手|(?:高举着|举着|举起)(?:双手|两手|双臂|一只手|右手|左手)|挥着手|挥手|招手|比心|鼓掌|拍手)"
)

ARMLESS_HAND_VERB_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (_CHOPSTICKS_RE, "身旁放着筷子并低头凑近碗边"),
    (_CHOPSTICKS_SHORT_RE, "身旁放着筷子并低头凑近碗边"),
    (_UMBRELLA_HOLD_RE, "身旁稳稳斜靠立着"),
    (_UMBRELLA_SHORT_RE, "头戴透明小雨帽且身旁斜靠着雨伞"),
    (_GENERAL_HOLD_RE, "身旁紧挨着稳稳放着"),
    (_HIPS_RE, "挺直光滑圆润身板"),
    (_WAVE_RE, "欢快地微微侧倾圆润身子"),
)

QUADRUPED_HAND_VERB_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (_CHOPSTICKS_RE, "四足乖巧趴在碗边低头"),
    (_CHOPSTICKS_SHORT_RE, "四足乖巧趴在碗边低头"),
    (_UMBRELLA_HOLD_RE, "头戴小雨帽且身旁地面稳稳斜靠着"),
    (_UMBRELLA_SHORT_RE, "头戴透明小雨帽且身旁地面稳稳斜靠着雨伞"),
    (_GENERAL_HOLD_RE, "四足乖巧待在旁边，身前稳稳摆放着"),
    (_HIPS_RE, "四足稳稳挺立"),
    (_WAVE_RE, "四足乖巧坐好并轻抬小前爪互动"),
)

NON_BIPED_MIXED_HAND_VERB_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (_CHOPSTICKS_RE, "低头凑近碗边不用手"),
    (_CHOPSTICKS_SHORT_RE, "低头凑近碗边"),
    (_UMBRELLA_HOLD_RE, "身旁地面稳稳斜靠着"),
    (_UMBRELLA_SHORT_RE, "头戴透明小雨帽且身旁地面稳稳斜靠着雨伞"),
    (_GENERAL_HOLD_RE, "身旁紧挨着稳稳摆放着"),
    (_HIPS_RE, "稳稳挺立"),
    (_WAVE_RE, "欢快地凑近互动"),
)


@dataclass
class CompileRequest:
    char_ids: list[str]
    gen_mode: str = "single"  # "single" | "batch" | "group"
    creation_type: str = "scene"  # "scene" | "sticker"
    scene_text: str = ""
    scene_preset_id: str = "free"
    action_preset_id: str = "none"
    outfit_preset_id: str = "none"
    style_mode: str = "world"  # "world" | "custom" | "ref"
    style_id: str | None = None
    custom_style_text: str = ""
    style_ref_path: Path | None = None
    ratio: str = "3:4"
    force_preset_lighting: bool = False
    auto_yield_light: bool = True
    allow_direct_scene_embed: bool = True
    quality: str = "turbo"
    # Filled internally by `apply_auto_scene` when the user left both scene preset and description empty
    auto_scene: dict[str, str] | None = None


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
    style_ref_is_board: bool = False
    auto_scene: dict[str, str] | None = None


_PROMPT_CTRL_CHARS_RE = re.compile(
    r"[\x00-\x08\x0e-\x1f\x7f-\x84\x86-\x9f\u00ad\u061c\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ud800-\udfff\ufeff]"
)
_PROMPT_LINE_BREAK_RE = re.compile(r"[ \t]*[\r\n\x0b\x0c\x85\u2028\u2029][ \t\r\n\x0b\x0c\x85\u2028\u2029]*|\t+")


def _opt_str(val: Any, field_name: str, default: str = "") -> str:
    if val is None:
        return default
    if not isinstance(val, str):
        raise ValueError(f"{field_name} 必须是文本")
    return val


def _sanitize_prompt_text(val: str) -> str:
    """Strip C0/C1 controls, zero-width & Bidi format chars, and collapse line breaks into single spaces."""
    if not val:
        return ""
    cleaned = _PROMPT_CTRL_CHARS_RE.sub("", val)
    cleaned = _PROMPT_LINE_BREAK_RE.sub(" ", cleaned)
    return cleaned.strip()


def _char_display_name(ch: dict[str, Any]) -> str:
    for key in ("name", "id"):
        raw = ch.get(key)
        if raw is None:
            continue
        cleaned = _sanitize_prompt_text(str(raw))
        if cleaned:
            return cleaned
    return "未知角色"


def _first_match(text: str, keywords: tuple[str, ...]) -> str | None:
    for kw in keywords:
        if kw in text:
            return kw
    return None


def _classify_scene_lighting(scene_text: str) -> tuple[str | None, str | None, str | None]:
    """Return `(dominant_time_bucket, time_keyword, weather_keyword)`.

    Explicit time-of-day phrases (`白天`, `深夜`, `傍晚`) take precedence over incidental
    nouns (`晴朗`, `路灯`, `霓虹`) so compound phrases like `晴朗的夜晚` or `白天逛霓虹街`
    never misclassify in reverse.
    """
    if not scene_text:
        return None, None, None
    exp_night = _first_match(scene_text, EXPLICIT_NIGHT_KEYWORDS)
    exp_day = _first_match(scene_text, EXPLICIT_DAY_KEYWORDS)
    sunset = _first_match(scene_text, SUNSET_LIGHTING_KEYWORDS)
    amb_night = _first_match(scene_text, AMBIENT_NIGHT_KEYWORDS)
    amb_day = _first_match(scene_text, AMBIENT_DAY_KEYWORDS)
    weather = _first_match(scene_text, WEATHER_KEYWORDS)

    if exp_night:
        return "night", exp_night, weather
    if exp_day:
        return "day", exp_day, weather
    if sunset:
        return "sunset", sunset, weather
    if amb_night:
        return "night", amb_night, weather
    if amb_day:
        return "day", amb_day, weather
    return None, None, weather


def _detect_lighting_conflict(scene_text: str, style_id: str | None) -> tuple[bool, str | None, str | None]:
    """Return `(is_conflict, conflict_keyword, dominant_time_bucket)`."""
    if not scene_text or not style_id:
        return False, None, None

    bucket, time_kw, weather_kw = _classify_scene_lighting(scene_text)

    # `pastel_mist` natively depicts morning mist, so fog is harmonious
    effective_weather = None if (style_id == "pastel_mist" and weather_kw == "大雾") else weather_kw

    if style_id in DAY_STYLES:
        if bucket in ("night", "sunset"):
            return True, time_kw, bucket
        if effective_weather:
            return True, effective_weather, bucket
    elif style_id in NIGHT_STYLES:
        if bucket in ("day", "sunset"):
            return True, time_kw, bucket
    elif style_id in DRAMATIC_DARK_STYLES:
        if bucket in ("day", "sunset"):
            return True, time_kw, bucket
        if effective_weather:
            return True, effective_weather, bucket
    elif style_id in STUDIO_STYLES:
        if bucket in ("night", "sunset", "day"):
            return True, time_kw, bucket
        if effective_weather:
            return True, effective_weather, bucket

    return False, None, bucket


def _is_explicit_native_preset(req: CompileRequest, style: dict[str, Any], presets: PresetBundle) -> bool:
    """Only allow fast direct-embed when scene is empty OR user kept an explicit native_embed preset intact."""
    if req.auto_scene:
        return False
    cleaned = _sanitize_prompt_text(req.scene_text or "")
    if not cleaned:
        return True
    if not req.scene_preset_id or req.scene_preset_id == "free":
        return False
    preset = next((p for p in presets.scenes if p["id"] == req.scene_preset_id), None)
    if not preset or not preset.get("native_embed"):
        return False
    if preset.get("style_id") != style["id"]:
        return False
    preset_txt = (preset.get("text") or "").strip()
    return bool(preset_txt and cleaned == preset_txt)


# The first tag of an outfit/action is its strongest place hint; later tags only break near-ties
AUTO_SCENE_OUTFIT_WEIGHTS = (3, 1)
AUTO_SCENE_ACTION_WEIGHTS = (2, 1)
CUSTOM_MINIMAL_BACKDROP = (
    "简洁干净的氛围背景：只用与画面风格协调的柔和光线、色调与材质渐变铺底，配一片简单地面承托角色，"
    "不画具体建筑、街道或室内陈设，角色是画面唯一焦点"
)
REF_MINIMAL_BACKDROP = (
    "简洁干净的氛围背景：沿用参考图的色调、光线与笔触质感铺出柔和渐变背景，配一片简单地面承托角色，"
    "不画具体建筑、街道或室内陈设，角色是画面唯一焦点"
)


def resolve_auto_scene(req: CompileRequest, presets: PresetBundle) -> tuple[str, dict[str, str] | None]:
    """Decide the scene text for a world-style scene request whose description box is empty.

    Returns `(scene_text, auto_scene)`. `auto_scene` is None when nothing was auto-picked
    (sticker / custom / ref modes, user-typed text, or an explicitly chosen preset of this style).
    """
    scene_text_raw = _opt_str(req.scene_text, "scene_text")
    raw_text = _sanitize_prompt_text(scene_text_raw)
    creation_type = _opt_str(req.creation_type, "creation_type", "scene").strip() or "scene"
    style_mode = _opt_str(req.style_mode, "style_mode", "world").strip() or "world"
    if raw_text or creation_type != "scene" or style_mode != "world":
        return raw_text, None
    style_id = _opt_str(req.style_id, "style_id").strip() or presets.defaults["style_id"]
    style_scenes = [sc for sc in presets.scenes if sc.get("id") != "free" and sc.get("style_id") == style_id]
    if not style_scenes:
        return raw_text, None

    chosen_id = _opt_str(req.scene_preset_id, "scene_preset_id", "free").strip() or "free"
    if chosen_id != "free":
        explicit = next((sc for sc in style_scenes if sc["id"] == chosen_id), None)
        if explicit and str(explicit.get("text") or "").strip():
            return str(explicit["text"]).strip(), None

    signature = presets.get_default_scene_for_style(style_id) or style_scenes[0]
    action_id = _opt_str(req.action_preset_id, "action_preset_id", "none").strip() or "none"
    outfit_id = _opt_str(req.outfit_preset_id, "outfit_preset_id", "none").strip() or "none"
    action_cfg = presets.get_action(action_id) if action_id != "none" else {}
    outfit_cfg = presets.get_outfit(outfit_id) if outfit_id != "none" else {}
    outfit_tags = list(outfit_cfg.get("scene_tags") or [])
    action_tags = list(action_cfg.get("scene_tags") or [])

    def _tag_score(hint_tags: list[str], weights: tuple[int, int], sc_tags: set[str]) -> int:
        return sum((weights[0] if i == 0 else weights[1]) for i, t in enumerate(hint_tags) if t in sc_tags)

    best_score = 0
    best: dict[str, Any] | None = None
    for sc in style_scenes:
        sc_tags = set(sc.get("tags") or [])
        score = _tag_score(outfit_tags, AUTO_SCENE_OUTFIT_WEIGHTS, sc_tags)
        score += _tag_score(action_tags, AUTO_SCENE_ACTION_WEIGHTS, sc_tags)
        if score > best_score or (score == best_score and score > 0 and sc["id"] == signature["id"]):
            best_score, best = score, sc

    if best is not None and best_score > 0:
        outfit_hit = any(t in set(best.get("tags") or []) for t in outfit_tags)
        if outfit_hit:
            reason = f"按道具「{outfit_cfg.get('label')}」挑选"
        else:
            reason = f"按动作「{action_cfg.get('label')}」挑选"
        picked = best
    else:
        reason = "风格招牌场景"
        picked = signature
    auto = {"id": str(picked["id"]), "label": str(picked.get("label") or ""), "reason": reason}
    return str(picked.get("text") or "").strip(), auto


def apply_auto_scene(req: CompileRequest, presets: PresetBundle) -> CompileRequest:
    scene_text, auto = resolve_auto_scene(req, presets)
    if scene_text == req.scene_text and auto is None:
        return req
    return replace(req, scene_text=scene_text, auto_scene=auto)


def _has_explicit_text_request(text: str) -> bool:
    if not text:
        return False
    low = text.lower()
    if any(kw in low for kw in EXPLICIT_TEXT_KEYWORDS):
        return True
    return EXPLICIT_QUOTED_TEXT_RE.search(text) is not None


def _strip_no_text_clause(texture: str, wants_text: bool) -> str:
    if not wants_text or not texture:
        return texture
    return STYLE_NO_TEXT_RE.sub("", texture).strip(" ，,；;")


def _text_tail_clause(wants_text: bool, strict_seal: bool = False, solid_white: bool = False) -> str:
    if wants_text:
        return "严格按用户要求清晰、笔画准确地呈现出画面中的指定文字内容，其余无关背景区域绝不出现多余乱码文字或水印"
    if strict_seal:
        return "画面干净完整，绝对无任何文字、字母、印章或水印"
    if solid_white:
        return "画面无任何文字或水印"
    return "画面无杂乱文字或水印"


def _has_active_clause_negation(text: str, match_start: int) -> bool:
    """Return True when an active negation cue in the same clause governs the matched hand-verb phrase."""
    if match_start <= 0 or not text:
        return False
    prefix = text[:match_start]
    clause_start = 0
    for br in _CLAUSE_BREAK_RE.finditer(prefix):
        clause_start = br.end()
    clause = prefix[clause_start:]
    if not clause:
        return False
    for m in _STRONG_CLAUSE_NEG_RE.finditer(clause):
        tail = clause[m.end():]
        if len(tail) > 16:
            continue
        if not tail or _NEG_TAIL_ACTION_LEAD_RE.match(tail):
            return True
        if m.group(0) in _PROHIBITION_NEG_WORDS and not _PROHIBITION_PREP_LEAD_RE.search(clause[:m.start()]):
            return True
        if not _NEG_TAIL_ATTRIBUTIVE_RE.match(tail):
            return True
    for m in _DIRECT_CLAUSE_NEG_RE.finditer(clause):
        tail = clause[m.end():]
        if len(tail) > 16:
            continue
        if not tail:
            return True
        if _NEG_TAIL_ACTION_LEAD_RE.match(tail):
            return True
    return False


def _adapt_scene_text_for_anatomy(
    scene_text: str,
    target_chars: list[dict[str, Any]],
) -> tuple[str, list[dict[str, str]]]:
    """Neutralize impossible positive hand verbs in free-text prompts for armless / quadruped / mixed-anatomy chars."""
    if not scene_text or not target_chars:
        return scene_text, []
    anatomies = {str(c.get("anatomy") or "biped") for c in target_chars}
    if len(anatomies) == 1:
        only = next(iter(anatomies))
        if only == "armless":
            rules = ARMLESS_HAND_VERB_RULES
            role_label = "无手"
        elif only == "quadruped":
            rules = QUADRUPED_HAND_VERB_RULES
            role_label = "四足"
        else:
            return scene_text, []
    elif "biped" not in anatomies:
        rules = NON_BIPED_MIXED_HAND_VERB_RULES
        role_label = "无手及四足"
    else:
        # Mixed biped + non-biped group: keep bipeds' hand action intact while grounding non-bipeds
        matched_phrases: list[str] = []
        for pattern, _ in (*ARMLESS_HAND_VERB_RULES, *QUADRUPED_HAND_VERB_RULES):
            for m in pattern.finditer(scene_text):
                if _has_active_clause_negation(scene_text, m.start()):
                    continue
                token = m.group(0)
                if token and token not in matched_phrases:
                    matched_phrases.append(token)
        if not matched_phrases:
            return scene_text, []
        bipeds = [_char_display_name(c) for c in target_chars if (c.get("anatomy") or "biped") == "biped"]
        non_bipeds = [c for c in target_chars if (c.get("anatomy") or "biped") != "biped"]
        non_biped_names = "、".join(_char_display_name(c) for c in non_bipeds)
        biped_names = "、".join(bipeds)
        shown = "、".join(matched_phrases[:2])
        non_biped_anatomies = {str(c.get("anatomy") or "biped") for c in non_bipeds}
        if non_biped_anatomies == {"armless"}:
            role_tag = "无手臂"
        elif non_biped_anatomies == {"quadruped"}:
            role_tag = "四足"
        else:
            role_tag = "无手臂/四足"
        scoped = (
            f"{scene_text}（其中{biped_names}可正常做出手部动作，但{non_biped_names}严格保持{role_tag}原貌、"
            f"绝不长出多余手臂或让道具悬空，相关道具稳稳摆放在{non_biped_names}身旁地面或桌面上）"
        )
        notice = {
            "type": "anatomy_action_adapted",
            "message": f"检测到混合体态同框中{role_tag}角色“{non_biped_names}”搭配手部动作“{shown}”，已补充局部落地约束以防长出多余手臂或道具悬空",
        }
        return scoped, [notice]

    adapted = scene_text
    check_view = scene_text
    matched_phrases = []
    for pattern, repl in rules:
        out_parts: list[str] = []
        view_parts: list[str] = []
        last_end = 0
        for m in pattern.finditer(adapted):
            st, ed = m.span()
            out_parts.append(adapted[last_end:st])
            view_parts.append(check_view[last_end:st])
            if _has_active_clause_negation(check_view, st):
                out_parts.append(m.group(0))
                view_parts.append(check_view[st:ed])
            else:
                token = m.group(0)
                if token and token not in matched_phrases:
                    matched_phrases.append(token)
                out_parts.append(repl)
                view_parts.append("，" * len(repl))
            last_end = ed
        if last_end:
            out_parts.append(adapted[last_end:])
            view_parts.append(check_view[last_end:])
            adapted = "".join(out_parts)
            check_view = "".join(view_parts)

    if not matched_phrases:
        return scene_text, []

    names = "、".join(_char_display_name(c) for c in target_chars)
    shown = "、".join(matched_phrases[:2])
    notice = {
        "type": "anatomy_action_adapted",
        "message": f"检测到{role_label}角色“{names}”搭配手部动作“{shown}”，已自动转为贴合体态的摆放方式以防长出多余手臂",
    }
    return adapted, [notice]


def _has_hand_prop_cue(text: str) -> bool:
    if not text:
        return False
    cleaned = _NON_PROP_POSE_RE.sub("", text)
    return (_first_match(cleaned, PROP_HAND_KEYWORDS) is not None) or (_HAND_PROP_EXTRA_RE.search(cleaned) is not None)


def _has_physical_prop_cue(text: str) -> bool:
    if not text:
        return False
    cleaned = _NON_PROP_POSE_RE.sub("", text)
    return (_first_match(cleaned, PHYSICAL_PROP_KEYWORDS) is not None) or (_HAND_PROP_EXTRA_RE.search(cleaned) is not None)


def _describe_style_ref_visual_cues(ref_path: Path) -> str:
    """Extract concise Chinese palette/medium anchor cues from an uploaded style reference image."""
    try:
        from PIL import Image

        with Image.open(ref_path) as im:
            ow, oh = im.size
            if ow <= 0 or oh <= 0 or ow > 10_000 or oh > 10_000 or (ow * oh) > 25_000_000:
                return ""
            if im.mode.startswith("I;16") or im.mode in ("I", "F"):
                from app.captioner import _convert_int_image_to_rgba

                rgb = _convert_int_image_to_rgba(im).convert("RGB")
            elif im.mode == "La":
                rgba = im.convert("LA").convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                bg.alpha_composite(rgba)
                rgb = bg.convert("RGB")
            elif im.mode in ("RGBA", "LA", "PA", "RGBa") or "transparency" in im.info:
                rgba = im.convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                bg.alpha_composite(rgba)
                rgb = bg.convert("RGB")
            else:
                rgb = im.convert("RGB")
            small = rgb.resize((96, 96), Image.Resampling.BILINEAR)
            pixels = list(small.get_flattened_data()) if hasattr(small, "get_flattened_data") else list(small.getdata())
        if not pixels:
            return ""
        n = len(pixels)
        r_mean = sum(p[0] for p in pixels) / n
        b_mean = sum(p[2] for p in pixels) / n
        lums = sorted(0.299 * r + 0.587 * g + 0.114 * b for r, g, b in pixels)
        mean_lum = sum(lums) / n
        lum_span = lums[int(n * 0.9)] - lums[int(n * 0.1)]

        sat_sum = 0.0
        neutral_cnt = 0
        high_sat_cnt = 0
        blue_cyan_cnt = 0
        dark_cnt = 0
        bright_cnt = 0
        light_cool_ivory_cnt = 0
        warm_brown_cnt = 0
        cos_sum = 0.0
        sin_sum = 0.0
        hue_cnt = 0

        for r, g, b in pixels:
            h, s, _ = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            sat_sum += s
            if s < 0.20:
                neutral_cnt += 1
            if s > 0.50:
                high_sat_cnt += 1
            if lum < 85:
                dark_cnt += 1
            if lum > 180:
                bright_cnt += 1
            if 0.50 <= h <= 0.72 and s >= 0.20 and b > r + 15:
                blue_cyan_cnt += 1
            if lum > 140 and s < 0.35 and b >= r - 5:
                light_cool_ivory_cnt += 1
            if 0.03 <= h <= 0.14 and 0.20 <= s <= 0.78 and 35 <= lum <= 190:
                warm_brown_cnt += 1
            if s >= 0.22:
                angle = h * 2.0 * math.pi
                cos_sum += math.cos(angle)
                sin_sum += math.sin(angle)
                hue_cnt += 1

        mean_sat = sat_sum / n
        neutral_ratio = neutral_cnt / n
        high_sat_ratio = high_sat_cnt / n
        blue_cyan_ratio = blue_cyan_cnt / n
        dark_ratio = dark_cnt / n
        bright_ratio = bright_cnt / n
        light_cool_ivory_ratio = light_cool_ivory_cnt / n
        warm_brown_ratio = warm_brown_cnt / n
        hue_r = math.hypot(cos_sum, sin_sum) / hue_cnt if hue_cnt else 0.0

        # 1. Prussian blue / cyanotype monochrome print (high-contrast blue + ivory paper)
        if blue_cyan_ratio >= 0.65 and hue_r >= 0.85:
            if bright_ratio >= 0.25 and mean_lum >= 145:
                return "整幅新场景（包括建筑/环境/道具/角色）统一采用通透浅天蓝与洁白高调亮色系表现，构图严格服从新场景描述"
            if lum_span >= 80 or (light_cool_ivory_ratio >= 0.08 and dark_ratio >= 0.30):
                return "整幅新场景（包括建筑/环境/道具/角色）统一用普鲁士深蓝与象牙白双色蓝晒套印及粗纹棉纸肌理表现，构图严格服从新场景描述"
            return "整幅新场景（包括建筑/环境/道具/角色）统一采用浓郁深钴蓝单色冷调体系与平面肌理表现，构图严格服从新场景描述"

        # 2. Monochrome ink / charcoal / sketch
        if neutral_ratio >= 0.72 and mean_sat < 0.20:
            if mean_lum >= 155:
                return (
                    "整体严格采用低饱和黑白水墨或素描纸感单色体系（以留白浅底与浓淡灰黑层次为主），"
                    "角色本体与全部场景背景必须彻底融入该平面墨色/线条肌理，绝不退回全彩写实照片"
                )
            return "整体严格采用黑白灰单色明暗体系，角色本体与全部场景背景必须彻底融入该单色影调与肌理，绝不退回全彩写实照片"

        # 3. Dark warm sepia / chiaroscuro
        if (dark_ratio >= 0.65 and mean_lum < 75 and warm_brown_ratio >= 0.15) or (mean_lum < 55 and r_mean > b_mean + 20):
            return "整体采用深沉暗调暖棕褐复古影调与高反差明暗对比，角色本体与全部场景背景必须统一融入该暗调色系与媒介质感"

        # 4. Cool blue/cyan night tone
        if dark_ratio >= 0.55 and b_mean > r_mean + 10:
            return "整体采用冷青蓝暗夜低亮度色调与冷暖对比光感，角色本体与全部场景背景必须彻底融入该冷调夜色体系"

        # 5. Vintage warm brown / ochre / sepia
        if warm_brown_ratio >= 0.45 and mean_sat >= 0.20:
            return "整体采用复古暖棕褐与赭石暖调色系，角色本体与全部场景背景必须彻底融入该暖复古配色与纸面/油墨肌理"

        # 6. High-saturation contrasting illustration
        if high_sat_ratio >= 0.35 and hue_r < 0.75:
            return (
                "整体采用高饱和撞色平面插画配色体系与鲜明对比质感，"
                "角色本体与全部场景背景必须彻底融入该明快撞色与媒介质感，绝不退回普通全彩写实照片"
            )

        # 7. Low-saturation pastel / soft bright palette
        if mean_sat < 0.36 and mean_lum >= 145:
            return "整体采用低饱和柔和粉彩与清透浅亮色调，角色本体与全部场景背景必须彻底融入该轻柔配色与手绘/胶片肌理"

        # 8. Balanced tone fallback
        temp = "偏暖" if r_mean > b_mean + 12 else ("偏冷" if b_mean > r_mean + 12 else "中性")
        contrast = "高对比" if lum_span >= 110 else "柔和对比"
        return f"整体保持参考图{temp}色调与{contrast}光影层次，角色本体与全部场景背景必须彻底融入该配色与媒介质感"
    except Exception as exc:
        _log.debug("Failed to extract visual cues from style ref %s: %s", ref_path, exc)
        return ""


def _adapt_slot_lighting(lighting: str, raw_scene_text: str) -> str:
    if (
        _first_match(raw_scene_text, INDOOR_SCENE_KEYWORDS) is not None
        and "户外" in lighting
        and "室内" not in lighting
    ):
        return lighting.replace("户外", "室内窗边")
    return lighting


def _compact_group_anchor(ch: dict[str, Any]) -> str:
    cleaned = _sanitize_prompt_text(str(ch.get("identity_anchor") or "")).replace("严格忠实参考图", "").strip("，、 ")
    name = _char_display_name(ch)
    if name and cleaned.startswith(f"{name}，"):
        cleaned = cleaned[len(name) + 1 :].strip("，、 ")
    cleaned = re.sub(r"(?:[，,、]\s*体型|[与、]?五官位置)+$", "", cleaned).strip("，、 ")
    return cleaned


def _is_monochrome_style_cue(visual_cues: str) -> bool:
    if not visual_cues:
        return False
    return any(kw in visual_cues for kw in ("蓝晒", "单色", "黑白", "素描", "普鲁士深蓝与象牙白"))


def _anatomy_guardrail(chars: list[dict[str, Any]], scene_text: str, monochrome_mode: bool = False) -> str:
    hints: list[str] = []
    has_hand_prop = _has_hand_prop_cue(scene_text)
    has_armless_prop = _has_physical_prop_cue(scene_text)
    mentions_umbrella = "伞" in scene_text
    has_rain_hat_only = (
        "透明小雨帽" in scene_text
        and not any(kw in scene_text for kw in ("撑伞", "撑着", "打伞", "雨伞", "折伞", "长柄伞", "斜靠"))
    )
    has_headwear = _first_match(scene_text, HEAD_WEAR_KEYWORDS) is not None
    has_eye_occlusion = _first_match(scene_text, EYE_OCCLUSION_KEYWORDS) is not None
    has_eye_change = has_eye_occlusion or (_first_match(scene_text, EYE_EXPRESSION_KEYWORDS) is not None)
    has_mouth_expr = _first_match(scene_text, MOUTH_EXPRESSION_KEYWORDS) is not None
    has_hair = _first_match(scene_text, HUMAN_HAIR_KEYWORDS) is not None
    has_clothing = _first_match(scene_text, CLOTHING_KEYWORDS) is not None
    is_single = len(chars) == 1
    has_eared_in_group = len(chars) >= 2 and any(c.get("id") in EARED_CHAR_IDS for c in chars)

    for ch in chars:
        anatomy = ch.get("anatomy", "biped")
        name = _char_display_name(ch)
        is_custom = bool(ch.get("is_custom"))
        extra = _sanitize_prompt_text(str(ch.get("anatomy_hint") or ""))
        earless_lock = "，圆顶无动物耳" if (has_eared_in_group and ch.get("id") in EARLESS_CHAR_IDS) else ""
        bald_lock = "，光头圆顶无发" if (is_single and ch.get("id") in EARLESS_CHAR_IDS and not has_hair) else ""

        if anatomy == "armless":
            wear_part = "，头饰、头盔或眼镜自然佩戴在头部" if has_headwear else ""
            if has_armless_prop:
                hints.append(
                    f"{name}保持无手臂光滑圆润体态{earless_lock}{bald_lock}，绝对严禁长出任何手臂或短爪{wear_part}；"
                    f"物品自然平放在身前地面或桌面上，角色身上不添多余手持或穿戴配件"
                )
            else:
                hints.append(
                    f"{name}保持无手臂光滑圆润体态{earless_lock}{bald_lock}，绝对严禁长出任何手臂或短爪{wear_part}，角色身上不添多余手持或穿戴配件"
                )
        elif anatomy == "quadruped":
            if ch["id"] == "naimao":
                if not has_eye_change:
                    mouth_lock = "贴合当前情绪的清晰可爱微笑小嘴" if has_mouth_expr else "安静闭嘴一字微笑不露舌"
                    if monochrome_mode:
                        eye_lock = f"，保留宽眼距圆眼、哑光圆圈眼配纯黑瞳孔（无写实高光）、{mouth_lock}、无三角形猫鼻头、无猫胡须，绝对不要画成闭眼普通卡通猫"
                    else:
                        eye_lock = f"，保留宽眼距绿色圆眼、哑光浅绿圆圈眼配纯黑瞳孔（无写实高光）、{mouth_lock}、无三角形猫鼻头、无猫胡须，绝对不要画成闭眼普通卡通猫"
                else:
                    eye_lock = "，保持简单微笑嘴型、无三角形猫鼻头、无猫胡须"
                base_tail = f"保持四足奶猫体态与弯翘猫尾，四条短腿绝不长人类手臂或第五肢{eye_lock}"
            elif ch["id"] == "naigou":
                negative_emotion = any(
                    kw in scene_text for kw in ("委屈", "流泪", "哭", "叹气", "生气", "难过", "疲惫")
                )
                naigou_base = (
                    "严格保持参考图无黑色狗鼻子、棕褐色垂耳、棕褐色爪尖、浅米白胸肚与上翘暖黄尾巴的独特奶狗脸型与四足圆润体态，"
                    "四肢总数严格保持四条短腿、绝不长出人类手臂、手指或第五条肢体，"
                    "绝对严禁画出黑色或棕色狗鼻头或画成普通写实小狗、柴犬"
                )
                if negative_emotion:
                    base_tail = (
                        f"{naigou_base}；即使表达委屈、流泪等情绪也必须保留光滑无黑鼻的呆萌奶狗面部特征，"
                        "头部清晰朝前或微侧 3/4 绝不转成遮挡五官的纯侧面"
                    )
                elif has_eye_change:
                    base_tail = (
                        f"{naigou_base}；顺应当前描述的眼部遮挡、闭眼或眨眼状态并保持光滑无黑鼻的呆萌奶狗面部特征，"
                        "头部清晰朝前或微侧 3/4 绝不转成遮挡五官的纯侧面"
                    )
                else:
                    base_tail = (
                        f"{naigou_base}，"
                        "面部保持弯月眯眼与清晰可见的开心张嘴笑嘴型（深黑口腔内上下两排简洁白牙带配小舌头，绝不画成密集网格状牙齿），"
                        "头部清晰朝前或微侧 3/4 绝不转成遮挡嘴部的纯侧面"
                    )
            else:
                base_tail = "严格保持四足圆润体态与清晰自然的上翘尾巴，四肢总数严格保持四条腿、绝不长出人类手臂或手指"
            prop_rules: list[str] = []
            if mentions_umbrella and not has_rain_hat_only:
                prop_rules.append("雨伞可改为自然戴在头顶的雨帽或稳稳立在身旁地面，绝对不要悬空漂浮")
            if has_armless_prop:
                has_hot_vessel = any(kw in scene_text for kw in ("碗", "锅", "火锅", "汤"))
                ground_rule = "物品稳放地面不悬空" if has_hot_vessel else "物品稳放地面或用嘴自然轻衔不悬空"
                if ch["id"] == "naimao":
                    prop_rules.append(f"四条短腿稳稳着地绝不抬爪抱物，{ground_rule}")
                else:
                    prop_rules.append(ground_rule)
            if not mentions_umbrella and not has_headwear and has_armless_prop:
                prop_rules.append("不添未提及帽子或雨伞")
            if prop_rules:
                hints.append(f"{name}{base_tail}，{'；'.join(prop_rules)}")
            else:
                hints.append(f"{name}{base_tail if ch['id'] in ('naimao', 'naigou') else (extra or base_tail)}")
        else:
            single_face_lock = ""
            if is_single:
                bald_part = "光头圆顶无发" if (ch.get("id") in EARLESS_CHAR_IDS and not has_hair) else ""
                cloth_part = "无服饰" if not has_clothing else ""
                head_cloth_suffix = f"，{bald_part}{cloth_part}" if (bald_part or cloth_part) else ""
                if monochrome_mode:
                    eye_phrase = "宽眼距圆圈眼"
                elif has_mouth_expr:
                    eye_phrase = "宽眼距哑光浅绿实心圆眼（纯黑圆瞳孔外围整片眼底均匀铺满哑光浅草绿色）"
                else:
                    eye_phrase = "宽眼距浅绿圆圈眼"
                if has_eye_change:
                    single_face_lock = f"，保留清晰可见的可爱小嘴表情、光滑无鼻卡通脸{head_cloth_suffix}"
                elif ch.get("id") == "naishu":
                    single_face_lock = f"，保持参考图标志性{eye_phrase}与圆润光滑卡通面部{head_cloth_suffix}"
                elif has_mouth_expr:
                    single_face_lock = f"，保持参考图标志性{eye_phrase}、自然微弯的简洁平面小嘴与圆润光滑卡通面部{head_cloth_suffix}"
                else:
                    single_face_lock = f"，保持参考图标志性{eye_phrase}、简洁平面一字小嘴与圆润光滑卡通面部{head_cloth_suffix}"
            if scene_text:
                action_phrase = (
                    "双臂自然持物动作且严格双臂无多余手掌，轮廓完整绝不把头顶变成挂环吊饰"
                    if has_hand_prop
                    else "自然做出描述中的姿态表情，轮廓完整不与背景粘连"
                )
                if is_custom:
                    hints.append(f"{name}{action_phrase}{earless_lock}{single_face_lock}，严格忠实参考图中的自创外形特征")
                elif ch["id"] == "xiaonaiwa":
                    hints.append(f"{name}{action_phrase}，保持纯暖黄娇小圆胖比例且无多余尾巴{earless_lock}{single_face_lock}")
                elif ch["id"] == "naishu":
                    hints.append(f"{name}{action_phrase}，保持大圆鼠耳、门牙笑与自然上翘的暖黄细尾巴，不要画成带长胡须的普通写实老鼠{single_face_lock}")
                elif ch["id"] == "naifen":
                    naifen_doll_face = (
                        "，面部如洁净哑光粉彩盲盒小玩偶般平滑柔和，两只小巧哑光浅绿圆圈眼（眼内带有清晰圆润的纯黑瞳孔）贴近头部两侧宽眼距平贴排列、清晰可见的小巧嘴型、纯真平软萌系绘本神态"
                        if (not has_eye_change and not monochrome_mode)
                        else ""
                    )
                    hints.append(f"{name}{action_phrase}，严格保持柔粉色皮肤与深灰色手脚不串色{naifen_doll_face}{earless_lock}{single_face_lock}")
                else:
                    hints.append(f"{name}{action_phrase}{earless_lock}{single_face_lock}")
            elif extra:
                hints.append(f"{name}{extra}{earless_lock}{single_face_lock}")
            elif single_face_lock:
                hints.append(f"{name}{single_face_lock.lstrip('，')}")

    if has_eye_occlusion:
        hints.append(
            "墨镜或眼部护具必须端正、完整地遮盖在参考图原本的双眼位置上（镜片完全遮住眼睛，顺应原本宽眼距与嘴部相对位置），"
            "绝对严禁在镜框上方额外画出一双露出的眼睛或错位五官"
        )
    has_closed_eyes = (
        not has_eye_occlusion
        and _first_match(scene_text, CLOSED_EYE_KEYWORDS) is not None
        and not any(kw in scene_text for kw in ("眨眼", "wink", "单眼"))
    )
    if has_closed_eyes:
        if any(ch.get("id") != "naigou" for ch in chars) and not monochrome_mode:
            hints.append(
                "左右双眼必须同时完全闭合为两条对称简洁的深色下弯弧线（顺应参考图原本宽眼距位置，与面部皮肤平滑一体），"
                "绝对严禁睁一只眼闭一只眼、半睁露黑瞳或残留绿圈眼珠与凸起绿色眼皮，且嘴部轮廓清晰可见绝不漏画嘴巴"
            )
        else:
            hints.append(
                "左右双眼必须同时完全闭合为两条对称简洁的深色下弯弧线（顺应参考图原本宽眼距位置，与面部平滑一体），"
                "绝对严禁睁一只眼闭一只眼、半睁露黑瞳或残留凸起眼珠，且嘴部轮廓清晰可见绝不漏画嘴巴"
            )
    return "；".join(hints)


def enhance_scene_prompt(
    scene_text: str,
    style: dict[str, Any] | None = None,
    chars: list[dict[str, Any]] | None = None,
) -> str:
    """Expand sparse user prompts into vivid, concrete plain-Chinese scene descriptions (strictly idempotent).

    Deliberately keeps light/atmosphere phrasing neutral rather than injecting a specific
    style's daytime/nighttime keywords into the user's text box, so switching styles later
    never triggers false lighting conflicts.
    """
    raw = _sanitize_prompt_text(_opt_str(scene_text, "scene_text"))
    if not raw:
        return "温暖柔光下坐在窗边木桌前发呆，桌上放着一杯冒着热气的饮品，自然空气氛围与柔和景深构图"

    # Already rich long descriptions stay untouched
    if len(raw) >= 120:
        return raw

    short_templates = {
        "吃火锅": "坐在热气腾腾的川味火锅店木桌前开心吃红油火锅，桌上摆着肥牛、毛肚、青菜和蘸料小碗，温暖喧闹的餐馆灯光与真实生活氛围，主体突出且构图自然融合",
        "加班": "深夜独自坐在空荡荡的办公室工位电脑前加班，眼下略带疲惫，桌上放着咖啡杯和一摞文件，落地窗外是模糊的城市夜色灯光，主体突出且构图自然融合",
        "摸鱼": "下午阳光斜照的办公室工位上偷偷靠在椅背上喝奶茶发呆摸鱼，电脑屏幕微亮，桌面摆着小绿植和便签纸，主体突出且构图自然融合",
        "喝奶茶": "惬意地坐在街角奶茶店窗边高脚凳上喝一杯珍珠奶茶，窗外是温暖街景与柔和自然光，主体突出且构图自然融合",
        "露营": "傍晚在开阔草地露营帐篷旁围着温暖橘色篝火烤棉花糖，头顶是深蓝暮色微风与点点星光，主体突出且构图自然融合",
        "滑雪": "戴着毛线护耳帽和护目镜在洁白雪道上开心滑雪，身后扬起细碎雪雾，远处是开阔雪山，清透雪地自然光感，主体突出且构图自然融合",
        "看海": "站在微风轻拂的海岸木栈道上安静眺望波光粼粼的蔚蓝大海，头顶飘着蓬松白云，清透自然光感，主体突出且构图自然融合",
        "睡觉": "窝在柔软蓬松的米白色大被窝里盖着小被子香甜打瞌睡，床头台灯洒下柔和暖光，治愈松弛氛围，主体突出且构图自然融合",
    }
    for key, expanded in short_templates.items():
        if raw == key:
            return expanded

    # Detect English-dominant prompt so we don't awkwardly append Chinese after English punctuation
    ascii_letters = sum(1 for c in raw if c.isascii() and c.isalpha())
    cjk_chars = sum(1 for c in raw if "\u4e00" <= c <= "\u9fff")
    if ascii_letters > cjk_chars * 2 and cjk_chars == 0:
        low = raw.lower()
        en_adds: list[str] = []
        if not any(w in low for w in ("light", "lighting", "sunset", "night", "neon", "sun", "glow", "mood")):
            en_adds.append("natural atmospheric lighting")
        if not any(w in low for w in ("composition", "depth of field", "bokeh", "framing", "cinematic")):
            en_adds.append("balanced composition with natural depth of field")
        if not en_adds:
            return raw
        cleaned_en = raw.rstrip(".,!?; ")
        return f"{cleaned_en}, {', '.join(en_adds)}."

    additions: list[str] = []
    if len(raw) <= 10:
        additions.append("前景与环境细节清晰完整")
    has_light = any(
        w in raw
        for w in ("光", "影", "氛围", "日落", "夕阳", "傍晚", "黄昏", "深夜", "夜晚", "晚上", "午夜", "凌晨", "清晨", "阳光", "霓虹", "星空")
    )
    if not has_light:
        additions.append("柔和自然的环境光影与细腻空气氛围")
    if not any(w in raw for w in ("景深", "构图", "镜头", "留白", "质感", "自然融合")):
        additions.append("主体突出且与环境构图自然融合")

    if not additions:
        return raw
    base = raw.rstrip(".,!?;，。！？；、 ")
    if not base:
        return "温暖柔光下坐在窗边木桌前发呆，桌上放着一杯冒着热气的饮品，自然空气氛围与柔和景深构图"
    return f"{base}，{'，'.join(additions)}"


def _resolve_action_text_for_chars(action_cfg: dict[str, Any], target_chars: list[dict[str, Any]]) -> str:
    """Pick anatomy-safe action phrasing so armless/quadruped chars NEVER receive positive hand-holding verbs."""
    if not action_cfg or action_cfg.get("id") == "none":
        return ""
    base = str(action_cfg.get("text") or "").strip()
    if not base:
        return ""

    anatomies = {str(c.get("anatomy") or "biped") for c in target_chars}
    if len(anatomies) == 1:
        only = next(iter(anatomies))
        if only == "armless" and action_cfg.get("armless_text"):
            return str(action_cfg["armless_text"]).strip()
        if only == "quadruped" and action_cfg.get("quadruped_text"):
            return str(action_cfg["quadruped_text"]).strip()
        return base

    # Mixed-anatomy group: give each anatomy subgroup its own non-contradictory phrasing!
    parts: list[str] = []
    bipeds = [_char_display_name(c) for c in target_chars if (c.get("anatomy") or "biped") == "biped"]
    armless = [_char_display_name(c) for c in target_chars if c.get("anatomy") == "armless"]
    quads = [_char_display_name(c) for c in target_chars if c.get("anatomy") == "quadruped"]
    if bipeds:
        parts.append(f"{'、'.join(bipeds)}{base}")
    if armless:
        a_txt = str(action_cfg.get("armless_text") or base).strip()
        parts.append(f"{'、'.join(armless)}{a_txt}")
    if quads:
        q_txt = str(action_cfg.get("quadruped_text") or base).strip()
        parts.append(f"{'、'.join(quads)}{q_txt}")
    return "；".join(parts)


def _adapt_outfit_text_for_scene(outfit_id: str, text: str, raw_scene_text: str) -> str:
    if outfit_id == "ramen_bowl" and "火锅" in raw_scene_text and text:
        adapted = re.sub(r"(?:热气腾腾的|热腾腾的)?拉面", "热腾腾的火锅与面条", text)
        return adapted.replace("一大碗热腾腾的火锅与面条", "一锅热腾腾的火锅与面条")
    return text


def _resolve_behavior_for_chars(
    action_cfg: dict[str, Any],
    outfit_cfg: dict[str, Any],
    target_chars: list[dict[str, Any]],
    raw_scene_text: str,
) -> tuple[str, str, str]:
    """Return `(action_text, outfit_text, combined_behavior_text)` resolving anatomy & hand conflicts."""
    action_text = _resolve_action_text_for_chars(action_cfg, target_chars)
    outfit_id = str(outfit_cfg.get("id") or "none")
    if outfit_id == "none" or not str(outfit_cfg.get("text") or "").strip():
        return action_text, "", action_text

    hand_use = str(action_cfg.get("hand_use") or "none") if action_text else "none"
    needs_hands = str(outfit_cfg.get("needs_hands") or "none")
    use_placed_for_biped = (
        hand_use == "two" and needs_hands in ("one", "two")
    ) or (
        hand_use == "one" and needs_hands == "two"
    )
    one_hand_each = hand_use == "one" and needs_hands == "one"

    biped_raw = (
        str(outfit_cfg.get("placed_text") or outfit_cfg.get("text") or "").strip()
        if use_placed_for_biped
        else str(outfit_cfg.get("text") or "").strip()
    )
    if one_hand_each and biped_raw:
        biped_raw = f"另一只手{biped_raw.removeprefix('手里').removeprefix('手')}（严格保持只有双臂绝不长出多余手臂）"
    biped_raw = _adapt_outfit_text_for_scene(outfit_id, biped_raw, raw_scene_text)

    armless_raw = _adapt_outfit_text_for_scene(
        outfit_id,
        str(outfit_cfg.get("armless_text") or outfit_cfg.get("placed_text") or outfit_cfg.get("text") or "").strip(),
        raw_scene_text,
    )
    quad_raw = _adapt_outfit_text_for_scene(
        outfit_id,
        str(outfit_cfg.get("quadruped_text") or outfit_cfg.get("placed_text") or outfit_cfg.get("text") or "").strip(),
        raw_scene_text,
    )

    anatomies = {str(c.get("anatomy") or "biped") for c in target_chars}
    if len(anatomies) == 1:
        only = next(iter(anatomies))
        if only == "armless":
            outfit_text = armless_raw
        elif only == "quadruped":
            outfit_text = quad_raw
        else:
            outfit_text = biped_raw
    else:
        parts: list[str] = []
        bipeds = [_char_display_name(c) for c in target_chars if (c.get("anatomy") or "biped") == "biped"]
        armless = [_char_display_name(c) for c in target_chars if c.get("anatomy") == "armless"]
        quads = [_char_display_name(c) for c in target_chars if c.get("anatomy") == "quadruped"]
        if bipeds:
            parts.append(f"{'、'.join(bipeds)}{biped_raw}")
        if armless:
            parts.append(f"{'、'.join(armless)}{armless_raw}")
        if quads:
            parts.append(f"{'、'.join(quads)}{quad_raw}")
        outfit_text = "；".join(parts)

    if action_text and outfit_text:
        combined = f"{outfit_text}，同时{action_text}" if (needs_hands == "none") else f"{action_text}，{outfit_text}"
    else:
        combined = action_text or outfit_text
    return action_text, outfit_text, combined


@dataclass
class _SliceContext:
    req: CompileRequest
    target_chars: list[dict[str, Any]]
    presets: PresetBundle
    label: str
    canvas_size: tuple[int, int]
    creation_type: str
    norm_style_id: str
    raw_scene_text: str
    scene_text: str
    action_text: str
    action_label: str
    outfit_text: str
    outfit_label: str
    behavior_text: str
    action_clause: str
    wants_explicit_text: bool
    matched_loc: str | None
    char_paths: list[Path]
    combined_behavior: str
    anatomy_clause: str
    anatomy_part: str
    is_group: bool
    conflicts: list[dict[str, str]]
    slots_used: dict[str, str]


def _resolve_char_sheet_path(ch: dict[str, Any], presets: PresetBundle, media_resolver: Any | None) -> Path:
    name = str(ch.get("name") or ch.get("id") or "未知")
    raw_p = str(ch.get("sheet_path") or "").strip()
    if not raw_p:
        raise ValueError(f"角色“{name}”的三视图文件缺失，请重新创建或切换角色。")
    if media_resolver is not None:
        resolved = media_resolver(raw_p)
        if resolved is not None:
            return resolved
    p = presets.resolve_path(raw_p)
    if not p.is_file():
        raise ValueError(f"角色“{name}”的三视图文件缺失，请重新创建或切换角色。")
    return p


def _describe_char_refs(target_chars: list[dict[str, Any]], start_idx: int) -> str:
    if len(target_chars) < 2:
        ch = target_chars[0]
        name = _char_display_name(ch)
        anchor = _sanitize_prompt_text(str(ch.get("identity_anchor") or "")) or name
        return (
            f"画面中严格只出现唯一一只主角——采用 <image{start_idx}> 中的{name}（{anchor}），"
            f"自然融入场景，绝对严禁复制出多只角色或保留白底三视图"
        )
    slot_layouts = {
        2: ("左侧", "右侧"),
        3: ("左侧", "中间", "右侧"),
        4: ("最左侧", "中左侧", "中右侧", "最右侧"),
    }
    positions = slot_layouts.get(len(target_chars), tuple(f"第{i + 1}位" for i in range(len(target_chars))))
    parts: list[str] = []
    for i, ch in enumerate(target_chars):
        anc = _compact_group_anchor(ch)
        desc = f"（{anc}）" if anc else ""
        parts.append(f"{positions[i]}唯一一只 <image{start_idx + i}> 的{_char_display_name(ch)}{desc}")
    n_total = len(target_chars)
    return (
        f"从左到右总共恰好只有 {n_total} 只角色同框（严禁多出第 {n_total + 1} 只或重复）："
        f"{'、'.join(parts)}；保持各自肤色特征不串色，不要白底三视图"
    )


def _build_slice_context(
    req: CompileRequest,
    target_chars: list[dict[str, Any]],
    presets: PresetBundle,
    label: str,
    media_resolver: Any | None,
) -> _SliceContext:
    creation_type = _opt_str(req.creation_type, "creation_type", "scene").strip() or "scene"
    if creation_type not in _VALID_CREATION_TYPES:
        raise ValueError(f"不支持的创作类型：{creation_type}")
    style_mode = _opt_str(req.style_mode, "style_mode", "world").strip() or "world"
    if creation_type == "scene" and style_mode not in _VALID_STYLE_MODES:
        raise ValueError(f"不支持的风格模式：{style_mode}")

    ratio_val = _opt_str(req.ratio, "ratio")
    ratio_cfg = presets.get_ratio(ratio_val, strict=True)
    canvas_size = (int(ratio_cfg["width"]), int(ratio_cfg["height"]))
    norm_style_id = _opt_str(req.style_id, "style_id").strip() or presets.defaults["style_id"]
    raw_scene_text = _sanitize_prompt_text(_opt_str(req.scene_text, "scene_text"))
    action_id = _opt_str(req.action_preset_id, "action_preset_id", "none").strip() or "none"
    outfit_id = _opt_str(req.outfit_preset_id, "outfit_preset_id", "none").strip() or "none"
    quality_val = _opt_str(req.quality, "quality", "turbo").strip() or "turbo"
    action_cfg = presets.get_action(action_id, strict=(action_id != "none"))
    outfit_cfg = presets.get_outfit(outfit_id, strict=(outfit_id != "none"))

    action_text, outfit_text, behavior_text = _resolve_behavior_for_chars(
        action_cfg, outfit_cfg, target_chars, raw_scene_text
    )
    action_label = str(action_cfg.get("label") or "") if action_text else ""
    outfit_label = str(outfit_cfg.get("label") or "") if outfit_text else ""
    action_clause = f"角色动作与随身装扮：{behavior_text}；" if behavior_text else ""
    conflicts: list[dict[str, str]] = []
    slots_used: dict[str, str] = {}
    if action_label:
        slots_used["action"] = action_label
    if outfit_label:
        slots_used["outfit"] = outfit_label

    scene_text, anatomy_notices = _adapt_scene_text_for_anatomy(raw_scene_text, target_chars)
    conflicts.extend(anatomy_notices)
    if quality_val == "turbo" and (
        action_id in STRONG_EMOTION_ACTION_IDS
        or _first_match(f"{raw_scene_text} {behavior_text}", STRONG_EMOTION_KEYWORDS) is not None
    ):
        conflicts.append(
            {
                "type": "quality_advisory",
                "message": "检测到强情绪表情动作，低配快速模式（8步）易出现面部五官漂移，建议改用「标准精绘」",
                "override_key": "use_base_quality",
                "override_label": "改用标准精绘",
            }
        )
    wants_explicit_text = _has_explicit_text_request(f"{raw_scene_text} {behavior_text}")

    # Only scene mode checks style_mode == "ref"; sticker mode ignores all style/scene inputs completely
    if creation_type == "scene" and style_mode == "ref":
        if (
            not isinstance(req.style_ref_path, (str, Path))
            or not str(req.style_ref_path).strip()
            or not Path(req.style_ref_path).is_file()
        ):
            raise ValueError("请先上传一张风格参考图，或切换到「风格库 / 自定义画风」后再生成。")

    matched_loc = _first_match(scene_text, SCENE_LOCATION_KEYWORDS)
    char_paths = [_resolve_char_sheet_path(ch, presets, media_resolver) for ch in target_chars]
    combined_behavior = f"{raw_scene_text} {action_text} {outfit_text}".strip()
    anatomy_clause = _anatomy_guardrail(target_chars, combined_behavior)
    anatomy_part = f"{anatomy_clause}；" if anatomy_clause else ""
    return _SliceContext(
        req=req,
        target_chars=target_chars,
        presets=presets,
        label=label,
        canvas_size=canvas_size,
        creation_type=creation_type,
        norm_style_id=norm_style_id,
        raw_scene_text=raw_scene_text,
        scene_text=scene_text,
        action_text=action_text,
        action_label=action_label,
        outfit_text=outfit_text,
        outfit_label=outfit_label,
        behavior_text=behavior_text,
        action_clause=action_clause,
        wants_explicit_text=wants_explicit_text,
        matched_loc=matched_loc,
        char_paths=char_paths,
        combined_behavior=combined_behavior,
        anatomy_clause=anatomy_clause,
        anatomy_part=anatomy_part,
        is_group=len(target_chars) >= 2,
        conflicts=conflicts,
        slots_used=slots_used,
    )


def _compile_sticker_task(ctx: _SliceContext) -> CompiledTask:
    ref_imgs = list(ctx.char_paths)
    if ctx.behavior_text and ctx.scene_text:
        detail_clause = f"动作、装扮与神态：{ctx.behavior_text}；补充细节：{ctx.scene_text}"
    elif ctx.behavior_text:
        detail_clause = f"动作、装扮与神态：{ctx.behavior_text}"
    elif ctx.scene_text:
        detail_clause = f"动作、装扮与表情：{ctx.scene_text}"
    else:
        detail_clause = "正面可爱生动表情全身居中特写"
    if ctx.matched_loc:
        detail_clause += (
            "（严格忽略上述文字中的地点、建筑或环境背景，只提取角色的表情、动作、装扮与随身道具，"
            "绝不绘制门窗、店铺、街道、墙面或任何室内外环境背景）"
        )
    instruction = (
        f"在 <image1> 的纯净纯白色画布上居中绘制单幅高清表情包立绘："
        f"{_describe_char_refs(ctx.target_chars, 2)}；{detail_clause}；"
        f"角色保持参考图原本的哑光软胶立体玩偶质感与配色（绝不套用其他画风滤镜）；"
        f"{ctx.anatomy_part}"
        f"背景必须保持绝对纯净无杂物的纯白色（#FFFFFF），柔和立体影棚光影，"
        f"{_text_tail_clause(ctx.wants_explicit_text, solid_white=True)}。"
    )
    white_slots = {"background": "纯净纯白底 (#FFFFFF)"}
    if ctx.action_label:
        white_slots["action"] = ctx.action_label
    if ctx.outfit_label:
        white_slots["outfit"] = ctx.outfit_label
    return CompiledTask(
        target_char_ids=[c["id"] for c in ctx.target_chars],
        label=ctx.label,
        reference_strategy="solid_white_canvas",
        canvas_size=ctx.canvas_size,
        canvas_color=(255, 255, 255),
        reference_images=ref_imgs,
        instruction=instruction,
        conflicts_resolved=ctx.conflicts,
        slots_used=white_slots,
        style_name="纯白表情包",
    )


def _compile_custom_style_task(ctx: _SliceContext) -> CompiledTask:
    custom_style = _sanitize_prompt_text(_opt_str(ctx.req.custom_style_text, "custom_style_text")) or "自然高清摄影质感，细腻真实光影"
    scene_clause = ctx.scene_text or CUSTOM_MINIMAL_BACKDROP
    props_clause = "场景环境与配套生活道具（紧扣上述场景主题）自然丰富完整；" if ctx.scene_text else ""
    finish_clause = "构图饱满协调" if ctx.scene_text else "构图简洁突出角色"
    bucket, _, _ = _classify_scene_lighting(ctx.scene_text)
    instruction = (
        f"在 <image1> 的画布上全新创作一幅完整画面："
        f"{_describe_char_refs(ctx.target_chars, 2)}；"
        f"画面环境与场景：{scene_clause}；"
        f"{props_clause}"
        f"{ctx.action_clause}"
        f"画面风格与材质完全按用户要求表现：{custom_style}；"
        f"{ctx.anatomy_part}"
        f"主体与场景光影真实融合，{finish_clause}，{_text_tail_clause(ctx.wants_explicit_text)}。"
    )
    custom_slots = {"custom_style": custom_style}
    if ctx.action_label:
        custom_slots["action"] = ctx.action_label
    if ctx.outfit_label:
        custom_slots["outfit"] = ctx.outfit_label
    return CompiledTask(
        target_char_ids=[c["id"] for c in ctx.target_chars],
        label=ctx.label,
        reference_strategy="custom_single_canvas",
        canvas_size=ctx.canvas_size,
        canvas_color=(24, 28, 36) if bucket == "night" else (226, 224, 218),
        reference_images=ctx.char_paths,
        instruction=instruction,
        conflicts_resolved=ctx.conflicts,
        slots_used=custom_slots,
        style_name=f"自定义：{custom_style[:12]}",
    )


def _compile_ref_style_task(ctx: _SliceContext) -> CompiledTask:
    req = ctx.req
    assert req.style_ref_path is not None
    style_idx = 2 + len(ctx.char_paths)
    scene_clause = ctx.scene_text or REF_MINIMAL_BACKDROP
    bucket, _, _ = _classify_scene_lighting(ctx.raw_scene_text)
    visual_cues = _describe_style_ref_visual_cues(Path(req.style_ref_path))
    is_mono_ref = _is_monochrome_style_cue(visual_cues)
    if is_mono_ref:
        is_cyano = ("蓝晒" in visual_cues) or ("普鲁士深蓝与象牙白" in visual_cues)
        tone_target = "参考图的普鲁士深蓝与象牙白双色印画阶调" if is_cyano else "上述单色/双色印画阶调"
        mono_anatomies = {str(c.get("anatomy") or "biped") for c in ctx.target_chars}
        if mono_anatomies == {"armless"}:
            mono_body_parts = "包括躯干、肚皮与双眼"
        elif mono_anatomies == {"biped"}:
            mono_body_parts = "包括躯干、肚皮、手脚与双眼"
        else:
            mono_body_parts = "包括躯干、肚皮、四肢与双眼"
        if not ctx.is_group:
            ch = ctx.target_chars[0]
            ref_char_clause = (
                f"画面中严格只出现唯一一只主角——仅保留 <image2> 角色（{_char_display_name(ch)}）的圆润体型、轮廓比例、肚皮分区与呆萌五官结构，"
                f"角色全身（{mono_body_parts}）必须与整幅背景一起彻底转为{tone_target}，不保留原图暖黄或彩色皮肤，"
                f"自然融入场景，绝对严禁复制出多只角色或保留白底三视图"
            )
        else:
            slot_layouts = {
                2: ("左侧", "右侧"),
                3: ("左侧", "中间", "右侧"),
                4: ("最左侧", "中左侧", "中右侧", "最右侧"),
            }
            positions = slot_layouts.get(len(ctx.target_chars), tuple(f"第{i + 1}位" for i in range(len(ctx.target_chars))))
            names_part = "、".join(f"{positions[i]}唯一一只 <image{2 + i}> 的{_char_display_name(ch)}" for i, ch in enumerate(ctx.target_chars))
            n_total = len(ctx.target_chars)
            ref_char_clause = (
                f"从左到右总共恰好只有 {n_total} 只角色同框（严禁多出第 {n_total + 1} 只或重复）：{names_part}；"
                f"仅保留各自圆润体型、轮廓比例、肚皮分区与呆萌五官结构，"
                f"全部角色全身（{mono_body_parts}）必须与整幅背景一起彻底转为{tone_target}，不保留原图暖黄或彩色皮肤，不要白底三视图"
            )
        ref_anatomy_clause = _anatomy_guardrail(ctx.target_chars, ctx.combined_behavior, monochrome_mode=True)
        ref_anatomy_part = f"{ref_anatomy_clause}；" if ref_anatomy_clause else ""
    else:
        ref_char_clause = _describe_char_refs(ctx.target_chars, 2)
        ref_anatomy_part = ctx.anatomy_part
    cues_part = f"（{visual_cues}）" if visual_cues else ""
    instruction = (
        f"在 <image1> 的画布上严格按以下新场景全新构图创作："
        f"{ref_char_clause}；"
        f"画面环境与场景：{scene_clause}；"
        f"{ctx.action_clause}"
        f"色调与媒介仅借用 <image{style_idx}> 的艺术配色与纸张/笔触纹理，并用该色调重新绘制上述全新场景与角色{cues_part}；"
        f"构图与画面元素完全以用户新场景描述为准，绝对不要照搬 <image{style_idx}> 的构图或原有景物；"
        f"{ref_anatomy_part}"
        f"{_text_tail_clause(ctx.wants_explicit_text)}。"
    )
    ref_slots = {"style_ref": Path(req.style_ref_path).name}
    if visual_cues:
        ref_slots["style_cues"] = visual_cues
    if ctx.action_label:
        ref_slots["action"] = ctx.action_label
    if ctx.outfit_label:
        ref_slots["outfit"] = ctx.outfit_label
    return CompiledTask(
        target_char_ids=[c["id"] for c in ctx.target_chars],
        label=ctx.label,
        reference_strategy="blank_canvas_first",
        canvas_size=ctx.canvas_size,
        canvas_color=(24, 28, 36) if bucket == "night" else (226, 224, 218),
        reference_images=[*ctx.char_paths, Path(req.style_ref_path)],
        instruction=instruction,
        conflicts_resolved=ctx.conflicts,
        slots_used=ref_slots,
        style_name="风格参考图",
    )


def _lighting_yield_phrases(style_id: str) -> tuple[str, str]:
    if style_id in DRAMATIC_DARK_STYLES:
        return "不要出现违和的暗调戏剧聚光或黑底背景", "暗调戏剧聚光"
    if style_id in NIGHT_STYLES:
        return "不要出现违和的暗夜霓虹、湿漉雨夜或夜间暗光", "暗夜或霓虹光照"
    if style_id in STUDIO_STYLES:
        return "不要出现违和的纯色影棚或展厅人工顶光", "纯色影棚光照"
    return "不要出现违和的白天晴空蓝天或强日光", "白天晴空光照"


def _resolve_world_canvas_rgb(style_id: str, time_bucket: str | None, yield_lighting: bool) -> tuple[int, int, int]:
    if time_bucket == "night":
        return (24, 28, 36)
    if time_bucket == "sunset" and yield_lighting and style_id == "luminous_watercolor":
        return (168, 138, 128)
    return (226, 224, 218)


def _compile_board_drop_lighting_task(
    ctx: _SliceContext,
    style: dict[str, Any],
    slots: dict[str, Any],
    tex_clean: str,
    scene_clause: str,
    avoid_orig_light: str,
    light_kw: str | None,
    canvas_rgb: tuple[int, int, int],
    oil_soften_part: str,
) -> CompiledTask:
    slots_used = ctx.slots_used
    char_desc = _describe_char_refs(ctx.target_chars, 2)
    if style["id"] in PAINTING_LIGHTING_BOARD_DROP_STYLES:
        medium_anchor = PAINTING_MEDIUM_ANCHORS.get(style["id"], f"{tex_clean}，绝不退回3D写实照片")
        slots_used.update({
            "lighting": f"已让位给用户描述（{light_kw}）",
            "palette": f"按“{light_kw}”环境重绘配色",
            "texture": tex_clean,
            "composition": "按新场景自由构图",
        })
        instruction = (
            f"在 <image1> 的画布上全新构图创作一幅完整绘画场景："
            f"{char_desc}；"
            f"画面环境与场景：{scene_clause}；"
            f"{ctx.action_clause}"
            f"画风与媒介硬约束：全体采用【{style['name']}】（{medium_anchor}）；"
            f"画面严格按用户描述的“{light_kw}”环境真实重新布光与配色，{avoid_orig_light}，绝不残留晴天湖景或无关户外背景；"
            f"{oil_soften_part}"
            f"{ctx.anatomy_part}"
            f"主体与场景光影自然融合，{_text_tail_clause(ctx.wants_explicit_text, strict_seal=True)}。"
        )
        return CompiledTask(
            target_char_ids=[c["id"] for c in ctx.target_chars],
            label=ctx.label,
            reference_strategy="custom_single_canvas",
            canvas_size=ctx.canvas_size,
            canvas_color=canvas_rgb,
            reference_images=ctx.char_paths,
            instruction=instruction,
            conflicts_resolved=ctx.conflicts,
            slots_used=slots_used,
            style_name=style["name"],
            style_ref_is_board=False,
        )

    texture_clause = "细腻高清电影级实景摄影质感" if style["id"] == "neon_rain_cyber" else tex_clean
    slots_used.update({
        "lighting": f"已让位给用户描述（{light_kw}）",
        "palette": f"按“{light_kw}”实景自然调色",
        "texture": texture_clause,
        "composition": "按新场景自由构图",
    })
    instruction = (
        f"在 <image1> 的画布上全新构图创作一幅完整实景画面："
        f"{char_desc}；"
        f"画面环境与场景：{scene_clause}；"
        f"{ctx.action_clause}"
        f"画面严格按用户描述的“{light_kw}”环境真实布光与氛围调色，{avoid_orig_light}；"
        f"镜头与画质保留【{style['name']}】质感（{texture_clause}）；"
        f"{ctx.anatomy_part}"
        f"主体与场景光影自然融合，{_text_tail_clause(ctx.wants_explicit_text, strict_seal=True)}。"
    )
    return CompiledTask(
        target_char_ids=[c["id"] for c in ctx.target_chars],
        label=ctx.label,
        reference_strategy="custom_single_canvas",
        canvas_size=ctx.canvas_size,
        canvas_color=canvas_rgb,
        reference_images=ctx.char_paths,
        instruction=instruction,
        conflicts_resolved=ctx.conflicts,
        slots_used=slots_used,
        style_name=style["name"],
    )


def _compile_world_style_task(ctx: _SliceContext) -> CompiledTask:
    req = ctx.req
    style = ctx.presets.get_style(ctx.norm_style_id, strict=True)
    board_path = ctx.presets.resolve_path(style["board_path"])
    slots = dict(style["slots"])
    slots_used = ctx.slots_used

    # Layer 2 conflict check: lighting / time conflict yielding
    light_conflict, light_kw, time_bucket = _detect_lighting_conflict(ctx.scene_text, style["id"])
    # Auto-picked scenes are the style's own presets, so never surface a lighting-yield notice the user never asked for
    yield_lighting = bool(
        light_conflict and req.auto_yield_light and not req.force_preset_lighting and not req.auto_scene
    )
    if yield_lighting:
        ctx.conflicts.append(
            {
                "type": "lighting_yielded",
                "message": f"检测到“{light_kw}”光线描述，已让位【{style['name']}】原有光照，仅保留笔触与质感",
                "override_key": "force_preset_lighting",
                "override_label": "恢复风格原光线",
            }
        )

    native_scene = _is_explicit_native_preset(req, style, ctx.presets)
    use_direct_embed = (
        req.allow_direct_scene_embed
        and not ctx.is_group
        and req.ratio == "3:4"
        and not yield_lighting
        and native_scene
    )
    char_desc = _describe_char_refs(ctx.target_chars, 2)
    tex_clean = _strip_no_text_clause(slots["texture"], ctx.wants_explicit_text)

    if use_direct_embed:
        scene_clause = ctx.scene_text or f"在{style['name']}风格的画面环境中自然放松停留"
        slots_used.update({
            "lighting": slots["lighting"],
            "palette": slots["palette"],
            "texture": tex_clean,
            "composition": slots["composition"],
        })
        instruction = (
            f"参考 <image1> 的【{style['name']}】视觉风格、色彩体系与媒介质感（{tex_clean}；{slots['palette']}），"
            f"{char_desc}；"
            f"画面环境与场景：{scene_clause}；"
            f"{ctx.action_clause}"
            f"光影氛围：{slots['lighting']}；"
            f"{ctx.anatomy_part}"
            f"角色自然融入环境光影与笔触质感，{_text_tail_clause(ctx.wants_explicit_text, strict_seal=True)}。"
        )
        return CompiledTask(
            target_char_ids=[c["id"] for c in ctx.target_chars],
            label=ctx.label,
            reference_strategy="direct_style_embed",
            canvas_size=ctx.canvas_size,
            canvas_color=(226, 224, 218),
            reference_images=[board_path, *ctx.char_paths],
            instruction=instruction,
            conflicts_resolved=ctx.conflicts,
            slots_used=slots_used,
            style_name=style["name"],
        )

    scene_clause = ctx.scene_text or f"展现{style['name']}艺术氛围的轻松治愈日常场景"
    avoid_orig_light, yield_board_desc = _lighting_yield_phrases(style["id"])
    canvas_rgb = _resolve_world_canvas_rgb(style["id"], time_bucket, yield_lighting)
    oil_soften_part = OIL_FACE_SOFTENING_CLAUSE if style["id"] in OIL_FACE_SOFTENING_STYLES else ""

    if yield_lighting and style["id"] in (PAINTING_LIGHTING_BOARD_DROP_STYLES | LIGHTING_BOARD_DROP_STYLES):
        return _compile_board_drop_lighting_task(
            ctx, style, slots, tex_clean, scene_clause, avoid_orig_light, light_kw, canvas_rgb, oil_soften_part
        )

    if style["id"] in CRAFT_MATERIAL_BOARD_DROP_STYLES and ctx.raw_scene_text:
        return _compile_craft_board_drop_task(
            ctx, style, slots, tex_clean, scene_clause, avoid_orig_light, light_kw, yield_lighting, canvas_rgb
        )

    # [blank_canvas(W,H) (<image1>), char_sheet(s) (<image2..N>), style_board (<imageN+1>)]
    style_idx = 2 + len(ctx.char_paths)
    if yield_lighting:
        light_clause = (
            f"完全放弃 <image{style_idx}> 原有的{yield_board_desc}，严格按用户描述的“{light_kw}”环境重新布光与调色"
        )
        palette_part = f"仅继承笔触与媒介质感，色调按“{light_kw}”环境自然调整"
        slots_used.update({
            "lighting": f"已让位给用户描述（{light_kw}）",
            "palette": f"按“{light_kw}”调整配色",
            "texture": tex_clean,
            "composition": "按新场景自由构图",
        })
    else:
        adapted_lighting = _adapt_slot_lighting(slots["lighting"], ctx.raw_scene_text)
        light_clause = f"光影参考：{adapted_lighting}"
        palette_part = f"配色参考：{slots['palette']}"
        slots_used.update({
            "lighting": adapted_lighting,
            "palette": slots["palette"],
            "texture": tex_clean,
            "composition": "按新场景自由构图",
        })

    instruction = (
        f"在 <image1> 的画布上全新构图创作一幅完整场景："
        f"{char_desc}；"
        f"画面环境与场景：{scene_clause}；"
        f"{ctx.action_clause}"
        f"画风与媒介严格继承 <image{style_idx}> 的【{style['name']}】质感（{tex_clean}；{palette_part}），"
        f"绝对不要沿用 <image{style_idx}> 原有的风景、建筑或空背景构图，必须 100% 按用户描述重新搭建全新场景；"
        f"{light_clause}；"
        f"{oil_soften_part}"
        f"{ctx.anatomy_part}"
        f"{_text_tail_clause(ctx.wants_explicit_text, strict_seal=True)}。"
    )
    return CompiledTask(
        target_char_ids=[c["id"] for c in ctx.target_chars],
        label=ctx.label,
        reference_strategy="blank_canvas_first",
        canvas_size=ctx.canvas_size,
        canvas_color=canvas_rgb,
        reference_images=[*ctx.char_paths, board_path],
        instruction=instruction,
        conflicts_resolved=ctx.conflicts,
        slots_used=slots_used,
        style_name=style["name"],
        style_ref_is_board=True,
    )


def _compile_craft_board_drop_task(
    ctx: _SliceContext,
    style: dict[str, Any],
    slots: dict[str, Any],
    tex_clean: str,
    scene_clause: str,
    avoid_orig_light: str,
    light_kw: str | None,
    yield_lighting: bool,
    canvas_rgb: tuple[int, int, int],
) -> CompiledTask:
    slots_used = ctx.slots_used
    if yield_lighting:
        light_clause = f"严格按用户描述的“{light_kw}”环境真实布光与氛围调色，{avoid_orig_light}"
        palette_clause = f"按“{light_kw}”实景自然配色"
        slots_used.update({
            "lighting": f"已让位给用户描述（{light_kw}）",
            "palette": palette_clause,
            "texture": tex_clean,
            "composition": "按新场景自由构图",
        })
    else:
        adapted_lighting = _adapt_slot_lighting(slots["lighting"], ctx.raw_scene_text)
        light_clause = f"光影：{adapted_lighting}"
        palette_clause = slots["palette"]
        slots_used.update({
            "lighting": adapted_lighting,
            "palette": palette_clause,
            "texture": tex_clean,
            "composition": "按新场景自由构图",
        })
    if any(kw in ctx.raw_scene_text for kw in ("松树", "蘑菇", "林")):
        craft_bg_note = "绝不是纯色摄影棚背景墙，不要照搬无关背景装饰物"
    else:
        craft_bg_note = "绝不是纯色摄影棚背景墙，无松树蘑菇"
    instruction = (
        f"在 <image1> 上全新构图创作：{_describe_char_refs(ctx.target_chars, 2)}；"
        f"场景：{scene_clause}（{craft_bg_note}）；"
        f"{ctx.action_clause}"
        f"画风材质：全体转化为【{style['name']}】（{tex_clean}；{palette_clause}）；"
        f"{light_clause}；"
        f"{ctx.anatomy_part}"
        f"{_text_tail_clause(ctx.wants_explicit_text, strict_seal=True)}。"
    )
    return CompiledTask(
        target_char_ids=[c["id"] for c in ctx.target_chars],
        label=ctx.label,
        reference_strategy="custom_single_canvas",
        canvas_size=ctx.canvas_size,
        canvas_color=canvas_rgb,
        reference_images=ctx.char_paths,
        instruction=instruction,
        conflicts_resolved=ctx.conflicts,
        slots_used=slots_used,
        style_name=style["name"],
        style_ref_is_board=False,
    )


def _compile_single_slice(
    req: CompileRequest,
    target_chars: list[dict[str, Any]],
    presets: PresetBundle,
    label: str,
    media_resolver: Any | None = None,
) -> CompiledTask:
    ctx = _build_slice_context(req, target_chars, presets, label, media_resolver)
    if ctx.creation_type == "sticker":
        return _compile_sticker_task(ctx)
    style_mode = _opt_str(req.style_mode, "style_mode", "world").strip() or "world"
    if style_mode == "custom":
        return _compile_custom_style_task(ctx)
    if style_mode == "ref":
        return _compile_ref_style_task(ctx)
    task = _compile_world_style_task(ctx)
    if req.auto_scene:
        task.auto_scene = dict(req.auto_scene)
    return task


def compile_generation_tasks(
    req: CompileRequest,
    presets: PresetBundle,
    custom_chars: list[dict[str, Any]] | None = None,
    media_resolver: Any | None = None,
) -> list[CompiledTask]:
    """Compile a user request into one or more atomic generation tasks (single / batch / group)."""
    gen_mode = _opt_str(req.gen_mode, "gen_mode", "single").strip() or "single"
    if gen_mode not in _VALID_GEN_MODES:
        raise ValueError(f"不支持的生成模式：{gen_mode}")
    creation_type = _opt_str(req.creation_type, "creation_type", "scene").strip() or "scene"
    if creation_type not in _VALID_CREATION_TYPES:
        raise ValueError(f"不支持的创作类型：{creation_type}")
    style_mode = _opt_str(req.style_mode, "style_mode", "world").strip() or "world"
    if creation_type == "scene" and style_mode not in _VALID_STYLE_MODES:
        raise ValueError(f"不支持的风格模式：{style_mode}")
    if creation_type == "scene" and style_mode == "world":
        presets.get_style(_opt_str(req.style_id, "style_id").strip() or presets.defaults["style_id"], strict=True)
    if (gen_mode, creation_type, style_mode) != (req.gen_mode, req.creation_type, req.style_mode):
        req = replace(req, gen_mode=gen_mode, creation_type=creation_type, style_mode=style_mode)
    req = apply_auto_scene(req, presets)

    if req.char_ids is None:
        raw_ids: list[Any] = [presets.defaults["char_id"]]
    elif isinstance(req.char_ids, (str, bytes)) or not isinstance(req.char_ids, (list, tuple)):
        raise ValueError("char_ids 必须是角色标识列表")
    else:
        raw_ids = list(req.char_ids) or [presets.defaults["char_id"]]
    chars: list[dict[str, Any]] = []
    seen_resolved: set[str] = set()
    for cid in raw_ids:
        if not isinstance(cid, str):
            raise ValueError(f"未知的角色标识：{cid}")
        ch = presets.get_variant(cid, custom_chars, strict=True)
        if ch["id"] in seen_resolved:
            continue
        seen_resolved.add(ch["id"])
        chars.append(ch)
        if len(chars) >= 8:
            break

    if req.gen_mode == "batch" and len(chars) >= 2:
        return [_compile_single_slice(req, [ch], presets, label=_char_display_name(ch), media_resolver=media_resolver) for ch in chars]

    if req.gen_mode == "group" and len(chars) >= 2:
        if len(chars) > 4:
            raise ValueError("多人同框最多同时选择 4 位角色")
        label = " + ".join(_char_display_name(c) for c in chars[:2]) + (f" 等{len(chars)}位" if len(chars) > 2 else "")
        return [_compile_single_slice(req, chars, presets, label=label, media_resolver=media_resolver)]

    ch = chars[0]
    return [_compile_single_slice(req, [ch], presets, label=_char_display_name(ch), media_resolver=media_resolver)]


def compile_video_prompt(
    presets: PresetBundle,
    char_ids: list[str],
    *,
    motion_preset_id: str = "gentle_blink",
    custom_motion: str = "",
    mode: str = "i2v",
    custom_chars: list[dict[str, Any]] | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Compile an anatomy-safe Chinese video prompt & negative prompt for cloud video adapters."""
    if char_ids is None:
        raw_list: list[Any] = []
    elif isinstance(char_ids, (str, bytes)) or not isinstance(char_ids, (list, tuple)):
        raise ValueError("char_ids 必须是角色标识列表")
    else:
        raw_list = list(char_ids)

    raw_ids: list[str] = []
    for cid in raw_list:
        if cid is None:
            if strict:
                raise ValueError("角色标识不能为空")
            continue
        if not isinstance(cid, str):
            raise ValueError(f"角色标识必须是文本：{cid!r}")
        cleaned_cid = cid.strip()
        if cleaned_cid:
            raw_ids.append(cleaned_cid)
        elif strict:
            raise ValueError("角色标识不能为空")

    if not raw_ids:
        raw_ids = [presets.defaults["char_id"]]
    motion_id = _opt_str(motion_preset_id, "motion_preset_id", "gentle_blink")
    clean_custom = _sanitize_prompt_text(_opt_str(custom_motion, "custom_motion"))
    norm_mode = (_opt_str(mode, "mode", "i2v") or "i2v").strip().lower()
    target_chars: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for cid in raw_ids:
        ch = presets.get_variant(cid, custom_chars, strict=strict)
        if ch["id"] in seen_ids:
            continue
        seen_ids.add(ch["id"])
        target_chars.append(ch)
        if len(target_chars) >= 4:
            break

    anatomies = {str(c.get("anatomy") or "biped") for c in target_chars}
    motion_preset = presets.get_video_motion_preset(motion_id, strict=strict)
    preset_text = ""
    if motion_preset:
        base_txt = str(motion_preset.get("text") or "").strip()
        if len(anatomies) == 1:
            only = next(iter(anatomies))
            if only == "armless":
                preset_text = str(motion_preset.get("armless_text") or base_txt).strip()
            elif only == "quadruped":
                preset_text = str(motion_preset.get("quadruped_text") or base_txt).strip()
            else:
                preset_text = base_txt
        else:
            a_txt = str(motion_preset.get("armless_text") or base_txt).strip()
            q_txt = str(motion_preset.get("quadruped_text") or base_txt).strip()
            if a_txt == base_txt and q_txt == base_txt:
                preset_text = base_txt
            else:
                parts: list[str] = []
                bipeds = [_char_display_name(c) for c in target_chars if (c.get("anatomy") or "biped") == "biped"]
                armless = [_char_display_name(c) for c in target_chars if c.get("anatomy") == "armless"]
                quads = [_char_display_name(c) for c in target_chars if c.get("anatomy") == "quadruped"]
                if bipeds and base_txt:
                    parts.append(f"{'、'.join(bipeds)}：{base_txt}")
                if armless and a_txt:
                    parts.append(f"{'、'.join(armless)}：{a_txt}")
                if quads and q_txt:
                    parts.append(f"{'、'.join(quads)}：{q_txt}")
                preset_text = "；".join(parts)

    conflicts_resolved: list[dict[str, str]] = []
    adapted_custom = ""
    if clean_custom:
        adapted_custom, conflicts_resolved = _adapt_scene_text_for_anatomy(clean_custom, target_chars)

    motion_parts = [p for p in (preset_text, adapted_custom) if p]
    motion_clause = "；".join(motion_parts) if motion_parts else "画面自然微动，表情生动流畅"

    clauses: list[str] = []
    if norm_mode in ("t2v", "r2v"):
        anchor_parts: list[str] = []
        for c in target_chars:
            disp_name = _char_display_name(c)
            anchor = _sanitize_prompt_text(str(c.get("identity_anchor") or ""))
            if norm_mode == "t2v" and anchor:
                anchor = _strip_ref_language(anchor)
            anchor = anchor or disp_name
            anchor_parts.append(f"{disp_name}（{anchor}）")
        anchors = "；".join(anchor_parts)
        if anchors:
            clauses.append(f"主体角色：{anchors}")

    clauses.append(motion_clause)

    if norm_mode == "i2v":
        clauses.append("严格保持首帧角色五官、配色与画风稳定一致，动作平滑自然，无闪烁与扭曲变形")
    elif norm_mode == "fl2v":
        clauses.append("严格保持首帧到尾帧的角色五官、配色与画风稳定一致，平滑自然过渡到尾帧画面，无闪烁与扭曲变形")
    elif norm_mode == "r2v":
        clauses.append("严格保持参考图角色形象、五官比例与画风一致，动作连贯流畅")
    elif norm_mode != "t2v":
        clauses.append("严格保持画面角色五官、配色与画风稳定一致，动作平滑自然，无闪烁与扭曲变形")

    if "biped" in anatomies:
        if "armless" in anatomies:
            armless_names = "、".join(_char_display_name(c) for c in target_chars if c.get("anatomy") == "armless")
            clauses.append(f"{armless_names}严格保持无手臂光滑圆润体态，绝不长出手臂或手指")
        if "quadruped" in anatomies:
            quad_names = "、".join(_char_display_name(c) for c in target_chars if c.get("anatomy") == "quadruped")
            clauses.append(f"{quad_names}严格保持四足体态，绝不长出额外手臂或人类手指")
    else:
        if "armless" in anatomies:
            clauses.append("严格保持无手臂光滑圆润体态，绝不长出手臂或手指")
        if "quadruped" in anatomies:
            clauses.append("严格保持四足体态，绝不长出额外手臂或人类手指")

    prompt_str = "，".join(c.rstrip("，。；; ") for c in clauses if c.strip()) + "。"

    neg_items = ["画面模糊", "五官变形", "闪屏抽搐", "乱码文字", "水印"]
    if "armless" in anatomies or "quadruped" in anatomies:
        neg_items.extend(["多余手臂", "extra arms"])
        if "biped" not in anatomies:
            neg_items.extend(["人类手指", "hands", "fingers"])
    neg_str = ", ".join(neg_items)

    return {
        "prompt": prompt_str,
        "negative_prompt": neg_str,
        "conflicts_resolved": conflicts_resolved,
    }


def _is_white_sticker_task(task: CompiledTask, text: str) -> bool:
    return bool(
        task.canvas_color == (255, 255, 255)
        and (
            "纯白" in text
            or "白色背景" in text
            or "白底" in text
            or "表情包" in text
            or "sticker" in text.lower()
        )
    )


def _strip_ref_language(text: str) -> str:
    """Remove `<imageN>`, numbered ref-image hints, and 3-view sheet cues for pure text-to-image."""
    cleaned = text
    # Strip blank-canvas openers cleanly without leaving placeholder words
    cleaned = re.sub(
        r"在\s*<image1>\s*(?:的\s*(?:纯净|空白|纯[白黑灰]色?)+\s*(?:的)?\s*(?:画布|背景)|的\s*(?:画布|背景))?\s*上\s*",
        "",
        cleaned,
    )
    cleaned = re.sub(r"参考\s*<image1>\s*的\s*(【[^】]+】)", r"整体采用\1", cleaned)
    cleaned = re.sub(
        r"(?:以|参考|使用)\s*<image1>\s*(?:作为|为)?(?:空白)?(?:画布|底图|参考图)[，,。；;]?",
        "",
        cleaned,
    )
    # Strip style / character image-index clauses while keeping natural Chinese descriptions
    cleaned = re.sub(
        r"画风与媒介严格继承\s*(?:<image\d+>|第\s*\d+\s*张(?:参考)?图)\s*的",
        "画风与媒介采用",
        cleaned,
    )
    cleaned = re.sub(
        r"色调与媒介仅借用\s*(?:<image\d+>|第\s*\d+\s*张(?:参考)?图)\s*的艺术配色与纸张/笔触纹理[，,]\s*并用该色调重新绘制上述全新场景与角色",
        "色调与媒介按以下艺术配色与纸张/笔触纹理绘制上述全新场景与角色",
        cleaned,
    )
    cleaned = re.sub(
        r"色调与媒介仅借用\s*(?:<image\d+>|第\s*\d+\s*张(?:参考)?图)\s*的",
        "色调与媒介参考",
        cleaned,
    )
    cleaned = re.sub(
        r"绝对不要(?:沿用|照搬)\s*(?:<image\d+>|第\s*\d+\s*张(?:参考)?图)\s*(?:原有的|的构图或原有景物)[^；。]*[，,]?",
        "",
        cleaned,
    )
    cleaned = re.sub(
        r"完全放弃\s*(?:<image\d+>|第\s*\d+\s*张(?:参考)?图)\s*原有的[^，；。]*[，,]?",
        "",
        cleaned,
    )
    cleaned = re.sub(
        r"采用\s*(?:<image\d+>|第\s*\d+\s*张(?:参考)?图)\s*中的",
        "主角为",
        cleaned,
    )
    cleaned = re.sub(
        r"仅保留\s*(?:<image\d+>|第\s*\d+\s*张(?:参考)?图)\s*角色（([^）]+)）的",
        r"主角\1保持",
        cleaned,
    )
    cleaned = re.sub(r"\s*(?:<image\d+>|第\s*\d+\s*张(?:参考)?图)\s*的\s*", "", cleaned)
    cleaned = re.sub(r"(?:请)?(?:严格)?参考\s*第\s*\d+\s*张(?:参考)?图[，,。；;]?", "", cleaned)
    cleaned = re.sub(r"第\s*\d+\s*张(?:参考)?图", "", cleaned)
    cleaned = re.sub(r"<image\d+>", "", cleaned)
    cleaned = re.sub(
        r"或保留白底三视图|[，,、]\s*不要白底三视图|切勿原样照搬三视图排版(?:或保留空白底图)?|保留白底三视图|不要白底三视图|白底三视图|三视图",
        "",
        cleaned,
    )
    cleaned = re.sub(r"严格忠实参考图中的", "保持清晰的", cleaned)
    cleaned = re.sub(r"严格忠实参考图", "协调准确", cleaned)
    cleaned = re.sub(r"严格保持参考图", "严格保持", cleaned)
    cleaned = re.sub(r"保持参考图原本的", "保持", cleaned)
    cleaned = re.sub(r"保持参考图标志性", "保持标志性", cleaned)
    cleaned = re.sub(r"顺应参考图原本", "顺应", cleaned)
    cleaned = re.sub(r"参考图中的|参考图的|参考图", "", cleaned)
    cleaned = re.sub(r"目标画幅", "", cleaned)
    cleaned = re.sub(r"[，,]\s*([；;。])", r"\1", cleaned)
    cleaned = re.sub(r"([：:；;])\s*[，,；;]+", r"\1", cleaned)
    cleaned = re.sub(r"[，,]{2,}", "，", cleaned)
    cleaned = re.sub(r"[；;]{2,}", "；", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ，,；;")
    return cleaned


def compile_cloud_instruction(
    task: CompiledTask,
    *,
    protocol: str = "openai_edits",
    dropped_blank_canvas: bool = False,
    supports_refs: bool = True,
    char_anchors: list[str] | None = None,
) -> str:
    """Compile a cloud-friendly prompt without touching local Qwen `compile_task()` snapshots.

    Handles `supports_refs=False` (strips all numbered reference-image / 3-view wording for pure
    text-to-image protocols), `dropped_blank_canvas=True` (strips `<image1>` blank canvas framing
    across sticker/world/custom/ref/craft templates and shifts `<imageN>` down), and
    `solid_white_canvas` stickers (never emits contradictory anti-white text).
    """
    text = str(task.instruction or "").strip()
    if not text:
        return text

    is_white_sticker = _is_white_sticker_task(task, text)

    if not supports_refs:
        cleaned = _strip_ref_language(text)
        extra_anchors: list[str] = []
        for raw_a in char_anchors or []:
            norm_a = _strip_ref_language(_sanitize_prompt_text(str(raw_a or ""))).strip(" ，,；;。")
            if norm_a and norm_a not in cleaned and norm_a not in extra_anchors:
                extra_anchors.append(norm_a)
        if extra_anchors:
            anchor_clause = f"角色外观特征：{'；'.join(extra_anchors)}；"
            cleaned = f"{anchor_clause}{cleaned}" if cleaned else anchor_clause.rstrip("；")
        if is_white_sticker:
            prefix = "请根据以下纯文字描述绘制一张干净的纯白背景角色插画/表情包："
        else:
            prefix = "请根据以下纯文字描述全新创作一张完整插画："
        return f"{prefix}{cleaned}"

    if not dropped_blank_canvas:
        return text

    cleaned = text
    # Cover every template opener: sticker ("纯净纯白色画布上居中绘制"), craft ("在 <image1> 上全新构图创作"),
    # ref ("在 <image1> 的画布上严格按以下新场景..."), world/custom/board-drop
    cleaned = re.sub(
        r"在\s*<image1>\s*(?:的\s*(?:纯净|空白|纯[白黑灰]色?)+\s*(?:的)?\s*(?:画布|背景)|的\s*(?:画布|背景))?\s*上\s*",
        "",
        cleaned,
    )
    cleaned = re.sub(r"参考\s*<image1>\s*的\s*(【[^】]+】)", r"整体采用\1", cleaned)
    cleaned = re.sub(
        r"(?:以|参考|使用)\s*<image1>\s*(?:作为|为)?(?:空白)?(?:画布|底图)[，,。；;]?",
        "",
        cleaned,
    )

    # Shift `<imageN>` (N >= 2) down by 1 to match the stripped cloud reference image list
    def _shift_tag(match: re.Match[str]) -> str:
        idx = int(match.group(1))
        if idx >= 2:
            return f"第 {idx - 1} 张参考图"
        return ""

    cleaned = re.sub(r"<image(\d+)>", _shift_tag, cleaned)
    cleaned = re.sub(r"[，,]\s*([；;。])", r"\1", cleaned)
    cleaned = re.sub(r"([：:；;])\s*[，,；;]+", r"\1", cleaned)
    cleaned = re.sub(r"[，,]{2,}", "，", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ，,；;")

    if is_white_sticker:
        prefix = "请根据以下描述绘制一张干净的纯白背景角色插画/表情包（参考图仅用于锁定角色五官特征与画风质感，切勿原样照搬三视图排版）："
    else:
        prefix = "请根据以下描述全新创作一张完整插画（参考图仅用于锁定角色五官特征与画风质感，切勿原样照搬三视图排版或保留空白底图）："
    return f"{prefix}{cleaned}"


_BACK_VIEW_KEYWORDS: tuple[str, ...] = ("背影", "背对镜头", "背对着镜头", "背面", "从背后看", "背身")
_LOOKBACK_KEYWORDS: tuple[str, ...] = ("回眸", "回头", "侧头", "转身", "看镜头")


def compile_local_lora_instruction(
    task: CompiledTask,
    *,
    trigger_word: str,
    char_anchor: str = "",
) -> str:
    """Compile a zero-reference Chinese prompt for local Qwen-Image-2.1 character LoRA inference.

    Preserves `compile_task()` snapshots untouched, strips `<imageN>` and reference-sheet phrasing,
    relaxes front-belly / front-face clauses on back-view prompts so the torso never twists skinny,
    prepends the LoRA trigger word and concise character identity anchor, and keeps all 4-slot
    style, scene, action, outfit, and sticker instructions intact.
    """
    trig = _sanitize_prompt_text(str(trigger_word or ""))
    text = str(task.instruction or "").strip()
    cleaned = _strip_ref_language(text) if text else ""
    anchor_raw = _sanitize_prompt_text(str(char_anchor or "")) if char_anchor else ""
    anchor_clean = _strip_ref_language(anchor_raw) if anchor_raw else ""
    anchor_clean = anchor_clean.strip(" ，,；;。")

    # Zero-ref pink-elephant fix: avoid naming forbidden "挂环吊饰" (keychain loop) which
    # text-only diffusion tends to literally draw on top of the character's head.
    cleaned = cleaned.replace("轮廓完整绝不把头顶变成挂环吊饰", "头顶光滑圆润无多余配件、轮廓完整")
    cleaned = cleaned.replace("绝不把头顶变成挂环吊饰", "头顶光滑圆润无多余配件")

    # Back-view de-confliction (runs before tactile-media rewriting so face regexes match intact):
    # avoid forcing front cream belly (and front face on pure back views) when the user explicitly
    # asks for a back view, preventing twisted/skinny torso distortion.
    is_back_view = any(kw in cleaned for kw in _BACK_VIEW_KEYWORDS)
    if is_back_view:
        has_lookback = any(kw in cleaned for kw in _LOOKBACK_KEYWORDS)
        belly_pat = r"浅[米粉]白(?:肚皮|胸肚)[、，,]?"
        # Partition before the user scene/detail clause so belly_pat never strips user scene wording (R2-012).
        _scene_markers = ("；画面环境与场景：", "；场景：", "；动作、装扮与神态：", "；动作、装扮与表情：")
        best_marker = ""
        best_idx = -1
        for marker in _scene_markers:
            idx = cleaned.find(marker)
            if idx >= 0 and (best_idx < 0 or idx < best_idx):
                best_idx = idx
                best_marker = marker
        if best_marker:
            head, sep, tail = cleaned.partition(best_marker)
            head = re.sub(belly_pat, "", head)
            head = re.sub(r"[、，,]{2,}", "，", head)
            cleaned = f"{head}{sep}{tail}"
        else:
            cleaned = re.sub(belly_pat, "", cleaned)
            cleaned = re.sub(r"[、，,]{2,}", "，", cleaned)
        anchor_clean = re.sub(belly_pat, "", anchor_clean)
        anchor_clean = re.sub(r"[、，,]{2,}", "，", anchor_clean)
        if not has_lookback:
            cleaned = re.sub(
                r"保持标志性宽眼距[^；。]+(?:卡通面部|卡通脸)[，,]?",
                "保持圆润饱满梨形背影轮廓（自然背对镜头，不强行扭转露正脸或正面肚皮），",
                cleaned,
            )
            cleaned = re.sub(
                r"保留清晰可见的可爱小嘴表情[、，,]\s*(?:光滑无鼻卡通脸|无鼻软萌卡通神态)[，,]?",
                "保持圆润饱满梨形背影轮廓（自然背对镜头，不强行扭转露正脸或正面肚皮），",
                cleaned,
            )
        else:
            cleaned = re.sub(
                r"(保持标志性宽眼距[^；。]+(?:卡通面部|卡通脸))",
                r"保持饱满圆润梨形身躯不拉瘦，侧脸柔和自然（不强行扭转露出正面肚皮），\1",
                cleaned,
                count=1,
            )

    # Material override de-confliction: when the user asks for tactile/blocky media
    # (LEGO bricks, crochet yarn, felt, papercut, clay, pixel art), avoid forcing "光滑"
    # smooth vinyl skin so the character fully adopts the requested craft/brick texture.
    _tactile_media = ("乐高", "积木", "像素", "16-Bit", "毛线", "钩针", "羊毛毡", "剪纸", "纸雕", "折纸", "黏土", "粘土")
    cleaned_low = cleaned.lower()
    if any(kw.lower() in cleaned_low for kw in _tactile_media):
        cleaned = cleaned.replace("与圆润光滑卡通面部", "与标志性软萌卡通神态（材质纹理与整幅画面统一）")
        cleaned = cleaned.replace("光滑无鼻卡通脸", "无鼻软萌卡通神态")
        cleaned = cleaned.replace("头顶光滑圆润无多余配件", "头顶圆润完整无多余配件")

    is_white_sticker = _is_white_sticker_task(task, text)
    parts: list[str] = []
    if trig:
        parts.append(trig)
    if anchor_clean:
        # Avoid repeating the exact anchor text when already embedded in cleaned instruction
        anchor_head = anchor_clean.split("，", 1)[0].strip()
        if anchor_clean not in cleaned and (not anchor_head or anchor_head not in cleaned[:36]):
            parts.append(anchor_clean)
    if is_white_sticker and "纯白" not in cleaned and "白色背景" not in cleaned:
        parts.append("纯净纯白色无缝背景（#FFFFFF），居中完整绘制单个表情包角色")
    if cleaned:
        parts.append(cleaned)
    return "，".join(p.strip(" ，,；;") for p in parts if p and p.strip(" ，,；;"))
