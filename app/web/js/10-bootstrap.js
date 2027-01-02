"use strict";

  // =========================================================================
  // Bootstrap from Real Backend
  // =========================================================================
  let _bootstrapListenersReady = false;
  let _updateCheckTimer = null;

  function _resetBootstrapJobState() {
    if (typeof stopImagePolling === "function") {
      stopImagePolling();
    } else if (typeof stopSingleImagePoll === "function" && state.activeImageJobs instanceof Map) {
      for (const jid of [...state.activeImageJobs.keys()]) stopSingleImagePoll(jid);
    }
    if (typeof stopVideoPolling === "function") {
      stopVideoPolling();
    }
    if (state.activeImageJobs instanceof Map) state.activeImageJobs.clear();
    if (state.activeVideoJobs instanceof Map) state.activeVideoJobs.clear();
    if (state.cancellingJobIds instanceof Set) state.cancellingJobIds.clear();
    state.activeJob = null;
    state.jobStartedAt = 0;
    state.activeVideoJob = null;
    state.videoJobStartedAt = 0;
    if (typeof imageJobFailCounts !== "undefined" && imageJobFailCounts instanceof Map) imageJobFailCounts.clear();
    if (typeof imageJobStartedAts !== "undefined" && imageJobStartedAts instanceof Map) imageJobStartedAts.clear();
    if (typeof videoJobFailCounts !== "undefined" && videoJobFailCounts instanceof Map) videoJobFailCounts.clear();
    if (typeof videoJobStartedAts !== "undefined" && videoJobStartedAts instanceof Map) videoJobStartedAts.clear();
    state.queuedJobIds = [];
    queuedJobRunIds.clear();
    queuedJobSessionIds.clear();
  }

  async function init() {
    if (!_bootstrapListenersReady) {
      _bootstrapListenersReady = true;
      setupDialogsAndPopovers();
      bindEvents();
    }
    _resetBootstrapJobState();
    try {
      const boot = await apiJson("/api/bootstrap");
      if (!boot || !boot.presets) {
        throw new Error("初始化数据不完整，请重试");
      }
      const presets = boot.presets;
      const settingsDlgOpen = Boolean($("#settings-dialog")?.open);
      const dirtyLocal = settingsDlgOpen && typeof isSettingsDirty === "function" ? isSettingsDirty("local") : false;
      const dirtyCloud = settingsDlgOpen && typeof isSettingsDirty === "function" ? isSettingsDirty("cloud") : false;
      const dirtyVideo = settingsDlgOpen && typeof isSettingsDirty === "function" ? isSettingsDirty("video") : false;
      const dirtyAny = dirtyLocal || dirtyCloud || dirtyVideo;

      characters = [...presets.variants, ...(boot.customCharacters || [])];
      styleWorlds = presets.styles;
      scenePresets = presets.scenes;
      actionPresets = presets.actions || [];
      outfitPresets = presets.outfits || [];
      outfitCategories = presets.outfit_categories || [];
      creationTypes = presets.creation_types || [];
      imageModelsCatalog = presets.image_models || null;
      videoModelsCatalog = presets.video_models || null;
      aspectRatios = presets.aspect_ratios.map((r) => r.id);
      sessions = boot.sessions || [];
      serverSettings = boot.settings || {};
      environment = boot.environment || null;

      // Keep active channel strictly within valid channels (local_qwen / cloud_ref)
      const configuredChan = serverSettings.channel;
      const validChanSet = new Set(["local_qwen", "cloud_ref"]);
      const recChan = validChanSet.has(environment?.recommended_channel) ? environment.recommended_channel : "local_qwen";
      if (!dirtyAny) {
        if (configuredChan && !validChanSet.has(configuredChan)) {
          state.channel = recChan;
        } else if (configuredChan === "local_qwen" && environment && !environment.local_ready && !serverSettings.onboarding_done) {
          state.channel = recChan;
        } else {
          state.channel = configuredChan || recChan;
        }
        state.speed = serverSettings.quality || "turbo";
        state.submitKey = serverSettings.submit_key || "enter";
        state.autoYieldLight = serverSettings.auto_yield_light !== false;

        if ($("#setting-keep-versions")) $("#setting-keep-versions").checked = serverSettings.keep_versions !== false;
        if ($("#setting-prevent-sleep")) $("#setting-prevent-sleep").checked = serverSettings.prevent_sleep !== false;
        if ($("#setting-update-check")) $("#setting-update-check").checked = serverSettings.update_check_enabled !== false;
        if ($("#setting-auto-yield-light")) $("#setting-auto-yield-light").checked = state.autoYieldLight;
        $$("#setting-submit-key-seg .mini-seg-btn").forEach((x) => {
          const active = x.dataset.submitKey === state.submitKey;
          x.classList.toggle("active", active);
          x.setAttribute("aria-pressed", String(active));
        });
        const initQueueMode = serverSettings.queue_mode || "queue";
        $$("#setting-queue-seg .mini-seg-btn").forEach((x) => {
          const active = x.dataset.queueMode === initQueueMode;
          x.classList.toggle("active", active);
          x.setAttribute("aria-pressed", String(active));
        });
      }

      renderScenePresetsAndRatios();
      if (!dirtyCloud) populateCloudProtocolSelect();
      if (!dirtyVideo) populateVideoSettingsSelects();
      if (!dirtyAny) {
        applyScheme(getCurrentScheme(), false, { broadcast: false });
        setStudioLayout(serverSettings.layout || "chat", false);
      }
      syncEnvironmentUI({
        hydrateLocal: !dirtyLocal,
        hydrateCloud: !dirtyCloud,
        hydrateVideo: !dirtyVideo,
      });
      renderAssetsView();
      initCrossTabSync();

      try {
        const instSt = await apiJson("/api/setup/install-status", { timeoutMs: 8000 });
        state.isLocalInstallRunning = Boolean(instSt && instSt.running);
        if (state.isLocalInstallRunning) {
          acquireWakeLockIfEnabled();
          if (typeof ensureBackgroundInstallWatcher === "function") {
            ensureBackgroundInstallWatcher();
          }
        }
      } catch (_) {}

      const tabSnap = typeof loadTabSessionSnapshot === "function" ? loadTabSessionSnapshot() : null;
      const activeImgJobs = (Array.isArray(boot.activeJobs) ? boot.activeJobs : []).filter((j) => j && j.id);
      const activeVidJobs = (Array.isArray(boot.activeVideoJobs) ? boot.activeVideoJobs : []).filter((j) => j && j.id);

      // Check jobs that were pending before F5 and finished/failed/transitioned during reload (UP-40)
      let recoveredTerminalJob = null;
      let needsFreshSessions = false;
      if (tabSnap?.pendingJobIds?.length) {
        const activeIdSet = new Set([...activeImgJobs, ...activeVidJobs].map((j) => j.id));
        const missingIds = [...new Set(tabSnap.pendingJobIds.filter((id) => id && !activeIdSet.has(id)))];
        if (missingIds.length) {
          const settled = await Promise.allSettled(
            missingIds.map((mid) => apiJson(`/api/jobs/${encodeURIComponent(mid)}`, { timeoutMs: 8000 }))
          );
          for (const res of settled) {
            if (res.status !== "fulfilled") continue;
            const jInfo = res.value;
            if (!jInfo || !jInfo.id) continue;
            if (isJobRunningStatus(jInfo)) {
              if (jInfo.jobType === "video") {
                if (!activeVidJobs.some((v) => v.id === jInfo.id)) activeVidJobs.push(jInfo);
              } else if (!activeImgJobs.some((i) => i.id === jInfo.id)) {
                activeImgJobs.push(jInfo);
              }
              activeIdSet.add(jInfo.id);
              continue;
            }
            if (jInfo.status === "completed") {
              if (jInfo.rerollWorkId) {
                needsFreshSessions = true;
              } else {
                const targetSess = jInfo.sessionId ? sessions.find((s) => s.id === jInfo.sessionId) : null;
                const targetRun = targetSess && jInfo.runId
                  ? (targetSess.runs || []).find((r) => r.id === jInfo.runId)
                  : null;
                const expectedCount = Math.max(1, Number(jInfo.totalCount) || 1);
                const hasResult = Boolean(
                  targetRun &&
                  Array.isArray(targetRun.items) &&
                  (jInfo.jobType === "video"
                    ? targetRun.items.some((it) => isVideoWork(it))
                    : targetRun.items.length >= expectedCount)
                );
                if (!hasResult) needsFreshSessions = true;
              }
            }
            if (Array.isArray(jInfo.conflictsResolved) && jInfo.conflictsResolved.length > 0) {
              setSessionConflict(jInfo.sessionId || tabSnap.activeSessionId, {
                sessionId: jInfo.sessionId || tabSnap.activeSessionId,
                conflicts: jInfo.conflictsResolved,
                payload: {},
              });
            }
            if (jInfo.status === "failed" || jInfo.status === "interrupted") {
              setSessionError(jInfo.sessionId || tabSnap.activeSessionId, {
                sessionId: jInfo.sessionId || tabSnap.activeSessionId,
                category: jInfo.errorCategory || (jInfo.status === "interrupted" ? "config" : "relay"),
                message: jInfo.error || (jInfo.status === "interrupted"
                  ? (jInfo.stageText || "视频任务已中断，请检查视频接口配置后重试恢复")
                  : "刷新前提交的任务已失败"),
                traceIds: jInfo.traceIds || null,
              });
            }
            if (!recoveredTerminalJob && jInfo.sessionId) {
              recoveredTerminalJob = jInfo;
            }
          }
        }
      }

      if (needsFreshSessions) {
        const resSess = await apiJson("/api/sessions", { timeoutMs: 12000 }).catch(() => null);
        if (resSess && Array.isArray(resSess.sessions)) {
          sessions = resSess.sessions;
        }
      }
      if (recoveredTerminalJob && !sessions.some((s) => s.id === recoveredTerminalJob.sessionId)) {
        recoveredTerminalJob = null;
      }

      const hasActiveJobs = activeImgJobs.length > 0;
      const hasActiveVideoJobs = activeVidJobs.length > 0;
      const primaryImgJob = hasActiveJobs
        ? (activeImgJobs.find((j) => j.status === "running") || activeImgJobs[0])
        : null;
      const firstActiveAny = primaryImgJob || activeVidJobs[0] || null;
      const targetActiveSess = firstActiveAny?.sessionId
        ? sessions.find((s) => s.id === firstActiveAny.sessionId)
        : null;

      // Restore conflictsResolved from any active image/video jobs (UP-40)
      [...activeImgJobs, ...activeVidJobs].forEach((aj) => {
        if (aj && Array.isArray(aj.conflictsResolved) && aj.conflictsResolved.length > 0) {
          setSessionConflict(aj.sessionId || state.activeSessionId, {
            sessionId: aj.sessionId || state.activeSessionId,
            conflicts: aj.conflictsResolved,
            payload: {},
          });
        }
      });

      const tabSavedSess = tabSnap?.activeSessionId
        ? sessions.find((s) => s.id === tabSnap.activeSessionId)
        : null;
      const terminalSess = recoveredTerminalJob?.sessionId
        ? sessions.find((s) => s.id === recoveredTerminalJob.sessionId)
        : null;

      // Reset stale job & queue state before rebuilding from server snapshot (safe for init retry)
      _resetBootstrapJobState();

      // Register active image/video jobs and align each active session's activeRunIndex BEFORE first loadSessionIntoState()
      const extraActivePollIds = [];
      let primaryImgPollId = null;
      if (hasActiveJobs && primaryImgJob) {
        const firstJob = primaryImgJob;
        primaryImgPollId = firstJob.id;
        let hasPolledLocal = firstJob.channel !== "cloud_ref";
        if (firstJob.cancelRequested === true) {
          state.cancellingJobIds.add(firstJob.id);
        }
        state.activeJob = firstJob;
        if (state.activeImageJobs instanceof Map) state.activeImageJobs.set(firstJob.id, firstJob);
        state.jobStartedAt = Number(firstJob.createdAt) > 0 ? Math.round(Number(firstJob.createdAt) * 1000) : Date.now();
        if (!firstJob.rerollWorkId && typeof ensureOptimisticRunInSession === "function") {
          ensureOptimisticRunInSession(firstJob, { kind: firstJob.totalCount > 1 ? "multi" : "single", focus: true });
        }
        for (const extraJob of activeImgJobs) {
          if (extraJob.id === firstJob.id) continue;
          if (extraJob.cancelRequested === true) state.cancellingJobIds.add(extraJob.id);
          const isLocalExtra = extraJob.channel !== "cloud_ref";
          const shouldPollExtra =
            extraJob.channel === "cloud_ref" ||
            extraJob.status === "running" ||
            (isLocalExtra && !hasPolledLocal);
          if (shouldPollExtra && state.activeImageJobs instanceof Map) {
            if (isLocalExtra) hasPolledLocal = true;
            state.activeImageJobs.set(extraJob.id, extraJob);
            extraActivePollIds.push(extraJob.id);
            if (!extraJob.rerollWorkId && typeof ensureOptimisticRunInSession === "function") {
              ensureOptimisticRunInSession(extraJob, { kind: extraJob.totalCount > 1 ? "multi" : "single", focus: true });
            }
          } else if (!state.queuedJobIds.includes(extraJob.id)) {
            state.queuedJobIds.push(extraJob.id);
            if (extraJob.runId) queuedJobRunIds.set(extraJob.id, extraJob.runId);
            if (extraJob.sessionId) queuedJobSessionIds.set(extraJob.id, extraJob.sessionId);
            if (!extraJob.rerollWorkId && typeof ensureOptimisticRunInSession === "function") {
              ensureOptimisticRunInSession(extraJob, { kind: extraJob.totalCount > 1 ? "multi" : "single", focus: false });
            }
          }
        }
      }
      if (hasActiveVideoJobs) {
        activeVidJobs.forEach((vj) => {
          if (vj?.cancelRequested === true && vj?.id) {
            state.cancellingJobIds.add(vj.id);
          }
          trackVideoJob(vj);
          if (typeof ensureOptimisticRunInSession === "function") {
            ensureOptimisticRunInSession(vj, { kind: "video", focus: true });
          }
        });
      }

      // Remember and restore active session with running image OR video job, or pre-reload session (CS-UX-04 / UP-40)
      if (targetActiveSess) {
        const targetRunIdx = firstActiveAny.runId
          ? (targetActiveSess.runs || []).findIndex((r) => r.id === firstActiveAny.runId)
          : -1;
        if (targetRunIdx >= 0) targetActiveSess.activeRunIndex = targetRunIdx;
        state.activeSessionId = targetActiveSess.id;
        loadSessionIntoState(targetActiveSess);
      } else if (terminalSess) {
        const targetRunIdx = recoveredTerminalJob.runId
          ? (terminalSess.runs || []).findIndex((r) => r.id === recoveredTerminalJob.runId)
          : -1;
        if (targetRunIdx >= 0) terminalSess.activeRunIndex = targetRunIdx;
        state.activeSessionId = terminalSess.id;
        loadSessionIntoState(terminalSess);
      } else if (tabSavedSess) {
        state.activeSessionId = tabSavedSess.id;
        loadSessionIntoState(tabSavedSess);
      } else if (sessions.length > 0 && (hasActiveJobs || hasActiveVideoJobs || isBlankSession(sessions[0]))) {
        state.activeSessionId = sessions[0].id;
        loadSessionIntoState(sessions[0]);
      } else {
        let opened = false;
        try {
          opened = await startBlankCreation();
        } catch (createErr) {
          console.warn("startBlankCreation failed", createErr);
        }
        if (!opened && sessions.length > 0) {
          state.activeSessionId = sessions[0].id;
          loadSessionIntoState(sessions[0]);
        } else if (!opened) {
          renderCharacterSelectors();
          renderWorldSelectors();
          syncStudioUI();
        }
      }

      if (
        tabSnap?.autoPostCaption &&
        tabSnap.autoPostCaption.style !== "none" &&
        tabSnap.activeSessionId &&
        state.activeSessionId === tabSnap.activeSessionId
      ) {
        state.autoPostCaption = { ...tabSnap.autoPostCaption };
        if (typeof syncAutoCaptionUI === "function") syncAutoCaptionUI();
      }

      if (hasActiveJobs && primaryImgPollId) {
        acquireWakeLockIfEnabled();
        syncStudioUI();
        startPollingJob(primaryImgPollId);
        extraActivePollIds.forEach((jid) => startPollingJob(jid));
      }
      if (hasActiveVideoJobs) {
        acquireWakeLockIfEnabled();
        syncStudioUI();
        ensureVideoPolling();
      }
      saveTabSessionSnapshot();
      state.bootReady = true;
      // Refresh recovery badge silently if button exists
      if (typeof loadRecoveryJobs === "function" && $("#open-recovery-jobs-btn")) {
        loadRecoveryJobs({ silent: true });
      }
      if (_updateCheckTimer) clearTimeout(_updateCheckTimer);
      _updateCheckTimer = setTimeout(() => {
        _updateCheckTimer = null;
        checkForUpdates();
      }, 3000);
    } catch (err) {
      state.bootReady = false;
      showToast(`初始化失败：${err.message}`, "重试", () => { init(); });
    }
  }

  init();
