# Naiwa Studio V2 预设数据结构与五层编译规范（Preset & Prompt Spec）

> **适用范围**：本规范定义 `presets/` 目录下 8 个 V2 核心 JSON 文件（`schema_version: "2.0"`）的字段契约，以及 `app/prompt_compiler.py` 的五层提示词编译、创作类型隔离、防冲突让位与参考图路由规则。全部约束受 `tests/test_repo_hygiene.py`、`tests/test_prompt_compiler.py`、`tests/test_cloud_image_stage2.py` 与 `tests/test_video_backends.py` 自动校验。

---

## 一、V2 八大预设文件总览

| 文件路径 | 核心职责 | 界面对应模块 |
| --- | --- | --- |
| `presets/variants.json` | 8 位标准三视图角色、解剖类型护栏与自创「奶xx」模板 | 选择角色弹窗 / 工作台角色格 / 素材库角色页 |
| `presets/styles.json` | 18 套原创无主体艺术风格参考板与四槽位拆解 | 风格库弹窗 / 素材库风格页（仅「场景画作」模式） |
| `presets/scenes.json` | 跟着风格走的风格专属场景预设（18 套风格各自独有 2–3 个纯环境场景，共 45 个专属场景，另含 `free` 共 46 项） | 场景预设下拉面板（仅「场景画作」模式，随所选风格动态切换） |
| `presets/actions.json` | 与风格和场景完全独立的纯「动作与表情」预设（11 项独立动作/神态，另含 `none` 自由动作，共 12 项） | 动作与表情下拉面板（两种创作类型通用） |
| `presets/outfits.json` | 与风格、场景和动作完全独立的「装扮与道具」预设（7 项穿戴 `wear` + 9 项道具 `prop`，另含 `none`，共 17 项） | 装扮与道具下拉面板（两种创作类型通用） |
| `presets/params.json` | 创作类型（`scene` / `sticker`）、8 档纯数字比例、1/2/4 数量、画质档位、后期配字样式、生图通道与默认值 | 创作类型切换、比例选择、张数、设置弹窗与后期配字弹窗 |
| `presets/image_models.json` | 10 种云端生图协议模式、默认地址/模型/鉴权方式、模型别名与百炼路由提示 | 设置页云端生图协议下拉、默认回填与兼容说明 |
| `presets/video_models.json` | 4 家云端视频平台 / 44 款在服模型能力表与 8 种体态安全微动预设 | 视频接口设置、动态视频生成弹窗与费用估算条 |

---

## 二、逐文件 Schema 规范（`schema_version: "2.0"`）

### 2.1 `presets/variants.json`

顶层键：`schema_version` (`"2.0"`)、`variants`（8 项）、`custom_template`。

- **内置 8 位核心角色 ID**：`naiwa`（大奶蛙）、`xiaonaiwa`（小奶蛙）、`naidan`（奶蛋）、`naishu`（奶鼠）、`naidou`（奶豆）、`naigou`（奶狗）、`naimao`（奶猫）、`naifen`（奶粉）。
- 每个角色必须包含：
  - `id`、`name`、`en_name`
  - `anatomy`：仅限 `"biped"`（双足）、`"quadruped"`（四足）、`"armless"`（无手臂）
  - `sheet_path`（指向 `assets/characters/<id>/sheet.png`，标准纯白三视图）
  - `thumb_path`（指向 `assets/characters/<id>/front.png`，512×512 正面方图）
  - `sample_image`（指向 `assets/showcase/*.png`）
  - `identity_anchor`（简明中文身份锚点）与 `anatomy_hint`（体态护栏说明）
  - `default_style`（必须存在于 `presets/styles.json`）
- **`custom_template`**：包含 `id` (`"custom_naixx"`)、`prefix_zh` (`"奶"`)、`base_options` 与含 `{name}`、`{trait}` 占位符的 `sheet_prompt_pattern`。

### 2.2 `presets/styles.json`

顶层键：`schema_version` (`"2.0"`)、`categories`、`styles`（18 项）。

