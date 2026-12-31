<div align="center">

<p>
  <img src="assets/hero-banner.png" alt="Naiwa Studio 奶家族电影海报大合影" width="100%" />
</p>

# 🐸 Naiwa Studio · 奶蛙抽象梗图创作工作台

**“别问为什么是黄色的，问就是奶家族全员出动。”**

一只大肚腩黄蛙带着 7 位圆润亲戚冲进你的电脑，离线免费画高清梗图——<br>
不靠玄学写咒语 · 不锁死背景 · 无手奶蛋绝不偷长小手 · 四足奶狗绝不乱长黑鼻头！

**[🌐 产品官网](https://fu-jumping.github.io/naiwa-studio/)** · **[📦 直接下载 Windows 便携包 (v0.1.3)](https://github.com/Fu-Jumping/naiwa-studio/releases/latest)** · [✨ 实拍效果](#-界面与真机出图效果预览) · [🧩 认识 8 位奶家族](#-内置-8-位角色与-18-套原创风格) · [🚀 快速上手](#-快速开始独立桌面窗口--浏览器--打包-exe) · [English](README.en.md)

<p>
  <a href="https://github.com/Fu-Jumping/naiwa-studio/releases/latest"><img src="assets/badges/release.svg" height="24" alt="Release v0.1.3" /></a>
  <a href="https://github.com/Fu-Jumping/naiwa-studio/actions"><img src="assets/badges/ci.svg" height="24" alt="CI Win & Ubuntu" /></a>
  <a href="#-生图引擎配置界面体检--一键安装--env-均可"><img src="assets/badges/gpu-zh.svg" height="24" alt="本地显卡 4GB+ N/AMD/Intel" /></a>
  <a href="#-内置-8-位角色与-18-套原创风格"><img src="assets/badges/presets-zh.svg" height="24" alt="8 角色 18 画风 45 场景" /></a>
  <img src="assets/badges/python.svg" height="24" alt="Python 3.12+" />
  <img src="assets/badges/arch-zh.svg" height="24" alt="零编译 离线图标" />
  <a href="LICENSE"><img src="assets/badges/license.svg" height="24" alt="License AGPL-3.0" /></a>
</p>

</div>

---

### 🤔 为什么专门给「奶家族」做一套工作台？

| 用普通 AI 生图时你经常破防的瞬间 | Naiwa Studio 直接帮你摆平 |
| :--- | :--- |
| 画 10 次奶蛙，长出 10 只画风完全不同的陌生青蛙 | 内置 8 位**纯白标准三视图**强锁形象，次次稳出本尊 |
| 画没手的**奶蛋 / 奶豆**，写句“拿杯奶茶”就偷长两只小爪子 | **解剖体态护栏**自动把“拿着”改写成“身前放着”，绝不多长一根手指 |
| 换了艺术画风参考图，结果背景被焊死在原参考图的风景里 | **空白画布前置**，只借笔触与配色、完全重绘新场景，8 档比例随便切 |
| 让 AI 直接在图里写中文梗词，糊成一团外星咒文 | **生图与后期配字分离**，本地清晰中文字体一键盖章，始终保留无字原图 |

---

## ✨ 界面与真机出图效果预览

### 桌面级本地创作台实拍（支持深色 / 浅色与对话 / 工作台双布局）

> 双击根目录 [`启动NaiwaStudio.bat`](启动NaiwaStudio.bat) 即可启动（已安装桌面组件时自动弹出无边框独立软件窗口，未安装时自动在浏览器中打开），或运行 `python desktop.py` / `python start.py`。支持对话式极简布局与侧边参数工作台一键切换、单次多张（1 / 2 / 4 张）流式出图、角色套图、多人同框、后期配字与 ZIP 批量打包导出。

| 对话布局 · 深色模式（极简创作台 + 左侧竖排版本条） | 工作台布局 · 浅色模式（侧边参数面板 + 4 张候选对比网格） |
| :---: | :---: |
| ![Naiwa Studio 对话布局主界面](assets/ui-preview-main.png) | ![Naiwa Studio 工作台多图对比视图](assets/ui-preview-result.png) |

<p align="center">
  <img src="assets/ui-preview-caption.png" alt="Naiwa Studio 后期配字工作坊界面" width="100%" /><br>
  <sub><b>后期配字工作坊 · 深色模式</b>（10 套模板 + 多图层 60fps 精灵拖拽 + 划词混排实时预览）</sub>
</p>

### 本地 `Qwen-Image-2.1` 多参考实测样例（零锁背景 · 全画风迁移）

> 以下全部样图均由本项目内置的**标准角色三视图**与**原创风格参考板**通过本地 `Qwen-Image-2.1` 实拍生成，未经过人工后期修图：

| 大奶蛙 · 印象派厚涂 | 小奶蛙 · 晴空微风 | 奶蛋 · 羊毛毡手作 |
| :---: | :---: | :---: |
| ![大奶蛙印象派厚涂池塘垂钓](assets/showcase/oil_pond_naiwa.png) | ![小奶蛙晴空微风湖面听歌](assets/showcase/azure_xiaonaiwa.png) | ![奶蛋羊毛毡手作山坡晒太阳](assets/showcase/felt_naidan.png) |
| **大奶蛙 · 浮世绘木刻（自由破背景拉面摊）** | **奶鼠 · 写意水墨** | **大奶蛙 + 奶粉 · 柔雾晨光多人同框** |
| ![大奶蛙浮世绘深夜拉面摊](assets/showcase/ramen_ukiyoe_naiwa.png) | ![奶鼠写意水墨观远山](assets/showcase/shuimo_naishu.png) | ![大奶蛙与奶粉草地野餐多人同框](assets/showcase/picnic_group.png) |
| **小奶蛙 · 写意水墨 × 戴墨镜叉腰** | **奶粉 · 自定义黏土定格 × 裹毛毯打盹** | **大奶蛙 · 孔版复古印 × 咖啡馆喝奶茶** |
| ![小奶蛙写意水墨戴墨镜叉腰](assets/showcase/shuimo_sunglasses_xiaonaiwa.png) | ![奶粉自定义黏土风壁炉打盹](assets/showcase/clay_nap_naifen.png) | ![大奶蛙孔版复古印咖啡馆喝奶茶](assets/showcase/riso_cafe_naiwa.png) |

---

## 🎯 核心特性

- **三视图锁形象**：8 位角色各有一张纯白标准三视图，每次生成都拿它当参考，形象稳定；无手、四足角色另有体态护栏，不会多长手，道具也不会悬空。
- **背景不被锁死**：先铺一张目标比例的空白画布，风格参考只借笔触、配色与材质，8 档比例（`1:1` 到 `21:9`）随意切换。
- **场景画作与纯白表情包彻底分开**：顶层一键切换「场景画作」和「纯白表情包」（对话模式在底部工具栏左侧折叠下拉选择，工作台模式在右侧参数栏顶部双选切换）；纯白表情包模式严格锁定纯白底与原版质感，自动隐藏风格、场景与扩写按钮，只保留「动作与表情」和「装扮与道具」，且两种模式各自记住自己的比例（纯白表情包默认 `1:1`）和草稿文字。
- **画风 × 场景 × 动作 × 装扮自由混搭**：18 套原创画风，每套自带 2–3 个专属场景（共 45 个）；另有 11 种纯动作/表情与 16 种独立装扮/道具（7 项穿戴 + 9 项道具）可跨画风与纯白表情包自由叠加，也支持自由文字画风和上传参考图；不选场景也不写描述时，会先按所选道具或动作挑本画风里最搭的场景（如拿钓竿配水边），挑不到就用该画风的招牌场景，作品详情里会写明用了哪个。
- **多种出图方式**：单次 1 / 2 / 4 张对比、多角色套图、2–4 人同框，还能两步自创「奶xx」新角色入库。
- **配字与生图分开**：10 套梗图模板，最多 5 条文字自由拖放，支持中文竖排、划词改字号/颜色/字体与批量配字；也支持给 MP4 视频与循环 GIF 加字并保留原音轨，文字由本地渲染，不会糊成乱码，并始终保留无字原图。
- **双根存储、防误删与便捷导出**：采用「应用缓存/日志 + 用户作品库」双根隔离并与 13–17 GB 本地模型目录明确区分；可直接在 **「设置 → 存储与目录」** 自定义并安全迁移作品库位置（内置前置体检、保留旧目录备份、切换不丢密钥与引擎配置），支持可选 **`YYYY-MM/` 按月子目录** 整理、安全可读的导出文件名模板、桌面原生 **另存为**、Python 直写磁盘的 **流式 ZIP 打包** 与 **「在文件夹中显示」** 定位作品；删除作品先进入 **7 天软删除回收站**，可随时恢复或二次核验后彻底删除，减少误删付费图片或视频的风险。
- **两条生图路线**：本地 `Qwen-Image-2.1` 完全离线免费（8 GB+ N 卡用经典引擎，4–6 GB 旧 N 卡及 AMD / Intel 显卡用低显存兼容引擎，共用同一套约 13.3 GB 权重）；没有独显也可接入 **10 种云端协议模式**（OpenAI `/images/edits` 与 `/images/generations`、硅基流动、火山方舟 / BytePlus Seedream、智谱 CogView、OpenRouter / 聊天包装出图、Google Gemini 原生与 `/v1beta` 反代、阿里云百炼 / QwenCloud 国际版万相与千问图像、BFL Flux、Fal.ai、远端 ComfyUI 与 Pollinations），并支持统一端点实时预览、只读模型列表同步、多密钥轮换与粘贴导入。详见 [生图引擎配置](#-生图引擎配置界面体检--一键安装--env-均可)。
- **云端视频与动图创作**：支持将任意静图作品一键「转视频」或纯文字创作视频，内置 **4 大平台 / 44 款 2026 年主流在服模型**（阿里云百炼通义万相 16 款、MiniMax 海螺视频 14 款、火山方舟 Seedance 12 款、OpenAI `/v1/videos` 兼容接口 2 款）与 **8 种体态安全微动预设**，覆盖图生视频（`I2V`）、首尾帧（`FL2V`）、多图参考（`R2V`）和文生视频（`T2V`）。**时长全由用户自定**（1–45 秒按所选模型原生范围开放）：短片（默认 `≤ 8` 秒）自动生成 `MP4 + 循环 GIF` 双格式，长片先出带音轨 `MP4` 并在作品详情内提供「截取片段转 GIF」工具；视频任务走独立后台通道，等待出片期间仍可继续画图，并提供**待恢复视频任务面板**（支持查看、重试或放弃未完成的跨会话/切平台记录）与桌面关闭任务退出确认保护；运行依赖保持轻量（`Pillow`、`requests` 及代理/证书/解压组件 `PySocks`、`truststore`、`brotli`、`zstandard`，无重量级 AI 框架）。
- **出问题好排查**：内置自动脱敏的本地运行日志，设置里可一键导出诊断包；有新版本时右下角轻提示，可随时关闭。

---

## 🧩 内置 8 位角色与 18 套原创风格

### 1. 「奶家族」标准三视图角色库（`presets/variants.json`）

| 角色 ID | 名称 | 体态类型 | 核心造型特征 | 默认搭配风格 |
| --- | --- | --- | --- | --- |
| `naiwa` | **大奶蛙** | 双足 | 暖黄圆润大肚腩、浅米白肚皮、绿圈眼、棕褐手脚 | 琥珀夜胶片 |
| `xiaonaiwa` | **小奶蛙** | 双足 | 娇小圆胖比例、无尾短圆四肢、温和微笑 | 晴空微风 |
| `naidan` | **奶蛋** | 无手臂 | 光滑椭圆蛋形团子，无手臂无腿脚 | 羊毛毡手作 |
| `naishu` | **奶鼠** | 双足 | 大圆鼠耳、门牙微笑与卷翘小尾巴 | 写意水墨 |
| `naidou` | **奶豆** | 无手臂 | 圆球状身材配迷你小短脚，无手臂 | 暖绒影棚 |
| `naigou` | **奶狗** | 四足 | 棕色垂耳、棕褐爪尖、浅米白胸肚与上翘暖黄狗尾 | 孔版复古印 |
| `naimao` | **奶猫** | 四足 | 尖猫耳、宽眼距绿圆眼与优雅弯翘长猫尾 | 浮世绘木刻 |
| `naifen` | **奶粉** | 双足 | 柔粉色圆润身躯配深灰手脚与浅粉白肚皮 | 柔雾晨光 |

### 2. 18 套原创艺术风格库（`presets/styles.json`）

| 分类 | 内置风格（ID） | 视觉特色 |
| --- | --- | --- |
| **摄影光影**（6 套） | `晴空微风` (`azure_horizon`)、`琥珀夜胶片` (`amber_noir_film`)、`千禧卡片机` (`retro_ccd_flash`)、`柔雾晨光` (`pastel_mist`)、`钴蓝画廊` (`cobalt_gallery`)、`暖绒影棚` (`biscuit_softbox`) | 覆盖晴空高调风景、夜间冷暖电影胶片、复古 CCD 直闪、柔和晨雾逆光与影棚展示光 |
| **经典绘画**（4 套） | `印象派厚涂` (`impressionist_oil`)、`写意水墨` (`shuimo_ink`)、`澄光水彩` (`luminous_watercolor`)、`巴洛克明暗` (`baroque_chiaroscuro`) | 莫奈式厚涂油画、宋式留白水墨、通透湿画法水彩与伦勃朗式戏剧明暗古典油画 |
| **版画印刷**（4 套） | `浮世绘木刻` (`ukiyoe_woodblock`)、`孔版复古印` (`risograph_zine`)、`蓝晒植物印` (`cyanotype_blueprint`)、`新艺术石版` (`art_nouveau_litho`) | 江户木刻墨线套色、现代 Risograph 网点叠印、普鲁士蓝晒印画与穆夏风装饰石版 |
| **材质与未来**（4 套） | `羊毛毡手作` (`needle_felt_craft`)、`霓虹雨夜` (`neon_rain_cyber`)、`黏土定格` (`clay_stopmotion`)、`像素复古风` (`pixel_16bit`) | 针戳羊毛毡定格、赛博霓虹雨巷、手工黏土微缩舞台与 16-Bit 复古点阵像素 |

---

## 🚀 快速开始（独立桌面窗口 / 浏览器 / 打包 EXE）

> **只想直接开玩？** Windows 用户可直接前往 [GitHub Release `v0.1.3` 下载绿色便携压缩包](https://github.com/Fu-Jumping/naiwa-studio/releases/latest)（已内置双本地引擎、后期配字工作坊，并新增诊断导出与新版本提醒，解压后双击 `NaiwaStudio.exe` 即可打开，免装 Python；若弹出未签名安全提示，点「更多信息 → 仍要运行」）。

### 方式一：原生独立桌面窗口运行（推荐 Windows 用户）

基于轻量桌面外壳 `pywebview`（直接复用 Windows 自带 Edge WebView2 内核），拥有完整的原生无边框圆角标题栏、Windows 10/11 原生贴靠分屏（拖拽至屏幕边缘半屏/四分屏、顶边最大化与 `Win + 方向键`）、双屏分屏高清渲染（`PerMonitorV2`，跨 1080P / 2K / 4K 屏幕拖拽文字依然锐利不发虚）、右上角真窗口控制按钮，关闭窗口自动回收后台服务：

```bash
# 1. 安装桌面版依赖（含 Pillow、requests、PySocks、truststore、brotli、zstandard、pywebview、PyInstaller）
pip install -r requirements-desktop.txt

# 2. 启动独立桌面软件窗口（或直接双击根目录 启动NaiwaStudio.bat；支持 --port 指定端口、--data-dir 指定作品库目录、--debug 开启调试工具）
python desktop.py
```

### 方式二：打包成零门槛 Windows 独立 `.exe` 与绿色便携包（空白电脑开箱即用）

```bash
# 一键生成图标、嵌入 PerMonitorV2 高分屏清单、自动内置开源 qil.exe 与 sd-cli.exe 并产出便携压缩包
python build_desktop.py
```

构建完成后会在 `dist/` 目录生成（已被 `.gitignore` 忽略）：
- `dist/NaiwaStudio/NaiwaStudio.exe`：直接双击打开独立软件窗口，无需安装 Python，支持双屏高清与原生贴靠。
- `dist/NaiwaStudio/qil/qil.exe` 与 `dist/NaiwaStudio/sdcpp/sd-cli.exe`：构建时若本机检测到这两个程序，会自动随便携包分别附带 MIT 开源的经典启动器（约 5.2 MB）和低显存兼容引擎（约 33 MB），并同步写入 `LICENSE`（GNU AGPL-3.0）与 `THIRD_PARTY_LICENSES.txt`（含 `qwen-image-local` 及 `stable-diffusion.cpp` / `ggml` 完整 MIT 授权声明）。如需精简包、显式指定路径或自动下载固定版本第三方程序，可使用 `--no-bundle-qil`、`--no-bundle-sdcpp`、`--qil-path`、`--sdcpp-path`、`--fetch-thirdparty`。可选的精简版 FFmpeg（LGPL-2.1+，用于视频转 GIF、长片截片段与视频加字）不随便携压缩包内置，可在软件设置里按需一键安装。
- **开箱即用**：8 GB+ NVIDIA 独显（驱动 580+）可在 **「配置向导」** 或 **「设置 → 生图引擎」** 中一键安装运行环境与权重；4–6 GB 旧 N 卡或 AMD / Intel 显卡可直接走低显存兼容引擎一键下载共用权重（约 13.3 GB，支持 `hf-mirror` 国内镜像、Turbo 8 步版、实时进度与断点续传，不占 C 盘，全程无需手动装 Python、Git、CUDA 或 ComfyUI）。
- `dist/NaiwaStudio-v<版本>-Windows-Portable.zip`（附同名 `.sha256` 校验码文件）：可直接发给朋友解压即用的绿色便携包，下载后可核对校验码确认文件完整。
- **作品持久化说明**：独立 `.exe` 采用双根隔离布局——固定本机应用状态（`storage.json` 指针、`settings.json`、`webview_cache/`、`logs/`、托管 `tools/ffmpeg/` 与 `tmp/`）保存在 `%LOCALAPPDATA%\NaiwaStudio\`，默认作品库保存在 `%LOCALAPPDATA%\NaiwaStudio\studio_data`（升级替换程序不丢图），且随时可在 **「设置 → 存储与目录」** 中自定义并迁移到其他磁盘。若希望以 U 盘便携模式把数据留在程序旁边，在 `NaiwaStudio.exe` 同级新建空文件 `portable.flag` 即可（应用状态落至 `<程序目录>\studio_local\`，默认作品库落至 `<程序目录>\studio_data\`，且程序目录内的路径在 `storage.json` 中自动保存为相对路径，换盘符依然可用）。

### 方式三：极简浏览器网页模式（跨平台 / 仅需 6 个轻量依赖）

```bash
# 安装核心运行依赖（Pillow, requests, PySocks, truststore, brotli, zstandard）
pip install -r requirements.txt

# 启动本地服务并自动打开默认浏览器（默认 8765 端口）
python start.py

# 常用参数：自定义端口（传 0 自动分配空闲端口）/ 指定作品库目录 / 后台无浏览器启动 / Windows 脚本强制走浏览器模式
python start.py --port 9000
python start.py --port 0
python start.py --data-dir D:\NaiwaStudioData
python start.py --no-browser --port 8765
启动NaiwaStudio.bat --browser
```

### 💾 存储架构、路径优先级与导出整理

- **双根隔离 + 独立本地模型目录**：
  - **作品库目录（「作品库目录」，用户可自定义）**：存放生成原图/视频/动图（`outputs/`）、配字成图与带字视频（`captioned/`）、自创角色（`custom_chars/`、`custom_characters.json`）、上传风格参考图（`uploads/`）以及历史会话、7 天回收站与云视频恢复队列（`sessions.json`、`trash.json`、`cloud_video_jobs.json`）。可直接在 **「设置 → 存储与目录」** 更改位置，内置只读前置体检（硬拦截系统目录、程序/仓库目录、路径重叠、无写权限或空间不足；软提示网盘同步、非空目录、移动/网络盘与超长路径）、支持「迁移现有作品（保留旧目录备份）」「全新开始」「直接打开已有作品库」三种方式，并自动引导干净重启生效。
  - **本地模型目录（「本地模型目录」，独立区分）**：单独存放约 13–17 GB（共用约 13.3 GB）本地 `Qwen-Image-2.1` 权重与运行环境，与作品库目录清晰分离，迁移作品不会搬动大模型。
  - **固定本机应用缓存与日志（应用状态目录）**：固定存放在本机位置（安装版 `%LOCALAPPDATA%\NaiwaStudio\`、便携版 `<程序目录>\studio_local\`、源码运行为开发态默认本地状态目录），集中存放引导指针 `storage.json`、配置与密钥 `settings.json`、`webview_cache/`、`logs/`、按需安装的 `tools/ffmpeg/` 与临时暂存 `tmp/`。切换作品库绝不丢失 API Key 或引擎设置，也不会遭遇 Edge WebView2 缓存文件锁冲突。
- **确定性作品库路径解析优先级**：
  1. 启动参数 `--data-dir <路径>`（`desktop.py` 与 `start.py` 均支持）
  2. 系统环境变量 `NAIWA_DATA_DIR`
  3. `.env` 文件中的 `NAIWA_DATA_DIR`（**严格在解析作品库目录之前加载**，仅扫描程序所在目录的 `.env` 与非便携安装版的 `%LOCALAPPDATA%\NaiwaStudio\.env`，绝不扫描自定义数据目录的上级目录；自动剥离首尾成对引号，相对路径一律锚定程序目录而非当前工作目录）
  4. 应用状态目录中的 `storage.json` 指针（在软件设置中更改目录时自动原子写入；若启动时所指外置盘未连接，拒绝静默新建空库而是弹出恢复引导）
  5. 运行模式默认路径：便携模式（`portable.flag`）为 `<程序目录>\studio_data`；独立安装版为 `%LOCALAPPDATA%\NaiwaStudio\studio_data`；源码运行为开发态默认本地数据目录。
- **导出与目录整理便利功能**：
  - 桌面窗口版支持原生 **「另存为」**、自定义默认导出位置与「每次保存时询问位置」开关，批量打包 ZIP 由后端直接 **流式写入磁盘**（`naiwa-pack-YYYYMMDD-HHMMSS.zip`，免除前端 Blob 内存暴涨与超时）；
  - 桌面端作品卡片、舞台顶栏与详情灯箱提供 **「在文件夹中显示」** 一键定位文件，桌面版与本机浏览器模式均支持在设置页一键打开作品库 / 模型 / 日志 / 导出目录；
  - 支持在设置中将新生成的 `outputs/` 与 `captioned/` 切换为 **`YYYY-MM/` 按月子目录** 组织，并配置 **安全可读的导出文件名模板**（如 `naiwa_{id}`、`{date}_{char}_{id}`、`{date}_{char}_{style}_{title}_{id}` 或白名单自定义占位符 `{date}` `{time}` `{char}` `{style}` `{title}` `{caption}` `{id}`，自动保留真实扩展名、区分 `-orig`/`-cap` 并清洗 Windows 非法字符与保留设备名）。

更多详细步骤、首次引导配置、迁移作品库与故障排查，请参阅 [零基础快速上手指南](docs/guides/quickstart.md)。

---

## ⚙️ 生图引擎配置（界面体检 / 一键安装 / `.env` 均可）

你可以直接在 **「配置向导」** 或 **「设置 → 生图引擎」** 中可视化完成全部配置：
- **本地模型（经典引擎 + 低显存兼容引擎）**：
  - 在 **「本地引擎设置 → 运行引擎」** 中可选 **「自动推荐 / 经典引擎 / 低显存兼容」**，顶层仍保持简洁的双通道入口。
  - **经典引擎（`qil.exe`）**：自动运行 `qil doctor` 逐项核对 7 个运行组件与模型权重、检测 NVIDIA 显卡显存/驱动版本（需 580+）与硬盘剩余空间；支持一键将运行环境与权重安装到非 C 盘目录。
  - **低显存兼容引擎（`sd-cli.exe`）**：自动识别 AMD / Intel Vulkan 显卡、4–6 GB 或旧驱动 N 卡以及系统内存容量，支持手动指定或自动复用经典引擎的模型目录、手动调节显存上限（自动估算 / 3.5 / 4 / 5 / 6 / 8 GB），并提供纯 Python 断点续传一键安装（约 13.3 GB，支持 `hf-mirror` 国内镜像，不占 C 盘，免装 Python/CUDA/ComfyUI）。
- **云端接口**：内置 **10 种协议模式**（自动识别、OpenAI 多图编辑与通用文生图、硅基流动、火山方舟 / BytePlus Seedream、智谱 CogView、OpenRouter / 聊天包装出图、Google Gemini 原生与 `/v1beta` 反代、阿里云百炼 / QwenCloud 国际版新旧图像接口、BFL Flux、Fal.ai、远端 ComfyUI、Pollinations），支持粘贴导入（cURL / `.env` / JSON）、统一端点实时预览（含复制与恢复默认）、只读拉取模型列表、多密钥轮换池以及零费用 **「测试云端连通」** 按钮（校验接口地址、模型可用性与 API Key 有效性；`Pollinations` 等免密配置可直接测试）。
- **云端视频接口与可选 FFmpeg**：在 **「设置 → 生图引擎 → 视频接口配置」** 可选择阿里云百炼、MiniMax、火山方舟或 OpenAI 兼容视频接口与具体模型，内置统一端点预览、零费用测试视频连通按钮（使用 `happywan`、`happywan-prime` 或 `wan3.0-video` 时按提示填入百炼工作空间专属域名）以及待恢复视频任务管理入口；同时支持按需一键安装精简版 LGPL-2.1+ FFmpeg（用于转 GIF、长片截片段与视频加字，未安装时仍可正常生成并播放 MP4）。
- **`.env` 预设**：也可将 [`.env.example`](.env.example) 复制为 `.env` 进行预设（完整可选变量含 `NAIWA_SDCPP_BACKEND`、`NAIWA_DISABLE_UPDATE_CHECK`，以及 `NAIWA_CF_ACCESS_CLIENT_ID`、`NAIWA_CF_ACCESS_CLIENT_SECRET`、`NAIWA_CF_ACCESS_ALLOWED_ORIGINS`——这三个 Cloudflare Access 变量当前仅用于下载生成结果媒体文件，且必须同时配置 `NAIWA_CF_ACCESS_ALLOWED_ORIGINS` 允许名单，留空不会向任何域名发送）：

```env
# 路线一：本地 Qwen-Image-2.1 经典引擎（推荐 8 GB+ NVIDIA 显卡，驱动 580+）
NAIWA_QIL_PATH=C:\path\to\qil.exe
# 可选：低显存兼容引擎 sd-cli.exe、共用模型权重目录与计算后端（4-6 GB 旧 N 卡 / AMD / Intel）
NAIWA_SDCPP_PATH=C:\path\to\sdcpp\sd-cli.exe
NAIWA_SDCPP_MODELS_DIR=D:\qwen-image-local\models
NAIWA_SDCPP_BACKEND=
# 可选：用于环境体检探测本机 ComfyUI 是否在线
NAIWA_LOCAL_ENDPOINT=http://127.0.0.1:8188

# 路线二：云端多协议生图接口（支持 10 种协议、多密钥池与多种鉴权方式）
NAIWA_CLOUD_API_BASE=https://api.openai.com/v1
NAIWA_CLOUD_API_KEY=你的密钥（仅保存在本机，严禁提交到仓库）
NAIWA_CLOUD_MODEL=gpt-image-1

# 路线三：云端视频 / 动图生成接口（阿里云百炼 / MiniMax / 火山方舟 / OpenAI 兼容）
NAIWA_VIDEO_PROVIDER=dashscope_wan
NAIWA_VIDEO_API_BASE=
NAIWA_VIDEO_API_KEY=你的视频密钥（仅保存在本机，严禁提交到仓库）
NAIWA_VIDEO_MODEL=
# 可选：本机 FFmpeg 可执行文件绝对路径（留空自动探测）
NAIWA_FFMPEG_PATH=

# 可选运行参数：接管作品库目录（优先于设置中的 storage.json，普通用户建议直接在设置中更改）/ 监听端口 / 关闭更新检查
NAIWA_DATA_DIR=D:\NaiwaStudio\studio_data
NAIWA_PORT=8765
NAIWA_DISABLE_UPDATE_CHECK=
```

两条路线的技术架构、8 GB 显存多图加速策略与空白画布前置机制详解，请参阅 [生图技术架构与多参考引擎设计](docs/architecture/image-generation-design.md)；V2 预设字段与配字接口规格请参阅 [预设数据结构与五层编译规范](docs/specs/preset-and-prompt-spec.md)。

---

## 📁 目录结构一览

```text
nawa/
├── desktop.py                   # 原生无边框桌面窗口入口（pywebview + 真窗口控制、另存为/流式 ZIP/定位作品与干净重启桥接）
├── build_desktop.py             # Windows 独立 .exe 与绿色便携压缩包一键打包脚本
├── start.py                     # 浏览器/后台服务启动入口（含零依赖多编码 .env 加载、--data-dir 与单实例锁）
├── 启动NaiwaStudio.bat          # Windows 双击启动脚本（自动优先独立窗口，支持 --browser）
├── requirements.txt             # 核心轻量依赖（Pillow, requests, PySocks, truststore, brotli, zstandard）
├── requirements-desktop.txt     # 桌面窗口与打包依赖（含 pywebview, PyInstaller）
├── .env.example                 # 引擎配置模板（不含任何敏感信息）
├── presets/                     # V2 预设配置（schema_version: 2.0，共 8 个 JSON）
│   ├── variants.json            # 8 位标准角色与解剖护栏
│   ├── styles.json              # 18 套原创四槽位艺术风格
│   ├── scenes.json              # 随风格联动的 45 个风格专属纯环境场景预设（另含 free 共 46 项）
│   ├── actions.json             # 11 项独立纯动作与表情预设（另含 none 共 12 项）
│   ├── outfits.json             # 16 项独立装扮与道具预设（7 穿戴 + 9 道具，另含 none 共 17 项）
│   ├── params.json              # 创作类型（场景画作/纯白表情包）、8 档比例、1/2/4 数量、画质、配字与通道配置
│   ├── image_models.json        # 10 种云端生图协议模式、默认参数与厂商路由提示
│   └── video_models.json        # 4 家云端视频平台、44 款在服视频模型能力表与 8 种微动预设
├── app/                         # V2 后端与零构建桌面级前端
│   ├── naiwa_desktop.manifest   # Windows PerMonitorV2 分屏高清与长路径应用清单
│   ├── win_native_frame.py      # Windows 原生无边框 Aero Snap 贴靠与跨屏 DPI 钩子
│   ├── fs_utils.py              # Windows 锁冲突重试替换/删除、跨盘原子移动、目录可写探针与短路径辅助
│   ├── runtime_paths.py         # 双根路径解析（应用状态根 + 作品库根）、storage.json 指针、跨进程单实例锁与安全导出命名
│   ├── server.py                # 本地 HTTP 服务、作品库体检/迁移、一键安装、模型列表/端点预览、回收站、视频恢复队列与 Range 流播放
│   ├── prompt_compiler.py       # 五层自由编译器、防冲突四槽让位与空白画布路由
│   ├── cloud_http.py            # 安全联网基础栈（代理/PAC/系统证书/SSRF 防护/敏感头剥离/统一端点预览）
│   ├── cloud_image_profiles.py  # 声明式云端生图协议配置表、百炼路由表、参考图缓存与密钥冷却池
│   ├── cloud_import.py          # cURL / .env / JSON 导入解析与安全清洗
│   ├── cloud_media.py           # 远程媒体安全下载（防跨源泄漏与重定向降级）
│   ├── cloud_parsers.py         # 多协议响应解析与容错提取
│   ├── process_registry.py      # 后台子进程与转码任务登记表（支撑取消与桌面退出确认）
│   ├── backends.py              # 本地千问（qil.exe 经典 + sd-cli.exe 低显存兼容）/ 云端多协议生图 / 演示引擎
│   ├── video_backends.py        # 云端视频四家适配器、安全下载、费用估算与连通测试
│   ├── video_transcoder.py      # 可选 FFmpeg 检测、MP4/GIF 转码、HLS 安全拉取与视频加字
│   ├── captioner.py             # 本地 Pillow 10 套模板、多条文字层与纯内存预览后期配字引擎
│   ├── logging_setup.py         # 滚动本地日志、密钥脱敏过滤与线程异常记录
│   ├── update_check.py          # GitHub 新版本检查（6 小时缓存、可关闭）
│   ├── setup_manager.py         # 多品牌显卡与内存识别、qil/sd.cpp 体检、只读模型列表、云端测通与断点续传安装器
│   ├── storage.py               # 双根原子持久化存储、按月子目录分配、7 天软删除回收站、安全传图校验与流式 ZIP 打包
│   ├── presets_loader.py        # 预设加载与索引器
│   └── web/                     # 零编译原生前端（index.html + js/ 11 模块 + css/ 9 模块 + 离线图标库）
├── assets/                      # 受版本控制的 8 角色三视图、18 风格板、应用图标、实拍样图与界面截图
├── site/                        # 中英双语 GitHub Pages 静态产品官网源码（HTML / CSS / JS）
├── docs/                        # 中文架构设计、预设规范与快速上手指南
├── tools/                       # 静态官网构建脚本（build_site.py）与 24 例固定种子提示词快照/出图对照工具（visual_regression/）
├── tests/                       # 自动化校验（仓规边界、编译器、快照 fixtures/、云端多协议/视频回归、日志诊断、更新检查、桌面打包、浏览器全流程）
├── .agents/skills/nawa-collab/  # 项目协作规范 Skill
├── CHANGELOG.md
├── CODE_OF_CONDUCT.md
├── CONTRIBUTING.md
├── COMMIT_CONVENTION.md
├── THIRD_PARTY_LICENSES.txt
└── LICENSE
```

> 说明：运行时生成作品、用户本地设置、历史会话与调研资料均保存在受 `.gitignore` 严格忽略的本机隔离目录中，不会污染代码仓库。

---

## 🤝 开源协作与验证

欢迎贡献新角色、新艺术风格或交互优化！提交前请阅读 [贡献指南](CONTRIBUTING.md)、[行为准则](CODE_OF_CONDUCT.md)、[提交信息规范](COMMIT_CONVENTION.md) 与 [项目协作 Skill](.agents/skills/nawa-collab/SKILL.md)，并在根目录运行全量自动化验证：

```bash
python -m unittest discover -s tests -v

# 仅在有意修改提示词编译输出后，更新提示词快照基准
# PowerShell: $env:NAIWA_UPDATE_SNAPSHOT="1"; python -m unittest tests.test_prompt_snapshot; Remove-Item Env:NAIWA_UPDATE_SNAPSHOT

# 出图对照组（默认输出到本机忽略目录，生成前后对比网页）
python tools/visual_regression/run.py --dry-run
python tools/visual_regression/run.py --limit 1
```

---

## 📄 开源协议与非商业声明

- 本项目代码、原创配置与原创风格参考板以 [GNU AGPL-3.0](LICENSE) 开源。
- 第三方内置/随包组件（`Phosphor Icons` 图标库，以及打包时可选附带的 `qil.exe` 与 `stable-diffusion.cpp` / `ggml`）均遵循 **MIT License**；Windows 独立便携包内同时附带运行所需的 Python 依赖（如 `requests` Apache-2.0、`pywebview` BSD-3-Clause、`Pillow` MIT-CMU、`PySocks` BSD-3-Clause、`truststore` MIT、`brotli` MIT、`zstandard` BSD-3-Clause、`PyInstaller` GPLv2+ 引导程序豁免条款等），完整版本与版权声明见 [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt)。
- 用户按需下载的 `Qwen-Image-2.1` 模型权重不随仓库分发，其使用遵循 **Alibaba Qwen Research License（非商业研究授权）**。
- 用户按需下载的可选 **FFmpeg**（`BtbN/FFmpeg-Builds` 精简 LGPL 构建版）遵循 **GNU LGPL-2.1+**，不随本仓库或 Windows 便携包分发；用户自行配置的云端视频接口（阿里云百炼、MiniMax、火山方舟、OpenAI 兼容接口）属于第三方服务，受各平台各自使用条款约束。
- **非商业二次创作声明**：本项目仅用于开源技术研究与个人非商业娱乐表情包创作，请勿用于商标抢注、未经授权的商业授权或商业盈利运营。
