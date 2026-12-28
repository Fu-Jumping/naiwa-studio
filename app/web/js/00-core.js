"use strict";

  // =========================================================================
  // Naiwa Studio V2 Production Frontend (Hardened Real Backend + Streaming UX)
  // =========================================================================

  let characters = [];
  let styleWorlds = [];
  let scenePresets = [];
  let actionPresets = [];
  let outfitPresets = [];
  let outfitCategories = [];
  let creationTypes = [];
  let aspectRatios = ["1:1", "3:4", "4:3", "2:3", "3:2", "9:16", "16:9", "21:9"];
  let imageModelsCatalog = null;
  let videoModelsCatalog = null;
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
    smart: { title: "生成协调", desc: "控制场景描述与预设光线之间的优先级。" },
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
    outfitPresetId: "none",
    creationType: "scene",
    sceneRatio: "3:4",
    stickerRatio: "1:1",
    sceneDraftText: "",
    stickerDraftText: "",
    ratio: "3:4",
    channel: "local_qwen",
    speed: "turbo",
    composerDeckCollapsed: (() => {
      try { return localStorage.getItem("nawa-v2-composer-deck-collapsed") === "true"; } catch (_) { return false; }
    })(),
    composerInputExpanded: false,
    submitKey: "enter",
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
    activeVideoJob: null,
    activeVideoJobs: new Map(),
    videoJobStartedAt: 0,
    detailMediaMode: "mp4",
    vgenSourceWorkId: null,
    vgenMode: "i2v",
    vgenMotionPresetId: "gentle_blink",
    vgenProvider: "dashscope_wan",
    vgenModel: "wan2.6-i2v-flash",
    vgenDurationSec: 5,
    vgenAutoGifTouched: false,
    isSubmittingVideo: false,
    isClippingGif: false,
    queuedJobIds: [],
    isSubmitting: false,
    jobStartedAt: 0,
    lastConflictContext: null,
    lastErrorDiagnostic: null,
    pendingUploadReturnToStudio: false,
    draftVersionSessionId: null,
  };

  const CAPTION_MAX_USER_SPANS = 24;
  const CAPTION_MAX_PERSISTED_SPANS = 64;
  let lastMultiStageSig = "";
  let pollTimer = null;
  let pollSeq = 0;
  let pollAbort = null;
  let pollFailCount = 0;
  let videoPollTimer = null;
  let videoPollSeq = 0;
  let videoPollAbort = null;
  let videoPollFailCount = 0;
  const videoJobFailCounts = new Map();
  const videoJobStartedAts = new Map();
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
    if (state.draftVersionSessionId && state.draftVersionSessionId === s.id) {
      return { id: "draft", kind: "single", items: [] };
    }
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

  function isJobRunningStatus(job) {
    return Boolean(job && job.status !== "completed" && job.status !== "failed" && job.status !== "cancelled");
  }

  function getActiveVideoJobForRun(runId) {
    if (!runId) return null;
    if (state.activeVideoJobs instanceof Map) {
      for (const vj of state.activeVideoJobs.values()) {
        if (isJobRunningStatus(vj) && vj.runId === runId) return vj;
      }
    }
    if (isJobRunningStatus(state.activeVideoJob) && state.activeVideoJob.runId === runId) {
      return state.activeVideoJob;
    }
    return null;
  }

  function syncLegacyActiveVideoJob() {
    const curRunId = getActiveRun()?.id || null;
    let chosen = curRunId ? getActiveVideoJobForRun(curRunId) : null;
    if (!chosen && state.activeVideoJobs instanceof Map) {
      for (const vj of state.activeVideoJobs.values()) {
        if (isJobRunningStatus(vj)) chosen = vj;
      }
    }
    state.activeVideoJob = chosen || null;
    state.videoJobStartedAt = chosen ? (videoJobStartedAts.get(chosen.id) || Date.now()) : 0;
  }

  function isVideoWork(item) {
    return Boolean(item && (item.mediaType === "video" || item.video));
  }

  function getWorkVideoUrl(item, preferOrig = false) {
    if (!item) return "";
    const raw = preferOrig ? item.video : (item.captionedVideo || item.video);
    return raw ? safeAssetUrl(raw) : "";
  }

  function getWorkGifUrl(item, preferOrig = false) {
    if (!item) return "";
    const raw = preferOrig ? item.gif : (item.captionedGif || item.gif);
    return raw ? safeAssetUrl(raw) : "";
  }

  const VIDEO_PLACEHOLDER_POSTER =
    "data:image/svg+xml," +
    encodeURIComponent(
      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 240"><rect width="320" height="240" fill="#181c24"/><polygon points="136,88 136,152 194,120" fill="#94a3b8"/></svg>'
    );

  function getWorkDisplayUrl(item) {
    const raw = item?.captionedImage || item?.image || item?.poster || "";
    if (String(raw).trim()) return safeAssetUrl(raw);
    if (isVideoWork(item)) return VIDEO_PLACEHOLDER_POSTER;
    return safeAssetUrl("assets/showcase/rainy_store_naiwa.png");
  }

  function getWorkDownloadInfo(item, { preferOrig = false, format = "auto" } = {}) {
    const idTail = String(item?.id || "work").replace(/[^a-zA-Z0-9_-]/g, "").slice(-10) || "work";
    if (isVideoWork(item)) {
      if (format === "gif") {
        const gifHref = getWorkGifUrl(item, preferOrig);
        const gifLabel = Boolean(item?.captionedGif) && !preferOrig
          ? "下载带字 GIF"
          : (preferOrig ? "下载无字 GIF" : "下载 GIF");
        return { href: gifHref, filename: `naiwa-${idTail}.gif`, label: gifLabel };
      }
      const vidHref = getWorkVideoUrl(item, preferOrig);
      const extMatch = vidHref.match(/\.(mp4|webm)(?:\?|$)/i);
      const ext = extMatch ? extMatch[1].toLowerCase() : "mp4";
      const hasCap = Boolean(item?.captionedVideo);
      return {
        href: vidHref,
        filename: `naiwa-${idTail}.${ext}`,
        label: hasCap && !preferOrig ? "下载带字 MP4" : "下载 MP4",
      };
    }
    const imgHref = preferOrig ? safeAssetUrl(item?.image) : getWorkDisplayUrl(item);
    const hasCap = Boolean(item?.captionedImage);
    return {
      href: imgHref,
      filename: `naiwa-${idTail}.png`,
      label: hasCap && !preferOrig ? "保存成图" : "下载原图",
    };
  }

  function getVideoProviderMeta(providerId) {
    const providers = videoModelsCatalog?.providers || [];
    return providers.find((p) => p.id === providerId) || providers[0] || null;
  }

  function getVideoModelMeta(providerId, modelId) {
    const provider = getVideoProviderMeta(providerId);
    const target = String(modelId || "").trim().toLowerCase();
    return (provider?.models || []).find((m) => String(m.id || "").trim().toLowerCase() === target) || null;
  }

  function isDashScopePublicHost(urlStr) {
    try {
      const host = new URL(String(urlStr || "").trim()).hostname.toLowerCase();
      return host === "dashscope.aliyuncs.com" || host === "dashscope-intl.aliyuncs.com";
    } catch (_) {
      return false;
    }
  }

  function requiresWorkspaceDomain(providerId, modelId) {
    if (providerId !== "dashscope_wan") return false;
    const low = String(modelId || "").trim().toLowerCase();
    if (low.startsWith("happywan") || low.startsWith("wan3.0")) return true;
    return Boolean(getVideoModelMeta(providerId, modelId)?.requires_workspace_domain);
  }

  function getModelMaxDurationForRes(spec, resolution) {
    const map = spec?.max_duration_by_resolution;
    if (!map || typeof map !== "object") return null;
    const target = String(resolution || "").trim().toLowerCase();
    if (!target) return null;
    for (const [k, v] of Object.entries(map)) {
      if (String(k).trim().toLowerCase() === target) {
        const n = Number(v);
        if (Number.isFinite(n) && n > 0) return Math.floor(n);
      }
    }
    return null;
  }

  function estimateVideoCostClient(providerId, modelId, durationSec, resolution, generateAudio = false) {
    const dur = Math.max(1, Number(durationSec) || 1);
    const spec = getVideoModelMeta(providerId, modelId);
    const usdToCny = Number(videoModelsCatalog?.usd_to_cny || 7.2);
    if (!spec || !spec.pricing) {
      return { known: false, currency: "CNY", estimatedAmount: null, estimatedCny: null, highCostWarning: dur >= 15, note: "自定义模型暂无法估算单价，请以平台控制台为准" };
    }
    const resCap = getModelMaxDurationForRes(spec, resolution);
    if (resCap !== null && dur > resCap) {
      return {
        known: false,
        currency: String(spec.pricing.currency || "CNY").toUpperCase(),
        estimatedAmount: null,
        estimatedCny: null,
        highCostWarning: false,
        unsupportedCombo: true,
        note: `当前清晰度 ${resolution} 最高仅支持 ${resCap} 秒`,
      };
    }
    const pricing = spec.pricing;
    const currency = String(pricing.currency || "CNY").toUpperCase();
    const rates = pricing.rates || {};
    const resKey = String(resolution || "").trim();
    let amount = null;
    if (pricing.unit === "clip") {
      const key = `${resKey}_${dur}`.toLowerCase();
      const matched = Object.entries(rates).find(([k]) => k.toLowerCase() === key);
      if (matched) amount = Number(matched[1]);
    } else {
      const suffix = generateAudio ? "_audio" : "_silent";
      const candidates = [`${resKey}${suffix}`.toLowerCase(), resKey.toLowerCase()];
      for (const cand of candidates) {
        const matched = Object.entries(rates).find(([k]) => k.toLowerCase() === cand);
        if (matched) {
          amount = Number(matched[1]) * dur;
          break;
        }
      }
    }
    if (amount === null || !Number.isFinite(amount)) {
      return { known: false, currency, estimatedAmount: null, estimatedCny: null, highCostWarning: dur >= 15, note: pricing.note || "当前清晰度或时长暂无参考单价" };
    }
    const estimatedCny = Math.round((currency === "USD" ? amount * usdToCny : amount) * 100) / 100;
    return {
      known: true,
      currency,
      estimatedAmount: Math.round(amount * 10000) / 10000,
      estimatedCny,
      highCostWarning: estimatedCny >= 5.0 || dur >= 15,
      note: pricing.note || "",
    };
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
    if (item.captionedImage || item.captionedVideo) return true;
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
    state.draftVersionSessionId = null;
    const clamped = Math.max(0, Math.min(newIdx, sess.runs.length - 1));
    sess.activeRunIndex = clamped;
    const run = sess.runs[clamped];
    if (run && run.kind !== "video" && run.params && typeof applyComposerParams === "function") {
      applyComposerParams({ ...sess, ...run.params });
      renderCharacterSelectors();
      renderWorldSelectors();
    }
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
            sess.creationType === "sticker"
              ? "纯白表情包"
              : sess.styleMode === "world"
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