- **4 大艺术分类**：`photo`（摄影光影，6 套）、`painting`（经典绘画，4 套）、`print`（版画印刷，4 套）、`craft`（材质与未来，4 套）。
- 每个风格对象必须包含：
  - `id`、`name`、`en_name`、`category`
  - `board_path`（指向 `assets/styles/<id>.jpg`，无主体无文字原创参考板）
  - `sample_image`、`recommended_ratio`、`scene_affinity`
  - `default_scene_id`（风格招牌场景，必须指向 `scenes.json` 中归属本风格的场景；用于空场景自动背景，见 3.4）
  - **`slots`（四个独立可让位槽位）**：`lighting`（光线）、`palette`（配色）、`texture`（质感与媒介）、`composition`（构图），均不得为空。

### 2.3 `presets/scenes.json`（风格专属场景）

顶层键：`schema_version` (`"2.0"`)、`scenes`（共 46 项：`free` + 45 个风格专属纯环境场景）。
- 第一项固定为 `id: "free"`（自由描述，无预设文本）。
- 其余 45 条场景预设严格归属 `style_id`（必须存在于 `presets/styles.json`），每套风格各自提供 2–3 个（至少 2 个）该风格独有的纯环境场景，且**绝不绑定具体角色（无 `char_id`）或硬编码动作道具**；可选布尔值 `native_embed` 仅在 3:4 构图与同风格参考板天然契合时设为 `true`。
- 每条风格场景必须带 `tags` 数组（可为空），取值限定为 `app/presets_loader.py` 中 `VALID_SCENE_TAGS` 登记的词表：`water`（水边）、`rain`（雨天）、`food`（吃饭）、`ramen`（面食摊）、`drink`（饮品）、`cozy`（温暖室内）、`work`（办公书桌）、`vista`（远眺开阔）、`sunny`（晴天户外）、`street`（街头）、`explore`（探索观察）、`show`（展示台）。

### 2.4 `presets/actions.json`（纯动作与表情预设）

顶层键：`schema_version` (`"2.0"`)、`categories`、`actions`（共 12 项：`none` + 11 项纯动作与表情预设）。
- 第一项固定为 `id: "none"`（自由动作，不强制动作或神态）。
- 其余 11 项只描述角色姿态与神态（含 `id`、`label`、`category`、`icon`、`hand_use`、`text`），其中 `hand_use` 取值 `"none"` / `"one"` / `"two"`；与画面风格、场景及装扮道具完全独立、可任意自由组合，且自动受角色解剖护栏保护（`hand_use != "none"` 的预设必须提供 `armless_text` 与 `quadruped_text`）。可选 `scene_tags`（同一词表）仅用于空场景时推断背景，不进入提示词文本。

### 2.5 `presets/outfits.json`（独立装扮与道具预设）

顶层键：`schema_version` (`"2.0"`)、`categories`、`outfits`（共 17 项：`none` + 7 项穿戴 `wear` + 9 项道具 `prop`）。
- 第一项固定为 `id: "none"`（无装扮道具）。
- 其余 16 项只描述穿戴服饰或随身道具（含 `id`、`label`、`category`、`icon`、`needs_hands`、`text`），与画面风格、场景及动作表情正交拆分、可任意自由组合。需要手部配合的道具须提供 `placed_text`、`armless_text` 与 `quadruped_text`，当双足角色同时选中占手动作与占手道具时，编译器自动协同改写（如一只手做动作、另一只手拿道具，或将道具稳放身前/身旁），严格保持双臂数量不长出多余手臂。可选 `scene_tags`（同一词表）仅用于空场景时推断背景。

### 2.6 `presets/params.json`

