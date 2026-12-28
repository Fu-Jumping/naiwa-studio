# Naiwa Studio V2 生图技术架构与多参考引擎设计

> **文档定位**：本文档阐述 Naiwa Studio V2 从“纯文本提示词拼装”升级为**“标准角色三视图强锁定 + 空白画布前置自由构图 + 原创风格板迁移 + 三通道流式引擎”**的架构演进依据、8 GB 显存实测优化策略以及安全边界设计。

---

## 一、核心架构范式转移：为什么必须“参考图强锁”而非“文本硬描述”

在 V1 阶段通过纯文字描述“奶黄色梨形身躯、绿圈眼、米白肚皮”时，即使是高画质文生图模型，也极易生成形态各异的普通卡通青蛙或偏离大众共识的陌生形象。在 V2 架构中，我们确立了以下 4 条核心工程原则：

1. **角色身份由标准纯白三视图强锁定**：仓库内置 8 位「奶家族」成员（大奶蛙、小奶蛙、奶蛋、奶鼠、奶豆、奶狗、奶猫、奶粉）的纯净纯白影棚正面/45°/侧面三视图（`assets/characters/<id>/sheet.png`）。生成时直接输入多图参考模型，提示词只需简短锚定身份与体态护栏，不再冗长堆砌五官长文。
2. **空白画布前置（Blank-Canvas-First）破除构图锁死**：多图参考模型（如 `Qwen-Image-2.1`）默认倾向沿用 `<image1>` 的画幅比例与空间构图。若直接把风景风格板放在 `<image1>`，用户想画“拉面摊”或切换 `16:9` 宽屏时画面容易被锁死在原风景中。V2 默认将目标尺寸空白画布放在 `<image1>`、角色三视图放在 `<image2..N>`、风格参考板放在 `<imageN+1>`，既原生解锁 8 档构图比例，又强制模型按用户描述从零重绘场景，仅继承风格板的笔触、色系与材质。
3. **顶层创作类型彻底分离与两层防冲突让位**：
   - **创作类型隔离层**：顶层区分 `scene`（场景画作）与 `sticker`（纯白表情包）。对话模式在底部工具栏左侧提供折叠下拉切换，工作台模式在右侧参数栏顶部提供双选分段切换。切至 `sticker` 时严格隐藏并屏蔽风格库、自定义画风、参考图、场景预设与提示词扩写，始终锁定原版哑光质感与 `#FFFFFF` 纯白背景（已移除旧版纯白底开关、`auto_yield_bg` 与 `solid_bg_yielded`），仅开放独立的「动作与表情」与「装扮与道具」两项控制；两种类型各自独立记忆画幅比例（`sticker` 默认 `1:1`）与草稿文字。
   - **风格结构互斥层（仅 `scene` 模式）**：风格栏在「风格库（18 套原创风格）/ 自定义画风 / 传参考图」三选一互斥。
   - **语义冲突让位层（仅 `scene` 模式）**：每套原创风格在 `presets/styles.json` 中拆分为 `lighting`（光线）、`palette`（色调）、`texture`（质感）、`composition`（构图）4 个槽位。当用户输入明显冲突的场景地点词（或选中 `45` 个官方环境场景预设之一）或明暗天气词（例如选了白天摄影风格「晴空微风」却写“深夜森林篝火”，或选了「巴洛克明暗」却写“白天日光”）时，系统自动让位冲突槽位——对**部分摄影/霓虹类强实景光照风格**（`LIGHTING_BOARD_DROP_STYLES`：不含 `retro_ccd_flash`）甚至直接剥离冲突参考底图改走 2 图实景布光路线，既避免违和蓝天或霓虹串色又将 8 GB 显存耗时减半；对**纯材质手作风格**（`CRAFT_MATERIAL_BOARD_DROP_STYLES`：`clay_stopmotion`、`needle_felt_craft`），在自由编写新场景时同样剥离带景参考板，改用纯文字材质提示防止摄影棚背景墙或松树蘑菇等景物串入；对其余**绘画/版画类风格**则保留风格板以维持水彩、油画、水墨、像素等核心媒介质感。
4. **解剖体态护栏（Anatomy Guardrails）**：针对无手臂角色（`naidan`、`naidou`）严格约束身体两侧光滑连续、物品平放身前或佩戴头顶，绝不长出额外短手；针对四足角色（`naigou`、`naimao`）约束道具落地、佩戴或自然衔持，避免悬空漂浮。

---

## 二、两条生图通道对比与技术实现

