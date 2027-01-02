"use strict";

  // =========================================================================
  // Navigation, Theme & Settings
  // =========================================================================
  let _layoutReqSeq = 0;
  let _schemeReqSeq = 0;
  let _confirmedLayout = null;
  let _confirmedScheme = null;

  function _normalizeScheme(scheme) {
    return scheme === "light" || scheme === "dark" || scheme === "light dark" ? scheme : "light dark";
  }

  function switchView(viewId) {
    const nextView = Object.prototype.hasOwnProperty.call(VIEW_TITLES, viewId) ? viewId : "studio";
    state.view = nextView;
    if (nextView !== "assets") {
      state.pendingUploadReturnToStudio = false;
    }
    if (nextView !== "studio") {
      const stageVid = $("#stage-video");
      if (stageVid && !stageVid.paused) stageVid.pause();
    }
    $$(".sidebar-nav .nav-item").forEach((b) => {
      const active = b.dataset.view === nextView;
      b.classList.toggle("active", active);
      if (active) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    });
    $$(".view-pane").forEach((p) => { p.hidden = p.id !== `view-${nextView}`; });
    const titleEl = $("#active-view-title");
    if (titleEl) titleEl.textContent = Object.prototype.hasOwnProperty.call(VIEW_TITLES, nextView) ? VIEW_TITLES[nextView] : "创作台";
    const layoutSwitch = $("#titlebar-layout-switch");
    if (layoutSwitch) layoutSwitch.hidden = nextView !== "studio";
    if (nextView === "works") renderWorksView();
  }

  function switchAssetTab(tabId) {
    const nextTab = tabId === "styles" ? "styles" : "characters";
    state.assetTab = nextTab;
    $$("#assets-tab-seg .mini-seg-btn").forEach((b) => {
      const active = b.dataset.assetTab === nextTab;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    });
    const charPane = $("#assets-pane-characters");
    const stylePane = $("#assets-pane-styles");
    const customBtn = $("#open-custom-char-btn");
    const uploadBtn = $("#go-upload-style-btn");
    if (charPane) charPane.hidden = nextTab !== "characters";
    if (stylePane) stylePane.hidden = nextTab !== "styles";
    if (customBtn) customBtn.hidden = nextTab !== "characters";
    if (uploadBtn) uploadBtn.hidden = nextTab !== "styles";
  }

  function setStudioLayout(layout, save = true) {
    if (save && typeof ensureBootReady === "function" && !ensureBootReady()) return;
    const valid = layout === "workbench" ? "workbench" : "chat";
    const confirmedFallback = _confirmedLayout || (serverSettings.layout === "workbench" ? "workbench" : (state.layout === "workbench" ? "workbench" : "chat"));
    const seq = ++_layoutReqSeq;
    state.layout = valid;
    if (!save) _confirmedLayout = valid;
    const studioView = $("#view-studio");
    if (studioView) studioView.dataset.layout = valid;
    $$("#titlebar-layout-switch .mini-seg-btn").forEach((b) => {
      const active = b.dataset.layout === valid;
      b.classList.toggle("active", active);
      b.setAttribute("aria-pressed", String(active));
    });
    $$("[data-layout-card]").forEach((c) => c.classList.toggle("active", c.dataset.layoutCard === valid));
    if (save) {
      Promise.resolve(persistSettingPatch({ layout: valid }, (prevConfirmed) => {
        if (seq === _layoutReqSeq) {
          const rb = (typeof getConfirmedSetting === "function" ? getConfirmedSetting("layout") : null)
            || _confirmedLayout
            || prevConfirmed?.layout
            || confirmedFallback;
          setStudioLayout(rb, false);
        }
      })).then((ok) => {
        if (ok && seq === _layoutReqSeq) _confirmedLayout = valid;
      });
    }
  }

  function getCurrentScheme() {
    if (serverSettings.color_scheme) return _normalizeScheme(serverSettings.color_scheme);
    try {
      return _normalizeScheme(localStorage.getItem("nawa-v2-color-scheme") || "light dark");
    } catch (_) {
      return "light dark";
    }
  }

  function applyScheme(scheme, save = false, { broadcast = true } = {}) {
    if (save && typeof ensureBootReady === "function" && !ensureBootReady()) return;
    const confirmedFallback = _confirmedScheme || getCurrentScheme();
    const valid = _normalizeScheme(scheme);
    const seq = ++_schemeReqSeq;
    if (!save) _confirmedScheme = valid;
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.content = valid;
    try {
      if (valid === "light dark") localStorage.removeItem("nawa-v2-color-scheme");
      else localStorage.setItem("nawa-v2-color-scheme", valid);
    } catch (_) {}
    if (!save && serverSettings && typeof serverSettings === "object") {
      serverSettings.color_scheme = valid;
    }
    $$("#setting-scheme-seg .mini-seg-btn").forEach((b) => {
      const active = b.dataset.scheme === valid;
      b.classList.toggle("active", active);
      b.setAttribute("aria-pressed", String(active));
    });
    if (broadcast && typeof broadcastSyncEvent === "function") {
      broadcastSyncEvent("scheme_changed", { scheme: valid });
    }
    if (save) {
      Promise.resolve(persistSettingPatch({ color_scheme: valid }, (prevConfirmed) => {
        if (seq === _schemeReqSeq) {
          const rb = (typeof getConfirmedSetting === "function" ? getConfirmedSetting("color_scheme") : null)
            || _confirmedScheme
            || prevConfirmed?.color_scheme
            || confirmedFallback;
          applyScheme(rb, false, { broadcast: true });
        }
      })).then((ok) => {
        if (ok && seq === _schemeReqSeq) _confirmedScheme = valid;
      });
    }
  }

  function switchSettingsTab(tabId) {
    const validTab = Object.prototype.hasOwnProperty.call(SETTINGS_META, tabId) ? tabId : "general";
    state.activeSettingsTab = validTab;
    const searchEl = $("#settings-search");
    if (searchEl) searchEl.value = "";
    const emptyEl = $("#settings-empty-state");
    if (emptyEl) emptyEl.hidden = true;
    $$(".settings-nav-item").forEach((b) => b.classList.toggle("active", b.dataset.settingsTab === validTab));
    $$(".settings-pane").forEach((p) => { p.hidden = p.dataset.settingsPane !== validTab; });
    $$(".settings-block").forEach((blk) => { blk.hidden = false; });
    const meta = Object.prototype.hasOwnProperty.call(SETTINGS_META, validTab) ? SETTINGS_META[validTab] : SETTINGS_META.general;
    const titleEl = $("#settings-section-title");
    const descEl = $("#settings-section-desc");
    if (titleEl) titleEl.textContent = meta.title;
    if (descEl) descEl.textContent = meta.desc;
  }

  function setCustomCharStep(step) {
    if ($("#custom-char-step1")) $("#custom-char-step1").hidden = step !== 1;
    if ($("#custom-char-step2")) $("#custom-char-step2").hidden = step !== 2;
    if ($("#cc-step-ind-1")) $("#cc-step-ind-1").classList.toggle("active", step === 1);
    if ($("#cc-step-ind-2")) $("#cc-step-ind-2").classList.toggle("active", step === 2);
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
    if ($("#new-char-name")) $("#new-char-name").value = "";
    if ($("#new-char-trait")) $("#new-char-trait").value = "";
    $$("[data-base-char]").forEach((b) => b.classList.toggle("active", b.dataset.baseChar === "naiwa"));
    const previewSheet = $("#cc-preview-sheet");
    if (previewSheet) {
      previewSheet.hidden = true;
      previewSheet.removeAttribute("src");
    }
    if ($("#cc-preview-placeholder")) $("#cc-preview-placeholder").hidden = false;
    if ($("#cc-preview-summary")) $("#cc-preview-summary").textContent = "";
    if ($("#cc-back-btn")) $("#cc-back-btn").disabled = false;
    if ($("#cc-reroll-btn")) $("#cc-reroll-btn").disabled = false;
    if ($("#cc-confirm-save-btn")) $("#cc-confirm-save-btn").disabled = true;
    setCustomCharStep(1);
  }

