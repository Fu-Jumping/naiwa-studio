# 更新日志（Changelog）

本文件记录 **Naiwa Studio（奶蛙抽象梗图创作工作台）** 的主要版本变更，供正式开源发布前审阅与用户查阅。

## [0.1.2] - 2026-12-27

### 新增
- **滚动运行日志与脱敏诊断导出**：新增 `app/logging_setup.py`（自动按 1 MB × 3 滚动保存本地日志、脱敏已登记密钥/`sk-`/`Bearer` 凭证与用户主目录、记录未捕获线程异常）；在「设置 → 存储与向导」新增「导出诊断包」按钮与 `POST /api/diagnostics/export` 接口。
- **提示词快照与真实出图对照组**：新增 24 例固定种子用例（`tools/visual_regression/cases.json`）、提示词快照校验（`tests/test_prompt_snapshot.py` + `tests/fixtures/prompt_snapshot.json`）及出图前后对照网页生成脚本（`tools/visual_regression/run.py`）。
- **新版本轻提示**：新增 `app/update_check.py` 与 `GET /api/update-check`（6 小时内存缓存、支持 `NAIWA_DISABLE_UPDATE_CHECK=1` 禁用），在「设置 → 通用」提供开关，桌面端通过 `open_release_page` 仅允许打开官方发布页链接。
- **自动草稿发布流程与校验码**：新增 `.github/workflows/release.yml`（打 `v*` 标签或手动触发时自动打包并创建草稿 Release）；`build_desktop.py` 支持 `--fetch-thirdparty` 拉取固定版本第三方引擎，产物统一带版本号并生成 `.sha256` 校验码文件。

### 改进
- **后端可维护性重构**：将 `NaiwaRequestHandler.do_POST` 拆分为路由表与独立处理器方法；将 `app/prompt_compiler.py` 的 `_compile_single_slice` 按职责拆分为 `_SliceContext` 与辅助函数（提示词快照零差异）。
- **零构建前端模块化拆分**：将 `app/web/app.js` 机械拆分为 `app/web/js/00-core.js` 至 `10-bootstrap.js`（共 11 个按序加载模块），将 `app/web/styles.css` 拆分为 `app/web/css/00-tokens-base.css` 至 `08-caption-workshop.css`（共 9 个按序加载样式文件），并同步更新 CI 静态检查与仓规校验。

## [0.1.1] - 2026-12-26

### 新增
- **后期配字工作坊与划词混排多样式体系**（提交 `8110dcb`）：
  - `presets/params.json` 与 `app/captioner.py` 扩展至 **10 套配字模板**（`none` 无配字 + 5 种可拖拽浮层：红底白字、顶部描边、电影字幕、漫画气泡、爆炸框 + 4 种画幅/双区模板：上下双梗字、底部白条、电影黑边、拍立得留白），全程与生图提示词彻底隔离，始终保留无字原图。
  - `whitebar` / `blackbar` / `polaroid` 支持 **外扩拼接（`append`）/ 原比例覆盖（`overlay`）** 双画幅模式；5 种浮层均支持 **中文竖排**（从上到下、从右向左 + 竖排标点自动适配）。
  - 支持统一「添加文字」管理最多 **5 条**独立文字层、**同块划词四属性混排**（字号、颜色、字体、加粗独立叠加，支持 `Ctrl+B` 快捷键、常规/粗体字体分级加载及宋体/楷体自适应合成加粗）、**自研圆角 HSV 自定义调色器**、选中样式即显占位示例预览、「随机一句」与灵感库浮层。
  - 新增纯内存零落盘分层精灵预览接口（`POST /api/works/{id}/caption-preview`，支撑 60fps 真实文字精灵跟手拖拽）、事务化批量配字接口（`POST /api/works/batch-caption`）、生图前自动配字（`postCaption`）、一键复制成图与作品库「已配字」筛选。
- **文档与仓库视觉升级**（提交 `0ca029f`、`7c4e93d`）：
  - 新增 21:9 电影海报风开场大图 `assets/hero-banner.png` 与 10 个本地 `flat-square` 矢量 SVG 徽章（`assets/badges/`），改版中英文 README 开篇与痛点对照表。
  - 为 `cobalt_gallery`（钴蓝画廊）补充本地实拍专属样图 `assets/showcase/cobalt_naiwa.png`；刷新两张主界面宣传截图并新增后期配字工作坊实拍截图 `assets/ui-preview-caption.png`。

