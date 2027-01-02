<div align="center">

<p>
  <img src="assets/hero-banner.png" alt="Naiwa Studio Milk-Frog Family Movie Poster Banner" width="100%" />
</p>

# 🐸 Naiwa Studio · Milk-Frog Abstract Meme Studio

**"Don't ask why it's yellow—the whole Milk-Frog family just moved into your desktop."**

One chubby yellow frog plus 7 round relatives running offline on your PC for free—<br>
No prompt witchcraft · Zero background lock-in · Armless Naidan never sprouts surprise hands · Quadruped Naigou keeps its signature no-nose grin!

**[🌐 Website](https://fu-jumping.github.io/naiwa-studio/)** · **[📦 Download Windows Portable (v0.1.3)](https://github.com/Fu-Jumping/naiwa-studio/releases/latest)** · [✨ Showcase](#-studio-screenshots--real-local-gpu-showcase) · [🧩 Meet the Cast](#-built-in-assets-schema_version-20) · [🚀 Quickstart](#-quickstart-desktop-window-standalone-exe-or-browser) · [简体中文](README.md)

<p>
  <a href="https://github.com/Fu-Jumping/naiwa-studio/releases/latest"><img src="assets/badges/release.svg" height="24" alt="Release v0.1.3" /></a>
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

- **Reference-locked characters**: Each of the 8 characters ships a clean white 3-view sheet that is used as a reference on every run, plus anatomy guardrails so armless characters never sprout hands and quadrupeds never float their props.
- **No background lock-in**: A blank target-ratio canvas goes first, so style boards only lend brushwork, palette and texture; switch freely across 8 aspect ratios (`1:1` to `21:9`).
- **Clean split between Scene Art & Pure-White Stickers**: Switch at the top level between `Scene Art` and `Pure-White Sticker` (a collapsible dropdown on the bottom toolbar in Chat mode, or a segmented toggle at the top of the Workbench inspector). Sticker mode locks the original matte look on pure white `#FFFFFF`, hides style, scene, and prompt-enhance controls, leaves only Action & Expression plus Outfit & Props, and remembers its own aspect ratio (defaults to `1:1`) and draft text separately from Scene Art.
- **Mix styles, scenes, actions & outfits**: 18 original styles, each with 2–3 exclusive scenes (45 total), plus 11 independent action/expression presets and 16 outfit/prop presets (7 wearables + 9 props) usable across both Scene Art and Pure-White Stickers; free-text styles and uploaded reference images also work in Scene Art. When neither a scene nor a description is given, the app picks the style scene that best fits the chosen prop or action (e.g. a fishing rod gets a waterside scene), otherwise the style's signature scene, and the work details show which one was used.
- **Flexible generation modes**: 1 / 2 / 4 variations per run, multi-character sets, 2–4 character group shots, and a 2-step wizard for creating your own `Nai-XX` character.
- **Captions kept separate from generation**: 10 meme templates, up to 5 draggable text layers, vertical Chinese text, inline size/color/font styling and batch captioning—rendered locally so text never turns into gibberish, with clean originals always kept. Also burns crisp captions onto MP4 videos and looping GIFs while preserving original audio.
- **Local works library & Trash safety**: Works and favorites stay on your machine; filter, batch-manage and export ZIP packs. Deleting works moves them into a **7-day soft-delete Trash** with restore and verified permanent purge to prevent accidental loss of paid images or videos.
- **Two generation routes**: Fully offline, free local `Qwen-Image-2.1` (Classic `qil.exe` for 8 GB+ NVIDIA; Low-VRAM `sd-cli.exe` for 4–6 GB NVIDIA, AMD and Intel GPUs, sharing the same ~13.3 GB weights), or **10 cloud image protocol modes** (OpenAI `/images/edits` & `/images/generations`, SiliconFlow, Volcengine Ark / BytePlus Seedream, Zhipu CogView, OpenRouter / chat-completions image wrappers, Google Gemini native & `/v1beta` reverse proxies, Alibaba Cloud DashScope / QwenCloud International, BFL Flux, Fal.ai, remote ComfyUI, and Pollinations) with unified real-time endpoint preview, read-only model list fetching, multi-key pool rotation, and paste-import. See [Engine Configuration](#-engine-configuration-guided-setup-one-click-install-or-env).
- **Optional Character LoRA Enhancement**: Supports drop-in per-character `.safetensors` LoRA weights (~80 MB each, not bundled in this repo). When a matching LoRA is installed, solo local generations automatically run zero-reference Character LoRA inference via `sd-cli.exe` (`--lora-apply-mode forward`), unlocking dynamic poses, back/extreme angles, cross-style generalization, and crisp in-image Chinese text; toggle **Auto First / Reference Only**, open the `loras/` folder, or import `.safetensors` files with header & prefix validation under **Settings → Generation Engine → Character LoRA**. Multi-character group shots and characters without a LoRA automatically fall back to the standard 3-view reference route, and each work's detail panel records which mode was used.
- **Cloud Video & Meme GIF Generation**: Turn any still work into a video or create directly from text across **4 providers / 44 active 2026 models** (Alibaba Cloud Model Studio Wan 16, MiniMax Hailuo Video 14, Volcengine Ark / BytePlus Seedance 12, OpenAI `/v1/videos` compatible 2) plus **8 anatomy-safe motion presets**, covering `I2V`, `FL2V`, `R2V`, and `T2V`. **User-controlled duration (1–45s)** follows each model's native range: short clips (`≤ 8s` default) auto-output **MP4 + looping GIF**, while longer videos deliver MP4 first with an in-app **Clip to GIF** tool. Video jobs run on an independent background worker that never blocks image generation, alongside a **pending recovery jobs panel** (list, retry, or dismiss interrupted/cross-provider records) and **desktop quit confirmation** while tasks are active; core runtime dependencies stay lightweight (`Pillow`, `requests`, `PySocks`, `truststore`, `brotli`, `zstandard`—no heavy ML frameworks).
- **Easy troubleshooting**: Redacted local logs, one-click diagnostics export in Settings, and an optional new-version prompt.

---

## 🧩 Built-In Assets (`schema_version: "2.0"`)

- **8 Core Characters (`presets/variants.json`)**: `naiwa` (Big Naiwa), `xiaonaiwa` (Little Naiwa), `naidan` (Naidan, armless), `naishu` (Naishu), `naidou` (Naidou, armless), `naigou` (Naigou, quadruped), `naimao` (Naimao, quadruped), `naifen` (Naifen).
  - Character presets support an optional `lora` metadata block (`naiwa` comes pre-configured with trigger word and prefix rules); drop-in `.safetensors` weights placed under `loras/` are auto-detected.
- **18 Original Style Worlds & 45 Style-Scoped Scenes (`presets/styles.json`, `presets/scenes.json`; 46 entries including `free`)**:
  - *Photography (`photo`, 6)*: `azure_horizon`, `amber_noir_film`, `retro_ccd_flash`, `pastel_mist`, `cobalt_gallery`, `biscuit_softbox`.
  - *Classic Painting (`painting`, 4)*: `impressionist_oil`, `shuimo_ink`, `luminous_watercolor` (Luminous Watercolor / 澄光水彩), `baroque_chiaroscuro` (Baroque Chiaroscuro / 巴洛克明暗).
  - *Printmaking (`print`, 4)*: `ukiyoe_woodblock`, `risograph_zine`, `cyanotype_blueprint` (Cyanotype Blueprint / 蓝晒植物印), `art_nouveau_litho` (Art Nouveau Litho / 新艺术石版).
  - *Craft & Future (`craft`, 4)*: `needle_felt_craft`, `neon_rain_cyber`, `clay_stopmotion` (Clay Stop-Motion / 黏土定格), `pixel_16bit` (16-Bit Pixel Art / 像素复古风).
  - Each style is paired with 2–3 exclusive environment-only scenes (`45` total, plus `free`).
- **11 Independent Action & Expression Presets (`presets/actions.json`, 12 entries including `none`)**: Pure poses and expressions—`wave_hello`, `facepalm_sigh`, `thumbs_up_wink`, `point_dramatic`, `hands_on_hips`, `hands_behind`, `blank_stare`, `sleepy_doze`, `tired_slump`, `happy_cheer`, `teary_sad`, plus `none`.
- **16 Independent Outfit & Prop Presets (`presets/outfits.json`, 17 entries including `none`)**: 7 wearables (`wear`) and 9 props (`prop`) compatible with both Scene Art and Pure-White Stickers, automatically coordinated with character anatomy and hand usage to avoid extra arms or floating props.
- **8 Aspect Ratios & Multi-Count (`presets/params.json`)**: `1:1` (1024×1024), `3:4` (896×1184), `4:3` (1184×896), `2:3` (832×1248), `3:2` (1248×832), `9:16` (768×1344), `16:9` (1344×768), `21:9` (1536×640); `1 / 2 / 4` count; `turbo` / `base` quality.

---

## 🚀 Quickstart (Desktop Window, Standalone `.exe`, or Browser)

> **Just want to jump in?** Windows users can grab the pre-built [v0.1.3 Portable ZIP from GitHub Releases](https://github.com/Fu-Jumping/naiwa-studio/releases/latest) (includes both local engines, the Caption Studio, plus diagnostics export and update notifications—unzip and double-click `NaiwaStudio.exe`, no Python required; click **More info → Run anyway** if SmartScreen prompts for the unsigned `.exe`).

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

This embeds the Windows `PerMonitorV2` DPI manifest, automatically bundles MIT-licensed `qil.exe` (~5.2 MB) and `sd-cli.exe` (~33 MB Vulkan) into `dist/NaiwaStudio/` when found locally (with `LICENSE` and `THIRD_PARTY_LICENSES.txt` covering `qwen-image-local`, `stable-diffusion.cpp`, and `ggml`; pass `--no-bundle-qil`, `--no-bundle-sdcpp`, `--qil-path`, `--sdcpp-path`, or `--fetch-thirdparty` to customize or fetch pinned upstream binaries), and outputs `dist/NaiwaStudio/NaiwaStudio.exe`, `dist/NaiwaStudio-v<version>-Windows-Portable.zip`, and its `.sha256` checksum sidecar (git-ignored). Optional LGPL-2.1-or-later FFmpeg (for GIF conversion, segment clipping, and video captioning) is NOT bundled in the portable ZIP and can be installed on demand inside Settings. On a brand-new Windows PC, users simply unzip, launch `NaiwaStudio.exe`, and click **Settings → Generation Engine → One-Click Install**—8 GB+ NVIDIA GPUs (driver 580+) install the isolated `qil` runtime and weights, while 4–6 GB NVIDIA / AMD / Intel Vulkan GPUs download the shared ~13.3 GB weights directly for `sd-cli.exe` (resumable, with `hf-mirror` China mirror & Turbo 8-step options, no Python/CUDA/ComfyUI needed). In `.exe` mode, user creations and settings persist safely in `%LOCALAPPDATA%\NaiwaStudio\studio_data` across upgrades (or place an empty `portable.flag` next to `NaiwaStudio.exe` to keep `studio_data/` beside the executable).

### Option 3: Minimal Browser Mode (Cross-Platform, 6 Lightweight Dependencies)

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

Configure directly in the **Setup Wizard** or **Settings → Generation Engine**—featuring a local runner selector (**Auto / Classic `qil` / Low-VRAM `sd.cpp`**), multi-vendor GPU & RAM detection, live 7-item `qil doctor` diagnostics, shared model-folder reuse, tunable `--max-vram` limits (`auto` / `3.5` / `4` / `5` / `6` / `8` GB), native desktop file/folder pickers, pure-Python resumable downloads (~13.3 GB, `hf-mirror` China mirror, non-C drive), **10 cloud image protocol modes** (OpenAI Edits/Generations/Chat, SiliconFlow, Volcengine Ark / BytePlus Seedream, Zhipu CogView, Google Gemini native & `/v1beta` reverse proxy, Alibaba Cloud DashScope / QwenCloud International, BFL Flux, Fal.ai, remote ComfyUI, Pollinations) with paste-import (cURL / `.env` / JSON), unified real-time endpoint preview (with copy & reset buttons), read-only model list sync, multi-key pool rotation, and a zero-charge **Test Cloud Connection** button—or copy [`.env.example`](.env.example) to `.env` (which also documents `NAIWA_SDCPP_BACKEND`, `NAIWA_DISABLE_UPDATE_CHECK`, and `NAIWA_CF_ACCESS_CLIENT_ID`, `NAIWA_CF_ACCESS_CLIENT_SECRET`, `NAIWA_CF_ACCESS_ALLOWED_ORIGINS`—these three Cloudflare Access variables currently apply only to downloading generated media files and require `NAIWA_CF_ACCESS_ALLOWED_ORIGINS` to be set; leaving it blank sends them to no domain):

- **Character LoRA (Optional)**: Under **Settings → Generation Engine → Character LoRA**, switch between **Auto First** and **Reference Only**, open `<models_dir>/loras/` (or `<data_dir>/loras/`), or import `.safetensors` weights directly (header-validated, 512 MB cap).
- **Cloud Video API & Optional FFmpeg**: Under **Settings → Generation Engine → Video API**, pick from Alibaba Cloud Model Studio Wan, MiniMax Hailuo Video, Volcengine Ark / BytePlus Seedance, or an OpenAI-compatible `/v1/videos` endpoint, check the live endpoint preview, run the zero-charge connectivity test (`happywan` / `happywan-prime` / `wan3.0-video` require your DashScope workspace endpoint URL), manage interrupted records via the **pending recovery jobs panel**, and optionally install the slim LGPL-2.1-or-later FFmpeg build on demand for MP4-to-GIF conversion, segment clipping, and video caption burning (MP4 generation and playback still work without FFmpeg).

```env
# Option 1: Local Qwen-Image-2.1 Classic Engine (8 GB+ NVIDIA GPUs, driver 580+)
NAIWA_QIL_PATH=C:\path\to\qil.exe
# Optional: Low-VRAM Compatible Engine (4-6 GB NVIDIA / AMD / Intel Vulkan), shared weights dir & backend override
NAIWA_SDCPP_PATH=C:\path\to\sdcpp\sd-cli.exe
NAIWA_SDCPP_MODELS_DIR=D:\qwen-image-local\models
NAIWA_SDCPP_BACKEND=
# Optional: used by hardware inspection to probe local ComfyUI availability
NAIWA_LOCAL_ENDPOINT=http://127.0.0.1:8188

# Option 2: Cloud Multi-Protocol Image API (10 protocols, flexible auth & key-pool rotation)
NAIWA_CLOUD_API_BASE=https://api.openai.com/v1
NAIWA_CLOUD_API_KEY=your_local_api_key
NAIWA_CLOUD_MODEL=gpt-image-1

# Option 3: Cloud Video & GIF API (Alibaba DashScope / MiniMax / Volcengine Ark / OpenAI-compatible)
NAIWA_VIDEO_PROVIDER=dashscope_wan
NAIWA_VIDEO_API_BASE=
NAIWA_VIDEO_API_KEY=your_local_video_api_key
NAIWA_VIDEO_MODEL=
# Optional: local FFmpeg executable path (auto-detected if left empty)
NAIWA_FFMPEG_PATH=

# Optional runtime overrides: persistent user data dir, launcher port & update-check toggle
NAIWA_DATA_DIR=D:\NaiwaStudio\studio_data
NAIWA_PORT=8765
NAIWA_DISABLE_UPDATE_CHECK=
```

See [docs/architecture/image-generation-design.md](docs/architecture/image-generation-design.md) and [docs/specs/preset-and-prompt-spec.md](docs/specs/preset-and-prompt-spec.md) for architecture and preset schema details.

---

## 📁 Directory Structure

```text
nawa/
├── desktop.py                   # Native frameless desktop launcher (pywebview + window & quit-confirm bridge)
├── build_desktop.py             # Turnkey Windows .exe & portable ZIP builder
├── start.py                     # Browser/headless launcher (zero-dependency .env loader)
├── 启动NaiwaStudio.bat          # Windows launcher script (auto desktop window, supports --browser)
├── requirements.txt             # Lightweight core dependencies (Pillow, requests, PySocks, truststore, brotli, zstandard)
├── requirements-desktop.txt     # Desktop & packaging dependencies (pywebview, PyInstaller)
├── .env.example                 # Engine configuration template (no secrets)
├── presets/                     # V2 presets (8 JSON files: variants / styles / scenes / actions / outfits / params / image_models / video_models)
├── app/                         # Backend services (incl. cloud_http.py, cloud_image_profiles.py, cloud_import.py, cloud_media.py, cloud_parsers.py, process_registry.py, logging_setup.py, update_check.py, video_backends.py, video_transcoder.py, 7-day Trash, recovery jobs & Range streaming), compiler, engines, captioner & modular zero-build web UI (web/js/, web/css/)
├── assets/                      # Tracked character sheets, style boards, icon, showcase & screenshots
├── site/                        # Bilingual GitHub Pages static website source (HTML / CSS / JS)
├── docs/                        # Architecture, preset spec & quickstart docs (Chinese)
├── tools/                       # Static site builder (build_site.py) & 24 fixed-seed visual regression runner (visual_regression/)
├── tests/                       # Automated tests (hygiene, compiler, snapshot fixtures/, cloud image/video stages, auto-scene, logging, update check, backend, caption, desktop, E2E)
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
- Vendored/optionally bundled third-party components (`Phosphor Icons`, `qil.exe`, and `stable-diffusion.cpp` / `ggml`) are licensed under the **MIT License**. Windows portable builds also redistribute Python runtime dependencies (`requests` Apache-2.0, `pywebview` BSD-3-Clause, `Pillow` MIT-CMU, `PySocks` BSD-3-Clause, `truststore` MIT, `brotli` MIT, `zstandard` BSD-3-Clause, `PyInstaller` GPLv2-or-later w/ bootloader exception, etc.)—see [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt) for full versions, notices, and license texts.
- User-downloaded `Qwen-Image-2.1` model weights are not distributed with this repository and are governed by the **Alibaba Qwen Research License (non-commercial)**.
- Optional user-trained or imported Character LoRA weights (`.safetensors`) derived from `Qwen-Image-2.1` are not distributed with this repository and remain subject to the **Alibaba Qwen Research License (non-commercial research and personal study)**.
- Optional user-downloaded **FFmpeg** (`BtbN/FFmpeg-Builds` LGPL build) is licensed under **GNU LGPL-2.1-or-later** and is NOT distributed with this repository or Windows portable builds. User-configured cloud video APIs (Alibaba Cloud Model Studio Wan, MiniMax Video, Volcengine Ark / BytePlus Seedance, and OpenAI-compatible endpoints) are third-party services governed by each provider's respective terms of service.
- **Non-Commercial Fan Creation Notice**: Intended strictly for open-source technical learning and personal, non-commercial meme entertainment. Do not use generated assets for trademark registration or unauthorized commercial exploitation.