顶层键：`schema_version` (`"2.0"`)、`creation_types`、`aspect_ratios`、`generation_counts`、`quality_presets`、`caption_styles`、`channels`、`defaults`。
- **`creation_types`**：固定提供 2 种顶级创作类型——`scene`（场景画作，可使用全部风格/场景/动作/装扮能力）与 `sticker`（纯白表情包，严格锁定原版柔光哑光质感与 `#FFFFFF` 纯白底，隐藏并忽略风格/场景与提示词扩写，仅开放动作与装扮/道具控制，切换时默认比例为 `1:1` 且与 `scene` 独立记忆草稿和比例）。
- **`defaults`**：包含 `creation_type: "scene"`、`scene_id: "free"`（不预选场景）、`outfit_id: "none"`、`action_id: "none"` 等有效默认项（已移除旧版 `solid_bg`）。
- **`aspect_ratios`**：固定提供 8 档纯数字比例，宽高均按 32 倍数对齐（其中 `1:1`、`9:16`、`16:9`、`21:9` 为 64 倍数对齐）：`1:1` (1024×1024)、`3:4` (896×1184)、`4:3` (1184×896)、`2:3` (832×1248)、`3:2` (1248×832)、`9:16` (768×1344)、`16:9` (1344×768)、`21:9` (1536×640)。
- **`generation_counts`**：固定为 `[1, 2, 4]`。
- **`quality_presets`**：`turbo`（快速模式）与 `base`（标准精绘）。
- **`caption_styles`**：共 10 项，每项含 `id`、`label`、`icon`（均取自本地离线 Phosphor 图标库）、`mode`（`none` / `overlay` / `frame`）与 `supports_subtext`：
  - `none`（无配字，`none`）
  - 5 种可拖拽浮层样式（`overlay`，均支持横排与竖排）：`redbar`（红底白字）、`topstroke`（顶部描边）、`bottom_sub`（电影字幕，支持副文案）、`bubble`（漫画气泡，支持 5 种尖角方向）、`burst`（爆炸框，非对称漫画冲击星爆底框，明黄黑字可调粗墨线）
  - 4 种画幅 / 双区样式（`frame`）：`meme_duet`（上下双梗字，保留原图尺寸，支持上句铺垫 + 下句反转双句）、`whitebar`（底部白条）、`blackbar`（电影黑边，支持副文案）、`polaroid`（拍立得留白，支持副文案）；其中 `whitebar`/`blackbar`/`polaroid` 支持 `frameMode` 双模式（`append` 外扩拼接 / `overlay` 原比例覆盖）
- **`channels`**：`local_qwen`、`cloud_ref`。

### 2.7 `presets/video_models.json`（云端视频模型能力表）

顶层键：`schema_version` (`"2.0"`)、`usd_to_cny`、`defaults`（含 `provider`、`model`、`mode`、`duration_sec`、`resolution`、`ratio`、`generate_audio`、`motion_preset_id`、`gif_auto_max_sec`、`gif_fps`、`gif_width`）、`providers`（4 项）、`motion_presets`（8 项）。

- **4 大平台 / 44 款在服模型**：
  - `dashscope_wan`（阿里云百炼通义万相 / HappyWan，16 款；其中 `happywan`、`happywan-prime`、`wan3.0-video` 标记 `requires_workspace_domain: true`，须填入工作空间专属域名）
  - `minimax_video`（MiniMax H3 V2 / 经典 Hailuo V1，14 款；部分 Hailuo 机型通过 `max_duration_by_resolution` 限制 `1080P` 最高 `6` 秒）
  - `volc_seedance`（火山方舟 / BytePlus Seedance，12 款；支持服务端 `DELETE` 取消）
  - `openai_video`（OpenAI `/v1/videos` 兼容接口，2 款）
- **能力约束字段**：每个模型声明 `modes`（`i2v`/`fl2v`/`r2v`/`t2v`）、`min_duration`/`max_duration`（全表范围 1–45 秒）、可选 `allowed_durations` 与 `quick_durations`、`resolutions`/`default_resolution`、可选 `max_duration_by_resolution`、`supports_audio_toggle`、`supports_negative_prompt`、`supports_server_cancel` 与参考 `pricing`（用于前端与后端统一校验及费用估算）。
- **8 种体态安全微动预设（`motion_presets`）**：`gentle_blink`、`happy_bounce`、`nod_agree`、`head_shake`、`zoom_shock`、`laugh_shake`、`sleepy_sway`、`custom`；凡 `hand_use != "none"` 的预设均定义 `armless_text` 与 `quadruped_text`，图标均取自本地离线 Phosphor 图标库。
- **视频提示词编译（`compile_video_prompt()`）**：独立于静图编译流程，按选中角色的解剖体态（双足 / 无手臂 / 四足）自动适配动作描述与反向约束；混合体态同框时按子群组分别归因，避免约束自相矛盾，且支持 `strict=True` 严格校验未知角色或预设 ID。

