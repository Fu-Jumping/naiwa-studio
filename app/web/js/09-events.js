"use strict";

  // =========================================================================
  // Event Binding
  // =========================================================================
  let isCreatingSession = false;

  // Create an empty creation session (free scene, no action/outfit) and make it active.
  // Returns false when another creation request is already in flight.
  async function startBlankCreation() {
    if (isCreatingSession) return false;
    isCreatingSession = true;
    const ch = getSelectedChars()[0] || characters[0];
    try {
      const newSess = await apiJson("/api/sessions", {
        method: "POST",
        body: JSON.stringify({
          title: `新创作 · ${ch.name}`,
          creationType: state.creationType,
          charIds: [ch.id],
          genMode: "single",
          genCount: state.genCount || 1,
          styleMode: "world",
          worldId: state.worldId,
          ratio: state.ratio,
          scenePresetId: "free",
          actionPresetId: "none",
          outfitPresetId: "none",
          scene: "",
        }),
      });
      sessions.unshift(newSess);
      state.activeSessionId = newSess.id;
      state.lastConflictContext = null;
      loadSessionIntoState(newSess);
      return true;
    } finally {
      isCreatingSession = false;
    }
  }

  function isBlankSession(sess) {
    return Boolean(sess) && !(sess.runs || []).some((r) => (r.items || []).length > 0);
  }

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
      const browseFfBtn = $("#browse-ffmpeg-btn");
      if (browseFfBtn) browseFfBtn.hidden = typeof api.pick_ffmpeg_file !== "function";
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
    $("#ver-add-btn").addEventListener("click", () => {
      const sess = getActiveSession();
      const useChatInput = state.layout === "chat" || window.innerWidth <= 960;
      const inputEl = useChatInput ? $("#scene-input") : $("#wb-scene-input");
      if (!sess || !sess.runs?.length) {
        inputEl?.focus();
        return;
      }
      state.draftVersionSessionId = sess.id;
      state.multiStageView = "grid";
      state.multiFocusIndex = 0;
      lastMultiStageSig = "";
      syncStudioUI();
      inputEl?.focus();
    });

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

    const setCreationType = (nextType) => {
      if (nextType !== "scene" && nextType !== "sticker") return;
      if (state.creationType === nextType) {
        $("#creation-type-popover")?.hidePopover?.();
        return;
      }
      if (state.creationType === "sticker") {
        state.stickerRatio = state.ratio;
        state.stickerDraftText = $("#scene-input").value;
      } else {
        state.sceneRatio = state.ratio;
        state.sceneDraftText = $("#scene-input").value;
      }
      state.creationType = nextType;
      const targetRatio = nextType === "sticker" ? (state.stickerRatio || "1:1") : (state.sceneRatio || "3:4");
      const targetText = nextType === "sticker" ? (state.stickerDraftText || "") : (state.sceneDraftText || "");
      state.ratio = targetRatio;
      $("#scene-input").value = targetText;
      $("#wb-scene-input").value = targetText;
      $("#creation-type-popover")?.hidePopover?.();
      syncStudioUI();
      showToast(nextType === "sticker" ? `已切至纯白表情包 · 默认 ${targetRatio}` : `已切至场景画作 · 恢复 ${targetRatio}`);
    };
    $$("[data-creation-type]").forEach((btn) => {
      btn.addEventListener("click", () => setCreationType(btn.dataset.creationType));
    });

    $("#clear-action-preset-btn")?.addEventListener("click", () => {
      applyActionPreset("none");
      showToast("已清除动作与表情");
    });
    $("#clear-outfit-preset-btn")?.addEventListener("click", () => {
      applyOutfitPreset("none");
      showToast("已清除装扮与道具");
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

    $("#new-creation-btn").addEventListener("click", async () => {
      if (!characters.length) {
        showToast("正在等待数据加载，请稍候");
        return;
      }
      try {
        if (!(await startBlankCreation())) return;
        switchView("studio");
        const useChatInput = state.layout === "chat" || window.innerWidth <= 960;
        (useChatInput ? $("#scene-input") : $("#wb-scene-input")).focus();
      } catch (err) {
        showToast(err.message);
      }
    });

    const syncSceneInput = (val, sourceId) => {
      if (sourceId !== "scene-input") $("#scene-input").value = val;
      if (sourceId !== "wb-scene-input") $("#wb-scene-input").value = val;
      if (state.creationType === "sticker") state.stickerDraftText = val;
      else state.sceneDraftText = val;
      state.scenePresetId = "free";
      const idle = getIdleSceneDisplay();
      setComposerSlotState("composer-slot-scene", false, idle.chip, "clear-scene-preset-btn");
      $("#wb-scene-preset-label").textContent = idle.wb;
      $("#chip-scene-icon").className = `ph ${idle.icon}`;
      $("#wb-preset-icon").className = `ph ${idle.icon}`;
      $("#wb-scene-preset-trigger").classList.remove("has-active");
      $$("[data-preset-id]").forEach((o) => o.classList.toggle("active", o.dataset.presetId === "free"));
      syncComposerDeckState();
    };
    $("#scene-input").addEventListener("input", (e) => syncSceneInput(e.target.value, "scene-input"));
    $("#wb-scene-input").addEventListener("input", (e) => syncSceneInput(e.target.value, "wb-scene-input"));
    $("#wb-ratio-select").addEventListener("change", (e) => {
      state.ratio = e.target.value;
      if (state.creationType === "sticker") state.stickerRatio = state.ratio;
      else state.sceneRatio = state.ratio;
      syncStudioUI();
    });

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
      if (run.id === "draft") {
        if (e.key === "ArrowUp" || e.key === "ArrowLeft") {
          e.preventDefault();
          switchRunInActiveSession(sess.runs.length - 1);
        }
        return;
      }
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
      if (run.id === "draft") {
        state.draftVersionSessionId = null;
        lastMultiStageSig = "";
        syncStudioUI();
        showToast("已取消新建版本");
        return;
      }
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
      const runVidJobs = [...(state.activeVideoJobs?.values() || [])].filter((vj) => vj.runId === run.id);
      if (runVidJobs.length > 0) {
        for (const vj of runVidJobs) {
          await cancelActiveVideoJob(vj);
          _dropTrackedVideoJob(vj.id);
        }
        if (state.activeVideoJobs.size === 0) stopVideoPolling();
      } else if (state.activeVideoJob && state.activeVideoJob.runId === run.id) {
        await cancelActiveVideoJob(state.activeVideoJob);
        stopVideoPolling();
        state.activeVideoJob = null;
        state.videoJobStartedAt = 0;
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
        const afterSess = getActiveSession();
        if (afterSess && afterSess.runs?.length) {
          switchRunInActiveSession(afterSess.activeRunIndex);
        } else {
          lastMultiStageSig = "";
          syncStudioUI();
        }
        renderHistory();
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

    // Race-free Backend Prompt Enhancer (scene mode only)
    const doEnhance = async () => {
      if (state.creationType === "sticker") return;
      const myToken = ++enhanceToken;
      const startSessionId = state.activeSessionId;
      const origText = $("#scene-input").value;
      $("#enhance-btn").disabled = true;
      $("#wb-enhance-btn").disabled = true;
      try {
        const res = await apiJson("/api/enhance-prompt", {
          method: "POST",
          body: JSON.stringify({
            creationType: state.creationType,
            scene: origText,
            styleMode: state.styleMode,
            worldId: state.styleMode === "world" ? state.worldId : null,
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
    $("#setting-update-check")?.addEventListener("change", (e) => {
      const checked = e.target.checked;
      if (!checked) {
        const banner = $("#update-banner");
        if (banner) banner.hidden = true;
      }
      persistSettingPatch({ update_check_enabled: checked }, () => { e.target.checked = !checked; });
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
        if (serverSettings.cloud_api_key_from_env) {
          showToast("已清除界面保存的密钥（当前仍由 .env 中的 NAIWA_CLOUD_API_KEY 提供，如需彻底移除请编辑 .env）");
        } else {
          showToast("已清除本地保存的云端 API Key");
        }
      } catch (err) {
        showToast(err.message);
      }
    });

    // Persistent stage error diagnostic card actions
    $("#dismiss-error-card-btn")?.addEventListener("click", () => {
      state.lastErrorDiagnostic = null;
      renderErrorDiagnosticCard();
    });
    $("#studio-error-settings-btn")?.addEventListener("click", () => {
      openSettingsAt("engine");
    });
    $("#studio-error-copy-trace-btn")?.addEventListener("click", async () => {
      const diag = state.lastErrorDiagnostic;
      if (!diag?.traceIds) return;
      const lines = Object.entries(diag.traceIds).map(([k, v]) => `${k}: ${v}`).join("\n");
      const text = `错误类型: ${diag.category || "relay"}\n错误说明: ${diag.message || ""}\n${lines}`;
      try {
        await navigator.clipboard.writeText(text);
        showToast("已复制排查凭据，可直接发给平台客服核对记录");
      } catch (_) {
        showToast("当前环境不支持自动复制，请手动截屏保存");
      }
    });

    // 5-in-1 Cloud Config Import
    $("#toggle-cloud-import-btn")?.addEventListener("click", () => {
      const box = $("#cloud-import-box");
      if (!box) return;
      box.hidden = !box.hidden;
      if (!box.hidden) $("#cloud-import-textarea")?.focus();
    });
    $("#cancel-cloud-import-btn")?.addEventListener("click", () => {
      const box = $("#cloud-import-box");
      if (box) box.hidden = true;
    });
    $("#apply-cloud-import-btn")?.addEventListener("click", async () => {
      const raw = ($("#cloud-import-textarea")?.value || "").trim();
      if (!raw) {
        showToast("请先粘贴配置文本（支持 cURL / cherrystudio:// / chatbox:// / NextChat / .env）");
        return;
      }
      const parseBtn = $("#apply-cloud-import-btn");
      if (parseBtn) parseBtn.disabled = true;
      try {
        const parsed = await apiJson("/api/setup/parse-import", {
          method: "POST",
          body: JSON.stringify({ text: raw }),
        });
        const filled = [];
        if (parsed.api_base && $("#cloud-url-input")) {
          $("#cloud-url-input").value = parsed.api_base;
          filled.push("接口地址");
        }
        if (parsed.api_key && $("#cloud-key-input")) {
          $("#cloud-key-input").value = parsed.api_key;
          filled.push("密钥");
        }
        if (parsed.model && $("#cloud-model-input")) {
          $("#cloud-model-input").value = parsed.model;
          filled.push("模型名");
        }
        if (parsed.protocol && $("#cloud-protocol-select")) {
          _setSelectValueSafe($("#cloud-protocol-select"), parsed.protocol, "auto");
          filled.push("接口协议");
        }
        if (parsed.auth_mode && $("#cloud-auth-mode-select")) {
          _setSelectValueSafe($("#cloud-auth-mode-select"), parsed.auth_mode, "auto");
        }
        if (typeof parsed.exact_url === "boolean" && $("#cloud-exact-url-switch")) {
          $("#cloud-exact-url-switch").checked = parsed.exact_url;
        }
        updateCloudEndpointPreview();
        const box = $("#cloud-import-box");
        if (box) box.hidden = true;
        if ($("#cloud-import-textarea")) $("#cloud-import-textarea").value = "";
        const warnText = Array.isArray(parsed.warnings) && parsed.warnings.length
          ? `；注意：${parsed.warnings.join(" / ")}`
          : "";
        showToast(
          filled.length
            ? `已解析填入 ${filled.join("、")}（请点击「测试云端连通」后保存）${warnText}`
            : `未能从文本中识别出接口地址或密钥，请检查粘贴内容${warnText}`
        );
      } catch (err) {
        showToast(err.message);
      } finally {
        if (parseBtn) parseBtn.disabled = false;
      }
    });

    $("#cloud-url-input")?.addEventListener("input", updateCloudEndpointPreview);
    $("#cloud-model-input")?.addEventListener("input", updateCloudEndpointPreview);
    $("#cloud-protocol-select")?.addEventListener("change", () => {
      const pId = $("#cloud-protocol-select")?.value || "auto";
      const protos = presets?.image_models?.protocols || [];
      const meta = protos.find((p) => p.id === pId);
      if (meta) {
        const knownBases = new Set(protos.map((p) => String(p.default_api_base || "").trim()));
        const knownModels = new Set(protos.map((p) => String(p.default_model || "").trim()));
        const uIn = $("#cloud-url-input");
        if (uIn) {
          const curU = (uIn.value || "").trim();
          if (meta.default_api_base) {
            uIn.placeholder = meta.default_api_base;
            if (!curU || knownBases.has(curU)) uIn.value = meta.default_api_base;
          }
        }
        const mIn = $("#cloud-model-input");
        if (mIn) {
          const curM = (mIn.value || "").trim();
          if (meta.default_model) {
            mIn.placeholder = meta.default_model;
            if (!curM || knownModels.has(curM)) mIn.value = meta.default_model;
          }
        }
        const aSel = $("#cloud-auth-mode-select");
        if (aSel && meta.default_auth_mode) {
          _setSelectValueSafe(aSel, meta.default_auth_mode, "auto");
        }
      }
      updateCloudEndpointPreview();
    });
    $("#cloud-exact-url-switch")?.addEventListener("change", updateCloudEndpointPreview);

    $("#save-local-settings-btn")?.addEventListener("click", async () => {
      const patch = {
        local_backend_mode: getSelectedLocalEngineMode(),
        local_qil_path: ($("#local-qil-path-input").value || "").trim(),
        local_sdcpp_path: ($("#local-sdcpp-path-input")?.value || "").trim(),
        local_sdcpp_models_dir: ($("#local-sdcpp-models-dir-input")?.value || "").trim(),
        local_sdcpp_vram_gb: $("#local-sdcpp-vram-select")?.value || "auto",
      };
      try {
        serverSettings = await apiJson("/api/settings", { method: "PUT", body: JSON.stringify(patch) });
        environment = await apiJson("/api/setup/inspect");
        syncEnvironmentUI({ hydrateLocal: true, hydrateCloud: false, hydrateVideo: false });
        showToast("已保存本地引擎设置");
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
        cloud_protocol: $("#cloud-protocol-select")?.value || "auto",
        cloud_auth_mode: $("#cloud-auth-mode-select")?.value || "auto",
        cloud_key_pool_mode: $("#cloud-key-pool-mode-select")?.value || "client_rotate",
        cloud_backup_base: ($("#cloud-backup-url-input")?.value || "").trim(),
        cloud_exact_url: Boolean($("#cloud-exact-url-switch")?.checked) || nextBase.endsWith("#"),
        allow_private_cloud_relay: Boolean($("#allow-private-relay-switch")?.checked),
      };
      if (rawKey) patch.cloud_api_key = rawKey;
      const curMode = getSelectedLocalEngineMode();
      const curQil = ($("#local-qil-path-input").value || "").trim();
      const curSd = ($("#local-sdcpp-path-input")?.value || "").trim();
      const curMd = ($("#local-sdcpp-models-dir-input")?.value || "").trim();
      const curVram = $("#local-sdcpp-vram-select")?.value || "auto";
      if (curMode !== (serverSettings.local_backend_mode || "auto")) patch.local_backend_mode = curMode;
      if (curQil !== (serverSettings.saved_local_qil_path || "")) patch.local_qil_path = curQil;
      if (curSd !== (serverSettings.saved_local_sdcpp_path || "")) patch.local_sdcpp_path = curSd;
      if (curMd !== (serverSettings.saved_local_sdcpp_models_dir || "")) patch.local_sdcpp_models_dir = curMd;
      if (curVram !== (serverSettings.local_sdcpp_vram_gb || "auto")) patch.local_sdcpp_vram_gb = curVram;
      try {
        serverSettings = await apiJson("/api/settings", { method: "PUT", body: JSON.stringify(patch) });
        environment = await apiJson("/api/setup/inspect");
        syncEnvironmentUI({ hydrateLocal: false, hydrateCloud: true, hydrateVideo: false });
        const cResBox = $("#cloud-test-result");
        if (cResBox && /尚未保存/.test(cResBox.textContent || "")) {
          cResBox.textContent = (cResBox.textContent || "").replace(/（测试通过，尚未保存[^）]*）/g, "");
        }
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
      const protoVal = $("#cloud-protocol-select")?.value || "auto";
      const authVal = $("#cloud-auth-mode-select")?.value || "auto";
      const poolVal = $("#cloud-key-pool-mode-select")?.value || "client_rotate";
      const exactVal = Boolean($("#cloud-exact-url-switch")?.checked) || baseVal.endsWith("#");
      const allowLanVal = Boolean($("#allow-private-relay-switch")?.checked);
      const isComfyHint = protoVal === "comfyui" || (protoVal === "auto" && (baseVal.includes(":8188") || /\/prompt\/?$/i.test(baseVal)));
      const keyOptional = protoVal === "pollinations" || isComfyHint || authVal === "none";
      if (!keyVal && !keyOptional && !serverSettings.cloud_api_key_set) {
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
          cloud_protocol: protoVal,
          cloud_auth_mode: authVal,
          cloud_key_pool_mode: poolVal,
          cloud_exact_url: exactVal,
          allow_private_cloud_relay: allowLanVal,
        };
        const res = await apiJson("/api/setup/test-cloud", { method: "POST", body: JSON.stringify(payload) });
        const hasUnsaved = Boolean(
          keyVal
          || baseVal !== (serverSettings.cloud_api_base || "")
          || payload.cloud_model !== (serverSettings.cloud_model || "gpt-image-1")
          || protoVal !== (serverSettings.cloud_protocol || "auto")
          || authVal !== (serverSettings.cloud_auth_mode || "auto")
          || poolVal !== (serverSettings.cloud_key_pool_mode || "client_rotate")
          || (($("#cloud-backup-url-input")?.value || "").trim() !== (serverSettings.cloud_backup_base || ""))
          || exactVal !== Boolean(serverSettings.cloud_exact_url)
          || allowLanVal !== Boolean(serverSettings.allow_private_cloud_relay)
        );
        const unsavedSuffix = res.ok && hasUnsaved ? "（测试通过，尚未保存，请点击「保存引擎配置」）" : "";
        if (resBox) {
          resBox.className = `cloud-test-result ${res.ok ? "ok" : "err"}`;
          resBox.textContent = `${res.message}${unsavedSuffix}`;
        }
        showToast(res.ok ? (hasUnsaved ? "云端接口测试通过（记得点“保存引擎配置”）" : "云端接口连通正常") : res.message);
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
    let ffmpegPollTimer = null;
    let ffmpegPollFailCount = 0;
    let renderFfmpegProgress = () => {};
    let pollFfmpegInstall = () => {};
    const pollLocalInstall = async () => {
      clearTimeout(installPollTimer);
      try {
        const st = await apiJson("/api/setup/install-status");
        installPollFailCount = 0;
        if (st.engine === "ffmpeg") {
          pollFfmpegInstall();
          return;
        }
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
        if (st.engine === "ffmpeg") {
          if (st.running) {
            ffmpegPollFailCount = 0;
            renderFfmpegProgress(st);
            clearTimeout(ffmpegPollTimer);
            ffmpegPollTimer = setTimeout(pollFfmpegInstall, 900);
          } else if (st.status && st.status !== "idle") {
            renderFfmpegProgress(st);
          }
          return;
        }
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

    // Video Interface Settings & FFmpeg Installer
    const getEffectiveSettingsVideoModel = () => {
      const sel = $("#video-model-select");
      const custom = $("#video-custom-model-input");
      return sel?.value === "__custom__" ? (custom?.value || "").trim() : (sel?.value || "").trim();
    };
    const refreshVideoDomainWarn = () => {
      updateVideoDomainWarnBox(
        $("#video-domain-warn"),
        $("#video-provider-select")?.value || "",
        getEffectiveSettingsVideoModel(),
        $("#video-url-input")?.value || ""
      );
    };
    $("#video-provider-select")?.addEventListener("change", () => {
      syncVideoSettingsProviderControls({ keepBase: false, keepModel: false });
    });
    $("#video-region-select")?.addEventListener("change", (e) => {
      const opt = e.target.selectedOptions?.[0];
      const apiBase = opt?.dataset.apiBase || "";
      const urlInput = $("#video-url-input");
      if (urlInput) {
        if (apiBase) urlInput.value = apiBase;
        else {
          urlInput.value = "";
          urlInput.placeholder = opt?.dataset.placeholder || "请输入专属接口地址";
        }
      }
      refreshVideoDomainWarn();
    });
    $("#video-model-select")?.addEventListener("change", (e) => {
      const customInput = $("#video-custom-model-input");
      if (customInput) customInput.hidden = e.target.value !== "__custom__";
      refreshVideoDomainWarn();
    });
    $("#video-custom-model-input")?.addEventListener("input", refreshVideoDomainWarn);
    $("#video-url-input")?.addEventListener("input", () => {
      syncVideoRegionFromUrl();
      refreshVideoDomainWarn();
    });
    $("#toggle-video-import-btn")?.addEventListener("click", () => {
      const box = $("#video-import-box");
      const btn = $("#toggle-video-import-btn");
      if (!box) return;
      box.hidden = !box.hidden;
      if (btn) btn.setAttribute("aria-expanded", String(!box.hidden));
      if (!box.hidden) $("#video-import-textarea")?.focus();
    });
    $("#cancel-video-import-btn")?.addEventListener("click", () => {
      const box = $("#video-import-box");
      const btn = $("#toggle-video-import-btn");
      if (box) box.hidden = true;
      if (btn) btn.setAttribute("aria-expanded", "false");
    });
    $("#apply-video-import-btn")?.addEventListener("click", async () => {
      const raw = ($("#video-import-textarea")?.value || "").trim();
      if (!raw) {
        showToast("请先粘贴视频接口配置文本（支持 cURL / cherrystudio:// / chatbox:// / NextChat / .env）");
        return;
      }
      const parseBtn = $("#apply-video-import-btn");
      if (parseBtn) parseBtn.disabled = true;
      try {
        const parsed = await apiJson("/api/setup/parse-import", {
          method: "POST",
          body: JSON.stringify({ text: raw }),
        });
        const filled = [];
        if (parsed.api_base && $("#video-url-input")) {
          $("#video-url-input").value = parsed.api_base;
          syncVideoRegionFromUrl();
          filled.push("接口地址");
        }
        if (parsed.api_key && $("#video-key-input")) {
          $("#video-key-input").value = parsed.api_key;
          filled.push("密钥");
        }
        if (parsed.model && $("#video-model-select")) {
          const mSel = $("#video-model-select");
          const cIn = $("#video-custom-model-input");
          const matched = Array.from(mSel.options || []).some((o) => o.value === parsed.model);
          if (matched) {
            mSel.value = parsed.model;
            if (cIn) cIn.hidden = true;
          } else {
            mSel.value = "__custom__";
            if (cIn) {
              cIn.value = parsed.model;
              cIn.hidden = false;
            }
          }
          filled.push("模型名");
        }
        if (parsed.auth_mode && $("#video-auth-mode-select")) {
          _setSelectValueSafe($("#video-auth-mode-select"), parsed.auth_mode, "auto");
        }
        if (typeof parsed.exact_url === "boolean" && $("#video-exact-url-switch")) {
          $("#video-exact-url-switch").checked = parsed.exact_url;
        }
        refreshVideoDomainWarn();
        const box = $("#video-import-box");
        const btn = $("#toggle-video-import-btn");
        if (box) box.hidden = true;
        if (btn) btn.setAttribute("aria-expanded", "false");
        if ($("#video-import-textarea")) $("#video-import-textarea").value = "";
        const warnText = Array.isArray(parsed.warnings) && parsed.warnings.length
          ? `；注意：${parsed.warnings.join(" / ")}`
          : "";
        showToast(
          filled.length
            ? `已解析填入 ${filled.join("、")}（请点击「测试视频连通」后保存）${warnText}`
            : `未能从文本中识别出视频接口地址或密钥，请检查粘贴内容${warnText}`
        );
      } catch (err) {
        showToast(err.message);
      } finally {
        if (parseBtn) parseBtn.disabled = false;
      }
    });

    $("#clear-video-key-btn")?.addEventListener("click", async () => {
      try {
        serverSettings = await apiJson("/api/settings", { method: "PUT", body: JSON.stringify({ clear_video_api_key: true }) });
        environment = await apiJson("/api/setup/inspect");
        syncEnvironmentUI({ hydrateLocalCloud: false, hydrateVideo: true });
        const vResBox = $("#video-test-result");
        if (vResBox && /尚未保存/.test(vResBox.textContent || "")) {
          vResBox.textContent = (vResBox.textContent || "").replace(/（测试通过，尚未保存[^）]*）/g, "");
        }
        const resBox = $("#video-test-result");
        if (resBox) resBox.hidden = true;
        if (serverSettings.video_api_key_from_env) {
          showToast("已清除界面保存的密钥（当前仍由 .env 中的 NAIWA_VIDEO_API_KEY 提供，如需彻底移除请编辑 .env）");
        } else {
          showToast("已清除本地保存的视频 API Key");
        }
      } catch (err) {
        showToast(err.message);
      }
    });

    $("#save-video-settings-btn")?.addEventListener("click", async () => {
      const hadKey = Boolean(serverSettings.video_api_key_set);
      const prevBase = serverSettings.video_api_base || "";
      const nextBase = ($("#video-url-input")?.value || "").trim();
      const rawKey = ($("#video-key-input")?.value || "").trim();
      const effModel = getEffectiveSettingsVideoModel();
      if (!nextBase) {
        showToast("请先填写视频接口地址（Base URL）");
        return;
      }
      if (!effModel) {
        showToast("请选择或填写视频模型名称");
        return;
      }
      const patch = {
        video_provider: $("#video-provider-select")?.value || "dashscope_wan",
        video_dialect: $("#video-dialect-select")?.value || "auto",
        video_api_base: nextBase,
        video_backup_base: ($("#video-backup-url-input")?.value || "").trim(),
        video_auth_mode: $("#video-auth-mode-select")?.value || "auto",
        video_key_pool_mode: $("#video-key-pool-mode-select")?.value || "client_rotate",
        video_exact_url: Boolean($("#video-exact-url-switch")?.checked) || nextBase.endsWith("#"),
        allow_private_cloud_relay: Boolean($("#video-allow-private-relay-switch")?.checked ?? $("#allow-private-relay-switch")?.checked),
        video_model: effModel,
        ffmpeg_path: ($("#ffmpeg-path-input")?.value || "").trim(),
      };
      if (rawKey) patch.video_api_key = rawKey;
      try {
        serverSettings = await apiJson("/api/settings", { method: "PUT", body: JSON.stringify(patch) });
        environment = await apiJson("/api/setup/inspect");
        syncEnvironmentUI({ hydrateLocalCloud: false, hydrateVideo: true });
        const vResBox = $("#video-test-result");
        if (vResBox && /尚未保存/.test(vResBox.textContent || "")) {
          vResBox.textContent = (vResBox.textContent || "").replace(/（测试通过，尚未保存[^）]*）/g, "");
        }
        if (hadKey && nextBase !== prevBase && !rawKey && !serverSettings.video_api_key_set) {
          showToast("视频接口地址已变更，为防密钥外泄已自动清空旧密钥，请重新填写");
        } else {
          showToast("已保存视频接口配置");
        }
      } catch (err) {
        showToast(err.message);
      }
    });

    $("#allow-private-relay-switch")?.addEventListener("change", (ev) => {
      const vSw = $("#video-allow-private-relay-switch");
      if (vSw) vSw.checked = Boolean(ev.target?.checked);
    });
    $("#video-allow-private-relay-switch")?.addEventListener("change", (ev) => {
      const iSw = $("#allow-private-relay-switch");
      if (iSw) iSw.checked = Boolean(ev.target?.checked);
    });
    $("#test-video-btn")?.addEventListener("click", async () => {
      const btn = $("#test-video-btn");
      const resBox = $("#video-test-result");
      const provider = $("#video-provider-select")?.value || "dashscope_wan";
      const dialectVal = $("#video-dialect-select")?.value || "auto";
      const authVal = $("#video-auth-mode-select")?.value || "auto";
      const poolVal = $("#video-key-pool-mode-select")?.value || "client_rotate";
      const baseVal = ($("#video-url-input")?.value || "").trim();
      const keyVal = ($("#video-key-input")?.value || "").trim();
      const modelVal = getEffectiveSettingsVideoModel();
      const exactVal = Boolean($("#video-exact-url-switch")?.checked) || baseVal.endsWith("#");
      const allowLanVal = Boolean($("#video-allow-private-relay-switch")?.checked ?? $("#allow-private-relay-switch")?.checked);
      if (!baseVal) {
        showToast("请先填写视频接口地址");
        return;
      }
      if (!keyVal && authVal !== "none" && !serverSettings.video_api_key_set) {
        showToast("请先填写视频 API Key 后再测试连通");
        return;
      }
      btn.disabled = true;
      if (resBox) {
        resBox.hidden = false;
        resBox.className = "cloud-test-result";
        resBox.textContent = "正在测试视频接口连通与密钥有效性…";
      }
      try {
        const res = await apiJson("/api/setup/test-video", {
          method: "POST",
          body: JSON.stringify({
            video_provider: provider,
            video_dialect: dialectVal,
            video_auth_mode: authVal,
            video_key_pool_mode: poolVal,
            video_exact_url: exactVal,
            allow_private_cloud_relay: allowLanVal,
            video_api_base: baseVal,
            video_model: modelVal,
            video_api_key: keyVal,
          }),
        });
        const hasUnsaved = Boolean(
          keyVal
          || provider !== (serverSettings.video_provider || "dashscope_wan")
          || baseVal !== (serverSettings.video_api_base || "")
          || modelVal !== (serverSettings.video_model || "")
          || dialectVal !== (serverSettings.video_dialect || "auto")
          || authVal !== (serverSettings.video_auth_mode || "auto")
          || exactVal !== Boolean(serverSettings.video_exact_url)
        );
        const unsavedSuffix = res.ok && hasUnsaved ? "（测试通过，尚未保存，请点击「保存视频配置」）" : "";
        if (resBox) {
          resBox.className = `cloud-test-result ${res.ok ? "ok" : "err"}`;
          resBox.textContent = `${res.message}${unsavedSuffix}`;
        }
        showToast(res.ok ? (hasUnsaved ? "视频接口测试通过（记得点“保存视频配置”）" : "视频接口连通正常") : res.message);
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

    renderFfmpegProgress = (st) => {
      const wrap = $("#ffmpeg-install-progress-wrap");
      const txt = $("#ffmpeg-install-status-text");
      const pctEl = $("#ffmpeg-install-pct");
      const barEl = $("#ffmpeg-install-bar-fill");
      const startBtn = $("#install-ffmpeg-btn");
      const cancelBtn = $("#cancel-ffmpeg-install-btn");
      if (wrap) wrap.hidden = false;
      const pct = Math.max(0, Math.min(100, Number(st.progressPct) || 0));
      if (txt) txt.textContent = st.error ? `${st.stageText}：${st.error}` : (st.stageText || "正在安装 FFmpeg…");
      if (pctEl) pctEl.textContent = `${pct}%`;
      if (barEl) barEl.style.inlineSize = `${pct}%`;
      if (startBtn) startBtn.disabled = Boolean(st.running);
      if (cancelBtn) cancelBtn.hidden = !st.running;
    };
    pollFfmpegInstall = async () => {
      clearTimeout(ffmpegPollTimer);
      try {
        const st = await apiJson("/api/setup/install-status");
        ffmpegPollFailCount = 0;
        if (st.engine !== "ffmpeg") {
          if ($("#install-ffmpeg-btn")) $("#install-ffmpeg-btn").disabled = false;
          if ($("#cancel-ffmpeg-install-btn")) $("#cancel-ffmpeg-install-btn").hidden = true;
          return;
        }
        renderFfmpegProgress(st);
        if (st.running) {
          ffmpegPollTimer = setTimeout(pollFfmpegInstall, 900);
          return;
        }
        if (st.status === "completed" && st.ffmpegPath) {
          serverSettings = await apiJson("/api/settings", {
            method: "PUT",
            body: JSON.stringify({ ffmpeg_path: st.ffmpegPath }),
          });
        }
        environment = await apiJson("/api/setup/inspect");
        syncEnvironmentUI({ hydrateLocalCloud: false, hydrateVideo: true });
        const vResBox = $("#video-test-result");
        if (vResBox && /尚未保存/.test(vResBox.textContent || "")) {
          vResBox.textContent = (vResBox.textContent || "").replace(/（测试通过，尚未保存[^）]*）/g, "");
        }
        showToast(st.error || st.stageText || "FFmpeg 安装已结束");
      } catch (err) {
        ffmpegPollFailCount += 1;
        if (ffmpegPollFailCount <= 3) {
          ffmpegPollTimer = setTimeout(pollFfmpegInstall, 1200);
          return;
        }
        if ($("#install-ffmpeg-btn")) $("#install-ffmpeg-btn").disabled = false;
        if ($("#cancel-ffmpeg-install-btn")) $("#cancel-ffmpeg-install-btn").hidden = true;
        showToast(`查询 FFmpeg 安装进度失败：${err.message}`);
      }
    };
    $("#browse-ffmpeg-btn")?.addEventListener("click", async () => {
      const api = getDesktopApi();
      if (!api || typeof api.pick_ffmpeg_file !== "function") return;
      try {
        const picked = await api.pick_ffmpeg_file();
        if (!picked) return;
        const input = $("#ffmpeg-path-input");
        if (input) input.value = picked;
        showToast("已选择 FFmpeg 路径，请点击「保存视频配置」生效");
      } catch (err) {
        showToast(err.message);
      }
    });
    $("#install-ffmpeg-btn")?.addEventListener("click", async () => {
      clearTimeout(ffmpegPollTimer);
      ffmpegPollFailCount = 0;
      try {
        await apiJson("/api/setup/install-ffmpeg", { method: "POST", body: "{}" });
        showToast("已启动精简版 FFmpeg 下载安装");
        pollFfmpegInstall();
      } catch (err) {
        showToast(err.message);
      }
    });
    $("#cancel-ffmpeg-install-btn")?.addEventListener("click", async () => {
      try {
        await apiJson("/api/setup/install-cancel", { method: "POST", body: "{}" });
      } catch (err) {
        showToast(err.message);
      }
    });

    // Video Generation Entry Buttons (4 entry points)
    $("#open-video-gen-stage-btn")?.addEventListener("click", () => {
      const it = getActiveRun().items?.[0];
      openVideoGenDialog(it && !isVideoWork(it) ? it.id : null);
    });
    $("#open-video-detail-stage-btn")?.addEventListener("click", () => {
      const it = getActiveRun().items?.[0];
      if (it) openWorkDetail(it.id, [it.id]);
    });
    $("#multi-focus-video-btn")?.addEventListener("click", () => {
      const it = getActiveRun().items?.[state.multiFocusIndex];
      openVideoGenDialog(it && !isVideoWork(it) ? it.id : null);
    });
    $("#work-detail-video-btn")?.addEventListener("click", () => {
      const w = findWorkById(state.activeDetailWorkId);
      if (w && !isVideoWork(w.item)) openVideoGenDialog(w.id);
    });

    // Work Detail Video Controls & Pause on Close
    $("#work-detail-dialog")?.addEventListener("close", () => {
      const v = $("#work-detail-video");
      if (v) v.pause();
    });
    $$("#detail-media-mode-seg .mini-seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.disabled) return;
        state.detailMediaMode = btn.dataset.mediaMode || "mp4";
        syncWorkDetailDialog();
      });
    });
    $("#clip-gif-submit-btn")?.addEventListener("click", clipWorkToGif);

    // Dynamic Video Generation Modal Controls
    $$("#vgen-mode-seg [data-vgen-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.disabled) return;
        state.vgenMode = btn.dataset.vgenMode || "i2v";
        syncVideoGenModal();
      });
    });
    $("#vgen-provider-select")?.addEventListener("change", () => {
      populateVgenModels("");
      syncVideoGenModal();
    });
    $("#vgen-model-select")?.addEventListener("change", (e) => {
      const customInput = $("#vgen-custom-model-input");
      if (customInput) customInput.hidden = e.target.value !== "__custom__";
      syncVideoGenModal();
    });
    $("#vgen-custom-model-input")?.addEventListener("input", () => updateVgenDynamicReadouts());
    $("#vgen-last-frame-select")?.addEventListener("change", (e) => {
      const img = $("#vgen-last-frame-img");
      const w = e.target.value ? findWorkById(e.target.value) : null;
      if (img) {
        if (w) { img.src = getWorkDisplayUrl(w.item); img.hidden = false; }
        else { img.hidden = true; img.removeAttribute("src"); }
      }
    });
    const parseVgenDurInput = (val) => {
      const spec = getVideoModelMeta(
        $("#vgen-provider-select")?.value || state.vgenProvider,
        getEffectiveVgenModel()
      );
      const minD = Number(spec?.min_duration) || 1;
      const n = Number(val);
      return Number.isFinite(n) ? n : minD;
    };
    $("#vgen-dur-range")?.addEventListener("input", (e) => {
      state.vgenDurationSec = parseVgenDurInput(e.target.value);
      syncRangeTrackVars(e.target);
      updateVgenDynamicReadouts();
    });
    $("#vgen-dur-input")?.addEventListener("input", (e) => {
      if (String(e.target.value ?? "").trim() === "") return;
      state.vgenDurationSec = parseVgenDurInput(e.target.value);
      updateVgenDynamicReadouts({ syncDurInputValue: false });
    });
    $("#vgen-dur-input")?.addEventListener("change", (e) => {
      state.vgenDurationSec = parseVgenDurInput(e.target.value);
      updateVgenDynamicReadouts({ syncDurInputValue: true });
    });
    $("#vgen-resolution-select")?.addEventListener("change", syncVideoGenModal);
    $("#vgen-ratio-select")?.addEventListener("change", () => updateVgenDynamicReadouts());
    $("#vgen-audio-switch")?.addEventListener("change", () => updateVgenDynamicReadouts());
    $("#vgen-autogif-switch")?.addEventListener("change", () => { state.vgenAutoGifTouched = true; });
    $("#vgen-open-settings-btn")?.addEventListener("click", () => {
      closeDialogSmooth($("#video-gen-dialog"));
      openSettingsAt("engine");
    });
    $("#vgen-warn-open-settings-btn")?.addEventListener("click", () => {
      closeDialogSmooth($("#video-gen-dialog"));
      openSettingsAt("engine");
    });
    $("#vgen-submit-btn")?.addEventListener("click", submitVideoGeneration);

    // Onboarding Wizard (2 Routes: Local / Cloud)
    let userPickedOnboardRoute = false;
    let onboardOpenSeq = 0;
    const selectOnboardRoute = (route) => {
      $$("[data-onboard-route]").forEach((x) => x.classList.toggle("active", x.dataset.onboardRoute === route));
    };
    const openOnboarding = async () => {
      const myOpenSeq = ++onboardOpenSeq;
      userPickedOnboardRoute = false;
      closeDialogSmooth($("#settings-dialog"));
      $("#onboard-progress-box").hidden = true;
      $("#start-onboard-btn").disabled = false;
      openDialogModal($("#onboarding-dialog"));
      try {
        const freshEnv = await apiJson("/api/setup/inspect");
        if (myOpenSeq !== onboardOpenSeq || !$("#onboarding-dialog").open) return;
        environment = freshEnv;
        syncEnvironmentUI(false);
        const defaultRoute = environment.local_ready
          ? "local"
          : environment.cloud_configured
            ? "cloud"
            : environment.can_run_local
              ? "local"
              : "cloud";
        if (!userPickedOnboardRoute) selectOnboardRoute(defaultRoute);
      } catch (err) {
        if (myOpenSeq !== onboardOpenSeq || !$("#onboarding-dialog").open) return;
        $("#onboard-scan-gpu").textContent = "检测失败";
        $("#onboard-scan-engine").textContent = err.message;
      }
    };
    $("#open-onboarding-btn").addEventListener("click", openOnboarding);
    $("#reopen-onboarding-btn").addEventListener("click", openOnboarding);
    const exportDiagBtn = $("#export-diagnostics-btn");
    if (exportDiagBtn) exportDiagBtn.addEventListener("click", exportDiagnosticsZip);
    $$("[data-onboard-route]").forEach((c) => c.addEventListener("click", () => {
      userPickedOnboardRoute = true;
      selectOnboardRoute(c.dataset.onboardRoute);
    }));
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
        if (state.creationType === "sticker") {
          state.stickerDraftText = $("#scene-input").value;
          state.creationType = "scene";
          state.ratio = state.sceneRatio || "3:4";
          $("#scene-input").value = state.sceneDraftText || "";
          $("#wb-scene-input").value = state.sceneDraftText || "";
        }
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

