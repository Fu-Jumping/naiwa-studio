"use strict";

  // =========================================================================
  // Bootstrap from Real Backend
  // =========================================================================
  let _bootstrapListenersReady = false;

  async function init() {
    if (!_bootstrapListenersReady) {
      _bootstrapListenersReady = true;
      setupDialogsAndPopovers();
      bindEvents();
    }
    try {
      const boot = await apiJson("/api/bootstrap");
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
      storageInfo = boot.storageInfo || null;
      storageHealth = boot.storageHealth || storageInfo?.storageHealth || { ok: true, readonlyFiles: [], corruptFiles: [] };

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
        if (typeof serverSettings.composer_deck_collapsed === "boolean") {
          state.composerDeckCollapsed = serverSettings.composer_deck_collapsed;
          try { localStorage.setItem("nawa-v2-composer-deck-collapsed", String(state.composerDeckCollapsed)); } catch (_) {}
        }
        if (typeof serverSettings.dismissed_update_tag === "string") {
          state.dismissedUpdateTag = serverSettings.dismissed_update_tag;
          try {
            if (state.dismissedUpdateTag) localStorage.setItem("naiwa.dismissedUpdate", state.dismissedUpdateTag);
            else localStorage.removeItem("naiwa.dismissedUpdate");
          } catch (_) {}
        }

        $("#setting-keep-versions").checked = serverSettings.keep_versions !== false;
        if ($("#setting-prevent-sleep")) $("#setting-prevent-sleep").checked = serverSettings.prevent_sleep !== false;
        if ($("#setting-update-check")) $("#setting-update-check").checked = serverSettings.update_check_enabled !== false;
        $("#setting-auto-yield-light").checked = state.autoYieldLight;
        $$("#setting-submit-key-seg .mini-seg-btn").forEach((x) => x.classList.toggle("active", x.dataset.submitKey === state.submitKey));
        $$("#setting-queue-seg .mini-seg-btn").forEach((x) => x.classList.toggle("active", x.dataset.queueMode === (serverSettings.queue_mode || "queue")));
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
      if (typeof syncStorageSettingsUI === "function") syncStorageSettingsUI();
      if (typeof syncComposerDeckState === "function") syncComposerDeckState();
      renderAssetsView();
      initCrossTabSync();

      try {
        const instSt = await apiJson("/api/setup/install-status", { timeoutMs: 8000 });
        state.isLocalInstallRunning = Boolean(instSt && instSt.running);
        if (state.isLocalInstallRunning) acquireWakeLockIfEnabled();
      } catch (_) {}

      const tabSnap = typeof loadTabSessionSnapshot === "function" ? loadTabSessionSnapshot() : null;
      const activeImgJobs = Array.isArray(boot.activeJobs) ? boot.activeJobs : [];
      const activeVidJobs = Array.isArray(boot.activeVideoJobs) ? boot.activeVideoJobs : [];
      const hasActiveJobs = activeImgJobs.length > 0;
      const hasActiveVideoJobs = activeVidJobs.length > 0;
      const firstActiveAny = activeImgJobs[0] || activeVidJobs[0] || null;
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

      // Check jobs that were pending before F5 and already finished/failed during reload (UP-40)
      let recoveredTerminalJob = null;
      if (tabSnap?.pendingJobIds?.length) {
        const activeIdSet = new Set([...activeImgJobs, ...activeVidJobs].map((j) => j?.id).filter(Boolean));
        const missingIds = tabSnap.pendingJobIds.filter((id) => !activeIdSet.has(id));
        for (const mid of missingIds) {
          try {
            const jInfo = await apiJson(`/api/jobs/${encodeURIComponent(mid)}`, { timeoutMs: 8000 });
            if (jInfo && jInfo.id) {
              if (Array.isArray(jInfo.conflictsResolved) && jInfo.conflictsResolved.length > 0) {
                setSessionConflict(jInfo.sessionId || tabSnap.activeSessionId, {
                  sessionId: jInfo.sessionId || tabSnap.activeSessionId,
                  conflicts: jInfo.conflictsResolved,
                  payload: {},
                });
              }
              if (jInfo.status === "failed") {
                setSessionError(jInfo.sessionId || tabSnap.activeSessionId, {
                  sessionId: jInfo.sessionId || tabSnap.activeSessionId,
                  category: jInfo.errorCategory || "relay",
                  message: jInfo.error || "刷新前提交的任务已失败",
                  traceIds: jInfo.traceIds || null,
                });
              }
              if (!recoveredTerminalJob && jInfo.sessionId && sessions.some((s) => s.id === jInfo.sessionId)) {
                recoveredTerminalJob = jInfo;
              }
            }
          } catch (_) {}
        }
      }

      const tabSavedSess = tabSnap?.activeSessionId
        ? sessions.find((s) => s.id === tabSnap.activeSessionId)
        : null;
      const terminalSess = recoveredTerminalJob?.sessionId
        ? sessions.find((s) => s.id === recoveredTerminalJob.sessionId)
        : null;

      // Register active image/video jobs and align each active session's activeRunIndex BEFORE first loadSessionIntoState()
      const extraActivePollIds = [];
      if (hasActiveJobs) {
        const firstJob = activeImgJobs[0];
        if (firstJob?.cancelRequested === true && firstJob?.id) {
          state.cancellingJobIds.add(firstJob.id);
        }
        state.activeJob = firstJob;
        if (state.activeImageJobs instanceof Map) state.activeImageJobs.set(firstJob.id, firstJob);
        state.jobStartedAt = Number(firstJob.createdAt) > 0 ? Math.round(Number(firstJob.createdAt) * 1000) : Date.now();
        if (!firstJob.rerollWorkId && typeof ensureOptimisticRunInSession === "function") {
          ensureOptimisticRunInSession(firstJob, { kind: firstJob.totalCount > 1 ? "multi" : "single", focus: true });
        }
        for (const extraJob of activeImgJobs.slice(1)) {
          if (!extraJob?.id) continue;
          if (extraJob.cancelRequested === true) state.cancellingJobIds.add(extraJob.id);
          if ((extraJob.channel === "cloud_ref" || extraJob.status === "running") && state.activeImageJobs instanceof Map) {
            state.activeImageJobs.set(extraJob.id, extraJob);
            extraActivePollIds.push(extraJob.id);
            if (!extraJob.rerollWorkId && typeof ensureOptimisticRunInSession === "function") {
              ensureOptimisticRunInSession(extraJob, { kind: extraJob.totalCount > 1 ? "multi" : "single", focus: true });
            }
          } else {
            state.queuedJobIds.push(extraJob.id);
            if (extraJob.runId) queuedJobRunIds.set(extraJob.id, extraJob.runId);
            if (extraJob.sessionId) queuedJobSessionIds.set(extraJob.id, extraJob.sessionId);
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

      if (hasActiveJobs) {
        acquireWakeLockIfEnabled();
        syncStudioUI();
        startPollingJob(activeImgJobs[0].id);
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
      setTimeout(checkForUpdates, 3000);
    } catch (err) {
      state.bootReady = false;
      showToast(`初始化失败：${err.message}`, "重试", () => { init(); });
    }
  }

  init();