### 2.8 `presets/image_models.json`（云端生图协议目录）

顶层键：`schema_version` (`"2.0"`)、`defaults`（含 `protocol`、`auth_mode`、`key_pool_mode`、`model`、`api_base`）、`protocols`（10 项）、`provider_compat_note`。

- **10 种协议模式**：`auto`、`openai_edits`、`openai_generations`、`openai_chat`、`gemini_native`、`dashscope_image`、`bfl_flux`、`fal_queue`、`comfyui`、`pollinations`。每项声明 `id`、`label`、`endpoint_hint`、`default_api_base`、`default_model`、`default_auth_mode`，部分协议附带 `model_aliases`、`compat_notes` 或 `model_routing_hints`（例如阿里云百炼同步多模态、旧版异步文生图与图像翻译的路由划分）。
- **声明式传输与路由配置（`app/cloud_image_profiles.py`）**：与前端目录解耦，定义不可变的 `ImageWireProfile`（覆盖 10 种协议及硅基流动、火山方舟 / BytePlus Seedream、AiHubMix Doubao、智谱 CogView、QwenCloud 国际版等覆盖配置）与 `DashScopeRouteSpec` 模型族路由表，统一驱动尺寸格式、参考图槽位、异步取消策略与预览拼接规则。

---

## 三、五层编译、参考图路由与防冲突规则

### 3.1 四种参考图路由策略（`reference_strategy`）

| 策略名 | 送入生图模型的参考图顺序 | 触发条件 |
| --- | --- | --- |
| **`solid_white_canvas`** | `[纯白画布, 角色三视图...]` | 用户选择顶层创作类型 `sticker`（纯白表情包）。严格屏蔽任何风格板、风格参考图与场景预设，始终锁定原版哑光软胶质感与纯白 `#FFFFFF` 无影背景。 |
| **`custom_single_canvas`** | `[空白画布, 角色三视图...]` | 用户选择「自定义风格」；或选择了**强实景光照风格**（`LIGHTING_BOARD_DROP_STYLES`：除 `retro_ccd_flash` 外的摄影风格及 `neon_rain_cyber`）或**带强日景底图的绘画风格**（`PAINTING_LIGHTING_BOARD_DROP_STYLES`：`luminous_watercolor`、`impressionist_oil`）且触发了昼夜/天气光线冲突让位；或选择了**纯材质手作风格**（`CRAFT_MATERIAL_BOARD_DROP_STYLES`：`clay_stopmotion`、`needle_felt_craft`）且填写了自由场景描述（剥离带景参考板以防景物串入并加速）。 |
| **`direct_style_embed`** | `[风格参考板, 角色三视图]` | 单角色 + `3:4` 比例 + 无光线冲突 + 用户**显式选中**了 `native_embed: true` 的同风格场景预设且文字未改动。系统自动挑选的场景（3.4）永不走此路线。 |
| **`blank_canvas_first`** | `[空白画布, 角色三视图..., 风格参考板]` | **所有自由编写新场景的默认通用路线**：强锁比例、完全重写背景构图、只迁移风格板笔触质感。 |

> 角色参考图处理：场景画作（除 `solid_white_canvas` 外的全部策略）一律由 `app/backends.py` 的 `_use_single_pose_char_ref()` 判定，先把三视图裁成单个姿态再送入模型（默认取中间斜侧姿态，`FRONT_REF_PREFERRED_CHAR_IDS` 中的角色取正面图），防止把三个视图画成多只角色；纯白表情包仅在横构图、多人或 `PORTRAIT_FRONT_REF_CHAR_IDS` 角色时裁切。

### 3.2 创作类型隔离、防冲突让位与体态协同（`conflicts_resolved`）

