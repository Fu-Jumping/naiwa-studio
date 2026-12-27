(() => {
  "use strict";

  // =========================================================================
  // Naiwa Studio V2 Production Frontend (Hardened Real Backend + Streaming UX)
  // =========================================================================

  let characters = [];
  let styleWorlds = [];
  let scenePresets = [];
  let actionPresets = [];
  let aspectRatios = ["1:1", "3:4", "4:3", "2:3", "3:2", "9:16", "16:9", "21:9"];
  let sessions = [];
  let environment = null;
  let serverSettings = {};

  const CHANNEL_LABELS = {
    local_qwen: { short: "本地模型", titlebar: "本地模型" },
    cloud_ref: { short: "云端接口", titlebar: "云端接口" },
  };

  const SETTINGS_META = {
    general: { title: "通用", desc: "配置默认界面布局、发送快捷键与应用行为。" },
    appearance: { title: "外观", desc: "切换深色、浅色或跟随系统主题。" },
    smart: { title: "生成协调", desc: "控制场景描述与纯白底、预设光线之间的优先级。" },
    engine: { title: "生图引擎", desc: "统一管理本地模型与云端接口，生成前可随时切换。" },
    storage: { title: "存储与向导", desc: "管理模型与数据目录，或重新运行初始化配置向导。" },
  };

  const VIEW_TITLES = { studio: "创作台", assets: "素材库", works: "作品库" };

  const CAPTION_STYLES_META = [
    { id: "none", label: "无配字", icon: "ph-prohibit", mode: "none", supportsSubText: false, defaultPos: [0.5, 0.5], defaultAlign: "center", defaultFont: "sans", defaultTextColor: "#FFFFFF", defaultAccentColor: "#DC2626", defaultBgOpacity: 0.95, defaultStrokeScale: 0.0, subPlaceholder: "", sampleText: "", sampleSubText: "" },
    { id: "redbar", label: "红底白字", icon: "ph-rectangle", mode: "overlay", supportsSubText: false, defaultPos: [0.0, 0.0], defaultAlign: "left", defaultFont: "sans", defaultTextColor: "#FFFFFF", defaultAccentColor: "#DC2626", defaultBgOpacity: 0.96, defaultStrokeScale: 0.0, subPlaceholder: "", sampleText: "没空忧伤。", sampleSubText: "" },
    { id: "topstroke", label: "顶部描边", icon: "ph-text-t", mode: "overlay", supportsSubText: false, defaultPos: [0.5, 0.02], defaultAlign: "center", defaultFont: "sans", defaultTextColor: "#FFFFFF", defaultAccentColor: "#111318", defaultBgOpacity: 0.95, defaultStrokeScale: 1.0, subPlaceholder: "", sampleText: "表面情绪稳定", sampleSubText: "" },
    { id: "bottom_sub", label: "电影字幕", icon: "ph-subtitles", mode: "overlay", supportsSubText: true, defaultPos: [0.5, 0.93], defaultAlign: "center", defaultFont: "sans", defaultTextColor: "#FACC15", defaultAccentColor: "#111318", defaultBgOpacity: 0.0, defaultStrokeScale: 1.0, subPlaceholder: "第二行吐槽或双语副字幕", sampleText: "有些话，留到天亮再说", sampleSubText: "" },
    { id: "meme_duet", label: "上下双梗字", icon: "ph-arrows-out-line-vertical", mode: "frame", supportsSubText: true, defaultPos: [0.5, 0.5], defaultAlign: "center", defaultFont: "sans", defaultTextColor: "#FFFFFF", defaultAccentColor: "#111318", defaultBgOpacity: 0.95, defaultStrokeScale: 1.0, subPlaceholder: "下半句反转文案", sampleText: "表面认真开会", sampleSubText: "内心已经下班" },
    { id: "bubble", label: "漫画气泡", icon: "ph-chat-circle-text", mode: "overlay", supportsSubText: false, defaultPos: [0.5, 0.08], defaultAlign: "center", defaultFont: "sans", defaultTextColor: "#18181B", defaultAccentColor: "#FFFFFF", defaultBgOpacity: 0.98, defaultStrokeScale: 1.0, subPlaceholder: "", sampleText: "真的假的？", sampleSubText: "" },
    { id: "whitebar", label: "底部白条", icon: "ph-align-bottom", mode: "frame", supportsSubText: false, defaultPos: [0.5, 0.5], defaultAlign: "center", defaultFont: "sans", defaultTextColor: "#111318", defaultAccentColor: "#FFFFFF", defaultBgOpacity: 0.95, defaultStrokeScale: 0.0, subPlaceholder: "", sampleText: "奶生如此，先喝一杯", sampleSubText: "" },
    { id: "blackbar", label: "电影黑边", icon: "ph-film-strip", mode: "frame", supportsSubText: true, defaultPos: [0.5, 0.5], defaultAlign: "center", defaultFont: "serif", defaultTextColor: "#FAF7F2", defaultAccentColor: "#0D0F13", defaultBgOpacity: 0.95, defaultStrokeScale: 0.0, subPlaceholder: "电影感副标题或小字注释", sampleText: "深夜的街角，风刚好吹过来", sampleSubText: "" },
    { id: "polaroid", label: "拍立得留白", icon: "ph-camera", mode: "frame", supportsSubText: true, defaultPos: [0.5, 0.5], defaultAlign: "center", defaultFont: "kaiti", defaultTextColor: "#292524", defaultAccentColor: "#FAF7F2", defaultBgOpacity: 0.95, defaultStrokeScale: 0.0, subPlaceholder: "日期、地点或手写签名", sampleText: "今日份好心情", sampleSubText: "2026 · Naiwa" },
    { id: "burst", label: "爆炸框", icon: "ph-lightning", mode: "overlay", supportsSubText: false, defaultPos: [0.86, 0.14], defaultAlign: "center", defaultFont: "sans", defaultTextColor: "#18181B", defaultAccentColor: "#FACC15", defaultBgOpacity: 0.98, defaultStrokeScale: 1.0, subPlaceholder: "", sampleText: "蚌埠住了！", sampleSubText: "" },
  ];
  const OVERLAY_STYLE_IDS = new Set(["redbar", "topstroke", "bottom_sub", "bubble", "burst"]);
  const FRAME_MODE_STYLE_IDS = new Set(["whitebar", "blackbar", "polaroid"]);
  const FONT_SHORT_LABELS = { sans: "黑体", serif: "宋体", kaiti: "楷体", modern: "等线" };
  const VALID_FONT_IDS = new Set(["sans", "serif", "kaiti", "modern"]);

  const TEXT_COLOR_PRESETS = ["#FFFFFF", "#18181B", "#FACC15", "#FFF7ED", "#DC2626", "#FDE047", "#38BDF8", "#4ADE80", "#F472B6"];
  const ACCENT_COLOR_PRESETS = ["#DC2626", "#111318", "#FFFFFF", "#B91C1C", "#FAF7F2", "#78350F", "#1E3A8A", "#14532D", "#4C1D95"];

  const CAPTION_POS_PRESETS = [
    { x: 0.0, y: 0.0, label: "左上" },
    { x: 0.5, y: 0.0, label: "顶部居中" },
    { x: 1.0, y: 0.0, label: "右上" },
    { x: 0.0, y: 0.5, label: "左侧居中" },
    { x: 0.5, y: 0.5, label: "正中" },
    { x: 1.0, y: 0.5, label: "右侧居中" },
    { x: 0.0, y: 1.0, label: "左下" },
    { x: 0.5, y: 1.0, label: "底部居中" },
    { x: 1.0, y: 1.0, label: "右下" },
  ];

  const CAPTION_PHRASE_CATS = [
    { id: "smart", label: "智能推荐" },
    { id: "work", label: "打工日常" },
    { id: "mood", label: "精神状态" },
    { id: "cinema", label: "电影台词" },
    { id: "food", label: "吃货干饭" },
    { id: "social", label: "社交回复" },
  ];

  const CAPTION_PHRASES = {
    work: [
      "收到，正在装忙",
      "这班就上到这里吧",
      "工位上的灵魂已离线",
      "表面认真开会｜内心已经下班",
      "先别急，我先叹口气",
      "周五下午的眼神最清澈",
      "带薪发呆中，勿扰",
      "改完这一版就去睡觉｜说完天亮了",
      "打工人的嘴，硬得像铁",
      "今日份电量仅剩 1%",
    ],
    mood: [
      "没空忧伤。",
      "稳住，其实我也慌",
      "大脑已清空，勿投喂",
      "假装情绪稳定｜其实想立刻躺平",
      "问题不大，明天再慌",
      "已读，但灵魂没收到",
      "世界很吵，我先静音",
      "看似淡定｜实则已走神十分钟",
      "今日宜放空",
      "别问，问就是还行",
    ],
    cinema: [
      "深夜的街角，风刚好吹过来",
      "有些话，留到天亮再说",
      "灯光亮着，但故事才刚开始",
      "我们都只是路过这座城市",
      "雨停之前，再多坐一会儿",
      "时间走得太快｜连发呆都成了奢侈",
      "这一刻，值得装进相框",
      "奶生如戏，全靠演技",
      "且慢",
      "大梦一场",
    ],
    food: [
      "先干饭，其他免谈",
      "热乎乎的最治愈了",
      "减肥的事明天再说",
      "嘴上说不吃了｜手已经拿起勺子",
      "夜宵是对自己的奖励",
      "今天的快乐是这杯热饮给的",
      "再吃一口，真的最后一口",
      "饭饱神虚",
      "奶茶续命",
      "人间烟火，不过一碗热饭",
    ],
    social: [
      "啊对对对",
      "真的假的？",
      "我也是！",
      "收到，马上撤退",
      "话放这儿了",
      "你猜我信不信｜我选择保持沉默",
      "先笑为敬",
      "好主意，下次一定",
      "让我缓缓",
      "已老实",
    ],
    burst: [
      "蚌埠住了！",
      "好家伙！",
      "破防了",
      "震惊！",
      "绝了！",
      "稳住别慌！",
      "真的假的？",
      "急了急了",
    ],
  };

  const EXTRA_LAYER_SPOTS = [
    { posX: 0.88, posY: 0.34, tailDir: "down-left" },
    { posX: 0.12, posY: 0.72, tailDir: "up-right" },
    { posX: 0.88, posY: 0.78, tailDir: "up-left" },
    { posX: 0.12, posY: 0.28, tailDir: "down-right" },
    { posX: 0.5, posY: 0.84, tailDir: "up-left" },
  ];

  const state = {
    view: "studio",
    layout: "chat",
    assetTab: "characters",
    styleCatFilter: "all",
    activeSettingsTab: "general",
    worksScope: "all",
    worksSearch: "",
    worksCharFilter: "all",
    worksTypeFilter: "all",
    worksSort: "newest",
    worksBatchMode: false,
    worksSelectedIds: new Set(),
    deletedWorkIds: new Set(),
    activeDetailWorkId: null,
    detailContextIds: null,
    activeSessionId: null,
    selectedCharIds: ["naiwa"],
    genMode: "single",
    genCount: 1,
    multiStageView: "grid",
    multiFocusIndex: 0,
    styleMode: "world",
    worldId: "amber_noir_film",
    customStyleText: "",
    styleRefUrl: "",
    styleRefName: "",
    scenePresetId: "rainy_store",
    actionPresetId: "none",
    solidBgRequested: false,
    ratio: "3:4",
    channel: "local_qwen",
    speed: "turbo",
    composerDeckCollapsed: (() => {
      try { return localStorage.getItem("nawa-v2-composer-deck-collapsed") === "true"; } catch (_) { return false; }
    })(),
    composerInputExpanded: false,
    submitKey: "enter",
    autoYieldBg: true,
    autoYieldLight: true,
    inspectSheetCharId: null,
    inspectStyleId: null,
    postCapTargetId: null,
    postCapBatchIds: [],
    postCapBatchContext: "",
    postCapApplyAll: false,
    postCapDraft: null,
    postCapActiveLayerIndex: 0,
    postCapShowOrig: false,
    postCapPhraseCat: "smart",
    postCapPhraseSeed: 0,
    postCapPreviewBoxes: [],
    postCapSelection: null,
    postCapStyle: "none",
    postCapText: "",
    autoPostCaption: { style: "none", text: "", subText: "" },
    detailShowOrig: false,
    ccBaseChar: "naiwa",
    ccPendingName: "",
    ccPendingTrait: "",
    ccPreviewUrl: "",
    // Streaming generation & queue tracking
    activeJob: null,
    queuedJobIds: [],
    isSubmitting: false,
    jobStartedAt: 0,
    lastConflictContext: null,
    pendingUploadReturnToStudio: false,
  };

  const CAPTION_MAX_USER_SPANS = 24;
  const CAPTION_MAX_PERSISTED_SPANS = 64;
  let lastMultiStageSig = "";
  let pollTimer = null;
  let pollSeq = 0;
  let pollAbort = null;
  let pollFailCount = 0;
  const queuedJobRunIds = new Map();
  let wakeLockSentinel = null;
  let enhanceToken = 0;
  let ccPreviewSeq = 0;
  let isSavingCustomChar = false;
  let isApplyingCaption = false;
  let isOnboardingRunning = false;
  let postCapPreviewTimer = null;
  let postCapPreviewAbort = null;
  let postCapPreviewSeq = 0;
  let postCapLoadingTimer = null;
  let postCapPreviewData = null;
  let postCapPendingDrop = false;
  const postCapPendingDropMap = new Map();
  const customHsvState = {
    text: { h: 0, s: 0, v: 1 },
    accent: { h: 0, s: 0.83, v: 0.86 },
  };

  function cpLen(str) {
    return Array.from(String(str || "")).length;
  }

  function utf16ToCpOffset(str, utf16Idx) {
    const s = String(str || "");
    const target = Math.max(0, Math.min(s.length, utf16Idx));
    let cp = 0;
    for (let i = 0; i < target; ) {
      const code = s.codePointAt(i);
      i += code > 0xFFFF ? 2 : 1;
      cp += 1;
    }
    return cp;
  }

  function cpToUtf16Offset(str, cpIdx) {
    const s = String(str || "");
    let cp = 0;
    let i = 0;
    while (i < s.length && cp < cpIdx) {
      const code = s.codePointAt(i);
      i += code > 0xFFFF ? 2 : 1;
      cp += 1;
    }
    return i;
  }

  function cpSlice(str, startCp, endCp) {
    return Array.from(String(str || "")).slice(startCp, endCp).join("");
  }

  function normalizeClientSpans(rawSpans, textStr, maxMerged = CAPTION_MAX_PERSISTED_SPANS) {
    const len = cpLen(textStr);
    if (!len || !Array.isArray(rawSpans) || !rawSpans.length) return [];
    const charScales = new Array(len).fill(1.0);
    const charColors = new Array(len).fill("");
    const charFonts = new Array(len).fill("");
    const charBolds = new Array(len).fill(null);
    for (const seg of rawSpans) {
      if (!seg || typeof seg !== "object") continue;
      if (!Number.isInteger(seg.start) || !Number.isInteger(seg.end)) continue;
      const s = Math.max(0, Math.min(len, seg.start));
      const e = Math.max(0, Math.min(len, seg.end));
      if (s >= e) continue;

      const hasScale = seg.scale !== undefined && seg.scale !== null && Number.isFinite(Number(seg.scale));
      const scaleVal = hasScale ? Math.max(0.4, Math.min(2.5, Number(seg.scale))) : null;

      let hasColor = false;
      let colorVal = "";
      if (Object.prototype.hasOwnProperty.call(seg, "color") && seg.color !== undefined && seg.color !== null) {
        const trimmedCol = String(seg.color).trim();
        if (trimmedCol === "") {
          hasColor = true;
          colorVal = "";
        } else if (/^#[0-9a-fA-F]{6}$/.test(trimmedCol)) {
          hasColor = true;
          colorVal = trimmedCol.toUpperCase();
        }
      }

      let hasFont = false;
      let fontVal = "";
      if (Object.prototype.hasOwnProperty.call(seg, "font") && seg.font !== undefined && seg.font !== null) {
        const trimmedFont = String(seg.font).trim();
        if (trimmedFont === "") {
          hasFont = true;
          fontVal = "";
        } else if (VALID_FONT_IDS.has(trimmedFont)) {
          hasFont = true;
          fontVal = trimmedFont;
        }
      }

      let hasBold = false;
      let boldVal = null;
      if (Object.prototype.hasOwnProperty.call(seg, "bold")) {
        if (seg.bold === null || seg.bold === "") {
          hasBold = true;
          boldVal = null;
        } else if (typeof seg.bold === "boolean") {
          hasBold = true;
          boldVal = seg.bold;
        }
      }

      if (!hasScale && !hasColor && !hasFont && !hasBold) continue;
      for (let i = s; i < e; i++) {
        if (hasScale) charScales[i] = scaleVal;
        if (hasColor) charColors[i] = colorVal;
        if (hasFont) charFonts[i] = fontVal;
        if (hasBold) charBolds[i] = boldVal;
      }
    }
    const merged = [];
    let i = 0;
    while (i < len) {
      const rawSc = charScales[i];
      const isDefSc = Math.abs(rawSc - 1.0) < 0.01;
      const effSc = isDefSc ? 1.0 : Math.round(rawSc * 1000) / 1000;
      const col = charColors[i];
      const fnt = charFonts[i];
      const bld = charBolds[i];
      if (isDefSc && col === "" && fnt === "" && bld === null) { i++; continue; }
      let j = i + 1;
      while (j < len) {
        const jRawSc = charScales[j];
        const jDefSc = Math.abs(jRawSc - 1.0) < 0.01;
        const jEffSc = jDefSc ? 1.0 : Math.round(jRawSc * 1000) / 1000;
        const jCol = charColors[j];
        const jFnt = charFonts[j];
        const jBld = charBolds[j];
        if (
          (jDefSc && jCol === "" && jFnt === "" && jBld === null) ||
          jCol !== col ||
          jFnt !== fnt ||
          jBld !== bld ||
          Math.abs(jEffSc - effSc) >= 0.005
        ) break;
        j++;
      }
      const entry = { start: i, end: j, scale: effSc };
      if (col) entry.color = col;
      if (fnt) entry.font = fnt;
      if (bld !== null) entry.bold = bld;
      merged.push(entry);
      if (merged.length >= maxMerged) break;
      i = j;
    }
    return merged;
  }

  function applyClientSpanPatch(existingSpans, textStr, patchObj) {
    const prevNorm = normalizeClientSpans(existingSpans, textStr, CAPTION_MAX_PERSISTED_SPANS);
    const nextNorm = normalizeClientSpans([...prevNorm, patchObj], textStr, CAPTION_MAX_PERSISTED_SPANS);
    if (nextNorm.length > CAPTION_MAX_USER_SPANS && nextNorm.length > prevNorm.length) {
      showToast(`局部混排片段最多支持 ${CAPTION_MAX_USER_SPANS} 段，请先删除或合并部分片段`);
      return { ok: false, spans: prevNorm };
    }
    return { ok: true, spans: nextNorm };
  }

  function trimSpansForPayload(rawText, rawSpans) {
    const str = String(rawText || "");
    const trimmed = str.trim();
    if (!trimmed || !Array.isArray(rawSpans) || !rawSpans.length) return [];
    const leadMatch = str.match(/^\s*/);
    const leadCp = leadMatch ? cpLen(leadMatch[0]) : 0;
    const tLen = cpLen(trimmed);
    const shifted = rawSpans
      .map((sp) => {
        const item = {
          start: Math.max(0, Math.min(tLen, (sp.start || 0) - leadCp)),
          end: Math.max(0, Math.min(tLen, (sp.end || 0) - leadCp)),
          scale: sp.scale,
        };
        if (sp.color) item.color = sp.color;
        if (sp.font) item.font = sp.font;
        if (typeof sp.bold === "boolean") item.bold = sp.bold;
        return item;
      })
      .filter((sp) => sp.start < sp.end);
    return normalizeClientSpans(shifted, trimmed);
  }

  function reconcileTextSpans(oldStr, newStr, spans) {
    if (!Array.isArray(spans) || !spans.length) return [];
    const oldCps = Array.from(String(oldStr || ""));
    const newCps = Array.from(String(newStr || ""));
    const oldLen = oldCps.length;
    const newLen = newCps.length;
    if (newLen === 0) return [];
    let prefix = 0;
    const minLen = Math.min(oldLen, newLen);
    while (prefix < minLen && oldCps[prefix] === newCps[prefix]) prefix++;
    let suffix = 0;
    while (
      suffix < minLen - prefix &&
      oldCps[oldLen - 1 - suffix] === newCps[newLen - 1 - suffix]
    ) {
      suffix++;
    }
    const oldEnd = oldLen - suffix;
    const delta = newLen - oldLen;
    const next = [];
    const pushMapped = (ns, ne, sp) => {
      if (ne <= ns) return;
      const entry = { start: ns, end: ne, scale: sp.scale };
      if (sp.color) entry.color = sp.color;
      if (sp.font) entry.font = sp.font;
      if (typeof sp.bold === "boolean") entry.bold = sp.bold;
      next.push(entry);
    };
    for (const sp of spans) {
      const s = sp.start;
      const e = sp.end;
      if (e <= prefix) {
        pushMapped(s, e, sp);
      } else if (s >= oldEnd) {
        pushMapped(s + delta, e + delta, sp);
      } else if (s < prefix && e > oldEnd) {
        pushMapped(s, e + delta, sp);
      } else if (s < prefix && e <= oldEnd) {
        pushMapped(s, prefix, sp);
      } else if (s >= prefix && e > oldEnd) {
        pushMapped(prefix + Math.max(0, delta), e + delta, sp);
      }
    }
    return normalizeClientSpans(next, newStr);
  }

  function hexToHsv(hex) {
    const clean = String(hex || "").replace("#", "");
    if (!/^[0-9a-fA-F]{6}$/.test(clean)) return { h: 0, s: 0, v: 1 };
    const r = parseInt(clean.slice(0, 2), 16) / 255;
    const g = parseInt(clean.slice(2, 4), 16) / 255;
    const b = parseInt(clean.slice(4, 6), 16) / 255;
    const max = Math.max(r, g, b);
    const min = Math.min(r, g, b);
    const d = max - min;
    let h = 0;
    if (d !== 0) {
      if (max === r) h = ((g - b) / d + (g < b ? 6 : 0)) * 60;
      else if (max === g) h = ((b - r) / d + 2) * 60;
      else h = ((r - g) / d + 4) * 60;
    }
    return { h: Math.round(h), s: max === 0 ? 0 : d / max, v: max };
  }

  function hsvToHex(h, s, v) {
    const hh = ((Number(h) % 360) + 360) % 360;
    const ss = Math.max(0, Math.min(1, Number(s)));
    const vv = Math.max(0, Math.min(1, Number(v)));
    const c = vv * ss;
    const x = c * (1 - Math.abs(((hh / 60) % 2) - 1));
    const m = vv - c;
    let r = 0, g = 0, b = 0;
    if (hh < 60) [r, g, b] = [c, x, 0];
    else if (hh < 120) [r, g, b] = [x, c, 0];
    else if (hh < 180) [r, g, b] = [0, c, x];
    else if (hh < 240) [r, g, b] = [0, x, c];
    else if (hh < 300) [r, g, b] = [x, 0, c];
    else [r, g, b] = [c, 0, x];
    const to2 = (n) => Math.round((n + m) * 255).toString(16).padStart(2, "0");
    return `#${to2(r)}${to2(g)}${to2(b)}`.toUpperCase();
  }

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function escHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeAssetUrl(url) {
    const clean = String(url || "").trim();
    if (/^(assets|data)\/[a-zA-Z0-9_./-]+$/.test(clean) && !clean.includes("..")) {
      return clean;
    }
    return "assets/showcase/rainy_store_naiwa.png";
  }

  function formatElapsed(startMs) {
    if (!startMs) return "";
    const sec = Math.max(0, Math.floor((Date.now() - startMs) / 1000));
    const mm = String(Math.floor(sec / 60)).padStart(2, "0");
    const ss = String(sec % 60).padStart(2, "0");
    return ` · 已耗时 ${mm}:${ss}`;
  }

  async function apiJson(url, options = {}) {
    const opts = {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    };
    const resp = await fetch(url, opts);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `请求失败（HTTP ${resp.status}）`);
    }
    return data;
  }

  async function acquireWakeLockIfEnabled() {
    if (serverSettings.prevent_sleep === false || !navigator.wakeLock?.request) return;
    try {
      if (!wakeLockSentinel) {
        wakeLockSentinel = await navigator.wakeLock.request("screen");
        wakeLockSentinel.addEventListener("release", () => { wakeLockSentinel = null; });
      }
    } catch (_) {}
  }

  async function releaseWakeLock() {
    if (!wakeLockSentinel) return;
    try { await wakeLockSentinel.release(); } catch (_) {}
    wakeLockSentinel = null;
  }

  function getChar(id) {
    return characters.find((c) => c.id === id) || characters[0] || { id: "naiwa", name: "大奶蛙", thumb_path: "assets/characters/naiwa/front.png", sheet_path: "assets/characters/naiwa/sheet.png" };
  }

  function getWorld(id) {
    return styleWorlds.find((w) => w.id === id) || styleWorlds[0] || { id: "amber_noir_film", name: "琥珀夜胶片", board_path: "assets/styles/amber_noir_film.jpg" };
  }

  function getActiveSession() {
    return sessions.find((s) => s.id === state.activeSessionId) || sessions[0] || null;
  }

  function getActiveRun() {
    const s = getActiveSession();
    if (!s || !s.runs || !s.runs.length) return { id: "empty", kind: "single", items: [] };
    const idx = Math.max(0, Math.min(s.activeRunIndex || 0, s.runs.length - 1));
    s.activeRunIndex = idx;
    return s.runs[idx];
  }

  function getSelectedChars() {
    const found = state.selectedCharIds.map((id) => characters.find((c) => c.id === id)).filter(Boolean);
    return found.length ? found : (characters[0] ? [characters[0]] : []);
  }

  function isBatchOutputActive() {
    return state.genMode === "batch" && state.selectedCharIds.length >= 2;
  }

  function isGroupOutputActive() {
    return state.genMode === "group" && state.selectedCharIds.length >= 2;
  }

  function getWorkDisplayUrl(item) {
    return safeAssetUrl(item?.captionedImage || item?.image || "assets/showcase/rainy_store_naiwa.png");
  }

  function getCaptionStyleMeta(styleId) {
    return CAPTION_STYLES_META.find((m) => m.id === styleId) || CAPTION_STYLES_META[0];
  }

  function isOverlayCaptionStyle(styleId) {
    return OVERLAY_STYLE_IDS.has(styleId);
  }

  function styleSupportsSubText(styleId) {
    return Boolean(getCaptionStyleMeta(styleId).supportsSubText);
  }

  function normalizeCaptionStyleId(rawStyle) {
    const clean = String(rawStyle || "none").trim();
    const mapped = clean === "ink_stamp" ? "burst" : clean;
    return CAPTION_STYLES_META.some((m) => m.id === mapped) ? mapped : "none";
  }

  function getWorkCaptionActive(item) {
    if (!item) return false;
    if (item.captionedImage) return true;
    const cfg = item.captionConfig;
    if (cfg && typeof cfg === "object") {
      const st = normalizeCaptionStyleId(cfg.style || item.captionStyle || "none");
      const txt = String(cfg.text || item.captionText || "").trim();
      const sub = String(cfg.subText || "").trim();
      if (st !== "none" && (txt || (st === "meme_duet" && sub))) return true;
      if (Array.isArray(cfg.extraLayers) && cfg.extraLayers.some((l) => String(l?.text || "").trim())) return true;
    }
    const legacySt = normalizeCaptionStyleId(item.captionStyle || "none");
    return Boolean(legacySt !== "none" && String(item.captionText || "").trim());
  }

  function isAutoPostCaptionActive() {
    return Boolean(state.autoPostCaption && state.autoPostCaption.style !== "none");
  }

  function isLightHexColor(hex) {
    const clean = String(hex || "").replace("#", "");
    if (!/^[0-9a-fA-F]{6}$/.test(clean)) return false;
    const r = parseInt(clean.slice(0, 2), 16);
    const g = parseInt(clean.slice(2, 4), 16);
    const b = parseInt(clean.slice(4, 6), 16);
    return (0.299 * r + 0.587 * g + 0.114 * b) / 255 > 0.62;
  }

  function resolveEffectiveLayerText(layer, isPrimary = true) {
    const style = layer?.style || "none";
    if (style === "none") return { text: "", subText: "" };
    const meta = getCaptionStyleMeta(style);
    const rawText = String(layer?.text || "").trim().slice(0, isPrimary ? 160 : 120);
    const rawSub = isPrimary ? String(layer?.subText || "").trim().slice(0, 120) : "";
    if (isPrimary && style === "meme_duet") {
      if (!rawText && !rawSub) {
        return { text: meta.sampleText, subText: meta.sampleSubText };
      }
      return { text: rawText, subText: rawSub };
    }
    if (isPrimary && style === "polaroid") {
      if (!rawText && !rawSub) {
        return { text: meta.sampleText, subText: meta.sampleSubText };
      }
      if (!rawText) {
        return { text: meta.sampleText, subText: rawSub };
      }
      return { text: rawText, subText: rawSub };
    }
    return {
      text: rawText || meta.sampleText,
      subText: rawSub,
    };
  }

  function createDefaultLayerProps(style = "none") {
    const meta = getCaptionStyleMeta(normalizeCaptionStyleId(style));
    return {
      style: meta.id,
      text: "",
      fontFamily: meta.defaultFont,
      fontBold: false,
      fontScale: 1.0,
      align: meta.defaultAlign,
      posX: meta.defaultPos[0],
      posY: meta.defaultPos[1],
      textColor: "",
      accentColor: "",
      bgOpacity: meta.defaultBgOpacity,
      strokeScale: meta.defaultStrokeScale ?? 0.0,
      textDir: "horizontal",
      frameMode: "append",
      tailDir: "down-left",
      textSpans: [],
      subTextSpans: [],
    };
  }

  function cloneCaptionConfig(rawCfg, fallbackStyle = "none", fallbackText = "") {
    const src = rawCfg && typeof rawCfg === "object" ? rawCfg : {};
    const style = normalizeCaptionStyleId(src.style || fallbackStyle || "none");
    const base = createDefaultLayerProps(style);
    const extras = Array.isArray(src.extraLayers)
      ? src.extraLayers.slice(0, 4).map((l, i) => {
          const mappedLst = normalizeCaptionStyleId(l?.style);
          const lst = OVERLAY_STYLE_IDS.has(mappedLst) ? mappedLst : "bubble";
          const lb = createDefaultLayerProps(lst);
          const lText = String(l?.text || "");
          return {
            id: String(l?.id || `layer-${Date.now()}-${i}`),
            style: lst,
            text: lText,
            fontFamily: ["sans", "serif", "kaiti", "modern"].includes(l?.fontFamily) ? l.fontFamily : lb.fontFamily,
            fontBold: Boolean(l?.fontBold),
            fontScale: Number.isFinite(Number(l?.fontScale)) ? Math.max(0.5, Math.min(2.0, Number(l.fontScale))) : 1.0,
            align: ["left", "center", "right"].includes(l?.align) ? l.align : lb.align,
            posX: Number.isFinite(Number(l?.posX)) ? Math.max(0, Math.min(1, Number(l.posX))) : lb.posX,
            posY: Number.isFinite(Number(l?.posY)) ? Math.max(0, Math.min(1, Number(l.posY))) : lb.posY,
            textColor: /^#[0-9a-fA-F]{6}$/.test(String(l?.textColor || "")) ? String(l.textColor).toUpperCase() : "",
            accentColor: /^#[0-9a-fA-F]{6}$/.test(String(l?.accentColor || "")) ? String(l.accentColor).toUpperCase() : "",
            bgOpacity: Number.isFinite(Number(l?.bgOpacity)) ? Math.max(0, Math.min(1, Number(l.bgOpacity))) : lb.bgOpacity,
            strokeScale: Number.isFinite(Number(l?.strokeScale)) ? Math.max(0, Math.min(2.5, Number(l.strokeScale))) : lb.strokeScale,
            textDir: l?.textDir === "vertical" ? "vertical" : "horizontal",
            tailDir: ["down-left", "down-right", "up-left", "up-right", "none"].includes(l?.tailDir) ? l.tailDir : "down-left",
            textSpans: normalizeClientSpans(l?.textSpans, lText),
          };
        })
      : [];
    const mainText = src.text !== undefined ? String(src.text || "") : String(fallbackText || "");
    const mainSub = String(src.subText || "");
    return {
      style,
      text: mainText,
      subText: mainSub,
      fontFamily: ["sans", "serif", "kaiti", "modern"].includes(src.fontFamily) ? src.fontFamily : base.fontFamily,
      fontBold: Boolean(src.fontBold),
      fontScale: Number.isFinite(Number(src.fontScale)) ? Math.max(0.5, Math.min(2.0, Number(src.fontScale))) : 1.0,
      align: ["left", "center", "right"].includes(src.align) ? src.align : base.align,
      posX: Number.isFinite(Number(src.posX)) ? Math.max(0, Math.min(1, Number(src.posX))) : base.posX,
      posY: Number.isFinite(Number(src.posY)) ? Math.max(0, Math.min(1, Number(src.posY))) : base.posY,
      textColor: /^#[0-9a-fA-F]{6}$/.test(String(src.textColor || "")) ? String(src.textColor).toUpperCase() : "",
      accentColor: /^#[0-9a-fA-F]{6}$/.test(String(src.accentColor || "")) ? String(src.accentColor).toUpperCase() : "",
      bgOpacity: Number.isFinite(Number(src.bgOpacity)) ? Math.max(0, Math.min(1, Number(src.bgOpacity))) : base.bgOpacity,
      strokeScale: Number.isFinite(Number(src.strokeScale)) ? Math.max(0, Math.min(2.5, Number(src.strokeScale))) : base.strokeScale,
      textDir: src.textDir === "vertical" ? "vertical" : "horizontal",
      frameMode: src.frameMode === "overlay" ? "overlay" : "append",
      tailDir: ["down-left", "down-right", "up-left", "up-right", "none"].includes(src.tailDir) ? src.tailDir : "down-left",
      textSpans: normalizeClientSpans(src.textSpans, mainText),
      subTextSpans: normalizeClientSpans(src.subTextSpans, mainSub),
      extraLayers: extras,
    };
  }

  function isCaptionDraftActive(cfg) {
    if (!cfg) return false;
    const primaryActive = cfg.style !== "none";
    const extraActive = Array.isArray(cfg.extraLayers) && cfg.extraLayers.some((l) => OVERLAY_STYLE_IDS.has(l?.style));
    return primaryActive || extraActive;
  }

  function buildPayloadFromDraft(cfg) {
    const cleanExtras = (cfg.extraLayers || [])
      .filter((l) => OVERLAY_STYLE_IDS.has(l?.style))
      .slice(0, 4)
      .map((l) => {
        const hasRealText = String(l.text || "").trim() !== "";
        const resolved = resolveEffectiveLayerText(l, false);
        const lDef = getCaptionStyleMeta(l.style);
        return {
          id: l.id,
          style: l.style,
          text: resolved.text,
          fontFamily: l.fontFamily,
          fontBold: Boolean(l.fontBold),
          fontScale: Math.max(0.5, Math.min(2.0, Number(l.fontScale) || 1.0)),
          align: l.align,
          posX: Math.round(Math.max(0, Math.min(1, Number(l.posX))) * 10000) / 10000,
          posY: Math.round(Math.max(0, Math.min(1, Number(l.posY))) * 10000) / 10000,
          textColor: l.textColor || "",
          accentColor: l.accentColor || "",
          bgOpacity: Math.round(Math.max(0, Math.min(1, Number(l.bgOpacity))) * 1000) / 1000,
          strokeScale: Math.round(Math.max(0, Math.min(2.5, Number.isFinite(Number(l.strokeScale)) ? Number(l.strokeScale) : (lDef.defaultStrokeScale ?? 0))) * 1000) / 1000,
          textDir: l.textDir === "vertical" ? "vertical" : "horizontal",
          tailDir: l.tailDir || "down-left",
          textSpans: hasRealText ? trimSpansForPayload(l.text, l.textSpans) : [],
        };
      })
      .filter((l) => l.text !== "");

    if (cfg.style === "none" && cleanExtras.length === 0) {
      return { captionStyle: "none", captionText: "", captionConfig: null };
    }

    const primaryActive = cfg.style !== "none";
    const hasRealMain = String(cfg.text || "").trim() !== "";
    const hasRealSub = String(cfg.subText || "").trim() !== "";
    const resolvedPrimary = primaryActive ? resolveEffectiveLayerText(cfg, true) : { text: "", subText: "" };
    const normStyle = primaryActive ? cfg.style : "none";
    const pDef = getCaptionStyleMeta(normStyle);
    const normCfg = {
      style: normStyle,
      text: resolvedPrimary.text,
      subText: resolvedPrimary.subText,
      fontFamily: cfg.fontFamily,
      fontBold: Boolean(cfg.fontBold),
      fontScale: Math.max(0.5, Math.min(2.0, Number(cfg.fontScale) || 1.0)),
      align: cfg.align,
      posX: Math.round(Math.max(0, Math.min(1, Number(cfg.posX))) * 10000) / 10000,
      posY: Math.round(Math.max(0, Math.min(1, Number(cfg.posY))) * 10000) / 10000,
      textColor: cfg.textColor || "",
      accentColor: cfg.accentColor || "",
      bgOpacity: Math.round(Math.max(0, Math.min(1, Number(cfg.bgOpacity))) * 1000) / 1000,
      strokeScale: Math.round(Math.max(0, Math.min(2.5, Number.isFinite(Number(cfg.strokeScale)) ? Number(cfg.strokeScale) : (pDef.defaultStrokeScale ?? 0))) * 1000) / 1000,
      textDir: cfg.textDir === "vertical" ? "vertical" : "horizontal",
      frameMode: cfg.frameMode === "overlay" ? "overlay" : "append",
      tailDir: cfg.tailDir || "down-left",
      textSpans: (primaryActive && hasRealMain) ? trimSpansForPayload(cfg.text, cfg.textSpans) : [],
      subTextSpans: (primaryActive && hasRealSub) ? trimSpansForPayload(cfg.subText, cfg.subTextSpans) : [],
      extraLayers: cleanExtras,
    };
    const sendText = normStyle === "none" ? "" : (resolvedPrimary.text || (normStyle === "meme_duet" ? resolvedPrimary.subText : ""));
    return { captionStyle: normStyle, captionText: sendText, captionConfig: normCfg };
  }

  function syncRangeTrackVars(input) {
    if (!input) return;
    input.style.setProperty("--control-value", input.value);
    input.style.setProperty("--attr-min", input.min || "0");
    input.style.setProperty("--attr-max", input.max || "100");
  }

  function announceCaption(msg) {
    const region = $("#caption-live-region");
    if (region) region.textContent = msg;
  }

  async function copyImageToClipboard(imageUrl) {
    if (!imageUrl) return;
    const url = safeAssetUrl(imageUrl);
    if (!navigator.clipboard?.write || typeof window.ClipboardItem === "undefined") {
      showToast("当前浏览器不支持直接复制图片，请点击保存下载");
      return;
    }
    try {
      const resp = await fetch(url);
      if (!resp.ok) throw new Error("图片加载失败");
      const rawBlob = await resp.blob();
      let pngBlob = rawBlob;
      if (rawBlob.type !== "image/png") {
        const bmp = await createImageBitmap(rawBlob);
        const canvas = document.createElement("canvas");
        try {
          canvas.width = bmp.width;
          canvas.height = bmp.height;
          canvas.getContext("2d").drawImage(bmp, 0, 0);
        } finally {
          bmp.close?.();
        }
        pngBlob = await new Promise((resolve, reject) => {
          canvas.toBlob((b) => (b ? resolve(b) : reject(new Error("转换失败"))), "image/png");
        });
      }
      await navigator.clipboard.write([new ClipboardItem({ "image/png": pngBlob })]);
      showToast("已复制图片到剪贴板");
    } catch (_) {
      try {
        const img = new Image();
        img.crossOrigin = "anonymous";
        await new Promise((resolve, reject) => {
          img.onload = resolve;
          img.onerror = reject;
          img.src = url;
        });
        const canvas = document.createElement("canvas");
        canvas.width = img.naturalWidth;
        canvas.height = img.naturalHeight;
        canvas.getContext("2d").drawImage(img, 0, 0);
        const pngBlob = await new Promise((resolve, reject) => {
          canvas.toBlob((b) => (b ? resolve(b) : reject(new Error("转换失败"))), "image/png");
        });
        await navigator.clipboard.write([new ClipboardItem({ "image/png": pngBlob })]);
        showToast("已复制图片到剪贴板");
      } catch (err) {
        showToast("复制失败，请点击保存按钮下载图片");
      }
    }
  }

  /** Merge server sessions while preserving each session's currently viewed run ID in memory. */
  function mergeSessionsFromServer(freshSessions, focusSessionId = null, focusRunId = null) {
    const prevRunIds = new Map();
    sessions.forEach((s) => {
      const r = (s.runs || [])[s.activeRunIndex || 0];
      if (r?.id) prevRunIds.set(s.id, r.id);
    });

    sessions = (freshSessions || []).map((s) => {
      const runs = s.runs || [];
      let desiredRunId = (s.id === focusSessionId && focusRunId) ? focusRunId : prevRunIds.get(s.id);
      if (desiredRunId) {
        const foundIdx = runs.findIndex((r) => r.id === desiredRunId);
        if (foundIdx >= 0) {
          s.activeRunIndex = foundIdx;
        } else {
          s.activeRunIndex = Math.max(0, Math.min(s.activeRunIndex || 0, Math.max(0, runs.length - 1)));
        }
      } else {
        s.activeRunIndex = Math.max(0, Math.min(s.activeRunIndex || 0, Math.max(0, runs.length - 1)));
      }
      return s;
    });

    // Prune stale selected work IDs against existing works
    const existingIds = new Set(getAllWorks().map((w) => w.id));
    for (const wid of [...state.worksSelectedIds]) {
      if (!existingIds.has(wid)) state.worksSelectedIds.delete(wid);
    }
  }

  function switchRunInActiveSession(newIdx) {
    const sess = getActiveSession();
    if (!sess || !sess.runs?.length) return;
    const clamped = Math.max(0, Math.min(newIdx, sess.runs.length - 1));
    sess.activeRunIndex = clamped;
    state.multiStageView = "grid";
    state.multiFocusIndex = 0;
    lastMultiStageSig = "";
    syncStudioUI();
  }

  function setGenMode(mode) {
    state.genMode = mode;
    if (mode === "single") {
      state.selectedCharIds = [state.selectedCharIds[0] || getChar("naiwa").id];
    } else {
      if (mode === "group" && state.selectedCharIds.length > 4) {
        state.selectedCharIds = state.selectedCharIds.slice(0, 4);
        showToast("多人同框最多支持 4 位角色，已保留前 4 位");
      }
      if (state.selectedCharIds.length < 2) {
        const second = characters.find((c) => !state.selectedCharIds.includes(c.id));
        if (second) state.selectedCharIds = [...state.selectedCharIds, second.id];
        showToast(mode === "batch" ? "已进入套图模式，点选更多角色可一次生成整套" : "已进入多人同框模式（最多 4 位角色共同入镜）");
      }
    }
    renderCharacterSelectors();
    syncStudioUI();
  }

  function getAllWorks() {
    const list = [];
    sessions.forEach((sess) => {
      (sess.runs || []).forEach((run, rIdx) => {
        const items = run.items || [];
        const rawKind = run.kind || (items.length > 1 ? "batch" : "single");
        const isBatch = items.length > 1;
        const effectiveKind = isBatch ? rawKind : "single";
        items.forEach((item) => {
          const ids = Array.isArray(item.charIds) && item.charIds.length ? item.charIds : [item.charId];
          const charName = ids.map((id) => getChar(id).name).join(" + ");
          const world = getWorld(sess.worldId);
          const worldName =
            sess.styleMode === "world"
              ? world.name
              : sess.styleMode === "custom"
                ? (sess.customStyleText ? `自定义：${sess.customStyleText.slice(0, 12)}` : "自定义风格")
                : "风格参考图";
          list.push({
            id: item.id,
            item,
            run,
            runIdx: rIdx,
            sess,
            runKind: effectiveKind,
            isBatch,
            batchLabel: effectiveKind === "batch" ? "套图" : effectiveKind === "multi" ? "多张" : "",
            batchCount: items.length,
            charName,
            worldName,
            createdAt: run.createdAt || 0,
          });
        });
      });
    });
    return list;
  }

  function findWorkById(workId) {
    return getAllWorks().find((w) => w.id === workId) || null;
  }

  // =========================================================================
  // Toast (Top-Layer Nested-Dialog Stack Safe!) & Dialog Helpers
  // =========================================================================
  let toastTimer = null;
  const openDialogStack = [];

  function getTopmostOpenDialog() {
    for (let i = openDialogStack.length - 1; i >= 0; i--) {
      if (openDialogStack[i]?.open) return openDialogStack[i];
      openDialogStack.splice(i, 1);
    }
    const fallback = $$("dialog.app-dialog[open]");
    return fallback.length ? fallback[fallback.length - 1] : null;
  }

  function openDialogModal(dialog) {
    if (!dialog || dialog.open) return;
    const idx = openDialogStack.indexOf(dialog);
    if (idx >= 0) openDialogStack.splice(idx, 1);
    openDialogStack.push(dialog);
    dialog.showModal();
    restoreToastHost();
  }

  function showToast(msg, actionLabel, onAction) {
    const toast = $("#app-toast");
    if (!toast) return;
    // Reparent toast inside ACTUAL topmost open modal <dialog> (open-order stack, not DOM order!)
    const topDlg = getTopmostOpenDialog();
    const host = topDlg || $("#toast-region");
    if (host && toast.parentElement !== host) {
      host.appendChild(toast);
    }

    $("#toast-message").textContent = msg;
    const actBtn = $("#toast-action-btn");
    if (actionLabel && onAction) {
      actBtn.textContent = actionLabel;
      actBtn.hidden = false;
      actBtn.onclick = () => {
        toast.hidePopover?.();
        onAction();
      };
    } else {
      actBtn.hidden = true;
      actBtn.onclick = null;
    }
    try {
      if (toast.matches(":popover-open")) toast.hidePopover?.();
      toast.showPopover?.();
    } catch (_) {}
    if (typeof document.ariaNotify === "function") document.ariaNotify(msg);
    else $("#sr-live").textContent = msg;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      if (!toast.contains(document.activeElement)) toast.hidePopover?.();
    }, 4400);
  }

  function restoreToastHost() {
    const toast = $("#app-toast");
    const region = $("#toast-region");
    if (!toast || !region) return;
    const host = getTopmostOpenDialog() || region;
    if (toast.parentElement !== host) {
      const wasOpen = toast.matches(":popover-open");
      host.appendChild(toast);
      if (wasOpen) {
        try { toast.showPopover?.(); } catch (_) {}
      }
    }
  }

  let supportsDisplayTransition;
  function canTransitionDisplay() {
    if (supportsDisplayTransition !== undefined) return supportsDisplayTransition;
    if (!window.CSS?.supports?.("transition-behavior", "allow-discrete") || !document.body) return false;
    const probe = document.createElement("div");
    probe.style.cssText = "transition: display 1s allow-discrete !important; display: block;";
    document.body.appendChild(probe);
    getComputedStyle(probe).display;
    probe.style.display = "none";
    supportsDisplayTransition = getComputedStyle(probe).display === "block";
    probe.remove();
    return supportsDisplayTransition;
  }

  function closeDialogSmooth(dialog) {
    if (!dialog || !dialog.open) return Promise.resolve();
    if (matchMedia("(prefers-reduced-motion: reduce)").matches || !canTransitionDisplay()) {
      dialog.close();
      restoreToastHost();
      return Promise.resolve();
    }
    return new Promise((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        dialog.removeEventListener("transitionend", onEnd);
        clearTimeout(fallback);
        restoreToastHost();
        resolve();
      };
      const onEnd = (e) => { if (e.target === dialog) finish(); };
      dialog.addEventListener("transitionend", onEnd);
      const fallback = setTimeout(finish, 340);
      dialog.close();
    });
  }

  function setupDialogsAndPopovers() {
    $$("dialog.app-dialog").forEach((dialog) => {
      dialog.addEventListener("close", () => {
        const idx = openDialogStack.indexOf(dialog);
        if (idx >= 0) openDialogStack.splice(idx, 1);
        restoreToastHost();
      });
      if ("closedBy" in dialog) return;
      dialog.addEventListener("click", (e) => {
        if (e.target === dialog) closeDialogSmooth(dialog);
      });
    });

    $$("[data-close-dialog]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.dataset.closeDialog;
        const dlg = id ? document.getElementById(id) : btn.closest("dialog");
        closeDialogSmooth(dlg);
      });
    });

    const supportsAnchor = CSS.supports("position-area", "block-start");
    const activePopoverTriggers = new Map();
    let dynAnchorUid = 1;

    const positionPopoverFallback = (pop, trigger) => {
      if (!pop || !trigger) return;
      const r = trigger.getBoundingClientRect();
      const pw = pop.offsetWidth || Math.min(350, window.innerWidth - 24);
      const ph = pop.offsetHeight || 240;
      const left = Math.max(12, Math.min(r.left, window.innerWidth - pw - 12));
      const preferAbove = !pop.classList.contains("wb-popover");
      let top = preferAbove ? r.top - ph - 8 : r.bottom + 8;
      if (top < 52) top = Math.min(window.innerHeight - ph - 12, r.bottom + 8);
      if (top + ph > window.innerHeight - 12) top = Math.max(52, r.top - ph - 8);
      pop.style.position = "fixed";
      pop.style.left = `${Math.round(left)}px`;
      pop.style.top = `${Math.round(top)}px`;
    };

    document.addEventListener("click", (e) => {
      const trigger = e.target.closest?.("[popovertarget]:not([popovertargetaction='hide'])");
      if (!trigger) return;
      const popId = trigger.getAttribute("popovertarget");
      const pop = popId ? document.getElementById(popId) : null;
      if (!pop || !pop.classList.contains("anchored-popover")) return;
      if (!trigger.id) trigger.id = `pop-dyn-trig-${dynAnchorUid++}`;
      activePopoverTriggers.set(pop.id, trigger);
      if (supportsAnchor) {
        const anchorName = `--anchor-${trigger.id}`;
        trigger.style.anchorName = anchorName;
        pop.style.positionAnchor = anchorName;
      }
    }, true);

    $$("[popover].anchored-popover").forEach((pop) => {
      pop.addEventListener("toggle", (e) => {
        const isOpen = e.newState === "open";
        $$(`[popovertarget="${pop.id}"]`).forEach((t) => t.setAttribute("aria-expanded", "false"));
        const activeTrigger = activePopoverTriggers.get(pop.id) || $(`[popovertarget="${pop.id}"]`);
        if (isOpen && activeTrigger) {
          activeTrigger.setAttribute("aria-expanded", "true");
          if (!supportsAnchor) positionPopoverFallback(pop, activeTrigger);
        }
      });
    });

    // Pre-assign initial anchor names for static triggers
    $$("[popovertarget]:not([popovertargetaction='hide'])").forEach((trigger) => {
      const pop = document.getElementById(trigger.getAttribute("popovertarget"));
      if (!pop || !pop.classList.contains("anchored-popover")) return;
      if (supportsAnchor && trigger.id && !pop.style.positionAnchor) {
        const anchorName = `--anchor-${trigger.id}`;
        trigger.style.anchorName = anchorName;
        pop.style.positionAnchor = anchorName;
      }
    });
  }

  function applyCaptionOverlay(el, item) {
    if (!el) return;
    if (item && item.captionedImage && el.dataset.skipIfRendered === "true") {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    const cfg = item?.captionConfig && typeof item.captionConfig === "object" ? item.captionConfig : null;
    let style = cfg?.style || item?.captionStyle || "none";
    let text = String(cfg?.text !== undefined ? cfg.text : (item?.captionText || "")).trim();
    let subText = String(cfg?.subText || "").trim();
    if ((style === "none" || (!text && !(style === "meme_duet" && subText))) && Array.isArray(cfg?.extraLayers)) {
      const firstExtra = cfg.extraLayers.find((l) => l && l.style && l.style !== "none" && String(l.text || "").trim());
      if (firstExtra) {
        style = firstExtra.style;
        text = String(firstExtra.text || "").trim();
        subText = "";
      }
    }
    if (style === "none" || (!text && !(style === "meme_duet" && subText))) {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    el.hidden = false;
    el.dataset.style = style;
    el.textContent = "";
    if (style === "meme_duet") {
      const top = document.createElement("span");
      top.textContent = text;
      const bot = document.createElement("span");
      bot.textContent = subText;
      el.append(top, bot);
    } else if (subText && (style === "bottom_sub" || style === "blackbar" || style === "polaroid")) {
      el.textContent = text ? `${text}\n${subText}` : subText;
    } else {
      el.textContent = text;
    }
  }

  function renderConflictBanner() {
    const banner = $("#studio-conflict-banner");
    const list = $("#studio-conflict-list");
    const ctx = state.lastConflictContext;
    const sess = getActiveSession();
    if (!ctx || !ctx.conflicts?.length || (sess && ctx.sessionId && ctx.sessionId !== sess.id)) {
      banner.hidden = true;
      list.textContent = "";
      return;
    }
    banner.hidden = false;
    list.textContent = "";
    ctx.conflicts.forEach((c) => {
      const row = document.createElement("div");
      row.className = "conflict-banner-item";
      const msgSpan = document.createElement("span");
      msgSpan.textContent = c.message;
      row.appendChild(msgSpan);
      if (c.override_key) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "mini-action-btn";
        btn.textContent = c.override_label || "按原设置重画";
        btn.addEventListener("click", async () => {
          const prevCtx = state.lastConflictContext;
          const overridePayload = { ...ctx.payload, replaceActive: true };
          if (c.override_key === "force_solid_bg") overridePayload.forceSolidBg = true;
          if (c.override_key === "force_preset_lighting") overridePayload.forcePresetLighting = true;
          if (c.override_key === "use_base_quality") overridePayload.quality = "base";
          state.lastConflictContext = null;
          renderConflictBanner();
          const ok = await runRealGeneration(overridePayload);
          if (!ok && !state.lastConflictContext) {
            state.lastConflictContext = prevCtx;
            renderConflictBanner();
          }
        });
        row.appendChild(btn);
      }
      list.appendChild(row);
    });
  }

  // =========================================================================
  // Settings & Environment Sync
  // =========================================================================
  async function persistSettingPatch(patch, onRollback = null) {
    const prev = { ...serverSettings };
    Object.assign(serverSettings, patch);
    try {
      const updated = await apiJson("/api/settings", { method: "PUT", body: JSON.stringify(patch) });
      serverSettings = updated;
      return true;
    } catch (err) {
      serverSettings = prev;
      if (onRollback) onRollback(prev);
      showToast(`保存设置失败：${err.message}`);
      return false;
    }
  }

  function getSelectedLocalEngineMode() {
    return document.querySelector("#setting-local-engine-seg .mini-seg-btn.active")?.dataset.localEngine
      || serverSettings.local_backend_mode
      || "auto";
  }

  function syncLocalEngineModeVisibility(mode) {
    const m = mode || getSelectedLocalEngineMode();
    const qilRow = $("#local-qil-path-row");
    const sdGroup = $("#sdcpp-settings-group");
    if (qilRow) qilRow.hidden = m === "sdcpp";
    if (sdGroup) sdGroup.hidden = m === "qil";
  }

  function hydrateEngineInputsFromSettings() {
    const cloudUrl = $("#cloud-url-input");
    const cloudModel = $("#cloud-model-input");
    const cloudKey = $("#cloud-key-input");
    const qilInput = $("#local-qil-path-input");
    const sdInput = $("#local-sdcpp-path-input");
    const sdModelsInput = $("#local-sdcpp-models-dir-input");
    const sdVramSel = $("#local-sdcpp-vram-select");
    const clearKeyBtn = $("#clear-cloud-key-btn");
    const mode = serverSettings.local_backend_mode || "auto";
    $$("#setting-local-engine-seg .mini-seg-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.localEngine === mode);
    });
    if (cloudUrl) cloudUrl.value = serverSettings.cloud_api_base || "";
    if (cloudModel) cloudModel.value = serverSettings.cloud_model || "gpt-image-1";
    if (cloudKey) {
      cloudKey.value = "";
      cloudKey.placeholder = serverSettings.cloud_api_key_set
        ? `已配置密钥（${serverSettings.cloud_api_key_masked}），留空则保持不变`
        : "请输入 API Key（未配置）";
    }
    if (clearKeyBtn) clearKeyBtn.hidden = !serverSettings.cloud_api_key_set;
    if (qilInput) {
      // Only show user-saved explicit path in value; show auto-detected path in placeholder!
      qilInput.value = serverSettings.saved_local_qil_path || "";
      qilInput.placeholder = environment?.qil_path
        ? `自动检测到：${environment.qil_path}（留空即自动使用）`
        : "例如：D:\\qwen-image-local\\qil.exe（留空自动查找）";
    }
    if (sdInput) {
      sdInput.value = serverSettings.saved_local_sdcpp_path || "";
      sdInput.placeholder = environment?.sdcpp_path
        ? `自动检测到：${environment.sdcpp_path}（留空即自动使用）`
        : "例如：D:\\qwen-image-local\\sdcpp\\sd-cli.exe（留空自动查找）";
    }
    if (sdModelsInput) {
      sdModelsInput.value = serverSettings.saved_local_sdcpp_models_dir || "";
      const detectedModelsDir = environment?.sdcpp_models?.models_dir || "";
      sdModelsInput.placeholder = detectedModelsDir
        ? `自动复用：${detectedModelsDir}（留空即自动复用）`
        : "例如：D:\\qwen-image-local\\models（留空自动复用）";
    }
    if (sdVramSel) {
      sdVramSel.value = serverSettings.local_sdcpp_vram_gb || "auto";
    }
    syncLocalEngineModeVisibility(mode);
  }

  function syncEnvironmentUI(hydrateInputs = false) {
    if (!environment) return;
    const gpu = environment.gpu || {};
    const primaryGpu = environment.primary_gpu || gpu;
    const disk = environment.disk || {};
    const doc = environment.qil_doctor || null;
    const sdModels = environment.sdcpp_models || null;
    const effEngine = environment.effective_local_engine || "none";
    const prefEngine = environment.preferred_install_engine || effEngine;
    const ramNote = environment.system_ram_gb > 0 ? ` · 内存 ${environment.system_ram_gb} GB` : "";
    const gpuText = primaryGpu.detected
      ? `${primaryGpu.name} · ${primaryGpu.vram_gb && !primaryGpu.vram_capped_4gb ? `${primaryGpu.vram_gb} GB 显存` : "Vulkan 兼容显卡"}${ramNote}`
      : `未检测到可用显卡${ramNote}`;
    const statusTextBase = environment.local_status_text || gpuText;
    const igpuInlineWarn =
      environment.sdcpp_entry_igpu_warning && effEngine !== "qil" && !/核显|集成显卡/.test(statusTextBase)
        ? "（入门核显本地生图极慢且易超时，建议优先使用云端接口）"
        : "";
    $("#setting-gpu-status-text").textContent = `${statusTextBase}${igpuInlineWarn}`;

    const badge = $("#setting-local-badge");
    badge.classList.remove("ok", "warn");
    if (environment.local_ready) {
      badge.textContent = effEngine === "sdcpp" ? "低显存已就绪" : "已就绪";
      badge.classList.add("ok");
    } else if (prefEngine === "sdcpp" && environment.sdcpp_eligible) {
      badge.textContent = environment.sdcpp_found ? "待补齐模型" : "可安装低显存版";
      badge.classList.add("warn");
    } else if (environment.qil_found) {
      badge.textContent = "待补齐模型";
      badge.classList.add("warn");
    } else {
      badge.textContent = "未检测到";
    }

    const chkEl = $("#setting-qil-checklist");
    if (chkEl) {
      if (effEngine === "sdcpp" && sdModels) {
        const missing = (sdModels.missing_items || []).slice(0, 3);
        const dirNote = sdModels.models_dir ? ` · 模型目录：${sdModels.models_dir}` : "";
        chkEl.textContent = environment.sdcpp_models_ready
          ? `低显存权重：${sdModels.installed_count}/${sdModels.total_count} 项就绪（显存上限 ${environment.sdcpp_recommended_vram_gb} GB）${dirNote}`
          : `低显存权重：${sdModels.installed_count}/${sdModels.total_count}，缺少：${missing.join("、")}`;
        chkEl.hidden = false;
      } else if (doc && doc.total_count > 0) {
        const missing = (doc.missing_items || []).slice(0, 3);
        const dirNote = doc.models_dir ? ` · 模型目录：${doc.models_dir}` : "";
        chkEl.textContent = environment.qil_ready
          ? `体检通过：${doc.installed_count}/${doc.total_count} 项组件就绪${dirNote}`
          : `组件进度：${doc.installed_count}/${doc.total_count}，缺少：${missing.join("、")}`;
        chkEl.hidden = false;
      } else if (environment.qil_path) {
        chkEl.textContent = `当前程序：${environment.qil_path}`;
        chkEl.hidden = false;
      } else {
        chkEl.hidden = true;
      }
    }

    // Show one-click local runtime + model install box when active preferred engine needs setup
    const installBox = $("#local-install-box");
    if (installBox) {
      const needQilInstall = prefEngine === "qil" && environment.qil_found && !environment.qil_ready;
      const needSdcppInstall = prefEngine === "sdcpp" && environment.sdcpp_eligible && !environment.sdcpp_ready;
      installBox.hidden = !(needQilInstall || needSdcppInstall);
      const dirInput = $("#install-models-dir-input");
      if (dirInput && !dirInput.value.trim() && (environment.recommended_install_dir || environment.recommended_models_dir)) {
        dirInput.value = environment.recommended_install_dir || environment.recommended_models_dir;
      }
      const headEl = $("#local-install-heading");
      const startBtn = $("#install-local-models-btn");
      if (needSdcppInstall) {
        if (headEl) {
          const dlNote = sdModels?.download_text ? `预计还需下载约 ${sdModels.download_text}` : "预计需下载约 13.3 GB";
          headEl.textContent = `低显存兼容安装目录（无需 Python/CUDA，与经典引擎共用权重；${dlNote}，支持断点续传）`;
        }
        if (startBtn) startBtn.textContent = "一键安装低显存引擎与模型";
      } else {
        if (headEl) {
          const dlNote = doc?.download_text ? `预计还需下载约 ${doc.download_text}` : "预计需下载约 17 GB";
          headEl.textContent = `一键安装目录（运行环境 + 权重统一存放于此，不占 C 盘；${dlNote}，支持断点续传）`;
        }
        if (startBtn) startBtn.textContent = "一键安装运行环境与模型";
      }
      const probBox = $("#local-doctor-problems");
      if (probBox) {
        const probs = [];
        if (needSdcppInstall) {
          if (environment.sdcpp_entry_igpu_warning) {
            probs.push("检测到入门级核显，本地生图极慢且易超时，强烈建议优先使用云端接口");
          }
          if (environment.sdcpp_low_ram_warning) {
            probs.push("当前系统内存低于 16 GB，使用低显存兼容引擎时出图可能明显变慢");
          }
        } else {
          probs.push(...(doc?.problems || []));
          if (environment.sdcpp_entry_igpu_warning && effEngine !== "qil") {
            probs.push("检测到入门级核显，本地生图极慢且易超时，强烈建议优先使用云端接口");
          }
        }
        if (probs.length > 0) {
          probBox.textContent = probs.join("；");
          probBox.hidden = false;
        } else {
          probBox.hidden = true;
        }
      }
      const chkGrid = $("#local-doctor-checklist");
      if (chkGrid) {
        const list = needSdcppInstall ? (sdModels?.checklist || []) : (doc?.checklist || []);
        chkGrid.textContent = "";
        if (list.length > 0) {
          list.forEach((it) => {
            const chip = document.createElement("span");
            chip.className = `doc-chip${it.ok ? " ok" : ""}`;
            chip.textContent = `${it.ok ? "✓" : "○"} ${it.label}`;
            chkGrid.appendChild(chip);
          });
          chkGrid.hidden = false;
        } else {
          chkGrid.hidden = true;
        }
      }
    }

    const cloudBadge = $("#setting-cloud-badge");
    if (cloudBadge) {
      cloudBadge.textContent = environment.cloud_configured ? "已配置" : "未配置";
      cloudBadge.classList.toggle("ok", !!environment.cloud_configured);
    }

    $("#setting-data-dir-pill").textContent = environment.data_dir || "_local/studio_data";

    $("#onboard-scan-gpu").textContent = primaryGpu.detected
      ? `${primaryGpu.name} · ${primaryGpu.vram_gb && !primaryGpu.vram_capped_4gb ? `${primaryGpu.vram_gb} GB` : "Vulkan 兼容"}${ramNote}`
      : `无可用显卡${ramNote}`;
    $("#onboard-scan-disk").textContent = `${disk.recommended_drive || "默认目录"}（剩余 ${disk.recommended_free_gb ?? "--"} GB）`;
    const scanEng = $("#onboard-scan-engine");
    if (environment.local_ready) {
      scanEng.textContent = effEngine === "sdcpp" ? "低显存兼容引擎与权重已就绪" : "本地千问与权重已就绪";
      scanEng.classList.add("ok-text");
    } else if (prefEngine === "sdcpp" && environment.sdcpp_eligible) {
      scanEng.textContent = environment.sdcpp_found ? "已找到 sd-cli.exe（待下载权重）" : "可一键安装低显存兼容版";
      scanEng.classList.remove("ok-text");
    } else if (environment.qil_found) {
      scanEng.textContent = "已找到 qil.exe（待下载模型）";
      scanEng.classList.remove("ok-text");
    } else if (environment.cloud_configured) {
      scanEng.textContent = "已配置云端多图参考接口";
      scanEng.classList.add("ok-text");
    } else {
      scanEng.textContent = "尚未配置本地或云端引擎（请按下方路线完成配置）";
      scanEng.classList.remove("ok-text");
    }

    const onboardLocalBadge = $("#onboard-local-badge");
    if (onboardLocalBadge) {
      onboardLocalBadge.classList.remove("ok", "warn");
      if (environment.local_ready) {
        onboardLocalBadge.textContent = effEngine === "sdcpp" ? "低显存就绪" : "已就绪";
        onboardLocalBadge.classList.add("ok");
      } else if (prefEngine === "sdcpp" && environment.sdcpp_eligible) {
        onboardLocalBadge.textContent = "支持低显存版";
        onboardLocalBadge.classList.add("warn");
      } else if (environment.qil_found) {
        onboardLocalBadge.textContent = "待补模型";
        onboardLocalBadge.classList.add("warn");
      } else if (environment.can_run_local) {
        onboardLocalBadge.textContent = "显卡满足条件";
        onboardLocalBadge.classList.add("warn");
      } else {
        onboardLocalBadge.textContent = "未检测到";
      }
    }
    const onboardCloudBadge = $("#onboard-cloud-badge");
    if (onboardCloudBadge) {
      onboardCloudBadge.textContent = environment.cloud_configured ? "已配置" : "轻薄本首选";
      onboardCloudBadge.classList.toggle("ok", !!environment.cloud_configured);
    }

    if (hydrateInputs) hydrateEngineInputsFromSettings();
    syncChannelUI();
  }

  function isChannelConfigured(channel) {
    if (!environment) return true;
    if (channel === "local_qwen") return Boolean(environment.local_ready);
    if (channel === "cloud_ref") return Boolean(environment.cloud_configured);
    return false;
  }

  function syncChannelUI() {
    const info = CHANNEL_LABELS[state.channel] || CHANNEL_LABELS.local_qwen;
    const ready = isChannelConfigured(state.channel);
    const tb = $("#engine-label");
    if (tb) tb.textContent = info.titlebar;
    const dot = $("#engine-status-dot");
    if (dot) dot.classList.toggle("warn", !ready);
    const engBtn = $("#open-engine-btn");
    if (engBtn) {
      engBtn.title = ready
        ? `当前引擎：${info.titlebar}（已就绪，点击切换或配置）`
        : `当前引擎：${info.titlebar}（尚未配置完成，点击立即配置）`;
    }
    $("#chat-channel-label").textContent = info.short;
    $("#wb-channel-select").value = state.channel;
    $$("#channel-list .popover-option").forEach((o) => o.classList.toggle("active", o.dataset.channel === state.channel));
    $$("[data-engine-choice]").forEach((c) => c.classList.toggle("active", c.dataset.engineChoice === state.channel));
  }

  function syncStyleRefPreviews() {
    const hasRef = Boolean(state.styleRefUrl);
    const popImg = $("#style-ref-preview");
    const popPh = $("#style-ref-placeholder");
    if (popImg && popPh) {
      if (hasRef) {
        popImg.src = safeAssetUrl(state.styleRefUrl);
        popImg.hidden = false;
        popPh.textContent = state.styleRefName || "已选风格参考图";
      } else {
        popImg.hidden = true;
        popImg.removeAttribute("src");
        popPh.textContent = "点击选择本地风格参考图";
      }
    }
    const wbWrap = $("#wb-style-ref-preview-wrap");
    const wbImg = $("#wb-style-ref-preview");
    const wbName = $("#wb-style-ref-name");
    if (wbWrap && wbImg && wbName) {
      if (hasRef) {
        wbImg.src = safeAssetUrl(state.styleRefUrl);
        wbName.textContent = state.styleRefName || "已选风格参考图";
        wbWrap.hidden = false;
      } else {
        wbWrap.hidden = true;
      }
    }
  }

  function setComposerSlotState(slotId, active, text, clearBtnId) {
    const slot = document.getElementById(slotId);
    if (!slot) return;
    slot.classList.toggle("active", Boolean(active));
    const mainBtn = slot.querySelector(".slot-main-btn");
    const textEl = slot.querySelector(".slot-text");
    const plusEl = slot.querySelector(".slot-plus");
    const clearBtn = clearBtnId ? document.getElementById(clearBtnId) : slot.querySelector(".slot-clear-btn");
    if (textEl) textEl.textContent = text;
    if (mainBtn && !mainBtn.dataset.keepTitle) mainBtn.title = text;
    if (plusEl) plusEl.hidden = Boolean(active);
    if (clearBtn) clearBtn.hidden = !active;
  }

  function syncComposerDeckState() {
    const grid = $("#composer-deck-grid");
    const summary = $("#composer-deck-summary");
    const summaryText = $("#composer-deck-summary-text");
    const toggleBtn = $("#composer-deck-toggle-btn");
    const collapsed = Boolean(state.composerDeckCollapsed);
    if (grid) grid.hidden = collapsed;
    if (summary) summary.hidden = !collapsed;
    if (toggleBtn) {
      toggleBtn.setAttribute("aria-expanded", String(!collapsed));
      toggleBtn.setAttribute("aria-label", collapsed ? "展开预设栏" : "收起预设栏");
      const ic = toggleBtn.querySelector("i");
      if (ic) ic.className = collapsed ? "ph ph-caret-down" : "ph ph-caret-up";
    }
    if (summaryText) {
      const parts = [];
      if (state.styleMode === "world") {
        parts.push(getWorld(state.worldId)?.name || "风格库");
      } else if (state.styleMode === "custom") {
        parts.push(state.customStyleText ? state.customStyleText.slice(0, 10) : "自定义风格");
      } else {
        parts.push(state.styleRefName ? state.styleRefName.slice(0, 10) : "风格参考图");
      }
      const action = actionPresets.find((a) => a.id === state.actionPresetId);
      if (action && action.id !== "none") parts.push(action.label);
      const scoped = getStyleScopedScenes();
      const preset = scoped.find((p) => p.id === state.scenePresetId);
      if (preset && preset.id !== "free") parts.push(preset.label);
      if (isAutoPostCaptionActive()) {
        const meta = getCaptionStyleMeta(state.autoPostCaption.style);
        parts.push(`配字:${meta.label}`);
      }
      summaryText.textContent = parts.join(" · ");
    }
  }

  function renderComposerCharStrip(chars) {
    const strip = $("#composer-char-strip");
    if (!strip) return;
    strip.textContent = "";
    chars.forEach((ch) => {
      const card = document.createElement("div");
      card.className = "char-ref-card";

      const trig = document.createElement("button");
      trig.type = "button";
      trig.className = "char-ref-trigger";
      trig.setAttribute("popovertarget", "char-popover");
      trig.setAttribute("aria-label", `切换角色：${ch.name}`);
      trig.title = ch.name;
      const img = document.createElement("img");
      img.src = safeAssetUrl(ch.thumb_path);
      img.alt = ch.name;
      img.width = 42;
      img.height = 42;
      trig.appendChild(img);
      card.appendChild(trig);

      if (chars.length > 1) {
        const rm = document.createElement("button");
        rm.type = "button";
        rm.className = "char-ref-remove";
        rm.setAttribute("aria-label", `移出 ${ch.name}`);
        rm.title = `移出 ${ch.name}`;
        rm.innerHTML = '<i class="ph ph-x" aria-hidden="true"></i>';
        rm.addEventListener("click", (e) => {
          e.stopPropagation();
          if (state.selectedCharIds.length <= 1) return;
          state.selectedCharIds = state.selectedCharIds.filter((id) => id !== ch.id);
          if (state.selectedCharIds.length === 1 && state.genMode !== "single") {
            state.genMode = "single";
            showToast("仅剩 1 位角色，已自动切回单图模式");
          }
          renderCharacterSelectors();
          syncStudioUI();
        });
        card.appendChild(rm);
      }
      strip.appendChild(card);
    });

    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.id = "char-picker-trigger";
    addBtn.className = "char-add-btn";
    addBtn.setAttribute("popovertarget", "char-popover");
    addBtn.setAttribute("aria-label", state.genMode === "single" ? "选择参考角色" : "添加参考角色");
    addBtn.title = state.genMode === "single" ? "选择参考角色" : "添加参考角色";
    addBtn.innerHTML = '<i class="ph ph-plus" aria-hidden="true"></i>';
    strip.appendChild(addBtn);
  }

  function syncStyleModeControls() {
    const world = getWorld(state.worldId);
    const styleThumb = $("#chip-style-thumb");
    const styleLabel = $("#chip-style-label");
    if (state.styleMode === "world") {
      styleThumb.src = world.board_path;
      styleThumb.hidden = false;
      styleLabel.textContent = world.name;
      $("#custom-style-inline").hidden = true;
    } else if (state.styleMode === "custom") {
      styleThumb.hidden = true;
      styleLabel.textContent = state.customStyleText ? state.customStyleText.slice(0, 8) : "自定义风格";
      $("#custom-style-inline").hidden = false;
    } else {
      if (state.styleRefUrl) {
        styleThumb.src = safeAssetUrl(state.styleRefUrl);
        styleThumb.hidden = false;
        styleLabel.textContent = state.styleRefName ? state.styleRefName.slice(0, 8) : "风格参考图";
      } else {
        styleThumb.hidden = true;
        styleLabel.textContent = "未选参考图";
      }
      $("#custom-style-inline").hidden = true;
    }

    // Sync BOTH Workbench style tabs AND Chat style popover tabs + ARIA!
    $$("[data-wb-style-mode]").forEach((b) => {
      const active = b.dataset.wbStyleMode === state.styleMode;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    });
    $("#wb-style-world-box").hidden = state.styleMode !== "world";
    $("#wb-style-custom-box").hidden = state.styleMode !== "custom";
    $("#wb-style-ref-box").hidden = state.styleMode !== "ref";

    $$(".mode-tab[data-style-mode]").forEach((tab) => {
      const active = tab.dataset.styleMode === state.styleMode;
      tab.classList.toggle("active", active);
      tab.setAttribute("aria-selected", String(active));
    });
    $$(".style-tab-pane").forEach((pane) => {
      pane.hidden = pane.id !== `style-pane-${state.styleMode}`;
    });

    // Sync world active highlights in both Chat popover and Workbench grid
    $$("#popover-world-list .pop-world-btn, #wb-world-grid .wb-world-btn").forEach((btn) => {
      btn.classList.toggle("active", state.styleMode === "world" && btn.dataset.worldId === state.worldId);
    });

    syncStyleRefPreviews();
    renderScenePresetsForCurrentStyle();
    syncComposerDeckState();
  }

  // =========================================================================
  // Core UI Synchronization (Single + Streaming Multi-Image Stage!)
  // =========================================================================
  function updateLiveProgressOnly(job) {
    const run = getActiveRun();
    if (!job || job.status === "completed" || job.status === "failed" || job.status === "cancelled") return;
    const isRunningThisRun = !job.rerollWorkId && job.runId === run.id;
    const isRerollingInRun = !!job.rerollWorkId && (run.items || []).some((it) => it.id === job.rerollWorkId);
    if (!isRunningThisRun && !isRerollingInRun) return;

    const plannedTotal = isRunningThisRun ? job.totalCount : run.items.length;
    const isMultiStage = plannedTotal > 1 || run.items.length > 1;
    if (isMultiStage) {
      const banner = $("#multi-streaming-banner");
      banner.hidden = false;
      $("#multi-streaming-text").textContent = `${job.stageText || "正在生成…"}${formatElapsed(state.jobStartedAt)}`;
      const overallPct = Math.min(
        98,
        Math.round(
          ((job.completedCount + job.stepCurrent / Math.max(1, job.stepTotal)) / Math.max(1, job.totalCount)) * 100
        )
      );
      $("#multi-streaming-fill").style.inlineSize = `${Math.max(5, overallPct)}%`;
    } else {
      const singleOverlay = $("#gen-progress-overlay");
      singleOverlay.hidden = false;
      const pct = job.stepTotal > 0 ? Math.max(8, Math.round((job.stepCurrent / job.stepTotal) * 100)) : 12;
      $("#progress-step").textContent = `${job.stageText || "正在生成…"}${formatElapsed(state.jobStartedAt)}`;
      $("#progress-bar-fill").style.inlineSize = `${pct}%`;
    }
  }

  function syncStudioUI() {
    if (!characters.length || !styleWorlds.length) return;
    const chars = getSelectedChars();
    const run = getActiveRun();
    const activeJob = state.activeJob;
    const isJobActive = !!(
      activeJob &&
      activeJob.status !== "completed" &&
      activeJob.status !== "failed" &&
      activeJob.status !== "cancelled"
    );
    const isRunningThisRun = isJobActive && !activeJob.rerollWorkId && activeJob.runId === run.id;
    const isRerollingInRun = isJobActive && !!activeJob.rerollWorkId && (run.items || []).some((it) => it.id === activeJob.rerollWorkId);

    renderConflictBanner();

    const plannedTotal = isRunningThisRun ? activeJob.totalCount : run.items.length;
    const isMultiStage = plannedTotal > 1 || run.items.length > 1;

    $("#single-artwork-card").hidden = isMultiStage;
    $("#batch-artwork-stage").hidden = !isMultiStage;

    if (isMultiStage) {
      renderMultiStage(run, isRunningThisRun || isRerollingInRun ? activeJob : null);
    } else {
      lastMultiStageSig = "";
      const item = run.items[0];
      const isGeneratingSingle = isRunningThisRun || isRerollingInRun;
      const isIdleEmpty = !item && !isGeneratingSingle;
      const emptyPlaceholder = $("#empty-stage-placeholder");
      const artworkFrame = $("#artwork-frame");
      const actionBar = $("#single-artwork-actions");
      const stageImg = $("#stage-image");
      const starBtn = $("#star-run-btn");
      const capBtn = $("#open-post-caption-btn");
      const copyBtn = $("#copy-stage-btn");
      const dlOrigBtn = $("#download-orig-stage-btn");
      const dlBtn = $("#download-stage-btn");

      if (emptyPlaceholder) emptyPlaceholder.hidden = !isIdleEmpty;
      artworkFrame.hidden = isIdleEmpty;
      if (actionBar) actionBar.hidden = !item;

      if (item) {
        const displayUrl = getWorkDisplayUrl(item);
        const hasCap = getWorkCaptionActive(item);
        artworkFrame.classList.remove("is-empty-stage");
        stageImg.src = displayUrl;
        stageImg.hidden = false;
        dlBtn.href = displayUrl;
        dlBtn.classList.remove("disabled");
        dlBtn.removeAttribute("aria-disabled");
        starBtn.disabled = false;
        capBtn.disabled = false;
        capBtn.classList.toggle("has-caption", hasCap);
        if (copyBtn) copyBtn.disabled = false;
        if (dlOrigBtn) {
          dlOrigBtn.hidden = !item.captionedImage;
          if (item.captionedImage) dlOrigBtn.href = safeAssetUrl(item.image);
          else dlOrigBtn.removeAttribute("href");
        }
        starBtn.classList.toggle("starred", !!item.starred);
        applyCaptionOverlay($("#caption-overlay"), item);
      } else {
        artworkFrame.classList.add("is-empty-stage");
        stageImg.removeAttribute("src");
        stageImg.hidden = true;
        $("#caption-overlay").hidden = true;
        starBtn.disabled = true;
        starBtn.classList.remove("starred");
        capBtn.disabled = true;
        capBtn.classList.remove("has-caption");
        if (copyBtn) copyBtn.disabled = true;
        if (dlOrigBtn) {
          dlOrigBtn.hidden = true;
          dlOrigBtn.removeAttribute("href");
        }
        dlBtn.removeAttribute("href");
        dlBtn.classList.add("disabled");
        dlBtn.setAttribute("aria-disabled", "true");
      }

      const singleOverlay = $("#gen-progress-overlay");
      if (isGeneratingSingle) {
        singleOverlay.hidden = false;
        const pct = activeJob.stepTotal > 0 ? Math.max(8, Math.round((activeJob.stepCurrent / activeJob.stepTotal) * 100)) : 12;
        $("#progress-step").textContent = `${activeJob.stageText || "正在生成…"}${formatElapsed(state.jobStartedAt)}`;
        $("#progress-bar-fill").style.inlineSize = `${pct}%`;
      } else {
        singleOverlay.hidden = true;
      }
    }

    // Composer character reference square card strip
    renderComposerCharStrip(chars);

    const isBatchTarget = isBatchOutputActive();
    const isGroupTarget = isGroupOutputActive();

    const totalOut = isBatchTarget ? chars.length * state.genCount : state.genCount;
    let genText = "生成";
    if (isBatchTarget) genText = `生成套图 · ${totalOut} 张`;
    else if (isGroupTarget) genText = totalOut > 1 ? `生成 · ${chars.length} 人同框 × ${totalOut}` : `生成 · ${chars.length} 人同框`;
    else if (totalOut > 1) genText = `生成 · ${totalOut} 张`;
    $("#chat-gen-label").textContent = genText;
    $("#wb-gen-label").textContent = genText;

    const countLabel = isBatchTarget ? `每人 ${state.genCount} 张` : `${state.genCount} 张`;
    const speedLabel = state.speed === "turbo" ? "快速模式" : "标准精绘";
    if ($("#chat-spec-bundle-label")) {
      $("#chat-spec-bundle-label").textContent = `${state.ratio} · ${speedLabel} · ${countLabel}`;
    }
    $("#wb-count-title").textContent = isBatchTarget ? "每角色张数" : "生成张数";
    $("#count-popover-title").textContent = isBatchTarget ? "每个角色生成张数" : "单次生成张数";
    $$("[data-gen-count]").forEach((b) => b.classList.toggle("active", Number(b.dataset.genCount) === state.genCount));

    const modeMetaMap = {
      single: { label: "单图", icon: "ph-image" },
      batch: { label: "套图", icon: "ph-stack" },
      group: { label: "同框", icon: "ph-users-three" },
    };
    const modeInfo = modeMetaMap[state.genMode] || modeMetaMap.single;
    if ($("#chat-mode-label")) $("#chat-mode-label").textContent = modeInfo.label;
    if ($("#chat-mode-icon")) $("#chat-mode-icon").className = `ph ${modeInfo.icon}`;
    $$("[data-gen-mode]").forEach((b) => b.classList.toggle("active", b.dataset.genMode === state.genMode));
    $("#wb-char-title").textContent = state.genMode === "single" ? "参考角色" : `参考角色（已选 ${chars.length} 位）`;
    $("#char-popover-title").textContent = state.genMode === "single" ? "选择角色" : `选择角色（已选 ${chars.length} 位）`;

    syncStyleModeControls();

    const styleScopedScenes = getStyleScopedScenes();
    const preset = styleScopedScenes.find((p) => p.id === state.scenePresetId) || styleScopedScenes[0];
    if (preset) {
      if (state.scenePresetId !== preset.id) state.scenePresetId = preset.id;
      const isCustomScene = preset.id === "free";
      setComposerSlotState("composer-slot-scene", !isCustomScene, isCustomScene ? "场景" : preset.label, "clear-scene-preset-btn");
      $("#wb-scene-preset-label").textContent = preset.label;
      const iconCls = `ph ${preset.icon || "ph-pencil-simple"}`;
      $("#chip-scene-icon").className = iconCls;
      $("#wb-preset-icon").className = iconCls;
      $("#wb-scene-preset-trigger").classList.toggle("has-active", !isCustomScene);
      $$("[data-preset-id]").forEach((o) => o.classList.toggle("active", o.dataset.presetId === preset.id));
    }

    const action = actionPresets.find((a) => a.id === state.actionPresetId) || actionPresets[0];
    if (action) {
      const hasAction = action.id !== "none";
      setComposerSlotState("composer-slot-action", hasAction, hasAction ? action.label : "动作", "clear-action-preset-btn");
      $("#wb-action-label").textContent = action.label;
      const actCls = `ph ${action.icon || "ph-user"}`;
      $("#chip-action-icon").className = actCls;
      $("#wb-action-icon").className = actCls;
      $("#wb-action-preset-trigger").classList.toggle("has-active", hasAction);
      $$("[data-action-id]").forEach((o) => o.classList.toggle("active", o.dataset.actionId === action.id));
    }

    $("#solid-bg-switch").checked = state.solidBgRequested;
    $("#wb-solid-bg-switch").checked = state.solidBgRequested;
    $("#wb-ratio-select").value = state.ratio;
    $$("#ratio-list .popover-option").forEach((o) => o.classList.toggle("active", o.dataset.ratio === state.ratio));

    if ($("#wb-scene-input").value !== $("#scene-input").value) {
      $("#wb-scene-input").value = $("#scene-input").value;
    }
    $$("[data-speed]").forEach((b) => b.classList.toggle("active", b.dataset.speed === state.speed));

    syncChannelUI();
    syncAutoCaptionUI();
    syncComposerDeckState();
    renderVersionRail();
    if (state.view === "works") renderWorksView();
  }

  function renderMultiStage(run, runningJob) {
    const items = run.items || [];
    const isRerollJob = Boolean(runningJob?.rerollWorkId);
    const totalSlots = runningJob && !isRerollJob ? Math.max(runningJob.totalCount, items.length) : items.length;
    const isBatchSet = run.kind === "batch";

    if (isRerollJob) {
      const rIdx = items.findIndex((it) => it.id === runningJob.rerollWorkId);
      $("#multi-stage-meta").textContent = `正在单张重抽 #${rIdx >= 0 ? rIdx + 1 : 1}…`;
    } else if (runningJob) {
      $("#multi-stage-meta").textContent = `正在逐张生成（已完成 ${items.length} / ${totalSlots} 张）`;
    } else {
      $("#multi-stage-meta").textContent = isBatchSet
        ? `套图 · 共 ${items.length} 张`
        : `本次生成 ${items.length} 张 · 方案对比`;
    }

    $("#batch-download-label").textContent = `打包保存 · ${items.length} 张`;
    $("#batch-download-all-btn").disabled = items.length === 0;
    $("#batch-star-all-btn").disabled = items.length === 0;
    if ($("#batch-caption-all-btn")) $("#batch-caption-all-btn").disabled = items.length === 0;
    const allStarred = items.length > 0 && items.every((it) => it.starred);
    $("#batch-star-all-btn").classList.toggle("starred", allStarred);

    const banner = $("#multi-streaming-banner");
    if (runningJob) {
      banner.hidden = false;
      $("#multi-streaming-text").textContent = `${runningJob.stageText || "正在生成…"}${formatElapsed(state.jobStartedAt)}`;
      const overallPct = Math.min(
        98,
        Math.round(
          ((runningJob.completedCount + runningJob.stepCurrent / Math.max(1, runningJob.stepTotal)) /
            Math.max(1, runningJob.totalCount)) *
            100
        )
      );
      $("#multi-streaming-fill").style.inlineSize = `${Math.max(5, overallPct)}%`;
    } else {
      banner.hidden = true;
    }

    if (state.multiFocusIndex >= Math.max(1, items.length)) state.multiFocusIndex = 0;

    // Disable Focus View button while zero items have landed yet
    const focusBtn = $("#multi-view-seg [data-multi-view='focus']");
    if (focusBtn) focusBtn.disabled = items.length === 0;

    const isFocus = state.multiStageView === "focus" && items.length > 0;
    $$("#multi-view-seg .mini-seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.multiView === (isFocus ? "focus" : "grid")));
    $("#batch-stage-grid").hidden = isFocus;
    $("#multi-focus-stage").hidden = !isFocus;

    // Only rebuild grid/filmstrip DOM when structural state changes (prevents 350ms polling from swallowing clicks!)
    const sig = JSON.stringify({
      runId: run.id,
      totalSlots,
      isFocus,
      focusIdx: state.multiFocusIndex,
      rerollId: runningJob?.rerollWorkId || "",
      running: Boolean(runningJob),
      items: items.map((it) => [it.id, getWorkDisplayUrl(it), !!it.starred, it.label || "", it.captionStyle || "", it.captionText || "", getWorkCaptionActive(it)]),
    });
    if (sig === lastMultiStageSig) return;
    lastMultiStageSig = sig;

    const grid = $("#batch-stage-grid");
    grid.dataset.count = totalSlots === 2 ? "2" : totalSlots === 4 ? "4" : "many";
    grid.textContent = "";

    for (let idx = 0; idx < totalSlots; idx++) {
      const item = items[idx];
      if (!item) {
        const pending = document.createElement("article");
        pending.className = "batch-item-card pending-slot";
        const isActiveSlot = runningJob && idx === items.length;
        pending.innerHTML = `
          <div class="batch-item-media pending-slot-media">
            <div class="spinner-sm" aria-hidden="true"></div>
            <span>${isActiveSlot ? "正在绘制中…" : "排队等待…"}</span>
            <span class="batch-index-pill">#${idx + 1}</span>
          </div>
          <div class="batch-item-foot">
            <span>方案 #${idx + 1}</span>
            <span style="font-size:11.5px;color:var(--text-muted)">${isActiveSlot ? "渲染中" : "队列中"}</span>
          </div>
        `;
        grid.appendChild(pending);
        continue;
      }

      const ch = getChar(item.charId);
      const cardTitle = item.label || (isBatchSet ? ch.name : `方案 #${idx + 1}`);
      const dispUrl = getWorkDisplayUrl(item);
      const hasCap = getWorkCaptionActive(item);
      const isRerollingThis = Boolean(runningJob?.rerollWorkId && runningJob.rerollWorkId === item.id);
      const card = document.createElement("article");
      card.className = `batch-item-card${idx === state.multiFocusIndex ? " focused" : ""}`;
      card.innerHTML = `
        <div class="batch-item-media${hasCap ? " has-caption" : ""}${isRerollingThis ? " batch-card-rerolling" : ""}" data-focus-pick="${idx}" role="button" tabindex="0" aria-label="聚焦查看 ${escHtml(cardTitle)}">
          <img src="${escHtml(dispUrl)}" alt="${escHtml(cardTitle)}" loading="lazy" />
          <div class="caption-overlay" data-batch-cap="${escHtml(item.id)}" data-skip-if-rendered="true" hidden></div>
          <span class="batch-index-pill">#${idx + 1}</span>
          <button type="button" class="corner-zoom-btn batch-card-zoom" data-open-detail="${escHtml(item.id)}" aria-label="查看大图 ${escHtml(cardTitle)}" title="查看大图">
            <i class="ph ph-magnifying-glass-plus" aria-hidden="true"></i>
          </button>
        </div>
        <div class="batch-item-foot">
          <span title="${escHtml(cardTitle)}">${escHtml(cardTitle)}</span>
          <div class="batch-item-actions">
            <button type="button" class="icon-btn icon-btn-sm${item.starred ? " starred" : ""}" data-star-item="${escHtml(item.id)}" title="收藏" aria-label="收藏 ${escHtml(cardTitle)}">
              <i class="ph ph-star" aria-hidden="true"></i>
            </button>
            <button type="button" class="icon-btn icon-btn-sm${getWorkCaptionActive(item) ? " has-caption" : ""}" data-caption-item="${escHtml(item.id)}" title="后期配字" aria-label="配字 ${escHtml(cardTitle)}" ${isRerollingThis ? "disabled" : ""}>
              <i class="ph ph-text-t" aria-hidden="true"></i>
            </button>
            <button type="button" class="icon-btn icon-btn-sm" data-reroll-item="${escHtml(item.id)}" title="单张重抽" aria-label="重抽 ${escHtml(cardTitle)}" ${isRerollingThis ? "disabled" : ""}>
              <i class="ph ph-arrows-clockwise" aria-hidden="true"></i>
            </button>
            <a class="icon-btn icon-btn-sm" href="${escHtml(dispUrl)}" download="naiwa-${escHtml(item.id)}.png" title="保存此张" aria-label="保存 ${escHtml(cardTitle)}">
              <i class="ph ph-download-simple" aria-hidden="true"></i>
            </a>
          </div>
        </div>
      `;
      grid.appendChild(card);
      applyCaptionOverlay(card.querySelector(".caption-overlay"), item);
    }

    const pickFocusCard = (idx) => {
      state.multiFocusIndex = idx;
      state.multiStageView = "focus";
      renderMultiStage(run, runningJob);
    };
    $$("#batch-stage-grid [data-focus-pick]").forEach((el) => {
      el.addEventListener("click", (e) => {
        if (e.target.closest("[data-open-detail]")) return;
        pickFocusCard(Number(el.dataset.focusPick));
      });
      el.addEventListener("keydown", (e) => {
        if (e.target !== el) return;
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          pickFocusCard(Number(el.dataset.focusPick));
        }
      });
    });
    $$("#batch-stage-grid [data-open-detail]").forEach((el) => {
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        openWorkDetail(el.dataset.openDetail, items.map((x) => x.id));
      });
    });
    $$("#batch-stage-grid [data-star-item]").forEach((btn) => btn.addEventListener("click", () => toggleWorkStar(btn.dataset.starItem)));
    $$("#batch-stage-grid [data-caption-item]").forEach((btn) => btn.addEventListener("click", () => openPostCaptionFor(btn.dataset.captionItem)));
    $$("#batch-stage-grid [data-reroll-item]").forEach((btn) => btn.addEventListener("click", () => rerollSingleWorkItem(btn.dataset.rerollItem)));

    if (items.length > 0) {
      const curItem = items[state.multiFocusIndex] || items[0];
      const curTitle = curItem.label || `方案 #${state.multiFocusIndex + 1}`;
      const curUrl = getWorkDisplayUrl(curItem);
      const isRerollingCur = Boolean(runningJob?.rerollWorkId && runningJob.rerollWorkId === curItem.id);
      $("#multi-focus-img").src = curUrl;
      $(".multi-focus-frame")?.classList.toggle("batch-card-rerolling", isRerollingCur);
      $("#multi-focus-caption").dataset.skipIfRendered = "true";
      applyCaptionOverlay($("#multi-focus-caption"), curItem);
      $("#multi-focus-label").textContent = isRerollingCur
        ? `${curTitle} · 正在重抽…`
        : `${curTitle}（${state.multiFocusIndex + 1} / ${items.length}）`;
      $("#multi-focus-star-btn").classList.toggle("starred", !!curItem.starred);
      $("#multi-focus-caption-btn").disabled = isRerollingCur;
      $("#multi-focus-caption-btn").classList.toggle("has-caption", getWorkCaptionActive(curItem));
      if ($("#multi-focus-copy-btn")) $("#multi-focus-copy-btn").disabled = isRerollingCur;
      $("#multi-focus-reroll-btn").disabled = isRerollingCur;
      $("#multi-focus-download-btn").href = curUrl;

      const strip = $("#multi-focus-strip");
      strip.textContent = "";
      items.forEach((it, idx) => {
        const sb = document.createElement("button");
        sb.type = "button";
        sb.className = `focus-strip-thumb${idx === state.multiFocusIndex ? " active" : ""}`;
        sb.setAttribute("role", "option");
        sb.setAttribute("aria-selected", String(idx === state.multiFocusIndex));
        sb.title = it.label || `方案 #${idx + 1}`;
        sb.innerHTML = `<img src="${escHtml(getWorkDisplayUrl(it))}" alt="" /><span class="ver-index">#${idx + 1}</span>${it.starred ? '<span class="ver-star" aria-hidden="true">★</span>' : ""}`;
        sb.addEventListener("click", () => {
          state.multiFocusIndex = idx;
          renderMultiStage(run, runningJob);
        });
        strip.appendChild(sb);
      });
    }
  }

  // =========================================================================
  // Version Rail, History, Asset Library, Works Library
  // =========================================================================
  function renderVersionRail() {
    const sess = getActiveSession();
    if (!sess) return;
    $("#version-rail-count").textContent = `版本 ${sess.runs.length}`;
    const rail = $("#version-strip");
    rail.textContent = "";

    sess.runs.forEach((r, idx) => {
      const items = r.items || [];
      const cover = items[0] ? getWorkDisplayUrl(items[0]) : "assets/showcase/rainy_store_naiwa.png";
      const hasStar = items.some((it) => it.starred);
      const isBatch = items.length > 1;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `ver-thumb-btn${idx === sess.activeRunIndex ? " active" : ""}`;
      btn.setAttribute("role", "option");
      btn.setAttribute("aria-selected", String(idx === sess.activeRunIndex));
      btn.title = r.kind === "batch" ? `套图版本 #${idx + 1}（${items.length} 张）` : isBatch ? `多张版本 #${idx + 1}（${items.length} 张）` : `版本 #${idx + 1}`;
      btn.innerHTML = `<img src="${escHtml(cover)}" alt="版本 ${idx + 1}" />${isBatch ? `<span class="ver-badge-batch">×${items.length}</span>` : ""}<span class="ver-index">#${idx + 1}</span>${hasStar ? '<span class="ver-star" aria-hidden="true">★</span>' : ""}`;
      btn.addEventListener("click", () => switchRunInActiveSession(idx));
      rail.appendChild(btn);
    });
  }

  function renderHistory() {
    const list = $("#history-list");
    list.textContent = "";
    sessions.forEach((sess) => {
      const activeRun = sess.runs[sess.activeRunIndex] || sess.runs[0] || { items: [] };
      const fallbackChar = getChar(sess.charIds?.[0] || "naiwa");
      const cover = activeRun.items[0] ? getWorkDisplayUrl(activeRun.items[0]) : fallbackChar.thumb_path;
      const totalImgs = sess.runs.reduce((acc, r) => acc + (r.items?.length || 0), 0);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `history-item${sess.id === state.activeSessionId ? " active" : ""}`;
      btn.setAttribute("role", "listitem");
      btn.innerHTML = `<img class="history-thumb" src="${escHtml(cover)}" alt="" /><span class="history-title">${escHtml(sess.title)}</span><span class="history-runs">×${totalImgs}</span>`;
      btn.addEventListener("click", () => {
        state.activeSessionId = sess.id;
        loadSessionIntoState(sess);
        switchView("studio");
      });
      list.appendChild(btn);
    });
  }

  function loadSessionIntoState(sess) {
    if (!sess) return;
    const validCharIds = (sess.charIds || []).filter((id) => characters.some((c) => c.id === id));
    state.selectedCharIds = validCharIds.length ? validCharIds : [characters[0]?.id || "naiwa"];
    state.genMode = sess.genMode || (state.selectedCharIds.length >= 2 ? "batch" : "single");
    state.genCount = sess.genCount || 1;
    state.multiStageView = "grid";
    state.multiFocusIndex = 0;
    lastMultiStageSig = "";
    state.styleMode = sess.styleMode || "world";
    state.worldId = sess.worldId || "amber_noir_film";
    state.customStyleText = sess.customStyleText || "";
    state.styleRefUrl = sess.styleRefUrl || "";
    state.styleRefName = sess.styleRefUrl ? (sess.styleRefUrl.includes("azure_horizon") ? "晴空微风纯氛围板" : "已上传风格参考图") : "";
    state.ratio = sess.ratio || "3:4";
    state.solidBgRequested = Boolean(sess.solidBg);
    state.scenePresetId = sess.scenePresetId || "free";
    state.actionPresetId = sess.actionPresetId || "none";
    $("#scene-input").value = sess.scene || "";
    $("#wb-scene-input").value = sess.scene || "";
    $("#custom-style-input").value = state.customStyleText;
    $("#wb-custom-style-input").value = state.customStyleText;
    $("#popover-custom-style").value = state.customStyleText;
    renderCharacterSelectors();
    renderWorldSelectors();
    renderHistory();
    syncStudioUI();
  }

  function getStyleScopedScenes() {
    if (!scenePresets.length) return [];
    const freeItem = scenePresets.find((p) => p.id === "free") || scenePresets[0];
    if (state.styleMode !== "world") return freeItem ? [freeItem] : [];
    const matched = scenePresets.filter((p) => p.id !== "free" && p.style_id === state.worldId);
    return freeItem ? [freeItem, ...matched] : matched;
  }

  function renderScenePresetsForCurrentStyle() {
    const scoped = getStyleScopedScenes();
    const isWorld = state.styleMode === "world";
    const world = isWorld ? getWorld(state.worldId) : null;
    const titleText = world ? `${world.name} · 专属场景` : "场景预设";
    if ($("#scene-popover-title")) $("#scene-popover-title").textContent = titleText;
    if ($("#wb-scene-popover-title")) $("#wb-scene-popover-title").textContent = titleText;
    if ($("#wb-scene-section-title")) $("#wb-scene-section-title").textContent = world ? `场景预设（${world.name}）` : "场景预设";

    // If previously chosen preset belonged to another style, reset active preset ID to "free" without clobbering user's text!
    if (state.scenePresetId !== "free" && !scoped.some((p) => p.id === state.scenePresetId)) {
      state.scenePresetId = "free";
    }
    const activePreset = scoped.find((p) => p.id === state.scenePresetId) || scoped[0];
    if (activePreset) {
      const isFree = activePreset.id === "free";
      setComposerSlotState("composer-slot-scene", !isFree, isFree ? "场景" : activePreset.label, "clear-scene-preset-btn");
      $("#wb-scene-preset-label").textContent = activePreset.label;
      const iconCls = `ph ${activePreset.icon || "ph-pencil-simple"}`;
      $("#chip-scene-icon").className = iconCls;
      $("#wb-preset-icon").className = iconCls;
      $("#wb-scene-preset-trigger").classList.toggle("has-active", !isFree);
    }

    const targets = [
      { el: $("#scene-preset-list"), pop: $("#scene-preset-popover") },
      { el: $("#wb-scene-preset-list"), pop: $("#wb-scene-preset-popover") },
    ];

    targets.forEach(({ el, pop }) => {
      if (!el) return;
      el.textContent = "";
      scoped.forEach((p) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `pop-world-btn${state.scenePresetId === p.id ? " active" : ""}`;
        btn.dataset.presetId = p.id;
        btn.innerHTML = `<span class="pop-preset-icon-box"><i class="ph ${escHtml(p.icon || "ph-pencil-simple")}" aria-hidden="true"></i></span><span>${escHtml(p.label)}</span>`;
        btn.addEventListener("click", () => {
          applyScenePreset(p.id);
          pop.hidePopover?.();
        });
        el.appendChild(btn);
      });
      if (!isWorld) {
        const hint = document.createElement("div");
        hint.className = "pop-preset-empty";
        hint.textContent = "当前为自定义或参考图画风，可直接输入任意场景描述；切回风格库即可选用该风格专属场景。";
        el.appendChild(hint);
      }
    });
  }

  function renderActionPresets() {
    const targets = [
      { el: $("#action-preset-list"), pop: $("#action-popover") },
      { el: $("#wb-action-preset-list"), pop: $("#wb-action-preset-popover") },
    ];
    targets.forEach(({ el, pop }) => {
      if (!el) return;
      el.textContent = "";
      actionPresets.forEach((act) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `pop-world-btn${state.actionPresetId === act.id ? " active" : ""}`;
        btn.dataset.actionId = act.id;
        btn.innerHTML = `<span class="pop-preset-icon-box"><i class="ph ${escHtml(act.icon || "ph-user")}" aria-hidden="true"></i></span><span>${escHtml(act.label)}</span>`;
        btn.addEventListener("click", () => {
          applyActionPreset(act.id);
          pop.hidePopover?.();
        });
        el.appendChild(btn);
      });
    });
  }

  function renderScenePresetsAndRatios() {
    renderScenePresetsForCurrentStyle();
    renderActionPresets();

    const ratioList = $("#ratio-list");
    const wbRatioSel = $("#wb-ratio-select");
    ratioList.textContent = "";
    wbRatioSel.textContent = "";

    aspectRatios.forEach((ar) => {
      const opt = document.createElement("option");
      opt.value = ar;
      opt.textContent = ar;
      wbRatioSel.appendChild(opt);

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "popover-option";
      btn.dataset.ratio = ar;
      btn.textContent = ar;
      btn.addEventListener("click", () => {
        state.ratio = ar;
        syncStudioUI();
      });
      ratioList.appendChild(btn);
    });
  }

  function applyScenePreset(presetId) {
    state.scenePresetId = presetId;
    const scoped = getStyleScopedScenes();
    const preset = scoped.find((p) => p.id === presetId);
    if (preset && preset.text) {
      // Scene presets belong strictly to the selected style & NEVER overwrite chosen Character or Action!
      $("#scene-input").value = preset.text;
      $("#wb-scene-input").value = preset.text;
    }
    syncStudioUI();
  }

  function applyActionPreset(actionId) {
    state.actionPresetId = actionId || "none";
    syncStudioUI();
  }

  function renderCharacterSelectors() {
    const toggleChar = (chId) => {
      if (state.genMode === "single") {
        state.selectedCharIds = [chId];
      } else if (state.selectedCharIds.includes(chId)) {
        if (state.selectedCharIds.length > 2) {
          state.selectedCharIds = state.selectedCharIds.filter((id) => id !== chId);
        } else {
          showToast("套图 / 多人同框至少保留 2 位角色，单人请切回「单图」");
        }
      } else {
        if (state.genMode === "group" && state.selectedCharIds.length >= 4) {
          showToast("多人同框最多同时选择 4 位角色，以保证画面构图清晰");
          return;
        }
        if (state.selectedCharIds.length >= 8) {
          showToast("单次最多选择 8 位角色");
          return;
        }
        state.selectedCharIds = [...state.selectedCharIds, chId];
      }
      renderCharacterSelectors();
      syncStudioUI();
    };

    const popGrid = $("#popover-char-grid");
    const wbGrid = $("#wb-char-grid");
    popGrid.textContent = "";
    wbGrid.textContent = "";

    characters.forEach((ch) => {
      const selected = state.selectedCharIds.includes(ch.id);

      const pBtn = document.createElement("button");
      pBtn.type = "button";
      pBtn.className = "pop-char-btn";
      pBtn.setAttribute("aria-pressed", String(selected));
      pBtn.innerHTML = `<img class="chip-thumb" src="${escHtml(ch.thumb_path)}" alt="" /><span>${escHtml(ch.name)}</span>`;
      pBtn.addEventListener("click", () => toggleChar(ch.id));
      popGrid.appendChild(pBtn);

      const wBtn = document.createElement("button");
      wBtn.type = "button";
      wBtn.className = "wb-char-btn";
      wBtn.setAttribute("aria-pressed", String(selected));
      wBtn.title = ch.name;
      wBtn.innerHTML = `<img src="${escHtml(ch.thumb_path)}" alt="" /><span>${escHtml(ch.name)}</span>`;
      wBtn.addEventListener("click", () => toggleChar(ch.id));
      wbGrid.appendChild(wBtn);
    });

    const wf = $("#works-char-filter");
    const curVal = wf.value || "all";
    wf.textContent = "";
    const optAll = document.createElement("option");
    optAll.value = "all";
    optAll.textContent = "全部角色";
    wf.appendChild(optAll);
    characters.forEach((ch) => {
      const opt = document.createElement("option");
      opt.value = ch.id;
      opt.textContent = ch.name;
      wf.appendChild(opt);
    });
    wf.value = characters.some((c) => c.id === curVal) ? curVal : "all";
  }

  function renderWorldSelectors() {
    const popList = $("#popover-world-list");
    const wbGrid = $("#wb-world-grid");
    popList.textContent = "";
    wbGrid.textContent = "";

    styleWorlds.forEach((w) => {
      const active = state.styleMode === "world" && state.worldId === w.id;
      const pBtn = document.createElement("button");
      pBtn.type = "button";
      pBtn.className = `pop-world-btn${active ? " active" : ""}`;
      pBtn.dataset.worldId = w.id;
      pBtn.innerHTML = `<img class="pop-world-thumb" src="${escHtml(w.board_path)}" alt="" /><span>${escHtml(w.name)}</span>`;
      pBtn.addEventListener("click", () => {
        state.styleMode = "world";
        state.worldId = w.id;
        syncStudioUI();
        $("#style-popover").hidePopover?.();
      });
      popList.appendChild(pBtn);

      const wBtn = document.createElement("button");
      wBtn.type = "button";
      wBtn.className = `wb-world-btn${active ? " active" : ""}`;
      wBtn.dataset.worldId = w.id;
      wBtn.title = w.name;
      wBtn.innerHTML = `<img src="${escHtml(w.board_path)}" alt="" /><span>${escHtml(w.name)}</span>`;
      wBtn.addEventListener("click", () => {
        state.styleMode = "world";
        state.worldId = w.id;
        syncStudioUI();
      });
      wbGrid.appendChild(wBtn);
    });
  }

  function openSheetLightboxForChar(charId) {
    const ch = getChar(charId);
    state.inspectSheetCharId = ch.id;
    state.inspectStyleId = null;
    $("#sheet-dialog-title").textContent = `${ch.name} · 三视图`;
    $("#sheet-dialog-img").src = safeAssetUrl(ch.sheet_path);
    openDialogModal($("#sheet-dialog"));
  }

  function openStyleLightbox(styleId) {
    const w = getWorld(styleId);
    state.inspectSheetCharId = null;
    state.inspectStyleId = w.id;
    $("#sheet-dialog-title").textContent = `${w.name} · 原创风格参考板`;
    $("#sheet-dialog-img").src = safeAssetUrl(w.board_path);
    openDialogModal($("#sheet-dialog"));
  }

  function renderAssetsView() {
    const charGrid = $("#characters-grid");
    charGrid.textContent = "";
    characters.forEach((ch) => {
      const card = document.createElement("article");
      card.className = "char-card";
      const delBtnHtml = ch.is_custom
        ? `<button type="button" class="icon-btn icon-btn-sm" data-del-custom-char="${escHtml(ch.id)}" title="删除自创角色" aria-label="删除 ${escHtml(ch.name)}"><i class="ph ph-trash" aria-hidden="true"></i></button>`
        : "";
      card.innerHTML = `
        <div class="char-card-media" data-inspect-sheet="${escHtml(ch.id)}">
          <img src="${escHtml(ch.sheet_path)}" alt="${escHtml(ch.name)}" loading="lazy" />
          <button type="button" class="corner-zoom-btn" data-inspect-sheet="${escHtml(ch.id)}" aria-label="放大查看 ${escHtml(ch.name)} 三视图" title="放大查看三视图">
            <i class="ph ph-magnifying-glass-plus" aria-hidden="true"></i>
          </button>
        </div>
        <div class="char-card-body">
          <span class="char-card-name">${escHtml(ch.name)}</span>
          <div class="char-card-actions">
            ${delBtnHtml}
            <button type="button" class="tool-btn tool-btn-accent" data-use-char="${escHtml(ch.id)}">
              <span>选用</span>
              <i class="ph ph-arrow-right" aria-hidden="true"></i>
            </button>
          </div>
        </div>
      `;
      charGrid.appendChild(card);
    });

    $$("#characters-grid [data-inspect-sheet]").forEach((el) => {
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        openSheetLightboxForChar(el.dataset.inspectSheet);
      });
    });

    $$("[data-del-custom-char]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const cid = btn.dataset.delCustomChar;
        const ch = getChar(cid);
        if (!window.confirm(`确定要删除自创角色“${ch.name}”吗？`)) return;
        try {
          await apiJson(`/api/custom-characters/${encodeURIComponent(cid)}`, { method: "DELETE" });
          characters = characters.filter((c) => c.id !== cid);
          state.selectedCharIds = state.selectedCharIds.filter((id) => id !== cid);
          if (!state.selectedCharIds.length && characters.length) state.selectedCharIds = [characters[0].id];
          if (state.selectedCharIds.length < 2 && state.genMode !== "single") state.genMode = "single";
          if (state.worksCharFilter === cid) state.worksCharFilter = "all";
          renderAssetsView();
          renderCharacterSelectors();
          syncStudioUI();
          showToast(`已删除自创角色“${ch.name}”`);
        } catch (err) {
          showToast(err.message);
        }
      });
    });

    $$("[data-use-char]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.genMode = "single";
        state.selectedCharIds = [btn.dataset.useChar];
        renderCharacterSelectors();
        syncStudioUI();
        switchView("studio");
      });
    });

    const worldGrid = $("#worlds-grid");
    worldGrid.textContent = "";
    const filteredWorlds =
      state.styleCatFilter === "all" ? styleWorlds : styleWorlds.filter((w) => w.category === state.styleCatFilter);
    filteredWorlds.forEach((w) => {
      const card = document.createElement("article");
      card.className = "world-card";
      card.innerHTML = `
        <div class="world-card-media" data-inspect-style="${escHtml(w.id)}">
          <img src="${escHtml(w.board_path)}" alt="${escHtml(w.name)}" loading="lazy" />
          <button type="button" class="corner-zoom-btn" data-inspect-style="${escHtml(w.id)}" aria-label="放大查看 ${escHtml(w.name)} 风格板" title="放大查看风格参考板">
            <i class="ph ph-magnifying-glass-plus" aria-hidden="true"></i>
          </button>
        </div>
        <div class="world-card-body">
          <span class="char-card-name">${escHtml(w.name)}</span>
          <button type="button" class="tool-btn tool-btn-accent" data-apply-world="${escHtml(w.id)}">
            <span>选用</span>
            <i class="ph ph-arrow-right" aria-hidden="true"></i>
          </button>
        </div>
      `;
      worldGrid.appendChild(card);
    });

    $$("#worlds-grid [data-inspect-style]").forEach((el) => {
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        openStyleLightbox(el.dataset.inspectStyle);
      });
    });

    $$("[data-apply-world]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.styleMode = "world";
        state.worldId = btn.dataset.applyWorld;
        syncStudioUI();
        switchView("studio");
      });
    });
  }

  function getFilteredWorks() {
    let list = getAllWorks();
    if (state.worksScope === "starred") list = list.filter((w) => w.item.starred);
    if (state.worksCharFilter !== "all") {
      list = list.filter((w) => {
        const ids = Array.isArray(w.item.charIds) && w.item.charIds.length ? w.item.charIds : [w.item.charId];
        return ids.includes(state.worksCharFilter);
      });
    }
    if (state.worksTypeFilter === "single") list = list.filter((w) => w.runKind === "single");
    else if (state.worksTypeFilter === "multi") list = list.filter((w) => w.runKind === "multi");
    else if (state.worksTypeFilter === "batch") list = list.filter((w) => w.runKind === "batch");
    else if (state.worksTypeFilter === "captioned") list = list.filter((w) => getWorkCaptionActive(w.item));

    if (state.worksSearch.trim()) {
      const q = state.worksSearch.trim().toLowerCase();
      list = list.filter((w) => {
        const extraTxt = (w.item.captionConfig?.extraLayers || []).map((l) => l.text || "").join(" ");
        const subTxt = w.item.captionConfig?.subText || "";
        return `${w.sess.title} ${w.sess.scene} ${w.sess.customStyleText || ""} ${w.item.captionText || ""} ${subTxt} ${extraTxt} ${w.charName} ${w.worldName}`
          .toLowerCase()
          .includes(q);
      });
    }
    list.sort((a, b) => (state.worksSort === "newest" ? b.createdAt - a.createdAt : a.createdAt - b.createdAt));
    return list;
  }

  function renderWorksView() {
    const list = getFilteredWorks();
    // Prune hidden/deleted IDs from selection so batch delete can NEVER delete invisible works!
    const visibleIds = new Set(list.map((w) => w.id));
    for (const wid of [...state.worksSelectedIds]) {
      if (!visibleIds.has(wid)) state.worksSelectedIds.delete(wid);
    }

    $("#works-batch-toggle-btn").classList.toggle("active", state.worksBatchMode);
    $("#works-batch-bar").hidden = !state.worksBatchMode;
    $("#works-selected-count").textContent = `已选 ${state.worksSelectedIds.size} 张`;

    const selectedWorks = list.filter((w) => state.worksSelectedIds.has(w.id));
    const allSelStarred = selectedWorks.length > 0 && selectedWorks.every((w) => w.item.starred);
    const batchStarLabel = $("#works-batch-star-btn span");
    if (batchStarLabel) batchStarLabel.textContent = allSelStarred ? "取消收藏" : "批量收藏";
    $("#works-batch-star-btn").classList.toggle("starred", allSelStarred);

    const grid = $("#works-grid");
    grid.textContent = "";

    if (list.length === 0) {
      grid.innerHTML = `<div class="empty-state">${state.worksScope === "starred" ? "还没有收藏的作品，点击任意作品上的星标即可加入收藏。" : "当前筛选条件下暂无作品。"}</div>`;
      return;
    }

    list.forEach((w) => {
      const isSel = state.worksSelectedIds.has(w.id);
      const dispUrl = getWorkDisplayUrl(w.item);
      const hasCap = getWorkCaptionActive(w.item);
      const card = document.createElement("article");
      card.className = `work-card${isSel ? " selected" : ""}`;
      card.innerHTML = `
        <div class="work-card-media${hasCap ? " has-caption" : ""}" data-work-click="${escHtml(w.id)}" role="button" tabindex="0" aria-label="${state.worksBatchMode ? (isSel ? "取消勾选 " : "勾选 ") : "查看详情 "}${escHtml(w.charName)}">
          <img src="${escHtml(dispUrl)}" alt="${escHtml(w.sess.title)}" loading="lazy" />
          <div class="caption-overlay" data-work-cap="${escHtml(w.id)}" data-skip-if-rendered="true" hidden></div>
          ${state.worksBatchMode ? `<span class="work-select-badge" aria-hidden="true"><i class="ph ${isSel ? "ph-check" : "ph-square"}"></i></span>` : ""}
          ${w.batchLabel ? `<span class="work-batch-pill">${escHtml(w.batchLabel)}</span>` : ""}
          ${hasCap ? `<span class="work-caption-pill">已配字</span>` : ""}
        </div>
        <div class="work-card-body">
          <div class="work-card-meta">
            <strong>${escHtml(w.charName)} · ${escHtml(w.worldName)}</strong>
            <span>${escHtml(w.sess.ratio)} · ${escHtml(w.sess.title)}</span>
          </div>
          <div class="work-card-actions">
            <button type="button" class="icon-btn icon-btn-sm${hasCap ? " has-caption" : ""}" data-work-caption="${escHtml(w.id)}" title="后期配字" aria-label="后期配字">
              <i class="ph ph-text-t" aria-hidden="true"></i>
            </button>
            <button type="button" class="icon-btn icon-btn-sm${w.item.starred ? " starred" : ""}" data-work-star="${escHtml(w.id)}" title="收藏" aria-label="收藏">
              <i class="ph ph-star" aria-hidden="true"></i>
            </button>
            <button type="button" class="icon-btn icon-btn-sm" data-work-reuse="${escHtml(w.id)}" title="同款再创作" aria-label="同款再创作">
              <i class="ph ph-sparkle" aria-hidden="true"></i>
            </button>
            <a class="icon-btn icon-btn-sm" href="${escHtml(dispUrl)}" download="naiwa-${escHtml(w.id)}.png" title="下载原图" aria-label="下载原图">
              <i class="ph ph-download-simple" aria-hidden="true"></i>
            </a>
            <button type="button" class="icon-btn icon-btn-sm" data-work-del="${escHtml(w.id)}" title="删除" aria-label="删除">
              <i class="ph ph-trash" aria-hidden="true"></i>
            </button>
          </div>
        </div>
      `;
      grid.appendChild(card);
      applyCaptionOverlay(card.querySelector(".caption-overlay"), w.item);
    });

    const handleWorkCardActivate = (wid) => {
      if (state.worksBatchMode) {
        if (state.worksSelectedIds.has(wid)) state.worksSelectedIds.delete(wid);
        else state.worksSelectedIds.add(wid);
        renderWorksView();
      } else {
        openWorkDetail(wid, list.map((x) => x.id));
      }
    };
    $$("[data-work-click]").forEach((el) => {
      el.addEventListener("click", () => handleWorkCardActivate(el.dataset.workClick));
      el.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          handleWorkCardActivate(el.dataset.workClick);
        }
      });
    });
    $$("[data-work-caption]").forEach((btn) => btn.addEventListener("click", () => openPostCaptionFor(btn.dataset.workCaption)));
    $$("[data-work-star]").forEach((btn) => btn.addEventListener("click", () => toggleWorkStar(btn.dataset.workStar)));
    $$("[data-work-reuse]").forEach((btn) => btn.addEventListener("click", () => reuseWorkInStudio(btn.dataset.workReuse)));
    $$("[data-work-del]").forEach((btn) => btn.addEventListener("click", () => deleteWorkItem(btn.dataset.workDel)));
  }

  // =========================================================================
  // Server-Persisted Work Operations (Star, Delete, Caption, ZIP Export)
  // =========================================================================
  async function toggleWorkStar(workId) {
    const w = findWorkById(workId);
    if (!w) return;
    try {
      const updated = await apiJson(`/api/works/${encodeURIComponent(workId)}/star`, { method: "POST", body: "{}" });
      w.item.starred = updated.starred;
      lastMultiStageSig = "";
      syncStudioUI();
      if ($("#work-detail-dialog").open && state.activeDetailWorkId === workId) syncWorkDetailDialog();
      showToast(w.item.starred ? "已收藏到作品库" : "已取消收藏");
    } catch (err) {
      showToast(err.message);
    }
  }

  async function deleteWorkItem(workId) {
    try {
      const prevSessTitle = getActiveSession()?.title;
      const res = await apiJson(`/api/works/${encodeURIComponent(workId)}`, { method: "DELETE" });
      state.deletedWorkIds.add(workId);
      mergeSessionsFromServer(res.sessions);
      if (!sessions.some((s) => s.id === state.activeSessionId)) {
        state.activeSessionId = sessions[0]?.id || null;
        loadSessionIntoState(sessions[0]);
      } else if (getActiveSession()?.title !== prevSessTitle) {
        loadSessionIntoState(getActiveSession());
      }
      state.worksSelectedIds.delete(workId);
      if (state.detailContextIds) {
        state.detailContextIds = state.detailContextIds.filter((id) => id !== workId);
      }
      lastMultiStageSig = "";
      renderHistory();
      syncStudioUI();
      showToast(res.deleted ? "已删除该作品" : "作品已不存在");
      return true;
    } catch (err) {
      showToast(err.message);
      return false;
    }
  }

  async function downloadWorksZip(workIds, filename = "naiwa-studio-pack.zip") {
    if (!workIds.length) {
      showToast("没有可导出的作品");
      return;
    }
    try {
      const resp = await fetch("/api/works/export-zip", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ workIds }),
      });
      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.error || "打包下载失败");
      }
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
      showToast(`已打包下载 ${workIds.length} 张作品（ZIP）`);
    } catch (err) {
      showToast(err.message);
    }
  }

  function reuseWorkInStudio(workId) {
    const w = findWorkById(workId);
    if (!w) return;
    state.activeSessionId = w.sess.id;
    w.sess.activeRunIndex = w.runIdx;
    loadSessionIntoState(w.sess);
    closeDialogSmooth($("#work-detail-dialog"));
    switchView("studio");
    showToast("已载入该作品参数到创作台");
  }

  function openWorkDetail(workId, contextIds = null) {
    state.activeDetailWorkId = workId;
    state.detailShowOrig = false;
    state.detailContextIds =
      Array.isArray(contextIds) && contextIds.length ? [...contextIds] : getFilteredWorks().map((w) => w.id);
    syncWorkDetailDialog();
    openDialogModal($("#work-detail-dialog"));
  }

  function syncWorkDetailDialog() {
    const w = findWorkById(state.activeDetailWorkId);
    if (!w) {
      closeDialogSmooth($("#work-detail-dialog"));
      return;
    }
    const ids = (state.detailContextIds || []).filter((id) => Boolean(findWorkById(id)));
    state.detailContextIds = ids.length ? ids : [w.id];
    const disableNav = state.detailContextIds.length <= 1;
    $("#work-prev-btn").disabled = disableNav;
    $("#work-next-btn").disabled = disableNav;

    const hasCapImg = Boolean(w.item.captionedImage);
    const hasCap = getWorkCaptionActive(w.item);
    const dispUrl = getWorkDisplayUrl(w.item);
    const showOrig = state.detailShowOrig && hasCapImg;
    $("#work-detail-title").textContent = `${w.charName} · ${w.sess.title}`;
    $("#work-detail-img").src = showOrig ? safeAssetUrl(w.item.image) : dispUrl;
    $("#work-detail-caption").dataset.skipIfRendered = "true";
    if (showOrig) {
      $("#work-detail-caption").hidden = true;
      $("#work-detail-caption").textContent = "";
    } else {
      applyCaptionOverlay($("#work-detail-caption"), w.item);
    }
    $("#work-detail-star-btn").classList.toggle("starred", !!w.item.starred);
    $("#work-detail-caption-btn").classList.toggle("has-caption", hasCap);
    const origToggle = $("#work-detail-orig-toggle-btn");
    if (origToggle) {
      origToggle.hidden = !hasCapImg;
      origToggle.setAttribute("aria-pressed", String(showOrig));
      origToggle.classList.toggle("active", showOrig);
    }
    const dlOrigBtn = $("#work-detail-download-orig-btn");
    if (dlOrigBtn) {
      dlOrigBtn.hidden = !hasCapImg;
      if (hasCapImg) dlOrigBtn.href = safeAssetUrl(w.item.image);
      else dlOrigBtn.removeAttribute("href");
    }
    $("#work-detail-download-btn").href = dispUrl;
    const dlLabel = $("#work-detail-download-label");
    if (dlLabel) dlLabel.textContent = hasCapImg ? "保存成图" : "下载原图";
    const sourceLabel =
      w.runKind === "batch"
        ? `套图批次（共 ${w.batchCount} 张）`
        : w.runKind === "multi"
          ? `单次多张（共 ${w.batchCount} 张）`
          : "单图创作";
    let capStyleLabel = "";
    if (hasCap) {
      const primarySt = normalizeCaptionStyleId(w.item.captionConfig?.style || w.item.captionStyle || "none");
      if (primarySt !== "none") {
        capStyleLabel = getCaptionStyleMeta(primarySt).label;
      } else {
        const firstExtra = (w.item.captionConfig?.extraLayers || []).find((l) => l && String(l.text || "").trim());
        capStyleLabel = firstExtra ? getCaptionStyleMeta(normalizeCaptionStyleId(firstExtra.style)).label : "贴纸配字";
      }
    }
    const extraMeta = [
      w.item.seed ? `<span>随机种子：<strong>${escHtml(w.item.seed)}</strong></span>` : "",
      w.item.elapsedSec ? `<span>耗时：<strong>${escHtml(w.item.elapsedSec)} 秒</strong></span>` : "",
      hasCap ? `<span>配字：<strong>${escHtml(capStyleLabel)}</strong></span>` : "",
    ].join("");
    $("#work-detail-meta").innerHTML = `
      <span>角色：<strong>${escHtml(w.charName)}</strong></span>
      <span>风格：<strong>${escHtml(w.worldName)}</strong></span>
      <span>比例：<strong>${escHtml(w.sess.ratio)}</strong></span>
      <span>来源：<strong>${escHtml(sourceLabel)}</strong></span>
      ${extraMeta}
    `;
  }

  function stepWorkDetail(delta) {
    const ids = (state.detailContextIds || []).filter((id) => Boolean(findWorkById(id)));
    if (ids.length <= 1) return;
    const idx = ids.indexOf(state.activeDetailWorkId);
    const base = idx >= 0 ? idx : 0;
    const nextIdx = (base + delta + ids.length) % ids.length;
    state.activeDetailWorkId = ids[nextIdx];
    state.detailShowOrig = false;
    syncWorkDetailDialog();
  }

  // =========================================================================
  // Real Streaming Multi-Image Generation, Queuing & Race-Free Polling
  // =========================================================================
  async function runRealGeneration(extraOverrides = {}) {
    if (state.isSubmitting) return false;
    const targetChannel = extraOverrides.channel || state.channel;
    if (targetChannel === "local_qwen" && environment && !environment.local_ready) {
      const prefEngine = environment.preferred_install_engine || environment.effective_local_engine || "none";
      let msg = "本机尚未配置本地生图引擎，请先前往设置安装或切换至云端接口";
      if (prefEngine === "sdcpp" && environment.sdcpp_eligible) {
        msg = environment.sdcpp_found
          ? "已找到低显存兼容引擎（sd-cli.exe），尚缺模型权重，请先补齐后再生成"
          : "当前显卡支持低显存兼容引擎，请先前往设置一键安装后再生成";
      } else if (environment.qil_found) {
        msg = "已找到 qil.exe，但运行环境或模型权重尚未安装完成，请先补齐后再生成";
      }
      showToast(msg, "去配置", () => {
        $("#open-engine-btn")?.click();
      });
      return false;
    }
    if (targetChannel === "cloud_ref" && environment && !environment.cloud_configured) {
      showToast("云端接口地址或 API Key 尚未填写保存", "去配置", () => {
        $("#open-engine-btn")?.click();
      });
      return false;
    }

    const effEngine = environment?.effective_local_engine || "";
    const isLocalSdcpp =
      targetChannel === "local_qwen" &&
      (serverSettings.local_backend_mode === "sdcpp" || effEngine === "sdcpp");
    if (isLocalSdcpp && !extraOverrides.rerollWorkId) {
      const reqCharIds = extraOverrides.charIds || getSelectedChars().map((c) => c.id);
      const reqGenMode = extraOverrides.genMode || state.genMode;
      const reqStyleMode = extraOverrides.styleMode || state.styleMode;
      const reqStyleRef = "styleRefUrl" in extraOverrides ? extraOverrides.styleRefUrl : state.styleRefUrl;
      const reqSolidBg = "solidBg" in extraOverrides ? Boolean(extraOverrides.solidBg) : state.solidBgRequested;
      const charCount = reqGenMode === "group" ? reqCharIds.length : 1;
      const hasStyleBoard = !reqSolidBg && (reqStyleMode === "world" || (reqStyleMode === "ref" && Boolean(reqStyleRef)));
      const totalInputImages = 1 + charCount + (hasStyleBoard ? 1 : 0);
      const rawVramSetting = serverSettings.local_sdcpp_vram_gb || "auto";
      const vramBudget =
        rawVramSetting !== "auto" && Number.isFinite(Number(rawVramSetting))
          ? Number(rawVramSetting)
          : Number(environment?.sdcpp_recommended_vram_gb || 3.5);
      if ((vramBudget <= 3.5 && totalInputImages >= 5) || (vramBudget <= 4.5 && totalInputImages >= 6)) {
        const preflightTip =
          vramBudget <= 3.5
            ? `当前显存上限（${vramBudget} GB）无法承载 ${totalInputImages} 张参考图同框，请减少角色数量、改用「套图」或切换云端接口`
            : `当前显存上限（${vramBudget} GB）下 ${totalInputImages} 张参考图同框极易失败或严重卡慢，请减少角色、改用「套图」或调高显存上限`;
        showToast(preflightTip, "去设置", () => {
          $("#open-engine-btn")?.click();
        });
        return false;
      }
      if (vramBudget > 4.5 && vramBudget <= 6.5 && totalInputImages >= 6) {
        showToast("当前显存上限下 4 人同框预计耗时 10–12 分钟，建议改用套图或 2–3 人同框");
      }
    }

    const hasRunning = Boolean(
      state.activeJob && (state.activeJob.status === "queued" || state.activeJob.status === "running")
    );
    const isReplaceMode = Boolean(extraOverrides.replaceActive) || serverSettings.queue_mode === "replace";
    const pausedPrevJobId = isReplaceMode && hasRunning ? state.activeJob?.id : null;

    state.isSubmitting = true;
    // Pause old poll BEFORE awaiting POST in replace mode so stale 350ms poll never flashes "cancelled" or shifts old queue!
    if (pausedPrevJobId) stopPolling();

    const submittedSessionId = state.activeSessionId;
    const sess = getActiveSession();
    const curRun = getActiveRun();

    const payload = {
      sessionId: sess?.id || null,
      activeRunId: curRun?.id && curRun.id !== "empty" ? curRun.id : null,
      charIds: getSelectedChars().map((c) => c.id),
      genMode: state.genMode,
      genCount: state.genCount,
      styleMode: state.styleMode,
      worldId: state.worldId,
      customStyleText: state.customStyleText,
      styleRefUrl: state.styleRefUrl,
      ratio: state.ratio,
      scenePresetId: state.scenePresetId,
      actionPresetId: state.actionPresetId,
      scene: ($("#scene-input").value || "").trim(),
      solidBg: state.solidBgRequested,
      forceSolidBg: false,
      forcePresetLighting: false,
      channel: state.channel,
      quality: state.speed,
      ...extraOverrides,
    };

    if (!payload.rerollWorkId && !("postCaption" in extraOverrides) && isAutoPostCaptionActive()) {
      const resolved = resolveEffectiveLayerText(state.autoPostCaption, true);
      const st = state.autoPostCaption.style;
      payload.postCaption = {
        style: st,
        text: resolved.text,
        subText: resolved.subText,
        captionStyle: st,
        captionText: resolved.text,
        captionConfig: { style: st, text: resolved.text, subText: resolved.subText },
      };
    }

    try {
      const job = await apiJson("/api/generate", { method: "POST", body: JSON.stringify(payload) });

      // Store ALL conflicts in non-volatile stage banner with captured payload snapshot!
      if (job.conflictsResolved && job.conflictsResolved.length > 0) {
        state.lastConflictContext = {
          sessionId: job.sessionId || sess?.id,
          conflicts: job.conflictsResolved,
          payload: { ...payload },
        };
      } else {
        state.lastConflictContext = null;
      }

      const resSess = await apiJson("/api/sessions");
      const userSwitchedAway = state.activeSessionId !== submittedSessionId;
      const stillRunning = Boolean(
        (state.activeJob && (state.activeJob.status === "queued" || state.activeJob.status === "running")) ||
        pollTimer !== null
      );

      if (stillRunning && !isReplaceMode) {
        // Real queue mode: keep tracking current active job and queue the new job ID!
        state.queuedJobIds.push(job.id);
        if (job.runId) queuedJobRunIds.set(job.id, job.runId);
        mergeSessionsFromServer(resSess.sessions);
        renderHistory();
        syncStudioUI();
        showToast(`已加入队列（当前排队 ${state.queuedJobIds.length} 项）`);
        return true;
      }

      if (isReplaceMode) {
        state.queuedJobIds = [];
        queuedJobRunIds.clear();
      }

      state.activeJob = job;
      state.jobStartedAt = Date.now();
      state.deletedWorkIds.clear();
      acquireWakeLockIfEnabled();

      mergeSessionsFromServer(resSess.sessions, userSwitchedAway ? null : job.sessionId, userSwitchedAway ? null : job.runId);
      if (!userSwitchedAway && job.sessionId) {
        state.activeSessionId = job.sessionId;
        if (!job.rerollWorkId) {
          state.multiStageView = "grid";
          state.multiFocusIndex = 0;
        }
      }

      lastMultiStageSig = "";
      renderHistory();
      syncStudioUI();
      startPollingJob(job.id);
      if (payload.quality === "turbo" && payload.actionPresetId === "facepalm_sigh") {
        showToast("「捂脸叹气」在快速模式（8步）易五官漂移，可在提示条切标准精绘（20步）");
      }
      return true;
    } catch (err) {
      if (pausedPrevJobId && state.activeJob?.id === pausedPrevJobId) {
        startPollingJob(pausedPrevJobId);
      }
      showToast(err.message);
      return false;
    } finally {
      state.isSubmitting = false;
    }
  }

  async function rerollSingleWorkItem(workId) {
    const w = findWorkById(workId);
    if (!w) return;
    const isGroupItem = Array.isArray(w.item.charIds) && w.item.charIds.length >= 2;
    await runRealGeneration({
      charIds: isGroupItem ? [...w.item.charIds] : [w.item.charId],
      genMode: isGroupItem ? "group" : "single",
      genCount: 1,
      rerollWorkId: workId,
    });
  }

  function stopPolling() {
    pollSeq += 1;
    clearTimeout(pollTimer);
    pollTimer = null;
    if (pollAbort) {
      try { pollAbort.abort(); } catch (_) {}
      pollAbort = null;
    }
  }

  function startPollingJob(jobId, { fromQueue = false } = {}) {
    stopPolling();
    const mySeq = pollSeq;
    pollFailCount = 0;
    let needsInitialSync = Boolean(fromQueue);

    const poll = async () => {
      pollTimer = null;
      if (mySeq !== pollSeq) return;
      pollAbort = new AbortController();
      try {
        const job = await apiJson(`/api/jobs/${encodeURIComponent(jobId)}`, { signal: pollAbort.signal });
        if (mySeq !== pollSeq) return;
        pollFailCount = 0;
        state.activeJob = job;

        let itemsChanged = false;
        if (needsInitialSync) {
          needsInitialSync = false;
          if (!job.rerollWorkId && job.sessionId && state.activeSessionId === job.sessionId && job.runId) {
            const s = sessions.find((x) => x.id === job.sessionId);
            const rIdx = s ? s.runs.findIndex((r) => r.id === job.runId) : -1;
            if (s && rIdx >= 0) {
              s.activeRunIndex = rIdx;
              state.multiStageView = "grid";
              state.multiFocusIndex = 0;
            }
          }
          itemsChanged = true;
        }

        // Remove retired run immediately when keep_versions=false swaps on image #1 (no ghost rail item!)
        if (job.replacedRunId && job.sessionId) {
          const targetSess = sessions.find((s) => s.id === job.sessionId);
          if (targetSess) {
            const oldIdx = targetSess.runs.findIndex((r) => r.id === job.replacedRunId);
            if (oldIdx >= 0 && targetSess.runs.length > 1) {
              targetSess.runs.splice(oldIdx, 1);
              const curIdx = targetSess.runs.findIndex((r) => r.id === job.runId);
              if (curIdx >= 0) targetSess.activeRunIndex = curIdx;
              else targetSess.activeRunIndex = Math.max(0, Math.min(targetSess.activeRunIndex || 0, targetSess.runs.length - 1));
              itemsChanged = true;
            }
          }
        }

        if (job.items && job.items.length > 0) {
          if (job.rerollWorkId) {
            const w = findWorkById(job.rerollWorkId);
            if (w && job.items[0] && w.item.image !== job.items[0].image) {
              Object.assign(w.item, job.items[0]);
              itemsChanged = true;
            }
          } else {
            const targetSess = sessions.find((s) => s.id === job.sessionId);
            const targetRun = targetSess?.runs.find((r) => r.id === job.runId);
            if (targetRun) {
              // Incrementally merge NEW items only (never wipe local stars/captions or resurrect deleted items!)
              const existingIds = new Set(targetRun.items.map((it) => it.id));
              for (const fresh of job.items) {
                if (!existingIds.has(fresh.id) && !state.deletedWorkIds.has(fresh.id)) {
                  targetRun.items.push(fresh);
                  existingIds.add(fresh.id);
                  itemsChanged = true;
                }
              }
            }
          }
        }

        if (itemsChanged) {
          lastMultiStageSig = "";
          renderHistory();
          syncStudioUI();
          if ($("#work-detail-dialog").open && job.rerollWorkId && state.activeDetailWorkId === job.rerollWorkId) {
            syncWorkDetailDialog();
          }
        } else {
          updateLiveProgressOnly(job);
        }

        if (job.status === "queued" || job.status === "running") {
          pollTimer = setTimeout(poll, 350);
          return;
        }

        // Terminal state reached
        state.activeJob = null;
        state.jobStartedAt = 0;
        const prevSessionId = state.activeSessionId;
        const resSess = await apiJson("/api/sessions");
        if (mySeq !== pollSeq) return;

        const stayedOnJobSession = prevSessionId === job.sessionId;
        mergeSessionsFromServer(
          resSess.sessions,
          stayedOnJobSession ? job.sessionId : null,
          stayedOnJobSession ? job.runId : null
        );
        lastMultiStageSig = "";
        renderHistory();
        syncStudioUI();
        if ($("#work-detail-dialog").open) syncWorkDetailDialog();

        if (job.status === "completed") {
          const chName = CHANNEL_LABELS[job.channel]?.short || "生图引擎";
          const jobRatio = job.ratio || state.ratio;
          const msg = job.rerollWorkId
            ? "已重抽该候选作品"
            : job.totalCount > 1
              ? `已完成 ${job.completedCount} 张作品生成（${chName}）`
              : `已生成新作品（${chName} · ${jobRatio}）`;
          if (!stayedOnJobSession && job.sessionId) {
            showToast(msg, "去查看", () => {
              state.activeSessionId = job.sessionId;
              const target = sessions.find((s) => s.id === job.sessionId);
              if (target) {
                const targetIdx = job.runId ? target.runs.findIndex((r) => r.id === job.runId) : -1;
                target.activeRunIndex = targetIdx >= 0 ? targetIdx : Math.min(job.activeRunIndex || 0, Math.max(0, target.runs.length - 1));
                loadSessionIntoState(target);
                switchView("studio");
              }
            });
          } else {
            showToast(msg);
          }
        } else if (job.status === "cancelled") {
          showToast(job.stageText || "已取消生成任务");
        } else if (job.status === "failed") {
          showToast(job.error || "生成失败，请检查引擎配置");
        }

        // Step automatically to next queued job if user queued additional runs
        if (state.queuedJobIds.length > 0) {
          const nextJobId = state.queuedJobIds.shift();
          queuedJobRunIds.delete(nextJobId);
          state.jobStartedAt = Date.now();
          startPollingJob(nextJobId, { fromQueue: true });
        } else {
          releaseWakeLock();
        }
      } catch (err) {
        if (err?.name === "AbortError" || mySeq !== pollSeq) return;
        pollFailCount += 1;
        if (pollFailCount <= 3) {
          pollTimer = setTimeout(poll, 700);
          return;
        }
        state.activeJob = null;
        state.jobStartedAt = 0;
        syncStudioUI();
        showToast(`查询生成进度中断：${err.message}`);
        if (state.queuedJobIds.length > 0) {
          const nextJobId = state.queuedJobIds.shift();
          queuedJobRunIds.delete(nextJobId);
          state.jobStartedAt = Date.now();
          startPollingJob(nextJobId, { fromQueue: true });
        } else {
          releaseWakeLock();
        }
      }
    };
    pollTimer = setTimeout(poll, 220);
  }

  async function cancelActiveJob() {
    if (!state.activeJob) return;
    try {
      await apiJson(`/api/jobs/${encodeURIComponent(state.activeJob.id)}/cancel`, { method: "POST", body: "{}" });
      showToast("正在取消当前任务…");
    } catch (err) {
      showToast(err.message);
    }
  }

  // =========================================================================
  // Post-Caption Workshop (True Pillow Preview, Multi-Layer Drag & Batch)
  // =========================================================================
  function syncAutoCaptionUI() {
    const apc = state.autoPostCaption;
    const meta = getCaptionStyleMeta(apc.style);
    const active = isAutoPostCaptionActive();
    setComposerSlotState("composer-slot-caption", active, active ? `配字：${meta.label}` : "自动配字", "clear-auto-cap-slot-btn");
    syncComposerDeckState();

    $$("[data-auto-cap-style]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.autoCapStyle === apc.style);
    });
    const popTxt = $("#auto-cap-text-input");
    if (popTxt) {
      if (popTxt.value !== apc.text) popTxt.value = apc.text;
      popTxt.placeholder = meta.sampleText ? `如：${meta.sampleText}` : "输入生成后自动叠加的配字…";
    }
    const popSub = $("#auto-cap-sub-input");
    if (popSub && popSub.value !== apc.subText) popSub.value = apc.subText;
    const popSubWrap = $("#auto-cap-sub-wrap");
    if (popSubWrap) {
      popSubWrap.hidden = !meta.supportsSubText;
      if (popSub) {
        popSub.placeholder = meta.sampleSubText ? `如：${meta.sampleSubText}` : (meta.subPlaceholder || "副文案 / 下半句反转");
      }
    }

    const wbSel = $("#wb-auto-cap-style");
    if (wbSel && wbSel.value !== apc.style) wbSel.value = apc.style;
    const wbFields = $("#wb-auto-cap-fields");
    if (wbFields) wbFields.hidden = apc.style === "none";
    const wbTxt = $("#wb-auto-cap-text");
    if (wbTxt) {
      if (wbTxt.value !== apc.text) wbTxt.value = apc.text;
      wbTxt.placeholder = meta.sampleText ? `如：${meta.sampleText}` : "输入成图后自动叠加的文字…";
    }
    const wbSubWrap = $("#wb-auto-cap-sub-wrap");
    const wbSub = $("#wb-auto-cap-sub");
    if (wbSubWrap) wbSubWrap.hidden = !meta.supportsSubText;
    if (wbSub) {
      if (wbSub.value !== apc.subText) wbSub.value = apc.subText;
      wbSub.placeholder = meta.sampleSubText ? `如：${meta.sampleSubText}` : (meta.subPlaceholder || "副文案 / 下半句反转");
    }
  }

  function getActiveCaptionLayer() {
    const draft = state.postCapDraft;
    if (!draft) return null;
    if (state.postCapActiveLayerIndex === 0) return draft;
    return draft.extraLayers[state.postCapActiveLayerIndex - 1] || draft;
  }

  function cancelCaptionPreview() {
    clearTimeout(postCapPreviewTimer);
    postCapPreviewTimer = null;
    clearTimeout(postCapLoadingTimer);
    postCapLoadingTimer = null;
    if (postCapPreviewAbort) {
      try { postCapPreviewAbort.abort(); } catch (_) {}
      postCapPreviewAbort = null;
    }
    postCapPreviewSeq += 1;
    const loader = $("#post-caption-loading");
    if (loader) loader.hidden = true;
  }

  function buildSmartCaptionPhrases(work) {
    const pool = [];
    const worldId = String(work?.sess?.worldId || "");
    const actionId = String(work?.sess?.actionPresetId || "");
    const sceneTxt = String(work?.sess?.scene || "");
    const isMultiChar = Array.isArray(work?.item?.charIds) && work.item.charIds.length >= 2;
    const draft = state.postCapDraft;
    if (draft?.style === "burst") pool.push(...CAPTION_PHRASES.burst);
    if (/shuimo|ink|dunhuang|ukiyo|gothic/.test(worldId)) pool.push(...CAPTION_PHRASES.cinema);
    if (/雨|夜|灯|街|光|窗|雾|夕/.test(sceneTxt)) pool.push(...CAPTION_PHRASES.cinema);
    if (/喝|吃|茶|咖啡|饮|饭|面|甜|饼/.test(sceneTxt)) pool.push(...CAPTION_PHRASES.food);
    if (/墨镜|cool|叉腰/.test(actionId)) pool.push("稳住，其实我也慌", "没空忧伤。", "话放这儿了", "表面风平浪静｜其实很得意");
    if (isMultiChar || draft?.style === "bubble" || draft?.style === "burst") pool.push(...CAPTION_PHRASES.social);
    pool.push(...CAPTION_PHRASES.mood, ...CAPTION_PHRASES.work, ...CAPTION_PHRASES.cinema, ...CAPTION_PHRASES.food, ...CAPTION_PHRASES.burst);
    return [...new Set(pool)];
  }

  function renderCaptionLayerBar() {
    const bar = $("#post-caption-layers-bar");
    const draft = state.postCapDraft;
    if (!bar || !draft) return;
    bar.textContent = "";

    const primaryMeta = draft.style === "none" ? { icon: "ph-text-t" } : getCaptionStyleMeta(draft.style);
    const primaryLabel = draft.text.trim().slice(0, 6) || "文字 1";
    const primaryBtn = document.createElement("button");
    primaryBtn.type = "button";
    primaryBtn.className = `caption-layer-pill${state.postCapActiveLayerIndex === 0 ? " active" : ""}`;
    primaryBtn.setAttribute("role", "tab");
    primaryBtn.setAttribute("aria-selected", String(state.postCapActiveLayerIndex === 0));
    primaryBtn.innerHTML = `<i class="ph ${escHtml(primaryMeta.icon)}" aria-hidden="true"></i><span>${escHtml(primaryLabel)}</span>`;
    primaryBtn.addEventListener("click", () => {
      state.postCapActiveLayerIndex = 0;
      state.postCapSelection = null;
      syncPostCaptionModal(false);
    });
    bar.appendChild(primaryBtn);

    draft.extraLayers.forEach((layer, idx) => {
      const layerIdx = idx + 1;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `caption-layer-pill${state.postCapActiveLayerIndex === layerIdx ? " active" : ""}`;
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", String(state.postCapActiveLayerIndex === layerIdx));
      const meta = getCaptionStyleMeta(layer.style);
      const shortTxt = layer.text.trim().slice(0, 6) || `文字 ${layerIdx + 1}`;
      btn.innerHTML = `<i class="ph ${escHtml(meta.icon)}" aria-hidden="true"></i><span>${escHtml(shortTxt)}</span>`;
      btn.addEventListener("click", () => {
        state.postCapActiveLayerIndex = layerIdx;
        state.postCapSelection = null;
        syncPostCaptionModal(false);
      });
      bar.appendChild(btn);
    });

    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.id = "add-caption-layer-btn";
    addBtn.className = "caption-layer-pill add-layer-btn";
    addBtn.disabled = draft.extraLayers.length >= 4;
    addBtn.innerHTML = `<i class="ph ph-plus" aria-hidden="true"></i><span>添加文字</span>`;
    addBtn.addEventListener("click", () => {
      const d = state.postCapDraft;
      if (!d) return;
      if (d.style === "none" && d.extraLayers.length === 0) {
        d.style = "topstroke";
        d.posX = 0.5;
        d.posY = 0.04;
        d.align = "center";
        d.text = "";
        state.postCapActiveLayerIndex = 0;
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
        announceCaption("已添加文字 1");
        return;
      }
      if (d.extraLayers.length >= 4) return;
      const occupied = [];
      if (d.style !== "none") occupied.push([d.posX, d.posY]);
      d.extraLayers.forEach((l) => occupied.push([l.posX, l.posY]));
      let spot = EXTRA_LAYER_SPOTS[d.extraLayers.length % EXTRA_LAYER_SPOTS.length];
      if (occupied.length > 0) {
        let bestScore = -1;
        EXTRA_LAYER_SPOTS.forEach((cand) => {
          const minDist = Math.min(
            ...occupied.map(([ox, oy]) => Math.hypot((cand.posX - ox) * 0.85, (cand.posY - oy) * 1.25))
          );
          if (minDist > bestScore + 0.001) {
            bestScore = minDist;
            spot = cand;
          }
        });
      }
      const nextStyle = d.style === "bubble" ? "bubble" : (d.style === "burst" ? "burst" : "topstroke");
      const defaults = createDefaultLayerProps(nextStyle);
      const newLayer = {
        id: `layer-${Date.now()}-${Math.floor(Math.random() * 1000)}`,
        style: nextStyle,
        text: "",
        fontFamily: defaults.fontFamily,
        fontBold: false,
        fontScale: 0.95,
        align: "center",
        posX: spot.posX,
        posY: spot.posY,
        textColor: "",
        accentColor: "",
        bgOpacity: defaults.bgOpacity,
        strokeScale: defaults.strokeScale,
        textDir: "horizontal",
        tailDir: spot.tailDir,
        textSpans: [],
      };
      d.extraLayers.push(newLayer);
      state.postCapActiveLayerIndex = d.extraLayers.length;
      state.postCapSelection = null;
      state.postCapShowOrig = false;
      syncPostCaptionModal(true, 0);
      announceCaption(`已添加文字 ${state.postCapActiveLayerIndex + 1}`);
    });
    bar.appendChild(addBtn);

    if (draft.extraLayers.length >= 1) {
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.id = "del-caption-layer-btn";
      delBtn.className = "caption-layer-pill del-layer-btn";
      const delNum = state.postCapActiveLayerIndex + 1;
      delBtn.setAttribute("aria-label", `删除文字 ${delNum}`);
      delBtn.title = `删除文字 ${delNum}`;
      delBtn.innerHTML = `<i class="ph ph-trash" aria-hidden="true"></i><span>删除</span>`;
      delBtn.addEventListener("click", () => {
        const d = state.postCapDraft;
        if (!d || d.extraLayers.length < 1) return;
        if (state.postCapActiveLayerIndex === 0) {
          const promoted = d.extraLayers.shift();
          d.style = promoted.style;
          d.text = promoted.text;
          d.subText = "";
          d.fontFamily = promoted.fontFamily;
          d.fontBold = Boolean(promoted.fontBold);
          d.fontScale = promoted.fontScale;
          d.align = promoted.align;
          d.posX = promoted.posX;
          d.posY = promoted.posY;
          d.textColor = promoted.textColor;
          d.accentColor = promoted.accentColor;
          d.bgOpacity = promoted.bgOpacity;
          d.strokeScale = promoted.strokeScale;
          d.textDir = promoted.textDir;
          d.tailDir = promoted.tailDir;
          d.textSpans = promoted.textSpans || [];
          d.subTextSpans = [];
          postCapPendingDropMap.clear();
          state.postCapActiveLayerIndex = 0;
          state.postCapSelection = null;
          announceCaption("已删除文字 1");
        } else {
          const rmIdx = state.postCapActiveLayerIndex - 1;
          d.extraLayers.splice(rmIdx, 1);
          postCapPendingDropMap.clear();
          state.postCapActiveLayerIndex = Math.max(0, rmIdx);
          state.postCapSelection = null;
          announceCaption(`已删除文字 ${rmIdx + 2}`);
        }
        syncPostCaptionModal(true, 0);
      });
      bar.appendChild(delBtn);
    }
  }

  function closeCaptionFlyouts() {
    ["#caption-inspire-popover", "#text-color-popover", "#accent-color-popover"].forEach((sel) => {
      const pop = $(sel);
      if (pop && pop.matches(":popover-open")) {
        try { pop.hidePopover?.(); } catch (_) {}
      }
    });
  }

  function syncCustomColorPanelUI(channel, hexColor) {
    const cleanHex = String(hexColor || "#FFFFFF").toUpperCase();
    const hsv = customHsvState[channel] || hexToHsv(cleanHex);
    const pad = $(`#${channel}-color-sv-pad`);
    const thumb = $(`#${channel}-color-sv-thumb`);
    const hue = $(`#${channel}-color-hue-range`);
    const hexInput = $(`#${channel}-color-hex-input`);
    const hexSwatch = $(`#${channel}-color-hex-swatch`);
    const pureHueHex = hsvToHex(hsv.h, 1, 1);
    if (pad) {
      pad.style.backgroundColor = pureHueHex;
      pad.setAttribute(
        "aria-valuetext",
        `${cleanHex}，色相 ${Math.round(hsv.h)}°，饱和度 ${Math.round(hsv.s * 100)}%，明度 ${Math.round(hsv.v * 100)}%`
      );
    }
    if (thumb) {
      thumb.style.left = `${(hsv.s * 100).toFixed(2)}%`;
      thumb.style.top = `${((1 - hsv.v) * 100).toFixed(2)}%`;
      thumb.style.backgroundColor = cleanHex;
    }
    if (hue && document.activeElement !== hue) hue.value = String(Math.round(hsv.h));
    if (hexSwatch) hexSwatch.style.background = cleanHex;
    if (hexInput && document.activeElement !== hexInput) hexInput.value = cleanHex;
  }

  function renderCaptionColorGrid({
    channel,
    popoverId,
    gridId,
    customToggleId,
    customSwatchId,
    customHexId,
    previewChipId,
    valueLabelId,
    displayValueText,
    previewChipHex,
    presets,
    selectedHex,
    defaultHex,
    defaultLabelText,
    onPick,
  }) {
    const grid = $(gridId);
    const customToggle = $(customToggleId);
    const customSwatch = $(customSwatchId);
    const customHex = $(customHexId);
    const previewChip = $(previewChipId);
    const valueLabel = $(valueLabelId);
    if (!grid) return;

    grid.textContent = "";

    const normSel = selectedHex === "__MIXED__" ? "__MIXED__" : String(selectedHex || "").toUpperCase();
    const isPreset = normSel === "" || presets.includes(normSel);
    const activeDisplayHex = (normSel && normSel !== "__MIXED__") ? normSel : defaultHex;
    const isCustomActive = normSel !== "__MIXED__" && !isPreset && /^#[0-9A-F]{6}$/.test(normSel);

    const makeSwatch = (colorVal, bgHex, label) => {
      const btn = document.createElement("button");
      btn.type = "button";
      const isSelected = normSel === colorVal;
      btn.className = `cap-color-cell${isSelected ? " active" : ""}`;
      btn.dataset.capSwatch = colorVal;
      btn.setAttribute("role", "radio");
      btn.setAttribute("aria-checked", String(isSelected));
      btn.setAttribute("aria-label", label);
      btn.title = label;
      btn.style.background = bgHex;
      btn.style.color = isLightHexColor(bgHex) ? "#18181B" : "#FFFFFF";
      if (isSelected) {
        btn.innerHTML = `<i class="ph ph-check" aria-hidden="true"></i>`;
      }
      btn.addEventListener("click", () => {
        onPick(colorVal);
        const pop = $(popoverId);
        if (pop && pop.matches(":popover-open")) {
          try { pop.hidePopover?.(); } catch (_) {}
        }
      });
      return btn;
    };

    grid.appendChild(makeSwatch("", defaultHex, defaultLabelText || `默认（${defaultHex}）`));
    presets.forEach((hex) => grid.appendChild(makeSwatch(hex, hex, hex)));

    if (previewChip) previewChip.style.background = previewChipHex || activeDisplayHex;
    if (valueLabel) valueLabel.textContent = displayValueText !== undefined ? displayValueText : (normSel || "默认");
    if (customToggle) customToggle.classList.toggle("active", isCustomActive);
    if (customSwatch) customSwatch.style.background = activeDisplayHex;
    if (customHex) customHex.textContent = activeDisplayHex;

    // Keep HSV memory synchronized when switching preset/layer unless user is actively dragging
    if (channel && activeDisplayHex !== hsvToHex(customHsvState[channel].h, customHsvState[channel].s, customHsvState[channel].v)) {
      customHsvState[channel] = hexToHsv(activeDisplayHex);
    }
    if (channel) syncCustomColorPanelUI(channel, activeDisplayHex);
  }

  function applySpanColorToSelection(colorHexOrEmpty, { refreshModal = true, delayMs = 0 } = {}) {
    const selInfo = getActiveSelectionScaleInfo();
    const layer = getActiveCaptionLayer();
    const draft = state.postCapDraft;
    if (!selInfo || !layer || !draft) return false;
    const targetText = selInfo.isSub ? draft.subText : layer.text;
    const baseArr = selInfo.isSub ? [...(draft.subTextSpans || [])] : [...(layer.textSpans || [])];
    const cleanCol = colorHexOrEmpty ? String(colorHexOrEmpty).trim().toUpperCase() : "";
    // Omit scale/font/bold keys so existing per-char attributes are preserved independently!
    const patched = applyClientSpanPatch(baseArr, targetText, { start: selInfo.start, end: selInfo.end, color: cleanCol });
    if (!patched.ok) return false;
    if (selInfo.isSub) draft.subTextSpans = patched.spans;
    else layer.textSpans = patched.spans;
    state.postCapShowOrig = false;
    if (refreshModal) {
      syncPostCaptionModal(true, delayMs);
    } else {
      renderCaptionSpanChips();
      scheduleCaptionPreview(delayMs);
    }
    return true;
  }

  function applySpanFontToSelection(fontId) {
    const selInfo = getActiveSelectionScaleInfo();
    const layer = getActiveCaptionLayer();
    const draft = state.postCapDraft;
    if (!selInfo || !layer || !draft || !VALID_FONT_IDS.has(fontId)) return false;
    const targetText = selInfo.isSub ? draft.subText : layer.text;
    const baseArr = selInfo.isSub ? [...(draft.subTextSpans || [])] : [...(layer.textSpans || [])];
    const patchFont = fontId === layer.fontFamily ? "" : fontId;
    // Omit scale/color/bold keys so existing per-char attributes are preserved independently!
    const patched = applyClientSpanPatch(baseArr, targetText, { start: selInfo.start, end: selInfo.end, font: patchFont });
    if (!patched.ok) return false;
    if (selInfo.isSub) draft.subTextSpans = patched.spans;
    else layer.textSpans = patched.spans;
    state.postCapShowOrig = false;
    syncPostCaptionModal(true, 0);
    return true;
  }

  function toggleSpanBoldOnSelection() {
    const selInfo = getActiveSelectionScaleInfo();
    const layer = getActiveCaptionLayer();
    const draft = state.postCapDraft;
    if (!selInfo || !layer || !draft) return false;
    const targetText = selInfo.isSub ? draft.subText : layer.text;
    const baseArr = selInfo.isSub ? [...(draft.subTextSpans || [])] : [...(layer.textSpans || [])];
    const nextBold = !selInfo.allBold;
    const patchBold = nextBold === Boolean(layer.fontBold) ? null : nextBold;
    // Omit scale/color/font keys so existing per-char attributes are preserved independently!
    const patched = applyClientSpanPatch(baseArr, targetText, { start: selInfo.start, end: selInfo.end, bold: patchBold });
    if (!patched.ok) return false;
    if (selInfo.isSub) draft.subTextSpans = patched.spans;
    else layer.textSpans = patched.spans;
    state.postCapShowOrig = false;
    syncPostCaptionModal(true, 0);
    return true;
  }

  function renderCaptionColorGrids() {
    const layer = getActiveCaptionLayer();
    if (!layer) return;
    const meta = getCaptionStyleMeta(layer.style);
    const selInfo = getActiveSelectionScaleInfo();

    const textTrig = $("#text-color-picker-trigger");
    const textTrigLabel = $("#post-caption-text-color-label");
    const textScopePill = $("#text-color-scope-pill");
    const textScopeText = $("#text-color-scope-text");
    if (selInfo) {
      const shortSnip = Array.from(selInfo.snippet).slice(0, 6).join("") + (cpLen(selInfo.snippet) > 6 ? "…" : "");
      if (textTrig) textTrig.classList.add("is-partial-scope");
      if (textTrigLabel) textTrigLabel.textContent = "局部色";
      if (textScopePill) textScopePill.hidden = false;
      if (textScopeText) textScopeText.textContent = `局部「${shortSnip}」`;
      renderCaptionColorGrid({
        channel: "text",
        popoverId: "#text-color-popover",
        gridId: "#post-caption-text-color-grid",
        customToggleId: "#text-color-custom-toggle",
        customSwatchId: "#text-color-custom-swatch",
        customHexId: "#text-color-custom-hex",
        previewChipId: "#text-color-preview-chip",
        valueLabelId: "#text-color-value-label",
        displayValueText: selInfo.mixedColor ? "混色" : (selInfo.spanColor || "跟随整段"),
        previewChipHex: selInfo.spanColor || selInfo.baseTextHex,
        presets: TEXT_COLOR_PRESETS,
        selectedHex: selInfo.mixedColor ? "__MIXED__" : selInfo.spanColor,
        defaultHex: selInfo.baseTextHex,
        defaultLabelText: `跟随整段（${selInfo.baseTextHex}）`,
        onPick: (val) => applySpanColorToSelection(val, { refreshModal: true, delayMs: 0 }),
      });
    } else {
      if (textTrig) textTrig.classList.remove("is-partial-scope");
      if (textTrigLabel) textTrigLabel.textContent = "文字色";
      if (textScopePill) textScopePill.hidden = true;
      renderCaptionColorGrid({
        channel: "text",
        popoverId: "#text-color-popover",
        gridId: "#post-caption-text-color-grid",
        customToggleId: "#text-color-custom-toggle",
        customSwatchId: "#text-color-custom-swatch",
        customHexId: "#text-color-custom-hex",
        previewChipId: "#text-color-preview-chip",
        valueLabelId: "#text-color-value-label",
        presets: TEXT_COLOR_PRESETS,
        selectedHex: layer.textColor,
        defaultHex: meta.defaultTextColor,
        onPick: (val) => {
          const cur = getActiveCaptionLayer();
          if (!cur) return;
          cur.textColor = val;
          state.postCapShowOrig = false;
          syncPostCaptionModal(true, 0);
        },
      });
    }

    const accentShort =
      layer.style === "topstroke" || layer.style === "meme_duet"
        ? "描边色"
        : layer.style === "bottom_sub"
          ? "底条色"
          : "底框色";
    const accentFull =
      layer.style === "topstroke" || layer.style === "meme_duet"
        ? "描边颜色"
        : layer.style === "bottom_sub"
          ? "描边与底条颜色"
          : "底框颜色";
    const accentLabel = $("#post-caption-accent-label");
    if (accentLabel) accentLabel.textContent = accentShort;
    const accentTitle = $("#accent-color-popover-title");
    if (accentTitle) accentTitle.textContent = accentFull;

    renderCaptionColorGrid({
      channel: "accent",
      popoverId: "#accent-color-popover",
      gridId: "#post-caption-accent-color-grid",
      customToggleId: "#accent-color-custom-toggle",
      customSwatchId: "#accent-color-custom-swatch",
      customHexId: "#accent-color-custom-hex",
      previewChipId: "#accent-color-preview-chip",
      valueLabelId: "#accent-color-value-label",
      presets: ACCENT_COLOR_PRESETS,
      selectedHex: layer.accentColor,
      defaultHex: meta.defaultAccentColor,
      onPick: (val) => {
        const cur = getActiveCaptionLayer();
        if (!cur) return;
        cur.accentColor = val;
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
      },
    });
  }

  function getActiveSelectionScaleInfo() {
    const sel = state.postCapSelection;
    const draft = state.postCapDraft;
    if (!sel || !draft || sel.layerIndex !== state.postCapActiveLayerIndex) return null;
    const isPrimary = sel.layerIndex === 0;
    const layer = getActiveCaptionLayer();
    if (!layer || layer.style === "none") return null;
    const meta = getCaptionStyleMeta(layer.style);
    const isSub = isPrimary && sel.field === "sub";
    const textVal = isSub ? draft.subText : layer.text;
    const len = cpLen(textVal);
    if (!len || sel.start >= sel.end || sel.start >= len) return null;
    const clampedEnd = Math.min(len, sel.end);
    const spans = isSub ? (draft.subTextSpans || []) : (layer.textSpans || []);

    const charScales = new Array(len).fill(1.0);
    const charColors = new Array(len).fill("");
    const charFonts = new Array(len).fill("");
    const charBolds = new Array(len).fill(null);
    for (const sp of spans) {
      const s = Math.max(0, Math.min(len, sp.start));
      const e = Math.max(0, Math.min(len, sp.end));
      for (let i = s; i < e; i++) {
        if (Number.isFinite(Number(sp.scale))) charScales[i] = Number(sp.scale);
        if (sp.color) charColors[i] = sp.color;
        if (sp.font) charFonts[i] = sp.font;
        if (typeof sp.bold === "boolean") charBolds[i] = sp.bold;
      }
    }
    const spanScale = charScales[sel.start] ?? 1.0;
    const firstCol = charColors[sel.start] || "";
    let firstNonEmpty = firstCol;
    let mixedColor = false;
    const baseLayerFont = layer.fontFamily || "sans";
    const baseLayerBold = Boolean(layer.fontBold);
    const firstEffFont = charFonts[sel.start] || baseLayerFont;
    let firstRawFont = charFonts[sel.start] || "";
    let mixedFont = false;
    let mixedRawFont = false;
    let allBold = true;
    let anyBold = false;
    for (let i = sel.start; i < clampedEnd; i++) {
      if (i > sel.start) {
        const ci = charColors[i] || "";
        if (!firstNonEmpty && ci) firstNonEmpty = ci;
        if (ci !== firstCol) mixedColor = true;
        const ef = charFonts[i] || baseLayerFont;
        if (ef !== firstEffFont) mixedFont = true;
        const rf = charFonts[i] || "";
        if (rf !== firstRawFont) mixedRawFont = true;
      }
      const eb = charBolds[i] !== null ? charBolds[i] : baseLayerBold;
      if (eb) anyBold = true;
      else allBold = false;
    }
    const spanColor = mixedColor ? firstNonEmpty : firstCol;
    const effectiveFont = mixedFont ? "" : firstEffFont;
    const spanFont = mixedRawFont ? "" : firstRawFont;
    const mixedBold = anyBold && !allBold;

    let baseTextHex = layer.textColor || meta.defaultTextColor;
    if (isSub && layer.style !== "meme_duet") {
      if (layer.style === "bottom_sub") baseTextHex = "#F8FAFC";
      else if (layer.style === "blackbar") baseTextHex = "#D4B46A";
      else if (layer.style === "polaroid") baseTextHex = "#71717A";
    }

    return {
      field: sel.field,
      isSub,
      start: sel.start,
      end: clampedEnd,
      snippet: cpSlice(textVal, sel.start, clampedEnd).replace(/\n/g, " "),
      spanScale,
      baseTextHex,
      spanColor,
      mixedColor,
      effectiveFont,
      mixedFont,
      spanFont,
      allBold,
      anyBold,
      mixedBold,
      visualPct: Math.max(50, Math.min(220, Math.round((Number(layer.fontScale) || 1) * spanScale * 100))),
    };
  }

  function renderCaptionSpanChips() {
    const wrap = $("#post-caption-span-chips");
    const draft = state.postCapDraft;
    const layer = getActiveCaptionLayer();
    if (!wrap || !draft || !layer || layer.style === "none") {
      if (wrap) { wrap.hidden = true; wrap.textContent = ""; }
      return;
    }
    const isPrimary = state.postCapActiveLayerIndex === 0;
    const entries = [];
    (layer.textSpans || []).forEach((sp) => entries.push({ field: "main", text: layer.text, sp }));
    if (isPrimary) {
      (draft.subTextSpans || []).forEach((sp) => entries.push({ field: "sub", text: draft.subText, sp }));
    }
    wrap.textContent = "";
    if (!entries.length) {
      wrap.hidden = true;
      return;
    }
    wrap.hidden = false;
    entries.forEach(({ field, text, sp }) => {
      const chip = document.createElement("span");
      chip.className = "caption-span-chip";
      const snippetRaw = cpSlice(text, sp.start, sp.end).replace(/\n/g, " ");
      const snippetShort = Array.from(snippetRaw).slice(0, 6).join("") + (cpLen(snippetRaw) > 6 ? "…" : "");
      const hasScale = Math.abs(sp.scale - 1.0) >= 0.01;
      const visualPct = Math.round((Number(layer.fontScale) || 1) * sp.scale * 100);

      const mainBtn = document.createElement("button");
      mainBtn.type = "button";
      mainBtn.className = "caption-span-chip-main";
      if (sp.color) {
        const dot = document.createElement("span");
        dot.className = "caption-span-color-dot";
        dot.style.background = sp.color;
        dot.setAttribute("aria-hidden", "true");
        mainBtn.appendChild(dot);
      }
      const lblSpan = document.createElement("span");
      const tokens = [snippetShort];
      if (sp.font && FONT_SHORT_LABELS[sp.font]) tokens.push(FONT_SHORT_LABELS[sp.font]);
      if (sp.bold === true) tokens.push("粗");
      else if (sp.bold === false) tokens.push("细");
      if (hasScale) tokens.push(`${visualPct}%`);
      lblSpan.textContent = tokens.join(" ");
      mainBtn.appendChild(lblSpan);
      mainBtn.addEventListener("click", () => {
        const inputEl = field === "sub" ? $("#post-caption-sub-input") : $("#post-caption-input");
        if (!inputEl) return;
        state.postCapSelection = {
          field,
          layerIndex: state.postCapActiveLayerIndex,
          start: sp.start,
          end: sp.end,
          previewText: snippetRaw,
        };
        inputEl.focus();
        inputEl.setSelectionRange(cpToUtf16Offset(text, sp.start), cpToUtf16Offset(text, sp.end));
        syncPostCaptionModal(false);
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "caption-span-chip-del";
      delBtn.setAttribute("aria-label", `移除「${snippetRaw}」局部样式`);
      delBtn.title = "恢复默认样式";
      delBtn.innerHTML = `<i class="ph ph-x" aria-hidden="true"></i>`;
      delBtn.addEventListener("click", () => {
        const targetArr = field === "sub" ? [...(draft.subTextSpans || [])] : [...(layer.textSpans || [])];
        targetArr.push({ start: sp.start, end: sp.end, scale: 1.0, color: "", font: "", bold: null });
        const resetNorm = normalizeClientSpans(targetArr, text);
        if (field === "sub") draft.subTextSpans = resetNorm;
        else layer.textSpans = resetNorm;
        if (
          state.postCapSelection &&
          state.postCapSelection.field === field &&
          state.postCapSelection.start === sp.start &&
          state.postCapSelection.end === sp.end
        ) {
          state.postCapSelection = null;
        }
        syncPostCaptionModal(true, 0);
      });

      chip.append(mainBtn, delBtn);
      wrap.appendChild(chip);
    });
  }

  function renderCaptionPosGrid() {
    const grid = $("#post-caption-pos-grid");
    if (!grid) return;
    grid.textContent = "";
    const layer = getActiveCaptionLayer();
    CAPTION_POS_PRESETS.forEach((pos) => {
      const btn = document.createElement("button");
      btn.type = "button";
      const isAct = layer && Math.abs(layer.posX - pos.x) <= 0.16 && Math.abs(layer.posY - pos.y) <= 0.16;
      btn.className = `caption-pos-dot${isAct ? " active" : ""}`;
      btn.title = pos.label;
      btn.setAttribute("aria-label", `移到${pos.label}`);
      btn.addEventListener("click", () => {
        const cur = getActiveCaptionLayer();
        if (!cur) return;
        cur.posX = pos.x;
        cur.posY = pos.y;
        syncPostCaptionModal(true, 0);
        announceCaption(`已将图层移到${pos.label}`);
      });
      grid.appendChild(btn);
    });
  }

  function renderCaptionPhraseCats() {
    const wrap = $("#caption-phrase-cats");
    if (!wrap) return;
    wrap.textContent = "";
    CAPTION_PHRASE_CATS.forEach((cat) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `caption-cat-pill${state.postCapPhraseCat === cat.id ? " active" : ""}`;
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", String(state.postCapPhraseCat === cat.id));
      btn.textContent = cat.label;
      btn.addEventListener("click", () => {
        state.postCapPhraseCat = cat.id;
        state.postCapPhraseSeed = 0;
        renderCaptionPhraseCats();
        renderCaptionPhrases();
      });
      wrap.appendChild(btn);
    });
  }

  function applyCaptionPhrase(phrase) {
    const cur = getActiveCaptionLayer();
    if (!cur || !phrase) return;
    const isPrimary = state.postCapActiveLayerIndex === 0;
    if (isPrimary && cur.style === "none") {
      cur.style = "redbar";
    }
    if (isPrimary && cur.style === "meme_duet" && phrase.includes("｜")) {
      const [top, bot] = phrase.split("｜");
      cur.text = (top || "").trim();
      cur.subText = (bot || "").trim();
      cur.subTextSpans = [];
    } else {
      cur.text = phrase.replace(/｜/g, "\n");
    }
    cur.textSpans = [];
    state.postCapSelection = null;
    state.postCapShowOrig = false;
    syncPostCaptionModal(true, 0);
  }

  function renderCaptionPhrases() {
    const list = $("#caption-phrase-list");
    if (!list) return;
    list.textContent = "";
    const work = findWorkById(state.postCapTargetId);
    const all = state.postCapPhraseCat === "smart"
      ? buildSmartCaptionPhrases(work)
      : (CAPTION_PHRASES[state.postCapPhraseCat] || CAPTION_PHRASES.mood);
    const pageSize = 5;
    const offset = all.length > pageSize ? (state.postCapPhraseSeed * pageSize) % all.length : 0;
    const chosen = [];
    for (let i = 0; i < Math.min(pageSize, all.length); i++) {
      chosen.push(all[(offset + i) % all.length]);
    }
    chosen.forEach((phrase) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "caption-phrase-chip";
      btn.textContent = phrase;
      btn.addEventListener("click", () => {
        applyCaptionPhrase(phrase);
        const pop = $("#caption-inspire-popover");
        if (pop && pop.matches(":popover-open")) {
          try { pop.hidePopover?.(); } catch (_) {}
        }
      });
      list.appendChild(btn);
    });
  }

  function preloadPreviewImage(src) {
    if (!src) return Promise.resolve(null);
    return new Promise((resolve) => {
      const img = new Image();
      img.onload = () => {
        if (typeof img.decode === "function") {
          img.decode().catch(() => {}).finally(() => resolve(src));
        } else {
          resolve(src);
        }
      };
      img.onerror = () => resolve(null);
      img.src = src;
    });
  }

  function renderCaptionSprites(boxes) {
    const wrap = $("#post-caption-sprites");
    if (!wrap) return;
    wrap.textContent = "";
    if (!Array.isArray(boxes)) return;
    boxes.forEach((box) => {
      if (!box.draggable || !box.spriteDataUrl) return;
      const img = document.createElement("img");
      img.className = "caption-layer-sprite";
      img.dataset.layerIndex = String(box.layerIndex);
      img.alt = "";
      img.draggable = false;
      img.src = box.spriteDataUrl;
      const sx = Number.isFinite(Number(box.sx)) ? Number(box.sx) : box.x;
      const sy = Number.isFinite(Number(box.sy)) ? Number(box.sy) : box.y;
      const sw = Number.isFinite(Number(box.sw)) ? Number(box.sw) : box.w;
      const sh = Number.isFinite(Number(box.sh)) ? Number(box.sh) : box.h;
      img.style.left = `${(sx * 100).toFixed(4)}%`;
      img.style.top = `${(sy * 100).toFixed(4)}%`;
      img.style.width = `${(sw * 100).toFixed(4)}%`;
      img.style.height = `${(sh * 100).toFixed(4)}%`;
      wrap.appendChild(img);
    });
  }

  function hideCaptionSpritesToComposite() {
    const wrap = $("#post-caption-sprites");
    const imgEl = $("#post-caption-img");
    if (wrap) {
      wrap.querySelectorAll(".caption-layer-sprite").forEach((el) => { el.style.transform = ""; });
      wrap.hidden = true;
    }
    if (imgEl && postCapPreviewData?.dataUrl) {
      imgEl.src = postCapPreviewData.dataUrl;
    }
  }

  function renderCaptionHitboxes(boxes) {
    const container = $("#post-caption-hitboxes");
    if (!container) return;
    container.textContent = "";
    if (state.postCapShowOrig || !Array.isArray(boxes) || !boxes.length) return;

    boxes.forEach((box) => {
      if (!box.draggable) return;
      const layer = box.layerIndex === 0 ? state.postCapDraft : state.postCapDraft?.extraLayers?.[box.layerIndex - 1];
      if (!layer) return;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `caption-drag-box${box.layerIndex === state.postCapActiveLayerIndex ? " active" : ""}`;
      btn.dataset.layerIndex = String(box.layerIndex);
      btn.style.left = `${(box.x * 100).toFixed(3)}%`;
      btn.style.top = `${(box.y * 100).toFixed(3)}%`;
      btn.style.width = `${Math.max(4, box.w * 100).toFixed(3)}%`;
      btn.style.height = `${Math.max(4, box.h * 100).toFixed(3)}%`;
      const layerLabel = `文字 ${box.layerIndex + 1}`;
      btn.setAttribute("aria-label", `${layerLabel}，方向键微调位置或拖拽移动`);
      const pendingDrop = postCapPendingDrop ? postCapPendingDropMap.get(box.layerIndex) : null;
      if (pendingDrop && (pendingDrop.dx !== 0 || pendingDrop.dy !== 0)) {
        btn.style.transform = `translate3d(${pendingDrop.dx.toFixed(1)}px, ${pendingDrop.dy.toFixed(1)}px, 0)`;
      }

      let dragState = null;

      const getSpriteEl = () => $(`#post-caption-sprites .caption-layer-sprite[data-layer-index="${box.layerIndex}"]`);

      const finishDrag = (e, commit) => {
        if (!dragState || dragState.committed) return;
        dragState.committed = true;
        btn.classList.remove("dragging");
        const ds = dragState;
        dragState = null;
        if (commit && ds.moved) {
          layer.posX = ds.nextPosX;
          layer.posY = ds.nextPosY;
          state.postCapActiveLayerIndex = box.layerIndex;
          state.postCapSelection = null;
          // Keep both sprite and rebuilt hitbox parked at dropped position until fresh composite dataUrl swaps in!
          if (ds.usingSprites) {
            postCapPendingDrop = true;
            postCapPendingDropMap.set(box.layerIndex, { dx: ds.dx, dy: ds.dy });
          } else {
            postCapPendingDropMap.delete(box.layerIndex);
            btn.style.transform = "";
          }
          announceCaption(`已移动${layerLabel}到横向 ${Math.round(layer.posX * 100)}%、纵向 ${Math.round(layer.posY * 100)}%`);
          syncPostCaptionModal(true, 0);
        } else {
          const prevTf = (ds.baseDx !== 0 || ds.baseDy !== 0)
            ? `translate3d(${ds.baseDx.toFixed(1)}px, ${ds.baseDy.toFixed(1)}px, 0)`
            : "";
          btn.style.transform = prevTf;
          if (ds.usingSprites) {
            if (postCapPendingDrop) {
              const sp = getSpriteEl();
              if (sp) sp.style.transform = prevTf;
            } else {
              hideCaptionSpritesToComposite();
            }
          }
          if (commit && !ds.moved && state.postCapActiveLayerIndex !== box.layerIndex) {
            state.postCapActiveLayerIndex = box.layerIndex;
            state.postCapSelection = null;
            syncPostCaptionModal(false);
          }
        }
      };

      btn.addEventListener("pointerdown", (e) => {
        if (e.button !== 0) return;
        e.preventDefault();
        const imgEl = $("#post-caption-img");
        const imgRect = imgEl?.getBoundingClientRect();
        const spriteWrap = $("#post-caption-sprites");
        const usingSprites = Boolean(
          postCapPreviewData?.spriteUrlsReady &&
          postCapPreviewData.plateDataUrl &&
          spriteWrap &&
          getSpriteEl()
        );
        if (usingSprites && imgEl && spriteWrap) {
          imgEl.src = postCapPreviewData.plateDataUrl;
          spriteWrap.hidden = false;
        }
        const imgW = imgRect?.width || 1;
        const imgH = imgRect?.height || 1;
        const mx = Number.isFinite(Number(box.mx)) ? Number(box.mx) : 0.02;
        const my = Number.isFinite(Number(box.my)) ? Number(box.my) : 0.02;
        const minLeft = mx * imgW;
        const maxLeft = Math.max(minLeft, (1 - mx - box.w) * imgW);
        const minTop = my * imgH;
        const maxTop = Math.max(minTop, (1 - my - box.h) * imgH);
        const curPending = postCapPendingDrop ? postCapPendingDropMap.get(box.layerIndex) : null;
        const baseDx = curPending ? curPending.dx : 0;
        const baseDy = curPending ? curPending.dy : 0;
        dragState = {
          pointerId: e.pointerId,
          startX: e.clientX,
          startY: e.clientY,
          startPosX: layer.posX,
          startPosY: layer.posY,
          nextPosX: layer.posX,
          nextPosY: layer.posY,
          boxLeft0: box.x * imgW,
          boxTop0: box.y * imgH,
          baseDx,
          baseDy,
          minLeft,
          maxLeft,
          minTop,
          maxTop,
          usingSprites,
          dx: baseDx,
          dy: baseDy,
          moved: false,
          committed: false,
        };
        btn.classList.add("dragging");
        try { btn.setPointerCapture(e.pointerId); } catch (_) {}
      });

      btn.addEventListener("pointermove", (e) => {
        if (!dragState || e.pointerId !== dragState.pointerId) return;
        const rawDx = e.clientX - dragState.startX;
        const rawDy = e.clientY - dragState.startY;
        const totalDx = dragState.baseDx + rawDx;
        const totalDy = dragState.baseDy + rawDy;
        const clampedDx = Math.max(dragState.minLeft - dragState.boxLeft0, Math.min(dragState.maxLeft - dragState.boxLeft0, totalDx));
        const clampedDy = Math.max(dragState.minTop - dragState.boxTop0, Math.min(dragState.maxTop - dragState.boxTop0, totalDy));
        dragState.dx = clampedDx;
        dragState.dy = clampedDy;
        if (Math.hypot(rawDx, rawDy) >= 3) dragState.moved = true;
        const availW = dragState.maxLeft - dragState.minLeft;
        const availH = dragState.maxTop - dragState.minTop;
        dragState.nextPosX = availW > 0.5
          ? Math.max(0, Math.min(1, Math.round(((dragState.boxLeft0 + clampedDx - dragState.minLeft) / availW) * 1000) / 1000))
          : dragState.startPosX;
        dragState.nextPosY = availH > 0.5
          ? Math.max(0, Math.min(1, Math.round(((dragState.boxTop0 + clampedDy - dragState.minTop) / availH) * 1000) / 1000))
          : dragState.startPosY;
        const tf = `translate3d(${clampedDx.toFixed(1)}px, ${clampedDy.toFixed(1)}px, 0)`;
        btn.style.transform = tf;
        if (dragState.usingSprites) {
          const sp = getSpriteEl();
          if (sp) sp.style.transform = tf;
        }
      });

      btn.addEventListener("pointerup", (e) => {
        if (!dragState || e.pointerId !== dragState.pointerId) return;
        finishDrag(e, true);
      });
      btn.addEventListener("pointercancel", (e) => finishDrag(e, false));
      btn.addEventListener("lostpointercapture", (e) => finishDrag(e, true));

      btn.addEventListener("keydown", (e) => {
        const step = e.shiftKey ? 0.01 : 0.04;
        let changed = false;
        if (e.key === "ArrowLeft") { layer.posX = Math.max(0, Math.round((layer.posX - step) * 1000) / 1000); changed = true; }
        else if (e.key === "ArrowRight") { layer.posX = Math.min(1, Math.round((layer.posX + step) * 1000) / 1000); changed = true; }
        else if (e.key === "ArrowUp") { layer.posY = Math.max(0, Math.round((layer.posY - step) * 1000) / 1000); changed = true; }
        else if (e.key === "ArrowDown") { layer.posY = Math.min(1, Math.round((layer.posY + step) * 1000) / 1000); changed = true; }
        if (changed) {
          e.preventDefault();
          e.stopPropagation();
          state.postCapActiveLayerIndex = box.layerIndex;
          announceCaption(`已微调${layerLabel}到横向 ${Math.round(layer.posX * 100)}%、纵向 ${Math.round(layer.posY * 100)}%`);
          syncPostCaptionModal(true, 100);
        }
      });

      container.appendChild(btn);
    });
  }

  function scheduleCaptionPreview(delayMs = 140) {
    cancelCaptionPreview();
    const w = findWorkById(state.postCapTargetId);
    const draft = state.postCapDraft;
    if (!w || !draft) return;

    const imgEl = $("#post-caption-img");
    const ovEl = $("#post-caption-overlay");
    const spriteWrap = $("#post-caption-sprites");
    const origUrl = safeAssetUrl(w.item.image);

    if (state.postCapShowOrig || !isCaptionDraftActive(draft)) {
      postCapPreviewData = null;
      postCapPendingDrop = false;
      postCapPendingDropMap.clear();
      if (spriteWrap) { spriteWrap.hidden = true; spriteWrap.textContent = ""; }
      if (imgEl && imgEl.getAttribute("src") !== origUrl) imgEl.src = origUrl;
      if (ovEl) { ovEl.hidden = true; ovEl.textContent = ""; }
      state.postCapPreviewBoxes = [];
      renderCaptionHitboxes([]);
      return;
    }

    const reqPayload = buildPayloadFromDraft(draft);
    const mySeq = postCapPreviewSeq;

    const runFetch = async () => {
      postCapPreviewAbort = new AbortController();
      postCapLoadingTimer = setTimeout(() => {
        if (mySeq === postCapPreviewSeq && !postCapPendingDrop && $("#post-caption-loading")) {
          $("#post-caption-loading").hidden = false;
        }
      }, 180);
      try {
        const res = await apiJson(`/api/works/${encodeURIComponent(state.postCapTargetId)}/caption-preview`, {
          method: "POST",
          signal: postCapPreviewAbort.signal,
          body: JSON.stringify(reqPayload),
        });
        if (mySeq !== postCapPreviewSeq || !$("#post-caption-dialog").open || state.postCapShowOrig) return;

        const nextSrc = res.dataUrl || origUrl;
        const boxes = Array.isArray(res.boxes) ? res.boxes : [];
        const plateUrl = res.plateDataUrl || "";
        const spritePromises = boxes
          .filter((b) => b.draggable && b.spriteDataUrl)
          .map((b) => preloadPreviewImage(b.spriteDataUrl));

        const [decodedMain, decodedPlate, ...decodedSprites] = await Promise.all([
          preloadPreviewImage(nextSrc),
          plateUrl ? preloadPreviewImage(plateUrl) : Promise.resolve(null),
          ...spritePromises,
        ]);
        if (mySeq !== postCapPreviewSeq || !$("#post-caption-dialog").open || state.postCapShowOrig) return;

        if (decodedMain && imgEl) {
          const allSpritesReady = Boolean(decodedPlate) && decodedSprites.every(Boolean) && spritePromises.length > 0;
          postCapPreviewData = {
            dataUrl: decodedMain,
            plateDataUrl: decodedPlate || "",
            boxes,
            spriteUrlsReady: allSpritesReady,
          };
          postCapPendingDrop = false;
          postCapPendingDropMap.clear();
          imgEl.src = decodedMain;
          if (spriteWrap) {
            spriteWrap.hidden = true;
            if (allSpritesReady) renderCaptionSprites(boxes);
            else spriteWrap.textContent = "";
          }
          if (ovEl) { ovEl.hidden = true; ovEl.textContent = ""; }
          state.postCapPreviewBoxes = boxes;
          renderCaptionHitboxes(boxes);
        }
      } catch (err) {
        if (err?.name === "AbortError" || mySeq !== postCapPreviewSeq) return;
        postCapPreviewData = null;
        postCapPendingDrop = false;
        postCapPendingDropMap.clear();
        if (spriteWrap) { spriteWrap.hidden = true; spriteWrap.textContent = ""; }
        if (imgEl) imgEl.src = origUrl;
        state.postCapPreviewBoxes = [];
        renderCaptionHitboxes([]);
        if (ovEl) {
          ovEl.dataset.skipIfRendered = "false";
          applyCaptionOverlay(ovEl, { captionStyle: draft.style, captionText: draft.text, captionConfig: draft });
        }
      } finally {
        if (mySeq === postCapPreviewSeq) {
          clearTimeout(postCapLoadingTimer);
          postCapLoadingTimer = null;
          if ($("#post-caption-loading")) $("#post-caption-loading").hidden = true;
        }
      }
    };

    if (delayMs <= 0) runFetch();
    else postCapPreviewTimer = setTimeout(runFetch, delayMs);
  }

  function openPostCaptionFor(workId, { batchIds = null, batchContext = "" } = {}) {
    const w = findWorkById(workId);
    if (!w) return;
    cancelCaptionPreview();
    state.postCapTargetId = workId;
    state.postCapBatchIds = Array.isArray(batchIds) ? [...new Set(batchIds.filter((id) => Boolean(findWorkById(id))))] : [];
    state.postCapBatchContext = batchContext || (state.postCapBatchIds.length >= 2 ? "selected" : "");
    state.postCapApplyAll = state.postCapBatchIds.length >= 2;
    state.postCapShowOrig = false;
    state.postCapActiveLayerIndex = 0;
    state.postCapDraft = cloneCaptionConfig(w.item.captionConfig, w.item.captionStyle || "none", w.item.captionText || "");
    state.postCapStyle = state.postCapDraft.style;
    state.postCapText = state.postCapDraft.text;
    state.postCapPreviewBoxes = [];
    state.postCapSelection = null;
    postCapPreviewData = null;
    postCapPendingDrop = false;
    postCapPendingDropMap.clear();
    ["#text-color-custom-panel", "#accent-color-custom-panel"].forEach((s) => { const p = $(s); if (p) p.hidden = true; });
    ["#text-color-custom-toggle", "#accent-color-custom-toggle"].forEach((s) => { const b = $(s); if (b) b.setAttribute("aria-expanded", "false"); });
    const spWrap = $("#post-caption-sprites");
    if (spWrap) { spWrap.hidden = true; spWrap.textContent = ""; }

    $("#post-caption-img").src = safeAssetUrl(w.item.image);
    const batchWrap = $("#post-caption-batch-wrap");
    const batchSwitch = $("#post-caption-apply-all-switch");
    const batchLabel = $("#post-caption-apply-all-label");
    if (batchWrap && batchSwitch && batchLabel) {
      const showBatch = state.postCapBatchIds.length >= 2;
      batchWrap.hidden = !showBatch;
      batchSwitch.checked = state.postCapApplyAll;
      batchLabel.textContent = state.postCapBatchContext === "group"
        ? `同步应用到本组 ${state.postCapBatchIds.length} 张`
        : `同步应用到已选 ${state.postCapBatchIds.length} 张`;
    }

    renderCaptionPhraseCats();
    renderCaptionPhrases();
    openDialogModal($("#post-caption-dialog"));
    syncPostCaptionModal(true, 0);
  }

  function syncPostCaptionModal(refreshPreview = false, debounceMs = 140) {
    const draft = state.postCapDraft;
    if (!draft) return;
    const isPrimary = state.postCapActiveLayerIndex === 0;
    const layer = getActiveCaptionLayer();
    const meta = getCaptionStyleMeta(layer.style);

    state.postCapStyle = draft.style;
    state.postCapText = draft.text;

    renderCaptionLayerBar();
    const layerTag = $("#caption-editing-layer-label");
    if (layerTag) {
      const hasMultiple = draft.extraLayers.length >= 1;
      layerTag.hidden = !hasMultiple;
      layerTag.textContent = `文字 ${state.postCapActiveLayerIndex + 1}`;
    }

    const origBtn = $("#toggle-caption-orig-btn");
    if (origBtn) {
      origBtn.setAttribute("aria-pressed", String(state.postCapShowOrig));
      origBtn.classList.toggle("active", state.postCapShowOrig);
    }

    $$("[data-post-cap]").forEach((b) => {
      const sid = b.dataset.postCap;
      const active = sid === layer.style;
      b.classList.toggle("active", active);
      b.setAttribute("aria-pressed", String(active));
      b.disabled = !isPrimary && !isOverlayCaptionStyle(sid);
    });

    const inputPair = $("#post-caption-input-pair");
    const mainTag = $("#post-caption-main-tag");
    const subWrap = $("#post-caption-sub-wrap");
    const subInput = $("#post-caption-sub-input");
    const showSub = isPrimary && meta.supportsSubText;
    if (inputPair) inputPair.classList.toggle("is-dual", showSub);
    if (mainTag) {
      mainTag.hidden = !showSub;
      if (showSub) {
        mainTag.textContent = layer.style === "meme_duet" ? "上句" : layer.style === "polaroid" ? "主文" : "主句";
      }
    }
    const inputEl = $("#post-caption-input");
    if (inputEl) {
      inputEl.maxLength = isPrimary ? 160 : 120;
      inputEl.rows = showSub ? 1 : 2;
      if (inputEl.value !== layer.text) inputEl.value = layer.text;
      if (layer.style === "none") {
        inputEl.placeholder = "输入配字内容…";
      } else {
        inputEl.placeholder = meta.sampleText ? `如：${meta.sampleText}` : "输入配字内容…";
      }
    }
    const inputLabel = $("#post-caption-input-label");
    if (inputLabel) inputLabel.textContent = "配字内容";
    if (subWrap) subWrap.hidden = !showSub;
    if (showSub && subInput) {
      if (subInput.value !== draft.subText) subInput.value = draft.subText;
      subInput.placeholder = meta.sampleSubText ? `如：${meta.sampleSubText}` : (meta.subPlaceholder || "副文案");
      const subLabel = $("#post-caption-sub-label");
      if (subLabel) {
        subLabel.textContent = layer.style === "meme_duet" ? "下句" : layer.style === "polaroid" ? "落款" : "副句";
      }
    }

    const selInfo = layer.style === "none" ? null : getActiveSelectionScaleInfo();
    const fontRow = $("#post-caption-font-row");
    if (fontRow) fontRow.classList.toggle("is-partial-scope", Boolean(selInfo));
    $$("[data-cap-font]").forEach((b) => {
      const active = selInfo
        ? (!selInfo.mixedFont && b.dataset.capFont === selInfo.effectiveFont)
        : (b.dataset.capFont === layer.fontFamily);
      b.setAttribute("aria-pressed", String(active));
      b.classList.toggle("active", active);
    });

    const boldBtn = $("#post-caption-bold-btn");
    if (boldBtn) {
      const isBoldActive = selInfo ? selInfo.allBold : Boolean(layer.fontBold);
      boldBtn.classList.toggle("is-partial-scope", Boolean(selInfo));
      boldBtn.setAttribute("aria-pressed", String(isBoldActive));
      boldBtn.classList.toggle("active", isBoldActive);
    }

    $$("[data-cap-align]").forEach((b) => {
      const active = b.dataset.capAlign === layer.align;
      b.setAttribute("aria-pressed", String(active));
      b.classList.toggle("active", active);
    });

    const isOverlayLayer = isOverlayCaptionStyle(layer.style);
    const dirBtn = $("#post-caption-dir-btn");
    if (dirBtn) {
      const isVert = layer.textDir === "vertical" && isOverlayLayer;
      dirBtn.disabled = !isOverlayLayer;
      dirBtn.setAttribute("aria-pressed", String(isVert));
      dirBtn.classList.toggle("active", isVert);
    }

    renderCaptionSpanChips();

    const inspector = $("#post-caption-inspector");
    const hideInspector = layer.style === "none";
    if (inspector) inspector.hidden = hideInspector;
    if (hideInspector) {
      state.postCapSelection = null;
      closeCaptionFlyouts();
    } else {
      const scopeEl = $("#post-caption-scale-scope");
      const scopeTxt = $("#post-caption-scale-scope-text");
      if (scopeEl && scopeTxt) {
        if (selInfo) {
          const shortSnip = Array.from(selInfo.snippet).slice(0, 6).join("") + (cpLen(selInfo.snippet) > 6 ? "…" : "");
          scopeTxt.textContent = `局部「${shortSnip}」`;
          scopeEl.hidden = false;
        } else {
          scopeEl.hidden = true;
        }
      }

      const scaleInput = $("#post-caption-scale");
      const scalePct = selInfo ? selInfo.visualPct : Math.round((Number(layer.fontScale) || 1) * 100);
      if (scaleInput) {
        scaleInput.value = String(Math.max(50, Math.min(220, scalePct)));
        syncRangeTrackVars(scaleInput);
      }
      const scaleVal = $("#post-caption-scale-val");
      if (scaleVal) scaleVal.textContent = `${scalePct}%`;

      const strokeInput = $("#post-caption-stroke");
      const strokePct = Math.round((Number.isFinite(Number(layer.strokeScale)) ? Number(layer.strokeScale) : (meta.defaultStrokeScale ?? 0)) * 100);
      if (strokeInput) {
        strokeInput.value = String(Math.max(0, Math.min(250, strokePct)));
        syncRangeTrackVars(strokeInput);
      }
      const strokeVal = $("#post-caption-stroke-val");
      if (strokeVal) strokeVal.textContent = `${strokePct}%`;

      const posWrap = $("#post-caption-pos-wrap");
      if (posWrap) posWrap.hidden = !isOverlayLayer;
      renderCaptionPosGrid();

      const tailWrap = $("#post-caption-tail-wrap");
      if (tailWrap) tailWrap.hidden = layer.style !== "bubble";
      $$("[data-cap-tail]").forEach((b) => b.classList.toggle("active", b.dataset.capTail === (layer.tailDir || "down-left")));

      const frameWrap = $("#post-caption-frame-mode-wrap");
      const showFrameMode = isPrimary && FRAME_MODE_STYLE_IDS.has(layer.style);
      if (frameWrap) frameWrap.hidden = !showFrameMode;
      $$("[data-cap-frame-mode]").forEach((b) => {
        const active = b.dataset.capFrameMode === (draft.frameMode === "overlay" ? "overlay" : "append");
        b.setAttribute("aria-pressed", String(active));
        b.classList.toggle("active", active);
      });

      renderCaptionColorGrids();

      const opRow = $("#post-caption-opacity-row");
      const hideOpacity = layer.style === "topstroke" || layer.style === "meme_duet";
      if (opRow) opRow.hidden = hideOpacity;
      const opInput = $("#post-caption-opacity");
      const opPct = Math.round((Number(layer.bgOpacity ?? meta.defaultBgOpacity)) * 100);
      if (opInput) {
        opInput.value = String(Math.max(0, Math.min(100, opPct)));
        syncRangeTrackVars(opInput);
      }
      const opVal = $("#post-caption-opacity-val");
      if (opVal) opVal.textContent = `${opPct}%`;
    }

    if (refreshPreview) scheduleCaptionPreview(debounceMs);
    else renderCaptionHitboxes(state.postCapPreviewBoxes);
  }

  async function applyCaptionFromDialog(forceClear = false) {
    if (!state.postCapTargetId || isApplyingCaption || !state.postCapDraft) return;
    isApplyingCaption = true;
    const applyBtn = $("#apply-post-caption-btn");
    const clearBtn = $("#clear-post-caption-btn");
    if (applyBtn) applyBtn.disabled = true;
    if (clearBtn) clearBtn.disabled = true;

    const payload = forceClear
      ? { captionStyle: "none", captionText: "", captionConfig: null }
      : buildPayloadFromDraft(state.postCapDraft);
    const useBatch = state.postCapApplyAll && state.postCapBatchIds.length >= 2;

    try {
      if (useBatch) {
        const res = await apiJson("/api/works/batch-caption", {
          method: "POST",
          body: JSON.stringify({ workIds: state.postCapBatchIds, ...payload }),
        });
        (res.items || []).forEach((updatedItem) => {
          const w = findWorkById(updatedItem.id);
          if (w) Object.assign(w.item, updatedItem);
        });
        cancelCaptionPreview();
        lastMultiStageSig = "";
        renderHistory();
        syncStudioUI();
        if ($("#work-detail-dialog").open) syncWorkDetailDialog();
        await closeDialogSmooth($("#post-caption-dialog"));
        showToast(payload.captionConfig ? `已批量为 ${res.updated} 张作品合成配字` : `已批量清除 ${res.updated} 张作品的配字`);
      } else {
        const updated = await apiJson(`/api/works/${encodeURIComponent(state.postCapTargetId)}/caption`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
        const w = findWorkById(state.postCapTargetId);
        if (w) Object.assign(w.item, updated);
        cancelCaptionPreview();
        lastMultiStageSig = "";
        renderHistory();
        syncStudioUI();
        if ($("#work-detail-dialog").open) syncWorkDetailDialog();
        await closeDialogSmooth($("#post-caption-dialog"));
        showToast(updated.captionedImage ? "已合成后期配字（下载即为带字成图）" : "已清除后期配字");
      }
    } catch (err) {
      showToast(err.message);
    } finally {
      isApplyingCaption = false;
      if (applyBtn) applyBtn.disabled = false;
      if (clearBtn) clearBtn.disabled = false;
    }
  }

  // =========================================================================
  // Navigation, Theme & Settings
  // =========================================================================
  function switchView(viewId) {
    state.view = viewId;
    $$(".sidebar-nav .nav-item").forEach((b) => {
      const active = b.dataset.view === viewId;
      b.classList.toggle("active", active);
      if (active) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    });
    $$(".view-pane").forEach((p) => { p.hidden = p.id !== `view-${viewId}`; });
    $("#active-view-title").textContent = VIEW_TITLES[viewId] || "创作台";
    $("#titlebar-layout-switch").hidden = viewId !== "studio";
    if (viewId === "works") renderWorksView();
  }

  function switchAssetTab(tabId) {
    state.assetTab = tabId;
    $$("#assets-tab-seg .mini-seg-btn").forEach((b) => {
      const active = b.dataset.assetTab === tabId;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    });
    $("#assets-pane-characters").hidden = tabId !== "characters";
    $("#assets-pane-styles").hidden = tabId !== "styles";
    $("#open-custom-char-btn").hidden = tabId !== "characters";
    $("#go-upload-style-btn").hidden = tabId !== "styles";
  }

  function setStudioLayout(layout, save = true) {
    const prev = state.layout;
    state.layout = layout;
    $("#view-studio").dataset.layout = layout;
    $$("#titlebar-layout-switch .mini-seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.layout === layout));
    $$("[data-layout-card]").forEach((c) => c.classList.toggle("active", c.dataset.layoutCard === layout));
    if (save) persistSettingPatch({ layout }, () => setStudioLayout(prev, false));
  }

  function getCurrentScheme() {
    if (serverSettings.color_scheme) return serverSettings.color_scheme;
    try {
      return localStorage.getItem("nawa-v2-color-scheme") || "light dark";
    } catch (_) {
      return "light dark";
    }
  }

  function applyScheme(scheme, save = false) {
    const prev = getCurrentScheme();
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.content = scheme;
    try {
      if (scheme === "light dark") localStorage.removeItem("nawa-v2-color-scheme");
      else localStorage.setItem("nawa-v2-color-scheme", scheme);
    } catch (_) {}
    $$("#setting-scheme-seg .mini-seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.scheme === scheme));
    if (save) persistSettingPatch({ color_scheme: scheme }, () => applyScheme(prev, false));
  }

  function switchSettingsTab(tabId) {
    state.activeSettingsTab = tabId;
    $("#settings-search").value = "";
    $("#settings-empty-state").hidden = true;
    $$(".settings-nav-item").forEach((b) => b.classList.toggle("active", b.dataset.settingsTab === tabId));
    $$(".settings-pane").forEach((p) => { p.hidden = p.dataset.settingsPane !== tabId; });
    $$(".settings-block").forEach((blk) => { blk.hidden = false; });
    const meta = SETTINGS_META[tabId] || SETTINGS_META.general;
    $("#settings-section-title").textContent = meta.title;
    $("#settings-section-desc").textContent = meta.desc;
  }

  function setCustomCharStep(step) {
    $("#custom-char-step1").hidden = step !== 1;
    $("#custom-char-step2").hidden = step !== 2;
    $("#cc-step-ind-1").classList.toggle("active", step === 1);
    $("#cc-step-ind-2").classList.toggle("active", step === 2);
  }

  function resetCustomCreator() {
    ccPreviewSeq += 1;
    state.ccBaseChar = "naiwa";
    state.ccPendingName = "";
    state.ccPendingTrait = "";
    state.ccPreviewUrl = "";
    $("#new-char-name").value = "";
    $("#new-char-trait").value = "";
    $$("[data-base-char]").forEach((b) => b.classList.toggle("active", b.dataset.baseChar === "naiwa"));
    $("#cc-preview-sheet").hidden = true;
    $("#cc-preview-sheet").removeAttribute("src");
    $("#cc-preview-placeholder").hidden = false;
    $("#cc-preview-summary").textContent = "";
    $("#cc-back-btn").disabled = false;
    $("#cc-reroll-btn").disabled = false;
    $("#cc-confirm-save-btn").disabled = true;
    setCustomCharStep(1);
  }

  // =========================================================================
  // Event Binding
  // =========================================================================
  function bindEvents() {
    $("#sidebar-toggle-btn").addEventListener("click", () => {
      const collapsed = $("#app-shell").classList.toggle("sidebar-collapsed");
      $("#sidebar-toggle-btn").setAttribute("aria-expanded", String(!collapsed));
    });

    const getDesktopApi = () => (window.pywebview && window.pywebview.api ? window.pywebview.api : null);
    let hasNativeSnap = false;
    const updateMaxBtnIcon = (isMax) => {
      document.documentElement.classList.toggle("is-window-maximized", !!isMax);
      const btn = $("#win-max-btn");
      const icon = btn?.querySelector("i");
      if (!btn || !icon) return;
      icon.classList.toggle("ph-copy", !!isMax);
      icon.classList.toggle("ph-square", !isMax);
      btn.title = isMax ? "还原窗口" : "最大化窗口";
      btn.setAttribute("aria-label", isMax ? "还原窗口" : "最大化窗口");
    };
    const syncDesktopWindowChrome = async () => {
      const api = getDesktopApi();
      document.documentElement.classList.toggle("is-desktop-app", !!api);
      if (!api) return;
      const dirPill = $("#setting-data-dir-pill");
      if (dirPill) {
        dirPill.title = "点击在资源管理器中打开本地数据目录";
        dirPill.setAttribute("role", "button");
        dirPill.tabIndex = 0;
        dirPill.setAttribute("aria-label", "在资源管理器中打开本地数据目录");
      }
      const browseBtn = $("#browse-qil-btn");
      if (browseBtn) browseBtn.hidden = typeof api.pick_qil_file !== "function";
      const browseSdBtn = $("#browse-sdcpp-btn");
      if (browseSdBtn) browseSdBtn.hidden = typeof api.pick_sdcpp_file !== "function";
      const browseSdModelsBtn = $("#browse-sdcpp-models-btn");
      if (browseSdModelsBtn) browseSdModelsBtn.hidden = typeof api.pick_folder !== "function";
      const obBrowse = $("#onboard-browse-qil-btn");
      if (obBrowse) obBrowse.hidden = typeof api.pick_qil_file !== "function";
      try {
        const st = await api.get_window_state();
        if (st && typeof st.nativeSnap === "boolean") hasNativeSnap = st.nativeSnap;
        if (st && typeof st.maximized === "boolean") updateMaxBtnIcon(st.maximized);
      } catch (_) {}
    };
    window.addEventListener("pywebviewready", syncDesktopWindowChrome);
    syncDesktopWindowChrome();

    let resizeSyncTimer = null;
    window.addEventListener("resize", () => {
      if (!getDesktopApi()) return;
      clearTimeout(resizeSyncTimer);
      resizeSyncTimer = setTimeout(syncDesktopWindowChrome, 140);
    });

    // Native Windows Aero Snap titlebar drag (hand off to Win32 WM_NCLBUTTONDOWN(HTCAPTION) after 3px move,
    // preserving snappy native double-click maximize/restore!)
    $(".app-titlebar")?.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || e.detail > 1) return;
      if (!e.target.classList.contains("pywebview-drag-region")) return;
      const api = getDesktopApi();
      if (!api || !hasNativeSnap || typeof api.start_drag !== "function") return;
      const startX = e.screenX;
      const startY = e.screenY;
      const cleanup = () => {
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", cleanup);
        window.removeEventListener("blur", cleanup);
      };
      const onMove = (mv) => {
        if (Math.hypot(mv.screenX - startX, mv.screenY - startY) >= 3) {
          cleanup();
          api.start_drag();
        }
      };
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", cleanup);
      window.addEventListener("blur", cleanup);
    });

    // Top-edge native Win32 resize handles
    $$(".win-resize-edge").forEach((edgeEl) => {
      edgeEl.addEventListener("mousedown", (e) => {
        if (e.button !== 0) return;
        const api = getDesktopApi();
        if (api && typeof api.start_resize === "function") {
          e.preventDefault();
          api.start_resize(edgeEl.dataset.resizeEdge);
        }
      });
    });

    $("#win-min-btn").addEventListener("click", () => {
      const api = getDesktopApi();
      if (api) api.minimize();
      else showToast("桌面窗口最小化（浏览器模式请直接折叠标签）");
    });
    $("#win-max-btn").addEventListener("click", async () => {
      const api = getDesktopApi();
      if (api) {
        try {
          const res = await api.toggle_maximize();
          updateMaxBtnIcon(Boolean(res?.maximized));
        } catch (_) {}
      } else if (!document.fullscreenElement) {
        document.documentElement.requestFullscreen?.().catch(() => {});
      } else {
        document.exitFullscreen?.();
      }
    });
    $("#win-close-btn").addEventListener("click", () => {
      const api = getDesktopApi();
      if (api) api.close();
      else showToast("如需退出本地服务，关闭终端窗口即可");
    });
    $(".app-titlebar")?.addEventListener("dblclick", async (e) => {
      if (!e.target.classList.contains("pywebview-drag-region")) return;
      const api = getDesktopApi();
      if (!api) return;
      try {
        const res = await api.toggle_maximize();
        updateMaxBtnIcon(Boolean(res?.maximized));
      } catch (_) {}
    });
    const openDataDirPill = $("#setting-data-dir-pill");
    openDataDirPill?.addEventListener("click", () => {
      const api = getDesktopApi();
      if (api) api.open_data_folder();
    });
    openDataDirPill?.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" && e.key !== " ") return;
      const api = getDesktopApi();
      if (!api) return;
      e.preventDefault();
      api.open_data_folder();
    });

    $("#dismiss-conflict-banner-btn").addEventListener("click", () => {
      state.lastConflictContext = null;
      renderConflictBanner();
    });
    $("#ver-add-btn").addEventListener("click", () => runRealGeneration());

    $$(".sidebar-nav .nav-item").forEach((b) => b.addEventListener("click", () => switchView(b.dataset.view)));
    $$("#titlebar-layout-switch .mini-seg-btn").forEach((b) => b.addEventListener("click", () => setStudioLayout(b.dataset.layout)));
    $$("[data-layout-card]").forEach((c) => c.addEventListener("click", () => setStudioLayout(c.dataset.layoutCard)));
    $$("#assets-tab-seg .mini-seg-btn").forEach((b) => b.addEventListener("click", () => switchAssetTab(b.dataset.assetTab)));

    $$("#style-cat-bar [data-style-cat]").forEach((b) => {
      b.addEventListener("click", () => {
        state.styleCatFilter = b.dataset.styleCat;
        $$("#style-cat-bar [data-style-cat]").forEach((x) => {
          const active = x === b;
          x.classList.toggle("active", active);
          x.setAttribute("aria-selected", String(active));
        });
        renderAssetsView();
      });
    });

    $$("[data-gen-mode]").forEach((btn) => btn.addEventListener("click", () => {
      setGenMode(btn.dataset.genMode);
      if (btn.closest("#mode-popover")) $("#mode-popover")?.hidePopover?.();
    }));
    $$("[data-gen-count]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.genCount = Number(btn.dataset.genCount) || 1;
        syncStudioUI();
        $("#spec-bundle-popover")?.hidePopover?.();
      });
    });

    $("#clear-action-preset-btn")?.addEventListener("click", () => {
      applyActionPreset("none");
      showToast("已清除动作预设");
    });
    $("#clear-scene-preset-btn")?.addEventListener("click", () => {
      state.scenePresetId = "free";
      syncStudioUI();
      showToast("已清除场景预设");
    });
    $("#clear-custom-style-btn")?.addEventListener("click", () => {
      state.styleMode = "world";
      syncStyleModeControls();
      showToast("已切回风格库");
    });

    const toggleComposerDeck = () => {
      state.composerDeckCollapsed = !state.composerDeckCollapsed;
      try { localStorage.setItem("nawa-v2-composer-deck-collapsed", String(state.composerDeckCollapsed)); } catch (_) {}
      syncComposerDeckState();
    };
    $("#composer-deck-toggle-btn")?.addEventListener("click", toggleComposerDeck);
    $("#composer-deck-summary")?.addEventListener("click", () => {
      state.composerDeckCollapsed = false;
      try { localStorage.setItem("nawa-v2-composer-deck-collapsed", "false"); } catch (_) {}
      syncComposerDeckState();
    });
    $("#composer-expand-btn")?.addEventListener("click", () => {
      state.composerInputExpanded = !state.composerInputExpanded;
      const ta = $("#scene-input");
      const btn = $("#composer-expand-btn");
      if (ta) ta.classList.toggle("is-expanded", state.composerInputExpanded);
      if (btn) {
        btn.setAttribute("aria-pressed", String(state.composerInputExpanded));
        btn.setAttribute("aria-label", state.composerInputExpanded ? "恢复输入区域" : "展开输入区域");
        const ic = btn.querySelector("i");
        if (ic) ic.className = state.composerInputExpanded ? "ph ph-arrows-in-simple" : "ph ph-arrows-out-simple";
      }
    });

    $$("#multi-view-seg .mini-seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.disabled) return;
        state.multiStageView = btn.dataset.multiView;
        syncStudioUI();
      });
    });

    $("#single-cancel-gen-btn").addEventListener("click", cancelActiveJob);
    $("#multi-cancel-gen-btn").addEventListener("click", cancelActiveJob);

    $("#multi-focus-lightbox-btn").addEventListener("click", () => {
      const items = getActiveRun().items || [];
      const it = items[state.multiFocusIndex];
      if (it) openWorkDetail(it.id, items.map((x) => x.id));
    });
    $("#multi-focus-star-btn").addEventListener("click", () => {
      const it = getActiveRun().items[state.multiFocusIndex];
      if (it) toggleWorkStar(it.id);
    });
    $("#multi-focus-caption-btn").addEventListener("click", () => {
      const it = getActiveRun().items[state.multiFocusIndex];
      if (it) openPostCaptionFor(it.id);
    });
    $("#multi-focus-copy-btn")?.addEventListener("click", () => {
      const it = getActiveRun().items[state.multiFocusIndex];
      if (it) copyImageToClipboard(getWorkDisplayUrl(it));
    });
    $("#multi-focus-reroll-btn").addEventListener("click", () => {
      const it = getActiveRun().items[state.multiFocusIndex];
      if (it) rerollSingleWorkItem(it.id);
    });

    let isCreatingSession = false;
    $("#new-creation-btn").addEventListener("click", async () => {
      if (isCreatingSession) return;
      if (!characters.length) {
        showToast("正在等待数据加载，请稍候");
        return;
      }
      isCreatingSession = true;
      const ch = getSelectedChars()[0] || characters[0];
      try {
        const newSess = await apiJson("/api/sessions", {
          method: "POST",
          body: JSON.stringify({
            title: `新创作 · ${ch.name}`,
            charIds: [ch.id],
            genMode: "single",
            genCount: state.genCount || 1,
            styleMode: "world",
            worldId: state.worldId,
            ratio: state.ratio,
            solidBg: false,
            scenePresetId: "free",
            actionPresetId: "none",
            scene: "",
          }),
        });
        sessions.unshift(newSess);
        state.activeSessionId = newSess.id;
        state.lastConflictContext = null;
        loadSessionIntoState(newSess);
        switchView("studio");
        const useChatInput = state.layout === "chat" || window.innerWidth <= 960;
        (useChatInput ? $("#scene-input") : $("#wb-scene-input")).focus();
      } catch (err) {
        showToast(err.message);
      } finally {
        isCreatingSession = false;
      }
    });

    const syncSceneInput = (val, sourceId) => {
      if (sourceId !== "scene-input") $("#scene-input").value = val;
      if (sourceId !== "wb-scene-input") $("#wb-scene-input").value = val;
      state.scenePresetId = "free";
      setComposerSlotState("composer-slot-scene", false, "场景", "clear-scene-preset-btn");
      $("#wb-scene-preset-label").textContent = "自由描述";
      $("#chip-scene-icon").className = "ph ph-pencil-simple";
      $("#wb-preset-icon").className = "ph ph-pencil-simple";
      $("#wb-scene-preset-trigger").classList.remove("has-active");
      $$("[data-preset-id]").forEach((o) => o.classList.toggle("active", o.dataset.presetId === "free"));
      syncComposerDeckState();
    };
    $("#scene-input").addEventListener("input", (e) => syncSceneInput(e.target.value, "scene-input"));
    $("#wb-scene-input").addEventListener("input", (e) => syncSceneInput(e.target.value, "wb-scene-input"));
    $("#wb-ratio-select").addEventListener("change", (e) => { state.ratio = e.target.value; syncStudioUI(); });

    const setChannel = (ch, save = true) => {
      const prev = state.channel;
      state.channel = ch;
      syncChannelUI();
      if (save) persistSettingPatch({ channel: ch }, () => setChannel(prev, false));
    };
    $$("#channel-list .popover-option").forEach((o) => o.addEventListener("click", () => { setChannel(o.dataset.channel); $("#channel-popover").hidePopover?.(); }));
    $("#wb-channel-select").addEventListener("change", (e) => setChannel(e.target.value));
    $$("[data-engine-choice]").forEach((card) => card.addEventListener("click", () => setChannel(card.dataset.engineChoice)));

    const handleSubmitKey = (event) => {
      // Check IME composing BEFORE preventDefault so Chinese input selection is never broken!
      if (event.isComposing || event.keyCode === 229) return;
      const wantEnter = state.submitKey === "enter" && event.key === "Enter" && !event.shiftKey;
      const wantCtrlEnter = state.submitKey === "ctrl-enter" && event.key === "Enter" && (event.ctrlKey || event.metaKey);
      if (wantEnter || wantCtrlEnter) {
        event.preventDefault();
        runRealGeneration();
      }
    };
    $("#scene-input").addEventListener("keydown", handleSubmitKey);
    $("#wb-scene-input").addEventListener("keydown", handleSubmitKey);
    $("#custom-style-input").addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Enter") {
        e.preventDefault();
        if (state.submitKey === "enter" || e.ctrlKey || e.metaKey) runRealGeneration();
      }
    });

    $("#composer-form").addEventListener("submit", (e) => { e.preventDefault(); runRealGeneration(); });
    $("#regenerate-btn").addEventListener("click", () => runRealGeneration());
    $("#batch-regenerate-btn").addEventListener("click", () => runRealGeneration());
    $("#wb-generate-btn").addEventListener("click", () => runRealGeneration());

    document.addEventListener("keydown", (e) => {
      if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
      if ($("#work-detail-dialog").open && !$("#post-caption-dialog").open) {
        if (e.key === "ArrowLeft") { e.preventDefault(); stepWorkDetail(-1); }
        else if (e.key === "ArrowRight") { e.preventDefault(); stepWorkDetail(1); }
        return;
      }
      if (state.view !== "studio" || $$("dialog[open]").length > 0 || $$("[popover]:popover-open:not(#app-toast)").length > 0) return;
      const sess = getActiveSession();
      if (!sess || !sess.runs?.length) return;
      const run = getActiveRun();
      if (run.items.length > 1 && state.multiStageView === "focus" && (e.key === "ArrowLeft" || e.key === "ArrowRight")) {
        e.preventDefault();
        state.multiFocusIndex = (state.multiFocusIndex + (e.key === "ArrowRight" ? 1 : -1) + run.items.length) % run.items.length;
        syncStudioUI();
        return;
      }
      if ((e.key === "ArrowUp" || e.key === "ArrowLeft") && sess.activeRunIndex > 0) {
        e.preventDefault();
        switchRunInActiveSession(sess.activeRunIndex - 1);
      } else if ((e.key === "ArrowDown" || e.key === "ArrowRight") && sess.activeRunIndex < sess.runs.length - 1) {
        e.preventDefault();
        switchRunInActiveSession(sess.activeRunIndex + 1);
      }
    });

    // Single Stage actions
    $("#star-run-btn").addEventListener("click", () => {
      const item = getActiveRun().items[0];
      if (item) toggleWorkStar(item.id);
    });
    $("#open-post-caption-btn").addEventListener("click", () => {
      const item = getActiveRun().items[0];
      if (item) openPostCaptionFor(item.id);
    });
    $("#copy-stage-btn")?.addEventListener("click", () => {
      const item = getActiveRun().items[0];
      if (item) copyImageToClipboard(getWorkDisplayUrl(item));
    });

    const deleteCurrentRun = async () => {
      const sess = getActiveSession();
      const run = getActiveRun();
      if (!sess || sess.runs.length <= 1) {
        showToast("当前只剩 1 个版本，无法删除");
        return;
      }
      // If deleting the currently running run, cancel active job & seamlessly hand off to queued job if any!
      let deletedActiveJob = false;
      if (state.activeJob && state.activeJob.runId === run.id) {
        deletedActiveJob = true;
        await cancelActiveJob();
        stopPolling();
        state.activeJob = null;
        state.jobStartedAt = 0;
      }
      try {
        const res = await apiJson(`/api/sessions/${encodeURIComponent(sess.id)}/runs/${encodeURIComponent(run.id)}`, { method: "DELETE" });
        state.queuedJobIds = state.queuedJobIds.filter((jid) => {
          if (queuedJobRunIds.get(jid) === run.id) {
            queuedJobRunIds.delete(jid);
            return false;
          }
          return true;
        });
        mergeSessionsFromServer(res.sessions);
        lastMultiStageSig = "";
        renderHistory();
        syncStudioUI();
        showToast("已删除该版本");
      } catch (err) {
        showToast(err.message);
      } finally {
        if (deletedActiveJob) {
          if (state.queuedJobIds.length > 0) {
            const nextJobId = state.queuedJobIds.shift();
            queuedJobRunIds.delete(nextJobId);
            state.jobStartedAt = Date.now();
            startPollingJob(nextJobId, { fromQueue: true });
          } else {
            releaseWakeLock();
          }
        }
      }
    };
    $("#delete-run-btn").addEventListener("click", deleteCurrentRun);
    $("#batch-delete-run-btn").addEventListener("click", deleteCurrentRun);

    // Batch Stage actions
    $("#batch-star-all-btn").addEventListener("click", async () => {
      const run = getActiveRun();
      if (!run.items.length) return;
      const target = !run.items.every((it) => it.starred);
      const ids = run.items.map((it) => it.id);
      try {
        await apiJson("/api/works/batch-star", { method: "POST", body: JSON.stringify({ workIds: ids, starred: target }) });
        run.items.forEach((it) => { it.starred = target; });
        lastMultiStageSig = "";
        syncStudioUI();
        showToast(target ? `已将整组 ${run.items.length} 张作品全部收藏` : "已取消整组收藏");
      } catch (err) {
        showToast(err.message);
      }
    });
    $("#batch-download-all-btn").addEventListener("click", () => {
      const run = getActiveRun();
      downloadWorksZip(run.items.map((it) => it.id), `naiwa-batch-${run.items.length}.zip`);
    });
    $("#batch-caption-all-btn")?.addEventListener("click", () => {
      const items = getActiveRun().items || [];
      if (!items.length) return;
      openPostCaptionFor(items[0].id, { batchIds: items.map((it) => it.id), batchContext: "group" });
    });

    // Auto Post-Caption (Chat Popover + Workbench Synced)
    const setAutoCapStyle = (style) => {
      state.autoPostCaption.style = CAPTION_STYLES_META.some((m) => m.id === style) ? style : "none";
      syncAutoCaptionUI();
    };
    $$("[data-auto-cap-style]").forEach((btn) => {
      btn.addEventListener("click", () => setAutoCapStyle(btn.dataset.autoCapStyle));
    });
    $("#wb-auto-cap-style")?.addEventListener("change", (e) => setAutoCapStyle(e.target.value));
    const syncAutoCapText = (val) => {
      state.autoPostCaption.text = val;
      if (val.trim() && state.autoPostCaption.style === "none") state.autoPostCaption.style = "redbar";
      syncAutoCaptionUI();
    };
    const syncAutoCapSub = (val) => {
      state.autoPostCaption.subText = val;
      syncAutoCaptionUI();
    };
    $("#auto-cap-text-input")?.addEventListener("input", (e) => syncAutoCapText(e.target.value));
    $("#wb-auto-cap-text")?.addEventListener("input", (e) => syncAutoCapText(e.target.value));
    $("#auto-cap-sub-input")?.addEventListener("input", (e) => syncAutoCapSub(e.target.value));
    $("#wb-auto-cap-sub")?.addEventListener("input", (e) => syncAutoCapSub(e.target.value));
    const clearAutoCap = () => {
      state.autoPostCaption = { style: "none", text: "", subText: "" };
      syncAutoCaptionUI();
    };
    $("#clear-auto-cap-btn")?.addEventListener("click", clearAutoCap);
    $("#clear-auto-cap-slot-btn")?.addEventListener("click", () => {
      clearAutoCap();
      showToast("已关闭自动配字");
    });
    $("#wb-auto-cap-clear-btn")?.addEventListener("click", clearAutoCap);

    // Post-Caption Workshop Controls
    $("#post-caption-dialog").addEventListener("close", () => {
      closeCaptionFlyouts();
      cancelCaptionPreview();
      state.postCapSelection = null;
      postCapPreviewData = null;
      postCapPendingDrop = false;
      postCapPendingDropMap.clear();
      const spWrap = $("#post-caption-sprites");
      if (spWrap) { spWrap.hidden = true; spWrap.textContent = ""; }
    });

    // Keep aria-expanded synced on the 3 child flyout popovers inside the modal dialog
    [
      ["#caption-inspire-popover", "#open-caption-inspire-btn"],
      ["#text-color-popover", "#text-color-picker-trigger"],
      ["#accent-color-popover", "#accent-color-picker-trigger"],
    ].forEach(([popSel, trigSel]) => {
      const pop = $(popSel);
      const trig = $(trigSel);
      if (!pop || !trig) return;
      pop.addEventListener("toggle", (e) => {
        trig.setAttribute("aria-expanded", String(e.newState === "open"));
      });
    });

    // Roving-tabindex keyboard fallback for role="toolbar" when native focusgroup is unsupported
    const formatToolbar = $("#caption-format-toolbar");
    if (formatToolbar && !("focusGroup" in HTMLElement.prototype)) {
      const getTbButtons = () => Array.from(formatToolbar.querySelectorAll("button:not([disabled])"));
      const setTbTabindex = (activeBtn) => {
        getTbButtons().forEach((b) => { b.tabIndex = b === activeBtn ? 0 : -1; });
      };
      const initButtons = getTbButtons();
      if (initButtons.length) setTbTabindex(initButtons[0]);
      formatToolbar.addEventListener("focusin", (e) => {
        const btn = e.target.closest("button");
        if (btn && formatToolbar.contains(btn)) setTbTabindex(btn);
      });
      formatToolbar.addEventListener("keydown", (e) => {
        if (!["ArrowRight", "ArrowLeft", "Home", "End"].includes(e.key)) return;
        const buttons = getTbButtons();
        if (!buttons.length) return;
        const idx = buttons.indexOf(document.activeElement);
        let nextIdx = idx >= 0 ? idx : 0;
        if (e.key === "ArrowRight") nextIdx = (nextIdx + 1) % buttons.length;
        else if (e.key === "ArrowLeft") nextIdx = (nextIdx - 1 + buttons.length) % buttons.length;
        else if (e.key === "Home") nextIdx = 0;
        else if (e.key === "End") nextIdx = buttons.length - 1;
        e.preventDefault();
        setTbTabindex(buttons[nextIdx]);
        buttons[nextIdx].focus();
      });
    }
    $("#toggle-caption-orig-btn")?.addEventListener("click", () => {
      state.postCapShowOrig = !state.postCapShowOrig;
      syncPostCaptionModal(true, 0);
    });
    $$("[data-post-cap]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const layer = getActiveCaptionLayer();
        if (!layer) return;
        const prevStyle = layer.style;
        const nextStyle = btn.dataset.postCap;
        if (state.postCapActiveLayerIndex > 0 && !isOverlayCaptionStyle(nextStyle)) return;
        layer.style = nextStyle;
        const meta = getCaptionStyleMeta(nextStyle);
        if (isOverlayCaptionStyle(nextStyle) && state.postCapActiveLayerIndex === 0) {
          layer.posX = meta.defaultPos[0];
          layer.posY = meta.defaultPos[1];
          layer.align = meta.defaultAlign;
        }
        if (nextStyle !== prevStyle) {
          layer.bgOpacity = meta.defaultBgOpacity ?? 0.95;
          layer.strokeScale = meta.defaultStrokeScale ?? 0.0;
        }
        if (!isOverlayCaptionStyle(nextStyle)) layer.textDir = "horizontal";
        postCapPendingDropMap.clear();
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
      });
    });
    $("#post-caption-input").addEventListener("input", (e) => {
      const layer = getActiveCaptionLayer();
      if (!layer) return;
      const prevText = layer.text;
      layer.text = e.target.value;
      layer.textSpans = reconcileTextSpans(prevText, layer.text, layer.textSpans);
      if (state.postCapSelection && state.postCapSelection.field === "main") {
        state.postCapSelection = null;
      }
      if (state.postCapActiveLayerIndex === 0 && layer.text.trim() && layer.style === "none") {
        layer.style = "redbar";
      }
      state.postCapShowOrig = false;
      syncPostCaptionModal(true, 140);
    });
    $("#post-caption-sub-input")?.addEventListener("input", (e) => {
      if (!state.postCapDraft) return;
      const prevSub = state.postCapDraft.subText;
      state.postCapDraft.subText = e.target.value;
      state.postCapDraft.subTextSpans = reconcileTextSpans(prevSub, state.postCapDraft.subText, state.postCapDraft.subTextSpans);
      if (state.postCapSelection && state.postCapSelection.field === "sub") {
        state.postCapSelection = null;
      }
      state.postCapShowOrig = false;
      syncPostCaptionModal(true, 140);
    });

    // Capture text selection for partial font-size editing (NEVER clear on blur!)
    const captureCaptionSelection = (el, field, clearOnEmpty) => {
      if (!el || !state.postCapDraft) return;
      const val = el.value;
      const s = el.selectionStart ?? 0;
      const e = el.selectionEnd ?? 0;
      if (e > s && val.trim().length > 0) {
        const cpS = utf16ToCpOffset(val, s);
        const cpE = utf16ToCpOffset(val, e);
        if (cpE > cpS) {
          state.postCapSelection = {
            field,
            layerIndex: state.postCapActiveLayerIndex,
            start: cpS,
            end: cpE,
            previewText: cpSlice(val, cpS, cpE),
          };
          syncPostCaptionModal(false);
        }
      } else if (clearOnEmpty && state.postCapSelection && state.postCapSelection.field === field) {
        state.postCapSelection = null;
        syncPostCaptionModal(false);
      }
    };
    ["select", "mouseup", "keyup"].forEach((evtName) => {
      const clearEmpty = evtName !== "select";
      $("#post-caption-input")?.addEventListener(evtName, (e) => captureCaptionSelection(e.target, "main", clearEmpty));
      $("#post-caption-sub-input")?.addEventListener(evtName, (e) => captureCaptionSelection(e.target, "sub", clearEmpty));
    });
    const handleBoldShortcut = (e, field) => {
      if (e.isComposing || e.keyCode === 229) return;
      if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && String(e.key || "").toLowerCase() === "b") {
        e.preventDefault();
        captureCaptionSelection(e.target, field, true);
        if (getActiveSelectionScaleInfo()) {
          toggleSpanBoldOnSelection();
        } else {
          const layer = getActiveCaptionLayer();
          if (!layer || layer.style === "none") return;
          layer.fontBold = !layer.fontBold;
          state.postCapShowOrig = false;
          syncPostCaptionModal(true, 0);
        }
      }
    };
    $("#post-caption-input")?.addEventListener("keydown", (e) => handleBoldShortcut(e, "main"));
    $("#post-caption-sub-input")?.addEventListener("keydown", (e) => handleBoldShortcut(e, "sub"));
    $("#exit-partial-scale-btn")?.addEventListener("click", () => {
      state.postCapSelection = null;
      syncPostCaptionModal(false);
    });
    $("#exit-partial-color-btn")?.addEventListener("click", (e) => {
      e.stopPropagation();
      state.postCapSelection = null;
      syncPostCaptionModal(false);
    });
    $("#shuffle-caption-phrases-btn")?.addEventListener("click", () => {
      const work = findWorkById(state.postCapTargetId);
      const pool = buildSmartCaptionPhrases(work);
      if (!pool.length) return;
      const cur = getActiveCaptionLayer();
      const curTxt = String(cur?.text || "").trim();
      const curIdx = pool.findIndex((p) => p.replace(/｜/g, "\n") === curTxt || p.split("｜")[0]?.trim() === curTxt);
      let pickIdx = Math.floor(Math.random() * pool.length);
      if (pool.length > 1 && pickIdx === curIdx) pickIdx = (pickIdx + 1) % pool.length;
      applyCaptionPhrase(pool[pickIdx]);
    });
    $("#popover-shuffle-phrases-btn")?.addEventListener("click", () => {
      state.postCapPhraseSeed += 1;
      renderCaptionPhrases();
    });
    $$("[data-cap-font]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (getActiveSelectionScaleInfo()) {
          applySpanFontToSelection(btn.dataset.capFont);
          return;
        }
        const layer = getActiveCaptionLayer();
        if (!layer) return;
        layer.fontFamily = btn.dataset.capFont;
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
      });
    });
    $("#post-caption-bold-btn")?.addEventListener("click", () => {
      if (getActiveSelectionScaleInfo()) {
        toggleSpanBoldOnSelection();
        return;
      }
      const layer = getActiveCaptionLayer();
      if (!layer || layer.style === "none") return;
      layer.fontBold = !layer.fontBold;
      state.postCapShowOrig = false;
      syncPostCaptionModal(true, 0);
    });
    $("#post-caption-scale")?.addEventListener("input", (e) => {
      const layer = getActiveCaptionLayer();
      const draft = state.postCapDraft;
      if (!layer || !draft) return;
      const pct = Math.max(50, Math.min(220, Number(e.target.value)));
      syncRangeTrackVars(e.target);
      const valEl = $("#post-caption-scale-val");
      if (valEl) valEl.textContent = `${Math.round(pct)}%`;

      const selInfo = getActiveSelectionScaleInfo();
      if (selInfo) {
        const relScale = Math.max(0.4, Math.min(2.5, (pct / 100) / Math.max(0.5, Number(layer.fontScale) || 1)));
        const targetText = selInfo.isSub ? draft.subText : layer.text;
        const baseArr = selInfo.isSub ? [...(draft.subTextSpans || [])] : [...(layer.textSpans || [])];
        const patched = applyClientSpanPatch(baseArr, targetText, { start: selInfo.start, end: selInfo.end, scale: relScale });
        if (!patched.ok) return;
        if (selInfo.isSub) draft.subTextSpans = patched.spans;
        else layer.textSpans = patched.spans;
        renderCaptionSpanChips();
      } else {
        layer.fontScale = Math.max(0.5, Math.min(2.0, pct / 100));
        renderCaptionSpanChips();
      }
      state.postCapShowOrig = false;
      scheduleCaptionPreview(120);
    });
    $$("[data-cap-align]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const layer = getActiveCaptionLayer();
        if (!layer) return;
        layer.align = btn.dataset.capAlign;
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
      });
    });
    $("#post-caption-dir-btn")?.addEventListener("click", () => {
      const layer = getActiveCaptionLayer();
      if (!layer || !isOverlayCaptionStyle(layer.style)) return;
      layer.textDir = layer.textDir === "vertical" ? "horizontal" : "vertical";
      state.postCapShowOrig = false;
      syncPostCaptionModal(true, 0);
    });
    $$("[data-cap-frame-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (!state.postCapDraft) return;
        state.postCapDraft.frameMode = btn.dataset.capFrameMode === "overlay" ? "overlay" : "append";
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
      });
    });
    $("#post-caption-stroke")?.addEventListener("input", (e) => {
      const layer = getActiveCaptionLayer();
      if (!layer) return;
      layer.strokeScale = Math.max(0, Math.min(2.5, Number(e.target.value) / 100));
      syncRangeTrackVars(e.target);
      const valEl = $("#post-caption-stroke-val");
      if (valEl) valEl.textContent = `${Math.round(layer.strokeScale * 100)}%`;
      state.postCapShowOrig = false;
      scheduleCaptionPreview(120);
    });
    $$("[data-cap-tail]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const layer = getActiveCaptionLayer();
        if (!layer) return;
        layer.tailDir = btn.dataset.capTail;
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
      });
    });

    // Custom Rounded HSV Color Pickers (Zero native <input type="color">)
    ["text", "accent"].forEach((channel) => {
      const toggleBtn = $(`#${channel}-color-custom-toggle`);
      const panel = $(`#${channel}-color-custom-panel`);
      const pad = $(`#${channel}-color-sv-pad`);
      const hue = $(`#${channel}-color-hue-range`);
      const hexInput = $(`#${channel}-color-hex-input`);
      const eyeBtn = $(`#${channel}-color-eyedropper-btn`);

      if (eyeBtn && "EyeDropper" in window) {
        eyeBtn.hidden = false;
        eyeBtn.addEventListener("click", async () => {
          try {
            const res = await new window.EyeDropper().open();
            const picked = String(res?.sRGBHex || "").toUpperCase();
            if (/^#[0-9A-F]{6}$/.test(picked)) applyCustomHex(picked, 0);
          } catch (_) {}
        });
      }

      const applyCustomHex = (hex, delayMs = 90, { preserveHsv = false } = {}) => {
        const layer = getActiveCaptionLayer();
        if (!layer) return;
        const up = String(hex).toUpperCase();
        const selInfo = channel === "text" ? getActiveSelectionScaleInfo() : null;
        if (selInfo) {
          const ok = applySpanColorToSelection(up, { refreshModal: false, delayMs });
          if (!ok) return;
        } else {
          if (channel === "text") layer.textColor = up;
          else layer.accentColor = up;
          state.postCapShowOrig = false;
          scheduleCaptionPreview(delayMs);
        }
        if (!preserveHsv) {
          customHsvState[channel] = hexToHsv(up);
        }
        const swatch = $(`#${channel}-color-custom-swatch`);
        const hexLbl = $(`#${channel}-color-custom-hex`);
        const chip = $(`#${channel}-color-preview-chip`);
        const valLbl = $(`#${channel}-color-value-label`);
        if (swatch) swatch.style.background = up;
        if (hexLbl) hexLbl.textContent = up;
        if (chip) chip.style.background = up;
        if (valLbl) valLbl.textContent = up;
        if (toggleBtn) toggleBtn.classList.add("active");
        const grid = $(`#post-caption-${channel}-color-grid`);
        if (grid) {
          grid.querySelectorAll(".cap-color-cell").forEach((cell) => {
            const match = cell.dataset.capSwatch === up;
            cell.classList.toggle("active", match);
            cell.setAttribute("aria-checked", String(match));
            cell.innerHTML = match ? `<i class="ph ph-check" aria-hidden="true"></i>` : "";
          });
        }
        syncCustomColorPanelUI(channel, up);
      };

      toggleBtn?.addEventListener("click", (e) => {
        e.stopPropagation();
        if (!panel) return;
        const willOpen = panel.hidden;
        panel.hidden = !willOpen;
        toggleBtn.setAttribute("aria-expanded", String(willOpen));
        if (willOpen) {
          const layer = getActiveCaptionLayer();
          const meta = getCaptionStyleMeta(layer?.style || "none");
          const selInfo = channel === "text" ? getActiveSelectionScaleInfo() : null;
          const curHex = selInfo
            ? (selInfo.spanColor || selInfo.baseTextHex)
            : ((channel === "text" ? layer?.textColor : layer?.accentColor)
              || (channel === "text" ? meta.defaultTextColor : meta.defaultAccentColor));
          customHsvState[channel] = hexToHsv(curHex);
          syncCustomColorPanelUI(channel, curHex);
        }
      });

      if (pad) {
        let svDragging = false;
        const updateFromPointer = (ev) => {
          const r = pad.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0) return;
          const s = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width));
          const v = Math.max(0, Math.min(1, 1 - (ev.clientY - r.top) / r.height));
          customHsvState[channel].s = s;
          customHsvState[channel].v = v;
          const hex = hsvToHex(customHsvState[channel].h, s, v);
          applyCustomHex(hex, 80, { preserveHsv: true });
        };
        pad.addEventListener("pointerdown", (e) => {
          if (e.button !== 0) return;
          e.preventDefault();
          e.stopPropagation();
          svDragging = true;
          try { pad.setPointerCapture(e.pointerId); } catch (_) {}
          updateFromPointer(e);
        });
        pad.addEventListener("pointermove", (e) => {
          if (!svDragging) return;
          e.preventDefault();
          updateFromPointer(e);
        });
        const stopSv = (e) => {
          if (!svDragging) return;
          e.stopPropagation();
          svDragging = false;
        };
        pad.addEventListener("pointerup", stopSv);
        pad.addEventListener("pointercancel", stopSv);
        pad.addEventListener("lostpointercapture", stopSv);
        pad.addEventListener("keydown", (e) => {
          const step = e.shiftKey ? 0.01 : 0.04;
          const hsv = customHsvState[channel];
          let changed = false;
          if (e.key === "ArrowLeft") { hsv.s = Math.max(0, hsv.s - step); changed = true; }
          else if (e.key === "ArrowRight") { hsv.s = Math.min(1, hsv.s + step); changed = true; }
          else if (e.key === "ArrowUp") { hsv.v = Math.min(1, hsv.v + step); changed = true; }
          else if (e.key === "ArrowDown") { hsv.v = Math.max(0, hsv.v - step); changed = true; }
          if (changed) {
            e.preventDefault();
            e.stopPropagation();
            applyCustomHex(hsvToHex(hsv.h, hsv.s, hsv.v), 80, { preserveHsv: true });
          }
        });
      }

      hue?.addEventListener("pointerdown", (e) => e.stopPropagation());
      hue?.addEventListener("input", (e) => {
        e.stopPropagation();
        const hVal = Math.max(0, Math.min(360, Number(e.target.value) || 0));
        customHsvState[channel].h = hVal;
        const hex = hsvToHex(hVal, customHsvState[channel].s, customHsvState[channel].v);
        applyCustomHex(hex, 80, { preserveHsv: true });
      });

      hexInput?.addEventListener("input", (e) => {
        let raw = String(e.target.value || "").trim().toUpperCase();
        if (/^[0-9A-F]{6}$/.test(raw)) raw = `#${raw}`;
        if (/^#[0-9A-F]{6}$/.test(raw)) {
          applyCustomHex(raw, 80);
        }
      });
    });
    $("#post-caption-opacity")?.addEventListener("input", (e) => {
      const layer = getActiveCaptionLayer();
      if (!layer) return;
      layer.bgOpacity = Math.max(0, Math.min(1, Number(e.target.value) / 100));
      syncRangeTrackVars(e.target);
      const valEl = $("#post-caption-opacity-val");
      if (valEl) valEl.textContent = `${Math.round(layer.bgOpacity * 100)}%`;
      state.postCapShowOrig = false;
      scheduleCaptionPreview(120);
    });
    $("#reset-post-caption-style-btn")?.addEventListener("click", () => {
      const layer = getActiveCaptionLayer();
      if (!layer) return;
      const defaults = createDefaultLayerProps(layer.style);
      layer.fontFamily = defaults.fontFamily;
      layer.fontBold = false;
      layer.fontScale = defaults.fontScale;
      layer.align = defaults.align;
      layer.posX = defaults.posX;
      layer.posY = defaults.posY;
      layer.textColor = "";
      layer.accentColor = "";
      layer.bgOpacity = defaults.bgOpacity;
      layer.strokeScale = defaults.strokeScale;
      layer.textDir = "horizontal";
      layer.textSpans = [];
      if (state.postCapActiveLayerIndex === 0) {
        layer.frameMode = "append";
        layer.subTextSpans = [];
      }
      state.postCapSelection = null;
      layer.tailDir = defaults.tailDir;
      state.postCapShowOrig = false;
      syncPostCaptionModal(true, 0);
    });
    $("#post-caption-apply-all-switch")?.addEventListener("change", (e) => {
      state.postCapApplyAll = e.target.checked;
    });
    $("#clear-post-caption-btn")?.addEventListener("click", () => applyCaptionFromDialog(true));
    $("#apply-post-caption-btn").addEventListener("click", () => applyCaptionFromDialog(false));

    // Works Library controls
    $$("#works-scope-seg .mini-seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        state.worksScope = b.dataset.worksScope;
        $$("#works-scope-seg .mini-seg-btn").forEach((x) => {
          const active = x === b;
          x.classList.toggle("active", active);
          x.setAttribute("aria-selected", String(active));
        });
        renderWorksView();
      });
    });
    $("#works-search-input").addEventListener("input", (e) => { state.worksSearch = e.target.value; renderWorksView(); });
    $("#works-char-filter").addEventListener("change", (e) => { state.worksCharFilter = e.target.value; renderWorksView(); });
    $("#works-type-filter").addEventListener("change", (e) => { state.worksTypeFilter = e.target.value; renderWorksView(); });
    $("#works-sort-select").addEventListener("change", (e) => { state.worksSort = e.target.value; renderWorksView(); });

    $("#works-batch-toggle-btn").addEventListener("click", () => {
      state.worksBatchMode = !state.worksBatchMode;
      if (!state.worksBatchMode) state.worksSelectedIds.clear();
      renderWorksView();
    });
    $("#works-select-all-btn").addEventListener("click", () => {
      getFilteredWorks().forEach((w) => state.worksSelectedIds.add(w.id));
      renderWorksView();
    });
    $("#works-clear-sel-btn").addEventListener("click", () => {
      state.worksSelectedIds.clear();
      renderWorksView();
    });
    $("#works-batch-caption-btn")?.addEventListener("click", () => {
      const ids = getFilteredWorks().filter((w) => state.worksSelectedIds.has(w.id)).map((w) => w.id);
      if (!ids.length) { showToast("请先勾选作品"); return; }
      openPostCaptionFor(ids[0], { batchIds: ids, batchContext: "selected" });
    });
    $("#works-batch-star-btn").addEventListener("click", async () => {
      const visible = getFilteredWorks().filter((w) => state.worksSelectedIds.has(w.id));
      const ids = visible.map((w) => w.id);
      if (!ids.length) { showToast("请先勾选作品"); return; }
      const targetStar = !visible.every((w) => w.item.starred);
      try {
        const res = await apiJson("/api/works/batch-star", { method: "POST", body: JSON.stringify({ workIds: ids, starred: targetStar }) });
        visible.forEach((w) => { w.item.starred = targetStar; });
        lastMultiStageSig = "";
        syncStudioUI();
        renderWorksView();
        showToast(targetStar ? `已收藏 ${res.updated} 张作品` : `已取消收藏 ${res.updated} 张作品`);
      } catch (err) {
        showToast(err.message);
      }
    });
    $("#works-batch-export-btn").addEventListener("click", () => {
      const ids = getFilteredWorks().filter((w) => state.worksSelectedIds.has(w.id)).map((w) => w.id);
      if (!ids.length) { showToast("请先勾选作品"); return; }
      downloadWorksZip(ids, `naiwa-selected-${ids.length}.zip`);
    });
    $("#works-batch-delete-btn").addEventListener("click", async () => {
      const ids = getFilteredWorks().filter((w) => state.worksSelectedIds.has(w.id)).map((w) => w.id);
      if (!ids.length) { showToast("请先勾选作品"); return; }
      if (!window.confirm(`确定要永久删除选中的 ${ids.length} 张作品吗？`)) return;
      try {
        const prevSessTitle = getActiveSession()?.title;
        const res = await apiJson("/api/works/batch-delete", { method: "POST", body: JSON.stringify({ workIds: ids }) });
        ids.forEach((id) => state.deletedWorkIds.add(id));
        mergeSessionsFromServer(res.sessions);
        state.worksSelectedIds.clear();
        if (!sessions.some((s) => s.id === state.activeSessionId)) {
          state.activeSessionId = sessions[0]?.id || null;
          loadSessionIntoState(sessions[0]);
        } else if (getActiveSession()?.title !== prevSessTitle) {
          loadSessionIntoState(getActiveSession());
        }
        lastMultiStageSig = "";
        renderHistory();
        syncStudioUI();
        renderWorksView();
        showToast(`已删除 ${res.deleted} 张作品`);
      } catch (err) {
        showToast(err.message);
      }
    });

    // Work Detail Lightbox Actions
    $("#work-prev-btn").addEventListener("click", () => stepWorkDetail(-1));
    $("#work-next-btn").addEventListener("click", () => stepWorkDetail(1));
    $("#work-detail-star-btn").addEventListener("click", () => toggleWorkStar(state.activeDetailWorkId));
    $("#work-detail-caption-btn").addEventListener("click", () => openPostCaptionFor(state.activeDetailWorkId));
    $("#work-detail-copy-btn")?.addEventListener("click", () => {
      const w = findWorkById(state.activeDetailWorkId);
      if (w) copyImageToClipboard(state.detailShowOrig && w.item.captionedImage ? w.item.image : getWorkDisplayUrl(w.item));
    });
    $("#work-detail-orig-toggle-btn")?.addEventListener("click", () => {
      state.detailShowOrig = !state.detailShowOrig;
      syncWorkDetailDialog();
    });
    $("#work-detail-reuse-btn").addEventListener("click", () => reuseWorkInStudio(state.activeDetailWorkId));
    $("#work-detail-delete-btn").addEventListener("click", async () => {
      const id = state.activeDetailWorkId;
      const ok = await deleteWorkItem(id);
      if (ok) closeDialogSmooth($("#work-detail-dialog"));
    });

    const onSolidBgChange = (checked) => {
      state.solidBgRequested = checked;
      syncStudioUI();
    };
    $("#solid-bg-switch").addEventListener("change", (e) => onSolidBgChange(e.target.checked));
    $("#wb-solid-bg-switch").addEventListener("change", (e) => onSolidBgChange(e.target.checked));

    // Race-free Backend Prompt Enhancer (respects styleMode & solidBg!)
    const doEnhance = async () => {
      const myToken = ++enhanceToken;
      const startSessionId = state.activeSessionId;
      const origText = $("#scene-input").value;
      $("#enhance-btn").disabled = true;
      $("#wb-enhance-btn").disabled = true;
      try {
        const res = await apiJson("/api/enhance-prompt", {
          method: "POST",
          body: JSON.stringify({
            scene: origText,
            styleMode: state.solidBgRequested ? "custom" : state.styleMode,
            worldId: (state.styleMode === "world" && !state.solidBgRequested) ? state.worldId : null,
          }),
        });
        if (myToken !== enhanceToken || state.activeSessionId !== startSessionId || $("#scene-input").value !== origText) {
          return;
        }
        syncSceneInput(res.enhanced);
        showToast("已智能补充环境与光影细节");
      } catch (err) {
        showToast(err.message);
      } finally {
        if (myToken === enhanceToken) {
          $("#enhance-btn").disabled = false;
          $("#wb-enhance-btn").disabled = false;
        }
      }
    };
    $("#enhance-btn").addEventListener("click", doEnhance);
    $("#wb-enhance-btn").addEventListener("click", doEnhance);

    // Style mode tabs (fully synced both directions!)
    $$(".mode-tab[data-style-mode]").forEach((tab) => {
      tab.addEventListener("click", () => {
        state.styleMode = tab.dataset.styleMode;
        syncStyleModeControls();
      });
    });
    $$("[data-wb-style-mode]").forEach((b) => {
      b.addEventListener("click", () => {
        state.styleMode = b.dataset.wbStyleMode;
        syncStyleModeControls();
      });
    });

    $("#apply-custom-style-btn").addEventListener("click", () => {
      state.styleMode = "custom";
      state.customStyleText = $("#popover-custom-style").value.trim();
      $("#custom-style-input").value = state.customStyleText;
      $("#wb-custom-style-input").value = state.customStyleText;
      syncStyleModeControls();
      $("#style-popover").hidePopover?.();
    });
    const onCustomStyle = (v, sourceId) => {
      state.styleMode = "custom";
      state.customStyleText = v;
      if (sourceId !== "custom-style-input") $("#custom-style-input").value = v;
      if (sourceId !== "wb-custom-style-input") $("#wb-custom-style-input").value = v;
      if (sourceId !== "popover-custom-style") $("#popover-custom-style").value = v;
      syncStyleModeControls();
    };
    $("#custom-style-input").addEventListener("input", (e) => onCustomStyle(e.target.value, "custom-style-input"));
    $("#wb-custom-style-input").addEventListener("input", (e) => onCustomStyle(e.target.value, "wb-custom-style-input"));

    // Real file upload to `/api/uploads/style-ref`
    $("#style-ref-file").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) {
        state.pendingUploadReturnToStudio = false;
        return;
      }
      const fd = new FormData();
      fd.append("file", file);
      try {
        const resp = await fetch("/api/uploads/style-ref", { method: "POST", body: fd });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(data.error || "上传失败");
        state.styleMode = "ref";
        state.styleRefUrl = safeAssetUrl(data.url);
        state.styleRefName = data.name;
        syncStudioUI();
        $("#style-popover").hidePopover?.();
        if (state.pendingUploadReturnToStudio) {
          state.pendingUploadReturnToStudio = false;
          switchView("studio");
        }
        showToast(`已上传风格参考图：${data.name}`);
      } catch (err) {
        state.pendingUploadReturnToStudio = false;
        showToast(err.message);
      } finally {
        e.target.value = "";
      }
    });

    const applyMoodBoard = () => {
      state.styleMode = "ref";
      state.styleRefUrl = "assets/styles/azure_horizon.jpg";
      state.styleRefName = "晴空微风纯氛围板";
      syncStudioUI();
      $("#style-popover").hidePopover?.();
      showToast("已载入晴空微风纯氛围板");
    };
    $("#use-builtin-mood-btn").addEventListener("click", applyMoodBoard);
    $("#wb-use-mood-board-btn").addEventListener("click", applyMoodBoard);
    $("#wb-pick-style-ref-btn").addEventListener("click", () => {
      state.pendingUploadReturnToStudio = false;
      $("#style-ref-file").click();
    });
    $("#go-upload-style-btn").addEventListener("click", () => {
      state.pendingUploadReturnToStudio = true;
      $("#style-ref-file").click();
    });

    $$("[data-speed]").forEach((b) => {
      b.addEventListener("click", () => {
        const prev = state.speed;
        state.speed = b.dataset.speed;
        syncStudioUI();
        persistSettingPatch({ quality: state.speed }, () => { state.speed = prev; syncStudioUI(); });
      });
    });

    // Settings Dialog
    let resumeLocalInstallIfRunning = () => {};
    const openSettingsAt = (tabId = "general") => {
      applyScheme(getCurrentScheme(), false);
      switchSettingsTab(tabId);
      syncEnvironmentUI(true);
      openDialogModal($("#settings-dialog"));
      if (tabId === "engine") resumeLocalInstallIfRunning();
    };
    $("#open-settings-btn").addEventListener("click", () => openSettingsAt("general"));
    $("#open-engine-btn").addEventListener("click", () => openSettingsAt("engine"));
    $$(".settings-nav-item").forEach((b) => b.addEventListener("click", () => {
      switchSettingsTab(b.dataset.settingsTab);
      if (b.dataset.settingsTab === "engine") resumeLocalInstallIfRunning();
    }));

    $("#settings-search").addEventListener("input", (e) => {
      const q = e.target.value.trim().toLowerCase();
      if (!q) {
        switchSettingsTab(state.activeSettingsTab || "general");
        return;
      }
      $("#settings-section-title").textContent = "搜索结果";
      $("#settings-section-desc").textContent = `包含“${e.target.value.trim()}”的设置项`;
      $$(".settings-nav-item").forEach((b) => b.classList.remove("active"));
      let totalMatches = 0;
      $$(".settings-pane").forEach((pane) => {
        let paneHits = 0;
        pane.querySelectorAll(".settings-block").forEach((blk) => {
          const hit = `${blk.dataset.searchText || ""} ${blk.textContent}`.toLowerCase().includes(q);
          blk.hidden = !hit;
          if (hit) paneHits += 1;
        });
        pane.hidden = paneHits === 0;
        totalMatches += paneHits;
      });
      $("#settings-empty-state").hidden = totalMatches > 0;
    });

    $$("#setting-scheme-seg .mini-seg-btn").forEach((b) => b.addEventListener("click", () => applyScheme(b.dataset.scheme, true)));
    $$("#setting-submit-key-seg .mini-seg-btn").forEach((b) => b.addEventListener("click", () => {
      const prev = state.submitKey;
      state.submitKey = b.dataset.submitKey;
      $$("#setting-submit-key-seg .mini-seg-btn").forEach((x) => x.classList.toggle("active", x === b));
      persistSettingPatch({ submit_key: state.submitKey }, () => {
        state.submitKey = prev;
        $$("#setting-submit-key-seg .mini-seg-btn").forEach((x) => x.classList.toggle("active", x.dataset.submitKey === prev));
      });
    }));
    $$("#setting-queue-seg .mini-seg-btn").forEach((b) => b.addEventListener("click", () => {
      const prev = serverSettings.queue_mode || "queue";
      const qm = b.dataset.queueMode;
      $$("#setting-queue-seg .mini-seg-btn").forEach((x) => x.classList.toggle("active", x === b));
      persistSettingPatch({ queue_mode: qm }, () => {
        $$("#setting-queue-seg .mini-seg-btn").forEach((x) => x.classList.toggle("active", x.dataset.queueMode === prev));
      });
    }));
    $("#setting-keep-versions").addEventListener("change", (e) => {
      const checked = e.target.checked;
      persistSettingPatch({ keep_versions: checked }, () => { e.target.checked = !checked; });
    });
    $("#setting-prevent-sleep")?.addEventListener("change", (e) => {
      const checked = e.target.checked;
      if (!checked) releaseWakeLock();
      persistSettingPatch({ prevent_sleep: checked }, () => { e.target.checked = !checked; });
    });
    $("#setting-auto-yield-bg").addEventListener("change", (e) => {
      const checked = e.target.checked;
      state.autoYieldBg = checked;
      persistSettingPatch({ auto_yield_bg: checked }, () => { state.autoYieldBg = !checked; e.target.checked = !checked; });
    });
    $("#setting-auto-yield-light").addEventListener("change", (e) => {
      const checked = e.target.checked;
      state.autoYieldLight = checked;
      persistSettingPatch({ auto_yield_light: checked }, () => { state.autoYieldLight = !checked; e.target.checked = !checked; });
    });

    $("#clear-cloud-key-btn").addEventListener("click", async () => {
      try {
        serverSettings = await apiJson("/api/settings", { method: "PUT", body: JSON.stringify({ clear_cloud_api_key: true }) });
        environment = await apiJson("/api/setup/inspect");
        syncEnvironmentUI(true);
        const resBox = $("#cloud-test-result");
        if (resBox) resBox.hidden = true;
        showToast("已清除本地保存的云端 API Key");
      } catch (err) {
        showToast(err.message);
      }
    });

    const pickLocalQilWithNativeDialog = async (autoSave = false) => {
      const api = getDesktopApi();
      if (!api || typeof api.pick_qil_file !== "function") return;
      try {
        const picked = await api.pick_qil_file();
        if (!picked) return;
        $("#local-qil-path-input").value = picked;
        environment = await apiJson("/api/setup/test-engine", {
          method: "POST",
          body: JSON.stringify({ local_qil_path: picked }),
        });
        if (autoSave) {
          serverSettings = await apiJson("/api/settings", {
            method: "PUT",
            body: JSON.stringify({ local_qil_path: picked }),
          });
        }
        syncEnvironmentUI(autoSave);
        showToast(
          environment.local_ready
            ? "已定位本地千问引擎且体检通过"
            : environment.qil_found
              ? "已找到 qil.exe，请继续补齐模型权重"
              : "所选路径未能识别为有效的 qil.exe"
        );
      } catch (err) {
        showToast(err.message);
      }
    };
    $("#browse-qil-btn")?.addEventListener("click", () => pickLocalQilWithNativeDialog(true));
    $("#onboard-browse-qil-btn")?.addEventListener("click", () => pickLocalQilWithNativeDialog(true));

    $("#browse-sdcpp-btn")?.addEventListener("click", async () => {
      const api = getDesktopApi();
      if (!api || typeof api.pick_sdcpp_file !== "function") return;
      try {
        const picked = await api.pick_sdcpp_file();
        if (!picked) return;
        $("#local-sdcpp-path-input").value = picked;
        const mode = getSelectedLocalEngineMode();
        environment = await apiJson("/api/setup/test-engine", {
          method: "POST",
          body: JSON.stringify({
            local_backend_mode: mode,
            local_sdcpp_path: picked,
            local_sdcpp_models_dir: ($("#local-sdcpp-models-dir-input")?.value || "").trim(),
            local_sdcpp_vram_gb: $("#local-sdcpp-vram-select")?.value || "auto",
          }),
        });
        serverSettings = await apiJson("/api/settings", {
          method: "PUT",
          body: JSON.stringify({ local_sdcpp_path: picked }),
        });
        syncEnvironmentUI(true);
        showToast(environment.sdcpp_ready ? "已定位低显存兼容引擎且权重就绪" : "已定位 sd-cli.exe，请继续补齐模型权重");
      } catch (err) {
        showToast(err.message);
      }
    });

    $("#browse-sdcpp-models-btn")?.addEventListener("click", async () => {
      const api = getDesktopApi();
      if (!api || typeof api.pick_folder !== "function") return;
      try {
        const picked = await api.pick_folder();
        if (!picked) return;
        $("#local-sdcpp-models-dir-input").value = picked;
        serverSettings = await apiJson("/api/settings", {
          method: "PUT",
          body: JSON.stringify({ local_sdcpp_models_dir: picked }),
        });
        environment = await apiJson("/api/setup/test-engine", {
          method: "POST",
          body: JSON.stringify({
            local_backend_mode: getSelectedLocalEngineMode(),
            local_sdcpp_path: ($("#local-sdcpp-path-input")?.value || "").trim(),
            local_sdcpp_models_dir: picked,
            local_sdcpp_vram_gb: $("#local-sdcpp-vram-select")?.value || "auto",
          }),
        });
        syncEnvironmentUI(true);
        showToast("已更新模型权重目录并重新检测");
      } catch (err) {
        showToast(err.message);
      }
    });

    $$("#setting-local-engine-seg .mini-seg-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const nextMode = btn.dataset.localEngine || "auto";
        const prevMode = serverSettings.local_backend_mode || "auto";
        $$("#setting-local-engine-seg .mini-seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        syncLocalEngineModeVisibility(nextMode);
        const ok = await persistSettingPatch({ local_backend_mode: nextMode }, () => {
          $$("#setting-local-engine-seg .mini-seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.localEngine === prevMode));
          syncLocalEngineModeVisibility(prevMode);
        });
        if (!ok) return;
        try {
          environment = await apiJson("/api/setup/test-engine", {
            method: "POST",
            body: JSON.stringify({
              local_backend_mode: nextMode,
              local_qil_path: ($("#local-qil-path-input")?.value || "").trim(),
              local_sdcpp_path: ($("#local-sdcpp-path-input")?.value || "").trim(),
              local_sdcpp_models_dir: ($("#local-sdcpp-models-dir-input")?.value || "").trim(),
              local_sdcpp_vram_gb: $("#local-sdcpp-vram-select")?.value || "auto",
            }),
          });
          syncEnvironmentUI(false);
        } catch (err) {
          showToast(err.message);
        }
      });
    });

    $("#save-engine-settings-btn").addEventListener("click", async () => {
      const hadKey = Boolean(serverSettings.cloud_api_key_set);
      const prevBase = serverSettings.cloud_api_base || "";
      const nextBase = ($("#cloud-url-input").value || "").trim();
      const rawKey = ($("#cloud-key-input").value || "").trim();
      const patch = {
        cloud_api_base: nextBase,
        cloud_model: ($("#cloud-model-input").value || "").trim() || "gpt-image-1",
        local_backend_mode: getSelectedLocalEngineMode(),
        local_qil_path: ($("#local-qil-path-input").value || "").trim(),
        local_sdcpp_path: ($("#local-sdcpp-path-input")?.value || "").trim(),
        local_sdcpp_models_dir: ($("#local-sdcpp-models-dir-input")?.value || "").trim(),
        local_sdcpp_vram_gb: $("#local-sdcpp-vram-select")?.value || "auto",
      };
      if (rawKey) patch.cloud_api_key = rawKey;
      try {
        serverSettings = await apiJson("/api/settings", { method: "PUT", body: JSON.stringify(patch) });
        environment = await apiJson("/api/setup/inspect");
        syncEnvironmentUI(true);
        if (hadKey && nextBase !== prevBase && !rawKey && !serverSettings.cloud_api_key_set) {
          showToast("接口地址已变更，为防密钥外泄已自动清空旧 API Key，请重新填写新密钥");
        } else {
          showToast("已保存生图引擎配置");
        }
      } catch (err) {
        showToast(err.message);
      }
    });

    $("#test-engine-btn").addEventListener("click", async () => {
      const btn = $("#test-engine-btn");
      btn.disabled = true;
      try {
        const probeMode = getSelectedLocalEngineMode();
        const probePath = ($("#local-qil-path-input").value || "").trim();
        const probeSdPath = ($("#local-sdcpp-path-input")?.value || "").trim();
        const probeSdModels = ($("#local-sdcpp-models-dir-input")?.value || "").trim();
        const probeVram = $("#local-sdcpp-vram-select")?.value || "auto";
        environment = await apiJson("/api/setup/test-engine", {
          method: "POST",
          body: JSON.stringify({
            local_backend_mode: probeMode,
            local_qil_path: probePath,
            local_sdcpp_path: probeSdPath,
            local_sdcpp_models_dir: probeSdModels,
            local_sdcpp_vram_gb: probeVram,
          }),
        });
        const prevSavedPath = (serverSettings.saved_local_qil_path || "").trim();
        const prevSavedSd = (serverSettings.saved_local_sdcpp_path || "").trim();
        const savePatch = {};
        if (probePath && environment.qil_found && probePath !== prevSavedPath) savePatch.local_qil_path = probePath;
        if (probeSdPath && environment.sdcpp_found && probeSdPath !== prevSavedSd) savePatch.local_sdcpp_path = probeSdPath;
        if (Object.keys(savePatch).length > 0) {
          serverSettings = await apiJson("/api/settings", {
            method: "PUT",
            body: JSON.stringify(savePatch),
          });
          syncEnvironmentUI(true);
        } else {
          syncEnvironmentUI(false);
        }
        if (environment.local_ready) {
          showToast(
            environment.effective_local_engine === "sdcpp"
              ? "低显存兼容引擎与权重检测通过，可直接出图"
              : "本机千问引擎与模型权重检测通过，可直接出图"
          );
        } else if (environment.preferred_install_engine === "sdcpp" && environment.sdcpp_eligible) {
          showToast("当前显卡可使用低显存兼容引擎，可点击下方「一键安装」补齐程序与权重");
        } else if (environment.qil_found) {
          showToast("已找到 qil.exe，但缺少部分运行组件或模型权重，可点击「一键安装模型」补齐");
        } else {
          showToast("未检测到可用本地引擎，可浏览指定路径、一键安装或改用云端接口");
        }
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    $("#test-cloud-btn")?.addEventListener("click", async () => {
      const btn = $("#test-cloud-btn");
      const resBox = $("#cloud-test-result");
      const baseVal = ($("#cloud-url-input").value || "").trim();
      const keyVal = ($("#cloud-key-input").value || "").trim();
      if (!baseVal) {
        const msg = "请先填写云端接口地址（例如 https://api.openai.com/v1）";
        if (resBox) { resBox.hidden = false; resBox.className = "cloud-test-result err"; resBox.textContent = msg; }
        showToast(msg);
        return;
      }
      if (!keyVal && !serverSettings.cloud_api_key_set) {
        const msg = "请先填写云端 API Key 后再测试连通";
        if (resBox) { resBox.hidden = false; resBox.className = "cloud-test-result err"; resBox.textContent = msg; }
        showToast(msg);
        return;
      }
      btn.disabled = true;
      if (resBox) {
        resBox.hidden = false;
        resBox.className = "cloud-test-result";
        resBox.textContent = "正在测试云端接口连通与密钥有效性…";
      }
      try {
        const payload = {
          cloud_api_base: baseVal,
          cloud_model: ($("#cloud-model-input").value || "").trim() || "gpt-image-1",
          cloud_api_key: keyVal,
        };
        const res = await apiJson("/api/setup/test-cloud", { method: "POST", body: JSON.stringify(payload) });
        if (resBox) {
          resBox.className = `cloud-test-result ${res.ok ? "ok" : "err"}`;
          resBox.textContent = res.message;
        }
        showToast(res.ok ? "云端接口测试通过（记得点“保存引擎配置”）" : res.message);
      } catch (err) {
        if (resBox) {
          resBox.className = "cloud-test-result err";
          resBox.textContent = err.message;
        }
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    let installPollTimer = null;
    let installPollFailCount = 0;
    const renderLocalInstallProgress = (st) => {
      const wrap = $("#local-install-progress-wrap");
      const txt = $("#local-install-status-text");
      const pctEl = $("#local-install-pct");
      const barEl = $("#local-install-bar-fill");
      const startBtn = $("#install-local-models-btn");
      const cancelBtn = $("#cancel-local-install-btn");
      if (wrap) wrap.hidden = false;
      const pct = Math.max(0, Math.min(100, Number(st.progressPct) || 0));
      const dlSuffix = st.downloadedGb > 0 ? `（已下载权重 ${st.downloadedGb} GB）` : "";
      if (txt) {
        txt.textContent = st.error
          ? `${st.stageText}：${st.error}`
          : `${st.stageText || "正在安装…"}${dlSuffix}`;
      }
      if (pctEl) pctEl.textContent = `${pct}%`;
      if (barEl) barEl.style.inlineSize = `${pct}%`;
      if (startBtn) startBtn.disabled = Boolean(st.running);
      if (cancelBtn) cancelBtn.hidden = !st.running;
    };
    const pollLocalInstall = async () => {
      clearTimeout(installPollTimer);
      try {
        const st = await apiJson("/api/setup/install-status");
        installPollFailCount = 0;
        renderLocalInstallProgress(st);
        if (st.running) {
          installPollTimer = setTimeout(pollLocalInstall, 1000);
          return;
        }
        if (st.status === "completed") {
          const patch = { channel: "local_qwen", onboarding_done: true };
          if (st.engine === "sdcpp") {
            if (st.sdcppPath && !serverSettings.saved_local_sdcpp_path) patch.local_sdcpp_path = st.sdcppPath;
            if (st.modelsDir && !serverSettings.saved_local_sdcpp_models_dir) patch.local_sdcpp_models_dir = st.modelsDir;
          }
          environment = await apiJson("/api/setup/inspect");
          if (environment.local_ready || (st.engine === "sdcpp" && st.sdcppPath)) {
            await persistSettingPatch(patch);
            environment = await apiJson("/api/setup/inspect");
            if (environment.local_ready) {
              setChannel("local_qwen", false);
              syncEnvironmentUI(true);
              showToast(
                st.engine === "sdcpp"
                  ? "低显存兼容引擎与权重安装完成，已自动切换为【本地模型】！"
                  : "本地运行环境与模型安装完成，已自动切换为【本地模型】，现在就可以直接生成啦！"
              );
              return;
            }
          }
        }
        environment = await apiJson("/api/setup/inspect");
        syncEnvironmentUI(false);
        showToast(st.error || st.stageText || "安装已结束");
      } catch (err) {
        installPollFailCount += 1;
        if (installPollFailCount <= 3) {
          installPollTimer = setTimeout(pollLocalInstall, 1200);
          return;
        }
        if ($("#install-local-models-btn")) $("#install-local-models-btn").disabled = false;
        if ($("#cancel-local-install-btn")) $("#cancel-local-install-btn").hidden = true;
        showToast(`查询安装进度失败：${err.message}`);
      }
    };
    resumeLocalInstallIfRunning = async () => {
      try {
        const st = await apiJson("/api/setup/install-status");
        if (st.running) {
          installPollFailCount = 0;
          renderLocalInstallProgress(st);
          clearTimeout(installPollTimer);
          installPollTimer = setTimeout(pollLocalInstall, 1000);
        } else if (st.status && st.status !== "idle") {
          renderLocalInstallProgress(st);
        }
      } catch (_) {}
    };
    $("#install-local-models-btn")?.addEventListener("click", async () => {
      clearTimeout(installPollTimer);
      installPollFailCount = 0;
      try {
        const customQilPath = ($("#local-qil-path-input").value || "").trim();
        const prevSavedPath = (serverSettings.saved_local_qil_path || "").trim();
        if (customQilPath && customQilPath !== prevSavedPath) {
          serverSettings = await apiJson("/api/settings", {
            method: "PUT",
            body: JSON.stringify({ local_qil_path: customQilPath }),
          });
          syncEnvironmentUI(true);
        }
        await apiJson("/api/setup/install-local", {
          method: "POST",
          body: JSON.stringify({
            engine: environment?.preferred_install_engine || "auto",
            local_qil_path: ($("#local-qil-path-input").value || "").trim(),
            local_sdcpp_path: ($("#local-sdcpp-path-input")?.value || "").trim(),
            local_sdcpp_models_dir: ($("#local-sdcpp-models-dir-input")?.value || "").trim(),
            installDir: ($("#install-models-dir-input").value || "").trim(),
            source: $("#install-source-select")?.value || "mirror",
            speed: $("#install-speed-select")?.value || "turbo",
          }),
        });
        showToast("已启动本地引擎与模型一键安装（支持断点续传）");
        pollLocalInstall();
      } catch (err) {
        showToast(err.message);
      }
    });
    $("#cancel-local-install-btn")?.addEventListener("click", async () => {
      try {
        await apiJson("/api/setup/install-cancel", { method: "POST", body: "{}" });
      } catch (err) {
        showToast(err.message);
      }
    });

    // Onboarding Wizard (2 Routes: Local / Cloud)
    const selectOnboardRoute = (route) => {
      $$("[data-onboard-route]").forEach((x) => x.classList.toggle("active", x.dataset.onboardRoute === route));
    };
    const openOnboarding = async () => {
      closeDialogSmooth($("#settings-dialog"));
      $("#onboard-progress-box").hidden = true;
      $("#start-onboard-btn").disabled = false;
      openDialogModal($("#onboarding-dialog"));
      try {
        environment = await apiJson("/api/setup/inspect");
        syncEnvironmentUI(false);
        const defaultRoute = environment.local_ready
          ? "local"
          : environment.cloud_configured
            ? "cloud"
            : environment.can_run_local
              ? "local"
              : "cloud";
        selectOnboardRoute(defaultRoute);
      } catch (err) {
        $("#onboard-scan-gpu").textContent = "检测失败";
        $("#onboard-scan-engine").textContent = err.message;
      }
    };
    $("#open-onboarding-btn").addEventListener("click", openOnboarding);
    $("#reopen-onboarding-btn").addEventListener("click", openOnboarding);
    $$("[data-onboard-route]").forEach((c) => c.addEventListener("click", () => selectOnboardRoute(c.dataset.onboardRoute)));
    $("#start-onboard-btn").addEventListener("click", async () => {
      if (isOnboardingRunning) return;
      isOnboardingRunning = true;
      $("#start-onboard-btn").disabled = true;
      const selectedRoute = document.querySelector("[data-onboard-route].active")?.dataset.onboardRoute || "local";
      $("#onboard-progress-box").hidden = false;
      $("#onboard-progress-text").textContent = "正在核验当前通道与硬件状态…";
      $("#onboard-progress-pct").textContent = "45%";
      $("#onboard-progress-fill").style.inlineSize = "45%";
      try {
        environment = await apiJson("/api/setup/test-engine", { method: "POST", body: "{}" });
        if (!$("#onboarding-dialog").open) return;
        syncEnvironmentUI(false);

        if (selectedRoute === "cloud" && !environment.cloud_configured) {
          await persistSettingPatch({ onboarding_done: true, channel: "cloud_ref" });
          if (!$("#onboarding-dialog").open) return;
          setChannel("cloud_ref", false);
          await closeDialogSmooth($("#onboarding-dialog"));
          openSettingsAt("engine");
          showToast("请填写云端接口地址与 API Key，点「测试云端连通」通过后保存即可");
          return;
        }

        if (selectedRoute === "local" && !environment.local_ready) {
          const prefEngine = environment.preferred_install_engine || environment.effective_local_engine || "none";
          await persistSettingPatch({ onboarding_done: true, channel: "local_qwen" });
          if (!$("#onboarding-dialog").open) return;
          setChannel("local_qwen", false);
          await closeDialogSmooth($("#onboarding-dialog"));
          openSettingsAt("engine");
          let msg = "未检测到兼容本地生图显卡，建议在设置中改选「云端接口」并填写 API Key";
          if (prefEngine === "sdcpp" && environment.sdcpp_eligible) {
            msg = environment.sdcpp_found
              ? "已找到低显存兼容引擎（sd-cli.exe），请点击下方「一键安装低显存引擎与模型」补齐权重"
              : "当前显卡支持低显存兼容引擎，请点击下方「一键安装低显存引擎与模型」自动部署";
          } else if (environment.qil_found) {
            msg = "已找到 qil.exe，请点击下方「一键安装运行环境与模型」补齐运行环境与权重";
          } else if (environment.can_run_local) {
            msg = "显卡满足本地运行条件，请浏览指定 qil.exe 路径，或切换为低显存兼容引擎一键安装";
          }
          showToast(msg);
          return;
        }

        const chosenChannel = selectedRoute === "cloud" ? "cloud_ref" : "local_qwen";
        await persistSettingPatch({ onboarding_done: true, channel: chosenChannel });
        if (!$("#onboarding-dialog").open) return;
        setChannel(chosenChannel, false);
        $("#onboard-progress-text").textContent = "环境体检完成";
        $("#onboard-progress-pct").textContent = "100%";
        $("#onboard-progress-fill").style.inlineSize = "100%";
        await new Promise((r) => setTimeout(r, 200));
        if (!$("#onboarding-dialog").open) return;
        await closeDialogSmooth($("#onboarding-dialog"));
        showToast(`已就绪：当前通道【${CHANNEL_LABELS[chosenChannel]?.short}】`);
      } catch (err) {
        $("#onboard-progress-box").hidden = true;
        $("#onboard-progress-fill").style.inlineSize = "0%";
        showToast(err.message);
      } finally {
        isOnboardingRunning = false;
        $("#start-onboard-btn").disabled = false;
      }
    });

    // Sheet & Style Lightbox + Two-Step Custom Character Modal
    $("#use-sheet-char-btn").addEventListener("click", () => {
      if (state.inspectSheetCharId) {
        state.genMode = "single";
        state.selectedCharIds = [state.inspectSheetCharId];
        renderCharacterSelectors();
        syncStudioUI();
        switchView("studio");
      } else if (state.inspectStyleId) {
        state.styleMode = "world";
        state.worldId = state.inspectStyleId;
        syncStudioUI();
        switchView("studio");
      }
      closeDialogSmooth($("#sheet-dialog"));
    });

    $("#open-custom-char-btn").addEventListener("click", () => {
      resetCustomCreator();
      openDialogModal($("#custom-char-dialog"));
      $("#new-char-name").focus();
    });
    $("#custom-char-dialog").addEventListener("close", resetCustomCreator);

    $$("[data-base-char]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.ccBaseChar = btn.dataset.baseChar;
        $$("[data-base-char]").forEach((b) => b.classList.toggle("active", b === btn));
      });
    });

    const generateCustomPreview = async () => {
      const raw = $("#new-char-name").value.trim().replace(/^奶/, "").trim();
      const trait = $("#new-char-trait").value.trim();
      if (!raw) {
        showToast("请输入有效的角色名称（不能只填空格或单个“奶”字）");
        $("#new-char-name").focus();
        return;
      }
      if (!trait) {
        showToast("请描述新角色的外形特征");
        $("#new-char-trait").focus();
        return;
      }
      if (!isChannelConfigured(state.channel)) {
        showToast(
          state.channel === "cloud_ref"
            ? "云端接口尚未配置完成，请先填写并保存 API Key 后再生成角色预览"
            : "本地生图引擎尚未就绪，请先前往设置完成配置后再生成角色预览",
          "去配置",
          () => {
            $("#open-engine-btn")?.click();
          }
        );
        return;
      }

      const mySeq = ++ccPreviewSeq;
      state.ccPendingName = `奶${raw}`;
      state.ccPendingTrait = trait;
      state.ccPreviewUrl = "";
      const base = getChar(state.ccBaseChar);
      $("#cc-preview-sheet").hidden = true;
      $("#cc-preview-placeholder").hidden = false;
      $("#cc-preview-summary").textContent = `正在生成 ${state.ccPendingName} 三视图预览，请稍候…`;
      $("#cc-back-btn").disabled = true;
      $("#cc-reroll-btn").disabled = true;
      $("#cc-confirm-save-btn").disabled = true;
      setCustomCharStep(2);
      try {
        const res = await apiJson("/api/custom-characters/preview", {
          method: "POST",
          body: JSON.stringify({
            name: raw,
            trait,
            baseCharId: state.ccBaseChar,
            channel: state.channel,
          }),
        });
        if (mySeq !== ccPreviewSeq) return;
        state.ccPreviewUrl = res.previewUrl;
        $("#cc-preview-sheet").src = safeAssetUrl(res.previewUrl);
        $("#cc-preview-sheet").hidden = false;
        $("#cc-preview-placeholder").hidden = true;
        $("#cc-preview-summary").textContent = `名称：${res.name} · 底座：${base.name} · 特征：${trait}`;
        $("#cc-confirm-save-btn").disabled = false;
      } catch (err) {
        if (mySeq !== ccPreviewSeq) return;
        $("#cc-preview-placeholder").hidden = true;
        $("#cc-preview-summary").textContent = `预览生成失败：${err.message}`;
        showToast(err.message);
      } finally {
        if (mySeq === ccPreviewSeq) {
          $("#cc-back-btn").disabled = false;
          $("#cc-reroll-btn").disabled = false;
        }
      }
    };

    $("#custom-char-step1").addEventListener("submit", (e) => {
      e.preventDefault();
      generateCustomPreview();
    });
    $("#cc-back-btn").addEventListener("click", () => {
      ccPreviewSeq += 1;
      setCustomCharStep(1);
    });
    $("#cc-reroll-btn").addEventListener("click", () => generateCustomPreview());

    $("#cc-confirm-save-btn").addEventListener("click", async () => {
      if (!state.ccPreviewUrl || isSavingCustomChar) return;
      isSavingCustomChar = true;
      $("#cc-confirm-save-btn").disabled = true;
      try {
        const newChar = await apiJson("/api/custom-characters/save", {
          method: "POST",
          body: JSON.stringify({
            name: state.ccPendingName,
            trait: state.ccPendingTrait,
            baseCharId: state.ccBaseChar,
            previewUrl: state.ccPreviewUrl,
          }),
        });
        characters.push(newChar);
        state.selectedCharIds = [newChar.id];
        state.genMode = "single";
        resetCustomCreator();
        renderAssetsView();
        renderCharacterSelectors();
        syncStudioUI();
        await closeDialogSmooth($("#custom-char-dialog"));
        switchView("studio");
        showToast(`已将“${newChar.name}”永久存入素材库`);
      } catch (err) {
        showToast(err.message);
      } finally {
        isSavingCustomChar = false;
        $("#cc-confirm-save-btn").disabled = !state.ccPreviewUrl;
      }
    });
  }

  // =========================================================================
  // Bootstrap from Real Backend
  // =========================================================================
  async function init() {
    setupDialogsAndPopovers();
    bindEvents();
    try {
      const boot = await apiJson("/api/bootstrap");
      const presets = boot.presets;
      characters = [...presets.variants, ...(boot.customCharacters || [])];
      styleWorlds = presets.styles;
      scenePresets = presets.scenes;
      actionPresets = presets.actions || [];
      aspectRatios = presets.aspect_ratios.map((r) => r.id);
      sessions = boot.sessions || [];
      serverSettings = boot.settings || {};
      environment = boot.environment || null;

      // Keep active channel strictly within valid channels (local_qwen / cloud_ref)
      const configuredChan = serverSettings.channel;
      const validChanSet = new Set(["local_qwen", "cloud_ref"]);
      const recChan = validChanSet.has(environment?.recommended_channel) ? environment.recommended_channel : "local_qwen";
      if (configuredChan && !validChanSet.has(configuredChan)) {
        state.channel = recChan;
      } else if (configuredChan === "local_qwen" && environment && !environment.local_ready && !serverSettings.onboarding_done) {
        state.channel = recChan;
      } else {
        state.channel = configuredChan || recChan;
      }
      state.speed = serverSettings.quality || "turbo";
      state.submitKey = serverSettings.submit_key || "enter";
      state.autoYieldBg = serverSettings.auto_yield_bg !== false;
      state.autoYieldLight = serverSettings.auto_yield_light !== false;

      $("#setting-keep-versions").checked = serverSettings.keep_versions !== false;
      if ($("#setting-prevent-sleep")) $("#setting-prevent-sleep").checked = serverSettings.prevent_sleep !== false;
      $("#setting-auto-yield-bg").checked = state.autoYieldBg;
      $("#setting-auto-yield-light").checked = state.autoYieldLight;
      $$("#setting-submit-key-seg .mini-seg-btn").forEach((x) => x.classList.toggle("active", x.dataset.submitKey === state.submitKey));
      $$("#setting-queue-seg .mini-seg-btn").forEach((x) => x.classList.toggle("active", x.dataset.queueMode === (serverSettings.queue_mode || "queue")));

      renderScenePresetsAndRatios();
      applyScheme(getCurrentScheme(), false);
      setStudioLayout(serverSettings.layout || "chat", false);
      syncEnvironmentUI(true);
      renderAssetsView();

      if (sessions.length > 0) {
        state.activeSessionId = sessions[0].id;
        loadSessionIntoState(sessions[0]);
      } else {
        renderCharacterSelectors();
        renderWorldSelectors();
        syncStudioUI();
      }
    } catch (err) {
      showToast(`初始化失败：${err.message}`);
    }
  }

  init();
})();