| 通道 ID | 适用人群与硬件 | 底层调用方式 | 核心优势与优化点 |
| --- | --- | --- | --- |
| **`local_qwen`**（本地千问模型） | 8 GB+ NVIDIA 独显（驱动 580+）走 `qil.exe`；4–6 GB 旧 N 卡、旧驱动 N 卡及 AMD / Intel Vulkan 显卡走 `sd-cli.exe` | **经典引擎**：`LocalQwenBackend` 调用 `qil.exe edit` + `--keep-engine` 常驻引擎；**低显存兼容引擎**：`LocalSDCppBackend` 调用 MIT 开源 `stable-diffusion.cpp`（`sd-cli.exe`），锁定 `--offload-to-cpu --vae-tiling --attn-type flash,vae=off --cfg-scale 1.0 --sampling-method euler --max-vram <budget>`（快速模式附带 Turbo 8 步 `sigmas` 调度） | 隐私离线、零单张成本，两套引擎 **100% 共用同一套 `Qwen-Image-2.1` 权重**（`int8_convrot` + `w4a8` + `vae_bf16`）与统一参考图预处理 `_prepare_local_reference_inputs`（`<image1>` 保持全分辨率，辅助参考长边按总图数缩略控制：`2 图 640px、3 图 512px、4 图 448px、5 图及以上 384px`；内置风格参考板裁为非匹配比例色板，缩略上限 `384px`/`320px`；横屏或多人同框时裁取中心 3/4 单姿参考图）；支持取消事件秒级终止进程与分段进度反馈，低显存版启动前自动释放本机 8188 端口占用的显存。 |
| **`cloud_ref`**（云端多图参考） | 轻薄本、Mac 或无独显电脑 | OpenAI 兼容 `POST {base}/images/edits` multipart 多图上传 | 零本地显存门槛、数秒出图；同样自动前置目标比例空白画布确保 `<imageK>` 编号严格对齐；强制校验返回 URL 协议且禁用自动重定向，防止密钥外泄。 |

---

## 三、端到端流式任务数据流

```text
前端创作台（对话 / 工作台双布局 · 单图 / 套图 / 多人同框 · 1/2/4 张）
        │  POST /api/generate
        ▼
[1] app/prompt_compiler.py（五层编译 + 创作类型隔离 + 防冲突四槽让位 + 空白画布路由）
    ├── 读取 presets/{variants,styles,scenes,actions,outfits,params}.json 与自创角色库（8 角色 / 18 风格 / 45 场景 / 12 动作含 none / 17 装扮道具含 none）
    ├── sticker 模式忽略全部风格/场景并直出纯白画布指令；scene 模式检测风格光线与用户昼夜/天气词冲突
    ├── 动作与装扮道具正交拆分，自动按角色体态协调双手占用与无手/四足落地表达
    ├── 决定参考策略：solid_white_canvas / custom_single_canvas / direct_style_embed / blank_canvas_first
    └── 展开单图、套图（按角色拆分）或多人同框（最多 4 位角色共帧）原子任务
        │
        ▼
[2] app/server.py · JobManager（单 GPU 互斥队列 + 逐张流式回报）
    ├── 立即创建任务并返回 202 Accepted（含冲突提示与覆盖动作键）
    ├── 后台单工作线程串行调度 local_qwen（通过 gpu_lock 与自创角色预览互斥防爆显存）
    ├── 每完成 1 张即刻写入本地持久化目录并更新任务快照，前端轮询 /api/jobs/{id} 边出边显
    └── 若取消或首张即失败，自动清理空白版本槽位（discard_empty_run）
        │
        ▼
[3] app/captioner.py & app/storage.py（独立后期配字工作坊 + 本地作品库管理）
    ├── 生图后自动配字：POST /api/generate 携带的 postCaption 仅挂在任务私有字段 _postCaption，绝不进入 prompt_compiler.py；成图落盘后自动把原图留给 image、带字图写入 captionedImage，单张重抽自动沿用完整 captionConfig 重绘
    ├── 内存分层精灵预览：POST /api/works/{id}/caption-preview 经 io.BytesIO 快速编码输出合成图 dataUrl、不含浮层的底板图 plateDataUrl 以及各可拖拽浮层的透明精灵 spriteDataUrl 与归一化坐标/安全边距（sx/sy/sw/sh/mx/my），零磁盘临时文件，支撑前端一屏三段式紧凑检查器（10 套模板含爆炸框、双句对称输入、画幅外扩/覆盖双模式、单图标竖排开关、同块划词局部多字号、改色、加粗与换字体混排（双遍描边填色、常规/粗体分级加载与自适应合成加粗、基线/中轴对齐）、描边 0%–250%、按需灵感库与自研圆角 HSV 调色浮层、统一「添加文字」1..5 与 60fps 真实文字精灵跟手拖拽）
    ├── 事务化批量配字：POST /api/works/batch-caption 一次性批量应用或清空；任一图片渲染或写盘出错时统一清理本批新建文件并完整保留原状态，零脏文件残留
    └── 所有会话、设置与作品原子写入本机隔离数据目录，支持按已配字筛选、收藏、一键复制与去重限额 ZIP 打包导出
```

