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
    demo: { short: "演示模式", titlebar: "演示模式" },
  };

  const SETTINGS_META = {
    general: { title: "通用", desc: "配置默认界面布局、发送快捷键与应用行为。" },
    appearance: { title: "外观", desc: "切换深色、浅色或跟随系统主题。" },
    smart: { title: "生成协调", desc: "控制场景描述与纯白底、预设光线之间的优先级。" },
    engine: { title: "生图引擎", desc: "统一管理本地模型与云端接口，生成前可随时切换。" },
    storage: { title: "存储与向导", desc: "管理模型与数据目录，或重新运行初始化配置向导。" },
  };

  const VIEW_TITLES = { studio: "创作台", assets: "素材库", works: "作品库" };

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
    submitKey: "enter",
    autoYieldBg: true,
    autoYieldLight: true,
    inspectSheetCharId: null,
    inspectStyleId: null,
    postCapTargetId: null,
    postCapStyle: "none",
    postCapText: "",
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
    $$("[popovertarget]:not([popovertargetaction='hide'])").forEach((trigger) => {
      const pop = document.getElementById(trigger.getAttribute("popovertarget"));
      if (!pop || !pop.classList.contains("anchored-popover")) return;
      if (supportsAnchor && trigger.id) {
        const anchorName = `--anchor-${trigger.id}`;
        trigger.style.anchorName = anchorName;
        pop.style.positionAnchor = anchorName;
      } else {
        pop.addEventListener("toggle", (e) => {
          if (e.newState !== "open") return;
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
        });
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
    const style = item?.captionStyle || "none";
    const text = (item?.captionText || "").trim();
    if (style === "none" || !text) {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    el.hidden = false;
    el.dataset.style = style;
    el.textContent = text;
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
    $("#setting-gpu-status-text").textContent = environment.local_status_text || gpuText;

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
        const probs = needSdcppInstall
          ? (environment.sdcpp_low_ram_warning ? ["当前系统内存低于 16 GB，使用低显存兼容引擎时出图可能明显变慢"] : [])
          : (doc?.problems || []);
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
      scanEng.textContent = "尚未配置本地/云端（可直接体验演示模式）";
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
    if (channel === "demo") return true;
    if (!environment) return true;
    if (channel === "local_qwen") return Boolean(environment.local_ready);
    if (channel === "cloud_ref") return Boolean(environment.cloud_configured);
    return true;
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
      const dlBtn = $("#download-stage-btn");

      if (emptyPlaceholder) emptyPlaceholder.hidden = !isIdleEmpty;
      artworkFrame.hidden = isIdleEmpty;
      if (actionBar) actionBar.hidden = !item;

      if (item) {
        const displayUrl = getWorkDisplayUrl(item);
        artworkFrame.classList.remove("is-empty-stage");
        stageImg.src = displayUrl;
        stageImg.hidden = false;
        dlBtn.href = displayUrl;
        dlBtn.classList.remove("disabled");
        dlBtn.removeAttribute("aria-disabled");
        starBtn.disabled = false;
        capBtn.disabled = false;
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

    // Character attachment chip thumbnails
    const stack = $("#chip-char-thumbs");
    stack.textContent = "";
    chars.slice(0, 3).forEach((ch) => {
      const img = document.createElement("img");
      img.className = "chip-thumb";
      img.src = ch.thumb_path;
      img.alt = "";
      img.width = 20;
      img.height = 20;
      stack.appendChild(img);
    });

    const isBatchTarget = isBatchOutputActive();
    const isGroupTarget = isGroupOutputActive();
    if (state.genMode === "single" || chars.length === 1) {
      $("#chip-char-label").textContent = chars[0]?.name || "大奶蛙";
    } else {
      $("#chip-char-label").textContent =
        chars.length === 2 ? `${chars[0].name} + ${chars[1].name}` : `${chars[0].name} 等 ${chars.length} 位`;
    }

    const totalOut = isBatchTarget ? chars.length * state.genCount : state.genCount;
    let genText = "生成";
    if (isBatchTarget) genText = `生成套图 · ${totalOut} 张`;
    else if (isGroupTarget) genText = totalOut > 1 ? `生成 · ${chars.length} 人同框 × ${totalOut}` : `生成 · ${chars.length} 人同框`;
    else if (totalOut > 1) genText = `生成 · ${totalOut} 张`;
    $("#chat-gen-label").textContent = genText;
    $("#wb-gen-label").textContent = genText;

    $("#chat-count-label").textContent = isBatchTarget ? `每人 ${state.genCount} 张` : `${state.genCount} 张`;
    $("#wb-count-title").textContent = isBatchTarget ? "每角色张数" : "生成张数";
    $("#count-popover-title").textContent = isBatchTarget ? "每个角色生成张数" : "单次生成张数";
    $$("[data-gen-count]").forEach((b) => b.classList.toggle("active", Number(b.dataset.genCount) === state.genCount));

    $$("[data-gen-mode]").forEach((b) => b.classList.toggle("active", b.dataset.genMode === state.genMode));
    $("#wb-char-title").textContent = state.genMode === "single" ? "参考角色" : `参考角色（已选 ${chars.length} 位）`;
    $("#char-popover-title").textContent = state.genMode === "single" ? "选择角色" : `选择角色（已选 ${chars.length} 位）`;

    syncStyleModeControls();

    const styleScopedScenes = getStyleScopedScenes();
    const preset = styleScopedScenes.find((p) => p.id === state.scenePresetId) || styleScopedScenes[0];
    if (preset) {
      if (state.scenePresetId !== preset.id) state.scenePresetId = preset.id;
      const isCustomScene = preset.id === "free";
      $("#chip-scene-preset-label").textContent = isCustomScene ? "场景预设" : preset.label;
      $("#wb-scene-preset-label").textContent = preset.label;
      const iconCls = `ph ${preset.icon || "ph-pencil-simple"}`;
      $("#chip-scene-icon").className = iconCls;
      $("#wb-preset-icon").className = iconCls;
      $("#scene-preset-trigger").classList.toggle("active", !isCustomScene);
      $("#wb-scene-preset-trigger").classList.toggle("has-active", !isCustomScene);
      $$("[data-preset-id]").forEach((o) => o.classList.toggle("active", o.dataset.presetId === preset.id));
    }

    const action = actionPresets.find((a) => a.id === state.actionPresetId) || actionPresets[0];
    if (action) {
      const hasAction = action.id !== "none";
      $("#chip-action-label").textContent = hasAction ? action.label : "动作预设";
      $("#wb-action-label").textContent = action.label;
      const actCls = `ph ${action.icon || "ph-user"}`;
      $("#chip-action-icon").className = actCls;
      $("#wb-action-icon").className = actCls;
      $("#action-picker-trigger").classList.toggle("active", hasAction);
      $("#wb-action-preset-trigger").classList.toggle("has-active", hasAction);
      $$("[data-action-id]").forEach((o) => o.classList.toggle("active", o.dataset.actionId === action.id));
    }

    $("#solid-bg-switch").checked = state.solidBgRequested;
    $("#wb-solid-bg-switch").checked = state.solidBgRequested;
    $("#ratio-label").textContent = state.ratio;
    $("#wb-ratio-select").value = state.ratio;
    $$("#ratio-list .popover-option").forEach((o) => o.classList.toggle("active", o.dataset.ratio === state.ratio));

    if ($("#wb-scene-input").value !== $("#scene-input").value) {
      $("#wb-scene-input").value = $("#scene-input").value;
    }
    $$("[data-speed]").forEach((b) => b.classList.toggle("active", b.dataset.speed === state.speed));

    syncChannelUI();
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
      items: items.map((it) => [it.id, getWorkDisplayUrl(it), !!it.starred, it.label || "", it.captionStyle || "", it.captionText || ""]),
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
      const isRerollingThis = Boolean(runningJob?.rerollWorkId && runningJob.rerollWorkId === item.id);
      const card = document.createElement("article");
      card.className = `batch-item-card${idx === state.multiFocusIndex ? " focused" : ""}`;
      card.innerHTML = `
        <div class="batch-item-media${isRerollingThis ? " batch-card-rerolling" : ""}" data-focus-pick="${idx}" role="button" tabindex="0" aria-label="聚焦查看 ${escHtml(cardTitle)}">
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
            <button type="button" class="icon-btn icon-btn-sm" data-caption-item="${escHtml(item.id)}" title="后期配字" aria-label="配字 ${escHtml(cardTitle)}" ${isRerollingThis ? "disabled" : ""}>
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
      $("#chip-scene-preset-label").textContent = isFree ? "场景预设" : activePreset.label;
      $("#wb-scene-preset-label").textContent = activePreset.label;
      const iconCls = `ph ${activePreset.icon || "ph-pencil-simple"}`;
      $("#chip-scene-icon").className = iconCls;
      $("#wb-preset-icon").className = iconCls;
      $("#scene-preset-trigger").classList.toggle("active", !isFree);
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
        $("#ratio-popover").hidePopover?.();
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

    if (state.worksSearch.trim()) {
      const q = state.worksSearch.trim().toLowerCase();
      list = list.filter((w) =>
        `${w.sess.title} ${w.sess.scene} ${w.sess.customStyleText || ""} ${w.item.captionText || ""} ${w.charName} ${w.worldName}`
          .toLowerCase()
          .includes(q)
      );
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
      const card = document.createElement("article");
      card.className = `work-card${isSel ? " selected" : ""}`;
      card.innerHTML = `
        <div class="work-card-media" data-work-click="${escHtml(w.id)}" role="button" tabindex="0" aria-label="${state.worksBatchMode ? (isSel ? "取消勾选 " : "勾选 ") : "查看详情 "}${escHtml(w.charName)}">
          <img src="${escHtml(dispUrl)}" alt="${escHtml(w.sess.title)}" loading="lazy" />
          <div class="caption-overlay" data-work-cap="${escHtml(w.id)}" data-skip-if-rendered="true" hidden></div>
          ${state.worksBatchMode ? `<span class="work-select-badge" aria-hidden="true"><i class="ph ${isSel ? "ph-check" : "ph-square"}"></i></span>` : ""}
          ${w.batchLabel ? `<span class="work-batch-pill">${escHtml(w.batchLabel)}</span>` : ""}
        </div>
        <div class="work-card-body">
          <div class="work-card-meta">
            <strong>${escHtml(w.charName)} · ${escHtml(w.worldName)}</strong>
            <span>${escHtml(w.sess.ratio)} · ${escHtml(w.sess.title)}</span>
          </div>
          <div class="work-card-actions">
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

    const dispUrl = getWorkDisplayUrl(w.item);
    $("#work-detail-title").textContent = `${w.charName} · ${w.sess.title}`;
    $("#work-detail-img").src = dispUrl;
    $("#work-detail-caption").dataset.skipIfRendered = "true";
    applyCaptionOverlay($("#work-detail-caption"), w.item);
    $("#work-detail-star-btn").classList.toggle("starred", !!w.item.starred);
    $("#work-detail-download-btn").href = dispUrl;
    const sourceLabel =
      w.runKind === "batch"
        ? `套图批次（共 ${w.batchCount} 张）`
        : w.runKind === "multi"
          ? `单次多张（共 ${w.batchCount} 张）`
          : "单图创作";
    const extraMeta = [
      w.item.seed ? `<span>随机种子：<strong>${escHtml(w.item.seed)}</strong></span>` : "",
      w.item.elapsedSec ? `<span>耗时：<strong>${escHtml(w.item.elapsedSec)} 秒</strong></span>` : "",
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
    syncWorkDetailDialog();
  }

  // =========================================================================
  // Real Streaming Multi-Image Generation, Queuing & Race-Free Polling
  // =========================================================================
  async function runRealGeneration(extraOverrides = {}) {
    if (state.isSubmitting) return false;
    const targetChannel = extraOverrides.channel || state.channel;
    if (targetChannel === "local_qwen" && environment && !environment.local_ready) {
      showToast(
        environment.qil_found
          ? "已找到 qil.exe，但模型权重尚未安装完成，请先补齐后再生成"
          : "本机尚未配置本地千问引擎（qil.exe），可先切换演示模式或配置路径",
        "去配置",
        () => {
          $("#open-engine-btn")?.click();
        }
      );
      return false;
    }
    if (targetChannel === "cloud_ref" && environment && !environment.cloud_configured) {
      showToast("云端接口地址或 API Key 尚未填写保存", "去配置", () => {
        $("#open-engine-btn")?.click();
      });
      return false;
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

      if (hasRunning && !isReplaceMode) {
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
  // Post-Caption Modal (Real Server Pillow Burn-in)
  // =========================================================================
  function openPostCaptionFor(workId) {
    const w = findWorkById(workId);
    if (!w) return;
    state.postCapTargetId = workId;
    state.postCapStyle = w.item.captionStyle || "none";
    state.postCapText = w.item.captionText || "";
    $("#post-caption-img").src = safeAssetUrl(w.item.image);
    $("#post-caption-input").value = state.postCapText;
    syncPostCaptionModal();
    openDialogModal($("#post-caption-dialog"));
  }

  function syncPostCaptionModal() {
    const ov = $("#post-caption-overlay");
    $$("[data-post-cap]").forEach((b) => b.classList.toggle("active", b.dataset.postCap === state.postCapStyle));
    applyCaptionOverlay(ov, { captionStyle: state.postCapStyle, captionText: state.postCapText });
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
      if (dirPill) dirPill.title = "点击在资源管理器中打开本地数据目录";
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
    $("#setting-data-dir-pill")?.addEventListener("click", () => {
      const api = getDesktopApi();
      if (api) api.open_data_folder();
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

    $$("[data-gen-mode]").forEach((btn) => btn.addEventListener("click", () => setGenMode(btn.dataset.genMode)));
    $$("[data-gen-count]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.genCount = Number(btn.dataset.genCount) || 1;
        syncStudioUI();
        $("#count-popover").hidePopover?.();
      });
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
      $("#chip-scene-preset-label").textContent = "场景预设";
      $("#wb-scene-preset-label").textContent = "自由描述";
      $("#chip-scene-icon").className = "ph ph-pencil-simple";
      $("#wb-preset-icon").className = "ph ph-pencil-simple";
      $("#scene-preset-trigger").classList.remove("active");
      $("#wb-scene-preset-trigger").classList.remove("has-active");
      $$("[data-preset-id]").forEach((o) => o.classList.toggle("active", o.dataset.presetId === "free"));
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

    // Post-Caption Modal
    $$("[data-post-cap]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.postCapStyle = btn.dataset.postCap;
        if (state.postCapStyle !== "none" && !state.postCapText.trim()) {
          state.postCapText = state.postCapStyle === "redbar" ? "没空忧伤。" : "奶生如此，拿酒来";
          $("#post-caption-input").value = state.postCapText;
        }
        syncPostCaptionModal();
      });
    });
    $("#post-caption-input").addEventListener("input", (e) => {
      state.postCapText = e.target.value;
      if (state.postCapText.trim() && state.postCapStyle === "none") state.postCapStyle = "redbar";
      syncPostCaptionModal();
    });
    $("#apply-post-caption-btn").addEventListener("click", async () => {
      if (!state.postCapTargetId || isApplyingCaption) return;
      isApplyingCaption = true;
      $("#apply-post-caption-btn").disabled = true;
      const cleanTxt = state.postCapText.trim();
      const sendStyle = cleanTxt ? state.postCapStyle : "none";
      try {
        const updated = await apiJson(`/api/works/${encodeURIComponent(state.postCapTargetId)}/caption`, {
          method: "POST",
          body: JSON.stringify({ captionStyle: sendStyle, captionText: cleanTxt }),
        });
        const w = findWorkById(state.postCapTargetId);
        if (w) Object.assign(w.item, updated);
        lastMultiStageSig = "";
        renderHistory();
        syncStudioUI();
        if ($("#work-detail-dialog").open) syncWorkDetailDialog();
        await closeDialogSmooth($("#post-caption-dialog"));
        showToast(updated.captionedImage ? "已合成后期配字（下载即为带字成图）" : "已清除后期配字");
      } catch (err) {
        showToast(err.message);
      } finally {
        isApplyingCaption = false;
        $("#apply-post-caption-btn").disabled = false;
      }
    });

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
          showToast("未检测到可用本地引擎，可浏览指定路径、一键安装或改用云端接口 / 演示模式");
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

    // Onboarding Wizard (3 Honest Routes: Local / Cloud / Demo)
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
              : "demo";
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
      const selectedRoute = document.querySelector("[data-onboard-route].active")?.dataset.onboardRoute || "demo";
      $("#onboard-progress-box").hidden = false;
      $("#onboard-progress-text").textContent = "正在核验当前通道与硬件状态…";
      $("#onboard-progress-pct").textContent = "45%";
      $("#onboard-progress-fill").style.inlineSize = "45%";
      try {
        environment = await apiJson("/api/setup/test-engine", { method: "POST", body: "{}" });
        if (!$("#onboarding-dialog").open) return;
        syncEnvironmentUI(false);

        if (selectedRoute === "demo") {
          await persistSettingPatch({ onboarding_done: true, channel: "demo" });
          if (!$("#onboarding-dialog").open) return;
          setChannel("demo", false);
          $("#onboard-progress-text").textContent = "演示模式已就绪";
          $("#onboard-progress-pct").textContent = "100%";
          $("#onboard-progress-fill").style.inlineSize = "100%";
          await new Promise((r) => setTimeout(r, 180));
          if (!$("#onboarding-dialog").open) return;
          await closeDialogSmooth($("#onboarding-dialog"));
          showToast("已切换至【演示模式】，现在就可以直接创作体验");
          return;
        }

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
          await persistSettingPatch({ onboarding_done: true });
          if (!$("#onboarding-dialog").open) return;
          await closeDialogSmooth($("#onboarding-dialog"));
          openSettingsAt("engine");
          showToast(
            environment.qil_found
              ? "已找到 qil.exe，请点击「一键安装模型」补齐运行权重"
              : "尚未定位到 qil.exe，请浏览选择程序路径，或先切换云端接口 / 演示模式"
          );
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
        const demoTag = res.isDemoPlaceholder ? "（演示模式底座占位预览）" : "";
        $("#cc-preview-summary").textContent = `名称：${res.name} · 底座：${base.name} · 特征：${trait}${demoTag}`;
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

      // On fresh installs without a local engine, fall back to recommended_channel smoothly
      const configuredChan = serverSettings.channel;
      state.channel =
        configuredChan === "local_qwen" && environment && !environment.local_ready && !serverSettings.onboarding_done
          ? (environment.recommended_channel || "demo")
          : (configuredChan || environment?.recommended_channel || "demo");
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