### 修复与改进
- 修复跨系统自动化检查在干净克隆环境与 Linux 下的兼容性问题（提交 `9cc9308`）。
- **全项目六大模块深度排查与修复**：
  - **后端核心与下载安全**：断点续传增加逐跳重定向校验（禁 HTTPS→HTTP 降级与非公网 IP）、`206` `Content-Range` 起点校验、`fsync` 原子落盘与 SHA-256 校验钩子；ZIP 解压增加防膨胀、符号链接跳过、同名冲突拦截与临时目录原子替换；云端接口直连改为单次 DNS 解析并锁定公网 IP 防重绑定；升级 `HTTP/1.1` 长连接与 `request_queue_size = 64` 消除偶发网络缓冲不足；批量配字移出全局锁执行并杜绝缺图误删旧配字图；补齐重抽孤立文件清理、自动配字失败提示与删角色并发冲突 `409` 返回。
  - **后期配字引擎**：放宽已展平持久化分段上限至 64 段避免二次打开报错；增加 25 MP / 单边 10,000 px 解码前上限与异常转 HTTP `400`；修复表情符号吞字、Unicode 隐形换行绕过 6 行限制、1×1–24×24 极小画布崩溃、富文本省略号截断、覆盖底栏文字溢出、竖排波浪号与括号字形，并对齐黑边/拍立得默认样式与 0%–250% 描边上限。
  - **提示词编译器与 V2 预设**：移除 `naigou` 角色锚点写死的开心表情，修复手作材质风格误禁“松树蘑菇”冲突、无手/四足角色否定与量词手部动词改写、空体态双标点及室内光感重复字眼；预设加载器全链路深拷贝并补强结构校验。
  - **网页工作台前端**：修复生图排队状态竞态、切换样式未重置底栏透明度、删首层丢失加粗、HSV 取色器从白/黑/灰拖动跳回红色、拖动后命中框错位及超 24 段静默丢弃；补齐键盘/无障碍标签、窄屏切换按钮隐藏与冗余样式清理。
  - **桌面端、构建打包与 CI**：无控制台打包版启动报错写入日志并弹窗提示；修复 WinForms 跨线程回调与关窗卡死、Win7/8 与 32/64 位窗口接口探测；支持 `NAIWA_PORT`、`NAIWA_DATA_DIR`、`--browser` 参数透传与 `.env` UTF-16/转义解析；打包脚本补齐 `libwebp`/`libsharpyuv`/`webm` 动态库白名单，并剔除仅用于说明页的冗余图片素材（精简约 9.2 MB）；移除未引用图片 `assets/showcase/subway_naishu.png`。
  - **合规与自动化检查**：补全 `THIRD_PARTY_LICENSES.txt` 中全部随包 Python 运行时依赖声明并新增 `app/web/vendor/phosphor/LICENSE`（MIT），打包脚本改为动态读取根目录总清单；双平台 CI 补齐 `fonts-noto-cjk`、`pywebview`、`playwright` 版本锁定与静态语法检查；全量自动化测试扩充至 70 项。

## [0.1.0] - 2026-12-26（首次正式开源发布）

### 新增
- **双本地引擎架构（兼容低显存与多品牌显卡）**：
  - 保留原有经典引擎（`qil.exe`，推荐 8 GB+ NVIDIA 独显且驱动 580+）。
  - 新增低显存兼容引擎（`sd-cli.exe`，基于 MIT 开源 `stable-diffusion.cpp`），支持 4–6 GB 旧 N 卡、旧驱动 N 卡以及 AMD / Intel Vulkan 显卡（建议内存 ≥ 16 GB），与经典引擎 100% 共用同一套 `Qwen-Image-2.1` 权重（`int8_convrot` + `w4a8` + `vae_bf16`，约 13.3 GB），免装 Python、CUDA 与 ComfyUI。
  - 新增「设置 → 生图引擎 → 本地引擎设置」中的运行引擎切换（自动推荐 / 经典引擎 / 低显存兼容）、模型目录跨目录复用、显存上限下拉框（自动估算 / 3.5 / 4 / 5 / 6 / 8 GB）及纯 Python 断点续传安装器（支持 `hf-mirror` 国内镜像、字节校验与 Zip Slip 防护）。
  - 新增多品牌显卡与电脑内存容量自动识别（NVIDIA / AMD / Intel Vulkan）。
- **桌面窗口与独立便携包打包能力**：
  - 提供基于 `pywebview` 的 Windows 原生无边框桌面窗口（含 Aero Snap 贴靠分屏、PerMonitorV2 跨屏高清缩放与原生文件/目录选择框）。
  - `build_desktop.py` 支持同时自动附带 `qil.exe` 与 `sd-cli.exe`，同步复制 `LICENSE` 与完整 `THIRD_PARTY_LICENSES.txt`。
- **完整 V2 创作工作台能力**：
  - 内置 8 位纯白三视图标准角色、18 套原创风格参考板、45 个风格专属纯环境场景（另含自由描述共 46 项）以及 19 项独立动作与装扮预设（另含自由动作共 20 项）。
  - 空白画布前置路由解锁 8 档构图比例（`1:1`、`3:4`、`4:3`、`2:3`、`3:2`、`9:16`、`16:9`、`21:9`），支持两层防冲突自动让位、单次 1/2/4 张流式对比、角色套图、多人同框（2–4 位）、自创「奶xx」两步入库、本地 Pillow 后期配字与 ZIP 批量打包导出。
- **发布基建**：
  - 补充仓库根目录 `THIRD_PARTY_LICENSES.txt`、`CHANGELOG.md` 以及 GitHub Actions 自动检查流水线（覆盖 Windows 与 Ubuntu 双平台全量自动化校验）。

### 修复与改进
- 修复无耳角色（大奶蛙、小奶蛙、奶蛋、奶豆、奶粉）与带耳角色（奶猫、奶狗、奶鼠）同框时偶发串耳朵的问题。
- 修复奶狗横屏/多人参考下近侧面裁切导致笑嘴被遮挡的问题（优先选用正面标准图并补充防黑鼻/防纯侧护栏）。
- 修复黏土定格与羊毛毡手作风格在自由场景下串出摄影棚背景墙或松树蘑菇景物的问题。
- 修复低显存引擎模型装载阶段的进度计数条让界面提前跳至 98% 的显示问题。
- 精简内置 `Phosphor Icons` 图标库，移除 9.42 MB 浏览器不再使用的 `.svg` 与 `selection.json` 冗余文件。

### 授权与合规
- 项目主开源授权切换为官方全文 `GNU AGPL-3.0`（见 `LICENSE`）；第三方组件授权汇总见 `THIRD_PARTY_LICENSES.txt`。
- 严格隔离本机临时目录与敏感配置，公开图片剥离内部生成元数据。