---

## 四、本地安全与隐私边界设计

1. **回环地址与跨站写操作防护**：服务仅绑定 `127.0.0.1`，所有接口校验 `Host` 头，所有 `POST`/`PUT`/`DELETE` 写接口校验 `Origin` 与 `Sec-Fetch-Site`，并附加 `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: no-referrer`。
2. **媒体访问严格白名单**：`/data/` 静态媒体路由仅放行白名单媒体子目录（`outputs`、`captioned`、`uploads`、`custom_chars`、`tmp`）下的图片与音视频扩展名（`.png`/`.jpg`/`.jpeg`/`.webp`/`.gif`/`.mp4`/`.webm`），彻底封堵读取 `settings.json` 等配置的风险。
3. **密钥防泄露机制**：API Key 仅保存在本机隔离配置或 `.env`，对外返回自动脱敏，错误响应自动清洗密钥原文；当用户在设置中修改 `cloud_api_base` 而未同时传入新密钥时，自动清空原保存密钥并跳过环境变量回退，防止将旧密钥发送到新地址。
4. **本地程序路径、模型目录与上传文件校验**：本地 `qil`/`qil.exe`、`sd-cli`/`sd-cli.exe` 路径与自定义模型权重目录均只允许本机固定硬盘上的绝对路径，拒绝符号链接、目录联接与 UNC 网络共享路径；一键下载 `sd-cli` 压缩包解压时执行路径越界（Zip Slip）防护与字节长度校验；用户上传风格参考图严格限制 15 MB、2500 万像素上限、单边 10000 像素上限及 PNG/JPEG/WEBP 格式校验。
5. **公开资产零元数据残留**：`assets/` 下所有公开 PNG 在入库前均剥离内部生成提示词元数据，并通过 `tests/test_repo_hygiene.py` 自动化校验。

---

## 五、云端视频与动图管线

在静图主链路之外，Naiwa Studio V2 额外提供一套完全解耦、零新增核心 Python 依赖（仍仅需 `Pillow` 与 `requests`）的云端视频与 GIF 创作管线：

- **能力表与提示词编译**：`presets/video_models.json` 驱动 4 大平台 / 44 款在服模型与 8 种体态安全微动预设；`app/prompt_compiler.py` 的 `compile_video_prompt()` 独立按体态改写动作并避免与静图 `compile_generation_tasks()` 耦合。
- **四家云端适配器与安全下载（`app/video_backends.py`）**：覆盖阿里云百炼（`dashscope_wan`，支持 `wan2.7-*`/`wan3.0-*`/`happywan*` 统一 `input.media` 与旧版协议分流）、MiniMax（`minimax_video`，按模型自动路由 H3 V2 与 Hailuo V1）、火山方舟 / BytePlus（`volc_seedance`，支持服务端 `DELETE` 取消）以及 OpenAI `/v1/videos` 兼容接口。远程成片下载强制公网 IP/SSRF 校验、禁 HTTPS→HTTP 降级、限重定向跳数、跨域剥离 `Authorization` 头与 300 MB 体积上限。
- **独立视频后台队列（`VideoJobManager`）与分段流播放**：视频任务在独立工作线程运行，绝不占用本地生图 `gpu_lock`，等待出片期间仍可继续画图；本地 HTTP 服务支持 RFC 9110 `Range` 分段流（`200`/`206`/`416`/`HEAD`），保障前端 `<video>` 流畅拖拽进度条与循环播放。
- **可选按需 LGPL-2.1+ FFmpeg（`app/video_transcoder.py`）**：不随本仓库或 Windows 便携压缩包分发，用户可在设置里按需一键下载至本机数据目录 `tools/ffmpeg/` 或通过 `NAIWA_FFMPEG_PATH` 指定本机二进制（严格执行绝对路径、防 UNC/网络盘/符号链接/目录联接校验与 Windows `CREATE_NO_WINDOW` 无闪烁调用）。安装后支持自动压制 `MP4 + 循环 GIF`、长视频「截取片段转 GIF」、封面提取以及保留原音轨的视频/GIF 逐帧加字；未安装时仍可正常生成、播放和下载 MP4。