1. **`sticker`（纯白表情包）严格隔离**：选中 `sticker` 后，后端与编译器彻底忽略 `style_mode`、`world_id`、`custom_style`、`style_ref_path` 与 `scene_preset_id`（即使 `style_mode="ref"` 且未上传参考图也不会报错），`/api/enhance-prompt` 原样返回输入不做扩写；若用户自由描述中混入地点环境词，编译器会显式追加忽略背景指令并保持 `#FFFFFF` 纯白背景，绝不自动切换回实景模式。已移除旧版 `solid_bg_yielded`、`auto_yield_bg` 与 `force_solid_bg`。
2. **`lighting_yielded`（风格原光线 vs 用户明暗/天气词）**：仅在 `scene`（场景画作）模式下生效。如选中白天高调风格（或暗调古典风格）却输入“深夜”“篝火”“暴雨”（或“白天”“晴天”），系统自动让位风格的 `lighting` 槽位（若为摄影/霓虹类强实景光照风格同步剥离冲突参考板），并附带一次性 **「恢复风格原光线」** 恢复按钮。
3. **`anatomy_action_adapted`（角色体态 vs 手部动作与道具协同）**：当无手（`armless`）或四足（`quadruped`）角色（包括纯非双足组合，以及双足与无手/四足混编同框）遇到手部动作预设、需手道具或自由描述手部动词时，编译器自动选用 `armless_text` / `quadruped_text` 或 `placed_text` 贴合体态表达，防止偷长多余小手或道具悬空，并输出 `anatomy_action_adapted` 提示。对于双足角色同时选定占手动作与占手道具的情况，按单/双手占用自动协调为双臂分工或身前摆放。

### 3.3 历史会话兼容迁移

`app/storage.py` 在加载本地会话时自动将旧版 `solidBg` 无损映射为 `creationType`（`true` → `"sticker"`，`false` → `"scene"`），并将旧版复合 `actionPresetId` 按映射表拆分为独立的 `actionPresetId` + `outfitPresetId`。

### 3.4 空场景自动背景（`resolve_auto_scene()`）

当创作类型为 `scene`、画风来自风格库（`style_mode="world"`）且画面描述为空时，编译器在 `compile_generation_tasks()` 入口按以下顺序决定背景：

1. **显式场景优先**：`scene_preset_id` 指向当前风格自带的场景时，直接使用该场景文字（不算自动）。属于其他风格的场景 ID 视为未选。
2. **按道具/动作推断**：对本风格每个场景打分——装扮道具 `scene_tags` 首个标签命中计 3 分、其余计 1 分；动作 `scene_tags` 首个标签命中计 2 分、其余计 1 分。取最高分场景；同分时招牌场景优先，其次按列表顺序。
3. **风格招牌场景**：全部为 0 分时使用 `styles.json[].default_scene_id`。

自动挑选的场景文字会像用户输入一样经过体态适配等后续层，但：不走 `direct_style_embed`；不触发 `lighting_yielded` 让位提示；结果写入 `CompiledTask.auto_scene`（`id` / `label` / `reason`），由服务端保存到作品的 `autoScene` 字段并在作品详情展示。多人同框与角色套图共用同一个背景。自定义风格与风格参考图模式没有自带场景，空描述时改用简约氛围底（`CUSTOM_MINIMAL_BACKDROP` / `REF_MINIMAL_BACKDROP`：只铺与风格协调的光线、色调、材质与一片简单地面，不画具体场所）。纯白表情包不受影响。

### 3.5 多角色编译与上限

- **单图（`single`）**：编译 1 条单角色任务（可搭配 `genCount` = 1 / 2 / 4 生成多张候选）。
- **角色套图（`batch`）**：为每位选中角色各编译 1 条独立任务（最多 8 位角色），共享同一套风格与场景描述。
- **多人同框（`group`）**：将最多 4 位角色三视图合并进同 1 条任务，并在指令中逐一按 `<imageK>` 锚定身份与防串色约束。

### 3.6 后期配字隔离与配字工作坊接口

生图前预设的 `postCaption` 与后期传入的 `captionStyle` / `captionText` / `captionConfig` 均**绝不传入** `CompileRequest` 或 `app/prompt_compiler.py`，确保送入生图模型的指令与原图 100% 纯净无字；后期配字仅由 `app/captioner.py` 使用本机中文字体在成品原图上清晰绘制，无字原图始终完整保留在 `item["image"]`，带字成图单独保存为 `item["captionedImage"]`。

