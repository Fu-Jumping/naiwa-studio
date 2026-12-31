"use strict";

  // =========================================================================
  // Server-Persisted Work Operations (Star, Delete, Caption, ZIP Export)
  // =========================================================================
  async function toggleWorkStar(workId) {
    const w = findWorkById(workId);
    if (!w) return;
    try {
      const updated = await apiJson(`/api/works/${encodeURIComponent(workId)}/star`, { method: "POST", body: "{}" });
      w.item.starred = updated.starred;
      lastMultiStageSig = "";
      syncStudioUI();
      if ($("#work-detail-dialog").open && state.activeDetailWorkId === workId) syncWorkDetailDialog();
      showToast(w.item.starred ? "已收藏到作品库" : "已取消收藏");
    } catch (err) {
      showToast(err.message);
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
      const hasRefVideoJob = (() => {
        if (!(state.activeVideoJobs instanceof Map)) return false;
        for (const vj of state.activeVideoJobs.values()) {
          if (!isJobRunningStatus(vj)) continue;
          const refs = Array.isArray(vj.referencedWorkIds) ? vj.referencedWorkIds : [];
          if (vj.sourceWorkId === workId || refs.includes(workId)) return true;
        }
        return false;
      })();
      const prevSessTitle = getActiveSession()?.title;
      const res = await apiJson(`/api/works/${encodeURIComponent(workId)}`, { method: "DELETE" });
      state.deletedWorkIds.add(workId);
      pruneDeletedRunAndWorkState([workId], res.sessions);
      mergeSessionsFromServer(res.sessions);
      if (!sessions.some((s) => s.id === state.activeSessionId)) {
        state.activeSessionId = sessions[0]?.id || null;
        loadSessionIntoState(sessions[0]);
      } else if (getActiveSession()?.title !== prevSessTitle) {
        loadSessionIntoState(getActiveSession());
      }
      if (state.draftVersionSessionId && !getActiveSession()?.runs?.length) {
        state.draftVersionSessionId = null;
      }
      state.worksSelectedIds.delete(workId);
      if (state.detailContextIds) {
        state.detailContextIds = state.detailContextIds.filter((id) => id !== workId);
      }
      lastMultiStageSig = "";
      lastWorksRenderSig = "";
      renderHistory();
      syncStudioUI();
      if (typeof refreshTrashPanelIfOpen === "function") refreshTrashPanelIfOpen();
      broadcastSyncEvent("works_deleted", { workIds: [workId] });
      broadcastSyncEvent("trash_changed", { workIds: [workId] });
      if (res.deleted) {
        const msg = hasRefVideoJob
          ? "已删源图（移入回收站），关联的已提交视频任务将继续完成"
          : "已移入回收站（7 天内可恢复）";
        if (typeof openTrashPanel === "function" || ($("#open-trash-btn") && typeof loadTrashItems === "function")) {
          showToast(msg, "查看回收站", _openTrashPanelSafe);
        } else {
          showToast(hasRefVideoJob ? msg : "已删除该作品");
        }
      } else {
        showToast("作品已不存在");
      }
      return true;
    } catch (err) {
      showToast(err.message);
      return false;
    } finally {
      deletingWorkIds.delete(workId);
    }
  }

  function parseContentDispositionFilename(disp, fallback = "naiwa-download.zip") {
    const raw = String(disp || "");
    let extracted = "";
    const rfc5987 = raw.match(/filename\*\s*=\s*(?:UTF-8|utf-8)?''([^;]+)/i);
    if (rfc5987 && rfc5987[1]) {
      const encodedVal = rfc5987[1].trim().replace(/^["']|["']$/g, "");
      try {
        extracted = decodeURIComponent(encodedVal);
      } catch (_) {
        extracted = encodedVal;
      }
    } else {
      const quoted = raw.match(/filename\s*=\s*"([^"]+)"/i);
      const bare = !quoted ? raw.match(/filename\s*=\s*([^;\s]+)/i) : null;
      extracted = (quoted?.[1] || bare?.[1] || "").trim();
    }
    if (!extracted) return fallback;
    // Strip path components & control/BiDi/illegal Windows filename chars
    let cleaned = extracted.replace(/^.*[\\/]/, "");
    cleaned = cleaned.replace(/[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]/g, "");
    cleaned = cleaned.replace(/[<>:"/\\|?*]+/g, "_").replace(/[ .]+$/g, "").trim();
    if (!cleaned) return fallback;
    const dotIdx = cleaned.lastIndexOf(".");
    const rawStem = dotIdx > 0 ? cleaned.slice(0, dotIdx) : cleaned;
    const rawExt = dotIdx > 0 ? cleaned.slice(dotIdx + 1).replace(/[^a-zA-Z0-9]/g, "").slice(0, 10) : "";
    const safeStem = typeof sanitizeFilenameStemClient === "function"
      ? sanitizeFilenameStemClient(rawStem, 80)
      : rawStem.replace(/[<>:"/\\|?*]+/g, "_").replace(/[ .]+$/g, "");
    if (!safeStem) return fallback;
    return rawExt ? `${safeStem}.${rawExt}` : safeStem;
  }

  async function revealWorkInFolder(workId, preferOrig = false) {
    if (!workId) return false;
    const api = window.pywebview?.api;
    if (!api || typeof api.reveal_work !== "function") {
      showToast("当前浏览器模式暂不支持定位本地文件");
      return false;
    }
    try {
      const res = await api.reveal_work(workId, Boolean(preferOrig));
      if (res && res.ok === false) {
        showToast(res.error || "无法在文件夹中显示该作品");
        return false;
      }
      return true;
    } catch (err) {
      showToast(`打开文件位置失败：${err?.message || "未知错误"}`);
      return false;
    }
  }

  function saveWorkNativeOrFallback(workId, preferOrig = false, event = null) {
    const api = window.pywebview?.api;
    if (!workId || !desktopCapabilities?.canSaveAs || !api || typeof api.save_work_as !== "function") {
      return false;
    }
    if (event) event.preventDefault();
    (async () => {
      try {
        const res = await api.save_work_as(workId, Boolean(preferOrig));
        if (res?.cancelled) return;
        if (res?.ok) {
          showToast(res.savedPath ? `已保存至 ${res.savedPath}` : "作品已保存");
        } else {
          showToast(res?.error || "保存作品失败");
        }
      } catch (err) {
        showToast(`保存作品失败：${err?.message || "未知错误"}`);
      }
    })();
    return true;
  }

  async function downloadWorksZip(workIds, filename = "") {
    if (!workIds.length) {
      showToast("没有可导出的作品");
      return;
    }
    if (isExportingWorksZip) return;
    isExportingWorksZip = true;
    const exportBtns = [$("#works-batch-export-btn"), $("#batch-download-all-btn")].filter(Boolean);
    const prevStates = exportBtns.map((b) => ({ btn: b, disabled: b.disabled }));
    exportBtns.forEach((b) => { b.disabled = true; });
    const zipName = filename || (typeof buildTimestampedZipName === "function" ? buildTimestampedZipName("naiwa-pack") : "naiwa-studio-pack.zip");

    // Desktop native streaming export: zero JS Blob OOM!
    const api = window.pywebview?.api;
    if (desktopCapabilities?.canSaveAs && api && typeof api.export_zip_as === "function") {
      try {
        const res = await api.export_zip_as(workIds, zipName);
        if (res?.cancelled) return;
        if (res?.ok) {
          const written = Number.isFinite(Number(res.writtenCount)) ? Number(res.writtenCount) : workIds.length;
          const skipped = Number.isFinite(Number(res.skippedCount)) ? Number(res.skippedCount) : 0;
          const loc = res.savedPath ? `至 ${res.savedPath}` : "";
          if (skipped > 0) {
            showToast(`已导出 ${written} 张作品${loc}，另有 ${skipped} 张因原文件缺失已跳过`);
          } else {
            showToast(`已导出 ${written} 张作品${loc}`);
          }
        } else {
          showToast(res?.error || "打包导出失败");
        }
      } catch (err) {
        showToast(`打包导出失败：${err?.message || "未知错误"}`);
      } finally {
        isExportingWorksZip = false;
        prevStates.forEach(({ btn, disabled }) => {
          if (btn === $("#batch-download-all-btn")) {
            btn.disabled = (getActiveRun()?.items?.length || 0) === 0;
          } else {
            btn.disabled = disabled;
          }
        });
      }
      return;
    }

    const merged = typeof _createMergedTimeoutSignal === "function"
      ? _createMergedTimeoutSignal(null, 300000)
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
        throw new Error(errData.error || "打包下载失败");
      }
      const rawExported = resp.headers.get("X-Export-Count");
      const rawSkipped = resp.headers.get("X-Skipped-Count");
      const exportedCount = rawExported !== null && rawExported !== "" && Number.isFinite(Number(rawExported))
        ? Number(rawExported)
        : workIds.length;
      const skippedCount = rawSkipped !== null && rawSkipped !== "" && Number.isFinite(Number(rawSkipped))
        ? Number(rawSkipped)
        : 0;
      const disp = resp.headers.get("Content-Disposition") || "";
      const resolvedFilename = disp ? parseContentDispositionFilename(disp, zipName) : zipName;
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      try {
        const a = document.createElement("a");
        a.href = url;
        a.download = resolvedFilename;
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
      showToast(merged.didTimeout() ? "打包下载超时，请稍后重试" : err.message);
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
        throw new Error(errData.error || "导出诊断信息失败");
      }
      const disp = resp.headers.get("Content-Disposition") || "";
      const filename = parseContentDispositionFilename(disp, "naiwa-diagnostics.zip");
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
      showToast(merged.didTimeout() ? "导出诊断信息超时，请稍后重试" : (err.message || "导出诊断信息失败"));
    } finally {
      merged.cleanup();
      isExportingDiagnostics = false;
      if (btn) btn.disabled = false;
    }
  }

  function reuseWorkInStudio(workId) {
    const w = findWorkById(workId);
    if (!w) return;
    if (state.activeSessionId && state.activeSessionId !== w.sess.id && typeof _saveSessionDraftSnapshot === "function") {
      _saveSessionDraftSnapshot(state.activeSessionId);
    }
    state.activeSessionId = w.sess.id;
    w.sess.activeRunIndex = w.runIdx;
    loadSessionIntoState(w.sess, { preserveDraft: false });
    closeDialogSmooth($("#work-detail-dialog"));
    switchView("studio");
    showToast("已载入该作品参数到创作台");
  }

  let lastClipPrefillWorkId = null;

  function _setDetailVideoStatus(status, msg = "", retryFn = null) {
    state.detailVideoStatus = status;
    const vidEl = $("#work-detail-video");
    if (!vidEl) return;
    const wrap = vidEl.parentElement;
    if (!wrap) return;
    let statusEl = wrap.querySelector(".detail-video-status-banner");
    if (status === "ready" || status === "idle") {
      if (statusEl) statusEl.remove();
      return;
    }
    if (!statusEl) {
      statusEl = document.createElement("div");
      statusEl.className = "detail-video-status-banner";
      statusEl.setAttribute("role", status === "error" ? "alert" : "status");
      statusEl.style.cssText = "position:absolute;inset-block-end:10px;inset-inline:10px;display:flex;align-items:center;justify-content:center;gap:8px;padding:6px 12px;border-radius:10px;background:rgba(15,23,42,0.82);color:#fff;font-size:12.5px;z-index:4;";
      wrap.appendChild(statusEl);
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
    const stageVid = $("#stage-video");
    if (stageVid && !stageVid.paused) stageVid.pause();
    state.activeDetailWorkId = workId;
    state.detailShowOrig = false;
    state.detailMediaMode = "mp4";
    lastClipPrefillWorkId = null;
    clearInlineModalError("clip-gif-inline-error");
    state.detailContextIds =
      Array.isArray(contextIds) && contextIds.length ? [...contextIds] : getFilteredWorks().map((w) => w.id);
    syncWorkDetailDialog();
    openDialogModal($("#work-detail-dialog"));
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
    $("#work-prev-btn").disabled = disableNav;
    $("#work-next-btn").disabled = disableNav;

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
    const revealBtn = $("#work-detail-reveal-btn");
    const copyBtn = $("#work-detail-copy-btn");
    const origToggle = $("#work-detail-orig-toggle-btn");
    const dlOrigBtn = $("#work-detail-download-orig-btn");
    const dlGifBtn = $("#work-detail-download-gif-btn");
    const dlBtn = $("#work-detail-download-btn");
    const dlLabel = $("#work-detail-download-label");

    $("#work-detail-title").textContent = `${w.charName} · ${w.sess.title}`;
    capOverlay.dataset.skipIfRendered = "true";

    if (isVid) {
      const vidUrl = getWorkVideoUrl(w.item, showOrig);
      const gifUrl = getWorkGifUrl(w.item, showOrig);
      const rawPoster = String(showOrig ? (w.item.poster || w.item.image || "") : (w.item.captionedImage || w.item.poster || w.item.image || "")).trim();
      if (vidBar) vidBar.hidden = false;
      if (vidBtn) vidBtn.hidden = true;
      if (copyBtn) copyBtn.hidden = true;
      capOverlay.hidden = true;
      capOverlay.textContent = "";

      if (state.detailMediaMode === "gif" && gifUrl) {
        if (vidEl) { vidEl.pause(); vidEl.hidden = true; _setDetailVideoStatus("idle"); }
        imgEl.src = gifUrl;
        imgEl.hidden = false;
      } else {
        state.detailMediaMode = "mp4";
        imgEl.hidden = true;
        if (vidEl) {
          const stateKey = `${w.id}:${vidUrl}:${showOrig ? "orig" : "cap"}`;
          state.detailVideoStateKey = stateKey;
          _bindDetailVideoStateListeners(vidEl, stateKey);
          if (vidEl.dataset.currentSrc !== vidUrl) {
            if (vidUrl) {
              _setDetailVideoStatus("loading", "正在加载视频…");
              vidEl.src = vidUrl;
              vidEl.dataset.currentSrc = vidUrl;
            } else {
              vidEl.removeAttribute("src");
              vidEl.dataset.currentSrc = "";
              _setDetailVideoStatus("error", "未找到有效的视频文件路径");
            }
          } else if (!vidUrl) {
            _setDetailVideoStatus("error", "未找到有效的视频文件路径");
          } else if (vidEl.error || vidEl.networkState === 3) {
            _setDetailVideoStatus("error", "视频暂无法加载或文件已移动", () => {
              _setDetailVideoStatus("loading", "正在重新加载…");
              vidEl.load();
            });
          } else if (vidEl.readyState === 0) {
            _setDetailVideoStatus("loading", "正在加载视频…");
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
        b.classList.toggle("active", m === state.detailMediaMode);
      });

      const clipStartEl = $("#clip-start-input");
      const clipEndEl = $("#clip-end-input");
      const durSec = Number(w.item.durationSec);
      if (durSec > 0) {
        const roundedMax = String(Math.round(durSec * 10) / 10);
        if (clipStartEl) clipStartEl.max = roundedMax;
        if (clipEndEl) clipEndEl.max = roundedMax;
      } else {
        if (clipStartEl) clipStartEl.removeAttribute("max");
        if (clipEndEl) clipEndEl.removeAttribute("max");
      }
      if (lastClipPrefillWorkId !== w.id) {
        lastClipPrefillWorkId = w.id;
        // UI-09: Clamp prefill endSec to real duration for ultra-short videos (< 0.5s)!
        const maxDur = durSec > 0 ? Math.max(0.1, Math.round(durSec * 10) / 10) : 5;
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
      if (mp4Dl.href) {
        dlBtn.href = mp4Dl.href;
        dlBtn.download = mp4Dl.filename;
        dlBtn.dataset.workId = w.id;
        dlBtn.dataset.preferOrig = String(Boolean(showOrig));
        dlBtn.classList.remove("disabled");
        dlBtn.removeAttribute("aria-disabled");
      } else {
        dlBtn.removeAttribute("href");
        delete dlBtn.dataset.workId;
        dlBtn.classList.add("disabled");
        dlBtn.setAttribute("aria-disabled", "true");
      }
      if (dlLabel) dlLabel.textContent = mp4Dl.label;

      if (dlGifBtn) {
        dlGifBtn.hidden = !gifUrl;
        if (gifUrl) {
          const gifDl = getWorkDownloadInfo(w.item, { preferOrig: showOrig, format: "gif" });
          dlGifBtn.href = gifDl.href;
          dlGifBtn.download = gifDl.filename;
          const gifSpan = dlGifBtn.querySelector("span");
          if (gifSpan) gifSpan.textContent = gifDl.label;
          else dlGifBtn.textContent = gifDl.label;
        } else {
          dlGifBtn.removeAttribute("href");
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
          dlOrigBtn.dataset.workId = w.id;
          dlOrigBtn.dataset.preferOrig = "true";
        } else {
          dlOrigBtn.hidden = true;
          dlOrigBtn.removeAttribute("href");
          delete dlOrigBtn.dataset.workId;
        }
      }
    } else {
      _setDetailVideoStatus("idle");
      if (vidEl) {
        vidEl.pause();
        vidEl.hidden = true;
        vidEl.removeAttribute("src");
        vidEl.dataset.currentSrc = "";
        vidEl.dataset.stateBoundKey = "";
      }
      if (vidBar) vidBar.hidden = true;
      if (vidBtn) vidBtn.hidden = false;
      if (copyBtn) copyBtn.hidden = false;
      if (dlGifBtn) { dlGifBtn.hidden = true; dlGifBtn.removeAttribute("href"); }
      imgEl.hidden = false;
      const dlInfo = getWorkDownloadInfo(w.item, { preferOrig: showOrig });
      imgEl.src = dlInfo.href;
      if (showOrig) {
        capOverlay.hidden = true;
        capOverlay.textContent = "";
      } else {
        applyCaptionOverlay(capOverlay, w.item);
      }
      if (dlOrigBtn) {
        dlOrigBtn.hidden = !hasCapMedia;
        const origLbl = dlOrigBtn.querySelector("span");
        if (origLbl) origLbl.textContent = "下载原图";
        if (hasCapMedia) {
          const origDl = getWorkDownloadInfo(w.item, { preferOrig: true });
          dlOrigBtn.href = origDl.href;
          dlOrigBtn.download = origDl.filename;
          dlOrigBtn.dataset.workId = w.id;
          dlOrigBtn.dataset.preferOrig = "true";
        } else {
          dlOrigBtn.removeAttribute("href");
          delete dlOrigBtn.dataset.workId;
        }
      }
      if (dlInfo.href) {
        dlBtn.href = dlInfo.href;
        dlBtn.download = dlInfo.filename;
        dlBtn.dataset.workId = w.id;
        dlBtn.dataset.preferOrig = String(Boolean(showOrig));
        dlBtn.classList.remove("disabled");
        dlBtn.removeAttribute("aria-disabled");
      } else {
        dlBtn.removeAttribute("href");
        delete dlBtn.dataset.workId;
        dlBtn.classList.add("disabled");
        dlBtn.setAttribute("aria-disabled", "true");
      }
      if (dlLabel) dlLabel.textContent = dlInfo.label;
    }

    const isRerollingThisWork = _isWorkRerolling(w.id);
    const detailCapBtn = $("#work-detail-caption-btn");
    $("#work-detail-star-btn").classList.toggle("starred", !!w.item.starred);
    if (detailCapBtn) {
      detailCapBtn.classList.toggle("has-caption", hasCap);
      detailCapBtn.disabled = isRerollingThisWork;
      detailCapBtn.title = isRerollingThisWork ? "该作品正在重抽中，完成后可操作" : "";
    }
    if (vidBtn) {
      vidBtn.disabled = isRerollingThisWork;
      vidBtn.title = isRerollingThisWork ? "该作品正在重抽中，完成后可操作" : "生成动态视频或 GIF";
    }
    if (revealBtn) {
      revealBtn.hidden = !desktopCapabilities.canRevealWork;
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
    const extraMeta = [
      autoScene ? `<span title="${escHtml(autoScene.reason || "")}">场景：<strong>${escHtml(autoScene.label)}（自动）</strong></span>` : "",
      isVid && w.item.videoModel ? `<span>模型：<strong>${escHtml(w.item.videoModel)}</strong></span>` : "",
      isVid && w.item.durationSec ? `<span>时长：<strong>${escHtml(w.item.durationSec)} 秒</strong></span>` : "",
      isVid ? `<span>音轨：<strong>${w.item.hasAudio ? "有声" : "静音"}</strong></span>` : "",
      w.item.seed ? `<span>随机种子：<strong>${escHtml(w.item.seed)}</strong></span>` : "",
      w.item.elapsedSec ? `<span>耗时：<strong>${escHtml(w.item.elapsedSec)} 秒</strong></span>` : "",
      hasCap ? `<span>配字：<strong>${escHtml(capStyleLabel)}</strong></span>` : "",
    ].join("");
    const effectiveRatio = w.ratio || w.sess.ratio;
    $("#work-detail-meta").innerHTML = `
      <span>角色：<strong>${escHtml(w.charName)}</strong></span>
      <span>${isVid ? "清晰度" : "风格"}：<strong>${escHtml(isVid ? (w.item.resolution || effectiveRatio) : w.worldName)}</strong></span>
      <span>比例：<strong>${escHtml(effectiveRatio)}</strong></span>
      <span>来源：<strong>${escHtml(sourceLabel)}</strong></span>
      ${extraMeta}
    `;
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
    const width = Number($("#clip-width-select")?.value ?? 480);
    const fps = Number($("#clip-fps-select")?.value ?? 12);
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
      setInlineModalError("clip-gif-inline-error", `截取片段至少需 ${minSpan.toFixed(1)} 秒`);
      return;
    }
    if (spanSec > 30.0 + 1e-6) {
      setInlineModalError("clip-gif-inline-error", "单次截取动图最长不超过 30 秒，请缩短截取范围");
      return;
    }
    if (durSec > 0 && (startSec >= durSec || endSec > durSec + 0.15)) {
      setInlineModalError("clip-gif-inline-error", `截取区间需在视频时长 0–${Math.round(durSec * 10) / 10} 秒范围内`);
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
        if (res.item) Object.assign(latest.item, res.item);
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
      const kb = Math.max(1, Math.round((Number(res.bytesSize) || 0) / 1024));
      showToast(`已截取生成 GIF 动图（约 ${kb} KB）`);
    } catch (err) {
      if (state.deletedWorkIds.has(workId) && (err?.status === 409 || err?.status === 404)) {
        return;
      }
      const stillViewing = state.activeDetailWorkId === workId && Boolean($("#work-detail-dialog")?.open);
      if (stillViewing) {
        setInlineModalError("clip-gif-inline-error", err.message, {
          retryLabel: "重试",
          onRetry: () => {
            if (state.activeDetailWorkId === workId && $("#work-detail-dialog")?.open) {
              clipWorkToGif(workId);
            }
          },
        });
      }
      showToast(err.message);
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
    if (ids.length <= 1) return;
    const idx = ids.indexOf(state.activeDetailWorkId);
    const base = idx >= 0 ? idx : 0;
    const nextIdx = (base + delta + ids.length) % ids.length;
    state.activeDetailWorkId = ids[nextIdx];
    state.detailShowOrig = false;
    state.detailMediaMode = "mp4";
    lastClipPrefillWorkId = null;
    clearInlineModalError("clip-gif-inline-error");
    syncWorkDetailDialog();
  }

