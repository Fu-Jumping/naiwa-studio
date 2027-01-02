"use strict";

  // =========================================================================
  // Server-Persisted Work Operations (Star, Delete, Caption, ZIP Export)
  // =========================================================================
  const starringWorkIds = new Set();

  async function toggleWorkStar(workId) {
    if (!workId || starringWorkIds.has(workId)) return;
    const w = findWorkById(workId);
    if (!w) return;
    starringWorkIds.add(workId);
    try {
      const updated = await apiJson(`/api/works/${encodeURIComponent(workId)}/star`, { method: "POST", body: "{}" });
      if (state.deletedWorkIds.has(workId)) return;
      const nextStarred = Boolean(updated?.starred);
      const live = findWorkById(workId);
      if (!live) return;
      live.item.starred = nextStarred;
      lastMultiStageSig = "";
      lastWorksRenderSig = "";
      syncStudioUI();
      if ($("#work-detail-dialog")?.open && state.activeDetailWorkId === workId) syncWorkDetailDialog();
      if (typeof broadcastSyncEvent === "function") {
        broadcastSyncEvent("sessions_changed", { workIds: [workId] });
      }
      showToast(nextStarred ? "已收藏到作品库" : "已取消收藏");
    } catch (err) {
      showToast(err?.message || "操作收藏失败");
    } finally {
      starringWorkIds.delete(workId);
    }
  }

  let isExportingWorksZip = false;
  let isExportingDiagnostics = false;
  const deletingWorkIds = new Set();
  const clippingInspectingWorkIds = new Set();

  function _isWorkRerolling(workId) {
    if (!workId) return false;
    if (typeof getActiveRerollJobForWork === "function" && getActiveRerollJobForWork(workId)) return true;
    if (isJobRunningStatus(state.activeJob) && state.activeJob.rerollWorkId === workId) return true;
    if (state.activeImageJobs instanceof Map) {
      for (const j of state.activeImageJobs.values()) {
        if (isJobRunningStatus(j) && j.rerollWorkId === workId) return true;
      }
    }
    return false;
  }

  function _openTrashPanelSafe() {
    if (typeof openTrashPanel === "function") {
      openTrashPanel();
      return;
    }
    switchView("works");
    const panel = $("#trash-panel");
    const btn = $("#open-trash-btn");
    if (panel) {
      panel.hidden = false;
      if (btn) btn.setAttribute("aria-expanded", "true");
      if (typeof loadTrashItems === "function") loadTrashItems();
    }
  }

  async function deleteWorkItem(workId) {
    if (!workId || deletingWorkIds.has(workId)) return false;
    deletingWorkIds.add(workId);
    try {
      const targetWork = typeof findWorkById === "function" ? findWorkById(workId) : null;
      const targetSessionIds = targetWork?.sess?.id ? [targetWork.sess.id] : [];
      const hasRefVideoJob = (() => {
        if (!(state.activeVideoJobs instanceof Map)) return false;
        for (const vj of state.activeVideoJobs.values()) {
          if (!isJobRunningStatus(vj)) continue;
          const refs = Array.isArray(vj.referencedWorkIds) ? vj.referencedWorkIds : [];
          if (vj.sourceWorkId === workId || refs.includes(workId)) return true;
        }
        return false;
      })();
      const prevSess = getActiveSession();
      const prevSessId = prevSess?.id || null;
      const prevSessTitle = prevSess?.title;
      const seq = typeof nextSessionsSyncSeq === "function" ? nextSessionsSyncSeq() : 0;
      const res = await apiJson(`/api/works/${encodeURIComponent(workId)}`, { method: "DELETE" });
      state.deletedWorkIds.add(workId);
      let refreshFailed = false;
      if (Array.isArray(res?.sessions)) {
        if (typeof clearPendingLocalSession === "function" && targetSessionIds.length) {
          const returnedIds = new Set(res.sessions.map((s) => s?.id).filter(Boolean));
          targetSessionIds.forEach((sid) => {
            if (!returnedIds.has(sid)) clearPendingLocalSession(sid);
          });
        }
        if (typeof isSessionsSyncSuperseded === "function" && isSessionsSyncSuperseded(seq)) {
          if (typeof scheduleFollowUpSessionsRefresh === "function") {
            const ok = await scheduleFollowUpSessionsRefresh({
              removedWorkIds: [workId],
              removedSessionIds: targetSessionIds,
            });
            refreshFailed = !ok;
          } else {
            refreshFailed = true;
          }
          const stillDeleted = state.deletedWorkIds.has(workId) ? [workId] : [];
          const removedLocally =
            stillDeleted.length && typeof excludeDeletedWorksLocally === "function"
              ? excludeDeletedWorksLocally(stillDeleted)
              : 0;
          if ((refreshFailed || removedLocally > 0) && stillDeleted.length) {
            pruneDeletedRunAndWorkState(stillDeleted, null, targetSessionIds);
          }
        } else {
          pruneDeletedRunAndWorkState([workId], res.sessions, targetSessionIds);
          mergeSessionsFromServer(res.sessions);
          if (typeof markSessionsSyncApplied === "function") markSessionsSyncApplied(seq);
        }
      } else {
        if (typeof excludeDeletedWorksLocally === "function") excludeDeletedWorksLocally([workId]);
        pruneDeletedRunAndWorkState([workId], null, targetSessionIds);
      }
      if (!sessions.some((s) => s.id === state.activeSessionId)) {
        state.activeSessionId = sessions[0]?.id || null;
        if (sessions[0]) loadSessionIntoState(sessions[0]);
        else syncStudioUI();
      } else if (getActiveSession()?.id === prevSessId && getActiveSession()?.title !== prevSessTitle) {
        loadSessionIntoState(getActiveSession());
      }
      if (state.draftVersionSessionId) {
        const draftSess = sessions.find((s) => s.id === state.draftVersionSessionId);
        if (!draftSess || !draftSess.runs?.length) state.draftVersionSessionId = null;
      }
      state.worksSelectedIds.delete(workId);
      if (state.detailContextIds) {
        state.detailContextIds = state.detailContextIds.filter((id) => id !== workId);
      }
      lastMultiStageSig = "";
      lastWorksRenderSig = "";
      renderHistory();
      syncStudioUI();
      if ($("#work-detail-dialog")?.open && state.activeDetailWorkId && state.activeDetailWorkId !== workId) {
        syncWorkDetailDialog();
      }
      if (typeof refreshTrashPanelIfOpen === "function") refreshTrashPanelIfOpen();
      const refreshFailNote = refreshFailed ? "（列表刷新失败，请稍后刷新查看）" : "";
      if (res.deleted) {
        if (typeof broadcastSyncEvent === "function") {
          broadcastSyncEvent("works_deleted", { workIds: [workId], sessionIds: targetSessionIds });
          broadcastSyncEvent("trash_changed", { workIds: [workId] });
        }
        const msg = (hasRefVideoJob
          ? "已删源图（移入回收站），关联的已提交视频任务将继续完成"
          : "已移入回收站（7 天内可恢复）") + refreshFailNote;
        if (typeof openTrashPanel === "function" || ($("#open-trash-btn") && typeof loadTrashItems === "function")) {
          showToast(msg, "查看回收站", _openTrashPanelSafe);
        } else {
          showToast(hasRefVideoJob ? msg : `已删除该作品${refreshFailNote}`);
        }
      } else {
        showToast(`作品已不存在${refreshFailNote}`);
      }
      return true;
    } catch (err) {
      showToast(err?.message || "删除作品失败");
      return false;
    } finally {
      deletingWorkIds.delete(workId);
    }
  }

  const WIN_RESERVED_BASENAME_RE = /^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$/i;

  function _sanitizeDownloadFilename(rawName, fallback) {
    let cleaned = String(rawName || "")
      .replace(/[\\/:*?"<>|\x00-\x1f\x7f]+/g, "_")
      .replace(/\.{2,}/g, ".")
      .replace(/^[\s.]+|[\s.]+$/g, "");
    if (!cleaned) return fallback;
    const dotIdx = cleaned.lastIndexOf(".");
    let stem = dotIdx > 0 ? cleaned.slice(0, dotIdx) : cleaned;
    let ext = dotIdx > 0 ? cleaned.slice(dotIdx) : "";
    stem = stem.replace(/[\s.]+$/g, "");
    if (!stem) return fallback;
    if (WIN_RESERVED_BASENAME_RE.test(stem)) {
      stem = `_${stem}`;
    }
    const maxLen = 120;
    if (stem.length + ext.length > maxLen) {
      if (ext.length >= maxLen) {
        ext = ext.slice(0, 16);
      }
      const keepStem = Math.max(1, maxLen - ext.length);
      stem = stem.slice(0, keepStem).replace(/[\s.]+$/g, "") || "file";
    }
    cleaned = `${stem}${ext}`;
    return cleaned || fallback;
  }

  function _parseContentDispositionFilename(disp, fallback) {
    const header = String(disp || "");
    const starMatch = header.match(/filename\*\s*=\s*UTF-8''([^;\r\n]+)/i);
    if (starMatch) {
      try {
        return _sanitizeDownloadFilename(decodeURIComponent(starMatch[1].trim()), fallback);
      } catch (_) {}
    }
    const quotedMatch = header.match(/filename\s*=\s*"([^"]+)"/i);
    if (quotedMatch) return _sanitizeDownloadFilename(quotedMatch[1], fallback);
    const bareMatch = header.match(/filename\s*=\s*([^;\r\n]+)/i);
    if (bareMatch) return _sanitizeDownloadFilename(bareMatch[1], fallback);
    return fallback;
  }

  async function downloadWorksZip(workIds, filename = "naiwa-studio-pack.zip") {
    if (!Array.isArray(workIds) || !workIds.length) {
      showToast("没有可导出的作品");
      return;
    }
    if (isExportingWorksZip) return;
    isExportingWorksZip = true;
    const safeFilename = _sanitizeDownloadFilename(filename, "naiwa-studio-pack.zip");
    const exportBtns = [$("#works-batch-export-btn"), $("#batch-download-all-btn")].filter(Boolean);
    const prevStates = exportBtns.map((b) => ({ btn: b, disabled: b.disabled }));
    exportBtns.forEach((b) => { b.disabled = true; });
    const merged = typeof _createMergedTimeoutSignal === "function"
      ? _createMergedTimeoutSignal(null, 60000)
      : { signal: undefined, cleanup: () => {}, didTimeout: () => false };
    try {
      const resp = await fetch("/api/works/export-zip", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ workIds }),
        signal: merged.signal,
      });
      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.error || `打包下载失败（HTTP ${resp.status}）`);
      }
      const rawExported = resp.headers.get("X-Export-Count");
      const rawSkipped = resp.headers.get("X-Skipped-Count");
      const exportedCount = rawExported !== null && rawExported !== "" && Number.isFinite(Number(rawExported))
        ? Number(rawExported)
        : workIds.length;
      const skippedCount = rawSkipped !== null && rawSkipped !== "" && Number.isFinite(Number(rawSkipped))
        ? Number(rawSkipped)
        : 0;
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      try {
        const a = document.createElement("a");
        a.href = url;
        a.download = safeFilename;
        document.body.appendChild(a);
        a.click();
        a.remove();
      } finally {
        setTimeout(() => URL.revokeObjectURL(url), 30000);
      }
      if (skippedCount > 0) {
        showToast(`已导出 ${exportedCount} 张，另有 ${skippedCount} 张因原文件缺失已跳过`);
      } else {
        showToast(`已打包下载 ${exportedCount} 张作品（ZIP）`);
      }
    } catch (err) {
      if (merged.didTimeout()) showToast("打包下载超时，请稍后重试");
      else if (err?.name === "AbortError") showToast("已取消打包下载");
      else showToast(err?.message || "打包下载失败");
    } finally {
      merged.cleanup();
      isExportingWorksZip = false;
      prevStates.forEach(({ btn, disabled }) => {
        if (btn === $("#batch-download-all-btn")) {
          btn.disabled = (getActiveRun()?.items?.length || 0) === 0;
        } else {
          btn.disabled = disabled;
        }
      });
    }
  }

  async function exportDiagnosticsZip() {
    if (isExportingDiagnostics) return;
    isExportingDiagnostics = true;
    const btn = $("#export-diagnostics-btn");
    if (btn) btn.disabled = true;
    const merged = typeof _createMergedTimeoutSignal === "function"
      ? _createMergedTimeoutSignal(null, 60000)
      : { signal: undefined, cleanup: () => {}, didTimeout: () => false };
    try {
      const resp = await fetch("/api/diagnostics/export", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
        signal: merged.signal,
      });
      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.error || `导出诊断信息失败（HTTP ${resp.status}）`);
      }
      let filename = _parseContentDispositionFilename(
        resp.headers.get("Content-Disposition"),
        "naiwa-diagnostics.zip"
      );
      if (!filename.toLowerCase().endsWith(".zip")) {
        filename = _sanitizeDownloadFilename(`${filename}.zip`, "naiwa-diagnostics.zip");
      }
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      try {
        const a = document.createElement("a");
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
      } finally {
        setTimeout(() => URL.revokeObjectURL(url), 30000);
      }
      showToast("已导出诊断信息，可发给开发者排查问题");
    } catch (err) {
      if (merged.didTimeout()) showToast("导出诊断信息超时，请稍后重试");
      else if (err?.name === "AbortError") showToast("已取消导出诊断信息");
      else showToast(err?.message || "导出诊断信息失败");
    } finally {
      merged.cleanup();
      isExportingDiagnostics = false;
      if (btn) btn.disabled = false;
    }
  }

  function reuseWorkInStudio(workId) {
    if (!workId) return;
    const w = findWorkById(workId);
    if (!w) {
      showToast("未找到该作品，可能已被删除");
      return;
    }
    if (state.activeSessionId && state.activeSessionId !== w.sess.id && typeof _saveSessionDraftSnapshot === "function") {
      _saveSessionDraftSnapshot(state.activeSessionId);
    }
    state.activeSessionId = w.sess.id;
    w.sess.activeRunIndex = w.runIdx;
    loadSessionIntoState(w.sess, { preserveDraft: false });
    if (typeof saveTabSessionSnapshot === "function") saveTabSessionSnapshot();
    closeDialogSmooth($("#work-detail-dialog"));
    switchView("studio");
    showToast("已载入该作品参数到创作台");
  }

  let lastClipPrefillWorkId = null;

  function _unbindDetailVideoStateListeners(vidEl) {
    if (!vidEl) return;
    vidEl.onloadedmetadata = null;
    vidEl.oncanplay = null;
    vidEl.onloadstart = null;
    vidEl.onerror = null;
    vidEl.dataset.stateBoundKey = "";
  }

  function _setDetailVideoStatus(status, msg = "", retryFn = null) {
    state.detailVideoStatus = status;
    const vidEl = $("#work-detail-video");
    if (!vidEl) return;
    const frame = vidEl.parentElement;
    const stage = frame?.closest?.(".detail-preview-stage") || frame?.parentElement || frame;
    if (!stage) return;
    let statusEl = stage.querySelector(".detail-video-status-banner");
    if (status === "ready" || status === "idle" || !$("#work-detail-dialog")?.open) {
      if (statusEl) statusEl.remove();
      return;
    }
    if (!statusEl) {
      statusEl = document.createElement("div");
      statusEl.className = "detail-video-status-banner";
      statusEl.setAttribute("role", status === "error" ? "alert" : "status");
      if (frame && frame.parentElement === stage) {
        frame.insertAdjacentElement("afterend", statusEl);
      } else {
        stage.appendChild(statusEl);
      }
    }
    statusEl.setAttribute("role", status === "error" ? "alert" : "status");
    statusEl.textContent = "";
    const txt = document.createElement("span");
    txt.textContent = msg || (status === "loading" ? "正在加载视频信息…" : "视频加载失败，请重试");
    statusEl.appendChild(txt);
    if (status === "error" && typeof retryFn === "function") {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "mini-action-btn";
      btn.textContent = "重试播放";
      btn.addEventListener("click", retryFn);
      statusEl.appendChild(btn);
    }
  }

  function _bindDetailVideoStateListeners(vidEl, stateKey) {
    if (!vidEl) return;
    if (vidEl.dataset.stateBoundKey === stateKey) return;
    vidEl.dataset.stateBoundKey = stateKey;
    vidEl.preload = "metadata";
    const onLoadStart = () => {
      if (vidEl.dataset.stateBoundKey === stateKey) _setDetailVideoStatus("loading", "正在加载视频…");
    };
    const onReady = () => {
      if (vidEl.dataset.stateBoundKey === stateKey) _setDetailVideoStatus("ready");
    };
    const onErr = () => {
      if (vidEl.dataset.stateBoundKey === stateKey) {
        _setDetailVideoStatus("error", "视频暂无法加载或文件已移动", () => {
          if (vidEl.dataset.stateBoundKey !== stateKey) return;
          _setDetailVideoStatus("loading", "正在重新加载…");
          vidEl.load();
        });
      }
    };
    vidEl.onloadedmetadata = onReady;
    vidEl.oncanplay = onReady;
    vidEl.onloadstart = onLoadStart;
    vidEl.onerror = onErr;
  }

  function openWorkDetail(workId, contextIds = null) {
    if (!workId || !findWorkById(workId)) {
      showToast("未找到该作品，可能已被删除");
      return;
    }
    const dlg = $("#work-detail-dialog");
    if (!dlg) return;
    const stageVid = $("#stage-video");
    if (stageVid && !stageVid.paused) stageVid.pause();
    state.activeDetailWorkId = workId;
    state.detailShowOrig = false;
    state.detailMediaMode = "mp4";
    lastClipPrefillWorkId = null;
    clearInlineModalError("clip-gif-inline-error");
    state.detailContextIds =
      Array.isArray(contextIds) && contextIds.length ? [...contextIds] : getFilteredWorks().map((w) => w.id);
    openDialogModal(dlg);
    syncWorkDetailDialog();
  }

  function syncWorkDetailDialog() {
    const w = findWorkById(state.activeDetailWorkId);
    if (!w) {
      closeDialogSmooth($("#work-detail-dialog"));
      return;
    }
    const ids = (state.detailContextIds || []).filter((id) => Boolean(findWorkById(id)));
    state.detailContextIds = ids.length ? ids : [w.id];
    const disableNav = state.detailContextIds.length <= 1;
    if ($("#work-prev-btn")) $("#work-prev-btn").disabled = disableNav;
    if ($("#work-next-btn")) $("#work-next-btn").disabled = disableNav;

    const isVid = isVideoWork(w.item);
    const hasCapMedia = isVid ? Boolean(w.item.captionedVideo) : Boolean(w.item.captionedImage);
    const hasCap = getWorkCaptionActive(w.item);
    if (!hasCapMedia) state.detailShowOrig = false;
    const showOrig = state.detailShowOrig && hasCapMedia;
    const imgEl = $("#work-detail-img");
    const vidEl = $("#work-detail-video");
    const capOverlay = $("#work-detail-caption");
    const vidBar = $("#work-detail-video-bar");
    const vidBtn = $("#work-detail-video-btn");
    const copyBtn = $("#work-detail-copy-btn");
    const origToggle = $("#work-detail-orig-toggle-btn");
    const dlOrigBtn = $("#work-detail-download-orig-btn");
    const dlGifBtn = $("#work-detail-download-gif-btn");
    const dlBtn = $("#work-detail-download-btn");
    const dlLabel = $("#work-detail-download-label");

    if ($("#work-detail-title")) $("#work-detail-title").textContent = `${w.charName} · ${w.sess?.title || ""}`;
    if (capOverlay) capOverlay.dataset.skipIfRendered = "true";

    if (isVid) {
      const vidUrl = getWorkVideoUrl(w.item, showOrig);
      const gifUrl = getWorkGifUrl(w.item, showOrig);
      const rawPoster = String(showOrig ? (w.item.poster || w.item.image || "") : (w.item.captionedImage || w.item.poster || w.item.image || "")).trim();
      if (vidBar) vidBar.hidden = false;
      if (vidBtn) vidBtn.hidden = true;
      if (copyBtn) copyBtn.hidden = true;
      if (capOverlay) {
        capOverlay.hidden = true;
        capOverlay.textContent = "";
      }

      if (state.detailMediaMode === "gif" && gifUrl) {
        if (vidEl) {
          vidEl.pause();
          vidEl.hidden = true;
          _unbindDetailVideoStateListeners(vidEl);
          _setDetailVideoStatus("idle");
        }
        if (imgEl) {
          imgEl.src = gifUrl;
          imgEl.alt = `${w.charName} · GIF 动图`;
          imgEl.hidden = false;
        }
      } else {
        state.detailMediaMode = "mp4";
        if (imgEl) imgEl.hidden = true;
        if (vidEl) {
          const stateKey = `${w.id}:${vidUrl}:${showOrig ? "orig" : "cap"}`;
          state.detailVideoStateKey = stateKey;
          if (!vidUrl) {
            _unbindDetailVideoStateListeners(vidEl);
            const hadMedia = Boolean(vidEl.getAttribute("src") || vidEl.currentSrc);
            vidEl.pause();
            vidEl.removeAttribute("src");
            vidEl.dataset.currentSrc = "";
            if (hadMedia) vidEl.load();
            _setDetailVideoStatus("error", "未找到有效的视频文件路径");
          } else {
            _bindDetailVideoStateListeners(vidEl, stateKey);
            if (vidEl.dataset.currentSrc !== vidUrl) {
              _setDetailVideoStatus("loading", "正在加载视频…");
              vidEl.src = vidUrl;
              vidEl.dataset.currentSrc = vidUrl;
            } else if (vidEl.error || vidEl.networkState === 3) {
              _setDetailVideoStatus("error", "视频暂无法加载或文件已移动", () => {
                if (vidEl.dataset.stateBoundKey !== stateKey) return;
                _setDetailVideoStatus("loading", "正在重新加载…");
                vidEl.load();
              });
            } else if (vidEl.readyState >= 1) {
              _setDetailVideoStatus("ready");
            } else {
              _setDetailVideoStatus("loading", "正在加载视频…");
            }
          }
          const safePoster = rawPoster ? safeAssetUrl(rawPoster, "") : "";
          if (safePoster) vidEl.poster = safePoster;
          else vidEl.removeAttribute("poster");
          vidEl.hidden = false;
        }
      }

      $$("#detail-media-mode-seg .mini-seg-btn").forEach((b) => {
        const m = b.dataset.mediaMode;
        if (m === "gif") b.disabled = !gifUrl;
        const isActive = m === state.detailMediaMode;
        b.classList.toggle("active", isActive);
        b.setAttribute("aria-pressed", String(isActive));
      });

      const clipStartEl = $("#clip-start-input");
      const clipEndEl = $("#clip-end-input");
      const durSec = Number(w.item.durationSec);
      if (durSec > 0) {
        const isUltraShort = durSec < 0.2;
        const roundedMax = isUltraShort
          ? String(Math.max(0.05, Math.round(durSec * 100) / 100))
          : String(Math.max(0.2, Math.round(durSec * 10) / 10));
        if (clipStartEl) {
          clipStartEl.step = isUltraShort ? "0.05" : "0.1";
          clipStartEl.max = roundedMax;
        }
        if (clipEndEl) {
          clipEndEl.min = isUltraShort ? "0.05" : "0.2";
          clipEndEl.step = isUltraShort ? "0.05" : "0.1";
          clipEndEl.max = roundedMax;
        }
      } else {
        if (clipStartEl) {
          clipStartEl.step = "0.1";
          clipStartEl.removeAttribute("max");
        }
        if (clipEndEl) {
          clipEndEl.min = "0.2";
          clipEndEl.step = "0.1";
          clipEndEl.removeAttribute("max");
        }
      }
      if (lastClipPrefillWorkId !== w.id) {
        lastClipPrefillWorkId = w.id;
        // UI-09: Clamp prefill endSec to real duration for ultra-short videos (< 0.5s)!
        const maxDur = durSec > 0
          ? (durSec < 0.2 ? Math.max(0.05, Math.round(durSec * 100) / 100) : Math.max(0.2, Math.round(durSec * 10) / 10))
          : 5;
        if (clipStartEl) clipStartEl.value = "0";
        if (clipEndEl) clipEndEl.value = String(Math.min(5, Math.min(30, maxDur)));
      }

      const clipBtn = $("#clip-gif-submit-btn");
      if (clipBtn) {
        const isClippingThis = Boolean(state.activeClippingWorkIds?.has(w.id) || clippingInspectingWorkIds.has(w.id));
        clipBtn.disabled = isClippingThis;
        const span = clipBtn.querySelector("span") || clipBtn;
        span.textContent = state.activeClippingWorkIds?.has(w.id) ? "正在截取…" : "截取片段转 GIF";
      }

      const mp4Dl = getWorkDownloadInfo(w.item, { preferOrig: showOrig, format: "mp4" });
      if (dlBtn) {
        if (mp4Dl.href) {
          dlBtn.href = mp4Dl.href;
          dlBtn.download = mp4Dl.filename;
          dlBtn.classList.remove("disabled");
          dlBtn.removeAttribute("aria-disabled");
        } else {
          dlBtn.removeAttribute("href");
          dlBtn.removeAttribute("download");
          dlBtn.classList.add("disabled");
          dlBtn.setAttribute("aria-disabled", "true");
        }
      }
      if (dlLabel) dlLabel.textContent = mp4Dl.label;

      if (dlGifBtn) {
        const gifDl = gifUrl ? getWorkDownloadInfo(w.item, { preferOrig: showOrig, format: "gif" }) : null;
        if (gifDl?.href) {
          dlGifBtn.hidden = false;
          dlGifBtn.href = gifDl.href;
          dlGifBtn.download = gifDl.filename;
          const gifSpan = dlGifBtn.querySelector("span");
          if (gifSpan) gifSpan.textContent = gifDl.label;
          else dlGifBtn.textContent = gifDl.label;
        } else {
          dlGifBtn.hidden = true;
          dlGifBtn.removeAttribute("href");
          dlGifBtn.removeAttribute("download");
        }
      }
      if (dlOrigBtn) {
        const origLbl = dlOrigBtn.querySelector("span");
        if (origLbl) origLbl.textContent = "下载无字 MP4";
        const origDl = hasCapMedia ? getWorkDownloadInfo(w.item, { preferOrig: true, format: "mp4" }) : null;
        if (origDl?.href) {
          dlOrigBtn.hidden = false;
          dlOrigBtn.href = origDl.href;
          dlOrigBtn.download = origDl.filename;
        } else {
          dlOrigBtn.hidden = true;
          dlOrigBtn.removeAttribute("href");
          dlOrigBtn.removeAttribute("download");
        }
      }
    } else {
      _setDetailVideoStatus("idle");
      if (vidEl) {
        const hadMedia = Boolean(vidEl.getAttribute("src") || vidEl.currentSrc);
        vidEl.pause();
        vidEl.hidden = true;
        _unbindDetailVideoStateListeners(vidEl);
        vidEl.removeAttribute("src");
        vidEl.removeAttribute("poster");
        vidEl.dataset.currentSrc = "";
        if (hadMedia) vidEl.load();
      }
      if (vidBar) vidBar.hidden = true;
      if (vidBtn) vidBtn.hidden = false;
      if (copyBtn) copyBtn.hidden = false;
      if (dlGifBtn) {
        dlGifBtn.hidden = true;
        dlGifBtn.removeAttribute("href");
        dlGifBtn.removeAttribute("download");
      }
      const dlInfo = getWorkDownloadInfo(w.item, { preferOrig: showOrig });
      const dispUrl = showOrig
        ? (String(w.item?.image || "").trim() ? safeAssetUrl(w.item.image, "") : "")
        : getWorkDisplayUrl(w.item);
      if (imgEl) {
        imgEl.hidden = false;
        if (dispUrl) imgEl.src = dispUrl;
        else imgEl.removeAttribute("src");
        imgEl.alt = `${w.charName} · ${w.sess?.title || "作品大图"}`;
      }
      if (capOverlay) {
        if (showOrig) {
          capOverlay.hidden = true;
          capOverlay.textContent = "";
        } else {
          applyCaptionOverlay(capOverlay, w.item);
        }
      }
      if (dlOrigBtn) {
        const origLbl = dlOrigBtn.querySelector("span");
        if (origLbl) origLbl.textContent = "下载原图";
        const origDl = hasCapMedia ? getWorkDownloadInfo(w.item, { preferOrig: true }) : null;
        if (origDl?.href) {
          dlOrigBtn.hidden = false;
          dlOrigBtn.href = origDl.href;
          dlOrigBtn.download = origDl.filename;
        } else {
          dlOrigBtn.hidden = true;
          dlOrigBtn.removeAttribute("href");
          dlOrigBtn.removeAttribute("download");
        }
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
      if (dlLabel) dlLabel.textContent = dlInfo.label;
    }

    const isRerollingThisWork = _isWorkRerolling(w.id);
    const detailCapBtn = $("#work-detail-caption-btn");
    const detailStarBtn = $("#work-detail-star-btn");
    if (detailStarBtn) {
      detailStarBtn.classList.toggle("starred", !!w.item.starred);
      detailStarBtn.setAttribute("aria-pressed", String(!!w.item.starred));
    }
    if (detailCapBtn) {
      detailCapBtn.classList.toggle("has-caption", hasCap);
      detailCapBtn.disabled = isRerollingThisWork;
      detailCapBtn.title = isRerollingThisWork ? "该作品正在重抽中，完成后可操作" : "";
    }
    if (vidBtn) {
      vidBtn.disabled = isRerollingThisWork;
      vidBtn.title = isRerollingThisWork ? "该作品正在重抽中，完成后可操作" : "生成动态视频或 GIF";
    }
    if (origToggle) {
      origToggle.hidden = !hasCapMedia;
      origToggle.setAttribute("aria-pressed", String(showOrig));
      origToggle.classList.toggle("active", showOrig);
      origToggle.title = isVid ? "对比无字原视频" : "对比无字原图";
      const origToggleLbl = origToggle.querySelector("span");
      if (origToggleLbl) origToggleLbl.textContent = isVid ? "原视频" : "原图";
    }

    const sourceLabel = isVid
      ? `云端视频（${w.item.videoMode || "i2v"}）`
      : w.runKind === "batch"
        ? `套图批次（共 ${w.batchCount} 张）`
        : w.runKind === "multi"
          ? `单次多张（共 ${w.batchCount} 张）`
          : "单图创作";
    let capStyleLabel = "";
    if (hasCap) {
      const primarySt = normalizeCaptionStyleId(w.item.captionConfig?.style || w.item.captionStyle || "none");
      if (primarySt !== "none") {
        capStyleLabel = getCaptionStyleMeta(primarySt).label;
      } else {
        const firstExtra = (w.item.captionConfig?.extraLayers || []).find((l) => l && String(l.text || "").trim());
        capStyleLabel = firstExtra ? getCaptionStyleMeta(normalizeCaptionStyleId(firstExtra.style)).label : "贴纸配字";
      }
    }
    const autoScene = !isVid && w.item.autoScene && w.item.autoScene.label ? w.item.autoScene : null;
    const loraUsed = !isVid && w.item.loraUsed && w.item.loraUsed.charName ? w.item.loraUsed : null;
    const loraWeightNum = Number(loraUsed?.weight);
    const loraTitleParts = [];
    if (loraUsed?.filename) loraTitleParts.push(String(loraUsed.filename));
    if (Number.isFinite(loraWeightNum) && loraWeightNum > 0) loraTitleParts.push(`权重 ${loraWeightNum}`);
    const loraTitleAttr = loraTitleParts.length ? ` title="${escHtml(loraTitleParts.join(" · "))}"` : "";
    const durMetaNum = Number(w.item.durationSec);
    const elapsedMetaNum = Number(w.item.elapsedSec);
    const extraMeta = [
      loraUsed ? `<span${loraTitleAttr}>增强：<strong>${escHtml(loraUsed.charName)}专属增强（零参考图）</strong></span>` : "",
      autoScene ? `<span title="${escHtml(autoScene.reason || "")}">场景：<strong>${escHtml(autoScene.label)}（自动）</strong></span>` : "",
      isVid && w.item.videoModel ? `<span>模型：<strong>${escHtml(w.item.videoModel)}</strong></span>` : "",
      isVid && durMetaNum > 0 ? `<span>时长：<strong>${escHtml(durMetaNum)} 秒</strong></span>` : "",
      isVid ? `<span>音轨：<strong>${w.item.hasAudio ? "有声" : "静音"}</strong></span>` : "",
      w.item.seed ? `<span>随机种子：<strong>${escHtml(w.item.seed)}</strong></span>` : "",
      elapsedMetaNum > 0 ? `<span>耗时：<strong>${escHtml(elapsedMetaNum)} 秒</strong></span>` : "",
      hasCap ? `<span>配字：<strong>${escHtml(capStyleLabel)}</strong></span>` : "",
    ].join("");
    const effectiveRatio = w.ratio || w.sess?.ratio || "";
    const metaEl = $("#work-detail-meta");
    if (metaEl) {
      metaEl.innerHTML = `
        <span>角色：<strong>${escHtml(w.charName)}</strong></span>
        <span>${isVid ? "清晰度" : "风格"}：<strong>${escHtml(isVid ? (w.item.resolution || effectiveRatio) : w.worldName)}</strong></span>
        <span>比例：<strong>${escHtml(effectiveRatio)}</strong></span>
        <span>来源：<strong>${escHtml(sourceLabel)}</strong></span>
        ${extraMeta}
      `;
    }
  }

  async function clipWorkToGif(explicitWorkId = null) {
    const targetId = typeof explicitWorkId === "string" && explicitWorkId ? explicitWorkId : state.activeDetailWorkId;
    let w = findWorkById(targetId);
    if (!w || !isVideoWork(w.item)) return;
    if (state.activeClippingWorkIds.has(w.id) || clippingInspectingWorkIds.has(w.id)) return;
    const workId = w.id;
    clearInlineModalError("clip-gif-inline-error");
    const btn = $("#clip-gif-submit-btn");
    if (!environment?.ffmpeg_found) {
      clippingInspectingWorkIds.add(workId);
      if (btn && state.activeDetailWorkId === workId) btn.disabled = true;
      try {
        const freshEnv = await apiJson("/api/setup/inspect", { timeoutMs: 10000 });
        if (freshEnv) {
          environment = freshEnv;
          if (typeof syncEnvironmentUI === "function") syncEnvironmentUI(false);
        }
      } catch (_) {
      } finally {
        clippingInspectingWorkIds.delete(workId);
      }
      if (btn && state.activeDetailWorkId === workId && !state.activeClippingWorkIds.has(workId)) {
        btn.disabled = false;
      }
      if (state.activeDetailWorkId !== workId || !$("#work-detail-dialog")?.open) {
        return;
      }
      w = findWorkById(workId);
      if (!w || !isVideoWork(w.item)) return;
    }
    if (!environment?.ffmpeg_found) {
      const goSetup = () => {
        closeDialogSmooth($("#work-detail-dialog"));
        if (typeof openSettingsAt === "function") openSettingsAt("engine");
        else $("#open-engine-btn")?.click();
      };
      if (state.activeDetailWorkId === workId && $("#work-detail-dialog")?.open) {
        setInlineModalError("clip-gif-inline-error", "尚未安装本地 FFmpeg，请先前往设置一键安装", { actionLabel: "去设置", onAction: goSetup });
      }
      showToast("尚未安装本地 FFmpeg，请先前往设置一键安装", "去设置", goSetup);
      return;
    }
    const rawStart = String($("#clip-start-input")?.value ?? "").trim();
    const rawEnd = String($("#clip-end-input")?.value ?? "").trim();
    if (rawStart === "" || rawEnd === "") {
      setInlineModalError("clip-gif-inline-error", "请输入有效的开始与结束秒数");
      return;
    }
    const startSec = Number(rawStart);
    const endSec = Number(rawEnd);
    const durSec = Number(w.item.durationSec);
    const rawWidth = Number($("#clip-width-select")?.value);
    const width = Number.isFinite(rawWidth) && rawWidth > 0 ? rawWidth : 480;
    const rawFps = Number($("#clip-fps-select")?.value);
    const fps = Number.isFinite(rawFps) && rawFps > 0 ? rawFps : 12;
    if (!Number.isFinite(startSec) || !Number.isFinite(endSec)) {
      setInlineModalError("clip-gif-inline-error", "开始或结束秒数必须是有效数字");
      return;
    }
    if (startSec < 0) {
      setInlineModalError("clip-gif-inline-error", "开始秒数不能小于 0");
      return;
    }
    if (endSec <= startSec) {
      setInlineModalError("clip-gif-inline-error", "结束秒数必须大于开始秒数");
      return;
    }
    const spanSec = endSec - startSec;
    const minSpan = durSec > 0 && durSec < 0.2 ? Math.max(0.05, durSec * 0.5) : 0.2;
    if (spanSec + 1e-6 < minSpan) {
      const minSpanLabel = minSpan < 0.1 ? minSpan.toFixed(2) : minSpan.toFixed(1);
      setInlineModalError("clip-gif-inline-error", `截取片段至少需 ${minSpanLabel} 秒`);
      return;
    }
    if (spanSec > 30.0 + 1e-6) {
      setInlineModalError("clip-gif-inline-error", "单次截取动图最长不超过 30 秒，请缩短截取范围");
      return;
    }
    if (durSec > 0 && (startSec >= durSec || endSec > durSec + 0.15)) {
      const displayMax = durSec < 0.2
        ? Math.max(0.05, Math.round(durSec * 100) / 100)
        : Math.round(durSec * 10) / 10;
      setInlineModalError("clip-gif-inline-error", `截取区间需在视频时长 0–${displayMax} 秒范围内`);
      return;
    }
    if (w.item.captionedVideo && state.detailShowOrig) {
      showToast("当前正在对比原视频；截取动图将基于已配字版本生成");
    }

    state.activeClippingWorkIds.add(workId);
    state.isClippingGif = state.activeClippingWorkIds.size > 0;
    state.activeTranscodeCount += 1;
    acquireWakeLockIfEnabled();
    if (btn) {
      btn.disabled = true;
      const span = btn.querySelector("span") || btn;
      span.textContent = "正在截取…";
    }
    try {
      const res = await apiJson("/api/video/clip-gif", {
        method: "POST",
        timeoutMs: 120000,
        body: JSON.stringify({ workId, startSec, endSec, width, fps }),
      });
      const latest = findWorkById(workId);
      if (latest) {
        if (res.item) assignSafeProps(latest.item, res.item);
        else if (latest.item.captionedVideo) latest.item.captionedGif = res.gif;
        else latest.item.gif = res.gif;
      }
      lastMultiStageSig = "";
      lastWorksRenderSig = "";
      const stillViewing = state.activeDetailWorkId === workId && Boolean($("#work-detail-dialog")?.open);
      if (stillViewing && latest) {
        state.detailShowOrig = false;
        state.detailMediaMode = "gif";
        syncWorkDetailDialog();
      }
      if (state.view === "works") renderWorksView();
      if (typeof broadcastSyncEvent === "function") {
        broadcastSyncEvent("sessions_changed", { workIds: [workId] });
      }
      const kb = Math.max(1, Math.round((Number(res.bytesSize) || 0) / 1024));
      showToast(`已截取生成 GIF 动图（约 ${kb} KB）`);
    } catch (err) {
      if (state.deletedWorkIds.has(workId) && (err?.status === 409 || err?.status === 404)) {
        return;
      }
      const stillViewing = state.activeDetailWorkId === workId && Boolean($("#work-detail-dialog")?.open);
      const errMsg = err?.message || "截取 GIF 失败";
      if (stillViewing) {
        setInlineModalError("clip-gif-inline-error", errMsg, {
          retryLabel: "重试",
          onRetry: () => {
            if (state.activeDetailWorkId === workId && $("#work-detail-dialog")?.open) {
              clipWorkToGif(workId);
            }
          },
        });
      }
      showToast(errMsg);
    } finally {
      state.activeClippingWorkIds.delete(workId);
      state.isClippingGif = state.activeClippingWorkIds.size > 0;
      state.activeTranscodeCount = Math.max(0, state.activeTranscodeCount - 1);
      releaseWakeLockIfIdle();
      if (btn && state.activeDetailWorkId === workId) {
        btn.disabled = false;
        const span = btn.querySelector("span") || btn;
        span.textContent = "截取片段转 GIF";
      }
    }
  }

  function stepWorkDetail(delta) {
    const ids = (state.detailContextIds || []).filter((id) => Boolean(findWorkById(id)));
    state.detailContextIds = ids;
    if (ids.length <= 1) return;
    const step = Number.isFinite(Number(delta)) ? Math.trunc(Number(delta)) : 0;
    if (!step) return;
    const vidEl = $("#work-detail-video");
    if (vidEl && !vidEl.paused) vidEl.pause();
    const idx = ids.indexOf(state.activeDetailWorkId);
    const base = idx >= 0 ? idx : 0;
    const nextIdx = ((base + step) % ids.length + ids.length) % ids.length;
    state.activeDetailWorkId = ids[nextIdx];
    state.detailShowOrig = false;
    state.detailMediaMode = "mp4";
    lastClipPrefillWorkId = null;
    clearInlineModalError("clip-gif-inline-error");
    syncWorkDetailDialog();
  }

