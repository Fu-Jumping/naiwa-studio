"use strict";

  // =========================================================================
  // Real Streaming Multi-Image Generation, Queuing & Race-Free Polling
  // =========================================================================
  function _openSettingsFocus(focusSelector = "") {
    $("#open-engine-btn")?.click();
    if (!focusSelector) return;
    setTimeout(() => {
      const target = document.querySelector(focusSelector);
      if (target) {
        try { target.scrollIntoView({ behavior: "smooth", block: "center" }); } catch (_) {}
        try { target.focus(); } catch (_) {}
      }
    }, 180);
  }

  const imagePollTimers = new Map();
  const imagePollAborts = new Map();
  const imagePollEpochs = new Map();
  const imageJobFailCounts = new Map();
  const imageJobStartedAts = new Map();
  const videoTerminalInFlight = new Set();
  let videoSessionsRefreshSeq = 0;
  let vgenAdaptiveAutoChanged = false;
  let vgenAutoFallbackRatio = "";
  let vgenPrevModeForRatio = "";

  function _nextSessionsSeq() {
    if (typeof nextSessionsSyncSeq === "function") return nextSessionsSyncSeq();
    if (typeof _sessionsSyncSeq === "number") return ++_sessionsSyncSeq;
    return 0;
  }

  function _isLatestSessionsSeq(seq) {
    if (typeof isLatestSessionsSyncSeq === "function") return isLatestSessionsSyncSeq(seq);
    if (typeof _sessionsSyncSeq === "number") return seq === _sessionsSyncSeq;
    return true;
  }

  function _markSessionsSyncApplied(seq) {
    if (typeof markSessionsSyncApplied === "function") markSessionsSyncApplied(seq);
  }

  function _isSessionsSyncSuperseded(seq) {
    if (typeof isSessionsSyncSuperseded === "function") return isSessionsSyncSuperseded(seq);
    return !_isLatestSessionsSeq(seq);
  }

  function _assignSafePropsLocal(target, src) {
    if (typeof assignSafeProps === "function") return assignSafeProps(target, src);
    if (!target || typeof target !== "object" || !src || typeof src !== "object") return target;
    for (const [k, v] of Object.entries(src)) {
      if (k === "__proto__" || k === "constructor" || k === "prototype") continue;
      target[k] = v;
    }
    return target;
  }

  function _ensureActiveImageJobsMap() {
    if (!(state.activeImageJobs instanceof Map)) {
      state.activeImageJobs = new Map();
    }
    return state.activeImageJobs;
  }

  function _getActiveImageJobForRun(runId) {
    if (!runId) return null;
    if (typeof getActiveImageJobForRun === "function") {
      return getActiveImageJobForRun(runId);
    }
    const map = _ensureActiveImageJobsMap();
    for (const j of map.values()) {
      if (isJobRunningStatus(j) && j.runId === runId) return j;
    }
    if (isJobRunningStatus(state.activeJob) && state.activeJob.runId === runId) return state.activeJob;
    return null;
  }

  function syncLegacyActiveImageJob() {
    const map = _ensureActiveImageJobsMap();
    const curRunId = getActiveRun()?.id || null;
    const curSessId = state.activeSessionId || null;
    let chosen = null;
    if (curRunId) {
      for (const j of map.values()) {
        if (isJobRunningStatus(j) && j.runId === curRunId) { chosen = j; break; }
      }
    }
    if (!chosen && curSessId) {
      for (const j of map.values()) {
        if (isJobRunningStatus(j) && j.sessionId === curSessId) { chosen = j; break; }
      }
    }
    if (!chosen) {
      for (const j of map.values()) {
        if (isJobRunningStatus(j)) { chosen = j; break; }
      }
    }
    state.activeJob = chosen || null;
    state.jobStartedAt = chosen
      ? (imageJobStartedAts.get(chosen.id) || (Number(chosen.createdAt) > 0 ? Math.round(Number(chosen.createdAt) * 1000) : 0))
      : 0;
  }

  function trackImageJob(job, startedAt = 0) {
    if (!job || !job.id) return;
    if (!isJobRunningStatus(job)) return;
    let tracked = job;
    if (job.cancelRequested === true || state.cancellingJobIds?.has(job.id)) {
      state.cancellingJobIds?.add(job.id);
      tracked = { ...job, status: "cancelling", stageText: job.stageText || "正在取消…" };
    }
    const map = _ensureActiveImageJobsMap();
    map.set(job.id, tracked);
    if (!imageJobStartedAts.has(job.id)) {
      const fromServer = Number(job.createdAt) > 0 ? Math.round(Number(job.createdAt) * 1000) : 0;
      imageJobStartedAts.set(job.id, startedAt || fromServer || Date.now());
    }
    if (!imageJobFailCounts.has(job.id)) imageJobFailCounts.set(job.id, 0);
    syncLegacyActiveImageJob();
  }

  function _dropTrackedImageJob(jobId) {
    if (!jobId) return;
    stopSingleImagePoll(jobId);
    const map = _ensureActiveImageJobsMap();
    map.delete(jobId);
    imageJobFailCounts.delete(jobId);
    imageJobStartedAts.delete(jobId);
    state.cancellingJobIds?.delete(jobId);
    syncLegacyActiveImageJob();
    releaseWakeLockIfIdle();
  }

  function _getQueuedJobSessionIdsMap() {
    return typeof queuedJobSessionIds !== "undefined" && queuedJobSessionIds instanceof Map
      ? queuedJobSessionIds
      : null;
  }

  function _removeCancelledJobIdsLocally(cancelledIds) {
    if (!Array.isArray(cancelledIds) || !cancelledIds.length) return;
    const cancelSet = new Set(cancelledIds.filter(Boolean));
    const qSessMap = _getQueuedJobSessionIdsMap();
    for (const cjid of cancelSet) {
      _dropTrackedImageJob(cjid);
      queuedJobRunIds.delete(cjid);
      if (qSessMap) qSessMap.delete(cjid);
      if (typeof queuedJobCreatedAts !== "undefined" && queuedJobCreatedAts instanceof Map) {
        queuedJobCreatedAts.delete(cjid);
      }
    }
    if (Array.isArray(state.queuedJobIds) && state.queuedJobIds.length) {
      state.queuedJobIds = state.queuedJobIds.filter((qid) => !cancelSet.has(qid));
    }
  }

  function _setSessionConflict(sid, ctx) {
    if (typeof setSessionConflict === "function") setSessionConflict(sid, ctx);
    else state.lastConflictContext = ctx;
  }

  function _setSessionError(sid, err) {
    if (typeof setSessionError === "function") setSessionError(sid, err);
    else state.lastErrorDiagnostic = err;
  }

  function _jumpToSessionRun(sessionId, runId, fallbackIdx = 0) {
    if (!sessionId) return;
    const target = sessions.find((s) => s.id === sessionId);
    if (!target) {
      showToast("目标创作会话已不存在或已被删除");
      return;
    }
    if (state.activeSessionId && state.activeSessionId !== sessionId && typeof _saveSessionDraftSnapshot === "function") {
      _saveSessionDraftSnapshot(state.activeSessionId);
    }
    state.activeSessionId = sessionId;
    const runs = Array.isArray(target.runs) ? target.runs : [];
    const idx = runId ? runs.findIndex((r) => r.id === runId) : -1;
    target.activeRunIndex = idx >= 0 ? idx : Math.max(0, Math.min(fallbackIdx || 0, Math.max(0, runs.length - 1)));
    if (typeof loadSessionIntoState === "function") loadSessionIntoState(target);
    if (typeof saveTabSessionSnapshot === "function") saveTabSessionSnapshot();
    switchView("studio");
  }

  function runPreflightGuard(kind, payload = {}) {
    if (typeof ensureBootReady === "function" && !ensureBootReady()) {
      return { ok: false, message: "工作台正在初始化，请稍候片刻再试", actionLabel: "", focusSelector: "" };
    }
    if (kind === "image") {
      const targetChannel = payload.channel || state.channel;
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
        const focusSel = (prefEngine === "sdcpp" && environment.sdcpp_eligible)
          ? "#local-sdcpp-path-input"
          : "#local-qil-path-input";
        return { ok: false, message: msg, actionLabel: "去配置", focusSelector: focusSel };
      }
      if (targetChannel === "cloud_ref" && environment && !environment.cloud_configured) {
        const hasBase = Boolean(serverSettings.cloud_api_base);
        return {
          ok: false,
          message: "云端接口地址或 API Key 尚未填写保存",
          actionLabel: "去配置",
          focusSelector: hasBase ? "#cloud-key-input" : "#cloud-url-input",
        };
      }
      return { ok: true };
    }
    if (kind === "video") {
      if (!environment?.video_configured) {
        const hasBase = Boolean(serverSettings.video_api_base);
        return {
          ok: false,
          message: "请先在「设置 → 视频接口配置」填写并保存密钥",
          actionLabel: "去设置",
          focusSelector: hasBase ? "#video-key-input" : "#video-url-input",
        };
      }
      const provider = payload.provider || state.vgenProvider;
      if (serverSettings.video_provider && provider !== serverSettings.video_provider) {
        return {
          ok: false,
          message: "当前所选平台与已保存的视频接口平台不一致，请先前往设置切换并保存密钥",
          actionLabel: "去设置",
          focusSelector: "#video-provider-select",
        };
      }
      const effBase = serverSettings.video_api_base || getVideoProviderMeta(provider)?.default_api_base || "";
      if (requiresWorkspaceDomain(provider, payload.model) && (isDashScopePublicHost(effBase) || !effBase.trim())) {
        return {
          ok: false,
          message: `模型 ${payload.model} 需先填写工作空间专属域名`,
          actionLabel: "去设置地址",
          focusSelector: "#video-url-input",
        };
      }
      if (!payload.model) {
        return { ok: false, message: "请选择或输入有效的视频模型名称", actionLabel: "", focusSelector: "#vgen-model-select" };
      }
      if (payload.mode === "fl2v" && !payload.lastFrameWorkId) {
        return { ok: false, message: "首尾帧模式请选择一张尾帧作品", actionLabel: "", focusSelector: "#vgen-last-frame-select" };
      }
      if ((payload.mode === "i2v" || payload.mode === "fl2v") && !payload.sourceWorkId) {
        return { ok: false, message: "请选择一张静态图片作为首帧", actionLabel: "", focusSelector: "#vgen-first-frame-select" };
      }
      if (payload.mode === "r2v" && (!payload.refWorkIds || !payload.refWorkIds.length) && !payload.includeCharSheet) {
        return { ok: false, message: "多图参考模式请至少选择 1 张参考图或启用角色三视图", actionLabel: "", focusSelector: "#vgen-r2v-refs-list" };
      }
      return { ok: true };
    }
    return { ok: true };
  }

  function _buildVideoRatioOptions(spec, forbidAdaptive) {
    if (Array.isArray(spec?.supported_ratios) && spec.supported_ratios.length > 0) {
      const cleaned = [];
      const seen = new Set();
      for (const raw of spec.supported_ratios) {
        const rt = String(raw || "").trim();
        if (!rt || seen.has(rt)) continue;
        if (forbidAdaptive && rt === "adaptive") continue;
        seen.add(rt);
        cleaned.push(rt);
      }
      if (!forbidAdaptive) {
        const adaptiveIdx = cleaned.indexOf("adaptive");
        if (adaptiveIdx > 0) {
          cleaned.splice(adaptiveIdx, 1);
          cleaned.unshift("adaptive");
        }
      }
      if (cleaned.length > 0) return cleaned;
    }
    return forbidAdaptive
      ? ["1:1", "3:4", "4:3", "16:9", "9:16"]
      : ["adaptive", "1:1", "3:4", "4:3", "16:9", "9:16"];
  }

  function computeVideoParamReset(prev = {}, nextProvider, nextModel, nextMode) {
    const provMeta = getVideoProviderMeta(nextProvider) || getDefaultVideoProviderMeta();
    const spec = getVideoModelMeta(provMeta?.id || nextProvider, nextModel);
    const allowedModes = spec?.modes || ["i2v", "fl2v", "r2v", "t2v"];
    const mode = allowedModes.includes(nextMode)
      ? nextMode
      : (allowedModes.includes("i2v") ? "i2v" : allowedModes[0]);
    const resolutions = spec?.resolutions || ["480P", "720P", "1080P"];
    const resolution = resolutions.includes(prev.resolution)
      ? prev.resolution
      : (spec?.default_resolution || resolutions[0]);
    const resCap = getModelMaxDurationForRes(spec, resolution);
    const hasDiscrete = Array.isArray(spec?.allowed_durations) && spec.allowed_durations.length > 0;
    const rawPrevDur = prev.durationSec;
    const hasValidPrevDur =
      rawPrevDur !== "" &&
      rawPrevDur !== null &&
      rawPrevDur !== undefined &&
      typeof rawPrevDur !== "boolean" &&
      Number.isFinite(Number(rawPrevDur)) &&
      Number(rawPrevDur) > 0;
    let durationSec = hasValidPrevDur ? Math.round(Number(rawPrevDur)) : (Number(spec?.default_duration) || 5);
    if (hasDiscrete) {
      const list = spec.allowed_durations.map((x) => Number(x)).filter((x) => Number.isFinite(x) && x > 0);
      if (list.length > 0) {
        const allowedByRes = resCap !== null ? list.filter((x) => x <= resCap) : list;
        const validList = allowedByRes.length ? allowedByRes : [list[0]];
        if (!validList.includes(durationSec)) {
          const defD = Number(spec?.default_duration);
          durationSec = validList.includes(defD) ? defD : validList[0];
        }
      }
    } else {
      const minD = Number(spec?.min_duration) || 1;
      const baseMaxD = Number(spec?.max_duration) || 60;
      const maxD = resCap !== null ? Math.max(minD, Math.min(baseMaxD, resCap)) : baseMaxD;
      durationSec = Math.max(minD, Math.min(maxD, durationSec));
    }
    const forbidAdaptive = mode === "t2v" || (
      provMeta?.id === "minimax_video" && mode === "r2v" && Boolean(spec?.requires_explicit_ratio_in_r2v)
    );
    const ratioOptions = _buildVideoRatioOptions(spec, forbidAdaptive);
    const ratio = ratioOptions.includes(prev.ratio) ? prev.ratio : ratioOptions[0];
    const supportsAudio = spec ? Boolean(spec.supports_audio_toggle) : true;
    const generateAudio = supportsAudio ? Boolean(prev.generateAudio) : false;
    const maxRefImages = Number(spec?.max_ref_images) > 0 ? Number(spec.max_ref_images) : 8;
    const crossProvider = Boolean(prev.provider && provMeta?.id && prev.provider !== provMeta.id);
    return {
      provider: provMeta?.id || nextProvider,
      model: nextModel || provMeta?.default_model || "",
      mode,
      resolution,
      durationSec,
      ratio,
      generateAudio,
      maxRefImages,
      clearRefs: crossProvider,
      clearLastFrame: mode !== "fl2v" || crossProvider,
      supportsAudio,
    };
  }

  function _formatWarningsNote(warnings) {
    if (!Array.isArray(warnings) || !warnings.length) return "";
    const cleaned = warnings.map((w) => String(w || "").trim()).filter(Boolean);
    if (!cleaned.length) return "";
    return `（提示：${cleaned.join("；")}）`;
  }

  async function runRealGeneration(extraOverrides = {}) {
    if (typeof ensureBootReady === "function" && !ensureBootReady()) return false;
    if (state.isSubmitting) return false;
    const targetChannel = extraOverrides.channel || state.channel;
    const preflight = runPreflightGuard("image", { channel: targetChannel });
    if (!preflight.ok) {
      showToast(
        preflight.message,
        preflight.actionLabel || undefined,
        preflight.actionLabel ? () => _openSettingsFocus(preflight.focusSelector) : undefined
      );
      return false;
    }

    const effEngine = environment?.effective_local_engine || "";
    const isLocalSdcpp =
      targetChannel === "local_qwen" &&
      (serverSettings.local_backend_mode === "sdcpp" || effEngine === "sdcpp");
    if (isLocalSdcpp && !extraOverrides.rerollWorkId) {
      const reqCharIds = extraOverrides.charIds || getSelectedChars().map((c) => c.id);
      const reqGenMode = extraOverrides.genMode || state.genMode;
      const reqCreationType = extraOverrides.creationType || state.creationType || "scene";
      const reqStyleMode = extraOverrides.styleMode || state.styleMode;
      const reqStyleRef = "styleRefUrl" in extraOverrides ? extraOverrides.styleRefUrl : state.styleRefUrl;
      const charCount = reqGenMode === "group" ? reqCharIds.length : 1;
      const hasStyleBoard = reqCreationType !== "sticker" && (reqStyleMode === "world" || (reqStyleMode === "ref" && Boolean(reqStyleRef)));
      const totalInputImages = 1 + charCount + (hasStyleBoard ? 1 : 0);
      const rawVramSetting = serverSettings.local_sdcpp_vram_gb || "auto";
      const vramBudget =
        rawVramSetting !== "auto" && Number.isFinite(Number(rawVramSetting))
          ? Number(rawVramSetting)
          : Number(environment?.sdcpp_recommended_vram_gb || 3.5);
      if (vramBudget > 4.5 && vramBudget <= 6.5 && totalInputImages >= 6) {
        showToast("当前显存上限下 4 人同框预计耗时 10–12 分钟，建议改用套图或 2–3 人同框");
      }
    }

    const isReplaceMode = Boolean(extraOverrides.replaceActive) || serverSettings.queue_mode === "replace";
    const initialActiveSessionId = state.activeSessionId;
    const submittedSessionId = extraOverrides.sessionId || state.activeSessionId;
    const sess = getActiveSession();
    const curRun = getActiveRun();
    const curRunId = extraOverrides.activeRunId || (curRun?.id && curRun.id !== "empty" && curRun.id !== "draft" ? curRun.id : null);
    const wasDraft = !extraOverrides.rerollWorkId && curRun.id === "draft";
    const imgMap = _ensureActiveImageJobsMap();
    const isCloudSubmit = targetChannel === "cloud_ref";
    const isCancellingJob = (j) => Boolean(
      j && (j.status === "cancelling" || state.cancellingJobIds.has(j.id))
    );
    // CS-UX-02 & UP-57 & UP-13: Cloud concurrent submits only block on matching session/run/rerollWorkId;
    // local serial submits block on active local cancelling jobs (or matching session/run/rerollWorkId).
    const isTargetCancelling = (() => {
      if (isReplaceMode) return false;
      const scopeSid = submittedSessionId || sess?.id || "";
      const rerollWid = extraOverrides.rerollWorkId || "";
      const checkMatch = (j) => {
        if (!isCancellingJob(j)) return false;
        if (isCloudSubmit) {
          if (rerollWid && j.rerollWorkId && j.rerollWorkId === rerollWid) return true;
          if (curRunId && j.runId && j.runId === curRunId) return true;
          if (scopeSid && j.sessionId && j.sessionId === scopeSid) return true;
          return false;
        }
        if (j.channel !== "cloud_ref") return true;
        if (rerollWid && j.rerollWorkId && j.rerollWorkId === rerollWid) return true;
        if (curRunId && j.runId && j.runId === curRunId) return true;
        if (scopeSid && j.sessionId && j.sessionId === scopeSid) return true;
        return false;
      };
      for (const j of imgMap.values()) {
        if (checkMatch(j)) return true;
      }
      if (!imgMap.size && checkMatch(state.activeJob)) return true;
      return false;
    })();
    if (isTargetCancelling) {
      showToast("正在等待上一任务取消收尾，请约 1 秒后再重新生成");
      return false;
    }

    const pausedJobIds = [];
    if (isReplaceMode) {
      const scopeSid = extraOverrides.replaceSessionId || submittedSessionId || sess?.id || null;
      for (const [jid, j] of imgMap.entries()) {
        if (!isJobRunningStatus(j)) continue;
        if (!scopeSid || j.sessionId === scopeSid) {
          stopSingleImagePoll(jid);
          pausedJobIds.push(jid);
        }
      }
    }

    state.isSubmitting = true;
    let newJobAccepted = false;

    const payload = {
      sessionId: sess?.id || null,
      activeRunId: curRun?.id && curRun.id !== "empty" && curRun.id !== "draft" ? curRun.id : null,
      ...(wasDraft ? { createNewRun: true } : {}),
      creationType: state.creationType || "scene",
      charIds: getSelectedChars().map((c) => c.id),
      genMode: state.genMode,
      genCount: state.genCount,
      styleMode: state.styleMode,
      worldId: state.worldId,
      customStyleText: state.customStyleText,
      styleRefUrl: state.styleRefUrl,
      ratio: state.ratio,
      scenePresetId: state.creationType === "sticker" ? "free" : state.scenePresetId,
      actionPresetId: state.actionPresetId,
      outfitPresetId: state.outfitPresetId || "none",
      scene: ($("#scene-input").value || "").trim(),
      forcePresetLighting: false,
      channel: state.channel,
      quality: state.speed,
      ...extraOverrides,
    };
    if (isReplaceMode && !payload.replaceSessionId && (payload.sessionId || submittedSessionId)) {
      payload.replaceSessionId = payload.sessionId || submittedSessionId;
    }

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
      const job = await apiJson("/api/generate", { method: "POST", body: JSON.stringify(payload), timeoutMs: 45000 });
      if (!job || typeof job !== "object" || !job.id) {
        throw new Error("生成接口响应异常，未返回有效任务编号");
      }
      newJobAccepted = true;
      _nextSessionsSeq();

      // UP-07: Clear draft snapshot for the submitted session after accepted
      const targetSessionId = job.sessionId || submittedSessionId;
      if (targetSessionId && state.draftBySessionId) {
        state.draftBySessionId.delete(targetSessionId);
      }

      const hasExplicitCancelled = Array.isArray(job.cancelledJobIds);
      const cancelledSet = new Set(
        hasExplicitCancelled ? job.cancelledJobIds.filter(Boolean) : []
      );
      const qSessMap = _getQueuedJobSessionIdsMap();
      // UP-13: Remove any jobs explicitly cancelled by backend on submit
      if (hasExplicitCancelled) {
        if (cancelledSet.size) _removeCancelledJobIdsLocally([...cancelledSet]);
      } else if (isReplaceMode) {
        const scopeSid = payload.replaceSessionId || "";
        for (const [jid, j] of [...imgMap.entries()]) {
          if (!scopeSid || j.sessionId === scopeSid) _dropTrackedImageJob(jid);
        }
        state.queuedJobIds = state.queuedJobIds.filter((qid) => {
          const meta = imgMap.get(qid);
          let qSid = meta?.sessionId || (qSessMap ? qSessMap.get(qid) : "") || "";
          if (!qSid && queuedJobRunIds.has(qid)) {
            const qRid = queuedJobRunIds.get(qid);
            const owner = sessions.find((s) => Array.isArray(s.runs) && s.runs.some((r) => r.id === qRid));
            if (owner?.id) qSid = owner.id;
          }
          if (!scopeSid || qSid === scopeSid) {
            queuedJobRunIds.delete(qid);
            if (qSessMap) qSessMap.delete(qid);
            return false;
          }
          return true;
        });
      }
      // UP-13 & UP-37: Resume any paused polls that were NOT cancelled by backend
      if (pausedJobIds.length) {
        for (const pjid of pausedJobIds) {
          if (!cancelledSet.has(pjid) && imgMap.has(pjid)) {
            _startImagePollSlot(pjid);
          }
        }
      }

      // UP-41: Store conflicts scoped by sessionId so other sessions are never wiped
      const conflictSid = job.sessionId || submittedSessionId || "";
      if (job.conflictsResolved && job.conflictsResolved.length > 0) {
        _setSessionConflict(conflictSid, {
          sessionId: conflictSid,
          conflicts: job.conflictsResolved,
          payload: { ...payload },
        });
      } else {
        _setSessionConflict(conflictSid, null);
      }

      const userSwitchedAway =
        state.activeSessionId !== initialActiveSessionId ||
        Boolean(extraOverrides.sessionId && extraOverrides.sessionId !== initialActiveSessionId);
      const isCloudJob = (job.channel || targetChannel) === "cloud_ref";
      const hasRunningLocal = (() => {
        for (const j of imgMap.values()) {
          if (j && j.channel !== "cloud_ref" && isJobRunningStatus(j)) return true;
        }
        return false;
      })();
      // UP-13 & UP-15: Cloud jobs track concurrently in activeImageJobs; local serial queue checks queuedJobIds.length > 0
      const shouldQueueLocal = Boolean(
        !isCloudJob && !isReplaceMode && (hasRunningLocal || state.queuedJobIds.length > 0)
      );
      const optIsBatch = payload.genMode === "batch" && Array.isArray(payload.charIds) && payload.charIds.length >= 2;
      const optKind = job.totalCount > 1 ? (optIsBatch ? "batch" : "multi") : "single";

      if (shouldQueueLocal) {
        state.queuedJobIds.push(job.id);
        if (job.runId) queuedJobRunIds.set(job.id, job.runId);
        const qSid = job.sessionId || submittedSessionId || "";
        if (qSessMap && qSid) qSessMap.set(job.id, qSid);
        if (typeof queuedJobCreatedAts !== "undefined" && queuedJobCreatedAts instanceof Map) {
          queuedJobCreatedAts.set(job.id, Date.now());
        }
        if (!job.rerollWorkId && typeof ensureOptimisticRunInSession === "function") {
          ensureOptimisticRunInSession(job, { kind: optKind, focus: !userSwitchedAway && Boolean(job.sessionId) });
        }
        if (!hasRunningLocal && state.queuedJobIds.length > 0) {
          _advanceLocalQueueImmediately();
        }
        if (wasDraft && !userSwitchedAway) state.draftVersionSessionId = null;
        if (typeof saveTabSessionSnapshot === "function") saveTabSessionSnapshot();
        lastMultiStageSig = "";
        syncStudioUI();
        showToast(
          state.queuedJobIds.length > 0
            ? `已加入队列（当前排队 ${state.queuedJobIds.length} 项）`
            : "已进入生成队列，正在启动…"
        );
        const queuedRefreshSeq = _nextSessionsSeq();
        apiJson("/api/sessions", { timeoutMs: 15000 })
          .then((resSess) => {
            if (!_isLatestSessionsSeq(queuedRefreshSeq) || !resSess || !Array.isArray(resSess.sessions)) return;
            const canFocusQueued = wasDraft && !userSwitchedAway && state.activeSessionId === job.sessionId && !state.draftVersionSessionId;
            mergeSessionsFromServer(resSess.sessions, canFocusQueued ? job.sessionId : null, canFocusQueued ? job.runId : null);
            _markSessionsSyncApplied(queuedRefreshSeq);
            renderHistory();
            syncStudioUI();
          })
          .catch(() => {
            showToast("任务已加入队列，后台刷新列表失败，请稍后刷新查看");
          });
        return true;
      }

      if (isCloudJob && !hasRunningLocal && Array.isArray(state.queuedJobIds) && state.queuedJobIds.length > 0) {
        _advanceLocalQueueImmediately();
      }

      // Register job immediately in activeImageJobs + insert optimistic run BEFORE awaiting /api/sessions
      trackImageJob(job, Date.now());
      _setSessionError(conflictSid, null);
      acquireWakeLockIfEnabled();
      if (wasDraft && !userSwitchedAway) state.draftVersionSessionId = null;
      if (!userSwitchedAway && job.sessionId) {
        state.activeSessionId = job.sessionId;
        if (!job.rerollWorkId) {
          if (typeof ensureOptimisticRunInSession === "function") {
            ensureOptimisticRunInSession(job, { kind: optKind, focus: true });
          }
          state.multiStageView = "grid";
          state.multiFocusIndex = 0;
        }
      } else if (!job.rerollWorkId && typeof ensureOptimisticRunInSession === "function") {
        ensureOptimisticRunInSession(job, { kind: optKind, focus: false });
      }
      syncLegacyActiveImageJob();
      if (typeof saveTabSessionSnapshot === "function") saveTabSessionSnapshot();
      lastMultiStageSig = "";
      syncStudioUI();
      _startImagePollSlot(job.id);

      // Refresh sessions independently so transient /api/sessions errors never lose tracking
      try {
        const submitRefreshSeq = _nextSessionsSeq();
        const resSess = await apiJson("/api/sessions", { timeoutMs: 15000 });
        if (_isLatestSessionsSeq(submitRefreshSeq) && resSess && Array.isArray(resSess.sessions)) {
          const canFocus = !userSwitchedAway && state.activeSessionId === job.sessionId && !state.draftVersionSessionId;
          mergeSessionsFromServer(resSess.sessions, canFocus ? job.sessionId : null, canFocus ? job.runId : null);
          _markSessionsSyncApplied(submitRefreshSeq);
          lastMultiStageSig = "";
          renderHistory();
          syncStudioUI();
        }
      } catch (_) {
        showToast("任务已提交并开始生成，正在后台刷新列表");
      }
      if (payload.quality === "turbo" && payload.actionPresetId === "facepalm_sigh") {
        showToast("「捂脸叹气」在快速模式（8步）易五官漂移，可在提示条切标准精绘（20步）");
      }
      return true;
    } catch (err) {
      if (!newJobAccepted && pausedJobIds.length) {
        pausedJobIds.forEach((jid) => {
          if (imgMap.has(jid)) _startImagePollSlot(jid);
        });
      }
      const errSid = submittedSessionId || state.activeSessionId || "";
      const errMsg = err?.message || "提交生成任务失败";
      _setSessionError(errSid, {
        sessionId: errSid,
        category: err?.category || "config",
        message: errMsg,
        traceIds: err?.traceIds || null,
      });
      syncStudioUI();
      showToast(errMsg);
      return false;
    } finally {
      state.isSubmitting = false;
    }
  }

  async function rerollSingleWorkItem(workId) {
    const w = findWorkById(workId);
    if (!w || isVideoWork(w.item)) return false;
    if (typeof getActiveRerollJobForWork === "function" && getActiveRerollJobForWork(workId)) {
      showToast("该作品正在重抽中，请等待本次完成");
      return false;
    }
    const origCharIds = Array.isArray(w.item.charIds) && w.item.charIds.length
      ? [...w.item.charIds]
      : (w.item.charId ? [w.item.charId] : []);
    if (!origCharIds.length || origCharIds.some((cid) => !characters.some((c) => c.id === cid))) {
      showToast("该作品的原角色已被删除，请切回创作台改选其他角色");
      return false;
    }
    const runActive = _getActiveImageJobForRun(w.run?.id);
    if (runActive && !runActive.rerollWorkId) {
      showToast("该组图片仍在生成中，请等待本组完成后再单张重抽");
      return false;
    }
    const rp = (w.run && w.run.params && typeof w.run.params === "object") ? w.run.params : {};
    const src = { ...w.sess, ...rp };
    const isGroupItem = origCharIds.length >= 2;
    const creationType = src.creationType === "sticker" ? "sticker" : "scene";
    return await runRealGeneration({
      sessionId: w.sess.id,
      activeRunId: w.run?.id || null,
      creationType,
      charIds: origCharIds,
      genMode: isGroupItem ? "group" : "single",
      genCount: 1,
      styleMode: src.styleMode || "world",
      worldId: src.worldId || "amber_noir_film",
      customStyleText: src.customStyleText || "",
      styleRefUrl: src.styleRefUrl || "",
      ratio: src.ratio || (creationType === "sticker" ? "1:1" : "3:4"),
      scenePresetId: creationType === "sticker" ? "free" : (src.scenePresetId || "free"),
      actionPresetId: src.actionPresetId || "none",
      outfitPresetId: src.outfitPresetId || "none",
      scene: String(src.scene ?? ""),
      rerollWorkId: workId,
    });
  }

  function stopSingleImagePoll(jobId) {
    const t = imagePollTimers.get(jobId);
    if (t) clearTimeout(t);
    imagePollTimers.delete(jobId);
    const ac = imagePollAborts.get(jobId);
    if (ac) {
      try { ac.abort(); } catch (_) {}
      imagePollAborts.delete(jobId);
    }
    imagePollEpochs.set(jobId, (imagePollEpochs.get(jobId) || 0) + 1);
  }

  function stopImagePolling() {
    for (const jid of [...new Set([...imagePollTimers.keys(), ...imagePollAborts.keys()])]) {
      stopSingleImagePoll(jid);
    }
  }

  function _advanceLocalQueueImmediately() {
    if (!Array.isArray(state.queuedJobIds) || !state.queuedJobIds.length) return null;
    const imgMap = _ensureActiveImageJobsMap();
    for (const j of imgMap.values()) {
      if (j && j.channel !== "cloud_ref" && isJobRunningStatus(j)) return null;
    }
    const qSessMap = _getQueuedJobSessionIdsMap();
    let nextJobId = null;
    while (state.queuedJobIds.length > 0) {
      const candidate = state.queuedJobIds.shift();
      if (!candidate) continue;
      if (imgMap.has(candidate)) {
        queuedJobRunIds.delete(candidate);
        if (qSessMap) qSessMap.delete(candidate);
        continue;
      }
      nextJobId = candidate;
      break;
    }
    if (!nextJobId) return null;
    const nextRunId = queuedJobRunIds.get(nextJobId) || null;
    queuedJobRunIds.delete(nextJobId);
    const nextSessionId = qSessMap ? (qSessMap.get(nextJobId) || null) : null;
    if (qSessMap) qSessMap.delete(nextJobId);
    if (typeof queuedJobCreatedAts !== "undefined" && queuedJobCreatedAts instanceof Map) {
      queuedJobCreatedAts.delete(nextJobId);
    }
    const placeholder = {
      id: nextJobId,
      runId: nextRunId,
      ...(nextSessionId ? { sessionId: nextSessionId } : {}),
      channel: "local_qwen",
      status: "queued",
      stageText: "即将开始生成…",
      totalCount: 1,
      completedCount: 0,
      stepCurrent: 0,
      stepTotal: 100,
    };
    trackImageJob(placeholder, Date.now());
    if (typeof saveTabSessionSnapshot === "function") saveTabSessionSnapshot();
    _startImagePollSlot(nextJobId, { fromQueue: true });
    return nextJobId;
  }

  async function _handleImageJobTerminal(job, myEpoch) {
    // UP-15: Drop finished job and IMMEDIATELY advance local queue with placeholder BEFORE awaiting /api/sessions!
    _dropTrackedImageJob(job.id);
    const postDropEpoch = imagePollEpochs.get(job.id);
    _advanceLocalQueueImmediately();
    if (typeof saveTabSessionSnapshot === "function") saveTabSessionSnapshot();

    const prevSessionId = state.activeSessionId;
    const termSessionsSeq = _nextSessionsSeq();
    let resSess = null;
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        resSess = await apiJson("/api/sessions", { timeoutMs: 15000 });
        break;
      } catch (_) {
        if (attempt < 2) await new Promise((r) => setTimeout(r, 450 * (attempt + 1)));
      }
    }
    if (imagePollEpochs.get(job.id) !== postDropEpoch) return;

    const stayedOnJobSession = prevSessionId === job.sessionId && state.activeSessionId === job.sessionId;
    const curRun = getActiveRun();
    const isDraftNow = curRun?.id === "draft";
    const curRunHasOtherVideo = Boolean(curRun?.id && curRun.id !== job.runId && getActiveVideoJobForRun(curRun.id));
    // UP-41: Never yank focus away during reroll when user is viewing another run!
    const userViewingOtherRun = Boolean(
      curRun?.id && curRun.id !== "empty" && curRun.id !== job.runId
    );
    const shouldFocusRun = stayedOnJobSession && !isDraftNow && !curRunHasOtherVideo && !userViewingOtherRun;
    const hasFreshSessions = Boolean(resSess && Array.isArray(resSess.sessions));
    const sessionsSuperseded = hasFreshSessions && _isSessionsSyncSuperseded(termSessionsSeq);
    const sessionsApplied = hasFreshSessions && !sessionsSuperseded;
    let followUpOk = false;
    if (sessionsApplied) {
      mergeSessionsFromServer(
        resSess.sessions,
        shouldFocusRun ? job.sessionId : null,
        shouldFocusRun ? job.runId : null
      );
      _markSessionsSyncApplied(termSessionsSeq);
    } else if (!hasFreshSessions && typeof cleanupOptimisticRunInSession === "function") {
      cleanupOptimisticRunInSession(job.sessionId, job.runId);
    } else if (sessionsSuperseded) {
      if (typeof scheduleFollowUpSessionsRefresh === "function") {
        followUpOk = Boolean(await scheduleFollowUpSessionsRefresh({
          focusSessionId: shouldFocusRun ? job.sessionId : null,
          focusRunId: shouldFocusRun ? job.runId : null,
          cleanupSessionId: job.sessionId,
          cleanupRunId: job.runId,
        }));
      } else if (typeof cleanupOptimisticRunInSession === "function") {
        cleanupOptimisticRunInSession(job.sessionId, job.runId);
      }
    }
    if (imagePollEpochs.get(job.id) !== postDropEpoch) return;
    const listRefreshed = sessionsApplied || followUpOk;
    lastMultiStageSig = "";
    lastWorksRenderSig = "";
    renderHistory();
    syncStudioUI();
    if ($("#work-detail-dialog")?.open) syncWorkDetailDialog();

    const warnNote = _formatWarningsNote(job.warnings);
    if (job.status === "completed") {
      _setSessionError(job.sessionId || "", null);
      const chName = CHANNEL_LABELS[job.channel]?.short || "生图引擎";
      const jobRatio = job.ratio || state.ratio;
      const doneCount = job.completedCount ?? (Array.isArray(job.items) ? job.items.length : 0);
      const refreshFailNote = listRefreshed ? "" : "（列表刷新失败，请稍后刷新查看）";
      const msg = (job.rerollWorkId
        ? "已重抽该候选作品"
        : job.totalCount > 1
          ? `已完成 ${doneCount} 张作品生成（${chName}）`
          : `已生成新作品（${chName} · ${jobRatio}）`) + warnNote + refreshFailNote;
      if ((!stayedOnJobSession || !shouldFocusRun) && job.sessionId) {
        showToast(msg, "去查看", () => _jumpToSessionRun(job.sessionId, job.runId, job.activeRunIndex));
      } else {
        showToast(msg);
      }
      if (typeof broadcastSyncEvent === "function") {
        broadcastSyncEvent("sessions_changed", { sessionId: job.sessionId || "" });
      }
    } else if (job.status === "cancelled") {
      showToast((job.stageText || "已取消生成任务") + warnNote);
    } else if (job.status === "failed") {
      const failMsg = (job.error || "生成失败，请检查引擎配置") + warnNote;
      _setSessionError(job.sessionId || "", {
        sessionId: job.sessionId || "",
        message: failMsg,
        category: job.errorCategory || "relay",
        traceIds: job.traceIds || {},
        jobType: "image",
      });
      renderErrorDiagnosticCard();
      if (!stayedOnJobSession && job.sessionId) {
        showToast(failMsg, "去查看", () => _jumpToSessionRun(job.sessionId, job.runId, job.activeRunIndex));
      } else {
        showToast(failMsg);
      }
    }
    releaseWakeLockIfIdle();
  }

  function _startImagePollSlot(jobId, { fromQueue = false } = {}) {
    if (!jobId) return;
    stopSingleImagePoll(jobId);
    const myEpoch = imagePollEpochs.get(jobId) || 1;
    imageJobFailCounts.set(jobId, 0);
    let needsInitialSync = Boolean(fromQueue);

    const imgMap = _ensureActiveImageJobsMap();
    if (!imgMap.has(jobId) && state.activeJob?.id === jobId && isJobRunningStatus(state.activeJob)) {
      trackImageJob(state.activeJob, state.jobStartedAt || Date.now());
    }
    if (!imageJobStartedAts.has(jobId)) {
      const existing = imgMap.get(jobId);
      const fromServer = Number(existing?.createdAt) > 0 ? Math.round(Number(existing.createdAt) * 1000) : 0;
      imageJobStartedAts.set(jobId, fromServer || state.jobStartedAt || Date.now());
    }

    const tick = async () => {
      imagePollTimers.delete(jobId);
      if (imagePollEpochs.get(jobId) !== myEpoch) return;
      const ac = new AbortController();
      imagePollAborts.set(jobId, ac);
      try {
        const job = await apiJson(`/api/jobs/${encodeURIComponent(jobId)}`, { signal: ac.signal, timeoutMs: 15000 });
        if (imagePollEpochs.get(jobId) !== myEpoch) return;
        imageJobFailCounts.set(jobId, 0);

        if (isJobRunningStatus(job)) {
          if (job.cancelRequested === true) state.cancellingJobIds?.add(job.id);
          const isCancelling =
            job.cancelRequested === true ||
            Boolean(state.cancellingJobIds?.has(job.id));
          const merged = isCancelling
            ? { ...job, status: "cancelling", stageText: "正在取消…" }
            : job;
          imgMap.set(job.id, merged);
          syncLegacyActiveImageJob();
        } else {
          imagePollAborts.delete(jobId);
          await _handleImageJobTerminal(job, myEpoch);
          return;
        }

        let itemsChanged = false;
        if (needsInitialSync) {
          needsInitialSync = false;
          if (!job.rerollWorkId && job.sessionId && state.activeSessionId === job.sessionId && job.runId && state.draftVersionSessionId !== job.sessionId) {
            const curRun = getActiveRun();
            const hasCurVideo = Boolean(curRun?.id && curRun.id !== job.runId && getActiveVideoJobForRun(curRun.id));
            if (!hasCurVideo) {
              const s = sessions.find((x) => x.id === job.sessionId);
              const rIdx = s ? s.runs.findIndex((r) => r.id === job.runId) : -1;
              if (s && rIdx >= 0) {
                s.activeRunIndex = rIdx;
                state.multiStageView = "grid";
                state.multiFocusIndex = 0;
              }
            }
          }
          itemsChanged = true;
        }

        // Remove retired run immediately when keep_versions=false swaps on image #1 (never yank focus from user watching another run!)
        if (job.replacedRunId && job.sessionId) {
          const targetSess = sessions.find((s) => s.id === job.sessionId);
          if (targetSess) {
            const oldIdx = targetSess.runs.findIndex((r) => r.id === job.replacedRunId);
            if (oldIdx >= 0 && targetSess.runs.length > 1) {
              const viewingRunId = targetSess.runs[targetSess.activeRunIndex || 0]?.id || "";
              const wasOnJobOrReplaced = viewingRunId === job.replacedRunId || viewingRunId === job.runId;
              targetSess.runs.splice(oldIdx, 1);
              if (wasOnJobOrReplaced) {
                const curIdx = targetSess.runs.findIndex((r) => r.id === job.runId);
                if (curIdx >= 0) targetSess.activeRunIndex = curIdx;
                else targetSess.activeRunIndex = Math.max(0, Math.min(targetSess.activeRunIndex || 0, targetSess.runs.length - 1));
              } else {
                const shifted = oldIdx < (targetSess.activeRunIndex || 0) ? (targetSess.activeRunIndex || 0) - 1 : (targetSess.activeRunIndex || 0);
                targetSess.activeRunIndex = Math.max(0, Math.min(shifted, targetSess.runs.length - 1));
              }
              itemsChanged = true;
            }
          }
        }

        if (job.items && job.items.length > 0) {
          if (job.rerollWorkId) {
            const w = findWorkById(job.rerollWorkId);
            const freshItem = job.items[0];
            if (
              w &&
              freshItem &&
              (w.item.image !== freshItem.image ||
                w.item.captionedImage !== freshItem.captionedImage ||
                w.item.seed !== freshItem.seed ||
                w.item.elapsedSec !== freshItem.elapsedSec)
            ) {
              _assignSafePropsLocal(w.item, freshItem);
              itemsChanged = true;
            }
          } else {
            const targetSess = sessions.find((s) => s.id === job.sessionId);
            const targetRun = targetSess?.runs?.find((r) => r.id === job.runId);
            if (targetRun) {
              if (!Array.isArray(targetRun.items)) targetRun.items = [];
              const existingIds = new Set(targetRun.items.map((it) => it.id));
              const addedIds = [];
              for (const fresh of job.items) {
                if (fresh && fresh.id && !existingIds.has(fresh.id) && !state.deletedWorkIds.has(fresh.id)) {
                  targetRun.items.push(fresh);
                  existingIds.add(fresh.id);
                  addedIds.push(fresh.id);
                  itemsChanged = true;
                }
              }
              // UP-57: Sync newly landed streaming works into open detail lightbox paging list
              if (addedIds.length && $("#work-detail-dialog")?.open) {
                const detailWork = state.activeDetailWorkId ? findWorkById(state.activeDetailWorkId) : null;
                if (detailWork && detailWork.run?.id === job.runId) {
                  const ctx = Array.isArray(state.detailContextIds) ? [...state.detailContextIds] : [state.activeDetailWorkId];
                  for (const nid of addedIds) {
                    if (!ctx.includes(nid)) ctx.push(nid);
                  }
                  state.detailContextIds = ctx;
                  syncWorkDetailDialog();
                }
              }
            }
          }
        }

        const displayJob = imgMap.get(job.id) || job;
        if (itemsChanged) {
          lastMultiStageSig = "";
          renderHistory();
          syncStudioUI();
          if ($("#work-detail-dialog")?.open && job.rerollWorkId && state.activeDetailWorkId === job.rerollWorkId) {
            syncWorkDetailDialog();
          }
        } else {
          updateLiveProgressOnly(displayJob);
        }
      } catch (err) {
        if (err?.name === "AbortError" && !err.isTimeout) return;
        if (imagePollEpochs.get(jobId) !== myEpoch) return;
        const nextFails = (imageJobFailCounts.get(jobId) || 0) + 1;
        imageJobFailCounts.set(jobId, nextFails);
        if (nextFails > 3) {
          const dropped = imgMap.get(jobId);
          _dropTrackedImageJob(jobId);
          if (typeof cleanupOptimisticRunInSession === "function") {
            cleanupOptimisticRunInSession(dropped?.sessionId, dropped?.runId);
          }
          _advanceLocalQueueImmediately();
          if (typeof saveTabSessionSnapshot === "function") saveTabSessionSnapshot();
          renderHistory();
          syncStudioUI();
          showToast(`查询生成进度中断：${err?.message || "连接异常"}`);
          return;
        }
      } finally {
        if (imagePollAborts.get(jobId) === ac) imagePollAborts.delete(jobId);
      }
      if (imagePollEpochs.get(jobId) === myEpoch && imgMap.has(jobId)) {
        const t = setTimeout(tick, 350);
        imagePollTimers.set(jobId, t);
      }
    };
    const t = setTimeout(tick, 220);
    imagePollTimers.set(jobId, t);
  }

  function startPollingJob(jobId, opts = {}) {
    _startImagePollSlot(jobId, opts);
  }

  async function cancelActiveJob(explicitJobId = "") {
    const reqJobId = typeof explicitJobId === "string" ? explicitJobId.trim() : "";
    const imgMap = _ensureActiveImageJobsMap();
    const qSessMap = _getQueuedJobSessionIdsMap();
    const cancelQueuedOrUntracked = async (targetId, isQueuedTarget) => {
      if (state.cancellingJobIds.has(targetId)) return;
      const discardedRunId = queuedJobRunIds.get(targetId) || null;
      const discardedSessId = qSessMap ? (qSessMap.get(targetId) || null) : null;
      state.cancellingJobIds.add(targetId);
      syncStudioUI();
      let keepCancelling = false;
      try {
        const res = await apiJson(`/api/jobs/${encodeURIComponent(targetId)}/cancel`, { method: "POST", body: "{}" });
        if (res?.cancelled === false) {
          let liveInfo = null;
          let probeErr = null;
          try {
            liveInfo = await apiJson(`/api/jobs/${encodeURIComponent(targetId)}`, { timeoutMs: 8000 });
          } catch (e) {
            probeErr = e;
          }
          if (probeErr && probeErr.status !== 404) {
            showToast(probeErr?.message || "无法确认任务状态，请稍后重试取消");
            return;
          }
          state.queuedJobIds = (state.queuedJobIds || []).filter((qid) => qid !== targetId);
          queuedJobRunIds.delete(targetId);
          if (qSessMap) qSessMap.delete(targetId);
          if (typeof queuedJobCreatedAts !== "undefined" && queuedJobCreatedAts instanceof Map) {
            queuedJobCreatedAts.delete(targetId);
          }
          if (liveInfo && isJobRunningStatus(liveInfo)) {
            if (liveInfo.cancelRequested === true) {
              keepCancelling = true;
            } else {
              state.cancellingJobIds.delete(targetId);
            }
            if (liveInfo.jobType === "video") {
              trackVideoJob(liveInfo);
              ensureVideoPolling();
            } else {
              trackImageJob(liveInfo);
              _startImagePollSlot(liveInfo.id);
            }
            acquireWakeLockIfEnabled();
            showToast("任务已开始执行，正在同步进度");
          } else {
            const refreshSeq = _nextSessionsSeq();
            const resSess = await apiJson("/api/sessions", { timeoutMs: 15000 }).catch(() => null);
            if (_isLatestSessionsSeq(refreshSeq) && resSess && Array.isArray(resSess.sessions)) {
              mergeSessionsFromServer(resSess.sessions);
              _markSessionsSyncApplied(refreshSeq);
              lastMultiStageSig = "";
              lastWorksRenderSig = "";
              renderHistory();
            }
            showToast(isQueuedTarget ? "排队任务已开始或已结束" : "任务已结束或正在收尾");
          }
        } else {
          state.queuedJobIds = (state.queuedJobIds || []).filter((qid) => qid !== targetId);
          queuedJobRunIds.delete(targetId);
          if (qSessMap) qSessMap.delete(targetId);
          if (typeof queuedJobCreatedAts !== "undefined" && queuedJobCreatedAts instanceof Map) {
            queuedJobCreatedAts.delete(targetId);
          }
          if (discardedRunId) {
            const ownerSess = discardedSessId
              ? sessions.find((s) => s.id === discardedSessId)
              : sessions.find((s) => Array.isArray(s.runs) && s.runs.some((r) => r?.id === discardedRunId));
            if (ownerSess && Array.isArray(ownerSess.runs)) {
              const rIdx = ownerSess.runs.findIndex(
                (r) => r && r.id === discardedRunId && (!Array.isArray(r.items) || r.items.length === 0)
              );
              if (rIdx >= 0) {
                ownerSess.runs.splice(rIdx, 1);
                if (ownerSess.runs.length === 0) {
                  ownerSess.activeRunIndex = 0;
                  if (state.draftVersionSessionId === ownerSess.id) {
                    state.draftVersionSessionId = null;
                  }
                } else {
                  const prevIdx = ownerSess.activeRunIndex || 0;
                  const nextIdx = rIdx < prevIdx ? prevIdx - 1 : prevIdx;
                  ownerSess.activeRunIndex = Math.max(0, Math.min(nextIdx, ownerSess.runs.length - 1));
                }
              }
            }
          }
          lastMultiStageSig = "";
          lastWorksRenderSig = "";
          renderHistory();
          syncStudioUI();
          showToast(isQueuedTarget ? "已取消排队任务" : "正在取消指定任务…");
          const refreshSeq = _nextSessionsSeq();
          apiJson("/api/sessions", { timeoutMs: 15000 })
            .then((resSess) => {
              if (!_isLatestSessionsSeq(refreshSeq) || !resSess || !Array.isArray(resSess.sessions)) return;
              mergeSessionsFromServer(resSess.sessions);
              _markSessionsSyncApplied(refreshSeq);
              lastMultiStageSig = "";
              lastWorksRenderSig = "";
              renderHistory();
              syncStudioUI();
            })
            .catch(() => {
              showToast("已取消任务，但列表刷新失败，请稍后刷新查看");
            });
          if (typeof broadcastSyncEvent === "function") {
            broadcastSyncEvent("sessions_changed", { sessionId: discardedSessId || "" });
          }
        }
      } catch (err) {
        showToast(err?.message || "取消任务失败");
      } finally {
        if (!keepCancelling) state.cancellingJobIds.delete(targetId);
        if (typeof saveTabSessionSnapshot === "function") saveTabSessionSnapshot();
        releaseWakeLockIfIdle();
        syncStudioUI();
      }
    };
    if (reqJobId) {
      const isQueuedTarget = Array.isArray(state.queuedJobIds) && state.queuedJobIds.includes(reqJobId);
      if (isQueuedTarget && !imgMap.has(reqJobId) && !(state.activeVideoJobs instanceof Map && state.activeVideoJobs.has(reqJobId))) {
        await cancelQueuedOrUntracked(reqJobId, true);
        return;
      }
      if (state.activeVideoJobs instanceof Map && state.activeVideoJobs.has(reqJobId)) {
        await cancelActiveVideoJob(state.activeVideoJobs.get(reqJobId));
        return;
      }
      if (!imgMap.has(reqJobId)) {
        await cancelQueuedOrUntracked(reqJobId, false);
        return;
      }
    }

    const run = getActiveRun();
    const runVidJob = !reqJobId ? getActiveVideoJobForRun(run?.id) : null;
    if (runVidJob) {
      await cancelActiveVideoJob(runVidJob);
      return;
    }
    const targetImgJob = reqJobId
      ? imgMap.get(reqJobId)
      : (_getActiveImageJobForRun(run?.id)
        || (typeof getActiveRerollJobForRun === "function" ? getActiveRerollJobForRun(run) : null)
        || (run?.id && run.id !== "empty" && run.id !== "draft" && state.activeJob?.runId === run.id ? state.activeJob : null));
    if (!targetImgJob || !targetImgJob.id) return;
    const jid = targetImgJob.id;
    // CS-EDGE-07: Prevent double-click duplicate cancel requests
    if (state.cancellingJobIds?.has(jid)) return;
    state.cancellingJobIds?.add(jid);
    syncStudioUI();
    try {
      const res = await apiJson(`/api/jobs/${encodeURIComponent(jid)}/cancel`, { method: "POST", body: "{}" });
      if (res?.cancelled === false) {
        state.cancellingJobIds?.delete(jid);
        showToast("任务已结束或正在收尾");
      } else {
        // CS-UX-02: Mark cancelling locally so immediate re-submit won't silently join dying queue
        const cur = imgMap.get(jid);
        if (cur) {
          imgMap.set(jid, { ...cur, status: "cancelling", stageText: "正在取消…" });
          syncLegacyActiveImageJob();
        } else if (state.activeJob && state.activeJob.id === jid) {
          state.activeJob = { ...state.activeJob, status: "cancelling", stageText: "正在取消…" };
        }
        showToast("正在取消当前任务…");
      }
      syncStudioUI();
    } catch (err) {
      state.cancellingJobIds?.delete(jid);
      syncStudioUI();
      showToast(err?.message || "取消任务失败");
    }
  }

  // =========================================================================
  // Cloud Video & GIF Modal + Non-Blocking Video Job Polling
  // =========================================================================
  function getEffectiveVgenModel() {
    const sel = $("#vgen-model-select");
    const custom = $("#vgen-custom-model-input");
    if (sel?.value === "__custom__") return (custom?.value || "").trim();
    return (sel?.value || state.vgenModel || "").trim();
  }

  function populateVgenModels(preferredModel = "") {
    const provSel = $("#vgen-provider-select");
    const modelSel = $("#vgen-model-select");
    const customInput = $("#vgen-custom-model-input");
    if (!provSel || !modelSel) return;
    const provider = getVideoProviderMeta(provSel.value);
    if (!provider) return;
    const models = provider.models || [];
    modelSel.textContent = "";
    models.forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = m.label || m.id;
      modelSel.appendChild(opt);
    });
    if (provider.supports_custom_model !== false) {
      const cOpt = document.createElement("option");
      cOpt.value = "__custom__";
      cOpt.textContent = "自定义模型名称…";
      modelSel.appendChild(cOpt);
    }
    const target = preferredModel || provider.default_model || models[0]?.id || "";
    if (models.some((m) => m.id === target)) {
      modelSel.value = target;
      if (customInput) {
        customInput.hidden = true;
        customInput.value = "";
      }
    } else if (target && provider.supports_custom_model !== false) {
      modelSel.value = "__custom__";
      if (customInput) {
        customInput.value = target;
        customInput.hidden = false;
      }
    } else {
      modelSel.value = provider.default_model || models[0]?.id || "";
      if (customInput) {
        customInput.hidden = true;
        customInput.value = "";
      }
    }
    state.vgenModel = getEffectiveVgenModel();
  }

  function updateVgenDynamicReadouts({ syncDurInputValue = true } = {}) {
    if (!videoModelsCatalog) return;
    const provId = $("#vgen-provider-select")?.value || state.vgenProvider || "dashscope_wan";
    state.vgenProvider = provId;
    const provider = getVideoProviderMeta(provId);
    const modelId = getEffectiveVgenModel();
    state.vgenModel = modelId;
    const spec = getVideoModelMeta(provId, modelId);

    const resSel = $("#vgen-resolution-select");
    const activeRes = resSel?.value || spec?.default_resolution || "";
    const resDurCap = getModelMaxDurationForRes(spec, activeRes);
    const hasDiscrete = Array.isArray(spec?.allowed_durations) && spec.allowed_durations.length > 0;
    const rawCurDur = Number(state.vgenDurationSec);
    const fallbackDur = Number(spec?.default_duration) || Number(spec?.min_duration) || 5;
    let curDur = Number.isFinite(rawCurDur) ? rawCurDur : fallbackDur;

    if (hasDiscrete) {
      const list = spec.allowed_durations.map((x) => Number(x)).filter((x) => Number.isFinite(x) && x > 0);
      if (list.length > 0) {
        const allowedByRes = resDurCap !== null ? list.filter((x) => x <= resDurCap) : list;
        const validList = allowedByRes.length ? allowedByRes : [list[0]];
        if (!validList.includes(curDur)) {
          const defD = Number(spec.default_duration);
          curDur = validList.includes(defD) ? defD : validList[0];
        }
      }
      state.vgenDurationSec = curDur;
      $$("#vgen-dur-chips [data-vgen-dur]").forEach((b) => {
        const sec = Number(b.dataset.vgenDur);
        const overCap = resDurCap !== null && sec > resDurCap;
        b.disabled = overCap;
        b.title = overCap ? `${activeRes} 最高仅支持 ${resDurCap} 秒` : "";
        b.classList.toggle("active", sec === curDur);
      });
    } else {
      const minD = Number(spec?.min_duration) || 1;
      const baseMaxD = Number(spec?.max_duration) || 60;
      const maxD = resDurCap !== null ? Math.max(minD, Math.min(baseMaxD, resDurCap)) : baseMaxD;
      curDur = Math.max(minD, Math.min(maxD, Math.round(curDur)));
      state.vgenDurationSec = curDur;
      const durRange = $("#vgen-dur-range");
      const durInput = $("#vgen-dur-input");
      if (durRange) {
        durRange.min = String(minD);
        durRange.max = String(maxD);
        durRange.value = String(curDur);
        syncRangeTrackVars(durRange);
      }
      if (durInput) {
        durInput.min = String(minD);
        durInput.max = String(maxD);
        if (syncDurInputValue) durInput.value = String(curDur);
      }
      $$("#vgen-dur-chips [data-vgen-dur]").forEach((b) => {
        const sec = Number(b.dataset.vgenDur);
        const overCap = resDurCap !== null && sec > resDurCap;
        b.disabled = overCap;
        b.title = overCap ? `${activeRes} 最高仅支持 ${resDurCap} 秒` : "";
        b.classList.toggle("active", sec === curDur);
      });
    }

    const autoGifSw = $("#vgen-autogif-switch");
    const autoMax = Number(videoModelsCatalog?.defaults?.gif_auto_max_sec || 8);
    if (autoGifSw && !state.vgenAutoGifTouched) {
      autoGifSw.checked = curDur <= autoMax;
    }

    $$("#vgen-motion-grid [data-motion-id]").forEach((b) => {
      b.classList.toggle("active", b.dataset.motionId === state.vgenMotionPresetId);
    });

    // Cross-provider mismatch & workspace domain warning (UI-08: disable submit on domain error too!)
    const warnBox = $("#vgen-domain-warn");
    const warnText = $("#vgen-domain-warn-text");
    const warnBtn = $("#vgen-warn-open-settings-btn");
    const submitBtn = $("#vgen-submit-btn");
    const provMismatch = Boolean(serverSettings.video_provider && provId !== serverSettings.video_provider);
    let domainBlocked = false;
    if (provMismatch) {
      if (warnText) {
        warnText.textContent = "当前所选平台与「设置 → 视频接口配置」已保存的平台不一致，请先前往设置切换并保存对应密钥";
      }
      if (warnBtn) warnBtn.textContent = "去切换并配置";
      if (warnBox) warnBox.hidden = false;
      domainBlocked = true;
    } else {
      if (warnBtn) warnBtn.textContent = "去设置地址";
      const effBase = (provId === (serverSettings.video_provider || ""))
        ? (serverSettings.video_api_base || provider?.default_api_base || "")
        : (provider?.default_api_base || "");
      updateVideoDomainWarnBox(warnBox, provId, modelId, effBase);
      domainBlocked = Boolean(requiresWorkspaceDomain(provId, modelId) && (isDashScopePublicHost(effBase) || !String(effBase || "").trim()));
    }
    if (submitBtn) submitBtn.disabled = Boolean(state.isSubmittingVideo || domainBlocked);

    // CS-UX-11: Inline duration range check so input & cost bar never silently disagree
    const durInputEl = $("#vgen-dur-input");
    const contWrapForHint = $("#vgen-dur-continuous-wrap");
    let durHintEl = $("#vgen-dur-hint");
    if (durInputEl && !hasDiscrete) {
      if (!durHintEl && contWrapForHint?.parentElement) {
        durHintEl = document.createElement("span");
        durHintEl.id = "vgen-dur-hint";
        durHintEl.className = "url-scheme-warn";
        durHintEl.setAttribute("role", "status");
        durHintEl.setAttribute("aria-live", "polite");
        durHintEl.hidden = true;
        contWrapForHint.insertAdjacentElement("afterend", durHintEl);
      }
      if (durHintEl) durInputEl.setAttribute("aria-describedby", "vgen-dur-hint");
      const minD = Number(spec?.min_duration) || 1;
      const baseMaxD = Number(spec?.max_duration) || 60;
      const maxD = resDurCap !== null ? Math.max(minD, Math.min(baseMaxD, resDurCap)) : baseMaxD;
      const trimmedVal = String(durInputEl.value ?? "").trim();
      const rawIn = Number(trimmedVal);
      const isEmpty = trimmedVal === "";
      const outOfRange = !isEmpty && (!Number.isFinite(rawIn) || rawIn < minD || rawIn > maxD || !Number.isInteger(rawIn));
      const hintMsg = isEmpty
        ? `请输入 ${minD}–${maxD} 秒之间的整数（已按 ${curDur} 秒预估）`
        : outOfRange
          ? `支持整数范围：${minD}–${maxD} 秒（已按 ${curDur} 秒预估）`
          : "";
      durInputEl.title = hintMsg;
      durInputEl.setAttribute("aria-invalid", String(isEmpty || outOfRange));
      if (durHintEl) {
        durHintEl.textContent = hintMsg;
        durHintEl.hidden = !hintMsg;
      }
    } else if (durHintEl) {
      durHintEl.textContent = "";
      durHintEl.hidden = true;
    }

    // Live Cost Bar
    const audioSw = $("#vgen-audio-switch");
    const est = estimateVideoCostClient(provId, modelId, curDur, activeRes, Boolean(audioSw?.checked));
    const costBar = $("#vgen-cost-bar");
    const costIcon = $("#vgen-cost-icon");
    const costText = $("#vgen-cost-text");
    if (costBar && costText) {
      costBar.classList.toggle("warn", Boolean(est.highCostWarning));
      if (costIcon) costIcon.hidden = !est.highCostWarning;
      if (est.known) {
        const rawPart = est.currency === "USD"
          ? `$${est.estimatedAmount}（约 ¥${est.estimatedCny.toFixed(2)}）`
          : `¥${est.estimatedCny.toFixed(2)}`;
        const warnTag = est.highCostWarning ? " · 长视频或高价档位，请确认后提交" : "";
        costText.textContent = `预估参考费用：${rawPart}${est.note ? `（${est.note}）` : ""}${warnTag}`;
      } else {
        costText.textContent = `${est.note || "当前模型暂无法估算参考费用"}${est.highCostWarning ? " · 当前为长视频档位，请注意费用" : ""}`;
      }
    }
  }

  function _isVideoModelBlockedByDomain(providerId, modelId, effBase) {
    return Boolean(
      requiresWorkspaceDomain(providerId, modelId) &&
      (isDashScopePublicHost(effBase) || !String(effBase || "").trim())
    );
  }

  function _findAvailableVideoModel(providerId, targetMode, effBase) {
    const provMeta = getVideoProviderMeta(providerId);
    const models = provMeta?.models || [];
    const candidates = models.filter((m) => Array.isArray(m.modes) && m.modes.includes(targetMode));
    return candidates.find((m) => !_isVideoModelBlockedByDomain(providerId, m.id, effBase)) || candidates[0] || null;
  }

  function _getVgenSrcPreviewUrl(srcWork) {
    if (!srcWork) return "";
    const useOrig = Boolean(srcWork.item.captionedImage && $("#vgen-use-orig-image-check")?.checked !== false);
    return useOrig ? safeAssetUrl(srcWork.item.image) : getWorkDisplayUrl(srcWork.item);
  }

  function _populateVgenLastFrameSelect(excludeWorkId) {
    const lastSel = $("#vgen-last-frame-select");
    const lastImg = $("#vgen-last-frame-img");
    if (!lastSel) return;
    const prevVal = lastSel.value || "";
    const staticWorks = getAllWorks().filter((w) => !isVideoWork(w.item) && w.id !== excludeWorkId);
    lastSel.textContent = "";
    const emptyOpt = document.createElement("option");
    emptyOpt.value = "";
    emptyOpt.textContent = "选择尾帧作品…";
    lastSel.appendChild(emptyOpt);
    staticWorks.forEach((w) => {
      const opt = document.createElement("option");
      opt.value = w.id;
      const rawLbl = `${w.charName} · ${w.sess?.title || ""}`;
      opt.textContent = typeof cpSlice === "function" ? cpSlice(rawLbl, 0, 28) : rawLbl.slice(0, 28);
      lastSel.appendChild(opt);
    });
    if (prevVal && prevVal !== excludeWorkId && staticWorks.some((w) => w.id === prevVal)) {
      lastSel.value = prevVal;
    } else {
      lastSel.value = "";
      if (lastImg) { lastImg.hidden = true; lastImg.removeAttribute("src"); }
    }
  }

  function _shouldShowVgenUseOrigToggle() {
    if (state.vgenMode === "t2v") return false;
    if (state.vgenMode === "r2v") {
      const checkedBoxes = $$("#vgen-r2v-refs-list input[type='checkbox']:checked");
      return checkedBoxes.some((el) => Boolean(findWorkById(el.value)?.item?.captionedImage));
    }
    const srcWork = state.vgenSourceWorkId ? findWorkById(state.vgenSourceWorkId) : null;
    if (srcWork?.item?.captionedImage) return true;
    if (state.vgenMode === "fl2v") {
      const lastId = $("#vgen-last-frame-select")?.value || "";
      const lastWork = lastId ? findWorkById(lastId) : null;
      if (lastWork?.item?.captionedImage) return true;
    }
    return false;
  }

  function _syncVgenUseOrigWrap() {
    const useOrigWrap = $("#vgen-use-orig-image-wrap");
    if (useOrigWrap) useOrigWrap.hidden = !_shouldShowVgenUseOrigToggle();
  }

  function _syncR2vPreviewCard() {
    if (state.vgenMode !== "r2v") return;
    const firstTag = $("#vgen-first-frame-tag");
    const firstImg = $("#vgen-first-frame-img");
    _syncVgenUseOrigWrap();
    const checkedBoxes = $$("#vgen-r2v-refs-list input[type='checkbox']:checked");
    const includeSheet = Boolean($("#vgen-include-sheet-check")?.checked);
    if (checkedBoxes.length > 0) {
      const firstWork = findWorkById(checkedBoxes[0].value);
      if (firstImg) {
        if (firstWork) {
          firstImg.src = _getVgenSrcPreviewUrl(firstWork);
          firstImg.hidden = false;
        } else {
          firstImg.removeAttribute("src");
          firstImg.hidden = true;
        }
      }
      if (firstTag) {
        const extraSheet = includeSheet ? " + 角色三视图" : "";
        firstTag.textContent = `参考图（已选 ${checkedBoxes.length} 张${extraSheet}）`;
      }
    } else {
      if (firstImg) {
        firstImg.removeAttribute("src");
        firstImg.hidden = true;
      }
      if (firstTag) {
        firstTag.textContent = includeSheet ? "参考图（仅角色三视图）" : "未勾选参考图";
      }
    }
  }

  function syncVideoGenModal(opts = {}) {
    if (!videoModelsCatalog) return;
    const overrideRes = opts && typeof opts === "object" ? opts.overrideResolution : undefined;
    const overrideRatio = opts && typeof opts === "object" ? opts.overrideRatio : undefined;
    const provId = $("#vgen-provider-select")?.value || state.vgenProvider || "dashscope_wan";
    state.vgenProvider = provId;
    const modelSel = $("#vgen-model-select");
    const customInput = $("#vgen-custom-model-input");
    if (modelSel && customInput && modelSel.value !== "__custom__") {
      customInput.hidden = true;
      customInput.value = "";
    }
    const modelId = getEffectiveVgenModel();
    state.vgenModel = modelId;
    const spec = getVideoModelMeta(provId, modelId);

    const allowedModes = spec?.modes || ["i2v", "fl2v", "r2v", "t2v"];
    if (!allowedModes.includes(state.vgenMode)) {
      state.vgenMode = allowedModes.includes("i2v") ? "i2v" : allowedModes[0];
    }
    $$("#vgen-mode-seg [data-vgen-mode]").forEach((btn) => {
      const m = btn.dataset.vgenMode;
      const ok = allowedModes.includes(m);
      const isAct = m === state.vgenMode;
      btn.disabled = !ok;
      btn.classList.toggle("active", isAct);
      btn.setAttribute("aria-pressed", String(isAct));
    });

    let srcWork = state.vgenSourceWorkId ? findWorkById(state.vgenSourceWorkId) : null;
    if (srcWork && isVideoWork(srcWork.item)) srcWork = null;
    if (!srcWork && state.vgenSourceWorkId) state.vgenSourceWorkId = null;
    const mediaSec = $("#vgen-media-section");
    const firstWrap = $("#vgen-first-frame-wrap");
    const firstTag = $("#vgen-first-frame-tag");
    const firstImg = $("#vgen-first-frame-img");
    const useOrigWrap = $("#vgen-use-orig-image-wrap");
    const lastWrap = $("#vgen-last-frame-wrap");
    const r2vWrap = $("#vgen-r2v-wrap");
    const r2vRefsList = $("#vgen-r2v-refs-list");
    if (mediaSec) mediaSec.hidden = state.vgenMode === "t2v";
    if (firstWrap) {
      firstWrap.hidden = state.vgenMode === "t2v";
      // UP-44: Keep first-frame selector visible & editable in i2v/fl2v even when a source work is already set
      let firstSel = $("#vgen-first-frame-select");
      if (state.vgenMode === "i2v" || state.vgenMode === "fl2v") {
        if (!firstSel) {
          firstSel = document.createElement("select");
          firstSel.id = "vgen-first-frame-select";
          firstSel.className = "native-select native-select-compact";
          firstSel.setAttribute("aria-label", "选择首帧作品");
          firstSel.addEventListener("change", (ev) => {
            const nextId = ev.target.value || null;
            state.vgenSourceWorkId = nextId;
            _populateVgenLastFrameSelect(nextId);
            _renderR2vRefsPicker(nextId);
            syncVideoGenModal();
          });
          firstWrap.appendChild(firstSel);
        }
        const statics = getAllWorks().filter((w) => !isVideoWork(w.item));
        firstSel.textContent = "";
        const emptyOpt = document.createElement("option");
        emptyOpt.value = "";
        emptyOpt.textContent = statics.length ? "请选择首帧作品…" : "暂无可用静态图";
        firstSel.appendChild(emptyOpt);
        statics.forEach((w) => {
          const opt = document.createElement("option");
          opt.value = w.id;
          const rawLbl = `${w.charName} · ${w.sess?.title || ""}`;
          opt.textContent = typeof cpSlice === "function" ? cpSlice(rawLbl, 0, 28) : rawLbl.slice(0, 28);
          firstSel.appendChild(opt);
        });
        const validSrc = Boolean(state.vgenSourceWorkId && statics.some((w) => w.id === state.vgenSourceWorkId));
        if (!validSrc && state.vgenSourceWorkId) {
          state.vgenSourceWorkId = null;
          srcWork = null;
        }
        firstSel.value = validSrc ? state.vgenSourceWorkId : "";
        firstSel.hidden = false;
      } else if (firstSel) {
        firstSel.hidden = true;
      }
    }
    if (state.vgenMode === "r2v") {
      if (r2vWrap) r2vWrap.hidden = false;
      if (r2vRefsList) {
        r2vRefsList.hidden = r2vRefsList.children.length === 0;
        _syncR2vSelectionLimit(spec);
      }
      _syncR2vPreviewCard();
    } else {
      if (firstTag) firstTag.textContent = "首帧";
      _syncVgenUseOrigWrap();
      if (firstImg) {
        if (srcWork) {
          firstImg.src = _getVgenSrcPreviewUrl(srcWork);
          firstImg.hidden = false;
        } else {
          firstImg.removeAttribute("src");
          firstImg.hidden = true;
        }
      }
      if (r2vWrap) r2vWrap.hidden = true;
      if (r2vRefsList) r2vRefsList.hidden = true;
    }
    if (lastWrap) {
      lastWrap.hidden = state.vgenMode !== "fl2v";
      if (state.vgenMode === "fl2v") {
        _populateVgenLastFrameSelect(state.vgenSourceWorkId);
        const lastImg = $("#vgen-last-frame-img");
        const lastWorkId = $("#vgen-last-frame-select")?.value || "";
        const lastWork = lastWorkId ? findWorkById(lastWorkId) : null;
        if (lastImg && lastWork) {
          lastImg.src = _getVgenSrcPreviewUrl(lastWork);
          lastImg.hidden = false;
        }
        _syncVgenUseOrigWrap();
      }
    }

    // Resolutions (must resolve before duration cap lookup)
    const resSel = $("#vgen-resolution-select");
    const resolutions = spec?.resolutions || ["480P", "720P", "1080P"];
    const prevRes = overrideRes !== undefined ? String(overrideRes || "") : (resSel?.value || "");
    if (resSel) {
      resSel.textContent = "";
      resolutions.forEach((r) => {
        const opt = document.createElement("option");
        opt.value = r;
        opt.textContent = r;
        resSel.appendChild(opt);
      });
      resSel.value = resolutions.includes(prevRes) ? prevRes : (spec?.default_resolution || resolutions[0]);
    }
    const activeRes = resSel?.value || spec?.default_resolution || resolutions[0] || "";
    const resDurCap = getModelMaxDurationForRes(spec, activeRes);

    // Duration chips + continuous range/number input visibility
    const chipsWrap = $("#vgen-dur-chips");
    const contWrap = $("#vgen-dur-continuous-wrap");
    const hasDiscrete = Array.isArray(spec?.allowed_durations) && spec.allowed_durations.length > 0;
    if (hasDiscrete) {
      const list = spec.allowed_durations.map((x) => Number(x));
      if (contWrap) contWrap.hidden = true;
      if (chipsWrap) {
        chipsWrap.textContent = "";
        list.forEach((sec) => {
          const b = document.createElement("button");
          b.type = "button";
          b.className = "mini-pill";
          b.dataset.vgenDur = String(sec);
          b.textContent = `${sec} 秒`;
          b.addEventListener("click", () => {
            if (b.disabled) return;
            state.vgenDurationSec = sec;
            updateVgenDynamicReadouts();
          });
          chipsWrap.appendChild(b);
        });
      }
    } else {
      const minD = Number(spec?.min_duration) || 1;
      const baseMaxD = Number(spec?.max_duration) || 60;
      const maxD = resDurCap !== null ? Math.max(minD, Math.min(baseMaxD, resDurCap)) : baseMaxD;
      if (contWrap) contWrap.hidden = false;
      const quickList = (Array.isArray(spec?.quick_durations) && spec.quick_durations.length)
        ? spec.quick_durations.map((x) => Number(x))
        : [Math.max(minD, 4), Math.min(maxD, 8), Math.min(maxD, 15), maxD].filter((v, i, a) => a.indexOf(v) === i && v >= minD && v <= maxD);
      if (chipsWrap) {
        chipsWrap.textContent = "";
        quickList.forEach((sec) => {
          const b = document.createElement("button");
          b.type = "button";
          b.className = "mini-pill";
          b.dataset.vgenDur = String(sec);
          b.textContent = `${sec} 秒`;
          b.addEventListener("click", () => {
            if (b.disabled) return;
            state.vgenDurationSec = sec;
            updateVgenDynamicReadouts();
          });
          chipsWrap.appendChild(b);
        });
      }
    }

    // Ratios (UP-18: restore "adaptive" when returning from t2v/r2v to i2v/fl2v after passive flip!)
    const ratioSel = $("#vgen-ratio-select");
    const forbidAdaptive = state.vgenMode === "t2v" || (
      provId === "minimax_video" && state.vgenMode === "r2v" && Boolean(spec?.requires_explicit_ratio_in_r2v)
    );
    const ratioOptions = _buildVideoRatioOptions(spec, forbidAdaptive);
    let prevRatio = overrideRatio !== undefined ? String(overrideRatio || "") : (ratioSel?.value || "");
    if (overrideRatio === undefined) {
      const wasForbidMode = vgenPrevModeForRatio === "t2v" || vgenPrevModeForRatio === "r2v";
      const nowAllowsAdaptive = (state.vgenMode === "i2v" || state.vgenMode === "fl2v") && !forbidAdaptive;
      if (wasForbidMode && nowAllowsAdaptive && vgenAdaptiveAutoChanged && (prevRatio === vgenAutoFallbackRatio || prevRatio === "1:1")) {
        prevRatio = "adaptive";
        vgenAdaptiveAutoChanged = false;
        vgenAutoFallbackRatio = "";
      } else if (!forbidAdaptive && prevRatio === "adaptive") {
        vgenAdaptiveAutoChanged = false;
        vgenAutoFallbackRatio = "";
      } else if (forbidAdaptive && prevRatio === "adaptive") {
        vgenAdaptiveAutoChanged = true;
        vgenAutoFallbackRatio = ratioOptions[0] || "1:1";
      }
    }
    vgenPrevModeForRatio = state.vgenMode;
    if (ratioSel) {
      ratioSel.textContent = "";
      ratioOptions.forEach((rt) => {
        const opt = document.createElement("option");
        opt.value = rt;
        opt.textContent = rt === "adaptive" ? "自动跟随首帧" : rt;
        ratioSel.appendChild(opt);
      });
      ratioSel.value = ratioOptions.includes(prevRatio) ? prevRatio : ratioOptions[0];
    }

    // Audio toggle
    const audioWrap = $("#vgen-audio-wrap");
    const audioSw = $("#vgen-audio-switch");
    const canAudio = spec ? Boolean(spec.supports_audio_toggle) : true;
    if (audioWrap) audioWrap.hidden = !canAudio;
    if (audioSw && !canAudio) audioSw.checked = false;

    // Motion presets grid
    const motionGrid = $("#vgen-motion-grid");
    if (motionGrid) {
      const motions = videoModelsCatalog?.motion_presets || [];
      motionGrid.textContent = "";
      motions.forEach((mp) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "vgen-motion-btn";
        b.dataset.motionId = mp.id;
        b.innerHTML = `<i class="ph ${safeIconClass(mp.icon, "ph-sparkle")}" aria-hidden="true"></i><span>${escHtml(mp.label)}</span>`;
        b.addEventListener("click", () => {
          state.vgenMotionPresetId = mp.id;
          updateVgenDynamicReadouts();
        });
        motionGrid.appendChild(b);
      });
    }

    updateVgenDynamicReadouts();
  }

  function _getR2vMaxRefs(spec) {
    const baseMax = Number(spec?.max_ref_images);
    const rawCap = Number.isFinite(baseMax) && baseMax > 0 ? Math.floor(baseMax) : 8;
    const sheetChecked = Boolean($("#vgen-include-sheet-check")?.checked);
    return Math.max(0, rawCap - (sheetChecked ? 1 : 0));
  }

  function _syncR2vSelectionLimit(spec) {
    const listEl = $("#vgen-r2v-refs-list");
    if (!listEl) return;
    const maxTotal = Number(spec?.max_ref_images) > 0 ? Math.floor(Number(spec.max_ref_images)) : 8;
    const effCap = _getR2vMaxRefs(spec);
    const boxes = Array.from(listEl.querySelectorAll("input[type='checkbox']"));
    const checkedBoxes = boxes.filter((b) => b.checked);
    if (checkedBoxes.length > effCap) {
      checkedBoxes.slice(effCap).forEach((b) => { b.checked = false; });
    }
    const nowChecked = boxes.filter((b) => b.checked).length;
    boxes.forEach((b) => {
      b.disabled = !b.checked && nowChecked >= effCap;
    });
    const counter = $("#vgen-r2v-count-badge");
    if (counter) {
      const sheetUsed = Boolean($("#vgen-include-sheet-check")?.checked) ? 1 : 0;
      counter.textContent = `已选 ${nowChecked + sheetUsed} / ${maxTotal}`;
    }
  }

  function _renderR2vRefsPicker(resolvedId) {
    const r2vWrap = $("#vgen-r2v-wrap");
    const r2vRefsList = $("#vgen-r2v-refs-list");
    if (!r2vRefsList) return;

    // Ensure lightweight search + count toolbar exists (CS-UX-11: show ALL library images, not just 8!)
    let toolbar = $("#vgen-r2v-toolbar");
    if (!toolbar && r2vWrap) {
      toolbar = document.createElement("div");
      toolbar.id = "vgen-r2v-toolbar";
      toolbar.style.cssText = "display:flex;align-items:center;gap:8px;margin-block:6px;";
      const searchIn = document.createElement("input");
      searchIn.type = "search";
      searchIn.id = "vgen-r2v-search-input";
      searchIn.className = "popover-input";
      searchIn.placeholder = "搜索参考作品…";
      searchIn.setAttribute("aria-label", "搜索参考作品");
      searchIn.style.flex = "1";
      searchIn.addEventListener("input", () => {
        state.vgenRefSearch = searchIn.value.trim().toLowerCase();
        const q = state.vgenRefSearch;
        let visibleCount = 0;
        r2vRefsList.querySelectorAll("label.vgen-r2v-ref-item").forEach((lbl) => {
          const hide = Boolean(q && !String(lbl.dataset.searchText || "").includes(q));
          lbl.hidden = hide;
          if (!hide) visibleCount += 1;
        });
        const emptyEl = $("#vgen-r2v-empty-msg");
        if (emptyEl) emptyEl.hidden = !(q && visibleCount === 0);
      });
      const badge = document.createElement("span");
      badge.id = "vgen-r2v-count-badge";
      badge.className = "status-pill";
      badge.textContent = "已选 0 / 8";
      toolbar.append(searchIn, badge);
      r2vWrap.insertBefore(toolbar, r2vRefsList);
      if (!$("#vgen-r2v-empty-msg")) {
        const emptyMsg = document.createElement("p");
        emptyMsg.id = "vgen-r2v-empty-msg";
        emptyMsg.className = "settings-diag-note";
        emptyMsg.textContent = "未找到匹配的参考作品";
        emptyMsg.hidden = true;
        r2vWrap.appendChild(emptyMsg);
      }
    }
    const searchEl = $("#vgen-r2v-search-input");
    if (searchEl) searchEl.value = "";
    state.vgenRefSearch = "";
    const emptyMsgEl = $("#vgen-r2v-empty-msg");
    if (emptyMsgEl) emptyMsgEl.hidden = true;

    r2vRefsList.textContent = "";
    const allStatic = getAllWorks()
      .filter((w) => !isVideoWork(w.item))
      .sort((a, b) => (b.createdAt || 0) - (a.createdAt || 0));
    const ordered = [];
    if (resolvedId) {
      const srcEntry = allStatic.find((w) => w.id === resolvedId) || findWorkById(resolvedId);
      if (srcEntry && !isVideoWork(srcEntry.item)) ordered.push(srcEntry);
    }
    for (const w of allStatic) {
      if (!ordered.some((p) => p.id === w.id)) ordered.push(w);
    }
    ordered.forEach((w) => {
      const lbl = document.createElement("label");
      lbl.className = "vgen-r2v-ref-item";
      const labelText = `${w.charName} · ${w.sess?.title || ""}`;
      lbl.dataset.searchText = labelText.toLowerCase();
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = w.id;
      cb.checked = w.id === resolvedId;
      cb.addEventListener("change", () => {
        const spec = getVideoModelMeta($("#vgen-provider-select")?.value || state.vgenProvider, getEffectiveVgenModel());
        _syncR2vSelectionLimit(spec);
        _syncR2vPreviewCard();
      });
      const img = document.createElement("img");
      img.src = getWorkDisplayUrl(w.item);
      img.alt = "";
      const txt = document.createElement("span");
      txt.textContent = typeof cpSlice === "function" ? cpSlice(labelText, 0, 18) : labelText.slice(0, 18);
      lbl.append(cb, img, txt);
      r2vRefsList.appendChild(lbl);
    });
  }

  function openVideoGenDialog(sourceOrOpts = null) {
    if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
    if (!videoModelsCatalog) {
      showToast("视频模型能力表尚未加载，请稍后重试");
      return;
    }
    state.vgenDraftEpoch += 1;
    vgenAdaptiveAutoChanged = false;
    vgenAutoFallbackRatio = "";
    clearInlineModalError("video-gen-inline-error");

    // E2E-09: Support openVideoGenDialog(id), openVideoGenDialog(null), OR openVideoGenDialog({ sourceWorkId, mode })
    const opts = (sourceOrOpts && typeof sourceOrOpts === "object")
      ? sourceOrOpts
      : { sourceWorkId: sourceOrOpts, mode: null };
    const requestedMode = opts.mode ? String(opts.mode).toLowerCase() : null;
    let resolvedId = opts.sourceWorkId || null;
    if (!resolvedId && requestedMode !== "t2v") {
      const curItem = getActiveRun().items?.[0];
      if (curItem && !isVideoWork(curItem)) resolvedId = curItem.id;
    }
    if (requestedMode === "t2v") {
      resolvedId = null;
    } else if (resolvedId) {
      const srcCheck = findWorkById(resolvedId);
      if (!srcCheck || isVideoWork(srcCheck.item)) resolvedId = null;
    }

    state.vgenSourceWorkId = resolvedId || null;
    state.vgenMode = requestedMode || (resolvedId ? "i2v" : "t2v");
    vgenPrevModeForRatio = state.vgenMode;
    state.vgenProvider = serverSettings.video_provider || videoModelsCatalog.defaults?.provider || "dashscope_wan";
    state.vgenModel = serverSettings.video_model || getVideoProviderMeta(state.vgenProvider)?.default_model || "";
    const provMeta = getVideoProviderMeta(state.vgenProvider);
    const effBase = serverSettings.video_api_base || provMeta?.default_api_base || "";
    // UP-16 & UP-44: Auto-switch to a domain-compatible t2v OR i2v model symmetrically when default model mismatches
    let autoSwitchedMsg = "";
    const curSpec = getVideoModelMeta(state.vgenProvider, state.vgenModel);
    const curModes = Array.isArray(curSpec?.modes) ? curSpec.modes : [];
    const curBlocked = _isVideoModelBlockedByDomain(state.vgenProvider, state.vgenModel, effBase);
    if (requestedMode === "t2v") {
      if ((curSpec && curModes.length > 0 && !curModes.includes("t2v")) || curBlocked) {
        const altModel = _findAvailableVideoModel(state.vgenProvider, "t2v", effBase);
        if (altModel && altModel.id && altModel.id !== state.vgenModel) {
          state.vgenModel = altModel.id;
          autoSwitchedMsg = `当前默认模型不支持或不可用于纯文生视频，已自动切换为 ${altModel.id}`;
        }
      }
    } else if (resolvedId && (requestedMode === "i2v" || !requestedMode)) {
      if ((curSpec && curModes.length > 0 && !curModes.includes("i2v")) || curBlocked) {
        const altModel = _findAvailableVideoModel(state.vgenProvider, "i2v", effBase);
        if (altModel && altModel.id && altModel.id !== state.vgenModel) {
          state.vgenModel = altModel.id;
          autoSwitchedMsg = `当前默认模型不支持或不可用于图生视频，已自动切换为 ${altModel.id}`;
        }
      }
    }
    const reset = computeVideoParamReset(
      { durationSec: Number(videoModelsCatalog.defaults?.duration_sec || 5), generateAudio: false },
      state.vgenProvider,
      state.vgenModel,
      state.vgenMode
    );
    state.vgenMode = reset.mode;
    vgenPrevModeForRatio = reset.mode;
    if (autoSwitchedMsg) {
      showToast(autoSwitchedMsg);
    }
    state.vgenDurationSec = reset.durationSec;
    state.vgenMotionPresetId = videoModelsCatalog.defaults?.motion_preset_id || "gentle_blink";
    state.vgenAutoGifTouched = false;
    state.vgenSeed = "";
    state.vgenWatermark = false;

    // CS-UX-11 & UI-08 & UP-42: Always reset paid audio switch, char sheet & orig-image checkboxes on reopen!
    const audioSw = $("#vgen-audio-switch");
    if (audioSw) audioSw.checked = false;
    const origImgCb = $("#vgen-use-orig-image-check");
    if (origImgCb) {
      origImgCb.checked = true;
      if (!origImgCb.dataset.genMediaBound) {
        origImgCb.dataset.genMediaBound = "1";
        origImgCb.addEventListener("change", () => syncVideoGenModal());
      }
    }
    const lastFrameSel = $("#vgen-last-frame-select");
    if (lastFrameSel && !lastFrameSel.dataset.genOrigBound) {
      lastFrameSel.dataset.genOrigBound = "1";
      lastFrameSel.addEventListener("change", () => {
        const lastImg = $("#vgen-last-frame-img");
        const lw = lastFrameSel.value ? findWorkById(lastFrameSel.value) : null;
        if (lastImg) {
          if (lw) {
            lastImg.src = _getVgenSrcPreviewUrl(lw);
            lastImg.hidden = false;
          } else {
            lastImg.hidden = true;
            lastImg.removeAttribute("src");
          }
        }
        _syncVgenUseOrigWrap();
      });
    }
    const ratioSel = $("#vgen-ratio-select");
    if (ratioSel && !ratioSel.dataset.genMediaRatioBound) {
      ratioSel.dataset.genMediaRatioBound = "1";
      ratioSel.addEventListener("change", () => {
        vgenAdaptiveAutoChanged = false;
      });
    }
    const sheetCb = $("#vgen-include-sheet-check");
    if (sheetCb) {
      sheetCb.checked = false;
      if (!sheetCb.dataset.capBound) {
        sheetCb.dataset.capBound = "1";
        sheetCb.addEventListener("change", () => {
          const spec = getVideoModelMeta($("#vgen-provider-select")?.value || state.vgenProvider, getEffectiveVgenModel());
          _syncR2vSelectionLimit(spec);
          _syncR2vPreviewCard();
        });
      }
    }
    if ($("#vgen-seed-input")) $("#vgen-seed-input").value = "";
    if ($("#vgen-watermark-switch")) $("#vgen-watermark-switch").checked = false;

    const provSel = $("#vgen-provider-select");
    if (provSel) provSel.value = state.vgenProvider;
    populateVgenModels(state.vgenModel);

    // Reset tail-frame selection so reopening on another work never leaks prior fl2v selection
    const resetLastSel = $("#vgen-last-frame-select");
    if (resetLastSel) resetLastSel.value = "";
    const resetLastImg = $("#vgen-last-frame-img");
    if (resetLastImg) {
      resetLastImg.hidden = true;
      resetLastImg.removeAttribute("src");
    }
    // Populate tail-frame selector excluding current first frame
    _populateVgenLastFrameSelect(resolvedId);
    _renderR2vRefsPicker(resolvedId);
    if ($("#vgen-custom-motion")) $("#vgen-custom-motion").value = "";
    // UP-18: Explicitly apply reset.resolution / reset.ratio so stale values never stick across opens
    syncVideoGenModal({ overrideResolution: reset.resolution, overrideRatio: reset.ratio });
    openDialogModal($("#video-gen-dialog"));
  }

  function stopSingleVideoPoll(jobId) {
    const t = videoPollTimers.get(jobId);
    if (t) clearTimeout(t);
    videoPollTimers.delete(jobId);
    const ac = videoPollAborts.get(jobId);
    if (ac) {
      try { ac.abort(); } catch (_) {}
      videoPollAborts.delete(jobId);
    }
    videoPollEpochs.set(jobId, (videoPollEpochs.get(jobId) || 0) + 1);
  }

  function stopVideoPolling() {
    for (const jid of [...new Set([...videoPollTimers.keys(), ...videoPollAborts.keys()])]) {
      stopSingleVideoPoll(jid);
    }
  }

  function trackVideoJob(job, startedAt = 0) {
    if (!job || !job.id) return;
    if (!isJobRunningStatus(job)) return;
    let tracked = job;
    if (job.cancelRequested === true || state.cancellingJobIds?.has(job.id)) {
      state.cancellingJobIds?.add(job.id);
      tracked = { ...job, status: "cancelling", stageText: job.stageText || "正在取消…" };
    }
    state.activeVideoJobs.set(job.id, tracked);
    if (!videoJobStartedAts.has(job.id)) {
      const fromServer = Number(job.createdAt) > 0 ? Math.round(Number(job.createdAt) * 1000) : 0;
      videoJobStartedAts.set(job.id, startedAt || fromServer || Date.now());
    }
    videoJobFailCounts.set(job.id, 0);
    syncLegacyActiveVideoJob();
  }

  function _dropTrackedVideoJob(jobId) {
    stopSingleVideoPoll(jobId);
    videoTerminalInFlight.delete(jobId);
    state.activeVideoJobs.delete(jobId);
    videoJobFailCounts.delete(jobId);
    videoJobStartedAts.delete(jobId);
    state.cancellingJobIds?.delete(jobId);
    syncLegacyActiveVideoJob();
    releaseWakeLockIfIdle();
  }

  async function _handleVideoJobTerminal(job, myEpoch) {
    try {
      // UI-07: Refresh /api/sessions with backoff retries BEFORE dropping tracked job so transient network blip NEVER swallows completion!
      const termSessionsSeq = _nextSessionsSeq();
      let resSess = null;
      for (let attempt = 0; attempt < 3; attempt++) {
        try {
          resSess = await apiJson("/api/sessions", { timeoutMs: 15000 });
          break;
        } catch (_) {
          if (attempt < 2) await new Promise((r) => setTimeout(r, 500 * (attempt + 1)));
        }
      }
      if (videoPollEpochs.get(job.id) !== myEpoch) return;

      const stayed = state.activeSessionId === job.sessionId;
      const curRun = getActiveRun();
      const isDraftNow = curRun?.id === "draft";
      const userViewingOtherRun = Boolean(
        curRun?.id && curRun.id !== "empty" && curRun.id !== job.runId
      );
      const curRunHasOtherActive = Boolean(
        curRun?.id &&
        curRun.id !== job.runId &&
        (
          Boolean(_getActiveImageJobForRun(curRun.id)) ||
          getActiveVideoJobForRun(curRun.id)
        )
      );
      const shouldFocusRun = stayed && !isDraftNow && !userViewingOtherRun && !curRunHasOtherActive;

      // E2E-01: Drop tracked job FIRST before syncStudioUI() so Map is empty and overlay/cancel button disappear immediately!
      _dropTrackedVideoJob(job.id);
      const postDropEpoch = videoPollEpochs.get(job.id);
      const hasFreshSessions = Boolean(resSess && Array.isArray(resSess.sessions));
      const sessionsSuperseded = hasFreshSessions && _isSessionsSyncSuperseded(termSessionsSeq);
      const sessionsApplied = hasFreshSessions && !sessionsSuperseded;
      let followUpOk = false;
      if (sessionsApplied) {
        mergeSessionsFromServer(
          resSess.sessions,
          shouldFocusRun ? job.sessionId : null,
          shouldFocusRun ? job.runId : null
        );
        _markSessionsSyncApplied(termSessionsSeq);
      } else if (!hasFreshSessions && typeof cleanupOptimisticRunInSession === "function") {
        cleanupOptimisticRunInSession(job.sessionId, job.runId);
      } else if (sessionsSuperseded) {
        if (typeof scheduleFollowUpSessionsRefresh === "function") {
          followUpOk = Boolean(await scheduleFollowUpSessionsRefresh({
            focusSessionId: shouldFocusRun ? job.sessionId : null,
            focusRunId: shouldFocusRun ? job.runId : null,
            cleanupSessionId: job.sessionId,
            cleanupRunId: job.runId,
          }));
        } else if (typeof cleanupOptimisticRunInSession === "function") {
          cleanupOptimisticRunInSession(job.sessionId, job.runId);
        }
      }
      if (videoPollEpochs.get(job.id) !== postDropEpoch) return;
      const listRefreshed = sessionsApplied || followUpOk;
      lastMultiStageSig = "";
      lastWorksRenderSig = "";
      renderHistory();
      syncStudioUI();
      if ($("#work-detail-dialog")?.open) syncWorkDetailDialog();

      if (job.status === "completed") {
        _setSessionError(job.sessionId || "", null);
        // FE-CONTRACT-06: Surface ALL video warnings, not just warnings[0]!
        const warnNote = _formatWarningsNote(job.warnings);
        const msg = listRefreshed
          ? `视频已生成完毕${warnNote}`
          : `视频已生成完毕${warnNote}（列表刷新失败，请稍后刷新查看）`;
        if ((!stayed || !shouldFocusRun) && job.sessionId) {
          showToast(msg, "去查看", () => _jumpToSessionRun(job.sessionId, job.runId, job.activeRunIndex));
        } else {
          showToast(msg);
        }
        if (typeof broadcastSyncEvent === "function") {
          broadcastSyncEvent("sessions_changed", { sessionId: job.sessionId || "" });
        }
      } else if (job.status === "cancelled") {
        showToast("已取消云端视频任务" + _formatWarningsNote(job.warnings));
      } else if (job.status === "failed") {
        const failMsg = (job.error || "视频生成失败，请检查视频接口配置") + _formatWarningsNote(job.warnings);
        _setSessionError(job.sessionId || "", {
          sessionId: job.sessionId || "",
          message: failMsg,
          category: job.errorCategory || "relay",
          traceIds: job.traceIds || {},
          jobType: "video",
        });
        renderErrorDiagnosticCard();
        if (!stayed && job.sessionId) {
          showToast(failMsg, "去查看", () => _jumpToSessionRun(job.sessionId, job.runId, job.activeRunIndex));
        } else {
          showToast(failMsg);
        }
      } else if (job.status === "interrupted") {
        const msg = (job.error || job.stageText || "视频任务已中断，请检查视频接口配置后重试恢复") + _formatWarningsNote(job.warnings);
        _setSessionError(job.sessionId || "", {
          sessionId: job.sessionId || "",
          message: msg,
          category: job.errorCategory || "config",
          traceIds: job.traceIds || {},
          jobType: "video",
        });
        renderErrorDiagnosticCard();
        if (!stayed && job.sessionId) {
          showToast(msg, "去查看", () => _jumpToSessionRun(job.sessionId, job.runId, job.activeRunIndex));
        } else {
          showToast(msg);
        }
      }
      // UP-39: Refresh recovery badge silently & broadcast recovery_changed on terminal state
      if (typeof loadRecoveryJobs === "function") loadRecoveryJobs({ silent: true });
      if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("recovery_changed", {});
      if (typeof saveTabSessionSnapshot === "function") saveTabSessionSnapshot();
    } finally {
      videoTerminalInFlight.delete(job.id);
    }
  }

  function _startVideoPollSlot(jid) {
    if (!jid || videoPollTimers.has(jid) || videoPollAborts.has(jid) || videoTerminalInFlight.has(jid)) return;
    if (!videoJobStartedAts.has(jid)) {
      const existing = state.activeVideoJobs?.get(jid);
      const fromServer = Number(existing?.createdAt) > 0 ? Math.round(Number(existing.createdAt) * 1000) : 0;
      videoJobStartedAts.set(jid, fromServer || state.videoJobStartedAt || Date.now());
    }
    const myEpoch = (videoPollEpochs.get(jid) || 0) + 1;
    videoPollEpochs.set(jid, myEpoch);

    const tick = async () => {
      videoPollTimers.delete(jid);
      if (videoPollEpochs.get(jid) !== myEpoch || !state.activeVideoJobs.has(jid)) return;
      const ac = new AbortController();
      videoPollAborts.set(jid, ac);
      try {
        const job = await apiJson(`/api/jobs/${encodeURIComponent(jid)}`, { signal: ac.signal, timeoutMs: 15000 });
        if (videoPollEpochs.get(jid) !== myEpoch || !state.activeVideoJobs.has(jid)) return;
        videoJobFailCounts.set(jid, 0);
        if (isJobRunningStatus(job)) {
          if (job.cancelRequested === true) state.cancellingJobIds?.add(jid);
          const isCancelling =
            job.cancelRequested === true ||
            Boolean(state.cancellingJobIds?.has(jid));
          const merged = isCancelling
            ? { ...job, status: "cancelling", stageText: "正在取消…" }
            : job;
          state.activeVideoJobs.set(jid, merged);
          let healedMissingRun = false;
          if (merged.sessionId && merged.runId && typeof ensureOptimisticRunInSession === "function") {
            const ownerSess = sessions.find((s) => s.id === merged.sessionId);
            const hasRun = Boolean(ownerSess && Array.isArray(ownerSess.runs) && ownerSess.runs.some((r) => r.id === merged.runId));
            if (ownerSess && !hasRun) {
              ensureOptimisticRunInSession(merged, { kind: "video", focus: false });
              healedMissingRun = true;
            }
          }
          syncLegacyActiveVideoJob();
          if (healedMissingRun && state.activeSessionId === merged.sessionId) {
            syncStudioUI();
          } else {
            updateLiveProgressOnly(merged);
          }
        } else {
          videoPollAborts.delete(jid);
          videoTerminalInFlight.add(jid);
          await _handleVideoJobTerminal(job, myEpoch);
          return;
        }
      } catch (err) {
        if (err?.name === "AbortError" && !err.isTimeout) return;
        if (videoPollEpochs.get(jid) !== myEpoch || !state.activeVideoJobs.has(jid)) return;
        const nextFails = (videoJobFailCounts.get(jid) || 0) + 1;
        videoJobFailCounts.set(jid, nextFails);
        if (nextFails > 3) {
          const dropped = state.activeVideoJobs.get(jid);
          _dropTrackedVideoJob(jid);
          if (typeof cleanupOptimisticRunInSession === "function") {
            cleanupOptimisticRunInSession(dropped?.sessionId, dropped?.runId);
          }
          if (typeof saveTabSessionSnapshot === "function") saveTabSessionSnapshot();
          renderHistory();
          syncStudioUI();
          showToast(`查询视频进度中断：${err?.message || "连接异常"}`);
          return;
        }
      } finally {
        if (videoPollAborts.get(jid) === ac) videoPollAborts.delete(jid);
      }
      if (videoPollEpochs.get(jid) === myEpoch && state.activeVideoJobs.has(jid)) {
        const t = setTimeout(tick, 1000);
        videoPollTimers.set(jid, t);
      }
    };
    const t = setTimeout(tick, 450);
    videoPollTimers.set(jid, t);
  }

  function ensureVideoPolling() {
    // CS-UX-03: Independent per-job polling slots so one hung request NEVER freezes all video jobs!
    for (const jid of state.activeVideoJobs.keys()) {
      _startVideoPollSlot(jid);
    }
  }

  async function submitVideoGeneration() {
    if (state.isSubmittingVideo) return;
    clearInlineModalError("video-gen-inline-error");
    const provider = $("#vgen-provider-select")?.value || state.vgenProvider;
    const model = getEffectiveVgenModel();
    const refWorkIds = state.vgenMode === "r2v"
      ? $$("#vgen-r2v-refs-list input[type='checkbox']:checked").map((el) => el.value).filter(Boolean)
      : [];
    const includeCharSheet = state.vgenMode === "r2v" && Boolean($("#vgen-include-sheet-check")?.checked);
    const lastFrameWorkId = state.vgenMode === "fl2v" ? ($("#vgen-last-frame-select")?.value || "") : "";
    const guardPayload = {
      sourceWorkId: state.vgenMode === "t2v" ? null : state.vgenSourceWorkId,
      mode: state.vgenMode,
      provider,
      model,
      durationSec: Number(state.vgenDurationSec) || 5,
      resolution: $("#vgen-resolution-select")?.value || "720P",
      ratio: $("#vgen-ratio-select")?.value || "adaptive",
      generateAudio: Boolean($("#vgen-audio-switch")?.checked),
      autoGif: Boolean($("#vgen-autogif-switch")?.checked),
      motionPresetId: state.vgenMotionPresetId || "gentle_blink",
      customMotion: ($("#vgen-custom-motion")?.value || "").trim(),
      lastFrameWorkId,
      refWorkIds,
      includeCharSheet,
    };
    if (state.vgenMode === "t2v" || !guardPayload.sourceWorkId) {
      guardPayload.sessionId = getActiveSession()?.id || null;
      guardPayload.charIds = getSelectedChars().map((c) => c.id);
    }
    if (state.vgenMode === "i2v" || state.vgenMode === "fl2v" || state.vgenMode === "r2v") {
      const origChk = $("#vgen-use-orig-image-check");
      if (origChk) guardPayload.useOriginalImage = Boolean(origChk.checked);
    }
    // CS-VID-11: Optional seed & watermark fields (null-safe)
    const seedRaw = String($("#vgen-seed-input")?.value || "").trim();
    if (seedRaw && /^\d+$/.test(seedRaw)) {
      const seedNum = Number(seedRaw);
      if (Number.isSafeInteger(seedNum)) guardPayload.seed = seedNum;
    }
    const wmEl = $("#vgen-watermark-switch");
    if (wmEl) guardPayload.watermark = Boolean(wmEl.checked);

    const guard = runPreflightGuard("video", guardPayload);
    if (!guard.ok) {
      setInlineModalError("video-gen-inline-error", guard.message, guard.actionLabel ? {
        actionLabel: guard.actionLabel,
        onAction: () => {
          closeDialogSmooth($("#video-gen-dialog"));
          _openSettingsFocus(guard.focusSelector);
        },
      } : {});
      if (!guard.actionLabel && guard.focusSelector) {
        const focusEl = document.querySelector(guard.focusSelector);
        if (focusEl) {
          try { focusEl.scrollIntoView({ behavior: "smooth", block: "center" }); } catch (_) {}
          try {
            const firstFocusable = focusEl.matches("input,select,textarea,button,[tabindex]")
              ? focusEl
              : focusEl.querySelector("input:not([disabled]),select:not([disabled]),textarea:not([disabled]),button:not([disabled])");
            (firstFocusable || focusEl).focus();
          } catch (_) {}
        }
      }
      showToast(guard.message, guard.actionLabel || undefined, guard.actionLabel ? () => {
        closeDialogSmooth($("#video-gen-dialog"));
        _openSettingsFocus(guard.focusSelector);
      } : undefined);
      return;
    }

    const est = estimateVideoCostClient(provider, model, guardPayload.durationSec, guardPayload.resolution, guardPayload.generateAudio);
    const submitEpoch = state.vgenDraftEpoch;
    const prevSessionId = state.activeSessionId;
    const runIdAtSubmit = getActiveRun()?.id || null;
    state.isSubmittingVideo = true;
    const btn = $("#vgen-submit-btn");
    if (btn) btn.disabled = true;
    try {
      const job = await apiJson("/api/video/generate", { method: "POST", body: JSON.stringify(guardPayload), timeoutMs: 45000 });
      if (!job || typeof job !== "object" || !job.id) {
        throw new Error("视频生成接口响应异常，未返回有效任务编号");
      }
      _nextSessionsSeq();
      const isSameDraft = submitEpoch === state.vgenDraftEpoch && Boolean($("#video-gen-dialog")?.open);
      _setSessionError(job.sessionId || prevSessionId || "", null);
      trackVideoJob(job, Date.now());
      acquireWakeLockIfEnabled();
      let loadedTargetOnSubmit = false;
      if (isSameDraft) {
        // UP-43: Clear draftVersionSessionId immediately, save old draft, insert optimistic run & focus immediately
        state.draftVersionSessionId = null;
        if (prevSessionId && job.sessionId && prevSessionId !== job.sessionId) {
          if (typeof _saveSessionDraftSnapshot === "function") _saveSessionDraftSnapshot(prevSessionId);
          state.activeSessionId = job.sessionId;
          const targetSess = sessions.find((s) => s.id === job.sessionId);
          if (targetSess) {
            if (typeof ensureOptimisticRunInSession === "function") {
              ensureOptimisticRunInSession(job, { kind: "video", focus: true });
            }
            if (typeof loadSessionIntoState === "function") {
              loadSessionIntoState(targetSess, { preserveDraft: false });
              loadedTargetOnSubmit = true;
            }
          }
        } else if (job.sessionId) {
          state.activeSessionId = job.sessionId;
          if (typeof ensureOptimisticRunInSession === "function") {
            ensureOptimisticRunInSession(job, { kind: "video", focus: true });
          }
        }
      } else if (job.sessionId && typeof ensureOptimisticRunInSession === "function") {
        ensureOptimisticRunInSession(job, { kind: "video", focus: false });
      }
      syncLegacyActiveVideoJob();
      const targetRunIdAfterSubmit = isSameDraft ? (getActiveRun()?.id || job.runId || runIdAtSubmit) : null;
      if (typeof saveTabSessionSnapshot === "function") saveTabSessionSnapshot();
      if (isSameDraft) switchView("studio");
      lastMultiStageSig = "";
      renderHistory();
      syncStudioUI();
      ensureVideoPolling();
      if (isSameDraft) {
        await closeDialogSmooth($("#video-gen-dialog"));
        if ($("#work-detail-dialog")?.open) await closeDialogSmooth($("#work-detail-dialog"));
      }
      const costHint = est.known ? ` · 预估 ¥${est.estimatedCny.toFixed(2)}` : "";
      if (!isSameDraft && job.sessionId) {
        showToast(`已提交视频任务（${model} · ${guardPayload.durationSec}s${costHint}）`, "去查看", () => _jumpToSessionRun(job.sessionId, job.runId));
      } else {
        showToast(`已提交视频任务（${model} · ${guardPayload.durationSec}s${costHint}）`);
      }

      // UP-43: Sequenced best-effort session refresh that respects user's current view
      const myRefreshSeq = ++videoSessionsRefreshSeq;
      const myGlobalSessSeq = _nextSessionsSeq();
      const submittedSid = job.sessionId;
      const submittedRid = job.runId;
      (async () => {
        for (let i = 0; i < 2; i++) {
          try {
            const resSess = await apiJson("/api/sessions", { timeoutMs: 15000 });
            if (myRefreshSeq !== videoSessionsRefreshSeq || !_isLatestSessionsSeq(myGlobalSessSeq)) return;
            if (!resSess || !Array.isArray(resSess.sessions)) return;
            const userStayedOnTarget = isSameDraft && state.activeSessionId === submittedSid;
            const curRun = getActiveRun();
            const userSwitchedRun = Boolean(
              curRun?.id &&
              curRun.id !== "empty" &&
              curRun.id !== "draft" &&
              curRun.id !== submittedRid &&
              curRun.id !== targetRunIdAfterSubmit &&
              !(prevSessionId === submittedSid && targetRunIdAfterSubmit === runIdAtSubmit && curRun.id === runIdAtSubmit)
            );
            const shouldFocus = userStayedOnTarget && !state.draftVersionSessionId && !userSwitchedRun;
            mergeSessionsFromServer(
              resSess.sessions,
              shouldFocus ? submittedSid : null,
              shouldFocus ? submittedRid : null
            );
            _markSessionsSyncApplied(myGlobalSessSeq);
            if (isSameDraft && prevSessionId !== submittedSid && !loadedTargetOnSubmit && userStayedOnTarget) {
              const targetSess = sessions.find((s) => s.id === submittedSid);
              if (targetSess && typeof loadSessionIntoState === "function") loadSessionIntoState(targetSess);
            }
            lastMultiStageSig = "";
            renderHistory();
            syncStudioUI();
            return;
          } catch (_) {
            if (i === 0) await new Promise((r) => setTimeout(r, 800));
          }
        }
        showToast("任务已提交并开始生成，正在后台刷新列表");
      })();
    } catch (err) {
      const errMsg = err?.message || "提交视频任务失败";
      if (submitEpoch === state.vgenDraftEpoch && Boolean($("#video-gen-dialog")?.open)) {
        setInlineModalError("video-gen-inline-error", errMsg, { retryLabel: "重试", onRetry: () => submitVideoGeneration() });
      }
      showToast(errMsg);
    } finally {
      state.isSubmittingVideo = false;
      // FE-CONTRACT-06: Always recompute submit button disabled state via updateVgenDynamicReadouts()!
      updateVgenDynamicReadouts();
    }
  }

  async function cancelActiveVideoJob(targetJob = null) {
    const job = targetJob || getActiveVideoJobForRun(getActiveRun()?.id) || state.activeVideoJob;
    if (!job || !job.id) return;
    // CS-EDGE-07: Prevent double-click duplicate cancel POSTs
    if (state.cancellingJobIds?.has(job.id)) return;
    state.cancellingJobIds?.add(job.id);
    syncStudioUI();
    try {
      const res = await apiJson(`/api/jobs/${encodeURIComponent(job.id)}/cancel`, { method: "POST", body: "{}" });
      if (res?.cancelled === false) {
        state.cancellingJobIds?.delete(job.id);
        showToast("任务已结束或正在收尾");
      } else {
        const cur = state.activeVideoJobs.get(job.id);
        if (cur) {
          state.activeVideoJobs.set(job.id, { ...cur, status: "cancelling", stageText: "正在取消…" });
          syncLegacyActiveVideoJob();
        }
        showToast("正在取消视频任务…");
      }
      syncStudioUI();
    } catch (err) {
      state.cancellingJobIds?.delete(job.id);
      syncStudioUI();
      showToast(err?.message || "取消视频任务失败");
    }
  }

