<div align="center">

<p>
  <img src="assets/hero-banner.png" alt="Naiwa Studio 奶家族电影海报大合影" width="100%" />
</p>

# 🐸 Naiwa Studio · 奶蛙抽象梗图创作工作台

**“别问为什么是黄色的，问就是奶家族全员出动。”**

一只大肚腩黄蛙带着 7 位圆润亲戚冲进你的电脑，离线免费画高清梗图——<br>
不靠玄学写咒语 · 不锁死背景 · 无手奶蛋绝不偷长小手 · 四足奶狗绝不乱长黑鼻头！

**[📦 直接下载 Windows 便携包 (v0.1.2)](https://github.com/Fu-Jumping/naiwa-studio/releases/latest)** · [✨ 实拍效果](#-界面与真机出图效果预览) · [🧩 认识 8 位奶家族](#-内置-8-位角色与-18-套原创风格) · [🚀 快速上手](#-快速开始独立桌面窗口--浏览器--打包-exe) · [English](README.en.md)

<p>
  <a href="https://github.com/Fu-Jumping/naiwa-studio/releases/latest"><img src="assets/badges/release.svg" height="24" alt="Release v0.1.2" /></a>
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

## 🎯 核心特性（为什么上手简单且出图稳）

- **参考图强锁形象，告别「靠堆词猜形状」**：项目内置 **8 位「奶家族」成员的标准纯白影棚三视图**（`assets/characters/<id>/sheet.png`），每次生成直接把三视图送入多图参考通道锁定外貌、肤色与比例，配合角色解剖护栏（防止无手角色长出手臂、防止四足角色道具悬空）。
- **空白画布前置机制，彻底解除背景锁死**：将目标比例空白画布放在参考图首位（`<image1>`），原生解锁 **8 种构图比例**（`1:1`、`3:4`、`4:3`、`2:3`、`3:2`、`9:16`、`16:9`、`21:9`），并且让任意艺术风格参考板只迁移笔触、色彩与材质，绝不把背景构图锁死在原参考图场景里。
- **风格专属场景 + 平行独立「动作预设」三轴混搭**：
  - **18 套原创风格与 45 个专属纯环境场景（另含“自由描述”默认项，共 46 项）**：每套画风各自配套 2–3 个纯环境专属场景（如写意水墨的青松云海/江南拱桥/竹林小院、浮世绘的深夜拉面摊/海浪礁石/露天温泉、澄光水彩的阳光湖畔/露天咖啡座/玻璃花房、黏土定格的蘑菇林地/迷你面包铺/篝火营地等），切换画风时场景列表自动联动；同时也支持自由文字画风与上传参考图。
  - **19 项独立动作与装扮预设（另含“自由动作”默认项，共 20 项）**：与画风和场景完全独立，只控制角色姿态、穿搭与手持物品（如戴墨镜叉腰、捧热饮发呆、戴耳机听歌、撑透明雨伞、抱礼盒微笑、捂脸叹气、竖大拇指眨眼、戏剧性单手指认、拿放大镜查案、戴竹蜻蜓帽放空、戴厨师帽颠锅等），可任意跨画风混搭并自动受无手/四足体态护栏保护。
- **单图、套图、多人同框与单次多张全打通**：
  - **单图 / 多张对比**：一次出 `1`、`2` 或 `4` 张候选方案，支持「全部对比网格」与「聚焦大图 + 胶片条」两种查看视图，边出边显、支持单张重抽。
  - **角色套图**：勾选多位角色，一键按统一画风与场景批量出图。
  - **多人同框**：支持 2–4 位角色同框自然互动并防止角色间串色。
  - **自创「奶xx」两步入库**：先基于现有体态蓝本生成专属纯白三视图预览，确认满意后再保存入角色库随时调用。
- **后期配字与生图彻底分离（配字工作坊）**：内置 **10 套梗图模板**（无配字、红底白字、顶部描边、电影字幕、上下双梗字、漫画气泡、底部白条、电影黑边、拍立得留白、爆炸框），右侧采用**一屏三段式紧凑检查器**（5×2 样式网格、双句对称输入框、单行字体/对齐/单图标竖排开关工具栏、双列独立文字色/底框色下拉与**自研圆角自定义调色器**——含二维饱和度/明度画布、胶囊色相条、HEX 输入与可选屏幕吸管，字号/描边 0%–250%/透明度滑块与九宫格并排，底部白条/电影黑边/拍立得支持「外扩拼接 / 原比例覆盖」双画幅模式，选「无配字」自动隐藏无效控件）；支持**同块划词局部多字号、单独改色与加粗/换字体混排**（四属性独立叠加、支持 `Ctrl+B` 加粗，常规/粗体字体分级加载并对宋体/楷体自适应合成加粗，横排基线对齐、竖排中轴对齐、先描边后填色不压字，带色点片段回显标签与增删自动偏移对齐）、**浮层模板中文竖排**（从上到下、从右向左 + 竖排标点自动适配）、**选中样式即显示占位文字预览**（无需先打字，直接输入即可替换），支持 **「随机一句」** 与按需弹出的**分场景灵感库浮层**；拖动时以**真实文字精灵 60fps 实时跟手**且画面**无角标与常驻框线遮挡**（仅悬停、拖动或键盘聚焦时浮现细线）；统一通过 **「添加文字」** 管理最多 **5 条**独立文字（文字 1 / 文字 2…，可任意组合对话气泡、爆炸框与字幕），内置**实时零落盘预览**、**生图前自动配字**、**同组/多选批量配字**与**一键复制成图**，全程不进入生图提示词、杜绝 AI 写字乱码，且始终完整保留无字原图。
- **作品库与完整本地管理**：所有生成记录与收藏持久化保存在本机隔离目录，支持按角色/类型/关键词筛选、收藏管理、批量收藏、批量删除与一键导出 ZIP 压缩包。
- **运行日志、诊断导出与版本更新提醒**：内置滚动本地运行日志（自动脱敏密钥与请求凭证），可在「设置 → 存储与向导」一键导出脱敏诊断压缩包；启动后按需在右下角轻提示 GitHub 官方新版本（可在「设置 → 通用」关闭或忽略单版本）。
- **双通道生图引擎自由切换**：
  - **本地模型（`Qwen-Image-2.1`）**：完全离线、零额外费用，内置两种本地运行引擎（可在「设置 → 生图引擎 → 本地引擎设置」切换，默认按硬件自动推荐）：
    - **经典引擎（`qil.exe`）**：推荐 8 GB 及以上 NVIDIA 独立显卡（驱动 580+），通过本地常驻引擎获得最快出图速度。
    - **低显存兼容引擎（`sd-cli.exe`，基于 MIT 开源 `stable-diffusion.cpp`）**：面向 4–6 GB 显存旧 N 卡（或旧驱动 N 卡）以及 AMD / Intel Vulkan 显卡，无需安装 Python、CUDA 或 ComfyUI，自动按显存上限与系统内存协同运行（建议 ≥ 16 GB 内存），与经典引擎 100% 共用同一套 `Qwen-Image-2.1` 权重（`int8_convrot` + `w4a8` + `vae_bf16`，约 13.3 GB）。
    - 说明：纯 CPU 或无独立/兼容显卡轻薄本推荐使用云端接口；当前 Windows 提供完整一键下载与桌面打包体验，macOS / Linux 可使用浏览器模式并手动指定 `sd-cli` 或接入云端接口。
  - **云端接口（Cloud API）**：兼容 OpenAI `/images/edits` 多图参考接口，无独显轻薄本也能快速出图。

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

> **只想直接开玩？** Windows 用户可直接前往 [GitHub Release `v0.1.2` 下载绿色便携压缩包](https://github.com/Fu-Jumping/naiwa-studio/releases/latest)（已内置双本地引擎、后期配字工作坊，并新增诊断导出与新版本提醒，解压后双击 `NaiwaStudio.exe` 即可打开，免装 Python；若弹出未签名安全提示，点「更多信息 → 仍要运行」）。

### 方式一：原生独立桌面窗口运行（推荐 Windows 用户）

基于轻量桌面外壳 `pywebview`（直接复用 Windows 自带 Edge WebView2 内核），拥有完整的原生无边框圆角标题栏、Windows 10/11 原生贴靠分屏（拖拽至屏幕边缘半屏/四分屏、顶边最大化与 `Win + 方向键`）、双屏分屏高清渲染（`PerMonitorV2`，跨 1080P / 2K / 4K 屏幕拖拽文字依然锐利不发虚）、右上角真窗口控制按钮，关闭窗口自动回收后台服务：

```bash
# 1. 安装桌面版依赖（含 Pillow、requests、pywebview、PyInstaller）
pip install -r requirements-desktop.txt

# 2. 启动独立桌面软件窗口（或直接双击根目录 启动NaiwaStudio.bat；支持 --port 指定端口、--debug 开启调试工具）
python desktop.py
```

### 方式二：打包成零门槛 Windows 独立 `.exe` 与绿色便携包（空白电脑开箱即用）

```bash
# 一键生成图标、嵌入 PerMonitorV2 高分屏清单、自动内置开源 qil.exe 与 sd-cli.exe 并产出便携压缩包
python build_desktop.py
```

构建完成后会在 `dist/` 目录生成（已被 `.gitignore` 忽略）：
- `dist/NaiwaStudio/NaiwaStudio.exe`：直接双击打开独立软件窗口，无需安装 Python，支持双屏高清与原生贴靠。
- `dist/NaiwaStudio/qil/qil.exe` 与 `dist/NaiwaStudio/sdcpp/sd-cli.exe`：构建时若本机检测到这两个程序，会自动随便携包分别附带 MIT 开源的经典启动器（约 5.2 MB）和低显存兼容引擎（约 33 MB），并同步写入 `LICENSE`（GNU AGPL-3.0）与 `THIRD_PARTY_LICENSES.txt`（含 `qwen-image-local` 及 `stable-diffusion.cpp` / `ggml` 完整 MIT 授权声明）。如需精简包、显式指定路径或自动下载固定版本第三方程序，可使用 `--no-bundle-qil`、`--no-bundle-sdcpp`、`--qil-path`、`--sdcpp-path`、`--fetch-thirdparty`。
- **开箱即用**：8 GB+ NVIDIA 独显（驱动 580+）可在 **「配置向导」** 或 **「设置 → 生图引擎」** 中一键安装运行环境与权重；4–6 GB 旧 N 卡或 AMD / Intel 显卡可直接走低显存兼容引擎一键下载共用权重（约 13.3 GB，支持 `hf-mirror` 国内镜像、Turbo 8 步版、实时进度与断点续传，不占 C 盘，全程无需手动装 Python、Git、CUDA 或 ComfyUI）。
- `dist/NaiwaStudio-v<版本>-Windows-Portable.zip`（附同名 `.sha256` 校验码文件）：可直接发给朋友解压即用的绿色便携包，下载后可核对校验码确认文件完整。
- **作品持久化说明**：独立 `.exe` 默认将作品、收藏与设置保存在 `%LOCALAPPDATA%\NaiwaStudio\studio_data`（升级替换程序不丢图）；若希望以 U 盘绿色模式保存在程序旁边，在 `NaiwaStudio.exe` 同级新建一个空文件 `portable.flag` 即可。

### 方式三：极简浏览器网页模式（跨平台 / 仅需 2 个轻量依赖）

```bash
# 仅安装核心依赖（Pillow, requests）
pip install -r requirements.txt

# 启动本地服务并自动打开默认浏览器（默认 8765 端口）
python start.py

# 常用参数：自定义端口（传 0 自动分配空闲端口）/ 后台无浏览器启动 / Windows 脚本强制走浏览器模式
python start.py --port 9000
python start.py --port 0
python start.py --no-browser --port 8765
启动NaiwaStudio.bat --browser
```

更多详细步骤、首次引导配置与故障排查，请参阅 [零基础快速上手指南](docs/guides/quickstart.md)。

---

## ⚙️ 生图引擎配置（界面体检 / 一键安装 / `.env` 均可）

你可以直接在 **「配置向导」** 或 **「设置 → 生图引擎」** 中可视化完成全部配置：
- **本地模型（经典引擎 + 低显存兼容引擎）**：
  - 在 **「本地引擎设置 → 运行引擎」** 中可选 **「自动推荐 / 经典引擎 / 低显存兼容」**，顶层仍保持简洁的三通道入口。
  - **经典引擎（`qil.exe`）**：自动运行 `qil doctor` 逐项核对 7 个运行组件与模型权重、检测 NVIDIA 显卡显存/驱动版本（需 580+）与硬盘剩余空间；支持一键将运行环境与权重安装到非 C 盘目录。
  - **低显存兼容引擎（`sd-cli.exe`）**：自动识别 AMD / Intel Vulkan 显卡、4–6 GB 或旧驱动 N 卡以及系统内存容量，支持手动指定或自动复用经典引擎的模型目录、手动调节显存上限（自动估算 / 3.5 / 4 / 5 / 6 / 8 GB），并提供纯 Python 断点续传一键安装（约 13.3 GB，支持 `hf-mirror` 国内镜像，不占 C 盘，免装 Python/CUDA/ComfyUI）。
- **云端接口**：内置 **「测试云端连通」** 按钮，零费用验证接口地址、模型可用性与 API Key 有效性。
- **`.env` 预设**：也可将 [`.env.example`](.env.example) 复制为 `.env` 进行预设：

```env
# 路线一：本地 Qwen-Image-2.1 经典引擎（推荐 8 GB+ NVIDIA 显卡，驱动 580+）
NAIWA_QIL_PATH=C:\path\to\qil.exe
# 可选：低显存兼容引擎 sd-cli.exe 与共用模型权重目录（4-6 GB 旧 N 卡 / AMD / Intel）
NAIWA_SDCPP_PATH=C:\path\to\sdcpp\sd-cli.exe
NAIWA_SDCPP_MODELS_DIR=D:\qwen-image-local\models
# 可选：用于环境体检探测本机 ComfyUI 是否在线
NAIWA_LOCAL_ENDPOINT=http://127.0.0.1:8188

# 路线二：云端多图参考接口（兼容 OpenAI /images/edits，无显卡电脑首选）
NAIWA_CLOUD_API_BASE=https://api.openai.com/v1
NAIWA_CLOUD_API_KEY=你的密钥（仅保存在本机，严禁提交到仓库）
NAIWA_CLOUD_MODEL=gpt-image-1

# 可选运行参数：自定义作品数据目录 / 启动脚本默认监听端口
NAIWA_DATA_DIR=D:\NaiwaStudio\studio_data
NAIWA_PORT=8765
```

两条路线的技术架构、8 GB 显存多图加速策略与空白画布前置机制详解，请参阅 [生图技术架构与多参考引擎设计](docs/architecture/image-generation-design.md)；V2 预设字段与配字接口规格请参阅 [预设数据结构与五层编译规范](docs/specs/preset-and-prompt-spec.md)。

---

## 📁 目录结构一览

```text
nawa/
├── desktop.py                   # 原生无边框桌面窗口入口（pywebview + 真窗口控制桥接）
├── build_desktop.py             # Windows 独立 .exe 与绿色便携压缩包一键打包脚本
├── start.py                     # 浏览器/后台服务启动入口（含零依赖 .env 加载）
├── 启动NaiwaStudio.bat          # Windows 双击启动脚本（自动优先独立窗口，支持 --browser）
├── requirements.txt             # 核心极简依赖（Pillow, requests）
├── requirements-desktop.txt     # 桌面窗口与打包依赖（含 pywebview, PyInstaller）
├── .env.example                 # 引擎配置模板（不含任何敏感信息）
├── presets/                     # V2 预设配置（schema_version: 2.0）
│   ├── variants.json            # 8 位标准角色与解剖护栏
│   ├── styles.json              # 18 套原创四槽位艺术风格
│   ├── scenes.json              # 随风格联动的 45 个风格专属纯环境场景预设（另含 free 共 46 项）
│   ├── actions.json             # 与画风/场景完全独立的 19 项动作与装扮预设（另含 none 共 20 项）
│   └── params.json              # 8 档比例、1/2/4 数量、画质、配字与通道配置
├── app/                         # V2 后端与零构建桌面级前端
│   ├── naiwa_desktop.manifest   # Windows PerMonitorV2 分屏高清与长路径应用清单
│   ├── win_native_frame.py      # Windows 原生无边框 Aero Snap 贴靠与跨屏 DPI 钩子
│   ├── runtime_paths.py         # 源码 / 独立 EXE 路径与持久化数据目录分离器
│   ├── server.py                # 本地 HTTP 服务、一键安装管理与流式多图任务队列
│   ├── prompt_compiler.py       # 五层自由编译器、防冲突四槽让位与空白画布路由
│   ├── backends.py              # 本地千问（qil.exe 经典 + sd-cli.exe 低显存兼容）/ 云端多图 / 演示引擎
│   ├── captioner.py             # 本地 Pillow 10 套模板、多条文字层与纯内存预览后期配字引擎
│   ├── logging_setup.py         # 滚动本地日志、密钥脱敏过滤与线程异常记录
│   ├── update_check.py          # GitHub 新版本检查（6 小时缓存、可关闭）
│   ├── setup_manager.py         # 多品牌显卡与内存识别、qil/sd.cpp 体检、云端测通与断点续传安装器
│   ├── storage.py               # 原子持久化存储、安全传图校验与 ZIP 打包
│   ├── presets_loader.py        # 预设加载与索引器
│   └── web/                     # 零编译原生前端（index.html + js/ 11 模块 + css/ 9 模块 + 离线图标库）
├── assets/                      # 受版本控制的 8 角色三视图、18 风格板、应用图标、实拍样图与界面截图
├── docs/                        # 中文架构设计、预设规范与快速上手指南
├── tools/visual_regression/     # 24 例固定种子提示词快照用例与真实出图对照脚本（不随 CI 运行）
├── tests/                       # 自动化校验（仓规边界、编译器、快照 fixtures/、日志诊断、更新检查、桌面打包、浏览器全流程）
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
- 第三方内置/随包组件（`Phosphor Icons` 图标库，以及打包时可选附带的 `qil.exe` 与 `stable-diffusion.cpp` / `ggml`）均遵循 **MIT License**；Windows 独立便携包内同时附带运行所需的 Python 依赖（如 `requests` Apache-2.0、`pywebview` BSD-3-Clause、`Pillow` MIT-CMU、`PyInstaller` GPLv2+ 引导程序豁免条款等），完整版本与版权声明见 [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt)。
- 用户按需下载的 `Qwen-Image-2.1` 模型权重不随仓库分发，其使用遵循 **Alibaba Qwen Research License（非商业研究授权）**。
- **非商业二次创作声明**：本项目仅用于开源技术研究与个人非商业娱乐表情包创作，请勿用于商标抢注、未经授权的商业授权或商业盈利运营。
