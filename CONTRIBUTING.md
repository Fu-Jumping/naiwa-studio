# 贡献指南（Contributing Guide）

欢迎参与 **Naiwa Studio（奶蛙抽象梗图创作工作台）** 的共建！无论你是想补充新的“奶xx”变体预设、优化画风提示词、完善面向零基础用户的网页操作体验，还是修正文档错别字，我们都非常欢迎。

---

## 一、提交前必读的边界约定（非常重要）

1. **严守 `_local/` 未跟踪边界**
   - 仓库根目录下的 `_local/` 文件夹专用于存放本地调研原始报告、搜集下载的参考图、辅助抓图脚本以及本地运行时生成的图片。
   - `.gitignore` 已明确忽略 `_local/` 与 `/_local/`。请勿强制将 `_local/` 下的任何文件纳入 Git 跟踪。
   - **所有被 Git 跟踪的 Markdown 文档**（包括 `README.md`、`README.en.md`、`CONTRIBUTING.md`、`COMMIT_CONVENTION.md`、`docs/` 下的所有文档等），**严禁包含任何指向 `_local/` 的相对或绝对超链接**。
   - 文档或 README 需要展示的效果图与界面截图，必须统一放入受跟踪的 `assets/` 目录中，并在文档里使用 `assets/...` 路径引用。
2. **禁止泄露敏感密钥**
   - 如需在本地测试云端生图接口，请复制 `.env.example` 为 `.env` 后再填写个人密钥。`.env` 与 `.env.local` 已被 `.gitignore` 忽略，请勿将任何真实 API Key 写入代码、预设或提交记录中。
3. **不自动执行提交与推送**
   - 在多人或 AI 辅助协作中，请先在本地完成修改并验证通过，再由贡献者手动确认并执行 `git commit` / `git push`。

---

## 二、仓库结构与可参与方向

- `presets/`：V2 预设配置（共 8 个 JSON）——8 位角色（`variants.json`）、18 套原创风格（`styles.json`）、45 个风格专属场景（`scenes.json`，含 `free` 共 46 项）、11 项独立动作与表情（`actions.json`，含 `none` 共 12 项）、16 项独立装扮与道具（`outfits.json`，含 `none` 共 17 项）、画幅/数量/配字/通道参数（`params.json`）、10 种云端生图协议目录（`image_models.json`）与 4 家云端视频平台/44 款模型能力表（`video_models.json`）。适合新增角色三视图、补充原创艺术风格或趣味场景模板。
- `app/`、`start.py`、`desktop.py` 与 `build_desktop.py`：本地 Web 应用服务端、原生桌面窗口入口、Windows 独立 `.exe` 打包脚本、后端适配器（本地 / 云端生图与视频）与零基础友好前端页面（依赖清单见 `requirements.txt` 与 `requirements-desktop.txt`）。
- `site/` 与 `tools/`：中英双语 GitHub Pages 静态产品官网源码、静态构建脚本（`tools/build_site.py`）以及视觉回归对照工具（`tools/visual_regression/`）。
- `CHANGELOG.md` 与 `THIRD_PARTY_LICENSES.txt`：版本更新日志与第三方组件授权声明。
- `docs/`：生图方案设计、新手快速上手指南、预设与提示词规范文档。
- `assets/`：受版本控制的项目展示图与界面预览截图。
- `tests/`：仓库规范、后端接口与网页端到端自动化验证脚本。
- `.agents/skills/nawa-collab/`：面向协作助手的项目内工作流规范。

---

## 三、开发与验证流程

1. **准备环境**
   - 推荐使用 Python 3.12+，安装核心运行依赖：`pip install -r requirements.txt`（共 6 个轻量依赖：`Pillow`、`requests`、`PySocks`、`truststore`、`brotli`、`zstandard`）；如需调试原生桌面窗口或打包 `.exe`，改为安装 `pip install -r requirements-desktop.txt`（附带 `pywebview` 与 `PyInstaller`）。如需运行完整浏览器端到端测试，另需安装 `playwright` 与 Chromium 浏览器。
2. **本地启动预览**
   - 运行 `python start.py`，按控制台输出的 `http://127.0.0.1:8765` 地址在浏览器中打开验证交互流程；或在已安装桌面依赖时运行 `python desktop.py` 验证原生桌面窗口。
3. **运行项目验证**
   - 提交 Pull Request 前，请运行自动化检查确认目录边界、预设格式、接口行为与页面交互均无异常：
     ```bash
     python -m unittest discover -s tests -v
     ```
   - 同时可运行以下命令确认未误跟踪 `_local/` 或 `.env`：
     ```bash
     git status
     git check-ignore -v _local/
     ```

---

## 四、提交信息规范（强制要求）

本项目**强制统一使用**以下格式编写 Git 提交信息（详见 [COMMIT_CONVENTION.md](COMMIT_CONVENTION.md)）：

> **英文关键字 + 中文概括 + 中文无序列表**

示例：

```text
feat: 新增羊毛毡手作原创风格预设

- 在 presets/styles.json 中新增四槽位配置与原创风格参考板路径
- 补充对应场景示例与自动化校验断言
- 本地测试生成预览效果与预设加载验证通过
```

说明：
- 标题行格式为 `<english-keyword>: <中文概括>`，常用关键字包括 `feat`、`fix`、`docs`、`style`、`refactor`、`test`、`chore`、`assets`。
- 正文必须使用中文无序列表（每条以 `- ` 开头），简要说明改动内容、验证结果与注意事项。

---

## 五、协作流程建议

1. Fork 本仓库并创建你的开发分支（例如 `feat/add-clay-style`）。
2. 遵循现有预设数据结构与代码风格完成修改。
3. 运行验证测试并检查未引入 `_local/` 链接或敏感信息。
4. 按照提交规范编写清晰的中文提交说明，提交 Pull Request（请按模板填写自查清单）。
5. 遵守 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)，保持友善、尊重的评审交流。

---

*English summary: Contributions are welcome! Please keep `_local/` strictly untracked (never link into `_local/` from tracked Markdown files), verify changes with `python -m unittest discover -s tests -v`, and follow the commit format `<keyword>: <Chinese summary>` with a Chinese bullet list body.*
