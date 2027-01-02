(function () {
  "use strict";

  const rootEl = document.documentElement;
  const appVersion = rootEl.getAttribute("data-version") || "0.1.3";

  const PREVIEWS = [
    {
      tabId: "tab-chat",
      src: "assets/ui-preview-main.webp",
      altKey: "preview.alt0",
      capKey: "preview.cap0",
    },
    {
      tabId: "tab-workbench",
      src: "assets/ui-preview-result.webp",
      altKey: "preview.alt1",
      capKey: "preview.cap1",
    },
    {
      tabId: "tab-caption",
      src: "assets/ui-preview-caption.webp",
      altKey: "preview.alt2",
      capKey: "preview.cap2",
    },
  ];

  const GALLERY = [
    { src: "assets/showcase/oil_pond_naiwa.webp", nameKey: "gallery.g0Name", styleKey: "gallery.g0Style", altKey: "gallery.g0Alt" },
    { src: "assets/showcase/azure_xiaonaiwa.webp", nameKey: "gallery.g1Name", styleKey: "gallery.g1Style", altKey: "gallery.g1Alt" },
    { src: "assets/showcase/felt_naidan.webp", nameKey: "gallery.g2Name", styleKey: "gallery.g2Style", altKey: "gallery.g2Alt" },
    { src: "assets/showcase/ramen_ukiyoe_naiwa.webp", nameKey: "gallery.g3Name", styleKey: "gallery.g3Style", altKey: "gallery.g3Alt" },
    { src: "assets/showcase/shuimo_naishu.webp", nameKey: "gallery.g4Name", styleKey: "gallery.g4Style", altKey: "gallery.g4Alt" },
    { src: "assets/showcase/picnic_group.webp", nameKey: "gallery.g5Name", styleKey: "gallery.g5Style", altKey: "gallery.g5Alt" },
    { src: "assets/showcase/shuimo_sunglasses_xiaonaiwa.webp", nameKey: "gallery.g6Name", styleKey: "gallery.g6Style", altKey: "gallery.g6Alt" },
    { src: "assets/showcase/clay_nap_naifen.webp", nameKey: "gallery.g7Name", styleKey: "gallery.g7Style", altKey: "gallery.g7Alt" },
    { src: "assets/showcase/riso_cafe_naiwa.webp", nameKey: "gallery.g8Name", styleKey: "gallery.g8Style", altKey: "gallery.g8Alt" },
  ];

  const I18N = {
    zh: {
      "meta.title": "Naiwa Studio 奶蛙抽象梗图工作台",
      "meta.desc": "离线免费画高清奶家族梗图与表情包，三视图锁形象、不锁死背景、配字与生图分离。",
      "nav.aria": "主导航",
      "nav.skip": "跳到正文",
      "nav.preview": "界面实拍",
      "nav.features": "核心亮点",
      "nav.gallery": "样图画廊",
      "nav.download": "下载上手",
      "lang.aria": "语言切换",
      "hero.title": "奶蛙抽象梗图工作台",
      "hero.lead": "离线免费画高清奶家族梗图与表情包，三视图锁形象、不锁死背景、配字与生图分离。",
      "hero.bannerAlt": "Naiwa Studio 奶家族 8 位角色合影海报",
      "cta.download": "下载 Windows 便携包 (v" + appVersion + ")",
      "cta.repo": "查看 GitHub 仓库",
      "preview.title": "打开软件，直接开画",
      "preview.desc": "独立桌面窗口支持深浅双色，一键在极简对话与参数工作台之间切换。",
      "preview.tablistAria": "界面视图切换",
      "preview.tabChat": "对话创作台",
      "preview.tabWorkbench": "多图对比工作台",
      "preview.tabCaption": "后期配字工作坊",
      "preview.alt0": "对话创作台深色模式实拍界面",
      "preview.alt1": "多图对比工作台浅色模式实拍界面",
      "preview.alt2": "后期配字工作坊深色模式实拍界面",
      "preview.cap0": "对话创作台：极简输入框搭配左侧竖排版本条，单张灵感快速出图。",
      "preview.cap1": "多图对比工作台：右侧完整参数栏，一次生成最多 4 张候选图同屏对比。",
      "preview.cap2": "后期配字工作坊：10 套模板、多条文字自由拖拽与划词混排实时预览。",
      "features.title": "专治普通 AI 画梗图的四个痛点",
      "features.desc": "把常用约束提前做进工具里，不用每次反复写又长又玄学的提示词。",
      "features.f1Title": "三视图强锁形象",
      "features.f1Desc": "8 位角色自带纯白标准三视图，无手奶蛋绝不偷长小手，四足奶狗稳住本来体态。",
      "features.f2Title": "画风自由不锁背景",
      "features.f2Desc": "18 套原创画风只借笔触与配色，先铺空白画布重绘新场景，8 档比例随时切换。",
      "features.f3Title": "本地配字清晰不糊",
      "features.f3Desc": "10 套梗图模板、多条文字自由拖拽与竖排排版，中文由本地字体渲染并保留无字原图。",
      "features.f4Title": "离线免费也能接云端",
      "features.f4Desc": "本地显卡可免费离线出图（含低显存兼容模式），无独显电脑也能一键接入云端接口。",
      "gallery.title": "本地实拍样图，未经人工修图",
      "gallery.desc": "全部由内置标准三视图与原创风格参考板直出，点击任意作品可放大查看。",
      "gallery.g0Name": "大奶蛙",
      "gallery.g0Style": "印象派厚涂",
      "gallery.g0Alt": "大奶蛙 印象派厚涂池塘垂钓",
      "gallery.g1Name": "小奶蛙",
      "gallery.g1Style": "晴空微风",
      "gallery.g1Alt": "小奶蛙 晴空微风湖面听歌",
      "gallery.g2Name": "奶蛋",
      "gallery.g2Style": "羊毛毡手作",
      "gallery.g2Alt": "奶蛋 羊毛毡手作山坡晒太阳",
      "gallery.g3Name": "大奶蛙",
      "gallery.g3Style": "浮世绘木刻",
      "gallery.g3Alt": "大奶蛙 浮世绘木刻深夜拉面摊",
      "gallery.g4Name": "奶鼠",
      "gallery.g4Style": "写意水墨",
      "gallery.g4Alt": "奶鼠 写意水墨观远山",
      "gallery.g5Name": "大奶蛙与奶粉",
      "gallery.g5Style": "柔雾晨光多人同框",
      "gallery.g5Alt": "大奶蛙与奶粉 柔雾晨光多人同框野餐",
      "gallery.g6Name": "小奶蛙",
      "gallery.g6Style": "写意水墨戴墨镜",
      "gallery.g6Alt": "小奶蛙 写意水墨戴墨镜叉腰",
      "gallery.g7Name": "奶粉",
      "gallery.g7Style": "黏土定格打盹",
      "gallery.g7Alt": "奶粉 黏土定格壁炉旁裹毛毯打盹",
      "gallery.g8Name": "大奶蛙",
      "gallery.g8Style": "孔版复古印咖啡馆",
      "gallery.g8Alt": "大奶蛙 孔版复古印咖啡馆喝奶茶",
      "cast.title": "内置 8 位奶家族标准角色",
      "cast.desc": "每位角色都配好标准三视图，也支持在软件里两步自创专属新角色入库。",
      "cast.c0Name": "大奶蛙",
      "cast.c0Note": "双足暖黄大肚腩，棕褐手脚",
      "cast.c1Name": "小奶蛙",
      "cast.c1Note": "娇小圆胖无尾，温和微笑",
      "cast.c2Name": "奶蛋",
      "cast.c2Note": "光滑椭圆蛋形，无手无脚",
      "cast.c3Name": "奶鼠",
      "cast.c3Note": "大圆鼠耳，小门牙与卷尾",
      "cast.c4Name": "奶豆",
      "cast.c4Note": "圆球身材配短脚，无手臂",
      "cast.c5Name": "奶狗",
      "cast.c5Note": "四足棕垂耳，上翘暖黄尾",
      "cast.c6Name": "奶猫",
      "cast.c6Note": "四足尖猫耳，弯翘长猫尾",
      "cast.c7Name": "奶粉",
      "cast.c7Note": "柔粉圆润身躯，深灰手脚",
      "download.title": "下载解压，三步开画",
      "download.desc": "Windows 便携包免装环境，打开即可进入配置向导并开始创作。",
      "download.s1Title": "下载 Windows 便携压缩包",
      "download.s1Desc": "点击下方按钮前往 GitHub 官方发布页获取最新版压缩包与校验文件。",
      "download.s2Title": "解压并双击打开程序",
      "download.s2Desc": "解压到任意文件夹，双击 NaiwaStudio.exe（遇未签名提示点仍要运行）。",
      "download.s3Title": "选择本地或云端引擎",
      "download.s3Desc": "跟随首次配置向导一键准备本地离线模型，或直接填入兼容的云端接口密钥。",
      "footer.aria": "相关链接",
      "footer.license": "遵循 GNU AGPL-3.0 开源协议，仅用于开源技术研究与个人非商业娱乐创作。",
      "footer.repo": "GitHub 仓库",
      "footer.releases": "发布历史",
      "footer.quickstart": "快速上手指南",
      "footer.changelog": "更新日志",
      "lightbox.close": "关闭大图",
      "lightbox.prev": "上一张",
      "lightbox.next": "下一张",
    },
    en: {
      "meta.title": "Naiwa Studio | Local Meme & Character Workbench",
      "meta.desc": "Generate crisp Naiwa family memes and stickers offline for free with reference-locked characters, unlocked backgrounds, and local caption rendering.",
      "nav.aria": "Primary navigation",
      "nav.skip": "Skip to main content",
      "nav.preview": "Interface",
      "nav.features": "Features",
      "nav.gallery": "Gallery",
      "nav.download": "Download",
      "lang.aria": "Language switch",
      "hero.title": "Naiwa Studio",
      "hero.lead": "Create crisp Naiwa family memes and stickers offline for free, with locked character identity, free backgrounds, and crisp local captions.",
      "hero.bannerAlt": "Naiwa Studio group poster featuring all 8 family characters",
      "cta.download": "Download Windows Portable (v" + appVersion + ")",
      "cta.repo": "View on GitHub",
      "preview.title": "Open and start drawing right away",
      "preview.desc": "A native desktop window with light and dark themes, switching cleanly between chat and parameter workbench views.",
      "preview.tablistAria": "Interface preview switcher",
      "preview.tabChat": "Chat Composer",
      "preview.tabWorkbench": "Multi-Image Workbench",
      "preview.tabCaption": "Caption Workshop",
      "preview.alt0": "Chat composer dark theme interface screenshot",
      "preview.alt1": "Multi-image comparison workbench light theme screenshot",
      "preview.alt2": "Caption workshop dark theme interface screenshot",
      "preview.cap0": "Chat composer: minimal input tray paired with a vertical version strip for fast single drafts.",
      "preview.cap1": "Multi-image workbench: full parameter panel on the right, comparing up to 4 candidates side by side.",
      "preview.cap2": "Caption workshop: 10 templates, draggable multi-line layers, and live mixed-style preview.",
      "features.title": "Built to fix four common AI meme headaches",
      "features.desc": "Guardrails are built into the workbench so you do not have to fight brittle prompt spells every time.",
      "features.f1Title": "Reference-locked characters",
      "features.f1Desc": "Every character ships with a clean white turnaround sheet. Armless eggs never sprout hands, and quadrupeds keep proper anatomy.",
      "features.f2Title": "Unlocked art backgrounds",
      "features.f2Desc": "18 original style boards transfer brushwork and color only, starting from a blank canvas across 8 aspect ratios.",
      "features.f3Title": "Crisp local captions",
      "features.f3Desc": "10 meme templates with draggable text layers and vertical CJK layout rendered by local fonts, keeping clean originals intact.",
      "features.f4Title": "Offline free or cloud ready",
      "features.f4Desc": "Run free local inference including low-VRAM mode, or connect 10 cloud image API protocols.",
      "gallery.title": "Unretouched local sample renders",
      "gallery.desc": "Generated directly from built-in turnaround sheets and original style boards. Click any image to inspect full size.",
      "gallery.g0Name": "Big Naiwa",
      "gallery.g0Style": "Impressionist Oil",
      "gallery.g0Alt": "Big Naiwa fishing by a pond in impressionist oil style",
      "gallery.g1Name": "Little Naiwa",
      "gallery.g1Style": "Azure Horizon",
      "gallery.g1Alt": "Little Naiwa listening to music by a bright lake",
      "gallery.g2Name": "Naidan",
      "gallery.g2Style": "Needle Felt Craft",
      "gallery.g2Alt": "Naidan sunbathing on a hillside in needle felt craft style",
      "gallery.g3Name": "Big Naiwa",
      "gallery.g3Style": "Ukiyo-e Woodblock",
      "gallery.g3Alt": "Big Naiwa at a late-night ramen stall in ukiyo-e woodblock style",
      "gallery.g4Name": "Naishu",
      "gallery.g4Style": "Ink Wash",
      "gallery.g4Alt": "Naishu gazing at distant mountains in ink wash style",
      "gallery.g5Name": "Big Naiwa & Naifen",
      "gallery.g5Style": "Pastel Mist Group",
      "gallery.g5Alt": "Big Naiwa and Naifen having a picnic in soft morning mist",
      "gallery.g6Name": "Little Naiwa",
      "gallery.g6Style": "Ink Wash Sunglasses",
      "gallery.g6Alt": "Little Naiwa wearing sunglasses with hands on hips in ink wash style",
      "gallery.g7Name": "Naifen",
      "gallery.g7Style": "Clay Stop-Motion Nap",
      "gallery.g7Alt": "Naifen napping wrapped in a blanket beside a fireplace in clay stop-motion style",
      "gallery.g8Name": "Big Naiwa",
      "gallery.g8Style": "Risograph Cafe",
      "gallery.g8Alt": "Big Naiwa drinking milk tea in a risograph retro cafe",
      "cast.title": "8 built-in Naiwa family characters",
      "cast.desc": "Each character includes a standard turnaround sheet, and you can also create custom family members in two steps.",
      "cast.c0Name": "Big Naiwa",
      "cast.c0Note": "Biped warm yellow, dark brown limbs",
      "cast.c1Name": "Little Naiwa",
      "cast.c1Note": "Compact tailless silhouette, gentle smile",
      "cast.c2Name": "Naidan",
      "cast.c2Note": "Smooth oval egg shape, no arms or legs",
      "cast.c3Name": "Naishu",
      "cast.c3Note": "Round mouse ears, bucktooth smile, tail",
      "cast.c4Name": "Naidou",
      "cast.c4Note": "Round sphere with tiny feet, armless",
      "cast.c5Name": "Naigou",
      "cast.c5Note": "Quadruped floppy brown ears, curled tail",
      "cast.c6Name": "Naimao",
      "cast.c6Note": "Quadruped pointed ears, curved long tail",
      "cast.c7Name": "Naifen",
      "cast.c7Note": "Soft pink body with charcoal limbs",
      "download.title": "Unzip and start in three steps",
      "download.desc": "The Windows portable archive requires no Python setup. Launch once to configure your engine.",
      "download.s1Title": "Download the Windows portable zip",
      "download.s1Desc": "Open the official GitHub Releases page below to grab the latest archive and checksum file.",
      "download.s2Title": "Extract and launch the app",
      "download.s2Desc": "Unzip to any folder and run NaiwaStudio.exe. If Windows shows an unsigned warning, choose Run anyway.",
      "download.s3Title": "Pick local or cloud generation",
      "download.s3Desc": "Use the setup wizard to install offline models locally or enter a compatible cloud API key.",
      "footer.aria": "Project links",
      "footer.license": "Licensed under GNU AGPL-3.0 for open research and personal non-commercial meme creation.",
      "footer.repo": "GitHub Repo",
      "footer.releases": "Releases",
      "footer.quickstart": "Quickstart Guide",
      "footer.changelog": "Changelog",
      "lightbox.close": "Close preview",
      "lightbox.prev": "Previous image",
      "lightbox.next": "Next image",
    },
  };

  let currentLang = "zh";
  let currentPreviewIndex = 0;
  let currentGalleryIndex = 0;
  let lastTriggerEl = null;
  let scrollLocked = false;
  let backdropPointerDown = false;

  const headerEl = document.getElementById("site-header");
  const langButtons = Array.prototype.slice.call(document.querySelectorAll(".lang-btn"));
  const previewTabs = Array.prototype.slice.call(document.querySelectorAll(".tab-btn"));
  const previewPanel = document.getElementById("preview-panel");
  const previewImage = document.getElementById("preview-image");
  const previewCaption = document.getElementById("preview-caption");

  const galleryButtons = Array.prototype.slice.call(document.querySelectorAll(".gallery-item"));
  const lightbox = document.getElementById("lightbox");
  const lightboxImage = document.getElementById("lightbox-image");
  const lightboxCaption = document.getElementById("lightbox-caption");
  const lightboxClose = document.getElementById("lightbox-close");
  const lightboxPrev = document.getElementById("lightbox-prev");
  const lightboxNext = document.getElementById("lightbox-next");

  function t(key) {
    const dict = I18N[currentLang] || I18N.zh;
    return Object.prototype.hasOwnProperty.call(dict, key) ? dict[key] : "";
  }

  function formatGalleryLabel(index) {
    const item = GALLERY[index];
    if (!item) return "";
    const sep = currentLang === "zh" ? "：" : ": ";
    return t(item.nameKey) + sep + t(item.styleKey);
  }

  function updateHeaderScroll() {
    if (!headerEl) return;
    headerEl.classList.toggle("is-scrolled", window.scrollY > 12);
  }

  function setPreview(index, moveFocus) {
    const safeIdx = ((index % PREVIEWS.length) + PREVIEWS.length) % PREVIEWS.length;
    currentPreviewIndex = safeIdx;
    const item = PREVIEWS[safeIdx];

    previewTabs.forEach(function (btn, idx) {
      const selected = idx === safeIdx;
      btn.setAttribute("aria-selected", selected ? "true" : "false");
      btn.tabIndex = selected ? 0 : -1;
      if (selected && moveFocus) {
        btn.focus();
      }
    });

    if (previewPanel) {
      previewPanel.setAttribute("aria-labelledby", item.tabId);
    }
    if (previewImage) {
      previewImage.src = item.src;
      previewImage.alt = t(item.altKey);
    }
    if (previewCaption) {
      previewCaption.textContent = t(item.capKey);
    }
  }

  function lockPageScroll() {
    if (scrollLocked) return;
    const scrollbarGap = Math.max(0, window.innerWidth - rootEl.clientWidth);
    rootEl.style.setProperty("--scrollbar-comp", scrollbarGap + "px");
    rootEl.classList.add("is-lightbox-open");
    scrollLocked = true;
  }

  function unlockPageScroll() {
    if (!scrollLocked) return;
    rootEl.classList.remove("is-lightbox-open");
    rootEl.style.removeProperty("--scrollbar-comp");
    scrollLocked = false;
  }

  function updateLightboxContent() {
    const item = GALLERY[currentGalleryIndex];
    if (!item || !lightboxImage || !lightboxCaption) return;
    const label = formatGalleryLabel(currentGalleryIndex);
    lightboxImage.src = item.src;
    lightboxImage.alt = t(item.altKey) || label;
    lightboxCaption.textContent = label;
  }

  function openLightbox(index, triggerEl) {
    if (!lightbox || typeof lightbox.showModal !== "function") return;
    if (!lightbox.open) {
      lastTriggerEl = triggerEl || document.activeElement;
    }
    currentGalleryIndex = ((index % GALLERY.length) + GALLERY.length) % GALLERY.length;
    updateLightboxContent();
    if (!lightbox.open) {
      lightbox.showModal();
      lockPageScroll();
    }
  }

  function stepLightbox(delta) {
    currentGalleryIndex = ((currentGalleryIndex + delta) % GALLERY.length + GALLERY.length) % GALLERY.length;
    updateLightboxContent();
  }

  function closeLightbox() {
    if (lightbox && lightbox.open) {
      lightbox.close();
    }
  }

  function applyLanguage(lang, persist) {
    currentLang = lang === "en" ? "en" : "zh";
    rootEl.lang = currentLang === "en" ? "en" : "zh-CN";
    document.title = t("meta.title");

    const metaDesc = document.querySelector('meta[name="description"]');
    if (metaDesc) metaDesc.setAttribute("content", t("meta.desc"));

    const ogTitle = document.querySelector('meta[property="og:title"]');
    if (ogTitle) ogTitle.setAttribute("content", t("meta.title"));

    const ogDesc = document.querySelector('meta[property="og:description"]');
    if (ogDesc) ogDesc.setAttribute("content", t("meta.desc"));

    langButtons.forEach(function (btn) {
      btn.setAttribute("aria-pressed", btn.getAttribute("data-lang") === currentLang ? "true" : "false");
    });

    document.querySelectorAll("[data-i18n]").forEach(function (el) {
      const key = el.getAttribute("data-i18n");
      const val = t(key);
      if (val) {
        el.textContent = val;
      }
    });

    document.querySelectorAll("[data-i18n-attr]").forEach(function (el) {
      const spec = el.getAttribute("data-i18n-attr") || "";
      spec.split(",").forEach(function (pair) {
        const parts = pair.split(":");
        if (parts.length !== 2) return;
        const attr = parts[0].trim();
        const key = parts[1].trim();
        const val = t(key);
        if (attr && val) {
          el.setAttribute(attr, val);
        }
      });
    });

    setPreview(currentPreviewIndex, false);
    if (lightbox && (lightbox.open || (lightboxCaption && lightboxCaption.textContent))) {
      updateLightboxContent();
    }

    if (persist) {
      try {
        window.localStorage.setItem("naiwa_site_lang", currentLang);
      } catch (_err) {
        // Ignore storage errors in restricted contexts
      }
    }
  }

  // Bind events
  window.addEventListener("scroll", updateHeaderScroll, { passive: true });
  updateHeaderScroll();

  langButtons.forEach(function (btn) {
    btn.addEventListener("click", function () {
      applyLanguage(btn.getAttribute("data-lang") || "zh", true);
    });
  });

  previewTabs.forEach(function (btn, idx) {
    btn.addEventListener("click", function () {
      setPreview(idx, false);
    });
    btn.addEventListener("keydown", function (ev) {
      if (ev.altKey || ev.ctrlKey || ev.metaKey) return;
      if (ev.key === "ArrowRight") {
        ev.preventDefault();
        setPreview(idx + 1, true);
      } else if (ev.key === "ArrowLeft") {
        ev.preventDefault();
        setPreview(idx - 1, true);
      } else if (ev.key === "Home") {
        ev.preventDefault();
        setPreview(0, true);
      } else if (ev.key === "End") {
        ev.preventDefault();
        setPreview(PREVIEWS.length - 1, true);
      }
    });
  });

  galleryButtons.forEach(function (btn) {
    btn.addEventListener("click", function () {
      const idx = parseInt(btn.getAttribute("data-gallery-index") || "0", 10);
      openLightbox(isNaN(idx) ? 0 : idx, btn);
    });
  });

  if (lightboxClose) {
    lightboxClose.addEventListener("click", closeLightbox);
  }
  if (lightboxPrev) {
    lightboxPrev.addEventListener("click", function () {
      stepLightbox(-1);
    });
  }
  if (lightboxNext) {
    lightboxNext.addEventListener("click", function () {
      stepLightbox(1);
    });
  }

  if (lightbox) {
    lightbox.addEventListener("pointerdown", function (ev) {
      backdropPointerDown = ev.target === lightbox;
    });
    lightbox.addEventListener("click", function (ev) {
      if (ev.target === lightbox && backdropPointerDown) {
        closeLightbox();
      }
      backdropPointerDown = false;
    });
    lightbox.addEventListener("cancel", function (ev) {
      ev.preventDefault();
      closeLightbox();
    });
    lightbox.addEventListener("close", function () {
      backdropPointerDown = false;
      unlockPageScroll();
      if (lastTriggerEl && document.contains(lastTriggerEl) && typeof lastTriggerEl.focus === "function") {
        lastTriggerEl.focus();
      }
      lastTriggerEl = null;
    });
    const lightboxFocusable = [lightboxClose, lightboxPrev, lightboxNext].filter(Boolean);
    lightbox.addEventListener("keydown", function (ev) {
      if (ev.key === "Tab" && lightboxFocusable.length > 0) {
        const first = lightboxFocusable[0];
        const last = lightboxFocusable[lightboxFocusable.length - 1];
        const active = document.activeElement;
        const outsideFocusable = lightboxFocusable.indexOf(active) === -1;
        if (ev.shiftKey) {
          if (active === first || outsideFocusable) {
            ev.preventDefault();
            last.focus();
          }
        } else if (active === last || outsideFocusable) {
          ev.preventDefault();
          first.focus();
        }
      } else if (ev.altKey || ev.ctrlKey || ev.metaKey) {
        return;
      } else if (ev.key === "ArrowRight") {
        ev.preventDefault();
        stepLightbox(1);
      } else if (ev.key === "ArrowLeft") {
        ev.preventDefault();
        stepLightbox(-1);
      } else if (ev.key === "Home") {
        ev.preventDefault();
        currentGalleryIndex = 0;
        updateLightboxContent();
      } else if (ev.key === "End") {
        ev.preventDefault();
        currentGalleryIndex = GALLERY.length - 1;
        updateLightboxContent();
      } else if (ev.key === "Escape") {
        ev.preventDefault();
        closeLightbox();
      }
    });
  }

  // Restore saved language preference safely
  try {
    const savedLang = window.localStorage.getItem("naiwa_site_lang");
    if (savedLang === "en" || savedLang === "zh") {
      applyLanguage(savedLang, false);
    }
  } catch (_err) {
    // Default Chinese already rendered in static HTML
  }
})();
