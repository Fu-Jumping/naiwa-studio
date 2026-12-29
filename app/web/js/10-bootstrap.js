"use strict";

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

      $("#setting-keep-versions").checked = serverSettings.keep_versions !== false;
      if ($("#setting-prevent-sleep")) $("#setting-prevent-sleep").checked = serverSettings.prevent_sleep !== false;
      if ($("#setting-update-check")) $("#setting-update-check").checked = serverSettings.update_check_enabled !== false;
      $("#setting-auto-yield-light").checked = state.autoYieldLight;
      $$("#setting-submit-key-seg .mini-seg-btn").forEach((x) => x.classList.toggle("active", x.dataset.submitKey === state.submitKey));
      $$("#setting-queue-seg .mini-seg-btn").forEach((x) => x.classList.toggle("active", x.dataset.queueMode === (serverSettings.queue_mode || "queue")));

      renderScenePresetsAndRatios();
      populateCloudProtocolSelect();
      populateVideoSettingsSelects();
      applyScheme(getCurrentScheme(), false, { broadcast: false });
      setStudioLayout(serverSettings.layout || "chat", false);
      syncEnvironmentUI(true);
      renderAssetsView();
      initCrossTabSync();

      const activeImgJobs = Array.isArray(boot.activeJobs) ? boot.activeJobs : [];
      const activeVidJobs = Array.isArray(boot.activeVideoJobs) ? boot.activeVideoJobs : [];
      const hasActiveJobs = activeImgJobs.length > 0;
      const hasActiveVideoJobs = activeVidJobs.length > 0;
      const firstActiveAny = activeImgJobs[0] || activeVidJobs[0] || null;
      const targetActiveSess = firstActiveAny?.sessionId
        ? sessions.find((s) => s.id === firstActiveAny.sessionId)
        : null;

      // Remember and restore active session with running image OR video job (CS-UX-04)
      if (targetActiveSess) {
        const targetRunIdx = firstActiveAny.runId
          ? (targetActiveSess.runs || []).findIndex((r) => r.id === firstActiveAny.runId)
          : -1;
        if (targetRunIdx >= 0) targetActiveSess.activeRunIndex = targetRunIdx;
        state.activeSessionId = targetActiveSess.id;
        loadSessionIntoState(targetActiveSess);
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
      if (hasActiveJobs) {
        const firstJob = activeImgJobs[0];
        state.activeJob = firstJob;
        state.jobStartedAt = Number(firstJob.createdAt) > 0 ? Math.round(Number(firstJob.createdAt) * 1000) : Date.now();
        for (const extraJob of activeImgJobs.slice(1)) {
          if (extraJob?.id) {
            state.queuedJobIds.push(extraJob.id);
            if (extraJob.runId) queuedJobRunIds.set(extraJob.id, extraJob.runId);
          }
        }
        acquireWakeLockIfEnabled();
        syncStudioUI();
        startPollingJob(firstJob.id);
      }
      if (hasActiveVideoJobs) {
        activeVidJobs.forEach((vj) => trackVideoJob(vj));
        acquireWakeLockIfEnabled();
        syncStudioUI();
        ensureVideoPolling();
      }
      // Refresh recovery badge silently if button exists
      if (typeof loadRecoveryJobs === "function" && $("#open-recovery-jobs-btn")) {
        loadRecoveryJobs({ silent: true });
      }
      setTimeout(checkForUpdates, 3000);
    } catch (err) {
      showToast(`初始化失败：${err.message}`);
    }
  }

  init();
