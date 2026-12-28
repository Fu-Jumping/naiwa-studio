"use strict";

  // =========================================================================
  // Real Streaming Multi-Image Generation, Queuing & Race-Free Polling
  // =========================================================================
  async function runRealGeneration(extraOverrides = {}) {
    if (state.isSubmitting) return false;
    const targetChannel = extraOverrides.channel || state.channel;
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
      showToast(msg, "去配置", () => {
        $("#open-engine-btn")?.click();
      });
      return false;
    }
    if (targetChannel === "cloud_ref" && environment && !environment.cloud_configured) {
      showToast("云端接口地址或 API Key 尚未填写保存", "去配置", () => {
        $("#open-engine-btn")?.click();
      });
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
      if ((vramBudget <= 3.5 && totalInputImages >= 5) || (vramBudget <= 4.5 && totalInputImages >= 6)) {
        const preflightTip =
          vramBudget <= 3.5
            ? `当前显存上限（${vramBudget} GB）无法承载 ${totalInputImages} 张参考图同框，请减少角色数量、改用「套图」或切换云端接口`
            : `当前显存上限（${vramBudget} GB）下 ${totalInputImages} 张参考图同框极易失败或严重卡慢，请减少角色、改用「套图」或调高显存上限`;
        showToast(preflightTip, "去设置", () => {
          $("#open-engine-btn")?.click();
        });
        return false;
      }
      if (vramBudget > 4.5 && vramBudget <= 6.5 && totalInputImages >= 6) {
        showToast("当前显存上限下 4 人同框预计耗时 10–12 分钟，建议改用套图或 2–3 人同框");
      }
    }

    const hasRunning = Boolean(
      state.activeJob && (state.activeJob.status === "queued" || state.activeJob.status === "running")
    );
    const isReplaceMode = Boolean(extraOverrides.replaceActive) || serverSettings.queue_mode === "replace";
    const pausedPrevJobId = isReplaceMode && hasRunning ? state.activeJob?.id : null;

    state.isSubmitting = true;
    // Pause old poll BEFORE awaiting POST in replace mode so stale 350ms poll never flashes "cancelled" or shifts old queue!
    if (pausedPrevJobId) stopPolling();

    const submittedSessionId = state.activeSessionId;
    const sess = getActiveSession();
    const curRun = getActiveRun();
    const wasDraft = curRun.id === "draft";

    const payload = {
      sessionId: sess?.id || null,
      activeRunId: curRun?.id && curRun.id !== "empty" && curRun.id !== "draft" ? curRun.id : null,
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
      const job = await apiJson("/api/generate", { method: "POST", body: JSON.stringify(payload) });

      // Store ALL conflicts in non-volatile stage banner with captured payload snapshot!
      if (job.conflictsResolved && job.conflictsResolved.length > 0) {
        state.lastConflictContext = {
          sessionId: job.sessionId || sess?.id,
          conflicts: job.conflictsResolved,
          payload: { ...payload },
        };
      } else {
        state.lastConflictContext = null;
      }

      const resSess = await apiJson("/api/sessions");
      const userSwitchedAway = state.activeSessionId !== submittedSessionId;
      const stillRunning = Boolean(
        (state.activeJob && (state.activeJob.status === "queued" || state.activeJob.status === "running")) ||
        pollTimer !== null
      );

      if (stillRunning && !isReplaceMode) {
        // Real queue mode: keep tracking current active job and queue the new job ID!
        state.queuedJobIds.push(job.id);
        if (job.runId) queuedJobRunIds.set(job.id, job.runId);
        if (wasDraft && !userSwitchedAway) {
          state.draftVersionSessionId = null;
          mergeSessionsFromServer(resSess.sessions, job.sessionId, job.runId);
        } else {
          mergeSessionsFromServer(resSess.sessions);
        }
        renderHistory();
        syncStudioUI();
        showToast(`已加入队列（当前排队 ${state.queuedJobIds.length} 项）`);
        return true;
      }

      if (isReplaceMode) {
        state.queuedJobIds = [];
        queuedJobRunIds.clear();
      }

      state.activeJob = job;
      state.lastErrorDiagnostic = null;
      state.jobStartedAt = Date.now();
      state.deletedWorkIds.clear();
      acquireWakeLockIfEnabled();

      if (wasDraft && !userSwitchedAway) state.draftVersionSessionId = null;
      mergeSessionsFromServer(resSess.sessions, userSwitchedAway ? null : job.sessionId, userSwitchedAway ? null : job.runId);
      if (!userSwitchedAway && job.sessionId) {
        state.activeSessionId = job.sessionId;
        if (!job.rerollWorkId) {
          state.multiStageView = "grid";
          state.multiFocusIndex = 0;
        }
      }

      lastMultiStageSig = "";
      renderHistory();
      syncStudioUI();
      startPollingJob(job.id);
      if (payload.quality === "turbo" && payload.actionPresetId === "facepalm_sigh") {
        showToast("「捂脸叹气」在快速模式（8步）易五官漂移，可在提示条切标准精绘（20步）");
      }
      return true;
    } catch (err) {
      if (pausedPrevJobId && state.activeJob?.id === pausedPrevJobId) {
        startPollingJob(pausedPrevJobId);
      }
      state.lastErrorDiagnostic = {
        sessionId: submittedSessionId || state.activeSessionId || "",
        category: err.category || "config",
        message: err.message || "提交生成任务失败",
        traceIds: err.traceIds || null,
      };
      syncStudioUI();
      showToast(err.message);
      return false;
    } finally {
      state.isSubmitting = false;
    }
  }

  async function rerollSingleWorkItem(workId) {
    const w = findWorkById(workId);
    if (!w) return;
    const isGroupItem = Array.isArray(w.item.charIds) && w.item.charIds.length >= 2;
    await runRealGeneration({
      charIds: isGroupItem ? [...w.item.charIds] : [w.item.charId],
      genMode: isGroupItem ? "group" : "single",
      genCount: 1,
      rerollWorkId: workId,
    });
  }

  function stopPolling() {
    pollSeq += 1;
    clearTimeout(pollTimer);
    pollTimer = null;
    if (pollAbort) {
      try { pollAbort.abort(); } catch (_) {}
      pollAbort = null;
    }
  }

  function startPollingJob(jobId, { fromQueue = false } = {}) {
    stopPolling();
    const mySeq = pollSeq;
    pollFailCount = 0;
    let needsInitialSync = Boolean(fromQueue);

    const poll = async () => {
      pollTimer = null;
      if (mySeq !== pollSeq) return;
      pollAbort = new AbortController();
      try {
        const job = await apiJson(`/api/jobs/${encodeURIComponent(jobId)}`, { signal: pollAbort.signal });
        if (mySeq !== pollSeq) return;
        pollFailCount = 0;
        state.activeJob = job;

        let itemsChanged = false;
        if (needsInitialSync) {
          needsInitialSync = false;
          if (!job.rerollWorkId && job.sessionId && state.activeSessionId === job.sessionId && job.runId) {
            const s = sessions.find((x) => x.id === job.sessionId);
            const rIdx = s ? s.runs.findIndex((r) => r.id === job.runId) : -1;
            if (s && rIdx >= 0) {
              s.activeRunIndex = rIdx;
              state.multiStageView = "grid";
              state.multiFocusIndex = 0;
            }
          }
          itemsChanged = true;
        }

        // Remove retired run immediately when keep_versions=false swaps on image #1 (no ghost rail item!)
        if (job.replacedRunId && job.sessionId) {
          const targetSess = sessions.find((s) => s.id === job.sessionId);
          if (targetSess) {
            const oldIdx = targetSess.runs.findIndex((r) => r.id === job.replacedRunId);
            if (oldIdx >= 0 && targetSess.runs.length > 1) {
              targetSess.runs.splice(oldIdx, 1);
              const curIdx = targetSess.runs.findIndex((r) => r.id === job.runId);
              if (curIdx >= 0) targetSess.activeRunIndex = curIdx;
              else targetSess.activeRunIndex = Math.max(0, Math.min(targetSess.activeRunIndex || 0, targetSess.runs.length - 1));
              itemsChanged = true;
            }
          }
        }

        if (job.items && job.items.length > 0) {
          if (job.rerollWorkId) {
            const w = findWorkById(job.rerollWorkId);
            if (w && job.items[0] && w.item.image !== job.items[0].image) {
              Object.assign(w.item, job.items[0]);
              itemsChanged = true;
            }
          } else {
            const targetSess = sessions.find((s) => s.id === job.sessionId);
            const targetRun = targetSess?.runs.find((r) => r.id === job.runId);
            if (targetRun) {
              // Incrementally merge NEW items only (never wipe local stars/captions or resurrect deleted items!)
              const existingIds = new Set(targetRun.items.map((it) => it.id));
              for (const fresh of job.items) {
                if (!existingIds.has(fresh.id) && !state.deletedWorkIds.has(fresh.id)) {
                  targetRun.items.push(fresh);
                  existingIds.add(fresh.id);
                  itemsChanged = true;
                }
              }
            }
          }
        }

        if (itemsChanged) {
          lastMultiStageSig = "";
          renderHistory();
          syncStudioUI();
          if ($("#work-detail-dialog").open && job.rerollWorkId && state.activeDetailWorkId === job.rerollWorkId) {
            syncWorkDetailDialog();
          }
        } else {
          updateLiveProgressOnly(job);
        }

        if (job.status === "queued" || job.status === "running") {
          pollTimer = setTimeout(poll, 350);
          return;
        }

        // Terminal state reached
        state.activeJob = null;
        state.jobStartedAt = 0;
        const prevSessionId = state.activeSessionId;
        const resSess = await apiJson("/api/sessions");
        if (mySeq !== pollSeq) return;

        const stayedOnJobSession = prevSessionId === job.sessionId;
        const curRun = getActiveRun();
        const isDraftNow = curRun?.id === "draft";
        const curRunHasOtherVideo = Boolean(curRun?.id && curRun.id !== job.runId && getActiveVideoJobForRun(curRun.id));
        const userViewingOtherRun = Boolean(
          !job.rerollWorkId && curRun?.id && curRun.id !== "empty" && curRun.id !== job.runId
        );
        const shouldFocusRun = stayedOnJobSession && !isDraftNow && !curRunHasOtherVideo && !userViewingOtherRun;
        mergeSessionsFromServer(
          resSess.sessions,
          shouldFocusRun ? job.sessionId : null,
          shouldFocusRun ? job.runId : null
        );
        lastMultiStageSig = "";
        renderHistory();
        syncStudioUI();
        if ($("#work-detail-dialog").open) syncWorkDetailDialog();

        if (job.status === "completed") {
          state.lastErrorDiagnostic = null;
          const chName = CHANNEL_LABELS[job.channel]?.short || "生图引擎";
          const jobRatio = job.ratio || state.ratio;
          const msg = job.rerollWorkId
            ? "已重抽该候选作品"
            : job.totalCount > 1
              ? `已完成 ${job.completedCount} 张作品生成（${chName}）`
              : `已生成新作品（${chName} · ${jobRatio}）`;
          if ((!stayedOnJobSession || !shouldFocusRun) && job.sessionId) {
            showToast(msg, "去查看", () => {
              state.activeSessionId = job.sessionId;
              const target = sessions.find((s) => s.id === job.sessionId);
              if (target) {
                const targetIdx = job.runId ? target.runs.findIndex((r) => r.id === job.runId) : -1;
                target.activeRunIndex = targetIdx >= 0 ? targetIdx : Math.min(job.activeRunIndex || 0, Math.max(0, target.runs.length - 1));
                loadSessionIntoState(target);
                switchView("studio");
              }
            });
          } else {
            showToast(msg);
          }
        } else if (job.status === "cancelled") {
          showToast(job.stageText || "已取消生成任务");
        } else if (job.status === "failed") {
          state.lastErrorDiagnostic = {
            message: job.error || "生成失败，请检查引擎配置",
            category: job.errorCategory || "relay",
            traceIds: job.traceIds || {},
            jobType: "image",
          };
          renderErrorDiagnosticCard();
          showToast(job.error || "生成失败，请检查引擎配置");
        }

        // Step automatically to next queued job if user queued additional runs
        if (state.queuedJobIds.length > 0) {
          const nextJobId = state.queuedJobIds.shift();
          queuedJobRunIds.delete(nextJobId);
          state.jobStartedAt = Date.now();
          startPollingJob(nextJobId, { fromQueue: true });
        } else {
          releaseWakeLock();
        }
      } catch (err) {
        if (err?.name === "AbortError" || mySeq !== pollSeq) return;
        pollFailCount += 1;
        if (pollFailCount <= 3) {
          pollTimer = setTimeout(poll, 700);
          return;
        }
        state.activeJob = null;
        state.jobStartedAt = 0;
        syncStudioUI();
        showToast(`查询生成进度中断：${err.message}`);
        if (state.queuedJobIds.length > 0) {
          const nextJobId = state.queuedJobIds.shift();
          queuedJobRunIds.delete(nextJobId);
          state.jobStartedAt = Date.now();
          startPollingJob(nextJobId, { fromQueue: true });
        } else {
          releaseWakeLock();
        }
      }
    };
    pollTimer = setTimeout(poll, 220);
  }

  async function cancelActiveJob() {
    const run = getActiveRun();
    const runVidJob = getActiveVideoJobForRun(run?.id);
    if (runVidJob) {
      await cancelActiveVideoJob(runVidJob);
      return;
    }
    if (!state.activeJob) return;
    try {
      await apiJson(`/api/jobs/${encodeURIComponent(state.activeJob.id)}/cancel`, { method: "POST", body: "{}" });
      showToast("正在取消当前任务…");
    } catch (err) {
      showToast(err.message);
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
      if (customInput) customInput.hidden = true;
    } else if (target && provider.supports_custom_model !== false) {
      modelSel.value = "__custom__";
      if (customInput) {
        customInput.value = target;
        customInput.hidden = false;
      }
    } else {
      modelSel.value = provider.default_model || models[0]?.id || "";
      if (customInput) customInput.hidden = true;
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
      const list = spec.allowed_durations.map((x) => Number(x));
      const allowedByRes = resDurCap !== null ? list.filter((x) => x <= resDurCap) : list;
      const validList = allowedByRes.length ? allowedByRes : [list[0]];
      if (!validList.includes(curDur)) {
        const defD = Number(spec.default_duration);
        curDur = validList.includes(defD) ? defD : validList[0];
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

    // Cross-provider mismatch & workspace domain warning
    const warnBox = $("#vgen-domain-warn");
    const warnText = $("#vgen-domain-warn-text");
    const warnBtn = $("#vgen-warn-open-settings-btn");
    const submitBtn = $("#vgen-submit-btn");
    const provMismatch = Boolean(serverSettings.video_provider && provId !== serverSettings.video_provider);
    if (provMismatch) {
      if (warnText) {
        warnText.textContent = "当前所选平台与「设置 → 视频接口配置」已保存的平台不一致，请先前往设置切换平台并保存对应密钥";
      }
      if (warnBtn) warnBtn.textContent = "去切换并配置";
      if (warnBox) warnBox.hidden = false;
      if (submitBtn) submitBtn.disabled = true;
    } else {
      if (warnBtn) warnBtn.textContent = "去设置地址";
      const effBase = (provId === (serverSettings.video_provider || ""))
        ? (serverSettings.video_api_base || provider?.default_api_base || "")
        : (provider?.default_api_base || "");
      updateVideoDomainWarnBox(warnBox, provId, modelId, effBase);
      if (submitBtn) submitBtn.disabled = Boolean(state.isSubmittingVideo);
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
        costText.textContent = `${est.note}${est.highCostWarning ? " · 当前为长视频档位，请注意费用" : ""}`;
      }
    }
  }

  function syncVideoGenModal() {
    if (!videoModelsCatalog) return;
    const provId = $("#vgen-provider-select")?.value || state.vgenProvider || "dashscope_wan";
    state.vgenProvider = provId;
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
      btn.disabled = !ok;
      btn.classList.toggle("active", m === state.vgenMode);
    });

    const srcWork = state.vgenSourceWorkId ? findWorkById(state.vgenSourceWorkId) : null;
    const hasSrc = Boolean(srcWork);
    const mediaSec = $("#vgen-media-section");
    const firstWrap = $("#vgen-first-frame-wrap");
    const firstTag = $("#vgen-first-frame-tag");
    const firstImg = $("#vgen-first-frame-img");
    const lastWrap = $("#vgen-last-frame-wrap");
    const r2vWrap = $("#vgen-r2v-wrap");
    const r2vRefsList = $("#vgen-r2v-refs-list");
    if (mediaSec) mediaSec.hidden = state.vgenMode === "t2v";
    if (firstWrap) firstWrap.hidden = !hasSrc || state.vgenMode === "t2v";
    if (firstTag) firstTag.textContent = state.vgenMode === "r2v" ? "参考图" : "首帧";
    if (firstImg && srcWork) firstImg.src = getWorkDisplayUrl(srcWork.item);
    if (lastWrap) lastWrap.hidden = state.vgenMode !== "fl2v";
    if (r2vWrap) r2vWrap.hidden = state.vgenMode !== "r2v";
    if (r2vRefsList) r2vRefsList.hidden = state.vgenMode !== "r2v" || r2vRefsList.children.length === 0;

    // Resolutions (must resolve before duration cap lookup)
    const resSel = $("#vgen-resolution-select");
    const resolutions = spec?.resolutions || ["480P", "720P", "1080P"];
    const prevRes = resSel?.value || "";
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

    // Ratios
    const ratioSel = $("#vgen-ratio-select");
    const forbidAdaptive = provId === "minimax_video" && (
      state.vgenMode === "t2v" || (state.vgenMode === "r2v" && Boolean(spec?.requires_explicit_ratio_in_r2v))
    );
    const ratioOptions = forbidAdaptive
      ? ["1:1", "3:4", "4:3", "16:9", "9:16"]
      : ["adaptive", "1:1", "3:4", "4:3", "16:9", "9:16"];
    const prevRatio = ratioSel?.value || "";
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
        b.innerHTML = `<i class="ph ${escHtml(mp.icon || "ph-sparkle")}" aria-hidden="true"></i><span>${escHtml(mp.label)}</span>`;
        b.addEventListener("click", () => {
          state.vgenMotionPresetId = mp.id;
          updateVgenDynamicReadouts();
        });
        motionGrid.appendChild(b);
      });
    }

    updateVgenDynamicReadouts();
  }

  function openVideoGenDialog(sourceWorkId = null) {
    if (!videoModelsCatalog) {
      showToast("视频模型能力表尚未加载，请稍后重试");
      return;
    }
    let resolvedId = sourceWorkId;
    if (!resolvedId) {
      const curItem = getActiveRun().items?.[0];
      if (curItem && !isVideoWork(curItem)) resolvedId = curItem.id;
    }
    state.vgenSourceWorkId = resolvedId || null;
    state.vgenMode = resolvedId ? "i2v" : "t2v";
    state.vgenProvider = serverSettings.video_provider || videoModelsCatalog.defaults?.provider || "dashscope_wan";
    state.vgenModel = serverSettings.video_model || getVideoProviderMeta(state.vgenProvider)?.default_model || "";
    state.vgenDurationSec = Number(videoModelsCatalog.defaults?.duration_sec || 5);
    state.vgenMotionPresetId = videoModelsCatalog.defaults?.motion_preset_id || "gentle_blink";
    state.vgenAutoGifTouched = false;

    const provSel = $("#vgen-provider-select");
    if (provSel) provSel.value = state.vgenProvider;
    populateVgenModels(state.vgenModel);

    // Populate tail-frame selector with static image works
    const lastSel = $("#vgen-last-frame-select");
    const lastImg = $("#vgen-last-frame-img");
    if (lastSel) {
      const staticWorks = getAllWorks().filter((w) => !isVideoWork(w.item) && w.id !== resolvedId);
      lastSel.textContent = "";
      const emptyOpt = document.createElement("option");
      emptyOpt.value = "";
      emptyOpt.textContent = "选择尾帧作品…";
      lastSel.appendChild(emptyOpt);
      staticWorks.forEach((w) => {
        const opt = document.createElement("option");
        opt.value = w.id;
        opt.textContent = `${w.charName} · ${w.sess.title}`.slice(0, 28);
        lastSel.appendChild(opt);
      });
      if (lastImg) { lastImg.hidden = true; lastImg.removeAttribute("src"); }
    }

    // Populate r2v multi-ref checkboxes (up to 8 recent static image works, source pre-checked)
    const r2vRefsList = $("#vgen-r2v-refs-list");
    if (r2vRefsList) {
      r2vRefsList.textContent = "";
      const allStatic = getAllWorks()
        .filter((w) => !isVideoWork(w.item))
        .sort((a, b) => (b.createdAt || 0) - (a.createdAt || 0));
      const picked = [];
      if (resolvedId) {
        const srcEntry = allStatic.find((w) => w.id === resolvedId) || findWorkById(resolvedId);
        if (srcEntry && !isVideoWork(srcEntry.item)) picked.push(srcEntry);
      }
      for (const w of allStatic) {
        if (picked.length >= 8) break;
        if (!picked.some((p) => p.id === w.id)) picked.push(w);
      }
      picked.forEach((w) => {
        const lbl = document.createElement("label");
        lbl.className = "vgen-r2v-ref-item";
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.value = w.id;
        cb.checked = w.id === resolvedId;
        const img = document.createElement("img");
        img.src = getWorkDisplayUrl(w.item);
        img.alt = "";
        const txt = document.createElement("span");
        txt.textContent = `${w.charName} · ${w.sess.title}`.slice(0, 14);
        lbl.append(cb, img, txt);
        r2vRefsList.appendChild(lbl);
      });
    }
    if ($("#vgen-custom-motion")) $("#vgen-custom-motion").value = "";
    syncVideoGenModal();
    openDialogModal($("#video-gen-dialog"));
  }

  function stopVideoPolling() {
    videoPollSeq += 1;
    videoPollInFlight = false;
    clearTimeout(videoPollTimer);
    videoPollTimer = null;
    if (videoPollAbort) {
      try { videoPollAbort.abort(); } catch (_) {}
      videoPollAbort = null;
    }
  }

  function trackVideoJob(job, startedAt = 0) {
    if (!job || !job.id) return;
    if (!isJobRunningStatus(job)) return;
    state.activeVideoJobs.set(job.id, job);
    if (!videoJobStartedAts.has(job.id)) {
      const fromServer = Number(job.createdAt) > 0 ? Math.round(Number(job.createdAt) * 1000) : 0;
      videoJobStartedAts.set(job.id, startedAt || fromServer || Date.now());
    }
    videoJobFailCounts.set(job.id, 0);
    syncLegacyActiveVideoJob();
  }

  function _dropTrackedVideoJob(jobId) {
    state.activeVideoJobs.delete(jobId);
    videoJobFailCounts.delete(jobId);
    videoJobStartedAts.delete(jobId);
    syncLegacyActiveVideoJob();
  }

  async function _handleVideoJobTerminal(job, mySeq) {
    _dropTrackedVideoJob(job.id);
    const stayed = state.activeSessionId === job.sessionId;
    const resSess = await apiJson("/api/sessions");
    if (mySeq !== videoPollSeq) return;
    const curRun = getActiveRun();
    const isDraftNow = curRun?.id === "draft";
    const userViewingOtherRun = Boolean(
      curRun?.id && curRun.id !== "empty" && curRun.id !== job.runId
    );
    const curRunHasOtherActive = Boolean(
      curRun?.id &&
      curRun.id !== job.runId &&
      (
        (isJobRunningStatus(state.activeJob) && state.activeJob.runId === curRun.id) ||
        getActiveVideoJobForRun(curRun.id)
      )
    );
    const shouldFocusRun = stayed && !isDraftNow && !userViewingOtherRun && !curRunHasOtherActive;
    mergeSessionsFromServer(
      resSess.sessions,
      shouldFocusRun ? job.sessionId : null,
      shouldFocusRun ? job.runId : null
    );
    lastMultiStageSig = "";
    renderHistory();
    syncStudioUI();
    if ($("#work-detail-dialog").open) syncWorkDetailDialog();

    if (job.status === "completed") {
      state.lastErrorDiagnostic = null;
      const warnNote = job.warnings?.length ? `（${job.warnings[0]}）` : "";
      const msg = `视频已生成完毕${warnNote}`;
      if ((!stayed || !shouldFocusRun) && job.sessionId) {
        showToast(msg, "去查看", () => {
          state.activeSessionId = job.sessionId;
          const target = sessions.find((s) => s.id === job.sessionId);
          if (target) {
            const idx = job.runId ? target.runs.findIndex((r) => r.id === job.runId) : -1;
            target.activeRunIndex = idx >= 0 ? idx : Math.max(0, target.runs.length - 1);
            loadSessionIntoState(target);
            switchView("studio");
          }
        });
      } else {
        showToast(msg);
      }
    } else if (job.status === "cancelled") {
      showToast("已取消云端视频任务");
    } else if (job.status === "failed") {
      state.lastErrorDiagnostic = {
        message: job.error || "视频生成失败，请检查视频接口配置",
        category: job.errorCategory || "relay",
        traceIds: job.traceIds || {},
        jobType: "video",
      };
      renderErrorDiagnosticCard();
      showToast(job.error || "视频生成失败，请检查视频接口配置");
    }
  }

  let videoPollInFlight = false;

  function ensureVideoPolling() {
    if (state.activeVideoJobs.size === 0 || videoPollTimer !== null || videoPollInFlight) return;
    const mySeq = videoPollSeq;

    const pollAll = async () => {
      videoPollTimer = null;
      if (mySeq !== videoPollSeq || state.activeVideoJobs.size === 0) return;
      videoPollInFlight = true;
      try {
        const ids = [...state.activeVideoJobs.keys()];
        for (const jid of ids) {
          if (mySeq !== videoPollSeq) return;
          if (!state.activeVideoJobs.has(jid)) continue;
          videoPollAbort = new AbortController();
          try {
            const job = await apiJson(`/api/jobs/${encodeURIComponent(jid)}`, { signal: videoPollAbort.signal });
            if (mySeq !== videoPollSeq) return;
            if (!state.activeVideoJobs.has(jid)) continue;
            videoJobFailCounts.set(jid, 0);
            if (isJobRunningStatus(job)) {
              state.activeVideoJobs.set(jid, job);
              syncLegacyActiveVideoJob();
              updateLiveProgressOnly(job);
            } else {
              await _handleVideoJobTerminal(job, mySeq);
            }
          } catch (err) {
            if (err?.name === "AbortError" || mySeq !== videoPollSeq) return;
            if (!state.activeVideoJobs.has(jid)) continue;
            const nextFails = (videoJobFailCounts.get(jid) || 0) + 1;
            videoJobFailCounts.set(jid, nextFails);
            if (nextFails > 3) {
              _dropTrackedVideoJob(jid);
              syncStudioUI();
              showToast(`查询视频进度中断：${err.message}`);
            }
          }
        }
      } finally {
        if (mySeq === videoPollSeq) {
          videoPollAbort = null;
          videoPollInFlight = false;
          if (state.activeVideoJobs.size > 0) {
            videoPollTimer = setTimeout(pollAll, 1000);
          }
        }
      }
    };
    videoPollTimer = setTimeout(pollAll, 450);
  }

  function startPollingVideoJob(jobId) {
    if (!jobId) return;
    trackVideoJob({ id: jobId, status: "running" });
    ensureVideoPolling();
  }

  async function submitVideoGeneration() {
    if (state.isSubmittingVideo) return;
    if (!environment?.video_configured) {
      showToast("请先在「设置 → 视频接口配置」填写并保存密钥", "去设置", () => {
        closeDialogSmooth($("#video-gen-dialog"));
        $("#open-engine-btn")?.click();
      });
      return;
    }
    const provider = $("#vgen-provider-select")?.value || state.vgenProvider;
    if (serverSettings.video_provider && provider !== serverSettings.video_provider) {
      showToast("当前所选平台与已保存的视频接口平台不一致，请先前往设置切换并保存密钥", "去设置", () => {
        closeDialogSmooth($("#video-gen-dialog"));
        openSettingsAt("engine");
      });
      return;
    }
    const model = getEffectiveVgenModel();
    if (!model) {
      showToast("请选择或输入有效的视频模型名称");
      return;
    }
    const refWorkIds = state.vgenMode === "r2v"
      ? $$("#vgen-r2v-refs-list input[type='checkbox']:checked").map((el) => el.value).filter(Boolean)
      : [];
    if (state.vgenMode === "r2v" && state.vgenSourceWorkId && !refWorkIds.length && !$$("#vgen-r2v-refs-list input[type='checkbox']").length) {
      refWorkIds.push(state.vgenSourceWorkId);
    }
    const payload = {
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
      lastFrameWorkId: state.vgenMode === "fl2v" ? ($("#vgen-last-frame-select")?.value || "") : "",
      refWorkIds,
      includeCharSheet: state.vgenMode === "r2v" && Boolean($("#vgen-include-sheet-check")?.checked),
    };
    if (payload.mode === "fl2v" && !payload.lastFrameWorkId) {
      showToast("首尾帧模式请选择一张尾帧作品");
      return;
    }

    state.isSubmittingVideo = true;
    const btn = $("#vgen-submit-btn");
    if (btn) btn.disabled = true;
    try {
      const job = await apiJson("/api/video/generate", { method: "POST", body: JSON.stringify(payload) });
      state.lastErrorDiagnostic = null;
      const resSess = await apiJson("/api/sessions");
      trackVideoJob(job, Date.now());
      mergeSessionsFromServer(resSess.sessions, job.sessionId, job.runId);
      if (job.sessionId) state.activeSessionId = job.sessionId;
      syncLegacyActiveVideoJob();
      await closeDialogSmooth($("#video-gen-dialog"));
      if ($("#work-detail-dialog").open) await closeDialogSmooth($("#work-detail-dialog"));
      switchView("studio");
      lastMultiStageSig = "";
      renderHistory();
      syncStudioUI();
      ensureVideoPolling();
      showToast(`已提交视频任务（${model} · ${payload.durationSec}s）`);
    } catch (err) {
      showToast(err.message);
    } finally {
      state.isSubmittingVideo = false;
      if (btn) btn.disabled = false;
    }
  }

  async function cancelActiveVideoJob(targetJob = null) {
    const job = targetJob || getActiveVideoJobForRun(getActiveRun()?.id) || state.activeVideoJob;
    if (!job || !job.id) return;
    try {
      await apiJson(`/api/jobs/${encodeURIComponent(job.id)}/cancel`, { method: "POST", body: "{}" });
      showToast("正在取消视频任务…");
    } catch (err) {
      showToast(err.message);
    }
  }

