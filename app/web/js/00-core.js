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
  let storageInfo = null;
  let storageHealth = { ok: true, readonlyFiles: [], corruptFiles: [] };
  let desktopCapabilities = { desktop: false, canSaveAs: false, canRevealWork: false, canRestart: false };

  const CHANNEL_LABELS = {
    local_qwen: { short: "本地模型", titlebar: "本地模型" },
    cloud_ref: { short: "云端接口", titlebar: "云端接口" },
  };

  const SETTINGS_META = {
    general: { title: "通用", desc: "配置默认界面布局、发送快捷键与应用行为。" },
    appearance: { title: "外观", desc: "切换深色、浅色或跟随系统主题。" },
    smart: { title: "生成协调", desc: "控制场景描述与预设光线之间的优先级。" },
    engine: { title: "生图引擎", desc: "统一管理本地模型与云端接口，生成前可随时切换。" },
    storage: { title: "存储与目录", desc: "管理作品库位置、本地模型目录与导出整理。" },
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
    bootReady: false,
    isLocalInstallRunning: false,
    isApplyingCaption: false,
    postCapPendingCloseAfterApply: false,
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
    scenePresetId: "free",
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
    dismissedUpdateTag: (() => {
      try { return localStorage.getItem("naiwa.dismissedUpdate") || ""; } catch (_) { return ""; }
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
    activeImageJobs: new Map(),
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
    vgenSeed: "",
    vgenWatermark: false,
    vgenShowAllRefs: false,
    vgenRefSearch: "",
    vgenDraftEpoch: 0,
    isSubmittingVideo: false,
    isClippingGif: false,
    activeClippingWorkIds: new Set(),
    activeTranscodeCount: 0,
    cancellingJobIds: new Set(),
    queuedJobIds: [],
    isSubmitting: false,
    jobStartedAt: 0,
    stageState: "idle",
    detailVideoStateKey: "",
    detailVideoStatus: "idle",
    conflictBySessionId: new Map(),
    errorBySessionId: new Map(),
    get lastConflictContext() {
      return getSessionConflict(this.activeSessionId);
    },
    set lastConflictContext(ctx) {
      const targetSid = (ctx && ctx.sessionId) ? ctx.sessionId : this.activeSessionId;
      setSessionConflict(targetSid, ctx);
    },
    get lastErrorDiagnostic() {
      return getSessionError(this.activeSessionId);
    },
    set lastErrorDiagnostic(err) {
      const targetSid = (err && err.sessionId) ? err.sessionId : this.activeSessionId;
      setSessionError(targetSid, err);
    },
    pendingUploadReturnToStudio: false,
    draftVersionSessionId: null,
    draftBySessionId: new Map(),
    lastCloudTestSig: "",
    lastVideoTestSig: "",
    lastCloudKeyResults: [],
    lastVideoKeyResults: [],
    lastFetchedCloudModels: [],
    lastFetchedVideoModels: [],
  };

  const CAPTION_MAX_USER_SPANS = 24;
  const CAPTION_MAX_PERSISTED_SPANS = 64;
  const TAB_INSTANCE_ID = `tab_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
  const SYNC_CHANNEL_NAME = "naiwa-studio-sync";
  const SYNC_STORAGE_KEY = "nawa-v2-sync-event";
  const TAB_SESSION_STORAGE_KEY = "nawa-v2-tab-session";
  const DEFAULT_API_TIMEOUT_MS = 30000;
  let lastMultiStageSig = "";
  let lastWorksRenderSig = "";
  let lastTabSyncAt = Date.now();
  let pollTimer = null;
  let pollSeq = 0;
  let pollAbort = null;
  let pollFailCount = 0;
  const videoPollTimers = new Map();
  const videoPollAborts = new Map();
  const videoPollEpochs = new Map();
  const videoJobFailCounts = new Map();
  const videoJobStartedAts = new Map();
  const queuedJobRunIds = new Map();
  const queuedJobSessionIds = new Map();
  let wakeLockSentinel = null;
  let enhanceToken = 0;
  let ccPreviewSeq = 0;
  let ccPreviewAbort = null;
  let isSavingCustomChar = false;
  let isApplyingCaption = false;
  let isOnboardingRunning = false;
  const IME_POST_COMPOSITION_GUARD_MS = 60;
  let _imeComposing = false;
  let _imeLastCompositionEndAt = 0;
  let _imeLastTarget = null;
  let _imeGuardInitialized = false;

  function initImeConfirmGuard() {
    if (_imeGuardInitialized) return;
    _imeGuardInitialized = true;
    document.addEventListener("compositionstart", (e) => {
      _imeComposing = true;
      _imeLastTarget = e.target || null;
    }, true);
    document.addEventListener("compositionend", (e) => {
      _imeComposing = false;
      _imeLastCompositionEndAt = performance.now();
      _imeLastTarget = e.target || null;
    }, true);
    document.addEventListener("focusout", (e) => {
      if (_imeComposing && (!_imeLastTarget || e.target === _imeLastTarget)) {
        _imeComposing = false;
      }
    }, true);
    window.addEventListener("blur", () => {
      _imeComposing = false;
    });
  }

  function isImeConfirmGuardActive(event = null, targetEl = null) {
    if (event && (event.isComposing || event.keyCode === 229)) return true;
    if (_imeComposing) return true;
    if (_imeLastCompositionEndAt > 0) {
      const elapsed = performance.now() - _imeLastCompositionEndAt;
      if (elapsed >= 0 && elapsed <= IME_POST_COMPOSITION_GUARD_MS) {
        const refEl = targetEl || event?.target || document.activeElement;
        if (
          !_imeLastTarget ||
          !refEl ||
          refEl === _imeLastTarget ||
          (typeof refEl.contains === "function" && refEl.contains(_imeLastTarget))
        ) {
          return true;
        }
      }
    }
    return false;
  }

  let syncBroadcastChannel = null;
  let syncBroadcastSeq = 0;
  let isSyncQueueDraining = false;
  const syncEventQueue = [];
  const seenSyncKeys = new Set();
  const seenSyncOrder = [];
  const MAX_SEEN_SYNC_KEYS = 128;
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
        pushMapped(oldEnd + delta, e + delta, sp);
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

  function safeAssetUrl(url, fallback = "assets/showcase/rainy_store_naiwa.png") {
    const clean = String(url || "").trim();
    if (!clean || /[\x00-\x1f\x7f\\]/.test(clean)) return fallback;
    const qIdx = clean.indexOf("?");
    const pathPart = qIdx >= 0 ? clean.slice(0, qIdx) : clean;
    const queryPart = qIdx >= 0 ? clean.slice(qIdx + 1) : "";
    if (qIdx >= 0 && (!queryPart || !/^[a-zA-Z0-9_=&.-]+$/.test(queryPart))) {
      return fallback;
    }
    if (
      !/^(assets|data)\/(?:[\p{L}\p{N}\p{M}_./() #\[\]+&@~,·（）【】、！《》—–;=+-]|%[0-9a-fA-F]{2})+$/u.test(pathPart) ||
      pathPart.includes("..") ||
      pathPart.includes("//") ||
      /%(?:2e|2f|5c|00|3a|22|27|3c|3e|60)/i.test(pathPart)
    ) {
      return fallback;
    }
    const rawSegs = pathPart.split("/");
    if (rawSegs.length < 2 || (rawSegs[0] !== "assets" && rawSegs[0] !== "data")) {
      return fallback;
    }
    const safeSegs = [rawSegs[0]];
    for (let idx = 1; idx < rawSegs.length; idx += 1) {
      const seg = rawSegs[idx];
      if (!seg || seg === "." || seg === "..") return fallback;
      let decoded = seg;
      try {
        decoded = decodeURIComponent(decoded);
        for (let round = 0; round < 3 && /%[0-9a-fA-F]{2}/.test(decoded); round += 1) {
          if (/%(?:2e|2f|5c|00|3a|22|27|3c|3e|60)/i.test(decoded)) {
            return fallback;
          }
          const next = decodeURIComponent(decoded);
          if (next === decoded) break;
          decoded = next;
        }
        if (/%[0-9a-fA-F]{2}/.test(decoded)) {
          return fallback;
        }
      } catch (_) {
        return fallback;
      }
      const trimmed = decoded.trim();
      if (
        !trimmed ||
        trimmed === "." ||
        trimmed === ".." ||
        decoded.includes("..") ||
        decoded.includes("/") ||
        decoded.includes("\\") ||
        /[:'"<>`\x00-\x1f\x7f]/.test(decoded)
      ) {
        return fallback;
      }
      safeSegs.push(seg.includes("#") ? seg.replace(/#/g, "%23") : seg);
    }
    const rebuilt = safeSegs.join("/");
    return qIdx >= 0 ? `${rebuilt}?${queryPart}` : rebuilt;
  }

  function safeVideoAssetUrl(url) {
    return safeAssetUrl(url, "");
  }

  function safeIconClass(icon, fallback = "ph-sparkle") {
    const clean = String(icon || "").trim();
    return /^ph-[a-z0-9-]+$/.test(clean) ? clean : fallback;
  }

  function safeHttpUrl(url) {
    const clean = String(url || "").trim();
    if (!clean) return "";
    try {
      const parsed = new URL(clean);
      if (parsed.protocol === "https:" || parsed.protocol === "http:") {
        return parsed.href;
      }
    } catch (_) {}
    return "";
  }

  function safePreviewImageUrl(url, fallback = "") {
    const clean = String(url || "").trim();
    if (!clean) return fallback;
    if (/^data:image\/(png|jpeg|webp|gif);base64,[A-Za-z0-9+/=]+$/i.test(clean)) {
      return clean;
    }
    return safeAssetUrl(clean, fallback);
  }

  function formatElapsed(startMs) {
    if (!startMs) return "";
    const sec = Math.max(0, Math.floor((Date.now() - startMs) / 1000));
    const mm = String(Math.floor(sec / 60)).padStart(2, "0");
    const ss = String(sec % 60).padStart(2, "0");
    return ` · 已耗时 ${mm}:${ss}`;
  }

  function _createMergedTimeoutSignal(externalSignal, timeoutMs) {
    const ms = Number(timeoutMs);
    if (!Number.isFinite(ms) || ms <= 0) {
      return { signal: externalSignal || undefined, cleanup: () => {}, didTimeout: () => false };
    }
    const controller = new AbortController();
    let timedOut = false;
    let onExtAbort = null;
    const timer = setTimeout(() => {
      timedOut = true;
      try { controller.abort(new DOMException("timeout", "TimeoutError")); } catch (_) { controller.abort(); }
    }, ms);
    if (externalSignal) {
      if (externalSignal.aborted) {
        clearTimeout(timer);
        try { controller.abort(externalSignal.reason); } catch (_) { controller.abort(); }
      } else {
        onExtAbort = () => {
          clearTimeout(timer);
          try { controller.abort(externalSignal.reason); } catch (_) { controller.abort(); }
        };
        externalSignal.addEventListener("abort", onExtAbort, { once: true });
      }
    }
    return {
      signal: controller.signal,
      didTimeout: () => timedOut,
      cleanup: () => {
        clearTimeout(timer);
        if (externalSignal && onExtAbort) {
          try { externalSignal.removeEventListener("abort", onExtAbort); } catch (_) {}
        }
      },
    };
  }

  async function apiJson(url, options = {}) {
    const { timeoutMs = DEFAULT_API_TIMEOUT_MS, signal: externalSignal, headers, ...restOpts } = options || {};
    const merged = _createMergedTimeoutSignal(externalSignal, timeoutMs);
    const opts = {
      headers: { "Content-Type": "application/json", ...(headers || {}) },
      ...restOpts,
      signal: merged.signal,
    };
    try {
      const resp = await fetch(url, opts);
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        let fallbackMsg = `请求失败（HTTP ${resp.status}）`;
        if (resp.status === 507) fallbackMsg = "磁盘剩余空间不足，请清理空间或更换作品库目录后重试";
        else if (resp.status === 403) fallbackMsg = "当前目录或文件没有写入权限，请检查权限设置或更换目录";
        else if (resp.status === 409) fallbackMsg = "当前存在正在进行的任务冲突，请稍后再试";
        const err = new Error(data.error || fallbackMsg);
        err.status = resp.status;
        err.category = data.errorCategory || data.error_category || "";
        err.traceIds = data.traceIds || data.trace_ids || null;
        err.data = data;
        throw err;
      }
      return data;
    } catch (err) {
      if (merged.didTimeout()) {
        const timeoutErr = new Error("请求超时，请检查本地服务或网络连接后重试");
        timeoutErr.category = "timeout";
        timeoutErr.isTimeout = true;
        timeoutErr.traceIds = null;
        throw timeoutErr;
      }
      throw err;
    } finally {
      merged.cleanup();
    }
  }

  function ensureBootReady() {
    if (state.bootReady) return true;
    showToast("正在初始化工作台，请稍候…");
    return false;
  }

  function hasAnyLongRunningTask() {
    if (state.isLocalInstallRunning) return true;
    if (isJobRunningStatus(state.activeJob)) return true;
    if (state.activeImageJobs instanceof Map) {
      for (const ij of state.activeImageJobs.values()) {
        if (isJobRunningStatus(ij)) return true;
      }
    }
    if (state.queuedJobIds.length > 0) return true;
    if (state.activeVideoJobs instanceof Map) {
      for (const vj of state.activeVideoJobs.values()) {
        if (isJobRunningStatus(vj)) return true;
      }
    }
    if (state.activeTranscodeCount > 0) return true;
    return false;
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

  function releaseWakeLockIfIdle() {
    if (!hasAnyLongRunningTask()) {
      releaseWakeLock();
    }
  }

  function broadcastSyncEvent(type, payload = {}) {
    const msg = {
      type: String(type || ""),
      payload: payload && typeof payload === "object" ? payload : {},
      sender: TAB_INSTANCE_ID,
      seq: ++syncBroadcastSeq,
      ts: Date.now(),
    };
    try {
      if (!syncBroadcastChannel && typeof BroadcastChannel !== "undefined") {
        syncBroadcastChannel = new BroadcastChannel(SYNC_CHANNEL_NAME);
      }
      syncBroadcastChannel?.postMessage(msg);
    } catch (_) {}
    try {
      localStorage.setItem(SYNC_STORAGE_KEY, JSON.stringify(msg));
    } catch (_) {}
  }

  function _recordSyncKey(msg) {
    const key = `${msg.sender || ""}|${msg.ts || 0}|${msg.seq ?? ""}|${msg.type || ""}`;
    if (seenSyncKeys.has(key)) return false;
    seenSyncKeys.add(key);
    seenSyncOrder.push(key);
    while (seenSyncOrder.length > MAX_SEEN_SYNC_KEYS) {
      const old = seenSyncOrder.shift();
      seenSyncKeys.delete(old);
    }
    return true;
  }

  async function _processCrossTabSyncEvent(msg) {
    const t = msg.type;
    if (t === "scheme_changed" && msg.payload?.scheme) {
      if (typeof applyScheme === "function") applyScheme(msg.payload.scheme, false, { broadcast: false });
      return;
    }
    if (t === "works_deleted" && Array.isArray(msg.payload?.workIds)) {
      msg.payload.workIds.forEach((id) => state.deletedWorkIds.add(id));
    }
    if (t === "trash_changed" && Array.isArray(msg.payload?.restoredWorkIds)) {
      msg.payload.restoredWorkIds.forEach((id) => state.deletedWorkIds.delete(id));
    }
    if (t === "sessions_changed" || t === "works_deleted" || t === "trash_changed") {
      const resSess = await apiJson("/api/sessions", { timeoutMs: 15000 }).catch(() => null);
      if (resSess && Array.isArray(resSess.sessions)) {
        if (typeof pruneDeletedRunAndWorkState === "function") {
          pruneDeletedRunAndWorkState(msg.payload?.workIds || [], resSess.sessions);
        }
        mergeSessionsFromServer(resSess.sessions);
        if (sessions.length && !sessions.some((s) => s.id === state.activeSessionId)) {
          state.activeSessionId = sessions[0].id;
          if (typeof loadSessionIntoState === "function") loadSessionIntoState(sessions[0], { preserveDraft: false });
        }
        lastMultiStageSig = "";
        lastWorksRenderSig = "";
        if (typeof renderHistory === "function") renderHistory();
        if (typeof syncStudioUI === "function") syncStudioUI();
        if ($("#work-detail-dialog")?.open && typeof syncWorkDetailDialog === "function") syncWorkDetailDialog();
      }
      if (typeof refreshTrashPanelIfOpen === "function") {
        refreshTrashPanelIfOpen();
      } else if (t === "trash_changed" && typeof loadTrashItems === "function" && !$("#trash-panel")?.hidden) {
        loadTrashItems({ silent: true });
      }
    }
    if (t === "settings_changed") {
      const [freshSettings, freshEnv] = await Promise.all([
        apiJson("/api/settings", { timeoutMs: 15000 }).catch(() => null),
        apiJson("/api/setup/inspect", { timeoutMs: 15000 }).catch(() => null),
      ]);
      // Evaluate per-section dirty states against the OLD baseline before overwriting serverSettings
      const dirtyLocal = typeof isSettingsDirty === "function" ? isSettingsDirty("local") : false;
      const dirtyCloud = typeof isSettingsDirty === "function" ? isSettingsDirty("cloud") : false;
      const dirtyVideo = typeof isSettingsDirty === "function" ? isSettingsDirty("video") : false;
      if (freshSettings) {
        if (typeof applyServerSettingsToUI === "function") {
          applyServerSettingsToUI(freshSettings, { broadcast: false });
        } else {
          serverSettings = freshSettings;
          if (freshSettings.color_scheme && typeof applyScheme === "function") {
            applyScheme(freshSettings.color_scheme, false, { broadcast: false });
          }
          if (freshSettings.channel && (freshSettings.channel === "local_qwen" || freshSettings.channel === "cloud_ref")) {
            state.channel = freshSettings.channel;
          }
        }
      }
      if (freshEnv) environment = freshEnv;
      if (typeof syncEnvironmentUI === "function") {
        syncEnvironmentUI({
          hydrateLocal: !dirtyLocal,
          hydrateCloud: !dirtyCloud,
          hydrateVideo: !dirtyVideo,
        });
      }
      if (typeof refreshStorageInfo === "function") {
        refreshStorageInfo({ silent: true });
      }
    }
    if (t === "recovery_changed" && typeof loadRecoveryJobs === "function") {
      loadRecoveryJobs({ silent: true });
    }
  }

  async function _drainCrossTabSyncQueue() {
    if (isSyncQueueDraining) return;
    isSyncQueueDraining = true;
    try {
      while (syncEventQueue.length > 0) {
        const msg = syncEventQueue.shift();
        try {
          await _processCrossTabSyncEvent(msg);
        } catch (_) {}
      }
    } finally {
      isSyncQueueDraining = false;
    }
  }

  function _handleCrossTabSync(msg) {
    if (!msg || typeof msg !== "object" || msg.sender === TAB_INSTANCE_ID) return;
    if (!_recordSyncKey(msg)) return;
    const t = msg.type;
    const existing = syncEventQueue.find((m) => m.type === t);
    if (existing) {
      if (t === "works_deleted") {
        const mergedIds = new Set([
          ...(Array.isArray(existing.payload?.workIds) ? existing.payload.workIds : []),
          ...(Array.isArray(msg.payload?.workIds) ? msg.payload.workIds : []),
        ]);
        existing.payload = { ...existing.payload, ...msg.payload, workIds: [...mergedIds] };
      } else if (t === "trash_changed") {
        const mergedRestored = new Set([
          ...(Array.isArray(existing.payload?.restoredWorkIds) ? existing.payload.restoredWorkIds : []),
          ...(Array.isArray(msg.payload?.restoredWorkIds) ? msg.payload.restoredWorkIds : []),
        ]);
        const nextPayload = { ...(existing.payload || {}), ...(msg.payload || {}) };
        if (mergedRestored.size > 0) nextPayload.restoredWorkIds = [...mergedRestored];
        existing.payload = nextPayload;
      } else {
        existing.payload = { ...(existing.payload || {}), ...(msg.payload || {}) };
      }
      existing.ts = msg.ts;
    } else {
      syncEventQueue.push({
        type: t,
        payload: msg.payload && typeof msg.payload === "object" ? { ...msg.payload } : {},
        sender: msg.sender,
        ts: msg.ts,
      });
    }
    if (!isSyncQueueDraining) _drainCrossTabSyncQueue();
  }

  let crossTabSyncInitialized = false;

  function initCrossTabSync() {
    if (crossTabSyncInitialized) return;
    crossTabSyncInitialized = true;
    if (typeof BroadcastChannel !== "undefined") {
      try {
        if (!syncBroadcastChannel) {
          syncBroadcastChannel = new BroadcastChannel(SYNC_CHANNEL_NAME);
        }
        syncBroadcastChannel.addEventListener("message", (ev) => { _handleCrossTabSync(ev.data); });
      } catch (_) {}
    }
    window.addEventListener("storage", (ev) => {
      if (ev.key === "nawa-v2-color-scheme") {
        if (typeof applyScheme === "function") applyScheme(ev.newValue || "light dark", false, { broadcast: false });
        return;
      }
      if (ev.key === SYNC_STORAGE_KEY && ev.newValue) {
        try { _handleCrossTabSync(JSON.parse(ev.newValue)); } catch (_) {}
      }
    });
    document.addEventListener("visibilitychange", async () => {
      if (document.visibilityState !== "visible") return;
      const now = Date.now();
      if (now - lastTabSyncAt < 3000) return;
      lastTabSyncAt = now;
      if (hasAnyLongRunningTask()) acquireWakeLockIfEnabled();
      const [resSess, freshSettings, freshEnv] = await Promise.all([
        apiJson("/api/sessions", { timeoutMs: 15000 }).catch(() => null),
        apiJson("/api/settings", { timeoutMs: 15000 }).catch(() => null),
        apiJson("/api/setup/inspect", { timeoutMs: 15000 }).catch(() => null),
      ]);
      if (resSess && Array.isArray(resSess.sessions)) {
        mergeSessionsFromServer(resSess.sessions);
        if (sessions.length && !sessions.some((s) => s.id === state.activeSessionId)) {
          state.activeSessionId = sessions[0].id;
          if (typeof loadSessionIntoState === "function") loadSessionIntoState(sessions[0], { preserveDraft: false });
        }
        lastMultiStageSig = "";
        if (typeof renderHistory === "function") renderHistory();
        if (typeof syncStudioUI === "function") syncStudioUI();
      }
      if (freshSettings || freshEnv) {
        // Evaluate per-section dirty states against the OLD baseline before overwriting serverSettings
        const dirtyLocal = typeof isSettingsDirty === "function" ? isSettingsDirty("local") : false;
        const dirtyCloud = typeof isSettingsDirty === "function" ? isSettingsDirty("cloud") : false;
        const dirtyVideo = typeof isSettingsDirty === "function" ? isSettingsDirty("video") : false;
        if (freshSettings) {
          if (typeof applyServerSettingsToUI === "function") {
            applyServerSettingsToUI(freshSettings, { broadcast: false });
          } else {
            serverSettings = freshSettings;
            if (freshSettings.color_scheme && typeof applyScheme === "function") {
              applyScheme(freshSettings.color_scheme, false, { broadcast: false });
            }
            if (freshSettings.channel && (freshSettings.channel === "local_qwen" || freshSettings.channel === "cloud_ref")) {
              state.channel = freshSettings.channel;
            }
          }
        }
        if (freshEnv) environment = freshEnv;
        if (typeof syncEnvironmentUI === "function") {
          syncEnvironmentUI({
            hydrateLocal: !dirtyLocal,
            hydrateCloud: !dirtyCloud,
            hydrateVideo: !dirtyVideo,
          });
        }
      }
    });
    window.addEventListener("beforeunload", (ev) => {
      saveTabSessionSnapshot();
      const hasSubmitting = state.isSubmitting || state.isSubmittingVideo || (state.activeVideoJobs instanceof Map && [...state.activeVideoJobs.values()].some((vj) => vj?.status === "submitting"));
      if (hasSubmitting || hasAnyLongRunningTask()) {
        ev.preventDefault();
        ev.returnValue = "当前仍有生成或处理任务正在进行中，确定离开吗？";
        return ev.returnValue;
      }
    });
  }

  function saveTabSessionSnapshot() {
    try {
      const pendingSet = new Set();
      if (isJobRunningStatus(state.activeJob) && state.activeJob?.id) {
        pendingSet.add(state.activeJob.id);
      }
      if (state.activeImageJobs instanceof Map) {
        for (const [jid, j] of state.activeImageJobs.entries()) {
          if (isJobRunningStatus(j) && jid) pendingSet.add(jid);
        }
      }
      if (state.activeVideoJobs instanceof Map) {
        for (const [jid, vj] of state.activeVideoJobs.entries()) {
          if (isJobRunningStatus(vj) && jid) pendingSet.add(jid);
        }
      }
      if (Array.isArray(state.queuedJobIds)) {
        state.queuedJobIds.forEach((jid) => { if (jid) pendingSet.add(jid); });
      }
      const snap = {
        activeSessionId: state.activeSessionId || null,
        pendingJobIds: [...pendingSet],
        autoPostCaption: state.autoPostCaption ? { ...state.autoPostCaption } : { style: "none", text: "", subText: "" },
        savedAt: Date.now(),
      };
      sessionStorage.setItem(TAB_SESSION_STORAGE_KEY, JSON.stringify(snap));
    } catch (_) {}
  }

  function loadTabSessionSnapshot() {
    try {
      const raw = sessionStorage.getItem(TAB_SESSION_STORAGE_KEY);
      if (!raw) return null;
      const obj = JSON.parse(raw);
      if (!obj || typeof obj !== "object") return null;
      return {
        activeSessionId: typeof obj.activeSessionId === "string" ? obj.activeSessionId : null,
        pendingJobIds: Array.isArray(obj.pendingJobIds) ? obj.pendingJobIds.filter((x) => typeof x === "string" && x) : [],
        autoPostCaption: (obj.autoPostCaption && typeof obj.autoPostCaption === "object")
          ? {
              style: normalizeCaptionStyleId(obj.autoPostCaption.style || "none"),
              text: String(obj.autoPostCaption.text || ""),
              subText: String(obj.autoPostCaption.subText || ""),
            }
          : null,
      };
    } catch (_) {
      return null;
    }
  }

  function getSessionConflict(sid) {
    const key = sid || state.activeSessionId || "__global__";
    return state.conflictBySessionId?.get(key) || null;
  }

  function setSessionConflict(sid, ctx) {
    const key = sid || state.activeSessionId || "__global__";
    if (!state.conflictBySessionId) state.conflictBySessionId = new Map();
    if (!ctx) state.conflictBySessionId.delete(key);
    else state.conflictBySessionId.set(key, ctx);
  }

  function getSessionError(sid) {
    const key = sid || state.activeSessionId || "__global__";
    return state.errorBySessionId?.get(key) || null;
  }

  function setSessionError(sid, err) {
    const key = sid || state.activeSessionId || "__global__";
    if (!state.errorBySessionId) state.errorBySessionId = new Map();
    if (!err) state.errorBySessionId.delete(key);
    else state.errorBySessionId.set(key, err);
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

  function getActiveImageJobForRun(runId) {
    if (!runId) return null;
    if (state.activeImageJobs instanceof Map) {
      for (const job of state.activeImageJobs.values()) {
        if (isJobRunningStatus(job) && !job.rerollWorkId && job.runId === runId) return job;
      }
    }
    if (isJobRunningStatus(state.activeJob) && !state.activeJob.rerollWorkId && state.activeJob.runId === runId) {
      return state.activeJob;
    }
    return null;
  }

  function getActiveRerollJobForWork(workId) {
    if (!workId) return null;
    if (state.activeImageJobs instanceof Map) {
      for (const job of state.activeImageJobs.values()) {
        if (isJobRunningStatus(job) && job.rerollWorkId === workId) return job;
      }
    }
    if (isJobRunningStatus(state.activeJob) && state.activeJob.rerollWorkId === workId) {
      return state.activeJob;
    }
    return null;
  }

  function getActiveRerollJobForRun(run) {
    if (!run || !Array.isArray(run.items) || !run.items.length) return null;
    const itemIds = new Set(run.items.map((it) => it?.id).filter(Boolean));
    if (state.activeImageJobs instanceof Map) {
      for (const job of state.activeImageJobs.values()) {
        if (isJobRunningStatus(job) && job.rerollWorkId && itemIds.has(job.rerollWorkId)) return job;
      }
    }
    if (isJobRunningStatus(state.activeJob) && state.activeJob.rerollWorkId && itemIds.has(state.activeJob.rerollWorkId)) {
      return state.activeJob;
    }
    return null;
  }

  function getWorkCharDisplayName(item) {
    if (!item) return "已删除角色";
    const ids = Array.isArray(item.charIds) && item.charIds.length ? item.charIds : (item.charId ? [item.charId] : []);
    if (!ids.length) return item.label || "大奶蛙";
    const names = ids.map((id) => {
      const found = characters.find((c) => c.id === id);
      if (found) return found.name;
      if (ids.length === 1 && item.label && !/^方案\s*#\d+$/.test(String(item.label).trim())) {
        return String(item.label).trim();
      }
      return String(id).startsWith("custom_") ? "已删除自创角色" : "已删除角色";
    });
    return names.join(" + ");
  }

  function getActiveVideoJobForRun(runId) {
    if (!runId) return null;
    if (state.activeVideoJobs instanceof Map) {
      for (const vj of state.activeVideoJobs.values()) {
        if (isJobRunningStatus(vj) && vj.runId === runId) return vj;
      }
    }
    return null;
  }

  function syncLegacyActiveVideoJob() {
    const curRunId = getActiveRun()?.id || null;
    let chosen = curRunId ? getActiveVideoJobForRun(curRunId) : null;
    if (!chosen && state.activeVideoJobs instanceof Map) {
      for (const vj of state.activeVideoJobs.values()) {
        if (isJobRunningStatus(vj)) {
          chosen = vj;
          break;
        }
      }
    }
    state.activeVideoJob = chosen || null;
    state.videoJobStartedAt = chosen ? (videoJobStartedAts.get(chosen.id) || 0) : 0;
  }

  function isVideoWork(item) {
    return Boolean(item && (item.mediaType === "video" || item.video));
  }

  function getWorkVideoUrl(item, preferOrig = false) {
    if (!item) return "";
    const raw = preferOrig ? item.video : (item.captionedVideo || item.video);
    return raw ? safeVideoAssetUrl(raw) : "";
  }

  function getWorkGifUrl(item, preferOrig = false) {
    if (!item) return "";
    const raw = preferOrig ? item.gif : (item.captionedGif || item.gif);
    return raw ? safeVideoAssetUrl(raw) : "";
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

  const WIN_RESERVED_STEMS = new Set([
    "con", "prn", "aux", "nul",
    "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
    "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
  ]);
  const VALID_CLIENT_NAMING_PRESETS = new Set(["id", "date_char_id", "date_char_style_title_id", "custom"]);

  function formatBytes(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n < 0) return "--";
    if (n < 1024) return `${Math.round(n)} B`;
    const units = ["KB", "MB", "GB", "TB"];
    let val = n / 1024;
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx += 1;
    }
    return `${val >= 100 ? val.toFixed(0) : val >= 10 ? val.toFixed(1) : val.toFixed(2)} ${units[idx]}`;
  }

  function _isWinReservedStemClient(stem) {
    const base = String(stem || "").split(".", 1)[0].replace(/[ .]+$/, "").toLowerCase();
    return WIN_RESERVED_STEMS.has(base);
  }

  function sanitizeFilenameStemClient(raw, maxLen = 64) {
    const limit = Math.max(1, Math.trunc(Number(maxLen) || 64));
    let s = String(raw || "");
    try { s = s.normalize("NFC"); } catch (_) {}
    // Strip ASCII control chars & Unicode Cf / BiDi control chars
    s = s.replace(/[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]/g, "");
    // Replace Windows illegal chars, URL delimiters (#?%) and whitespace with underscore
    s = s.replace(/[<>:"/\\|?*#?%\s]+/g, "_");
    s = s.replace(/_+/g, "_").replace(/^[ ._]+|[ ._]+$/g, "");
    if (!s) return "";
    if (_isWinReservedStemClient(s)) s = `naiwa_${s}`;
    if (s.length > limit) s = s.slice(0, limit).replace(/[ ._]+$/g, "");
    if (s && _isWinReservedStemClient(s)) {
      const prefix = "naiwa_";
      s = `${prefix}${s.slice(0, Math.max(1, limit - prefix.length))}`.replace(/[ ._]+$/g, "");
    }
    return s;
  }

  function buildTimestampedZipName(prefix = "naiwa-pack") {
    const d = new Date();
    const pad = (v) => String(v).padStart(2, "0");
    const ts = `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}-${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`;
    const safePrefix = sanitizeFilenameStemClient(prefix, 28) || "naiwa-pack";
    return `${safePrefix}-${ts}.zip`;
  }

  function _extractMediaExtension(urlStr, fallbackExt = "png") {
    const clean = String(urlStr || "").split(/[?#]/, 1)[0];
    const m = clean.match(/\.([a-zA-Z0-9]{2,5})$/);
    if (!m) return fallbackExt;
    const ext = m[1].toLowerCase();
    return /^(png|jpg|jpeg|webp|gif|mp4|webm)$/.test(ext) ? ext : fallbackExt;
  }

  function buildWorkExportFilenameClient(item, { ext = "png", variantSuffix = "" } = {}) {
    const cleanExt = String(ext || "png").replace(/[^a-z0-9]/gi, "").toLowerCase().slice(0, 10) || "png";
    const idClean = String(item?.id || "work").replace(/[^a-zA-Z0-9_-]/g, "");
    const idTail = sanitizeFilenameStemClient(idClean.length > 8 ? idClean.slice(-8) : idClean, 16) || "work";
    const suffix = variantSuffix === "-orig" || variantSuffix === "-cap" ? variantSuffix : "";

    const workCtx = typeof findWorkById === "function" && item?.id ? findWorkById(item.id) : null;
    const tsSec = Number(workCtx?.createdAt || item?.createdAt || 0);
    const dt = Number.isFinite(tsSec) && tsSec > 0 ? new Date(tsSec * 1000) : new Date();
    const pad = (v) => String(v).padStart(2, "0");
    const dateStr = `${dt.getFullYear()}${pad(dt.getMonth() + 1)}${pad(dt.getDate())}`;
    const timeStr = `${pad(dt.getHours())}${pad(dt.getMinutes())}${pad(dt.getSeconds())}`;
    const charName = workCtx?.charName || item?.charName || getWorkCharDisplayName(item);
    const styleName = workCtx?.worldName || "";
    const title = workCtx?.sess?.title || "";
    const caption = item?.captionConfig?.text || item?.captionText || "";

    const tokens = {
      date: sanitizeFilenameStemClient(dateStr, 16),
      time: sanitizeFilenameStemClient(timeStr, 16),
      char: sanitizeFilenameStemClient(charName, 16),
      style: sanitizeFilenameStemClient(styleName, 16),
      title: sanitizeFilenameStemClient(title, 24),
      caption: sanitizeFilenameStemClient(caption, 24),
      id: idTail,
    };

    const rawPreset = String(storageInfo?.namingPreset || "date_char_id");
    const preset = VALID_CLIENT_NAMING_PRESETS.has(rawPreset) ? rawPreset : "date_char_id";
    const customTpl = String(storageInfo?.customNamingTemplate || "").trim();

    let rawStem = "";
    if (preset === "id") {
      rawStem = `naiwa_${idTail}`;
    } else if (preset === "date_char_style_title_id") {
      rawStem = [tokens.date, tokens.char, tokens.style, tokens.title, tokens.id].filter(Boolean).join("_");
    } else if (preset === "custom" && customTpl) {
      rawStem = customTpl.replace(/\{([a-zA-Z0-9_]+)\}/g, (_, k) => {
        const key = String(k || "").toLowerCase();
        return Object.prototype.hasOwnProperty.call(tokens, key) ? tokens[key] : "";
      });
    } else {
      rawStem = [tokens.date, tokens.char, tokens.id].filter(Boolean).join("_");
    }

    const maxBase = Math.max(1, 64 - suffix.length);
    let stem = sanitizeFilenameStemClient(rawStem, maxBase);
    if (!stem) {
      stem = sanitizeFilenameStemClient(`naiwa_${idTail}`, maxBase) || "naiwa_work";
    }
    return `${stem}${suffix}.${cleanExt}`;
  }

  function getWorkDownloadInfo(item, { preferOrig = false, format = "auto" } = {}) {
    if (isVideoWork(item)) {
      if (format === "gif") {
        const gifHref = getWorkGifUrl(item, preferOrig);
        const hasCapGif = Boolean(item?.captionedGif);
        const ext = _extractMediaExtension(gifHref, "gif");
        const suffix = hasCapGif ? (preferOrig ? "-orig" : "-cap") : "";
        const gifLabel = hasCapGif && !preferOrig
          ? "下载带字 GIF"
          : (preferOrig ? "下载无字 GIF" : "下载 GIF");
        return {
          href: gifHref,
          filename: buildWorkExportFilenameClient(item, { ext, variantSuffix: suffix }),
          label: gifLabel,
        };
      }
      const vidHref = getWorkVideoUrl(item, preferOrig);
      const ext = _extractMediaExtension(vidHref, "mp4");
      const hasCapVid = Boolean(item?.captionedVideo);
      const suffix = hasCapVid ? (preferOrig ? "-orig" : "-cap") : "";
      return {
        href: vidHref,
        filename: buildWorkExportFilenameClient(item, { ext, variantSuffix: suffix }),
        label: hasCapVid && !preferOrig ? "下载带字 MP4" : "下载 MP4",
      };
    }
    const imgHref = preferOrig ? safeAssetUrl(item?.image) : getWorkDisplayUrl(item);
    const hasCapImg = Boolean(item?.captionedImage);
    const ext = _extractMediaExtension(imgHref, "png");
    const suffix = hasCapImg ? (preferOrig ? "-orig" : "-cap") : "";
    return {
      href: imgHref,
      filename: buildWorkExportFilenameClient(item, { ext, variantSuffix: suffix }),
      label: hasCapImg && !preferOrig ? "保存成图" : "下载原图",
    };
  }

  function getVideoProviderMeta(providerId) {
    const providers = videoModelsCatalog?.providers || [];
    const target = String(providerId || "").trim();
    if (!target) return null;
    return providers.find((p) => p.id === target) || null;
  }

  function getDefaultVideoProviderMeta() {
    const providers = videoModelsCatalog?.providers || [];
    return providers[0] || null;
  }

  function getVideoModelMeta(providerId, modelId) {
    const provider = getVideoProviderMeta(providerId);
    if (!provider) return null;
    const target = String(modelId || "").trim().toLowerCase();
    return (provider.models || []).find((m) => String(m.id || "").trim().toLowerCase() === target) || null;
  }

  function isDashScopePublicHost(urlStr) {
    try {
      const host = new URL(String(urlStr || "").trim()).hostname.replace(/\.+$/, "").toLowerCase();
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

  const GENERIC_RES_TO_WXH_CANDIDATES = {
    "480P": ["480x854", "854x480", "480x480"],
    "720P": ["720x1280", "1280x720", "720x720"],
    "1080P": ["1080x1920", "1920x1080", "1024x1024"],
    "2K": ["1920x1080", "1080x1920"],
    "4K": ["3840x2160", "2160x3840"],
  };

  function estimateVideoCostClient(providerId, modelId, durationSec, resolution, generateAudio = false) {
    const resKey = String(resolution || "").trim();
    const spec = getVideoModelMeta(providerId, modelId);
    const pricing = spec?.pricing || {};
    const currency = String(pricing.currency || "CNY").toUpperCase();
    const rawUsdRate = Number(videoModelsCatalog?.usd_to_cny);
    const usdToCny = Number.isFinite(rawUsdRate) && rawUsdRate > 0 ? rawUsdRate : 7.2;

    if (typeof durationSec === "boolean" || durationSec === null || durationSec === undefined || String(durationSec).trim() === "") {
      return { known: false, currency, estimatedAmount: null, estimatedCny: null, highCostWarning: false, note: "视频时长格式无效，需为大于或等于 1 的整数秒" };
    }
    const durF = Number(durationSec);
    if (!Number.isFinite(durF)) {
      return { known: false, currency, estimatedAmount: null, estimatedCny: null, highCostWarning: false, note: "视频时长格式无效，需为大于或等于 1 的整数秒" };
    }
    const dur = Math.trunc(durF);
    if (dur <= 0) {
      return { known: false, currency, estimatedAmount: null, estimatedCny: null, highCostWarning: false, note: "视频时长需大于或等于 1 秒" };
    }
    if (!spec || !spec.pricing) {
      return { known: false, currency: "CNY", estimatedAmount: null, estimatedCny: null, highCostWarning: dur >= 15, note: "自定义模型暂无法估算单价，请以平台控制台为准" };
    }
    if (Array.isArray(spec.allowed_durations) && spec.allowed_durations.length) {
      const validDurs = spec.allowed_durations.map((d) => Math.trunc(Number(d))).filter((d) => Number.isFinite(d) && d > 0);
      if (validDurs.length && !validDurs.includes(dur)) {
        return {
          known: false,
          currency,
          estimatedAmount: null,
          estimatedCny: null,
          highCostWarning: false,
          unsupportedCombo: true,
          note: `当前模型仅支持 [${validDurs.join(", ")}] 秒`,
        };
      }
    }
    if (spec.min_duration !== undefined && spec.min_duration !== null && dur < Number(spec.min_duration)) {
      return { known: false, currency, estimatedAmount: null, estimatedCny: null, highCostWarning: false, unsupportedCombo: true, note: `当前模型最短支持 ${Math.trunc(Number(spec.min_duration))} 秒` };
    }
    if (spec.max_duration !== undefined && spec.max_duration !== null && dur > Number(spec.max_duration)) {
      return { known: false, currency, estimatedAmount: null, estimatedCny: null, highCostWarning: false, unsupportedCombo: true, note: `当前模型最长仅支持 ${Math.trunc(Number(spec.max_duration))} 秒` };
    }
    const resCap = getModelMaxDurationForRes(spec, resKey);
    if (resCap !== null && dur > resCap) {
      return {
        known: false,
        currency,
        estimatedAmount: null,
        estimatedCny: null,
        highCostWarning: false,
        unsupportedCombo: true,
        note: `${resKey} 分辨率下最长仅支持 ${resCap} 秒`,
      };
    }

    const rates = pricing.rates || {};
    const resCandidates = [resKey];
    const resUp = resKey.toUpperCase();
    if (GENERIC_RES_TO_WXH_CANDIDATES[resUp]) {
      for (const alt of GENERIC_RES_TO_WXH_CANDIDATES[resUp]) {
        if (!resCandidates.includes(alt)) resCandidates.push(alt);
      }
    }

    let amount = null;
    if (String(pricing.unit || "sec").toLowerCase() === "clip") {
      for (const rc of resCandidates) {
        const key = `${rc}_${dur}`.toLowerCase();
        const matched = Object.entries(rates).find(([k, v]) => k.toLowerCase() === key && v !== null && v !== undefined);
        if (matched) {
          amount = Number(matched[1]);
          break;
        }
      }
    } else {
      const suffix = generateAudio ? "_audio" : "_silent";
      for (const rc of resCandidates) {
        const candidates = [`${rc}${suffix}`.toLowerCase(), rc.toLowerCase()];
        for (const cand of candidates) {
          const matched = Object.entries(rates).find(([k, v]) => k.toLowerCase() === cand && v !== null && v !== undefined);
          if (matched) {
            amount = Number(matched[1]) * dur;
            break;
          }
        }
        if (amount !== null) break;
      }
    }
    if (amount === null || !Number.isFinite(amount) || amount < 0) {
      return { known: false, currency, estimatedAmount: null, estimatedCny: null, highCostWarning: dur >= 15, note: pricing.note || "当前清晰度或时长暂无参考单价" };
    }
    const rawCny = currency === "USD" ? amount * usdToCny : amount;
    const _roundEven2 = (val) => {
      const scaled = val * 100;
      const fl = Math.floor(scaled);
      const diff = scaled - fl;
      if (Math.abs(diff - 0.5) < 1e-9) return (fl % 2 === 0 ? fl : fl + 1) / 100;
      return Math.round(scaled) / 100;
    };
    const estimatedCny = _roundEven2(rawCny);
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
    const supportsSub = isPrimary && Boolean(meta.supportsSubText);
    const rawText = String(layer?.text || "").trim().slice(0, isPrimary ? 160 : 120);
    const rawSub = supportsSub ? String(layer?.subText || "").trim().slice(0, 120) : "";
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
    const supportsSub = primaryActive && styleSupportsSubText(cfg.style);
    const hasRealMain = String(cfg.text || "").trim() !== "";
    const hasRealSub = supportsSub && String(cfg.subText || "").trim() !== "";
    const resolvedPrimary = primaryActive ? resolveEffectiveLayerText(cfg, true) : { text: "", subText: "" };
    const normStyle = primaryActive ? cfg.style : "none";
    const pDef = getCaptionStyleMeta(normStyle);
    const normCfg = {
      style: normStyle,
      text: resolvedPrimary.text,
      subText: supportsSub ? resolvedPrimary.subText : "",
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
      subTextSpans: (primaryActive && supportsSub && hasRealSub) ? trimSpansForPayload(cfg.subText, cfg.subTextSpans) : [],
      extraLayers: cleanExtras,
    };
    const sendText = normStyle === "none" ? "" : resolvedPrimary.text;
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
    const url = safeAssetUrl(imageUrl, "");
    if (!url) {
      showToast("图片地址无效，无法复制");
      return;
    }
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

  function ensureOptimisticRunInSession(job, { kind = "", focus = false } = {}) {
    if (!job || !job.sessionId || !job.runId || job.rerollWorkId || !isJobRunningStatus(job)) return null;
    const sess = sessions.find((s) => s.id === job.sessionId);
    if (!sess) return null;
    if (!Array.isArray(sess.runs)) sess.runs = [];
    let idx = sess.runs.findIndex((r) => r && r.id === job.runId);
    const prevIdx = Number.isInteger(sess.activeRunIndex)
      ? Math.max(0, Math.min(sess.activeRunIndex, Math.max(0, sess.runs.length - 1)))
      : 0;
    const prevRun = sess.runs[prevIdx] || null;
    const prevRunId = prevRun?.id || null;
    const fallbackRunId = prevRun?._optimistic
      ? (prevRun._fallbackActiveRunId || prevRun._prevActiveRunId || null)
      : prevRunId;
    if (idx < 0) {
      const inferredKind = kind || (job.jobType === "video" ? "video" : (Number(job.totalCount) > 1 ? "multi" : "single"));
      const createdSec = Number(job.createdAt) > 0 ? Math.floor(Number(job.createdAt)) : Math.floor(Date.now() / 1000);
      sess.runs.push({
        id: job.runId,
        kind: inferredKind,
        items: [],
        createdAt: createdSec,
        _optimistic: true,
        _optimisticAt: Date.now(),
        _prevActiveRunIndex: focus ? prevIdx : null,
        _prevActiveRunId: focus ? prevRunId : null,
        _fallbackActiveRunId: focus ? fallbackRunId : null,
      });
      idx = sess.runs.length - 1;
    }
    if (focus) {
      sess.activeRunIndex = idx;
    }
    return sess.runs[idx];
  }

  function cleanupOptimisticRunInSession(sessionId, runId) {
    if (!sessionId || !runId) return false;
    const sess = sessions.find((s) => s.id === sessionId);
    if (!sess || !Array.isArray(sess.runs)) return false;
    const idx = sess.runs.findIndex(
      (r) => r && r.id === runId && r._optimistic && (!Array.isArray(r.items) || r.items.length === 0)
    );
    if (idx < 0) return false;
    const removed = sess.runs[idx];
    const prevCurIdx = Number.isInteger(sess.activeRunIndex) ? sess.activeRunIndex : 0;
    sess.runs.splice(idx, 1);
    if (sess.runs.length === 0) {
      sess.activeRunIndex = 0;
    } else if (prevCurIdx === idx) {
      let nextIdx = -1;
      if (removed._prevActiveRunId) {
        nextIdx = sess.runs.findIndex((r) => r && r.id === removed._prevActiveRunId);
      }
      if (nextIdx < 0 && removed._fallbackActiveRunId) {
        nextIdx = sess.runs.findIndex((r) => r && r.id === removed._fallbackActiveRunId);
      }
      if (nextIdx < 0 && Number.isInteger(removed._prevActiveRunIndex)) {
        nextIdx = removed._prevActiveRunIndex;
      }
      if (nextIdx < 0) {
        nextIdx = idx - 1;
      }
      sess.activeRunIndex = Math.max(0, Math.min(nextIdx, sess.runs.length - 1));
    } else if (prevCurIdx > idx) {
      sess.activeRunIndex = Math.max(0, Math.min(prevCurIdx - 1, sess.runs.length - 1));
    } else {
      sess.activeRunIndex = Math.max(0, Math.min(prevCurIdx, sess.runs.length - 1));
    }
    return true;
  }

  /** Merge server sessions while preserving each session's currently viewed run ID in memory and healing missed terminal states. */
  function mergeSessionsFromServer(freshSessions, focusSessionId = null, focusRunId = null) {
    const prevRunIds = new Map();
    const prevRunItemCounts = new Map();
    const prevOptimisticRuns = new Map();
    sessions.forEach((s) => {
      const r = (s.runs || [])[s.activeRunIndex || 0];
      if (r?.id) prevRunIds.set(s.id, r.id);
      (s.runs || []).forEach((run) => {
        if (run?.id) {
          prevRunItemCounts.set(run.id, (run.items || []).length);
          if (run._optimistic) prevOptimisticRuns.set(run.id, run);
        }
      });
    });

    const activeTrackedBySess = new Map();
    const nowMs = Date.now();
    const collectActiveJob = (j, fallbackKind) => {
      if (!j || !j.sessionId || !j.runId || j.rerollWorkId || !isJobRunningStatus(j)) return;
      const optPrev = prevOptimisticRuns.get(j.runId);
      const isFresh = Boolean(
        (focusSessionId === j.sessionId && focusRunId === j.runId) ||
        (optPrev && nowMs - (optPrev._optimisticAt || 0) < 15000) ||
        (Number(j.createdAt) > 0 && nowMs - Math.round(Number(j.createdAt) * 1000) < 15000)
      );
      if (!isFresh) return;
      if (!activeTrackedBySess.has(j.sessionId)) activeTrackedBySess.set(j.sessionId, []);
      activeTrackedBySess.get(j.sessionId).push({
        id: j.runId,
        kind: optPrev?.kind || fallbackKind,
        createdAt: optPrev?.createdAt || (Number(j.createdAt) > 0 ? Math.floor(Number(j.createdAt)) : Math.floor(nowMs / 1000)),
        _optimistic: true,
        _optimisticAt: optPrev?._optimisticAt || nowMs,
        _prevActiveRunIndex: Number.isInteger(optPrev?._prevActiveRunIndex) ? optPrev._prevActiveRunIndex : null,
        _prevActiveRunId: optPrev?._prevActiveRunId || null,
        _fallbackActiveRunId: optPrev?._fallbackActiveRunId || null,
      });
    };
    if (state.activeVideoJobs instanceof Map) {
      for (const vj of state.activeVideoJobs.values()) collectActiveJob(vj, "video");
    }
    if (state.activeImageJobs instanceof Map) {
      for (const ij of state.activeImageJobs.values()) collectActiveJob(ij, Number(ij.totalCount) > 1 ? "multi" : "single");
    }

    sessions = (freshSessions || []).map((s) => {
      const runs = Array.isArray(s.runs) ? s.runs : (s.runs = []);
      const pendingOpt = activeTrackedBySess.get(s.id) || [];
      for (const opt of pendingOpt) {
        if (!runs.some((r) => r && r.id === opt.id)) {
          runs.push({
            id: opt.id,
            kind: opt.kind,
            items: [],
            createdAt: opt.createdAt,
            _optimistic: true,
            _optimisticAt: opt._optimisticAt,
            _prevActiveRunIndex: opt._prevActiveRunIndex,
            _prevActiveRunId: opt._prevActiveRunId,
            _fallbackActiveRunId: opt._fallbackActiveRunId,
          });
        }
      }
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

    // Self-healing historical backfill (CS-UX-20): if a tracked video job's run now has a new completed video item on server, drop awaiting state.
    if (state.activeVideoJobs instanceof Map && state.activeVideoJobs.size > 0) {
      let healed = false;
      for (const [jid, vj] of [...state.activeVideoJobs.entries()]) {
        if (!vj?.runId) continue;
        const targetRun = sessions.flatMap((s) => s.runs || []).find((r) => r.id === vj.runId);
        if (!targetRun) continue;
        const prevCount = prevRunItemCounts.get(vj.runId) || 0;
        const hasNewVideo = (targetRun.items || []).length > prevCount && (targetRun.items || []).some((it) => isVideoWork(it) && (!it.jobId || it.jobId === jid));
        if (hasNewVideo && vj.status !== "submitting") {
          state.activeVideoJobs.delete(jid);
          videoJobFailCounts.delete(jid);
          videoJobStartedAts.delete(jid);
          if (typeof stopSingleVideoPoll === "function") stopSingleVideoPoll(jid);
          healed = true;
        }
      }
      if (healed) {
        syncLegacyActiveVideoJob();
        releaseWakeLockIfIdle();
      }
    }

    // Prune stale selected work IDs against existing works
    const existingIds = new Set(getAllWorks().map((w) => w.id));
    for (const wid of [...state.worksSelectedIds]) {
      if (!existingIds.has(wid)) state.worksSelectedIds.delete(wid);
    }
    lastWorksRenderSig = "";
  }

  function pruneDeletedRunAndWorkState(removedWorkIds = [], freshSessions = null) {
    const rmSet = new Set((removedWorkIds || []).filter(Boolean));
    rmSet.forEach((id) => state.deletedWorkIds.add(id));
    const list = Array.isArray(freshSessions) ? freshSessions : sessions;
    const validSessionIds = new Set();
    const validRunIds = new Set();
    const validWorkIds = new Set();
    list.forEach((s) => {
      if (s?.id) validSessionIds.add(s.id);
      (s.runs || []).forEach((r) => {
        if (r?.id) validRunIds.add(r.id);
        (r.items || []).forEach((it) => { if (it?.id) validWorkIds.add(it.id); });
      });
    });

    const nowMs = Date.now();
    const prevOptimisticRuns = new Map();
    sessions.forEach((s) => {
      (s.runs || []).forEach((r) => {
        if (r?.id && r._optimistic) prevOptimisticRuns.set(r.id, r);
      });
    });
    const isFreshOptimisticJob = (job) => {
      if (!job || !job.runId || !job.sessionId || job.rerollWorkId || !isJobRunningStatus(job)) return false;
      if (!validSessionIds.has(job.sessionId)) return false;
      const opt = prevOptimisticRuns.get(job.runId);
      return Boolean(
        (opt && nowMs - (opt._optimisticAt || 0) < 15000) ||
        (Number(job.createdAt) > 0 && nowMs - Math.round(Number(job.createdAt) * 1000) < 15000)
      );
    };

    let activeChanged = false;
    if (state.activeImageJobs instanceof Map) {
      for (const [jid, imgJob] of [...state.activeImageJobs.entries()]) {
        const deadRun = imgJob?.runId && !validRunIds.has(imgJob.runId) && !isFreshOptimisticJob(imgJob);
        const deadReroll = imgJob?.rerollWorkId && (rmSet.has(imgJob.rerollWorkId) || !validWorkIds.has(imgJob.rerollWorkId));
        if (deadRun || deadReroll) {
          if (typeof _dropTrackedImageJob === "function") {
            _dropTrackedImageJob(jid);
          } else {
            state.activeImageJobs.delete(jid);
            state.cancellingJobIds?.delete(jid);
            if (typeof stopSingleImagePoll === "function") stopSingleImagePoll(jid);
            if (state.activeJob?.id === jid) {
              state.activeJob = null;
              state.jobStartedAt = 0;
            }
          }
          activeChanged = true;
        }
      }
    }
    if (state.activeJob) {
      const deadRun = state.activeJob.runId && !validRunIds.has(state.activeJob.runId) && !isFreshOptimisticJob(state.activeJob);
      const deadReroll = state.activeJob.rerollWorkId && (rmSet.has(state.activeJob.rerollWorkId) || !validWorkIds.has(state.activeJob.rerollWorkId));
      if (deadRun || deadReroll) {
        const deadId = state.activeJob.id;
        if (deadId && typeof _dropTrackedImageJob === "function") {
          _dropTrackedImageJob(deadId);
        } else {
          if (deadId && typeof stopSingleImagePoll === "function") stopSingleImagePoll(deadId);
          state.cancellingJobIds?.delete(deadId);
          state.activeJob = null;
          state.jobStartedAt = 0;
        }
        activeChanged = true;
      }
    }
    if (!state.activeJob && state.activeImageJobs instanceof Map && state.activeImageJobs.size > 0) {
      for (const remaining of state.activeImageJobs.values()) {
        if (isJobRunningStatus(remaining)) {
          state.activeJob = remaining;
          state.jobStartedAt = Number(remaining.createdAt) > 0 ? Math.round(Number(remaining.createdAt) * 1000) : Date.now();
          break;
        }
      }
    }
    if (Array.isArray(state.queuedJobIds) && state.queuedJobIds.length) {
      state.queuedJobIds = state.queuedJobIds.filter((jid) => {
        const rid = queuedJobRunIds.get(jid);
        const sid = queuedJobSessionIds.get(jid);
        if ((rid && !validRunIds.has(rid)) || (sid && !validSessionIds.has(sid))) {
          queuedJobRunIds.delete(jid);
          queuedJobSessionIds.delete(jid);
          return false;
        }
        return true;
      });
    }
    if (state.activeVideoJobs instanceof Map) {
      for (const [jid, vj] of [...state.activeVideoJobs.entries()]) {
        if (vj?.runId && !validRunIds.has(vj.runId) && !isFreshOptimisticJob(vj)) {
          state.activeVideoJobs.delete(jid);
          videoJobFailCounts.delete(jid);
          videoJobStartedAts.delete(jid);
          state.cancellingJobIds?.delete(jid);
          if (typeof stopSingleVideoPoll === "function") stopSingleVideoPoll(jid);
          activeChanged = true;
        }
      }
      syncLegacyActiveVideoJob();
    }
    if (state.postCapTargetId && (rmSet.has(state.postCapTargetId) || !validWorkIds.has(state.postCapTargetId))) {
      if (state.isApplyingCaption || (typeof isApplyingCaption !== "undefined" && Boolean(isApplyingCaption))) {
        state.postCapPendingCloseAfterApply = true;
      } else {
        state.postCapPendingCloseAfterApply = false;
        state.postCapTargetId = null;
        state.postCapBatchIds = [];
        state.postCapSelection = null;
        if ($("#post-caption-dialog")?.open && typeof closeDialogSmooth === "function") {
          closeDialogSmooth($("#post-caption-dialog"));
        }
      }
    } else if (Array.isArray(state.postCapBatchIds) && state.postCapBatchIds.length) {
      const prevLen = state.postCapBatchIds.length;
      state.postCapBatchIds = state.postCapBatchIds.filter((id) => !rmSet.has(id) && validWorkIds.has(id));
      if (state.postCapBatchIds.length !== prevLen && $("#post-caption-dialog")?.open && typeof syncCaptionBatchUI === "function") {
        syncCaptionBatchUI();
      }
    }
    if (Array.isArray(state.detailContextIds) && state.detailContextIds.length) {
      state.detailContextIds = state.detailContextIds.filter((id) => !rmSet.has(id) && validWorkIds.has(id));
    }
    if (state.activeDetailWorkId && (rmSet.has(state.activeDetailWorkId) || !validWorkIds.has(state.activeDetailWorkId))) {
      state.activeDetailWorkId = null;
      if ($("#work-detail-dialog")?.open && typeof closeDialogSmooth === "function") {
        closeDialogSmooth($("#work-detail-dialog"));
      }
    }
    if (activeChanged) {
      releaseWakeLockIfIdle();
      if (state.queuedJobIds.length > 0) {
        if (typeof _advanceLocalQueueImmediately === "function") {
          _advanceLocalQueueImmediately();
        } else if (typeof startPollingJob === "function") {
          const hasRunningLocal =
            state.activeImageJobs instanceof Map &&
            [...state.activeImageJobs.values()].some((j) => j && j.channel !== "cloud_ref" && isJobRunningStatus(j));
          if (!hasRunningLocal) {
            const nextJobId = state.queuedJobIds.shift();
            const nextRunId = queuedJobRunIds.get(nextJobId) || null;
            const nextSessionId = queuedJobSessionIds.get(nextJobId) || null;
            queuedJobRunIds.delete(nextJobId);
            queuedJobSessionIds.delete(nextJobId);
            const placeholder = {
              id: nextJobId,
              runId: nextRunId,
              sessionId: nextSessionId,
              channel: "local_qwen",
              status: "queued",
              stageText: "即将开始生成…",
              totalCount: 1,
              completedCount: 0,
              stepCurrent: 0,
              stepTotal: 100,
            };
            if (typeof trackImageJob === "function") {
              trackImageJob(placeholder, Date.now());
            } else {
              if (state.activeImageJobs instanceof Map) state.activeImageJobs.set(nextJobId, placeholder);
              state.activeJob = placeholder;
              state.jobStartedAt = Date.now();
            }
            if (typeof saveTabSessionSnapshot === "function") saveTabSessionSnapshot();
            startPollingJob(nextJobId, { fromQueue: true });
          }
        }
      }
    }
  }

  function _saveSessionDraftSnapshot(sessionId) {
    if (!sessionId || !state.draftBySessionId) return;
    const isDraftRun = state.draftVersionSessionId === sessionId;
    state.draftBySessionId.set(sessionId, {
      isDraftRun,
      creationType: state.creationType,
      selectedCharIds: Array.isArray(state.selectedCharIds) ? [...state.selectedCharIds] : ["naiwa"],
      genMode: state.genMode,
      genCount: state.genCount,
      styleMode: state.styleMode,
      worldId: state.worldId,
      customStyleText: state.customStyleText,
      styleRefUrl: state.styleRefUrl,
      styleRefName: state.styleRefName,
      sceneDraftText: state.sceneDraftText,
      stickerDraftText: state.stickerDraftText,
      sceneRatio: state.sceneRatio,
      stickerRatio: state.stickerRatio,
      sceneText: $("#scene-input")?.value ?? "",
      ratio: state.ratio,
      scenePresetId: state.scenePresetId,
      actionPresetId: state.actionPresetId,
      outfitPresetId: state.outfitPresetId,
      autoPostCaption: { ...state.autoPostCaption },
    });
  }

  function _restoreSessionDraftSnapshot(sessionId, { restoreDraftRun = false } = {}) {
    if (!sessionId || !state.draftBySessionId) return false;
    const snap = state.draftBySessionId.get(sessionId);
    if (!snap) return false;
    if (restoreDraftRun && !snap.isDraftRun) return false;
    const validCharIds = (snap.selectedCharIds || []).filter((id) => characters.some((c) => c.id === id));
    state.selectedCharIds = validCharIds.length ? [...validCharIds] : [characters[0]?.id || "naiwa"];
    let nextMode = snap.genMode || (state.selectedCharIds.length >= 2 ? "batch" : "single");
    if (state.selectedCharIds.length < 2 && nextMode !== "single") nextMode = "single";
    if (nextMode === "single" && state.selectedCharIds.length > 1) state.selectedCharIds = [state.selectedCharIds[0]];
    state.genMode = nextMode;
    state.genCount = Number(snap.genCount) || 1;
    state.styleMode = snap.styleMode || "world";
    state.worldId = snap.worldId || "amber_noir_film";
    state.customStyleText = snap.customStyleText || "";
    state.styleRefUrl = snap.styleRefUrl || "";
    state.styleRefName = snap.styleRefName || (state.styleRefUrl ? (state.styleRefUrl.includes("azure_horizon") ? "晴空微风纯氛围板" : "已上传风格参考图") : "");
    state.creationType = snap.creationType === "sticker" ? "sticker" : "scene";
    state.sceneRatio = snap.sceneRatio || "3:4";
    state.stickerRatio = snap.stickerRatio || "1:1";
    state.ratio = snap.ratio || (state.creationType === "sticker" ? state.stickerRatio : state.sceneRatio);
    state.sceneDraftText = snap.sceneDraftText ?? "";
    state.stickerDraftText = snap.stickerDraftText ?? "";
    state.scenePresetId = state.creationType === "sticker" ? "free" : (snap.scenePresetId || "free");
    state.actionPresetId = snap.actionPresetId || "none";
    state.outfitPresetId = snap.outfitPresetId || "none";
    if (snap.autoPostCaption) {
      state.autoPostCaption = { ...snap.autoPostCaption };
    }
    const restoredText = snap.sceneText ?? (state.creationType === "sticker" ? state.stickerDraftText : state.sceneDraftText);
    if ($("#scene-input")) $("#scene-input").value = restoredText;
    if ($("#wb-scene-input")) $("#wb-scene-input").value = restoredText;
    if ($("#custom-style-input")) $("#custom-style-input").value = state.customStyleText;
    if ($("#wb-custom-style-input")) $("#wb-custom-style-input").value = state.customStyleText;
    if ($("#popover-custom-style")) $("#popover-custom-style").value = state.customStyleText;
    if (restoreDraftRun) state.draftVersionSessionId = sessionId;
    if (typeof renderCharacterSelectors === "function") renderCharacterSelectors();
    if (typeof renderWorldSelectors === "function") renderWorldSelectors();
    if (typeof syncStudioUI === "function") syncStudioUI();
    return true;
  }

  function switchRunInActiveSession(newIdx) {
    const sess = getActiveSession();
    if (!sess || !sess.runs?.length) return;
    if (state.draftVersionSessionId === sess.id) {
      const curTxt = String($("#scene-input")?.value || "").trim();
      _saveSessionDraftSnapshot(sess.id);
      if (curTxt) {
        showToast("已暂存未发送的新版本草稿，点左侧「+」可继续编辑");
      }
    }
    state.draftVersionSessionId = null;
    if (typeof bumpEnhanceToken === "function") {
      bumpEnhanceToken();
    } else if (typeof enhanceToken === "number") {
      enhanceToken += 1;
      if ($("#enhance-btn")) $("#enhance-btn").disabled = false;
      if ($("#wb-enhance-btn")) $("#wb-enhance-btn").disabled = false;
    }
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
    saveTabSessionSnapshot();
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
        const eff = (run.kind !== "video" && run.params) ? { ...sess, ...run.params } : sess;
        items.forEach((item) => {
          const isVid = isVideoWork(item);
          const effectiveKind = isVid ? "video" : (isBatch ? rawKind : "single");
          const charName = getWorkCharDisplayName(item);
          const world = getWorld(eff.worldId);
          const worldName =
            eff.creationType === "sticker"
              ? "纯白表情包"
              : eff.styleMode === "world"
                ? world.name
                : eff.styleMode === "custom"
                  ? (eff.customStyleText ? `自定义：${eff.customStyleText.slice(0, 12)}` : "自定义风格")
                  : "风格参考图";
          list.push({
            id: item.id,
            item,
            run,
            runIdx: rIdx,
            sess,
            effectiveParams: eff,
            creationType: eff.creationType || "scene",
            scene: eff.scene || "",
            ratio: eff.ratio || sess.ratio || "",
            customStyleText: eff.customStyleText || "",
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

