<div align="center">

<p>
  <img src="assets/hero-banner.png" alt="Naiwa Studio Milk-Frog Family Movie Poster Banner" width="100%" />
</p>

# 🐸 Naiwa Studio · Milk-Frog Abstract Meme Studio

**"Don't ask why it's yellow—the whole Milk-Frog family just moved into your desktop."**

One chubby yellow frog plus 7 round relatives running offline on your PC for free—<br>
No prompt witchcraft · Zero background lock-in · Armless Naidan never sprouts surprise hands · Quadruped Naigou keeps its signature no-nose grin!

**[📦 Download Windows Portable (v0.1.2)](https://github.com/Fu-Jumping/naiwa-studio/releases/latest)** · [✨ Showcase](#-studio-screenshots--real-local-gpu-showcase) · [🧩 Meet the Cast](#-built-in-assets-schema_version-20) · [🚀 Quickstart](#-quickstart-desktop-window-standalone-exe-or-browser) · [简体中文](README.md)

<p>
  <a href="https://github.com/Fu-Jumping/naiwa-studio/releases/latest"><img src="assets/badges/release.svg" height="24" alt="Release v0.1.2" /></a>
  <a href="https://github.com/Fu-Jumping/naiwa-studio/actions"><img src="assets/badges/ci.svg" height="24" alt="CI Win & Ubuntu" /></a>
  <a href="#-engine-configuration-guided-setup-one-click-install-or-env"><img src="assets/badges/gpu-en.svg" height="24" alt="Local GPU 4GB+ NV/AMD/Intel" /></a>
  <a href="#-built-in-assets-schema_version-20"><img src="assets/badges/presets-en.svg" height="24" alt="8 Chars 18 Styles 45 Scenes" /></a>
  <img src="assets/badges/python.svg" height="24" alt="Python 3.12+" />
  <img src="assets/badges/arch-en.svg" height="24" alt="Frontend Zero Build Offline" />
  <a href="LICENSE"><img src="assets/badges/license.svg" height="24" alt="License AGPL-3.0" /></a>
</p>

</div>

---

### 🤔 Why build a whole studio for a chubby yellow frog?

| Everyday pain with generic text-to-image tools | How Naiwa Studio solves it out of the box |
| :--- | :--- |
| Ask for the same frog 10 times, get 10 unrelated strangers | **8 standardized pure-white 3-view sheets** lock every character on-model |
| Tell armless **Naidan / Naidou** to "hold milk tea" and it grows sneaky arms | **Anatomy guardrails** rewrite hand verbs into grounded placements automatically |
| Pick a style board and the entire background gets welded to the sample scenery | **Blank-Canvas-First routing** borrows brushwork only and redraws brand-new scenes across 8 ratios |
| Ask the image model to render Chinese punchlines and get alien squiggles | **Offline Pillow post-captioning** burns crisp text separately while keeping clean originals |

---

## ✨ Studio Screenshots & Real Local GPU Showcase

### Desktop-Style Local Studio (Dark/Light Modes & Chat/Workbench Dual Layouts)

> Double-click [`启动NaiwaStudio.bat`](启动NaiwaStudio.bat) on Windows (launches as a native frameless desktop window when `pywebview` is installed, or falls back to your browser), or run `python desktop.py` / `python start.py`. Switch seamlessly between the streamlined Chat layout and the full Workbench sidebar, stream 1 / 2 / 4 variations per run, generate multi-character sets or co-starring group shots, burn clean Chinese captions offline, and export ZIP packs.

| Chat Layout · Dark Mode (Streamlined Composer + Vertical Version Rail) | Workbench Layout · Light Mode (Side Inspector + 4-Up Comparison Grid) |
| :---: | :---: |
| ![Naiwa Studio Dark Chat Layout](assets/ui-preview-main.png) | ![Naiwa Studio Light Workbench Multi-Image Grid](assets/ui-preview-result.png) |

<p align="center">
  <img src="assets/ui-preview-caption.png" alt="Naiwa Studio Caption Studio Modal" width="100%" /><br>
  <sub><b>Caption Studio · Dark Mode</b> (10 Templates + Multi-Layer 60fps Sprite Drag + Inline Mixed Styling)</sub>
</p>

### Real Local `Qwen-Image-2.1` Multi-Reference Outputs (Zero Background Lock-In)

> All images below were generated locally via `Qwen-Image-2.1` directly from the repository's standardized character sheets and original style reference boards:

| Big Naiwa · Impressionist Oil | Little Naiwa · Azure Horizon | Naidan · Needle-Felt Craft |
| :---: | :---: | :---: |
| ![Big Naiwa Impressionist Oil Pond Fishing](assets/showcase/oil_pond_naiwa.png) | ![Little Naiwa Azure Horizon Lake](assets/showcase/azure_xiaonaiwa.png) | ![Naidan Needle-Felt Craft Hill](assets/showcase/felt_naidan.png) |
| **Big Naiwa · Ukiyo-e Woodblock (Free Ramen Shop)** | **Naishu · Shuimo Ink Wash** | **Big Naiwa + Naifen · Pastel Mist Group** |
| ![Big Naiwa Ukiyo-e Ramen Shop](assets/showcase/ramen_ukiyoe_naiwa.png) | ![Naishu Shuimo Ink Wash Mountain](assets/showcase/shuimo_naishu.png) | ![Big Naiwa and Naifen Group Picnic](assets/showcase/picnic_group.png) |
| **Little Naiwa · Shuimo Ink × Sunglasses Action** | **Naifen · Custom Clay Stop-Motion × Cozy Nap** | **Big Naiwa · Risograph Zine × Cafe Milk Tea** |
| ![Little Naiwa Shuimo Ink Sunglasses](assets/showcase/shuimo_sunglasses_xiaonaiwa.png) | ![Naifen Custom Clay Cozy Nap](assets/showcase/clay_nap_naifen.png) | ![Big Naiwa Risograph Cafe Milk Tea](assets/showcase/riso_cafe_naiwa.png) |

---

## 🎯 Key Highlights

- **Reference-Locked Identity via 8 Clean 3-View Character Sheets**: Instead of guessing character anatomy with brittle text essays, every generation passes standardized pure-white studio 3-view PNG sheets (`assets/characters/<id>/sheet.png`) alongside anatomy-aware guardrails (protecting armless characters like `Naidan`/`Naidou` and quadrupeds like `Naigou`/`Naimao`).
- **Blank-Canvas-First Routing (Zero Background Lock-In)**: Placing a target-ratio blank canvas at `<image1>` unlocks all **8 numeric aspect ratios** (`1:1`, `3:4`, `4:3`, `2:3`, `3:2`, `9:16`, `16:9`, `21:9`) and transfers style texture/palette from `<image3>` without locking the scene to the style board's background layout.
- **Style-Scoped Scene Presets + Orthogonal Action & Outfit Presets**: All **18 original style boards** (6 Photography, 4 Classic Painting, 4 Printmaking, 4 Craft/Future) each ship with 2–3 exclusive environment-only scene presets (**45** exclusive scenes, plus `free` = **46** total) that switch dynamically with the active style, while a parallel **Action & Outfit Preset** library (`presets/actions.json`, **19** poses/props/wearables + `none` = **20** total) stays 100% independent of styles & scenes and automatically triggers armless/quadruped anatomy guardrails. Free-text and uploaded image styles plus two-layer conflict resolution remain fully supported.
- **Single, Multi-Variation (1 / 2 / 4), Character Set & Group Modes**: Stream images into the stage as each finishes, compare in Grid or Focused Filmstrip view, reroll individual cards, or create custom `Nai-XX` 3-view sheets in a guided 2-step wizard.
- **Offline Post-Captioning Studio & Persistent Works Library**: Separated strictly from image generation to prevent garbled AI text, shipping **10 crisp Pillow caption templates** (`none`, `redbar`, `topstroke`, `bottom_sub`, `meme_duet`, `bubble`, `whitebar`, `blackbar`, `polaroid`, `burst`) in a **one-screen 3-section compact inspector** (5×2 style grid, symmetric dual-line inputs, single-row font/align/vertical-toggle icon toolbar, dual independent Text/Fill-Stroke color dropdowns featuring a **rounded custom HSV color picker** with 2D SV pad, pill hue slider, HEX input & optional EyeDropper, size/stroke 0%–250%/opacity sliders paired beside a 3×3 anchor grid, **Append / Overlay** frame modes for `whitebar`/`blackbar`/`polaroid`, and auto-hidden inspector when set to `none`). Supports **inline mixed font sizes, per-phrase coloring, bold & font family (`fontBold` + `textSpans` / `subTextSpans`)**—all four attributes compose independently with a `Ctrl+B` bold shortcut, native regular/bold font loading plus size-adaptive synthetic bold for Songti/Kaiti, preset swatches or the custom HSV picker, two-pass stroke-then-fill rendering (zero kerning gap on same-scale color runs), true typographic baseline alignment (horizontal) and center-spine alignment (vertical), plus auto-tracked color-dot span chips, **true Chinese vertical text** (top-to-bottom, right-to-left with automatic vertical punctuation) on all 5 overlay styles, **instant sample-text previews on style selection** (type directly to replace), one-click **random phrase** plus an **on-demand phrase inspiration popover**, **60fps real-sprite drag-and-drop positioning** (with safe-margin clamping, arrow-key nudging, and a clean borderless preview canvas that only reveals thin neutral outlines on hover/drag/focus), a unified **"Add Text" multi-text model** supporting up to **5 independent draggable text items** (Text 1..5), **zero-disk live previews**, **pre-generation auto-captioning**, **batch captioning**, and **one-click image copy**—while always keeping clean uncaptioned originals. Filter (including captioned works), star, batch-manage, and export ZIP archives locally.
- **Two Execution Channels**:
  - **Local `Qwen-Image-2.1` (Offline & Free)** with two local runners selectable under **Settings → Generation Engine → Local Engine Settings** (defaults to `auto`):
    - **Classic Runner (`qil.exe`)**: Recommended for 8 GB+ NVIDIA GPUs (driver 580+) for the fastest local inference.
    - **Low-VRAM Compatible Runner (`sd-cli.exe`, powered by MIT-licensed `stable-diffusion.cpp`)**: Targets 4–6 GB or older-driver NVIDIA GPUs plus AMD and Intel Vulkan GPUs (≥ 16 GB system RAM recommended) with no Python, CUDA, or ComfyUI required. Shares the exact same `Qwen-Image-2.1` weights (`int8_convrot` + `w4a8` + `vae_bf16`, ~13.3 GB) with `qil.exe`.
    - *Note*: Pure-CPU laptops should use Cloud API. Turnkey one-click binary downloads and packaging currently target Windows; macOS/Linux users can run browser mode with a manually built `sd-cli` or Cloud API.
  - **Cloud API**: OpenAI-compatible `/images/edits` multi-reference APIs for thin-and-light laptops without compatible GPUs.
- **Rotating Logs, Diagnostics Export & Update Check**: Writes redacted rotating logs locally, exports a privacy-scrubbed diagnostics ZIP from **Settings → Storage & Wizard**, and optionally checks GitHub Releases for newer versions with a dismissible bottom-right prompt (toggleable under **Settings → General**).

---

## 🧩 Built-In Assets (`schema_version: "2.0"`)

- **8 Core Characters (`presets/variants.json`)**: `naiwa` (Big Naiwa), `xiaonaiwa` (Little Naiwa), `naidan` (Naidan, armless), `naishu` (Naishu), `naidou` (Naidou, armless), `naigou` (Naigou, quadruped), `naimao` (Naimao, quadruped), `naifen` (Naifen).
- **18 Original Style Worlds & 45 Style-Scoped Scenes (`presets/styles.json`, `presets/scenes.json`; 46 entries including `free`)**:
  - *Photography (`photo`, 6)*: `azure_horizon`, `amber_noir_film`, `retro_ccd_flash`, `pastel_mist`, `cobalt_gallery`, `biscuit_softbox`.
  - *Classic Painting (`painting`, 4)*: `impressionist_oil`, `shuimo_ink`, `luminous_watercolor` (Luminous Watercolor / 澄光水彩), `baroque_chiaroscuro` (Baroque Chiaroscuro / 巴洛克明暗).
  - *Printmaking (`print`, 4)*: `ukiyoe_woodblock`, `risograph_zine`, `cyanotype_blueprint` (Cyanotype Blueprint / 蓝晒植物印), `art_nouveau_litho` (Art Nouveau Litho / 新艺术石版).
  - *Craft & Future (`craft`, 4)*: `needle_felt_craft`, `neon_rain_cyber`, `clay_stopmotion` (Clay Stop-Motion / 黏土定格), `pixel_16bit` (16-Bit Pixel Art / 像素复古风).
  - Each style is paired with 2–3 exclusive environment-only scenes (`45` total, plus `free`).
- **19 Orthogonal Action & Outfit Presets (`presets/actions.json`, 20 entries including `none`)**: Independent poses, held props, and wearables—`hold_hot_drink` (捧热饮发呆), `sip_milk_tea` (喝奶茶摸鱼), `eat_noodles` (举筷大口嗦面), `fishing_pole` (戴草帽垂钓), `wear_headphones` (戴耳机听歌), `overtime_laptop` (趴桌熬夜加班), `raincoat_snack` (穿雨衣拎夜宵), `cool_sunglasses` (戴墨镜叉腰), `hold_umbrella` (撑透明雨伞), `hands_behind` (背手望远方), `wave_hello` (挥手打招呼), `hug_gift_box` (抱礼盒微笑), `doze_blanket` (裹毛毯打盹), `facepalm_sigh` (捂脸叹气), `thumbs_up_wink` (竖大拇指眨眼), `point_dramatic` (戏剧性单手指认), `magnifying_clue` (拿放大镜查案), `propeller_cap_blank` (戴竹蜻蜓帽放空), `chef_hat_pan` (戴厨师帽颠锅), plus `none` (自由动作).
- **8 Aspect Ratios & Multi-Count (`presets/params.json`)**: `1:1` (1024×1024), `3:4` (896×1184), `4:3` (1184×896), `2:3` (832×1248), `3:2` (1248×832), `9:16` (768×1344), `16:9` (1344×768), `21:9` (1536×640); `1 / 2 / 4` count; `turbo` / `base` quality.

---

## 🚀 Quickstart (Desktop Window, Standalone `.exe`, or Browser)

> **Just want to jump in?** Windows users can grab the pre-built [v0.1.2 Portable ZIP from GitHub Releases](https://github.com/Fu-Jumping/naiwa-studio/releases/latest) (includes both local engines, the Caption Studio, plus diagnostics export and update notifications—unzip and double-click `NaiwaStudio.exe`, no Python required; click **More info → Run anyway** if SmartScreen prompts for the unsigned `.exe`).

### Option 1: Native Frameless Desktop Window (Recommended on Windows)

Uses lightweight `pywebview` (reusing the built-in Windows Edge WebView2 runtime) with real minimize/maximize/close buttons, native Windows 10/11 Aero Snap & `Win + Arrow` tiling, native **Per-Monitor V2** crisp scaling across mixed-DPI monitors (e.g. 1080p ↔ 2K/4K), titlebar dragging, double-click maximize, and automatic clean backend shutdown on window close:

```bash
pip install -r requirements-desktop.txt
python desktop.py  # optional flags: --port <N>, --debug (opens WebView DevTools)
```

### Option 2: Build Turnkey Standalone Windows `.exe` & Portable ZIP (Zero-Setup PCs)

```bash
python build_desktop.py
```

This embeds the Windows `PerMonitorV2` DPI manifest, automatically bundles MIT-licensed `qil.exe` (~5.2 MB) and `sd-cli.exe` (~33 MB Vulkan) into `dist/NaiwaStudio/` when found locally (with `LICENSE` and `THIRD_PARTY_LICENSES.txt` covering `qwen-image-local`, `stable-diffusion.cpp`, and `ggml`; pass `--no-bundle-qil`, `--no-bundle-sdcpp`, `--qil-path`, `--sdcpp-path`, or `--fetch-thirdparty` to customize or fetch pinned upstream binaries), and outputs `dist/NaiwaStudio/NaiwaStudio.exe`, `dist/NaiwaStudio-v<version>-Windows-Portable.zip`, and its `.sha256` checksum sidecar (git-ignored). On a brand-new Windows PC, users simply unzip, launch `NaiwaStudio.exe`, and click **Settings → Generation Engine → One-Click Install**—8 GB+ NVIDIA GPUs (driver 580+) install the isolated `qil` runtime and weights, while 4–6 GB NVIDIA / AMD / Intel Vulkan GPUs download the shared ~13.3 GB weights directly for `sd-cli.exe` (resumable, with `hf-mirror` China mirror & Turbo 8-step options, no Python/CUDA/ComfyUI needed). In `.exe` mode, user creations and settings persist safely in `%LOCALAPPDATA%\NaiwaStudio\studio_data` across upgrades (or place an empty `portable.flag` next to `NaiwaStudio.exe` to keep `studio_data/` beside the executable).

### Option 3: Minimal Browser Mode (Cross-Platform, 2 Dependencies Only)

```bash
pip install -r requirements.txt
python start.py
```

Or double-click `启动NaiwaStudio.bat` on Windows (auto-selects desktop window if `pywebview` is installed; pass `--browser` to force browser mode).

Useful flags:
- Custom port (`0` selects a free ephemeral port): `python start.py --port 9000` / `python start.py --port 0`
- Headless start without opening browser: `python start.py --no-browser --port 8765`
- Desktop window flags: `python desktop.py --port 19000 --debug`

---

## ⚙️ Engine Configuration (Guided Setup, One-Click Install, or `.env`)

Configure directly in the **Setup Wizard** or **Settings → Generation Engine**—featuring a local runner selector (**Auto / Classic `qil` / Low-VRAM `sd.cpp`**), multi-vendor GPU & RAM detection, live 7-item `qil doctor` diagnostics, shared model-folder reuse, tunable `--max-vram` limits (`auto` / `3.5` / `4` / `5` / `6` / `8` GB), native desktop file/folder pickers, pure-Python resumable downloads (~13.3 GB, `hf-mirror` China mirror, non-C drive), and a zero-charge **Test Cloud Connection** button—or copy [`.env.example`](.env.example) to `.env`:

```env
# Option 1: Local Qwen-Image-2.1 Classic Engine (8 GB+ NVIDIA GPUs, driver 580+)
NAIWA_QIL_PATH=C:\path\to\qil.exe
# Optional: Low-VRAM Compatible Engine (4-6 GB NVIDIA / AMD / Intel Vulkan) & shared weights dir
NAIWA_SDCPP_PATH=C:\path\to\sdcpp\sd-cli.exe
NAIWA_SDCPP_MODELS_DIR=D:\qwen-image-local\models
# Optional: used by hardware inspection to probe local ComfyUI availability
NAIWA_LOCAL_ENDPOINT=http://127.0.0.1:8188

# Option 2: Cloud Multi-Reference API (OpenAI-compatible /images/edits)
NAIWA_CLOUD_API_BASE=https://api.openai.com/v1
NAIWA_CLOUD_API_KEY=your_local_api_key
NAIWA_CLOUD_MODEL=gpt-image-1

# Optional runtime overrides: persistent user data dir & launcher port
NAIWA_DATA_DIR=D:\NaiwaStudio\studio_data
NAIWA_PORT=8765
```

See [docs/architecture/image-generation-design.md](docs/architecture/image-generation-design.md) and [docs/specs/preset-and-prompt-spec.md](docs/specs/preset-and-prompt-spec.md) for architecture and preset schema details.

---

## 📁 Directory Structure

```text
nawa/
├── desktop.py                   # Native frameless desktop launcher (pywebview + window bridge)
├── build_desktop.py             # Turnkey Windows .exe & portable ZIP builder
├── start.py                     # Browser/headless launcher (zero-dependency .env loader)
├── 启动NaiwaStudio.bat          # Windows launcher script (auto desktop window, supports --browser)
├── requirements.txt             # Minimal core dependencies (Pillow, requests)
├── requirements-desktop.txt     # Desktop & packaging dependencies (pywebview, PyInstaller)
├── .env.example                 # Engine configuration template (no secrets)
├── presets/                     # V2 presets (variants / styles / scenes / actions / params)
├── app/                         # Backend services (incl. logging_setup.py, update_check.py), compiler, engines, captioner & modular zero-build web UI (web/js/, web/css/)
├── assets/                      # Tracked character sheets, style boards, icon, showcase & screenshots
├── docs/                        # Architecture, preset spec & quickstart docs (Chinese)
├── tools/visual_regression/     # 24 fixed-seed prompt snapshot cases & real-image comparison runner
├── tests/                       # Automated tests (hygiene, compiler, snapshot fixtures/, logging, update check, backend, caption, desktop, E2E)
├── .agents/skills/nawa-collab/  # Repository collaboration skill
├── CHANGELOG.md
├── CODE_OF_CONDUCT.md
├── CONTRIBUTING.md
├── COMMIT_CONVENTION.md
├── THIRD_PARTY_LICENSES.txt
└── LICENSE
```

---

## 🤝 Contributing & Verification

Read [CONTRIBUTING.md](CONTRIBUTING.md), [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md), [COMMIT_CONVENTION.md](COMMIT_CONVENTION.md), and [.agents/skills/nawa-collab/SKILL.md](.agents/skills/nawa-collab/SKILL.md) before opening a pull request. Run the full test suite locally:

```bash
python -m unittest discover -s tests -v

# Update prompt snapshot only after intentional compiler output changes
# PowerShell: $env:NAIWA_UPDATE_SNAPSHOT="1"; python -m unittest tests.test_prompt_snapshot; Remove-Item Env:NAIWA_UPDATE_SNAPSHOT

# Visual regression comparison runner (outputs to the git-ignored local directory by default)
python tools/visual_regression/run.py --dry-run
python tools/visual_regression/run.py --limit 1
```

---

## 📄 License & Non-Commercial Notice

- Code, presets, and original style boards are released under the [GNU AGPL-3.0 License](LICENSE).
- Vendored/optionally bundled third-party components (`Phosphor Icons`, `qil.exe`, and `stable-diffusion.cpp` / `ggml`) are licensed under the **MIT License**. Windows portable builds also redistribute Python runtime dependencies (`requests` Apache-2.0, `pywebview` BSD-3-Clause, `Pillow` MIT-CMU, `PyInstaller` GPLv2-or-later w/ bootloader exception, etc.)—see [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt) for full versions, notices, and license texts.
- User-downloaded `Qwen-Image-2.1` model weights are not distributed with this repository and are governed by the **Alibaba Qwen Research License (non-commercial)**.
- **Non-Commercial Fan Creation Notice**: Intended strictly for open-source technical learning and personal, non-commercial meme entertainment. Do not use generated assets for trademark registration or unauthorized commercial exploitation.
