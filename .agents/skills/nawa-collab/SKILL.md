---
name: nawa-collab
description: Nawa（Naiwa Studio 奶蛙抽象梗图生成开源项目）项目内协作规范 Skill。在维护或扩展 presets/*.json V2 预设、编辑双语 README 与文档、管理 assets/ 展示素材、运行自动化校验或编写 Git 提交信息时使用；严禁把 _local/ 纳入版本跟踪或在公开文档中引用 _local/。
---

# Naiwa Studio 项目内协作规范（Collaboration Skill）

本 Skill 用于约束人类贡献者与 AI 编程助手在 **Naiwa Studio（`nawa`）** 仓库中的日常开发、V2 预设扩充、文档同步、资产合规与提交前自检工作，确保项目结构干净、合规边界清晰、所有改动可自动验证。

---

## 一、仓库目录职责与绝对红线

```text
nawa/
├── presets/            # V2 预设配置（schema_version: 2.0；variants / styles / scenes / actions / outfits / params / image_models / video_models）
├── app/                # 后端服务（含滚动日志、更新检查）、五层编译器、多通道引擎、后期配字与拆分式零构建前端（web/js/, web/css/）
├── desktop.py          # 原生无边框桌面窗口入口（pywebview）
├── build_desktop.py    # Windows 独立 .exe 与带版本号绿色便携压缩包（附 .sha256）打包脚本
├── start.py            # 一键启动入口（含 .env 加载）
├── 启动NaiwaStudio.bat # Windows 双击启动脚本
├── requirements.txt    # 核心运行依赖（Pillow, requests, PySocks, truststore, brotli, zstandard）
├── requirements-desktop.txt # 桌面窗口与打包依赖（pywebview, PyInstaller）
├── docs/               # 中文优先的技术架构、预设规格与新手上手指南
├── tools/              # 辅助开发工具（如出图对照组 visual_regression/）
├── assets/             # 受 Git 跟踪的 8 角色三视图、18 原创风格板、实拍样图、徽章与界面截图
├── tests/              # 自动化校验套件（仓规、编译器、提示词快照 fixtures/、日志诊断、更新检查、配字工作坊、后端安全、桌面打包、浏览器全流程）
├── CHANGELOG.md        # 版本更新日志
├── THIRD_PARTY_LICENSES.txt # 第三方组件授权声明
├── .agents/skills/     # 本协作 Skill 所在位置
└── _local/             # 【绝对隔离区】已被 .gitignore 忽略！存放本机数据、调研与临时脚本
```

### 四条不可逾越的红线

1. **严守 `_local/` 未跟踪边界**：
   - 任何调研资料、外部收集的原图、临时脚本、本机运行数据与用户生成作品只能放在 `_local/` 中，绝不允许取消忽略规则或强制 `git add` 其中的文件。
   - **所有受 Git 跟踪的 `.md` 文件**（包括 `README.md`、`README.en.md`、`CONTRIBUTING.md`、`COMMIT_CONVENTION.md`、`docs/` 下全部文档及本 `SKILL.md`），**严禁包含任何指向 `_local/` 的 Markdown 超链接、图片引用或 HTML `src`/`href`**。
2. **第三方抓取资产与名称零残留**：
   - 公开仓库文件、资产文件名、PNG 元数据及 Git 提交历史中，严禁出现任何第三方内容平台名称、抓取原图或未脱敏的旧版参考名称。公开 PNG 入库前须剥离内部生成提示词元数据。
3. **禁止泄露个人密钥与本机私人路径**：
   - 真实 API Key 与本机绝对程序路径（如 `NAIWA_QIL_PATH`）仅能写在本地 `.env`（已被 `.gitignore` 忽略），严禁写入 `.env.example`、代码默认值、测试固件或日志输出。
4. **禁止未经授权自动推送**：
   - 除用户明确授权外，不擅自执行 `git commit`；任何情况下未经明确指令绝不执行 `git push`。

---

## 二、安全新增 / 修改 V2 `presets/*.json` 流程

所有 V2 预设文件均声明 `"schema_version": "2.0"`，受 `tests/test_repo_hygiene.py` 与 `tests/test_prompt_compiler.py` 严格校验：

1. **角色预设（`presets/variants.json`）**：
   - 保留 8 位核心角色 ID：`naiwa`、`xiaonaiwa`、`naidan`、`naishu`、`naidou`、`naigou`、`naimao`、`naifen`。
   - 每项须包含 `id`、`name`、`en_name`、`anatomy`（`biped` / `quadruped` / `armless`）、`sheet_path`、`thumb_path`、`sample_image`、`identity_anchor`、`anatomy_hint`、`default_style`，且全部图片路径须在 `assets/` 下真实存在并通过 Pillow 校验。
2. **风格预设（`presets/styles.json`）**：
   - 保留 18 套原创风格与 4 大分类（`photo` / `painting` / `print` / `craft`）。
   - 每套风格须包含无主体无文字的原创参考板 `board_path`（位于 `assets/styles/`）与非空四槽位 `slots`（`lighting` / `palette` / `texture` / `composition`）。
3. **场景预设（`presets/scenes.json`）、动作预设（`presets/actions.json`）与装扮/道具预设（`presets/outfits.json`）**：
   - `scenes.json` 首项固定为 `id: "free"`；其余场景严格归属某个 `style_id`（跟着选定风格走，每套风格至少 2 个独有纯环境场景，不得硬绑定角色 `char_id`）；仅当与同风格参考板 3:4 构图天然契合时标记 `native_embed: true`。
   - 每个风格场景必须带 `tags`（词表见 `app/presets_loader.py` 的 `VALID_SCENE_TAGS`），每套风格必须在 `styles.json` 用 `default_scene_id` 指定一个本风格的招牌场景；装扮/动作可选 `scene_tags`。三者共同决定“没选场景也没写描述”时自动画什么背景（规则见 `docs/specs/preset-and-prompt-spec.md` 3.4），新增场景或道具时需同步补标签。
   - `actions.json` 首项固定为 `id: "none"`；其余 11 项（共 12 项）只控制纯角色动作与神态（含 `hand_use` 字段，以及需双手/单手动作的 `armless_text` / `quadruped_text` 适配文本），不得包含 `style_id` 或 `char_id`。
   - `outfits.json` 首项固定为 `id: "none"`；其余 16 项（共 17 项，含 7 项穿戴 `wear` 与 9 项道具 `prop`）只控制角色装扮与手持道具（含 `needs_hands` 与体态适配文本），在「场景画作」与「纯白表情包」两种创作类型下均可独立叠加。
4. **参数预设（`presets/params.json`）**：
   - 保留 `creation_types`（`scene` 场景画作 / `sticker` 纯白表情包，严格区分纯白底表情包与完整风格场景创作）、8 档 32 对齐纯数字比例（其中 `1:1`、`9:16`、`16:9`、`21:9` 为 64 对齐：`1:1`、`3:4`、`4:3`、`2:3`、`3:2`、`9:16`、`16:9`、`21:9`）、`generation_counts: [1, 2, 4]`、`quality_presets`、`caption_styles`（共 10 项：`none` + 5 种 `overlay` 浮层 + 4 种 `frame` 画幅模板）与 `channels`，确保 `defaults` 中所有 ID 真实有效。

---

## 三、双语 `README` 与 `assets/` 素材同步规则

1. **图片单一来源**：`README.md` 与 `README.en.md` 中嵌入的所有图片，**必须真实存在于仓库 `assets/` 目录中**、未被 `.gitignore` 忽略、已剥离内部提示词元数据，且可通过 Pillow 校验。严禁引用外链图床、Base64 `data:` 或 `_local/` 路径。
2. **中英同步更新**：凡修改产品功能、启动命令、角色/风格列表或界面截图时，必须同步更新 `README.md` 与 `README.en.md`。

---

## 四、提交信息规范（与 `COMMIT_CONVENTION.md` 严格一致）

本项目所有提交信息强制采用：**英文关键字 + 中文概括 + 中文无序列表**：

```text
<英文关键字>: <中文概括>

- <中文改动说明 1>
- <中文改动说明 2>
- <中文验证结果或风险提示>
```

- **允许的关键字**：`feat`、`fix`、`docs`、`assets`、`style`、`refactor`、`test`、`chore`。
- **正文规范**：标题行与正文之间必须空一行；正文必须使用以 `- ` 开头的简体中文无序列表。

---

## 五、标准验证命令（提交/交付前必跑）

每次修改代码、预设、文档或展示素材后，在仓库根目录执行完整自动化验证：

```bash
python -m unittest discover -s tests -v
```

修改提示词编译规则后如需有意更新快照基准，请先审阅差异再运行（PowerShell）：

```powershell
$env:NAIWA_UPDATE_SNAPSHOT="1"; python -m unittest tests.test_prompt_snapshot; Remove-Item Env:NAIWA_UPDATE_SNAPSHOT
```

需要真实出图前后对比时运行：

```bash
python tools/visual_regression/run.py --dry-run
python tools/visual_regression/run.py --limit 1
```

单独校验仓规边界、防泄露哈希守卫与忽略规则时可运行：

```bash
python -m unittest tests/test_repo_hygiene.py -v
git status --short
git check-ignore -v _local/ .env
```
