(() => {
  "use strict";

  // =========================================================================
  // Naiwa Studio V2 Production Frontend (Real Backend APIs + Streaming Multi-Gen)
  // =========================================================================

  let characters = [];
  let styleWorlds = [];
  let scenePresets = [];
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
    worksScope: "all",
    worksSearch: "",
    worksCharFilter: "all",
    worksTypeFilter: "all",
    worksSort: "newest",
    worksBatchMode: false,
    worksSelectedIds: new Set(),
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
    solidBgRequested: false,
    forceSolidBgOverride: false,
    forcePresetLightingOverride: false,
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
    // Active streaming job state
    activeJob: null,
    isSubmitting: false,
    jobStartedAt: 0,
  };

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

  function getChar(id) {
    return characters.find((c) => c.id === id) || characters[0];
  }

  function getWorld(id) {
    return styleWorlds.find((w) => w.id === id) || styleWorlds[0];
  }

  function getActiveSession() {
    return sessions.find((s) => s.id === state.activeSessionId) || sessions[0];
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
    return found.length ? found : [characters[0]];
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

  function setGenMode(mode) {
    state.genMode = mode;
    if (mode === "single") {
      state.selectedCharIds = [state.selectedCharIds[0] || characters[0].id];
    } else if (state.selectedCharIds.length < 2) {
      const second = characters.find((c) => !state.selectedCharIds.includes(c.id));
      if (second) state.selectedCharIds = [...state.selectedCharIds, second.id];
      showToast(mode === "batch" ? "已进入套图模式，点选更多角色可一次生成整套" : "已进入多人同框模式，点选角色共同入镜");
    }
    renderCharacterSelectors();
    syncStudioUI();
  }

  function getAllWorks() {
    const list = [];
    sessions.forEach((sess) => {
      (sess.runs || []).forEach((run, rIdx) => {
        const items = run.items || [];
        const runKind = run.kind || (items.length > 1 ? "batch" : "single");
        const isBatch = items.length > 1;
        items.forEach((item) => {
          const ids = Array.isArray(item.charIds) && item.charIds.length ? item.charIds : [item.charId];
          const charName = ids.map((id) => getChar(id).name).join(" + ");
          const world = getWorld(sess.worldId);
          list.push({
            id: item.id,
            item,
            run,
            runIdx: rIdx,
            sess,
            runKind,
            isBatch,
            batchLabel: runKind === "batch" ? "套图" : runKind === "multi" ? "多张" : "",
            batchCount: items.length,
            charName,
            worldName: sess.styleMode === "world" ? world.name : sess.styleMode === "custom" ? "自定义风格" : "风格参考图",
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
  // Toast & Dialog Helpers
  // =========================================================================
  let toastTimer = null;
  function showToast(msg, actionLabel, onAction) {
    const toast = $("#app-toast");
    if (!toast) return;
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
    }, 4200);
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
      return Promise.resolve();
    }
    return new Promise((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        dialog.removeEventListener("transitionend", onEnd);
        clearTimeout(fallback);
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

    $("#toast-close-btn")?.addEventListener("click", () => $("#app-toast")?.hidePopover?.());

    const supportsAnchor = CSS.supports("position-area", "block-start");
    $$("[popovertarget]").forEach((trigger) => {
      const pop = document.getElementById(trigger.getAttribute("popovertarget"));
      if (!pop) return;
      if (supportsAnchor) {
        const anchorName = `--anchor-${trigger.id}`;
        trigger.style.anchorName = anchorName;
        pop.style.positionAnchor = anchorName;
      } else {
        pop.addEventListener("beforetoggle", (e) => {
          if (e.newState !== "open") return;
          const r = trigger.getBoundingClientRect();
          const w = Math.min(350, window.innerWidth - 24);
          pop.style.position = "fixed";
          pop.style.left = `${Math.max(12, Math.min(r.left, window.innerWidth - w - 12))}px`;
          pop.style.top = `${Math.max(54, r.top - 300)}px`;
        });
      }
    });
  }

  function applyCaptionOverlay(el, item) {
    if (!el) return;
    // If real server-rendered captionedImage is already shown in the <img>, hide CSS overlay to avoid double text!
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

  // =========================================================================
  // Settings & Environment Sync
  // =========================================================================
  function persistSettingPatch(patch) {
    Object.assign(serverSettings, patch);
    apiJson("/api/settings", { method: "PUT", body: JSON.stringify(patch) }).catch(() => {});
  }

  function syncEnvironmentUI() {
    if (!environment) return;
    const gpu = environment.gpu || {};
    const disk = environment.disk || {};
    const gpuText = gpu.detected ? `${gpu.name} · ${gpu.vram_gb} GB 显存` : "未检测到独立 NVIDIA 显卡";
    $("#setting-gpu-status-text").textContent = environment.local_status_text || gpuText;
    $("#setting-local-badge").textContent = environment.local_ready ? "已连接" : "未检测到";
    $("#setting-local-badge").classList.toggle("ok", !!environment.local_ready);
    $("#setting-data-dir-pill").textContent = environment.data_dir || "_local/studio_data";

    $("#onboard-scan-gpu").textContent = gpuText;
    $("#onboard-scan-disk").textContent = `${disk.recommended_drive || "默认目录"}（剩余 ${disk.recommended_free_gb ?? "--"} GB）`;
    $("#onboard-scan-engine").textContent = environment.local_ready
      ? "已检测本地千问模型（免重复下载）"
      : environment.cloud_configured
        ? "已配置云端多图参考接口"
        : "未安装本地引擎（可先体验演示模式）";

    const cloudUrl = $("#cloud-url-input");
    const cloudModel = $("#cloud-model-input");
    const cloudKey = $("#cloud-key-input");
    const qilInput = $("#local-qil-path-input");
    if (cloudUrl && !cloudUrl.value) cloudUrl.value = serverSettings.cloud_api_base || "";
    if (cloudModel && !cloudModel.value) cloudModel.value = serverSettings.cloud_model || "gpt-image-1";
    if (cloudKey && serverSettings.cloud_api_key_set && !cloudKey.value) {
      cloudKey.placeholder = `已配置密钥（${serverSettings.cloud_api_key_masked}），留空则保持不变`;
    }
    if (qilInput && !qilInput.value) qilInput.value = serverSettings.local_qil_path || environment.qil_path || "";
  }

  function syncChannelUI() {
    const info = CHANNEL_LABELS[state.channel] || CHANNEL_LABELS.local_qwen;
    const tb = $("#engine-label");
    if (tb) tb.textContent = info.titlebar;
    $("#chat-channel-label").textContent = info.short;
    $("#wb-channel-select").value = state.channel;
    $$("#channel-list .popover-option").forEach((o) => o.classList.toggle("active", o.dataset.channel === state.channel));
    $$("[data-engine-choice]").forEach((c) => c.classList.toggle("active", c.dataset.engineChoice === state.channel));
  }

  // =========================================================================
  // Core UI Synchronization (Single + Streaming Multi-Image Stage!)
  // =========================================================================
  function syncStudioUI() {
    if (!characters.length || !styleWorlds.length) return;
    const chars = getSelectedChars();
    const world = getWorld(state.worldId);
    const run = getActiveRun();
    const activeJob = state.activeJob;
    const isJobActive = !!(
      activeJob &&
      activeJob.status !== "completed" &&
      activeJob.status !== "failed" &&
      activeJob.status !== "cancelled"
    );
    const isRunningThisRun = isJobActive && !activeJob.rerollWorkId && activeJob.runId === run.id;
    const isRerollingInRun = isJobActive && !!activeJob.rerollWorkId && run.items.some((it) => it.id === activeJob.rerollWorkId);

    const plannedTotal = isRunningThisRun ? activeJob.totalCount : run.items.length;
    const isMultiStage = plannedTotal > 1 || run.items.length > 1;

    $("#single-artwork-card").hidden = isMultiStage;
    $("#batch-artwork-stage").hidden = !isMultiStage;

    if (isMultiStage) {
      renderMultiStage(run, isRunningThisRun || isRerollingInRun ? activeJob : null);
    } else {
      const item = run.items[0];
      if (item) {
        const displayUrl = getWorkDisplayUrl(item);
        $("#stage-image").src = displayUrl;
        $("#download-stage-btn").href = displayUrl;
        $("#star-run-btn").classList.toggle("starred", !!item.starred);
        applyCaptionOverlay($("#caption-overlay"), item);
      }
      const singleOverlay = $("#gen-progress-overlay");
      if (isRunningThisRun || (activeJob && activeJob.rerollWorkId && run.items[0]?.id === activeJob.rerollWorkId)) {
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
      $("#chip-char-label").textContent = chars[0].name;
    } else {
      $("#chip-char-label").textContent =
        chars.length === 2 ? `${chars[0].name} + ${chars[1].name}` : `${chars[0].name} 等 ${chars.length} 位`;
    }

    // Dynamic Generate Button Label
    const totalOut = isBatchTarget ? chars.length * state.genCount : state.genCount;
    let genText = "生成";
    if (isBatchTarget) genText = `生成套图 · ${totalOut} 张`;
    else if (isGroupTarget) genText = totalOut > 1 ? `生成 · ${chars.length} 人同框 × ${totalOut}` : `生成 · ${chars.length} 人同框`;
    else if (totalOut > 1) genText = `生成 · ${totalOut} 张`;
    $("#chat-gen-label").textContent = genText;
    $("#wb-gen-label").textContent = genText;

    // Sync count selector (1 / 2 / 4)
    $("#chat-count-label").textContent = isBatchTarget ? `每人 ${state.genCount} 张` : `${state.genCount} 张`;
    $("#wb-count-title").textContent = isBatchTarget ? "每角色张数" : "生成张数";
    $("#count-popover-title").textContent = isBatchTarget ? "每个角色生成张数" : "单次生成张数";
    $$("[data-gen-count]").forEach((b) => b.classList.toggle("active", Number(b.dataset.genCount) === state.genCount));

    $$("[data-gen-mode]").forEach((b) => b.classList.toggle("active", b.dataset.genMode === state.genMode));
    $("#wb-char-title").textContent = state.genMode === "single" ? "参考角色" : `参考角色（已选 ${chars.length} 位）`;
    $("#char-popover-title").textContent = state.genMode === "single" ? "选择角色" : `选择角色（已选 ${chars.length} 位）`;

    // Style attachment chip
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
      styleThumb.src = state.styleRefUrl || "assets/styles/azure_horizon.jpg";
      styleThumb.hidden = false;
      styleLabel.textContent = "风格参考图";
      $("#custom-style-inline").hidden = true;
    }

    const preset = scenePresets.find((p) => p.id === state.scenePresetId) || scenePresets[0];
    $("#chip-scene-preset-label").textContent = preset.id === "free" ? "场景预设" : preset.label;
    $("#wb-scene-preset-label").textContent = preset.label;
    if (preset.thumb) {
      $("#chip-scene-thumb").src = preset.thumb;
      $("#chip-scene-thumb").hidden = false;
      $("#chip-scene-icon").hidden = true;
      $("#wb-preset-thumb").src = preset.thumb;
      $("#wb-preset-thumb").hidden = false;
      $("#wb-preset-icon").hidden = true;
    } else {
      $("#chip-scene-thumb").hidden = true;
      $("#chip-scene-icon").hidden = false;
      $("#wb-preset-thumb").hidden = true;
      $("#wb-preset-icon").hidden = false;
    }
    $$("[data-preset-id]").forEach((o) => o.classList.toggle("active", o.dataset.presetId === preset.id));

    $("#solid-bg-switch").checked = state.solidBgRequested;
    $("#wb-solid-bg-switch").checked = state.solidBgRequested;
    $("#ratio-label").textContent = state.ratio;
    $("#wb-ratio-select").value = state.ratio;
    $$("#ratio-list .popover-option").forEach((o) => o.classList.toggle("active", o.dataset.ratio === state.ratio));

    if ($("#wb-scene-input").value !== $("#scene-input").value) {
      $("#wb-scene-input").value = $("#scene-input").value;
    }
    $$("[data-wb-style-mode]").forEach((b) => b.classList.toggle("active", b.dataset.wbStyleMode === state.styleMode));
    $("#wb-style-world-box").hidden = state.styleMode !== "world";
    $("#wb-style-custom-box").hidden = state.styleMode !== "custom";
    $("#wb-style-ref-box").hidden = state.styleMode !== "ref";
    $$("[data-speed]").forEach((b) => b.classList.toggle("active", b.dataset.speed === state.speed));

    syncChannelUI();
    renderVersionRail();
    renderWorksView();
  }

  function renderMultiStage(run, runningJob) {
    const items = run.items || [];
    const totalSlots = runningJob ? Math.max(runningJob.totalCount, items.length) : items.length;
    const isBatchSet = run.kind === "batch";

    $("#multi-stage-meta").textContent = runningJob
      ? `正在逐张生成（已完成 ${items.length} / ${totalSlots} 张）`
      : isBatchSet
        ? `套图 · 共 ${items.length} 张`
        : `本次生成 ${items.length} 张 · 方案对比`;
    $("#batch-download-label").textContent = `打包保存 · ${items.length} 张`;
    $("#batch-download-all-btn").disabled = items.length === 0;
    $("#batch-star-all-btn").disabled = items.length === 0;
    const allStarred = items.length > 0 && items.every((it) => it.starred);
    $("#batch-star-all-btn").classList.toggle("starred", allStarred);

    // Streaming Banner (non-blocking — completed cards are ALREADY clickable & viewable!)
    const banner = $("#multi-streaming-banner");
    $("#batch-progress-overlay").hidden = true;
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

    // Force grid view while zero items have arrived yet
    const isFocus = state.multiStageView === "focus" && items.length > 0;
    $$("#multi-view-seg .mini-seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.multiView === (isFocus ? "focus" : "grid")));
    $("#batch-stage-grid").hidden = isFocus;
    $("#multi-focus-stage").hidden = !isFocus;

    // Mode A: Adaptive Grid (2-col pair / 2x2 quad / 3-col set) + Streaming Pending Shimmer Slots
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
      const card = document.createElement("article");
      card.className = `batch-item-card${idx === state.multiFocusIndex ? " focused" : ""}`;
      card.innerHTML = `
        <div class="batch-item-media" data-focus-pick="${idx}">
          <img src="${escHtml(dispUrl)}" alt="${escHtml(cardTitle)}" loading="lazy" />
          <div class="caption-overlay" data-batch-cap="${escHtml(item.id)}" data-skip-if-rendered="true" hidden></div>
          <span class="batch-index-pill">#${idx + 1}</span>
          <button type="button" class="corner-zoom-btn batch-card-zoom" data-open-detail="${escHtml(item.id)}" aria-label="查看大图 ${escHtml(cardTitle)}" title="查看大图">
            <i class="ph ph-magnifying-glass-plus" aria-hidden="true"></i>
          </button>
        </div>
        <div class="batch-item-foot">
          <span>${escHtml(cardTitle)}</span>
          <div class="batch-item-actions">
            <button type="button" class="icon-btn icon-btn-sm${item.starred ? " starred" : ""}" data-star-item="${escHtml(item.id)}" title="收藏" aria-label="收藏 ${escHtml(cardTitle)}">
              <i class="ph ph-star" aria-hidden="true"></i>
            </button>
            <button type="button" class="icon-btn icon-btn-sm" data-caption-item="${escHtml(item.id)}" title="后期配字" aria-label="配字 ${escHtml(cardTitle)}">
              <i class="ph ph-text-t" aria-hidden="true"></i>
            </button>
            <button type="button" class="icon-btn icon-btn-sm" data-reroll-item="${escHtml(item.id)}" title="单张重抽" aria-label="重抽 ${escHtml(cardTitle)}">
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

    $$("#batch-stage-grid [data-focus-pick]").forEach((el) => {
      el.addEventListener("click", (e) => {
        if (e.target.closest("[data-open-detail]")) return;
        state.multiFocusIndex = Number(el.dataset.focusPick);
        state.multiStageView = "focus";
        renderMultiStage(run, runningJob);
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

    // Mode B: Focused Hero Preview + Candidate Filmstrip
    if (items.length > 0) {
      const curItem = items[state.multiFocusIndex] || items[0];
      const curTitle = curItem.label || `方案 #${state.multiFocusIndex + 1}`;
      const curUrl = getWorkDisplayUrl(curItem);
      $("#multi-focus-img").src = curUrl;
      $("#multi-focus-caption").dataset.skipIfRendered = "true";
      applyCaptionOverlay($("#multi-focus-caption"), curItem);
      $("#multi-focus-label").textContent = `${curTitle}（${state.multiFocusIndex + 1} / ${items.length}）`;
      $("#multi-focus-star-btn").classList.toggle("starred", !!curItem.starred);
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
      btn.addEventListener("click", () => {
        sess.activeRunIndex = idx;
        state.multiStageView = "grid";
        state.multiFocusIndex = 0;
        syncStudioUI();
      });
      rail.appendChild(btn);
    });

    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.className = "ver-add-btn";
    addBtn.title = "再抽一组新版本";
    addBtn.setAttribute("aria-label", "再抽一张");
    addBtn.innerHTML = `<i class="ph ph-plus" aria-hidden="true"></i>`;
    addBtn.addEventListener("click", () => runRealGeneration());
    rail.appendChild(addBtn);
  }

  function renderHistory() {
    const list = $("#history-list");
    list.textContent = "";
    sessions.forEach((sess) => {
      const activeRun = sess.runs[sess.activeRunIndex] || sess.runs[0] || { items: [] };
      const cover = activeRun.items[0] ? getWorkDisplayUrl(activeRun.items[0]) : "assets/showcase/rainy_store_naiwa.png";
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
    state.selectedCharIds = [...(sess.charIds || ["naiwa"])];
    state.genMode = sess.genMode || (state.selectedCharIds.length >= 2 ? "batch" : "single");
    state.genCount = sess.genCount || 1;
    state.multiStageView = "grid";
    state.multiFocusIndex = 0;
    state.styleMode = sess.styleMode || "world";
    state.worldId = sess.worldId || "amber_noir_film";
    state.customStyleText = sess.customStyleText || "";
    state.styleRefUrl = sess.styleRefUrl || "";
    state.ratio = sess.ratio || "3:4";
    state.scenePresetId = sess.scenePresetId || "free";
    state.forceSolidBgOverride = false;
    state.forcePresetLightingOverride = false;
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

  function renderScenePresetsAndRatios() {
    const targets = [
      { el: $("#scene-preset-list"), pop: $("#scene-preset-popover") },
      { el: $("#wb-scene-preset-list"), pop: $("#wb-scene-preset-popover") },
    ];

    targets.forEach(({ el, pop }) => {
      el.textContent = "";
      scenePresets.forEach((p) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "pop-world-btn";
        btn.dataset.presetId = p.id;
        btn.innerHTML = p.thumb
          ? `<img class="pop-world-thumb" src="${escHtml(p.thumb)}" alt="" /><span>${escHtml(p.label)}</span>`
          : `<span class="pop-preset-icon-box"><i class="ph ph-pencil-simple" aria-hidden="true"></i></span><span>${escHtml(p.label)}</span>`;
        btn.addEventListener("click", () => {
          applyScenePreset(p.id);
          pop.hidePopover?.();
        });
        el.appendChild(btn);
      });
    });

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
    const preset = scenePresets.find((p) => p.id === presetId);
    if (preset && preset.text) {
      if (preset.char_id && state.selectedCharIds.length <= 1) state.selectedCharIds = [preset.char_id];
      if (preset.style_id) {
        state.styleMode = "world";
        state.worldId = preset.style_id;
      }
      $("#scene-input").value = preset.text;
      $("#wb-scene-input").value = preset.text;
      renderCharacterSelectors();
      renderWorldSelectors();
    }
    state.forceSolidBgOverride = false;
    state.forcePresetLightingOverride = false;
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
    wf.value = curVal;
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
      pBtn.innerHTML = `<img class="pop-world-thumb" src="${escHtml(w.board_path)}" alt="" /><span>${escHtml(w.name)}</span>`;
      pBtn.addEventListener("click", () => {
        state.styleMode = "world";
        state.worldId = w.id;
        renderWorldSelectors();
        syncStudioUI();
        $("#style-popover").hidePopover?.();
      });
      popList.appendChild(pBtn);

      const wBtn = document.createElement("button");
      wBtn.type = "button";
      wBtn.className = `wb-world-btn${active ? " active" : ""}`;
      wBtn.innerHTML = `<img src="${escHtml(w.board_path)}" alt="" /><span>${escHtml(w.name)}</span>`;
      wBtn.addEventListener("click", () => {
        state.styleMode = "world";
        state.worldId = w.id;
        renderWorldSelectors();
        syncStudioUI();
      });
      wbGrid.appendChild(wBtn);
    });
  }

  function renderAssetsView() {
    const charGrid = $("#characters-grid");
    charGrid.textContent = "";
    characters.forEach((ch) => {
      const card = document.createElement("article");
      card.className = "char-card";
      card.innerHTML = `
        <div class="char-card-media">
          <img src="${escHtml(ch.sheet_path)}" alt="${escHtml(ch.name)}" loading="lazy" />
          <button type="button" class="corner-zoom-btn" data-inspect-sheet="${escHtml(ch.id)}" aria-label="放大查看 ${escHtml(ch.name)} 三视图" title="放大查看三视图">
            <i class="ph ph-magnifying-glass-plus" aria-hidden="true"></i>
          </button>
        </div>
        <div class="char-card-body">
          <span class="char-card-name">${escHtml(ch.name)}</span>
          <button type="button" class="tool-btn tool-btn-accent" data-use-char="${escHtml(ch.id)}">
            <span>选用</span>
            <i class="ph ph-arrow-right" aria-hidden="true"></i>
          </button>
        </div>
      `;
      charGrid.appendChild(card);
    });

    $$("[data-inspect-sheet]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const ch = getChar(btn.dataset.inspectSheet);
        state.inspectSheetCharId = ch.id;
        state.inspectStyleId = null;
        $("#sheet-dialog-title").textContent = `${ch.name} · 三视图`;
        $("#sheet-dialog-img").src = ch.sheet_path;
        $("#sheet-dialog").showModal();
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
        <div class="world-card-media">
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

    $$("[data-inspect-style]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const w = getWorld(btn.dataset.inspectStyle);
        state.inspectSheetCharId = null;
        state.inspectStyleId = w.id;
        $("#sheet-dialog-title").textContent = `${w.name} · 原创风格参考板`;
        $("#sheet-dialog-img").src = w.board_path;
        $("#sheet-dialog").showModal();
      });
    });

    $$("[data-apply-world]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.styleMode = "world";
        state.worldId = btn.dataset.applyWorld;
        renderWorldSelectors();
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
    if (state.worksTypeFilter === "single") list = list.filter((w) => !w.isBatch);
    if (state.worksTypeFilter === "batch") list = list.filter((w) => w.isBatch);
    if (state.worksSearch.trim()) {
      const q = state.worksSearch.trim().toLowerCase();
      list = list.filter((w) => `${w.sess.title} ${w.sess.scene} ${w.charName} ${w.worldName}`.toLowerCase().includes(q));
    }
    list.sort((a, b) => (state.worksSort === "newest" ? b.createdAt - a.createdAt : a.createdAt - b.createdAt));
    return list;
  }

  function renderWorksView() {
    const list = getFilteredWorks();
    $("#works-batch-toggle-btn").classList.toggle("active", state.worksBatchMode);
    $("#works-batch-bar").hidden = !state.worksBatchMode;
    $("#works-selected-count").textContent = `已选 ${state.worksSelectedIds.size} 张`;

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
        <div class="work-card-media" data-work-click="${escHtml(w.id)}">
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

    $$("[data-work-click]").forEach((el) => {
      el.addEventListener("click", () => {
        const wid = el.dataset.workClick;
        if (state.worksBatchMode) {
          if (state.worksSelectedIds.has(wid)) state.worksSelectedIds.delete(wid);
          else state.worksSelectedIds.add(wid);
          renderWorksView();
        } else {
          openWorkDetail(wid);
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
      syncStudioUI();
      if ($("#work-detail-dialog").open && state.activeDetailWorkId === workId) syncWorkDetailDialog();
      showToast(w.item.starred ? "已收藏到作品库" : "已取消收藏");
    } catch (err) {
      showToast(err.message);
    }
  }

  async function deleteWorkItem(workId) {
    try {
      const res = await apiJson(`/api/works/${encodeURIComponent(workId)}`, { method: "DELETE" });
      sessions = res.sessions;
      if (!sessions.some((s) => s.id === state.activeSessionId)) {
        state.activeSessionId = sessions[0]?.id || null;
        loadSessionIntoState(sessions[0]);
      }
      state.worksSelectedIds.delete(workId);
      renderHistory();
      syncStudioUI();
      showToast("已删除该作品");
    } catch (err) {
      showToast(err.message);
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
      if (!resp.ok) throw new Error("打包下载失败");
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1500);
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
    state.detailContextIds = Array.isArray(contextIds) && contextIds.length ? contextIds : null;
    syncWorkDetailDialog();
    $("#work-detail-dialog").showModal();
  }

  function syncWorkDetailDialog() {
    const w = findWorkById(state.activeDetailWorkId);
    if (!w) {
      closeDialogSmooth($("#work-detail-dialog"));
      return;
    }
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
    const ids = state.detailContextIds || getFilteredWorks().map((w) => w.id);
    if (ids.length <= 1) return;
    const idx = ids.indexOf(state.activeDetailWorkId);
    const nextIdx = (idx + delta + ids.length) % ids.length;
    state.activeDetailWorkId = ids[nextIdx];
    syncWorkDetailDialog();
  }

  // =========================================================================
  // Real Streaming Multi-Image Generation & Single-Card Reroll
  // =========================================================================
  let pollTimer = null;

  async function runRealGeneration(extraOverrides = {}) {
    if (state.isSubmitting) return;
    if (state.activeJob && (state.activeJob.status === "queued" || state.activeJob.status === "running")) {
      if (serverSettings.queue_mode !== "replace") {
        showToast("当前已有任务正在生成中，请等待完成或先点击取消");
        return;
      }
    }
    state.isSubmitting = true;
    const sess = getActiveSession();
    const payload = {
      sessionId: sess?.id || null,
      charIds: state.selectedCharIds,
      genMode: state.genMode,
      genCount: state.genCount,
      styleMode: state.styleMode,
      worldId: state.worldId,
      customStyleText: state.customStyleText,
      styleRefUrl: state.styleRefUrl,
      ratio: state.ratio,
      scenePresetId: state.scenePresetId,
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
      state.activeJob = job;
      state.jobStartedAt = Date.now();

      const resSess = await apiJson("/api/sessions");
      sessions = resSess.sessions;
      if (job.sessionId) {
        state.activeSessionId = job.sessionId;
        const targetSess = getActiveSession();
        if (targetSess && job.activeRunIndex !== null && job.activeRunIndex !== undefined) {
          targetSess.activeRunIndex = job.activeRunIndex;
        }
      }
      if (!job.rerollWorkId) {
        state.multiStageView = "grid";
        state.multiFocusIndex = 0;
      }

      // One-shot conflict override toast (does not pollute subsequent runs!)
      if (job.conflictsResolved && job.conflictsResolved.length > 0) {
        const c = job.conflictsResolved[0];
        showToast(c.message, c.override_label, () => {
          const overridePayload = {};
          if (c.override_key === "force_solid_bg") overridePayload.forceSolidBg = true;
          if (c.override_key === "force_preset_lighting") overridePayload.forcePresetLighting = true;
          runRealGeneration(overridePayload);
        });
      }

      renderHistory();
      syncStudioUI();
      startPollingJob(job.id);
    } catch (err) {
      showToast(err.message);
    } finally {
      state.isSubmitting = false;
    }
  }

  async function rerollSingleWorkItem(workId) {
    const w = findWorkById(workId);
    if (!w) return;
    const isGroupItem = Array.isArray(w.item.charIds) && w.item.charIds.length >= 2;
    await runRealGeneration({
      charIds: isGroupItem ? w.item.charIds : [w.item.charId],
      genMode: isGroupItem ? "group" : "single",
      genCount: 1,
      rerollWorkId: workId,
    });
  }

  function startPollingJob(jobId) {
    clearTimeout(pollTimer);
    const poll = async () => {
      try {
        const job = await apiJson(`/api/jobs/${encodeURIComponent(jobId)}`);
        state.activeJob = job;

        // Incrementally merge newly arrived items right into the active run!
        if (job.items && job.items.length > 0) {
          if (job.rerollWorkId) {
            const w = findWorkById(job.rerollWorkId);
            if (w && job.items[0]) Object.assign(w.item, job.items[0]);
          } else {
            const targetSess = sessions.find((s) => s.id === job.sessionId);
            const targetRun = targetSess?.runs.find((r) => r.id === job.runId);
            if (targetRun) {
              targetRun.items = job.items;
            }
          }
        }

        renderHistory();
        syncStudioUI();

        if (job.status === "queued" || job.status === "running") {
          pollTimer = setTimeout(poll, 350);
          return;
        }

        state.activeJob = null;
        state.jobStartedAt = 0;
        const prevSessionId = state.activeSessionId;
        const resSess = await apiJson("/api/sessions");
        sessions = resSess.sessions;
        const stayedOnJobSession = prevSessionId === job.sessionId;
        if (stayedOnJobSession && job.sessionId) {
          const s = getActiveSession();
          if (s && job.activeRunIndex !== null && job.activeRunIndex !== undefined) {
            s.activeRunIndex = Math.min(job.activeRunIndex, Math.max(0, s.runs.length - 1));
          }
        }
        renderHistory();
        syncStudioUI();

        if (job.status === "completed") {
          const chName = CHANNEL_LABELS[job.channel]?.short || "生图引擎";
          const msg = job.rerollWorkId
            ? "已重抽该候选作品"
            : job.totalCount > 1
              ? `已完成 ${job.completedCount} 张作品生成（${chName}）`
              : `已生成新作品（${chName} · ${state.ratio}）`;
          if (!stayedOnJobSession && job.sessionId) {
            showToast(msg, "去查看", () => {
              state.activeSessionId = job.sessionId;
              const target = sessions.find((s) => s.id === job.sessionId);
              if (target) {
                target.activeRunIndex = Math.min(job.activeRunIndex || 0, Math.max(0, target.runs.length - 1));
                loadSessionIntoState(target);
                switchView("studio");
              }
            });
          } else {
            showToast(msg);
          }
        } else if (job.status === "cancelled") {
          showToast("已取消生成任务");
        } else if (job.status === "failed") {
          showToast(job.error || "生成失败，请检查引擎配置");
        }
      } catch (err) {
        state.activeJob = null;
        syncStudioUI();
        showToast(err.message);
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
    $("#post-caption-img").src = w.item.image; // Always preview over clean uncaptioned original!
    $("#post-caption-input").value = state.postCapText;
    syncPostCaptionModal();
    $("#post-caption-dialog").showModal();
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
    state.layout = layout;
    $("#view-studio").dataset.layout = layout;
    $$("#titlebar-layout-switch .mini-seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.layout === layout));
    $$("[data-layout-card]").forEach((c) => c.classList.toggle("active", c.dataset.layoutCard === layout));
    if (save) persistSettingPatch({ layout });
  }

  function getCurrentScheme() {
    try {
      return localStorage.getItem("nawa-v2-color-scheme") || serverSettings.color_scheme || "light dark";
    } catch (_) {
      return serverSettings.color_scheme || "light dark";
    }
  }

  function applyScheme(scheme, save = false) {
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.content = scheme;
    try {
      if (scheme === "light dark") localStorage.removeItem("nawa-v2-color-scheme");
      else localStorage.setItem("nawa-v2-color-scheme", scheme);
    } catch (_) {}
    $$("#setting-scheme-seg .mini-seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.scheme === scheme));
    if (save) persistSettingPatch({ color_scheme: scheme });
  }

  function switchSettingsTab(tabId) {
    $("#settings-search").value = "";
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

  // =========================================================================
  // Event Binding
  // =========================================================================
  function bindEvents() {
    $("#sidebar-toggle-btn").addEventListener("click", () => {
      const collapsed = $("#app-shell").classList.toggle("sidebar-collapsed");
      $("#sidebar-toggle-btn").setAttribute("aria-expanded", String(!collapsed));
    });

    $("#win-min-btn").addEventListener("click", () => showToast("桌面窗口最小化（浏览器模式请直接折叠标签）"));
    $("#win-max-btn").addEventListener("click", () => {
      if (!document.fullscreenElement) document.documentElement.requestFullscreen?.().catch(() => {});
      else document.exitFullscreen?.();
    });
    $("#win-close-btn").addEventListener("click", () => showToast("如需退出本地服务，关闭终端窗口即可"));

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

    $("#new-creation-btn").addEventListener("click", async () => {
      const ch = getSelectedChars()[0];
      try {
        const newSess = await apiJson("/api/sessions", {
          method: "POST",
          body: JSON.stringify({
            title: `新创作 · ${ch.name}`,
            charIds: [ch.id],
            genMode: "single",
            genCount: state.genCount || 1,
            styleMode: state.styleMode,
            worldId: state.worldId,
            ratio: state.ratio,
            scenePresetId: "free",
            scene: "",
          }),
        });
        sessions.unshift(newSess);
        state.activeSessionId = newSess.id;
        loadSessionIntoState(newSess);
        switchView("studio");
        (state.layout === "chat" ? $("#scene-input") : $("#wb-scene-input")).focus();
      } catch (err) {
        showToast(err.message);
      }
    });

    const syncSceneInput = (val, sourceId) => {
      if (sourceId !== "scene-input") $("#scene-input").value = val;
      if (sourceId !== "wb-scene-input") $("#wb-scene-input").value = val;
      state.scenePresetId = "free";
      $("#chip-scene-preset-label").textContent = "场景预设";
      $("#wb-scene-preset-label").textContent = "自由描述";
      $("#chip-scene-thumb").hidden = true;
      $("#chip-scene-icon").hidden = false;
      $("#wb-preset-thumb").hidden = true;
      $("#wb-preset-icon").hidden = false;
    };
    $("#scene-input").addEventListener("input", (e) => syncSceneInput(e.target.value, "scene-input"));
    $("#wb-scene-input").addEventListener("input", (e) => syncSceneInput(e.target.value, "wb-scene-input"));
    $("#wb-ratio-select").addEventListener("change", (e) => { state.ratio = e.target.value; syncStudioUI(); });

    const setChannel = (ch) => {
      state.channel = ch;
      syncChannelUI();
      persistSettingPatch({ channel: ch });
    };
    $$("#channel-list .popover-option").forEach((o) => o.addEventListener("click", () => { setChannel(o.dataset.channel); $("#channel-popover").hidePopover?.(); }));
    $("#wb-channel-select").addEventListener("change", (e) => setChannel(e.target.value));
    $$("[data-engine-choice]").forEach((card) => card.addEventListener("click", () => setChannel(card.dataset.engineChoice)));

    const handleSubmitKey = (event) => {
      const wantEnter = state.submitKey === "enter" && event.key === "Enter" && !event.shiftKey;
      const wantCtrlEnter = state.submitKey === "ctrl-enter" && event.key === "Enter" && (event.ctrlKey || event.metaKey);
      if (wantEnter || wantCtrlEnter) {
        event.preventDefault();
        if (event.isComposing || event.keyCode === 229) return;
        runRealGeneration();
      }
    };
    $("#scene-input").addEventListener("keydown", handleSubmitKey);
    $("#wb-scene-input").addEventListener("keydown", handleSubmitKey);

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
      if (state.view !== "studio" || $$("dialog[open]").length > 0) return;
      const sess = getActiveSession();
      const run = getActiveRun();
      if (run.items.length > 1 && state.multiStageView === "focus" && (e.key === "ArrowLeft" || e.key === "ArrowRight")) {
        e.preventDefault();
        state.multiFocusIndex = (state.multiFocusIndex + (e.key === "ArrowRight" ? 1 : -1) + run.items.length) % run.items.length;
        syncStudioUI();
        return;
      }
      if ((e.key === "ArrowUp" || e.key === "ArrowLeft") && sess.activeRunIndex > 0) {
        e.preventDefault();
        sess.activeRunIndex -= 1;
        syncStudioUI();
      } else if ((e.key === "ArrowDown" || e.key === "ArrowRight") && sess.activeRunIndex < sess.runs.length - 1) {
        e.preventDefault();
        sess.activeRunIndex += 1;
        syncStudioUI();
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
      try {
        const res = await apiJson(`/api/sessions/${encodeURIComponent(sess.id)}/runs/${encodeURIComponent(run.id)}`, { method: "DELETE" });
        sessions = res.sessions;
        renderHistory();
        syncStudioUI();
        showToast("已删除该版本");
      } catch (err) {
        showToast(err.message);
      }
    };
    $("#delete-run-btn").addEventListener("click", deleteCurrentRun);
    $("#batch-delete-run-btn").addEventListener("click", deleteCurrentRun);

    // Batch Stage actions
    $("#batch-star-all-btn").addEventListener("click", async () => {
      const run = getActiveRun();
      const target = !run.items.every((it) => it.starred);
      const ids = run.items.map((it) => it.id);
      try {
        await apiJson("/api/works/batch-star", { method: "POST", body: JSON.stringify({ workIds: ids, starred: target }) });
        run.items.forEach((it) => { it.starred = target; });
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
      if (!state.postCapTargetId) return;
      try {
        const updated = await apiJson(`/api/works/${encodeURIComponent(state.postCapTargetId)}/caption`, {
          method: "POST",
          body: JSON.stringify({ captionStyle: state.postCapStyle, captionText: state.postCapText }),
        });
        const w = findWorkById(state.postCapTargetId);
        if (w) Object.assign(w.item, updated);
        syncStudioUI();
        if ($("#work-detail-dialog").open) syncWorkDetailDialog();
        closeDialogSmooth($("#post-caption-dialog"));
        showToast(state.postCapStyle === "none" ? "已清除后期配字" : "已合成后期配字（下载即为带字成图）");
      } catch (err) {
        showToast(err.message);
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
      const ids = [...state.worksSelectedIds];
      if (!ids.length) { showToast("请先勾选作品"); return; }
      try {
        await apiJson("/api/works/batch-star", { method: "POST", body: JSON.stringify({ workIds: ids, starred: true }) });
        ids.forEach((id) => { const w = findWorkById(id); if (w) w.item.starred = true; });
        syncStudioUI();
        showToast(`已收藏选中的 ${ids.length} 张作品`);
      } catch (err) {
        showToast(err.message);
      }
    });
    $("#works-batch-export-btn").addEventListener("click", () => {
      const ids = [...state.worksSelectedIds];
      if (!ids.length) { showToast("请先勾选作品"); return; }
      downloadWorksZip(ids, `naiwa-selected-${ids.length}.zip`);
    });
    $("#works-batch-delete-btn").addEventListener("click", async () => {
      const ids = [...state.worksSelectedIds];
      if (!ids.length) { showToast("请先勾选作品"); return; }
      try {
        const res = await apiJson("/api/works/batch-delete", { method: "POST", body: JSON.stringify({ workIds: ids }) });
        sessions = res.sessions;
        state.worksSelectedIds.clear();
        if (!sessions.some((s) => s.id === state.activeSessionId)) {
          state.activeSessionId = sessions[0]?.id || null;
          loadSessionIntoState(sessions[0]);
        }
        renderHistory();
        syncStudioUI();
        showToast(`已删除 ${ids.length} 张作品`);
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
      closeDialogSmooth($("#work-detail-dialog"));
      await deleteWorkItem(id);
    });

    // Solid white bg switch
    const onSolidBgChange = (checked) => {
      state.solidBgRequested = checked;
      state.forceSolidBgOverride = false;
      syncStudioUI();
    };
    $("#solid-bg-switch").addEventListener("change", (e) => onSolidBgChange(e.target.checked));
    $("#wb-solid-bg-switch").addEventListener("change", (e) => onSolidBgChange(e.target.checked));

    // Real backend prompt enhancer
    const doEnhance = async () => {
      try {
        const res = await apiJson("/api/enhance-prompt", {
          method: "POST",
          body: JSON.stringify({ scene: $("#scene-input").value, worldId: state.worldId }),
        });
        syncSceneInput(res.enhanced);
        showToast("已智能补充环境与光影细节");
      } catch (err) {
        showToast(err.message);
      }
    };
    $("#enhance-btn").addEventListener("click", doEnhance);
    $("#wb-enhance-btn").addEventListener("click", doEnhance);

    // Style mode tabs
    $$(".mode-tab[data-style-mode]").forEach((tab) => {
      tab.addEventListener("click", () => {
        const mode = tab.dataset.styleMode;
        $$(".mode-tab").forEach((t) => t.classList.toggle("active", t === tab));
        $$(".style-tab-pane").forEach((p) => { p.hidden = p.id !== `style-pane-${mode}`; });
      });
    });
    $$("[data-wb-style-mode]").forEach((b) => b.addEventListener("click", () => { state.styleMode = b.dataset.wbStyleMode; syncStudioUI(); }));

    $("#apply-custom-style-btn").addEventListener("click", () => {
      state.styleMode = "custom";
      state.customStyleText = $("#popover-custom-style").value.trim();
      $("#custom-style-input").value = state.customStyleText;
      $("#wb-custom-style-input").value = state.customStyleText;
      syncStudioUI();
      $("#style-popover").hidePopover?.();
    });
    const onCustomStyle = (v) => {
      state.styleMode = "custom";
      state.customStyleText = v;
      $("#custom-style-input").value = v;
      $("#wb-custom-style-input").value = v;
      $("#popover-custom-style").value = v;
      syncStudioUI();
    };
    $("#custom-style-input").addEventListener("input", (e) => onCustomStyle(e.target.value));
    $("#wb-custom-style-input").addEventListener("input", (e) => onCustomStyle(e.target.value));

    // Real file upload to `/api/uploads/style-ref`
    $("#style-ref-file").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      const fd = new FormData();
      fd.append("file", file);
      try {
        const resp = await fetch("/api/uploads/style-ref", { method: "POST", body: fd });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.error || "上传失败");
        state.styleMode = "ref";
        state.styleRefUrl = safeAssetUrl(data.url);
        state.styleRefName = data.name;
        $("#style-ref-preview").src = state.styleRefUrl;
        $("#style-ref-preview").hidden = false;
        $("#style-ref-placeholder").textContent = data.name;
        syncStudioUI();
        $("#style-popover").hidePopover?.();
        showToast(`已上传风格参考图：${data.name}`);
      } catch (err) {
        showToast(err.message);
      } finally {
        e.target.value = "";
      }
    });

    const applyMoodBoard = () => {
      state.styleMode = "ref";
      state.styleRefUrl = "assets/styles/azure_horizon.jpg";
      state.styleRefName = "晴空微风纯氛围板";
      $("#style-ref-preview").src = state.styleRefUrl;
      $("#style-ref-preview").hidden = false;
      syncStudioUI();
      $("#style-popover").hidePopover?.();
      showToast("已载入晴空微风纯氛围板");
    };
    $("#use-builtin-mood-btn").addEventListener("click", applyMoodBoard);
    $("#wb-use-mood-board-btn").addEventListener("click", applyMoodBoard);
    $("#wb-pick-style-ref-btn").addEventListener("click", () => $("#style-ref-file").click());
    $("#go-upload-style-btn").addEventListener("click", () => { switchView("studio"); $("#style-ref-file").click(); });
    $$("[data-speed]").forEach((b) => {
      b.addEventListener("click", () => {
        state.speed = b.dataset.speed;
        syncStudioUI();
        persistSettingPatch({ quality: state.speed });
      });
    });

    // Settings Dialog
    const openSettingsAt = (tabId = "general") => {
      applyScheme(getCurrentScheme(), false);
      switchSettingsTab(tabId);
      syncEnvironmentUI();
      $("#settings-dialog").showModal();
    };
    $("#open-settings-btn").addEventListener("click", () => openSettingsAt("general"));
    $("#open-engine-btn").addEventListener("click", () => openSettingsAt("engine"));
    $$(".settings-nav-item").forEach((b) => b.addEventListener("click", () => switchSettingsTab(b.dataset.settingsTab)));

    $("#settings-search").addEventListener("input", (e) => {
      const q = e.target.value.trim().toLowerCase();
      if (!q) { switchSettingsTab("general"); return; }
      $("#settings-section-title").textContent = "搜索结果";
      $("#settings-section-desc").textContent = `包含“${e.target.value.trim()}”的设置项`;
      $$(".settings-pane").forEach((p) => { p.hidden = false; });
      $$(".settings-block").forEach((blk) => {
        blk.hidden = !`${blk.dataset.searchText || ""} ${blk.textContent}`.toLowerCase().includes(q);
      });
    });

    $$("#setting-scheme-seg .mini-seg-btn").forEach((b) => b.addEventListener("click", () => applyScheme(b.dataset.scheme, true)));
    $$("#setting-submit-key-seg .mini-seg-btn").forEach((b) => b.addEventListener("click", () => {
      state.submitKey = b.dataset.submitKey;
      $$("#setting-submit-key-seg .mini-seg-btn").forEach((x) => x.classList.toggle("active", x === b));
      persistSettingPatch({ submit_key: state.submitKey });
    }));
    $$("#setting-queue-seg .mini-seg-btn").forEach((b) => b.addEventListener("click", () => {
      const qm = b.dataset.queueMode;
      $$("#setting-queue-seg .mini-seg-btn").forEach((x) => x.classList.toggle("active", x === b));
      persistSettingPatch({ queue_mode: qm });
    }));
    $("#setting-keep-versions").addEventListener("change", (e) => persistSettingPatch({ keep_versions: e.target.checked }));
    $("#setting-prevent-sleep")?.addEventListener("change", (e) => persistSettingPatch({ prevent_sleep: e.target.checked }));
    $("#setting-auto-yield-bg").addEventListener("change", (e) => {
      state.autoYieldBg = e.target.checked;
      persistSettingPatch({ auto_yield_bg: e.target.checked });
    });
    $("#setting-auto-yield-light").addEventListener("change", (e) => {
      state.autoYieldLight = e.target.checked;
      persistSettingPatch({ auto_yield_light: e.target.checked });
    });

    $("#save-engine-settings-btn").addEventListener("click", async () => {
      const patch = {
        cloud_api_base: ($("#cloud-url-input").value || "").trim(),
        cloud_model: ($("#cloud-model-input").value || "").trim() || "gpt-image-1",
        local_qil_path: ($("#local-qil-path-input").value || "").trim(),
      };
      const rawKey = ($("#cloud-key-input").value || "").trim();
      if (rawKey) patch.cloud_api_key = rawKey;
      try {
        serverSettings = await apiJson("/api/settings", { method: "PUT", body: JSON.stringify(patch) });
        $("#cloud-key-input").value = "";
        environment = await apiJson("/api/setup/inspect");
        syncEnvironmentUI();
        showToast("已保存生图引擎配置");
      } catch (err) {
        showToast(err.message);
      }
    });

    $("#test-engine-btn").addEventListener("click", async () => {
      try {
        environment = await apiJson("/api/setup/test-engine", { method: "POST", body: "{}" });
        syncEnvironmentUI();
        showToast(environment.local_ready ? "本机千问引擎检测通过，可直接出图" : "已完成本机环境重新检测");
      } catch (err) {
        showToast(err.message);
      }
    });

    // Onboarding Wizard (Real Hardware Inspection!)
    const openOnboarding = async () => {
      closeDialogSmooth($("#settings-dialog"));
      $("#onboard-progress-box").hidden = true;
      $("#onboarding-dialog").showModal();
      try {
        environment = await apiJson("/api/setup/inspect");
        syncEnvironmentUI();
      } catch (_) {}
    };
    $("#open-onboarding-btn").addEventListener("click", openOnboarding);
    $("#reopen-onboarding-btn").addEventListener("click", openOnboarding);
    $$("[data-onboard-route]").forEach((c) => c.addEventListener("click", () => {
      $$("[data-onboard-route]").forEach((x) => x.classList.toggle("active", x === c));
    }));
    $("#start-onboard-btn").addEventListener("click", async () => {
      const selectedRoute = document.querySelector("[data-onboard-route].active")?.dataset.onboardRoute || "local";
      $("#onboard-progress-box").hidden = false;
      $("#onboard-progress-text").textContent = "正在验证本机显卡与模型目录…";
      $("#onboard-progress-pct").textContent = "40%";
      $("#onboard-progress-fill").style.inlineSize = "40%";
      try {
        environment = await apiJson("/api/setup/test-engine", { method: "POST", body: "{}" });
        syncEnvironmentUI();
        const chosenChannel =
          selectedRoute === "cloud"
            ? "cloud_ref"
            : environment.local_ready
              ? "local_qwen"
              : "demo";
        setChannel(chosenChannel);
        persistSettingPatch({ onboarding_done: true, channel: chosenChannel });
        $("#onboard-progress-text").textContent = "环境体检完成，已切换到最佳通道";
        $("#onboard-progress-pct").textContent = "100%";
        $("#onboard-progress-fill").style.inlineSize = "100%";
        await new Promise((r) => setTimeout(r, 260));
        await closeDialogSmooth($("#onboarding-dialog"));
        showToast(`已就绪：当前通道【${CHANNEL_LABELS[chosenChannel]?.short}】`);
      } catch (err) {
        showToast(err.message);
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
        renderWorldSelectors();
        syncStudioUI();
        switchView("studio");
      }
      closeDialogSmooth($("#sheet-dialog"));
    });

    const openCustomCreator = () => {
      setCustomCharStep(1);
      $("#custom-char-dialog").showModal();
      $("#new-char-name").focus();
    };
    $("#open-custom-char-btn").addEventListener("click", openCustomCreator);

    $$("[data-base-char]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.ccBaseChar = btn.dataset.baseChar;
        $$("[data-base-char]").forEach((b) => b.classList.toggle("active", b === btn));
      });
    });

    let isPreviewingCustom = false;
    const generateCustomPreview = async () => {
      if (isPreviewingCustom) return;
      const raw = $("#new-char-name").value.trim().replace(/^奶+/, "");
      const trait = $("#new-char-trait").value.trim();
      if (!raw || !trait) return;
      isPreviewingCustom = true;
      state.ccPendingName = `奶${raw}`;
      state.ccPendingTrait = trait;
      state.ccPreviewUrl = "";
      const base = getChar(state.ccBaseChar);
      $("#cc-preview-summary").textContent = `正在生成 ${state.ccPendingName} 三视图预览，请稍候…`;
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
        state.ccPreviewUrl = res.previewUrl;
        $("#cc-preview-sheet").src = safeAssetUrl(res.previewUrl);
        $("#cc-preview-summary").textContent = `名称：${res.name} · 底座：${base.name} · 特征：${trait}`;
        $("#cc-confirm-save-btn").disabled = false;
      } catch (err) {
        $("#cc-preview-summary").textContent = `预览生成失败：${err.message}`;
        showToast(err.message);
      } finally {
        isPreviewingCustom = false;
        $("#cc-reroll-btn").disabled = false;
      }
    };

    $("#custom-char-step1").addEventListener("submit", (e) => {
      e.preventDefault();
      generateCustomPreview();
    });
    $("#cc-back-btn").addEventListener("click", () => setCustomCharStep(1));
    $("#cc-reroll-btn").addEventListener("click", () => generateCustomPreview());

    $("#cc-confirm-save-btn").addEventListener("click", async () => {
      if (!state.ccPreviewUrl) return;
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
        $("#new-char-name").value = "";
        $("#new-char-trait").value = "";
        renderAssetsView();
        renderCharacterSelectors();
        syncStudioUI();
        closeDialogSmooth($("#custom-char-dialog"));
        switchView("studio");
        showToast(`已将“${newChar.name}”永久存入素材库`);
      } catch (err) {
        showToast(err.message);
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
      aspectRatios = presets.aspect_ratios.map((r) => r.id);
      sessions = boot.sessions || [];
      serverSettings = boot.settings || {};
      environment = boot.environment || null;

      state.channel = serverSettings.channel || (environment?.recommended_channel || "demo");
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
      syncEnvironmentUI();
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