- **`captionConfig` 归一化结构**：包含 `style`、`text`（最多 6 行 / 160 字）、`subText`（最多 120 字）、`textSpans` / `subTextSpans`（可选局部四属性混排片段数组，最多 24 段，`[{ start, end, scale, color?, font?, bold? }]`，按 Unicode 码点下标对齐，`scale` 钳制 `0.4–2.5`、`color` 为可选 `#RRGGBB` 或空串重置、`font` 为可选 `sans`/`serif`/`kaiti`/`modern` 或空串重置、`bold` 为可选布尔值或 `null`/`""` 重置继承整层 `fontBold`；四数组独立叠加并合并相邻完全一致区间，省略未设可选键；横排基线对齐、竖排中轴对齐，常规/粗体字体分级加载并对宋体/楷体自适应合成加粗，采用先描边后填色两遍绘制并在底框样式下启用高对比自动描边）、`fontFamily`（`sans` / `serif` / `kaiti` / `modern`）、`fontBold`（布尔值，默认 `false`，支持 `Ctrl+B` 整层或选区局部切换）、`fontScale`（0.5–2.0）、`strokeScale`（0.0–2.5，前端滑块 0%–250% 精细调控文字或气泡/爆炸框墨线粗细）、`textDir`（`horizontal` / `vertical`，浮层支持中文从上到下、从右向左竖排及竖排标点自动映射）、`frameMode`（仅主配置，`append` 外扩拼接 / `overlay` 原比例覆盖）、`align`（`left` / `center` / `right`，竖排时对应顶/中/底对齐）、`posX` / `posY`（0.0–1.0 安全区归一化锚点）、`textColor` / `accentColor`（空串或 `#RRGGBB`，前端对应分离独立的文字颜色网格与底框/描边颜色网格，配自研圆角 HSV 自定义调色器：二维 SV 色板、胶囊色相条、HEX 输入与可选屏幕吸管）、`bgOpacity`（0.0–1.0）、`tailDir`（`down-left` / `down-right` / `up-left` / `up-right` / `none`），以及 `extraLayers`（最多 4 项附加文字层，每项同样支持 `textSpans`，与第 1 项共同在前端统一表现为「添加文字」管理的文字 1 / 文字 2…最多 5 条；附加层仅允许 `overlay` 类 5 种样式）。
- **相关后端接口与前端交互约定**：
  - `POST /api/works/{id}/caption`：按完整 `captionConfig` 在单张作品上合成或清空配字，原子更新并删除旧配字文件。
  - `POST /api/works/{id}/caption-preview`：纯内存 `io.BytesIO` 快速渲染预览图（`dataUrl`）与干净底板图（`plateDataUrl`），零磁盘临时文件落盘，并返回相对最终输出画布归一化的各图层包围盒 `boxes`（可拖拽层额外附带紧致裁切的透明精灵 `spriteDataUrl`、`sx`/`sy`/`sw`/`sh` 与安全边距 `mx`/`my`，驱动前端 60fps 真实文字精灵跟手拖拽与松手无缝切换）；选中样式未手填文字时，前端自动回退该样式的占位示例文字参与预览与保存；双句样式使用对称等高输入框（上句/下句、主句/副句、主文/落款）；弹窗右侧采用一屏三段式紧凑检查器（5×2 样式网格、按需弹出的灵感库浮层、单行 `aria-pressed` 字体/对齐/单图标竖排开关工具栏、划词局部字号调节胶囊与标签回显、双列独立文字色/底框色下拉与圆角 HSV 调色浮层，均置于父 `<dialog>` 内避免误关；选 `none` 时自动隐藏外观检查器）。
  - `POST /api/works/batch-caption`：对最多 100 张作品执行事务化批量应用或批量清空；任意一张渲染或写盘失败时清理本批次新生成的全部文件并恢复修改前状态。
  - `POST /api/generate`（可选字段 `postCaption`）：生图完成后在原图上自动渲染初始配字成图；单张重抽（`replace_work_image`）时自动保留完整 `captionConfig` 并在新原图上重新合成。
