"use strict";

  // =========================================================================
  // Core UI Synchronization (Single + Streaming Multi-Image Stage!)
  // =========================================================================
  function updateLiveProgressOnly(job) {
    const run = getActiveRun();
    if (!job || job.status === "completed" || job.status === "failed" || job.status === "cancelled" || job.status === "interrupted") return;
    const isRunningThisRun = !job.rerollWorkId && job.runId === run.id;
    const isRerollingInRun = !!job.rerollWorkId && (run.items || []).some((it) => it.id === job.rerollWorkId);
    if (!isRunningThisRun && !isRerollingInRun) return;

    const plannedTotal = isRunningThisRun ? (Number(job.totalCount) || 1) : run.items.length;
    const isMultiStage = plannedTotal > 1 || run.items.length > 1;
    const isVid = Boolean(job && (job.jobType === "video" || state.activeVideoJobs?.has(job.id) || job === state.activeVideoJob));
    const startedAt = isVid
      ? (videoJobStartedAts.get(job.id) || (Number(job.createdAt) > 0 ? Math.round(Number(job.createdAt) * 1000) : (job === state.activeVideoJob ? state.videoJobStartedAt : 0)))
      : (typeof imageJobStartedAts !== "undefined" && imageJobStartedAts instanceof Map && imageJobStartedAts.get(job.id)
        ? imageJobStartedAts.get(job.id)
        : (Number(job.createdAt) > 0 ? Math.round(Number(job.createdAt) * 1000) : (job === state.activeJob ? state.jobStartedAt : 0)));
    if (isMultiStage) {
      const banner = $("#multi-streaming-banner");
      const textEl = $("#multi-streaming-text");
      const fillEl = $("#multi-streaming-fill");
      if (banner) banner.hidden = false;
      if (textEl) textEl.textContent = `${job.stageText || "正在生成…"}${formatElapsed(startedAt)}`;
      const completedCount = Number(job.completedCount) || 0;
      const stepCurrent = Number(job.stepCurrent) || 0;
      const stepTotal = Math.max(1, Number(job.stepTotal) || 1);
      const totalCount = Math.max(1, Number(job.totalCount) || 1);
      const overallPct = Math.min(
        98,
        Math.round(((completedCount + stepCurrent / stepTotal) / totalCount) * 100)
      );
      if (fillEl) fillEl.style.inlineSize = `${Math.max(5, Number.isFinite(overallPct) ? overallPct : 5)}%`;
      _syncCancelButtonState($("#multi-cancel-gen-btn"), job.id, job);
    } else {
      const emptyPlaceholder = $("#empty-stage-placeholder");
      const blankT2vBtn = $("#blank-t2v-btn");
      const artworkFrame = $("#artwork-frame");
      if (emptyPlaceholder) emptyPlaceholder.hidden = true;
      if (blankT2vBtn) blankT2vBtn.hidden = true;
      if (artworkFrame) artworkFrame.hidden = false;
      const singleOverlay = $("#gen-progress-overlay");
      if (singleOverlay) singleOverlay.hidden = false;
      const stepTotal = Number(job.stepTotal) || 0;
      const stepCurrent = Number(job.stepCurrent) || 0;
      const pct = stepTotal > 0 ? Math.max(8, Math.min(100, Math.round((stepCurrent / stepTotal) * 100))) : 12;
      const stepEl = $("#progress-step");
      const fillEl = $("#progress-bar-fill");
      if (stepEl) stepEl.textContent = `${job.stageText || "正在生成…"}${formatElapsed(startedAt)}`;
      if (fillEl) fillEl.style.inlineSize = `${Number.isFinite(pct) ? pct : 12}%`;
      const singleCancelBtn = $("#single-cancel-gen-btn");
      if (singleCancelBtn && job.status !== "queued") delete singleCancelBtn.dataset.queuedJobId;
      _syncCancelButtonState(singleCancelBtn, job.id, job);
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
    if (badge) {
      const catLabel = Object.prototype.hasOwnProperty.call(ERROR_CATEGORY_LABELS, diag.category)
        ? ERROR_CATEGORY_LABELS[diag.category]
        : "接口异常";
      badge.textContent = catLabel;
    }
    if (msgEl) msgEl.textContent = String(diag.message);
    const hasTraces = Boolean(
      diag.traceIds &&
      typeof diag.traceIds === "object" &&
      Object.values(diag.traceIds).some((v) => v !== null && v !== undefined && String(v).trim() !== "")
    );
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
      ? (videoJobStartedAts.get(activeVidJob.id) || (Number(activeVidJob.createdAt) > 0 ? Math.round(Number(activeVidJob.createdAt) * 1000) : (activeVidJob === state.activeVideoJob ? state.videoJobStartedAt : 0)))
      : (activeJob && typeof imageJobStartedAts !== "undefined" && imageJobStartedAts instanceof Map && imageJobStartedAts.get(activeJob.id)
        ? imageJobStartedAts.get(activeJob.id)
        : (activeJob && Number(activeJob.createdAt) > 0
          ? Math.round(Number(activeJob.createdAt) * 1000)
          : (activeJob && activeJob === state.activeJob ? state.jobStartedAt : 0)));
    const isRunningThisRun = Boolean(activeVidJob || activeImgRunJob);
    const isRerollingInRun = Boolean(!isRunningThisRun && activeRerollRunJob);
    let queuedJobIdForRun = null;
    if (
      !isRunningThisRun &&
      !isRerollingInRun &&
      !run.items.length &&
      run.id &&
      run.id !== "empty" &&
      run.id !== "draft" &&
      typeof queuedJobRunIds !== "undefined" &&
      queuedJobRunIds instanceof Map
    ) {
      const qList = Array.isArray(state.queuedJobIds) ? state.queuedJobIds : [];
      for (const [jid, rid] of queuedJobRunIds.entries()) {
        if (rid === run.id && qList.includes(jid)) {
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

    const plannedTotal = isRunningThisRun ? (Number(activeJob?.totalCount) || 1) : run.items.length;
    const isMultiStage = plannedTotal > 1 || run.items.length > 1;

    const singleCard = $("#single-artwork-card");
    const batchStage = $("#batch-artwork-stage");
    if (singleCard) singleCard.hidden = isMultiStage;
    if (batchStage) batchStage.hidden = !isMultiStage;

    const stageVideo = $("#stage-video");
    const resetStageVideo = () => {
      if (!stageVideo) return;
      stageVideo.pause();
      stageVideo.hidden = true;
      const hadMedia = Boolean(stageVideo.getAttribute("src") || stageVideo.currentSrc);
      stageVideo.removeAttribute("src");
      stageVideo.removeAttribute("poster");
      stageVideo.dataset.currentSrc = "";
      if (hadMedia) stageVideo.load();
    };

    if (isMultiStage) {
      // E2E-05: Always reset hidden single-artwork progress overlay when switching to multi-image stage!
      const singleOverlay = $("#gen-progress-overlay");
      if (singleOverlay) singleOverlay.hidden = true;
      resetStageVideo();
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
      const starBtn = $("#star-run-btn");
      const capBtn = $("#open-post-caption-btn");
      const vidGenBtn = $("#open-video-gen-stage-btn");
      const vidDetailBtn = $("#open-video-detail-stage-btn");
      const regenBtn = $("#regenerate-btn");
      const copyBtn = $("#copy-stage-btn");
      const dlOrigBtn = $("#download-orig-stage-btn");
      const dlBtn = $("#download-stage-btn");

      if (emptyPlaceholder) emptyPlaceholder.hidden = !isIdleEmpty;
      const blankT2vBtn = $("#blank-t2v-btn");
      if (blankT2vBtn) blankT2vBtn.hidden = !isIdleEmpty;
      if (artworkFrame) artworkFrame.hidden = isIdleEmpty;
      if (actionBar) actionBar.hidden = !item;

      const setDlOrigLabel = (isVideoLabel) => {
        if (!dlOrigBtn) return;
        const lbl = dlOrigBtn.querySelector("span");
        if (lbl) lbl.textContent = isVideoLabel ? "原视频" : "原图";
        dlOrigBtn.title = isVideoLabel ? "下载无字原视频" : "下载无字原图";
      };

      if (item) {
        const isVid = isVideoWork(item);
        const dlInfo = getWorkDownloadInfo(item);
        const hasCap = getWorkCaptionActive(item);
        const isRerollingThis = Boolean(!isVid && isRerollingInRun && activeRerollRunJob?.rerollWorkId === item.id);
        if (artworkFrame) artworkFrame.classList.remove("is-empty-stage");
        if (isVid) {
          const vidUrl = dlInfo.href;
          const rawPoster = String(item.captionedImage || item.poster || item.image || "").trim();
          const safePoster = rawPoster ? safeAssetUrl(rawPoster, "") : "";
          const capOverlay = $("#caption-overlay");
          if (capOverlay) capOverlay.hidden = true;
          if (stageVideo) {
            stageVideo.preload = "metadata";
            if (stageVideo.dataset.currentSrc !== vidUrl) {
              if (vidUrl) {
                stageVideo.src = vidUrl;
              } else {
                const hadMedia = Boolean(stageVideo.getAttribute("src") || stageVideo.currentSrc);
                stageVideo.pause();
                stageVideo.removeAttribute("src");
                if (hadMedia) stageVideo.load();
              }
              stageVideo.dataset.currentSrc = vidUrl;
            }
            if (safePoster) stageVideo.poster = safePoster;
            else stageVideo.removeAttribute("poster");
            stageVideo.hidden = !vidUrl;
          }
          if (stageImg) {
            if (!vidUrl && safePoster) {
              stageImg.src = safePoster;
              stageImg.hidden = false;
            } else {
              stageImg.hidden = true;
              stageImg.removeAttribute("src");
            }
          }
          if (vidGenBtn) vidGenBtn.hidden = true;
          if (vidDetailBtn) vidDetailBtn.hidden = false;
          if (copyBtn) copyBtn.hidden = true;
          if (regenBtn) regenBtn.hidden = true;
          if (dlOrigBtn) {
            setDlOrigLabel(true);
            const origInfo = item.captionedVideo ? getWorkDownloadInfo(item, { preferOrig: true }) : null;
            if (origInfo?.href) {
              dlOrigBtn.hidden = false;
              dlOrigBtn.href = origInfo.href;
              dlOrigBtn.download = origInfo.filename;
            } else {
              dlOrigBtn.hidden = true;
              dlOrigBtn.removeAttribute("href");
            }
          }
        } else {
          resetStageVideo();
          if (stageImg) {
            stageImg.src = getWorkDisplayUrl(item);
            stageImg.hidden = false;
          }
          if (vidGenBtn) {
            vidGenBtn.hidden = false;
            vidGenBtn.disabled = isRerollingThis;
            vidGenBtn.title = isRerollingThis ? "该作品正在重抽中，完成后可操作" : "用当前画面生成动态视频或 GIF";
          }
          if (vidDetailBtn) vidDetailBtn.hidden = true;
          if (copyBtn) {
            copyBtn.hidden = false;
            copyBtn.disabled = isRerollingThis;
            copyBtn.title = isRerollingThis ? "该作品正在重抽中，完成后可操作" : "复制图片到剪贴板";
          }
          if (regenBtn) {
            regenBtn.hidden = false;
            regenBtn.disabled = isRerollingThis;
            regenBtn.title = isRerollingThis ? "该作品正在重抽中，完成后可操作" : "";
          }
          if (dlOrigBtn) {
            setDlOrigLabel(false);
            const origInfo = item.captionedImage ? getWorkDownloadInfo(item, { preferOrig: true }) : null;
            if (origInfo?.href) {
              dlOrigBtn.hidden = false;
              dlOrigBtn.href = origInfo.href;
              dlOrigBtn.download = origInfo.filename;
            } else {
              dlOrigBtn.hidden = true;
              dlOrigBtn.removeAttribute("href");
            }
          }
          applyCaptionOverlay($("#caption-overlay"), item);
        }
        if (dlBtn) {
          if (dlInfo.href) {
            dlBtn.href = dlInfo.href;
            dlBtn.download = dlInfo.filename;
            dlBtn.classList.remove("disabled");
            dlBtn.removeAttribute("aria-disabled");
          } else {
            dlBtn.removeAttribute("href");
            dlBtn.removeAttribute("download");
            dlBtn.classList.add("disabled");
            dlBtn.setAttribute("aria-disabled", "true");
          }
        }
        if (starBtn) {
          starBtn.disabled = false;
          starBtn.classList.toggle("starred", !!item.starred);
          starBtn.setAttribute("aria-pressed", String(!!item.starred));
        }
        if (capBtn) {
          capBtn.disabled = isRerollingThis;
          capBtn.title = isRerollingThis ? "该作品正在重抽中，完成后可操作" : "为当前成图叠加表情包文字";
          capBtn.classList.toggle("has-caption", hasCap);
        }
      } else {
        if (artworkFrame) artworkFrame.classList.add("is-empty-stage");
        if (stageImg) {
          stageImg.removeAttribute("src");
          stageImg.hidden = true;
        }
        resetStageVideo();
        const capOverlay = $("#caption-overlay");
        if (capOverlay) capOverlay.hidden = true;
        if (starBtn) {
          starBtn.disabled = true;
          starBtn.classList.remove("starred");
          starBtn.setAttribute("aria-pressed", "false");
        }
        if (capBtn) {
          capBtn.disabled = true;
          capBtn.title = "为当前成图叠加表情包文字";
          capBtn.classList.remove("has-caption");
        }
        if (vidGenBtn) vidGenBtn.hidden = true;
        if (vidDetailBtn) vidDetailBtn.hidden = true;
        if (copyBtn) copyBtn.disabled = true;
        if (dlOrigBtn) {
          dlOrigBtn.hidden = true;
          dlOrigBtn.removeAttribute("href");
        }
        if (dlBtn) {
          dlBtn.removeAttribute("href");
          dlBtn.removeAttribute("download");
          dlBtn.classList.add("disabled");
          dlBtn.setAttribute("aria-disabled", "true");
        }
      }

      const singleOverlay = $("#gen-progress-overlay");
      const singleCancelBtn = $("#single-cancel-gen-btn");
      const progressStepEl = $("#progress-step");
      const progressFillEl = $("#progress-bar-fill");
      if (isGeneratingSingle) {
        if (singleOverlay) singleOverlay.hidden = false;
        const stepTotal = Number(activeJob?.stepTotal) || 0;
        const stepCurrent = Number(activeJob?.stepCurrent) || 0;
        const pct = stepTotal > 0 ? Math.max(8, Math.min(100, Math.round((stepCurrent / stepTotal) * 100))) : 12;
        if (progressStepEl) progressStepEl.textContent = `${activeJob.stageText || "正在生成…"}${formatElapsed(activeStartedAt)}`;
        if (progressFillEl) progressFillEl.style.inlineSize = `${Number.isFinite(pct) ? pct : 12}%`;
        if (singleCancelBtn) delete singleCancelBtn.dataset.queuedJobId;
        _syncCancelButtonState(singleCancelBtn, activeJob.id, activeJob);
      } else if (isQueuedEmptyRun) {
        if (singleOverlay) singleOverlay.hidden = false;
        if (progressStepEl) progressStepEl.textContent = "排队等待中…";
        if (progressFillEl) progressFillEl.style.inlineSize = "6%";
        if (singleCancelBtn) singleCancelBtn.dataset.queuedJobId = queuedJobIdForRun;
        _syncCancelButtonState(singleCancelBtn, queuedJobIdForRun);
      } else {
        if (singleOverlay) singleOverlay.hidden = true;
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
    if ($("#chat-gen-label")) $("#chat-gen-label").textContent = genText;
    if ($("#wb-gen-label")) $("#wb-gen-label").textContent = genText;

    const countLabel = isBatchTarget ? `每人 ${state.genCount} 张` : `${state.genCount} 张`;
    const speedLabel = state.speed === "turbo" ? "快速模式" : "标准精绘";
    if ($("#chat-spec-bundle-label")) {
      $("#chat-spec-bundle-label").textContent = `${state.ratio} · ${speedLabel} · ${countLabel}`;
    }
    if ($("#wb-count-title")) $("#wb-count-title").textContent = isBatchTarget ? "每角色张数" : "生成张数";
    if ($("#count-popover-title")) $("#count-popover-title").textContent = isBatchTarget ? "每个角色生成张数" : "单次生成张数";
    $$("[data-gen-count]").forEach((b) => {
      const isActive = Number(b.dataset.genCount) === state.genCount;
      b.classList.toggle("active", isActive);
      b.setAttribute("aria-pressed", String(isActive));
    });

    const modeMetaMap = {
      single: { label: "单图", icon: "ph-image" },
      batch: { label: "套图", icon: "ph-stack" },
      group: { label: "同框", icon: "ph-users-three" },
    };
    const modeInfo = modeMetaMap[state.genMode] || modeMetaMap.single;
    if ($("#chat-mode-label")) $("#chat-mode-label").textContent = modeInfo.label;
    if ($("#chat-mode-icon")) $("#chat-mode-icon").className = `ph ${modeInfo.icon}`;
    $$("[data-gen-mode]").forEach((b) => {
      const isActive = b.dataset.genMode === state.genMode;
      b.classList.toggle("active", isActive);
      b.setAttribute("aria-pressed", String(isActive));
    });
    if ($("#wb-char-title")) $("#wb-char-title").textContent = state.genMode === "single" ? "参考角色" : `参考角色（已选 ${chars.length} 位）`;
    if ($("#char-popover-title")) $("#char-popover-title").textContent = state.genMode === "single" ? "选择角色" : `选择角色（已选 ${chars.length} 位）`;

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
    const sceneInput = $("#scene-input");
    const wbSceneInput = $("#wb-scene-input");
    if (sceneInput && sceneInput.placeholder !== descPlaceholder) sceneInput.placeholder = descPlaceholder;
    if (wbSceneInput && wbSceneInput.placeholder !== wbPlaceholder) wbSceneInput.placeholder = wbPlaceholder;

    const styleScopedScenes = getStyleScopedScenes();
    const preset = styleScopedScenes.find((p) => p.id === state.scenePresetId) || styleScopedScenes[0];
    if (preset) {
      if (state.scenePresetId !== preset.id) state.scenePresetId = preset.id;
      const isCustomScene = preset.id === "free";
      const idle = isCustomScene ? getIdleSceneDisplay() : null;
      setComposerSlotState("composer-slot-scene", !isCustomScene, isCustomScene ? idle.chip : preset.label, "clear-scene-preset-btn");
      if ($("#wb-scene-preset-label")) $("#wb-scene-preset-label").textContent = isCustomScene ? idle.wb : preset.label;
      const iconCls = `ph ${isCustomScene ? idle.icon : preset.icon || "ph-pencil-simple"}`;
      if ($("#chip-scene-icon")) $("#chip-scene-icon").className = iconCls;
      if ($("#wb-preset-icon")) $("#wb-preset-icon").className = iconCls;
      if ($("#wb-scene-preset-trigger")) $("#wb-scene-preset-trigger").classList.toggle("has-active", !isCustomScene);
      $$("[data-preset-id]").forEach((o) => {
        const act = o.dataset.presetId === preset.id;
        o.classList.toggle("active", act);
        o.setAttribute("aria-pressed", String(act));
      });
    }

    const action = actionPresets.find((a) => a.id === state.actionPresetId) || actionPresets[0];
    if (action) {
      const hasAction = action.id !== "none";
      setComposerSlotState("composer-slot-action", hasAction, hasAction ? action.label : "动作与表情", "clear-action-preset-btn");
      if ($("#wb-action-label")) $("#wb-action-label").textContent = action.label;
      const actCls = `ph ${action.icon || "ph-user"}`;
      if ($("#chip-action-icon")) $("#chip-action-icon").className = actCls;
      if ($("#wb-action-icon")) $("#wb-action-icon").className = actCls;
      if ($("#wb-action-preset-trigger")) $("#wb-action-preset-trigger").classList.toggle("has-active", hasAction);
      $$("[data-action-id]").forEach((o) => {
        const act = o.dataset.actionId === action.id;
        o.classList.toggle("active", act);
        o.setAttribute("aria-pressed", String(act));
      });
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
      $$("[data-outfit-id]").forEach((o) => {
        const act = o.dataset.outfitId === outfit.id;
        o.classList.toggle("active", act);
        o.setAttribute("aria-pressed", String(act));
      });
    }

    if ($("#wb-ratio-select")) $("#wb-ratio-select").value = state.ratio;
    $$("#ratio-list .popover-option").forEach((o) => o.classList.toggle("active", o.dataset.ratio === state.ratio));

    if (wbSceneInput && sceneInput && wbSceneInput.value !== sceneInput.value) {
      wbSceneInput.value = sceneInput.value;
    }
    $$("[data-speed]").forEach((b) => {
      const isActive = b.dataset.speed === state.speed;
      b.classList.toggle("active", isActive);
      b.setAttribute("aria-pressed", String(isActive));
    });

    syncChannelUI();
    syncAutoCaptionUI();
    syncComposerDeckState();
    renderVersionRail();
    if (state.view === "works") renderWorksView();
  }

  function renderMultiStage(run, runningJob) {
    const items = Array.isArray(run?.items) ? run.items : [];
    const isRerollJob = Boolean(runningJob?.rerollWorkId);
    const totalSlots = runningJob && !isRerollJob ? Math.max(Number(runningJob.totalCount) || 1, items.length) : items.length;
    const isBatchSet = run?.kind === "batch";
    const metaEl = $("#multi-stage-meta");

    if (metaEl) {
      if (isRerollJob) {
        const rIdx = items.findIndex((it) => it.id === runningJob.rerollWorkId);
        metaEl.textContent = `正在单张重抽 #${rIdx >= 0 ? rIdx + 1 : 1}…`;
      } else if (runningJob) {
        metaEl.textContent = `正在逐张生成（已完成 ${items.length} / ${totalSlots} 张）`;
      } else {
        metaEl.textContent = isBatchSet
          ? `套图 · 共 ${items.length} 张`
          : `本次生成 ${items.length} 张 · 方案对比`;
      }
    }

    if ($("#batch-download-label")) $("#batch-download-label").textContent = `打包保存 · ${items.length} 张`;
    if ($("#batch-download-all-btn")) $("#batch-download-all-btn").disabled = items.length === 0;
    if ($("#batch-star-all-btn")) {
      $("#batch-star-all-btn").disabled = items.length === 0;
      const allStarred = items.length > 0 && items.every((it) => it.starred);
      $("#batch-star-all-btn").classList.toggle("starred", allStarred);
    }
    if ($("#batch-caption-all-btn")) $("#batch-caption-all-btn").disabled = items.length === 0;

    const banner = $("#multi-streaming-banner");
    const bannerText = $("#multi-streaming-text");
    const bannerFill = $("#multi-streaming-fill");
    if (runningJob) {
      const isVidRun = Boolean(runningJob.jobType === "video" || state.activeVideoJobs?.has(runningJob.id));
      const runStartedAt = isVidRun
        ? (videoJobStartedAts.get(runningJob.id) || (Number(runningJob.createdAt) > 0 ? Math.round(Number(runningJob.createdAt) * 1000) : (runningJob === state.activeVideoJob ? state.videoJobStartedAt : 0)))
        : (typeof imageJobStartedAts !== "undefined" && imageJobStartedAts instanceof Map && imageJobStartedAts.get(runningJob.id)
          ? imageJobStartedAts.get(runningJob.id)
          : (Number(runningJob.createdAt) > 0 ? Math.round(Number(runningJob.createdAt) * 1000) : (runningJob === state.activeJob ? state.jobStartedAt : 0)));
      if (banner) banner.hidden = false;
      if (bannerText) bannerText.textContent = `${runningJob.stageText || "正在生成…"}${formatElapsed(runStartedAt)}`;
      const completedCount = Number(runningJob.completedCount) || 0;
      const stepCurrent = Number(runningJob.stepCurrent) || 0;
      const stepTotal = Math.max(1, Number(runningJob.stepTotal) || 1);
      const totalCount = Math.max(1, Number(runningJob.totalCount) || 1);
      const overallPct = Math.min(
        98,
        Math.round(((completedCount + stepCurrent / stepTotal) / totalCount) * 100)
      );
      if (bannerFill) bannerFill.style.inlineSize = `${Math.max(5, Number.isFinite(overallPct) ? overallPct : 5)}%`;
    } else if (banner) {
      banner.hidden = true;
    }

    if (!Number.isInteger(state.multiFocusIndex) || state.multiFocusIndex < 0 || state.multiFocusIndex >= Math.max(1, items.length)) {
      state.multiFocusIndex = 0;
    }

    // Disable Focus View button while zero items have landed yet
    const focusBtn = $("#multi-view-seg [data-multi-view='focus']");
    if (focusBtn) focusBtn.disabled = items.length === 0;

    const isFocus = state.multiStageView === "focus" && items.length > 0;
    $$("#multi-view-seg .mini-seg-btn").forEach((b) => {
      const isActive = b.dataset.multiView === (isFocus ? "focus" : "grid");
      b.classList.toggle("active", isActive);
      b.setAttribute("aria-pressed", String(isActive));
    });
    const grid = $("#batch-stage-grid");
    const focusStage = $("#multi-focus-stage");
    if (grid) grid.hidden = isFocus;
    if (focusStage) focusStage.hidden = !isFocus;
    if (!grid) return;

    // Only rebuild grid/filmstrip DOM when structural state changes (prevents 350ms polling from swallowing clicks!)
    const sig = JSON.stringify({
      runId: run.id,
      totalSlots,
      isFocus,
      focusIdx: state.multiFocusIndex,
      rerollId: runningJob?.rerollWorkId || "",
      running: Boolean(runningJob),
      items: items.map((it) => [
        it.id,
        getWorkDisplayUrl(it),
        !!it.starred,
        it.label || "",
        it.captionStyle || "",
        it.captionText || "",
        it.captionConfig?.style || "",
        it.captionConfig?.text || "",
        it.captionConfig?.subText || "",
        Array.isArray(it.captionConfig?.extraLayers) ? it.captionConfig.extraLayers.map((l) => `${l?.style || ""}:${l?.text || ""}`).join("|") : "",
        !!it.captionedImage,
        getWorkCaptionActive(it),
      ]),
    });
    if (sig === lastMultiStageSig) return;
    lastMultiStageSig = sig;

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

      const cardTitle = item.label || (isBatchSet ? getWorkCharDisplayName(item) : `方案 #${idx + 1}`);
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
        ? `href="${escHtml(dlInfo.href)}" download="${escHtml(dlInfo.filename)}"`
        : `aria-disabled="true"`;
      card.innerHTML = `
        <div class="batch-item-media${hasCap ? " has-caption" : ""}${isRerollingThis ? " batch-card-rerolling" : ""}">
          <img src="${escHtml(dispUrl)}" alt="${escHtml(cardTitle)}" loading="lazy" />
          <div class="caption-overlay" data-batch-cap="${escHtml(item.id)}" data-skip-if-rendered="true" hidden></div>
          <span class="batch-index-pill">#${idx + 1}</span>
          <button type="button" class="batch-item-pick-btn" data-focus-pick="${idx}" aria-label="聚焦查看 ${escHtml(cardTitle)}" style="position:absolute;inset:0;inline-size:100%;block-size:100%;background:transparent;border:0;padding:0;cursor:pointer;z-index:1;"></button>
          <button type="button" class="corner-zoom-btn batch-card-zoom" data-open-detail="${escHtml(item.id)}" aria-label="查看大图 ${escHtml(cardTitle)}" title="查看大图" style="z-index:3;">
            <i class="ph ph-magnifying-glass-plus" aria-hidden="true"></i>
          </button>
        </div>
        <div class="batch-item-foot">
          <span title="${escHtml(cardTitle)}">${escHtml(cardTitle)}</span>
          <div class="batch-item-actions">
            <button type="button" class="icon-btn icon-btn-sm${item.starred ? " starred" : ""}" data-star-item="${escHtml(item.id)}" title="收藏" aria-label="收藏 ${escHtml(cardTitle)}" aria-pressed="${String(!!item.starred)}">
              <i class="ph ph-star" aria-hidden="true"></i>
            </button>
            <button type="button" class="icon-btn icon-btn-sm${getWorkCaptionActive(item) ? " has-caption" : ""}" data-caption-item="${escHtml(item.id)}" title="后期配字" aria-label="配字 ${escHtml(cardTitle)}" ${isRerollingThis ? "disabled" : ""}>
              <i class="ph ph-text-t" aria-hidden="true"></i>
            </button>
            <button type="button" class="icon-btn icon-btn-sm" data-reroll-item="${escHtml(item.id)}" title="单张重抽" aria-label="重抽 ${escHtml(cardTitle)}" ${disableReroll ? "disabled" : ""}>
              <i class="ph ph-arrows-clockwise" aria-hidden="true"></i>
            </button>
            <a class="icon-btn icon-btn-sm${dlInfo.href ? "" : " disabled"}" ${dlAttrHtml} title="保存此张" aria-label="保存 ${escHtml(cardTitle)}">
              <i class="ph ph-download-simple" aria-hidden="true"></i>
            </a>
          </div>
        </div>
      `;
      grid.appendChild(card);
      applyCaptionOverlay(card.querySelector(".caption-overlay"), item);
    }

    const getLiveRunJob = () => (
      (typeof getActiveVideoJobForRun === "function" && getActiveVideoJobForRun(run.id)) ||
      (typeof getActiveImageJobForRun === "function" && getActiveImageJobForRun(run.id)) ||
      (typeof getActiveRerollJobForRun === "function" && getActiveRerollJobForRun(run)) ||
      null
    );
    const pickFocusCard = (idx) => {
      state.multiFocusIndex = idx;
      state.multiStageView = "focus";
      renderMultiStage(run, getLiveRunJob());
    };
    $$("#batch-stage-grid [data-focus-pick]").forEach((el) => {
      el.addEventListener("click", () => {
        pickFocusCard(Number(el.dataset.focusPick));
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
      const isStreamingRun = Boolean(runningJob && !runningJob.rerollWorkId);
      const isAnyRerollInRun = Boolean(runningJob && runningJob.rerollWorkId);
      const isCurVid = isVideoWork(curItem);
      if ($("#multi-focus-img")) $("#multi-focus-img").src = curUrl;
      $(".multi-focus-frame")?.classList.toggle("batch-card-rerolling", isRerollingCur);
      const focusCap = $("#multi-focus-caption");
      if (focusCap) {
        focusCap.dataset.skipIfRendered = "true";
        applyCaptionOverlay(focusCap, curItem);
      }
      if ($("#multi-focus-label")) {
        $("#multi-focus-label").textContent = isRerollingCur
          ? `${curTitle} · 正在重抽…`
          : `${curTitle}（${state.multiFocusIndex + 1} / ${items.length}）`;
      }
      const focusStarBtn = $("#multi-focus-star-btn");
      if (focusStarBtn) {
        focusStarBtn.classList.toggle("starred", !!curItem.starred);
        focusStarBtn.setAttribute("aria-pressed", String(!!curItem.starred));
      }
      if ($("#multi-focus-caption-btn")) {
        $("#multi-focus-caption-btn").disabled = isRerollingCur;
        $("#multi-focus-caption-btn").classList.toggle("has-caption", getWorkCaptionActive(curItem));
      }
      if ($("#multi-focus-video-btn")) $("#multi-focus-video-btn").disabled = isRerollingCur || isCurVid;
      if ($("#multi-focus-copy-btn")) $("#multi-focus-copy-btn").disabled = isRerollingCur || isCurVid;
      if ($("#multi-focus-reroll-btn")) $("#multi-focus-reroll-btn").disabled = isRerollingCur || isStreamingRun || isAnyRerollInRun;
      const curDl = getWorkDownloadInfo(curItem);
      const focusDlBtn = $("#multi-focus-download-btn");
      if (focusDlBtn) {
        if (curDl.href) {
          focusDlBtn.href = curDl.href;
          focusDlBtn.download = curDl.filename;
          focusDlBtn.classList.remove("disabled");
          focusDlBtn.removeAttribute("aria-disabled");
        } else {
          focusDlBtn.removeAttribute("href");
          focusDlBtn.removeAttribute("download");
          focusDlBtn.classList.add("disabled");
          focusDlBtn.setAttribute("aria-disabled", "true");
        }
      }

      const strip = $("#multi-focus-strip");
      if (strip) {
        const hadStripFocus = Boolean(document.activeElement && strip.contains(document.activeElement));
        let prevStripIdx = -1;
        if (hadStripFocus) {
          const focusedBtn = document.activeElement.closest?.(".focus-strip-thumb");
          if (focusedBtn) {
            prevStripIdx = Array.from(strip.querySelectorAll(".focus-strip-thumb")).indexOf(focusedBtn);
          }
        }
        strip.textContent = "";
        items.forEach((it, idx) => {
          const sb = document.createElement("button");
          sb.type = "button";
          sb.className = `focus-strip-thumb${idx === state.multiFocusIndex ? " active" : ""}`;
          sb.setAttribute("role", "option");
          sb.setAttribute("aria-selected", String(idx === state.multiFocusIndex));
          sb.title = it.label || `方案 #${idx + 1}`;
          sb.setAttribute("aria-label", sb.title);
          sb.innerHTML = `<img src="${escHtml(getWorkDisplayUrl(it))}" alt="" /><span class="ver-index">#${idx + 1}</span>${it.starred ? '<span class="ver-star" aria-hidden="true">★</span>' : ""}`;
          sb.addEventListener("click", () => {
            state.multiFocusIndex = idx;
            renderMultiStage(run, getLiveRunJob());
          });
          strip.appendChild(sb);
        });
        if (hadStripFocus) {
          const nextBtns = strip.querySelectorAll(".focus-strip-thumb");
          const targetIdx = prevStripIdx >= 0 ? Math.min(prevStripIdx, nextBtns.length - 1) : state.multiFocusIndex;
          if (targetIdx >= 0) nextBtns[targetIdx]?.focus?.({ preventScroll: true });
        }
      }
    }
  }

