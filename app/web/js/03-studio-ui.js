"use strict";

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
    const isVid = Boolean(job && (job.jobType === "video" || state.activeVideoJobs?.has(job.id) || job === state.activeVideoJob));
    const startedAt = isVid
      ? (videoJobStartedAts.get(job.id) || state.videoJobStartedAt)
      : (typeof imageJobStartedAts !== "undefined" && imageJobStartedAts instanceof Map && imageJobStartedAts.get(job.id)
        ? imageJobStartedAts.get(job.id)
        : (Number(job.createdAt) > 0 ? Math.round(Number(job.createdAt) * 1000) : state.jobStartedAt));
    if (isMultiStage) {
      const banner = $("#multi-streaming-banner");
      banner.hidden = false;
      $("#multi-streaming-text").textContent = `${job.stageText || "正在生成…"}${formatElapsed(startedAt)}`;
      const overallPct = Math.min(
        98,
        Math.round(
          ((job.completedCount + job.stepCurrent / Math.max(1, job.stepTotal)) / Math.max(1, job.totalCount)) * 100
        )
      );
      $("#multi-streaming-fill").style.inlineSize = `${Math.max(5, overallPct)}%`;
    } else {
      const emptyPlaceholder = $("#empty-stage-placeholder");
      const blankT2vBtn = $("#blank-t2v-btn");
      const artworkFrame = $("#artwork-frame");
      if (emptyPlaceholder) emptyPlaceholder.hidden = true;
      if (blankT2vBtn) blankT2vBtn.hidden = true;
      if (artworkFrame) artworkFrame.hidden = false;
      const singleOverlay = $("#gen-progress-overlay");
      singleOverlay.hidden = false;
      const pct = job.stepTotal > 0 ? Math.max(8, Math.round((job.stepCurrent / job.stepTotal) * 100)) : 12;
      $("#progress-step").textContent = `${job.stageText || "正在生成…"}${formatElapsed(startedAt)}`;
      $("#progress-bar-fill").style.inlineSize = `${pct}%`;
      _syncCancelButtonState($("#single-cancel-gen-btn"), job.id, job);
    }
  }

  const ERROR_CATEGORY_LABELS = {
    auth: "密钥或权限",
    billing: "额度不足",
    rate_limit: "请求过频",
    network: "网络或代理",
    timeout: "等待超时",
    payload: "参数不匹配",
    config: "配置有误",
    safety: "内容审核",
    deprecated: "接口已下线",
    relay: "中转站异常",
  };

  function renderErrorDiagnosticCard() {
    const card = $("#studio-error-card");
    const badge = $("#studio-error-badge");
    const msgEl = $("#studio-error-msg");
    const copyBtn = $("#studio-error-copy-trace-btn");
    if (!card) return;
    const diag = typeof getSessionError === "function"
      ? getSessionError(state.activeSessionId)
      : state.lastErrorDiagnostic;
    if (!diag || !diag.message) {
      card.hidden = true;
      if (typeof _renderToastStack === "function") _renderToastStack();
      return;
    }
    if (diag.sessionId && state.activeSessionId && diag.sessionId !== state.activeSessionId) {
      card.hidden = true;
      if (typeof _renderToastStack === "function") _renderToastStack();
      return;
    }
    if (badge) badge.textContent = ERROR_CATEGORY_LABELS[diag.category] || "接口异常";
    if (msgEl) msgEl.textContent = String(diag.message);
    const hasTraces = diag.traceIds && typeof diag.traceIds === "object" && Object.keys(diag.traceIds).length > 0;
    if (copyBtn) copyBtn.hidden = !hasTraces;
    card.hidden = false;
    if (typeof _renderToastStack === "function") _renderToastStack();
  }

  function _syncCancelButtonState(btn, jobId, jobObj = null) {
    if (!btn) return;
    const effJob = jobObj || (jobId
      ? (state.activeVideoJobs?.get(jobId) || state.activeImageJobs?.get(jobId) || (state.activeJob?.id === jobId ? state.activeJob : null))
      : null);
    const isCancelling = Boolean(
      (jobId && state.cancellingJobIds?.has(jobId)) ||
      effJob?.cancelRequested === true ||
      effJob?.status === "cancelling"
    );
    btn.disabled = isCancelling;
    if (btn.id === "single-cancel-gen-btn") {
      btn.textContent = isCancelling ? "取消中…" : "取消生成";
    } else {
      btn.textContent = isCancelling ? "取消中…" : "取消";
    }
  }

  function syncStudioUI() {
    if (!characters.length || !styleWorlds.length) return;
    const chars = getSelectedChars();
    const run = getActiveRun();
    const activeImgRunJob = typeof getActiveImageJobForRun === "function"
      ? getActiveImageJobForRun(run.id)
      : ((isJobRunningStatus(state.activeJob) && !state.activeJob.rerollWorkId && state.activeJob.runId === run.id) ? state.activeJob : null);
    const activeRerollRunJob = typeof getActiveRerollJobForRun === "function"
      ? getActiveRerollJobForRun(run)
      : ((isJobRunningStatus(state.activeJob) && state.activeJob.rerollWorkId && (run.items || []).some((it) => it.id === state.activeJob.rerollWorkId)) ? state.activeJob : null);
    const activeVidJob = getActiveVideoJobForRun(run.id);
    const activeJob = activeVidJob || activeImgRunJob || activeRerollRunJob || null;
    const activeStartedAt = (activeJob && activeJob === activeVidJob)
      ? (videoJobStartedAts.get(activeVidJob.id) || state.videoJobStartedAt)
      : (activeJob && typeof imageJobStartedAts !== "undefined" && imageJobStartedAts instanceof Map && imageJobStartedAts.get(activeJob.id)
        ? imageJobStartedAts.get(activeJob.id)
        : (activeJob && Number(activeJob.createdAt) > 0 ? Math.round(Number(activeJob.createdAt) * 1000) : state.jobStartedAt));
    const isRunningThisRun = Boolean(activeVidJob || activeImgRunJob);
    const isRerollingInRun = Boolean(!isRunningThisRun && activeRerollRunJob);
    let queuedJobIdForRun = null;
    if (!isRunningThisRun && !isRerollingInRun && !run.items.length && run.id && run.id !== "empty" && run.id !== "draft" && queuedJobRunIds instanceof Map) {
      for (const [jid, rid] of queuedJobRunIds.entries()) {
        if (rid === run.id) {
          queuedJobIdForRun = jid;
          break;
        }
      }
    }
    const isQueuedEmptyRun = Boolean(queuedJobIdForRun);
    const sessionDiag = typeof getSessionError === "function"
      ? getSessionError(state.activeSessionId)
      : state.lastErrorDiagnostic;

    // Explicit finite stage state machine (CS-UX-20)
    if (isRunningThisRun || isRerollingInRun || isQueuedEmptyRun) {
      state.stageState = (activeJob?.status === "cancelling" || activeJob?.cancelRequested === true) ? "cancelled" : "awaiting";
    } else if (run.items.length > 0) {
      state.stageState = "ready";
    } else if (sessionDiag && (!sessionDiag.sessionId || sessionDiag.sessionId === state.activeSessionId)) {
      state.stageState = "failed";
    } else {
      state.stageState = "idle";
    }

    renderConflictBanner();
    renderErrorDiagnosticCard();

    const plannedTotal = isRunningThisRun ? activeJob.totalCount : run.items.length;
    const isMultiStage = plannedTotal > 1 || run.items.length > 1;

    $("#single-artwork-card").hidden = isMultiStage;
    $("#batch-artwork-stage").hidden = !isMultiStage;

    if (isMultiStage) {
      // E2E-05: Always reset hidden single-artwork progress overlay when switching to multi-image stage!
      const singleOverlay = $("#gen-progress-overlay");
      if (singleOverlay) singleOverlay.hidden = true;
      _syncCancelButtonState($("#multi-cancel-gen-btn"), isRunningThisRun || isRerollingInRun ? activeJob?.id : null, activeJob);
      renderMultiStage(run, isRunningThisRun || isRerollingInRun ? activeJob : null);
    } else {
      lastMultiStageSig = "";
      const item = run.items[0];
      const isGeneratingSingle = isRunningThisRun || isRerollingInRun;
      const isIdleEmpty = !item && !isGeneratingSingle && !isQueuedEmptyRun;
      const emptyPlaceholder = $("#empty-stage-placeholder");
      const artworkFrame = $("#artwork-frame");
      const actionBar = $("#single-artwork-actions");
      const stageImg = $("#stage-image");
      const stageVideo = $("#stage-video");
      const starBtn = $("#star-run-btn");
      const capBtn = $("#open-post-caption-btn");
      const vidGenBtn = $("#open-video-gen-stage-btn");
      const vidDetailBtn = $("#open-video-detail-stage-btn");
      const regenBtn = $("#regenerate-btn");
      const revealBtn = $("#reveal-stage-btn");
      const copyBtn = $("#copy-stage-btn");
      const dlOrigBtn = $("#download-orig-stage-btn");
      const dlBtn = $("#download-stage-btn");

      if (emptyPlaceholder) emptyPlaceholder.hidden = !isIdleEmpty;
      const blankT2vBtn = $("#blank-t2v-btn");
      if (blankT2vBtn) blankT2vBtn.hidden = !isIdleEmpty;
      artworkFrame.hidden = isIdleEmpty;
      if (actionBar) actionBar.hidden = !item;

      if (item) {
        const isVid = isVideoWork(item);
        const dlInfo = getWorkDownloadInfo(item);
        const hasCap = getWorkCaptionActive(item);
        artworkFrame.classList.remove("is-empty-stage");
        if (isVid) {
          const vidUrl = dlInfo.href;
          const rawPoster = String(item.captionedImage || item.poster || item.image || "").trim();
          stageImg.hidden = true;
          stageImg.removeAttribute("src");
          $("#caption-overlay").hidden = true;
          if (stageVideo) {
            stageVideo.preload = "metadata";
            if (stageVideo.dataset.currentSrc !== vidUrl) {
              stageVideo.src = vidUrl;
              stageVideo.dataset.currentSrc = vidUrl;
            }
            const safePoster = rawPoster ? safeAssetUrl(rawPoster, "") : "";
            if (safePoster) stageVideo.poster = safePoster;
            else stageVideo.removeAttribute("poster");
            stageVideo.hidden = !vidUrl;
          }
          if (vidGenBtn) vidGenBtn.hidden = true;
          if (vidDetailBtn) vidDetailBtn.hidden = false;
          if (copyBtn) copyBtn.hidden = true;
          if (regenBtn) regenBtn.hidden = true;
          if (dlOrigBtn) {
            const origInfo = item.captionedVideo ? getWorkDownloadInfo(item, { preferOrig: true }) : null;
            if (origInfo?.href) {
              dlOrigBtn.hidden = false;
              dlOrigBtn.href = origInfo.href;
              dlOrigBtn.download = origInfo.filename;
              dlOrigBtn.dataset.workId = item.id;
              dlOrigBtn.dataset.preferOrig = "true";
            } else {
              dlOrigBtn.hidden = true;
              dlOrigBtn.removeAttribute("href");
              delete dlOrigBtn.dataset.workId;
            }
          }
        } else {
          if (stageVideo) {
            stageVideo.pause();
            stageVideo.hidden = true;
            stageVideo.removeAttribute("src");
            stageVideo.dataset.currentSrc = "";
          }
          stageImg.src = dlInfo.href;
          stageImg.hidden = false;
          if (vidGenBtn) vidGenBtn.hidden = false;
          if (vidDetailBtn) vidDetailBtn.hidden = true;
          if (copyBtn) { copyBtn.hidden = false; copyBtn.disabled = false; }
          if (regenBtn) regenBtn.hidden = false;
          if (dlOrigBtn) {
            dlOrigBtn.hidden = !item.captionedImage;
            if (item.captionedImage) {
              const origInfo = getWorkDownloadInfo(item, { preferOrig: true });
              dlOrigBtn.href = origInfo.href;
              dlOrigBtn.download = origInfo.filename;
              dlOrigBtn.dataset.workId = item.id;
              dlOrigBtn.dataset.preferOrig = "true";
            } else {
              dlOrigBtn.removeAttribute("href");
              delete dlOrigBtn.dataset.workId;
            }
          }
          applyCaptionOverlay($("#caption-overlay"), item);
        }
        if (dlInfo.href) {
          dlBtn.href = dlInfo.href;
          dlBtn.download = dlInfo.filename;
          dlBtn.dataset.workId = item.id;
          dlBtn.dataset.preferOrig = "false";
          dlBtn.classList.remove("disabled");
          dlBtn.removeAttribute("aria-disabled");
        } else {
          dlBtn.removeAttribute("href");
          delete dlBtn.dataset.workId;
          dlBtn.classList.add("disabled");
          dlBtn.setAttribute("aria-disabled", "true");
        }
        if (revealBtn) revealBtn.hidden = !desktopCapabilities.canRevealWork;
        starBtn.disabled = false;
        capBtn.disabled = false;
        capBtn.classList.toggle("has-caption", hasCap);
        starBtn.classList.toggle("starred", !!item.starred);
      } else {
        artworkFrame.classList.add("is-empty-stage");
        stageImg.removeAttribute("src");
        stageImg.hidden = true;
        if (stageVideo) {
          stageVideo.pause();
          stageVideo.hidden = true;
          stageVideo.removeAttribute("src");
          stageVideo.dataset.currentSrc = "";
        }
        $("#caption-overlay").hidden = true;
        starBtn.disabled = true;
        starBtn.classList.remove("starred");
        capBtn.disabled = true;
        capBtn.classList.remove("has-caption");
        if (vidGenBtn) vidGenBtn.hidden = true;
        if (vidDetailBtn) vidDetailBtn.hidden = true;
        if (revealBtn) revealBtn.hidden = true;
        if (copyBtn) copyBtn.disabled = true;
        if (dlOrigBtn) {
          dlOrigBtn.hidden = true;
          dlOrigBtn.removeAttribute("href");
          delete dlOrigBtn.dataset.workId;
        }
        dlBtn.removeAttribute("href");
        delete dlBtn.dataset.workId;
        dlBtn.classList.add("disabled");
        dlBtn.setAttribute("aria-disabled", "true");
      }

      const singleOverlay = $("#gen-progress-overlay");
      const singleCancelBtn = $("#single-cancel-gen-btn");
      if (isGeneratingSingle) {
        singleOverlay.hidden = false;
        const pct = activeJob.stepTotal > 0 ? Math.max(8, Math.round((activeJob.stepCurrent / activeJob.stepTotal) * 100)) : 12;
        $("#progress-step").textContent = `${activeJob.stageText || "正在生成…"}${formatElapsed(activeStartedAt)}`;
        $("#progress-bar-fill").style.inlineSize = `${pct}%`;
        if (singleCancelBtn) delete singleCancelBtn.dataset.queuedJobId;
        _syncCancelButtonState(singleCancelBtn, activeJob.id, activeJob);
      } else if (isQueuedEmptyRun) {
        singleOverlay.hidden = false;
        $("#progress-step").textContent = "排队等待中…";
        $("#progress-bar-fill").style.inlineSize = "6%";
        if (singleCancelBtn) singleCancelBtn.dataset.queuedJobId = queuedJobIdForRun;
        _syncCancelButtonState(singleCancelBtn, queuedJobIdForRun);
      } else {
        singleOverlay.hidden = true;
        if (singleCancelBtn) delete singleCancelBtn.dataset.queuedJobId;
        _syncCancelButtonState(singleCancelBtn, null);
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

    const isSticker = state.creationType === "sticker";
    const ctMeta = creationTypes.find((t) => t.id === state.creationType) || {
      id: state.creationType,
      label: isSticker ? "纯白表情包" : "场景画作",
      icon: isSticker ? "ph-smiley-sticker" : "ph-image-square",
    };
    if ($("#chat-creation-type-label")) $("#chat-creation-type-label").textContent = ctMeta.label;
    if ($("#chat-creation-type-icon")) $("#chat-creation-type-icon").className = `ph ${ctMeta.icon}`;
    if ($("#creation-type-trigger")) $("#creation-type-trigger").classList.toggle("has-active", isSticker);
    $$("[data-creation-type]").forEach((el) => {
      const act = el.dataset.creationType === state.creationType;
      el.classList.toggle("active", act);
      el.setAttribute("aria-pressed", String(act));
    });

    if ($("#composer-slot-style")) $("#composer-slot-style").hidden = isSticker;
    if ($("#composer-slot-scene")) $("#composer-slot-scene").hidden = isSticker;
    if ($("#composer-deck-grid")) $("#composer-deck-grid").dataset.cols = isSticker ? "2" : "4";
    if ($("#wb-style-section")) $("#wb-style-section").hidden = isSticker;
    if ($("#wb-scene-section")) $("#wb-scene-section").hidden = isSticker;
    if ($("#enhance-btn")) $("#enhance-btn").hidden = isSticker;
    if ($("#wb-enhance-btn")) $("#wb-enhance-btn").hidden = isSticker;
    if ($("#wb-desc-title")) $("#wb-desc-title").textContent = isSticker ? "动作与装扮补充" : "画面描述";
    const descPlaceholder = isSticker
      ? "描述角色的动作、表情、装扮或随身道具…"
      : "描述你想生成的画面；选中多个角色时，将用同一套参数一次性生成整套角色图…";
    const wbPlaceholder = isSticker
      ? "描述角色的动作、表情、装扮或随身道具…"
      : "描述想生成的环境、动作与氛围…";
    if ($("#scene-input").placeholder !== descPlaceholder) $("#scene-input").placeholder = descPlaceholder;
    if ($("#wb-scene-input").placeholder !== wbPlaceholder) $("#wb-scene-input").placeholder = wbPlaceholder;

    const styleScopedScenes = getStyleScopedScenes();
    const preset = styleScopedScenes.find((p) => p.id === state.scenePresetId) || styleScopedScenes[0];
    if (preset) {
      if (state.scenePresetId !== preset.id) state.scenePresetId = preset.id;
      const isCustomScene = preset.id === "free";
      const idle = isCustomScene ? getIdleSceneDisplay() : null;
      setComposerSlotState("composer-slot-scene", !isCustomScene, isCustomScene ? idle.chip : preset.label, "clear-scene-preset-btn");
      $("#wb-scene-preset-label").textContent = isCustomScene ? idle.wb : preset.label;
      const iconCls = `ph ${isCustomScene ? idle.icon : preset.icon || "ph-pencil-simple"}`;
      $("#chip-scene-icon").className = iconCls;
      $("#wb-preset-icon").className = iconCls;
      $("#wb-scene-preset-trigger").classList.toggle("has-active", !isCustomScene);
      $$("[data-preset-id]").forEach((o) => o.classList.toggle("active", o.dataset.presetId === preset.id));
    }

    const action = actionPresets.find((a) => a.id === state.actionPresetId) || actionPresets[0];
    if (action) {
      const hasAction = action.id !== "none";
      setComposerSlotState("composer-slot-action", hasAction, hasAction ? action.label : "动作与表情", "clear-action-preset-btn");
      $("#wb-action-label").textContent = action.label;
      const actCls = `ph ${action.icon || "ph-user"}`;
      $("#chip-action-icon").className = actCls;
      $("#wb-action-icon").className = actCls;
      $("#wb-action-preset-trigger").classList.toggle("has-active", hasAction);
      $$("[data-action-id]").forEach((o) => o.classList.toggle("active", o.dataset.actionId === action.id));
    }

    const outfit = outfitPresets.find((o) => o.id === state.outfitPresetId) || outfitPresets[0];
    if (outfit) {
      const hasOutfit = outfit.id !== "none";
      setComposerSlotState("composer-slot-outfit", hasOutfit, hasOutfit ? outfit.label : "装扮与道具", "clear-outfit-preset-btn");
      if ($("#wb-outfit-label")) $("#wb-outfit-label").textContent = outfit.label;
      const outCls = `ph ${outfit.icon || "ph-t-shirt"}`;
      if ($("#chip-outfit-icon")) $("#chip-outfit-icon").className = hasOutfit ? outCls : "ph ph-t-shirt";
      if ($("#wb-outfit-icon")) $("#wb-outfit-icon").className = hasOutfit ? outCls : "ph ph-t-shirt";
      if ($("#wb-outfit-preset-trigger")) $("#wb-outfit-preset-trigger").classList.toggle("has-active", hasOutfit);
      $$("[data-outfit-id]").forEach((o) => o.classList.toggle("active", o.dataset.outfitId === outfit.id));
    }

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
      const isVidRun = Boolean(runningJob.jobType === "video" || state.activeVideoJobs?.has(runningJob.id));
      const runStartedAt = isVidRun
        ? (videoJobStartedAts.get(runningJob.id) || state.videoJobStartedAt)
        : (typeof imageJobStartedAts !== "undefined" && imageJobStartedAts instanceof Map && imageJobStartedAts.get(runningJob.id)
          ? imageJobStartedAts.get(runningJob.id)
          : (Number(runningJob.createdAt) > 0 ? Math.round(Number(runningJob.createdAt) * 1000) : state.jobStartedAt));
      banner.hidden = false;
      $("#multi-streaming-text").textContent = `${runningJob.stageText || "正在生成…"}${formatElapsed(runStartedAt)}`;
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
      canReveal: Boolean(desktopCapabilities.canRevealWork),
      namingPreset: storageInfo?.namingPreset || "",
      customTpl: storageInfo?.customNamingTemplate || "",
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
      const isStreamingRun = Boolean(runningJob && !runningJob.rerollWorkId);
      const isAnyRerollInRun = Boolean(runningJob && runningJob.rerollWorkId);
      const disableReroll = isRerollingThis || isStreamingRun || isAnyRerollInRun;
      const card = document.createElement("article");
      card.className = `batch-item-card${idx === state.multiFocusIndex ? " focused" : ""}`;
      const dlInfo = getWorkDownloadInfo(item);
      const dlAttrHtml = dlInfo.href
        ? `href="${escHtml(dlInfo.href)}" download="${escHtml(dlInfo.filename)}" data-save-work="${escHtml(item.id)}"`
        : `aria-disabled="true"`;
      const revealBtnHtml = desktopCapabilities.canRevealWork
        ? `<button type="button" class="icon-btn icon-btn-sm" data-reveal-item="${escHtml(item.id)}" title="在文件夹中显示" aria-label="在文件夹中显示 ${escHtml(cardTitle)}"><svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 4.5A1.5 1.5 0 0 1 3.5 3h3l1.3 1.5h4.7A1.5 1.5 0 0 1 14 6v5.5a1.5 1.5 0 0 1-1.5 1.5h-9A1.5 1.5 0 0 1 2 11.5v-7Z"/><path d="M6.5 9.5 10 6m0 0H7.5M10 6v2.5"/></svg></button>`
        : "";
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
            <button type="button" class="icon-btn icon-btn-sm" data-reroll-item="${escHtml(item.id)}" title="单张重抽" aria-label="重抽 ${escHtml(cardTitle)}" ${disableReroll ? "disabled" : ""}>
              <i class="ph ph-arrows-clockwise" aria-hidden="true"></i>
            </button>
            ${revealBtnHtml}
            <a class="icon-btn icon-btn-sm${dlInfo.href ? "" : " disabled"}" ${dlAttrHtml} title="保存此张" aria-label="保存 ${escHtml(cardTitle)}">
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
    $$("#batch-stage-grid [data-reveal-item]").forEach((btn) => btn.addEventListener("click", () => {
      if (typeof revealWorkInFolder === "function") revealWorkInFolder(btn.dataset.revealItem, false);
    }));
    $$("#batch-stage-grid [data-save-work]").forEach((a) => a.addEventListener("click", (e) => {
      if (typeof saveWorkNativeOrFallback === "function") saveWorkNativeOrFallback(a.dataset.saveWork, false, e);
    }));

    if (items.length > 0) {
      const curItem = items[state.multiFocusIndex] || items[0];
      const curTitle = curItem.label || `方案 #${state.multiFocusIndex + 1}`;
      const curUrl = getWorkDisplayUrl(curItem);
      const isRerollingCur = Boolean(runningJob?.rerollWorkId && runningJob.rerollWorkId === curItem.id);
      const isStreamingRun = Boolean(runningJob && !runningJob.rerollWorkId);
      const isAnyRerollInRun = Boolean(runningJob && runningJob.rerollWorkId);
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
      if ($("#multi-focus-video-btn")) $("#multi-focus-video-btn").disabled = isRerollingCur;
      if ($("#multi-focus-reveal-btn")) $("#multi-focus-reveal-btn").hidden = !desktopCapabilities.canRevealWork;
      if ($("#multi-focus-copy-btn")) $("#multi-focus-copy-btn").disabled = isRerollingCur;
      $("#multi-focus-reroll-btn").disabled = isRerollingCur || isStreamingRun || isAnyRerollInRun;
      const curDl = getWorkDownloadInfo(curItem);
      const focusDlBtn = $("#multi-focus-download-btn");
      if (curDl.href) {
        focusDlBtn.href = curDl.href;
        focusDlBtn.download = curDl.filename;
        focusDlBtn.dataset.workId = curItem.id;
        focusDlBtn.dataset.preferOrig = "false";
        focusDlBtn.classList.remove("disabled");
        focusDlBtn.removeAttribute("aria-disabled");
      } else {
        focusDlBtn.removeAttribute("href");
        delete focusDlBtn.dataset.workId;
        focusDlBtn.classList.add("disabled");
        focusDlBtn.setAttribute("aria-disabled", "true");
      }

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

