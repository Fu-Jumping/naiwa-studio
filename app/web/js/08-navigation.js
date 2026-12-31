"use strict";

  // =========================================================================
  // Navigation, Theme & Settings
  // =========================================================================
  function switchView(viewId) {
    state.view = viewId;
    if (viewId !== "assets") {
      state.pendingUploadReturnToStudio = false;
    }
    if (viewId !== "studio") {
      const stageVid = $("#stage-video");
      if (stageVid && !stageVid.paused) stageVid.pause();
    }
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
    if (save && typeof ensureBootReady === "function" && !ensureBootReady()) return;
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

  function applyScheme(scheme, save = false, { broadcast = true } = {}) {
    if (save && typeof ensureBootReady === "function" && !ensureBootReady()) return;
    const prev = getCurrentScheme();
    const valid = scheme === "light" || scheme === "dark" || scheme === "light dark" ? scheme : "light dark";
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.content = valid;
    try {
      if (valid === "light dark") localStorage.removeItem("nawa-v2-color-scheme");
      else localStorage.setItem("nawa-v2-color-scheme", valid);
    } catch (_) {}
    if (!save && serverSettings && typeof serverSettings === "object") {
      serverSettings.color_scheme = valid;
    }
    $$("#setting-scheme-seg .mini-seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.scheme === valid));
    if (broadcast && typeof broadcastSyncEvent === "function") {
      broadcastSyncEvent("scheme_changed", { scheme: valid });
    }
    if (save) persistSettingPatch({ color_scheme: valid }, () => applyScheme(prev, false, { broadcast: false }));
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
    if (ccPreviewAbort) {
      try { ccPreviewAbort.abort(); } catch (_) {}
      ccPreviewAbort = null;
    }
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

