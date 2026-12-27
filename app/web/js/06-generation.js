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

    const payload = {
      sessionId: sess?.id || null,
      activeRunId: curRun?.id && curRun.id !== "empty" ? curRun.id : null,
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
        mergeSessionsFromServer(resSess.sessions);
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
      state.jobStartedAt = Date.now();
      state.deletedWorkIds.clear();
      acquireWakeLockIfEnabled();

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
        mergeSessionsFromServer(
          resSess.sessions,
          stayedOnJobSession ? job.sessionId : null,
          stayedOnJobSession ? job.runId : null
        );
        lastMultiStageSig = "";
        renderHistory();
        syncStudioUI();
        if ($("#work-detail-dialog").open) syncWorkDetailDialog();

        if (job.status === "completed") {
          const chName = CHANNEL_LABELS[job.channel]?.short || "生图引擎";
          const jobRatio = job.ratio || state.ratio;
          const msg = job.rerollWorkId
            ? "已重抽该候选作品"
            : job.totalCount > 1
              ? `已完成 ${job.completedCount} 张作品生成（${chName}）`
              : `已生成新作品（${chName} · ${jobRatio}）`;
          if (!stayedOnJobSession && job.sessionId) {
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
    if (!state.activeJob) return;
    try {
      await apiJson(`/api/jobs/${encodeURIComponent(state.activeJob.id)}/cancel`, { method: "POST", body: "{}" });
      showToast("正在取消当前任务…");
    } catch (err) {
      showToast(err.message);
    }
  }

