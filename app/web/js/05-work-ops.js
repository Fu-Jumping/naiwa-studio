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

  async function deleteWorkItem(workId) {
    try {
      const prevSessTitle = getActiveSession()?.title;
      const res = await apiJson(`/api/works/${encodeURIComponent(workId)}`, { method: "DELETE" });
      state.deletedWorkIds.add(workId);
      mergeSessionsFromServer(res.sessions);
      if (!sessions.some((s) => s.id === state.activeSessionId)) {
        state.activeSessionId = sessions[0]?.id || null;
        loadSessionIntoState(sessions[0]);
      } else if (getActiveSession()?.title !== prevSessTitle) {
        loadSessionIntoState(getActiveSession());
      }
      state.worksSelectedIds.delete(workId);
      if (state.detailContextIds) {
        state.detailContextIds = state.detailContextIds.filter((id) => id !== workId);
      }
      lastMultiStageSig = "";
      renderHistory();
      syncStudioUI();
      showToast(res.deleted ? "已删除该作品" : "作品已不存在");
      return true;
    } catch (err) {
      showToast(err.message);
      return false;
    }
  }

  async function downloadWorksZip(workIds, filename = "naiwa-studio-pack.zip") {
    if (!workIds.length) {
      showToast("没有可导出的作品");
      return;
    }
    try {
      const resp = await fetch("/api/works/export-zip", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ workIds }),
      });
      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.error || "打包下载失败");
      }
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
      showToast(`已打包下载 ${workIds.length} 张作品（ZIP）`);
    } catch (err) {
      showToast(err.message);
    }
  }

  async function exportDiagnosticsZip() {
    const btn = $("#export-diagnostics-btn");
    if (btn) btn.disabled = true;
    try {
      const resp = await fetch("/api/diagnostics/export", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.error || "导出诊断信息失败");
      }
      const disp = resp.headers.get("Content-Disposition") || "";
      const match = disp.match(/filename="([^"]+)"/i);
      const filename = match ? match[1] : "naiwa-diagnostics.zip";
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
      showToast("已导出诊断信息，可发给开发者排查问题");
    } catch (err) {
      showToast(err.message || "导出诊断信息失败");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function reuseWorkInStudio(workId) {
    const w = findWorkById(workId);
    if (!w) return;
    state.activeSessionId = w.sess.id;
    w.sess.activeRunIndex = w.runIdx;
    loadSessionIntoState(w.sess);
    closeDialogSmooth($("#work-detail-dialog"));
    switchView("studio");
    showToast("已载入该作品参数到创作台");
  }

  let lastClipPrefillWorkId = null;

  function openWorkDetail(workId, contextIds = null) {
    state.activeDetailWorkId = workId;
    state.detailShowOrig = false;
    state.detailMediaMode = "mp4";
    lastClipPrefillWorkId = null;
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
        if (vidEl) { vidEl.pause(); vidEl.hidden = true; }
        imgEl.src = gifUrl;
        imgEl.hidden = false;
      } else {
        state.detailMediaMode = "mp4";
        imgEl.hidden = true;
        if (vidEl) {
          if (vidEl.dataset.currentSrc !== vidUrl) {
            vidEl.src = vidUrl;
            vidEl.dataset.currentSrc = vidUrl;
          }
          if (rawPoster) vidEl.poster = safeAssetUrl(rawPoster);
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
        const maxDur = Math.max(0.5, durSec > 0 ? durSec : 5);
        if (clipStartEl) clipStartEl.value = "0";
        if (clipEndEl) clipEndEl.value = String(Math.min(5, Math.round(maxDur * 10) / 10));
      }

      const mp4Dl = getWorkDownloadInfo(w.item, { preferOrig: showOrig, format: "mp4" });
      dlBtn.href = mp4Dl.href;
      dlBtn.download = mp4Dl.filename;
      if (dlLabel) dlLabel.textContent = mp4Dl.label;

      if (dlGifBtn) {
        dlGifBtn.hidden = !gifUrl;
        if (gifUrl) {
          const gifDl = getWorkDownloadInfo(w.item, { preferOrig: showOrig, format: "gif" });
          dlGifBtn.href = gifDl.href;
          dlGifBtn.download = gifDl.filename;
        } else {
          dlGifBtn.removeAttribute("href");
        }
      }
      if (dlOrigBtn) {
        dlOrigBtn.hidden = !hasCapMedia;
        const origLbl = dlOrigBtn.querySelector("span");
        if (origLbl) origLbl.textContent = "下载无字 MP4";
        if (hasCapMedia) {
          const origDl = getWorkDownloadInfo(w.item, { preferOrig: true, format: "mp4" });
          dlOrigBtn.href = origDl.href;
          dlOrigBtn.download = origDl.filename;
        } else {
          dlOrigBtn.removeAttribute("href");
        }
      }
    } else {
      if (vidEl) {
        vidEl.pause();
        vidEl.hidden = true;
        vidEl.removeAttribute("src");
        vidEl.dataset.currentSrc = "";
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
        } else {
          dlOrigBtn.removeAttribute("href");
        }
      }
      dlBtn.href = dlInfo.href;
      dlBtn.download = dlInfo.filename;
      if (dlLabel) dlLabel.textContent = dlInfo.label;
    }

    $("#work-detail-star-btn").classList.toggle("starred", !!w.item.starred);
    $("#work-detail-caption-btn").classList.toggle("has-caption", hasCap);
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
    $("#work-detail-meta").innerHTML = `
      <span>角色：<strong>${escHtml(w.charName)}</strong></span>
      <span>${isVid ? "清晰度" : "风格"}：<strong>${escHtml(isVid ? (w.item.resolution || w.sess.ratio) : w.worldName)}</strong></span>
      <span>比例：<strong>${escHtml(w.sess.ratio)}</strong></span>
      <span>来源：<strong>${escHtml(sourceLabel)}</strong></span>
      ${extraMeta}
    `;
  }

  async function clipWorkToGif() {
    if (state.isClippingGif) return;
    const w = findWorkById(state.activeDetailWorkId);
    if (!w || !isVideoWork(w.item)) return;
    if (!environment?.ffmpeg_found) {
      showToast("尚未安装本地 FFmpeg，请先前往设置一键安装", "去设置", () => {
        closeDialogSmooth($("#work-detail-dialog"));
        openSettingsAt("engine");
      });
      return;
    }
    const rawStart = String($("#clip-start-input")?.value ?? "").trim();
    const rawEnd = String($("#clip-end-input")?.value ?? "").trim();
    if (rawStart === "" || rawEnd === "") {
      showToast("请输入有效的开始与结束秒数");
      return;
    }
    const startSec = Number(rawStart);
    const endSec = Number(rawEnd);
    const durSec = Number(w.item.durationSec);
    const width = Number($("#clip-width-select")?.value ?? 480);
    const fps = Number($("#clip-fps-select")?.value ?? 12);
    if (!Number.isFinite(startSec) || !Number.isFinite(endSec) || startSec < 0) {
      showToast("开始秒数不能小于 0");
      return;
    }
    if (endSec <= startSec) {
      showToast("结束秒数必须大于开始秒数");
      return;
    }
    if (durSec > 0 && (startSec >= durSec || endSec > durSec + 0.15)) {
      showToast(`截取区间需在视频时长 0–${Math.round(durSec * 10) / 10} 秒范围内`);
      return;
    }
    state.isClippingGif = true;
    const btn = $("#clip-gif-submit-btn");
    if (btn) btn.disabled = true;
    try {
      const res = await apiJson("/api/video/clip-gif", {
        method: "POST",
        body: JSON.stringify({ workId: w.id, startSec, endSec, width, fps }),
      });
      if (res.item) Object.assign(w.item, res.item);
      else w.item.gif = res.gif;
      state.detailShowOrig = false;
      state.detailMediaMode = "gif";
      lastMultiStageSig = "";
      syncWorkDetailDialog();
      if (state.view === "works") renderWorksView();
      const kb = Math.max(1, Math.round((Number(res.bytesSize) || 0) / 1024));
      showToast(`已截取生成 GIF 动图（约 ${kb} KB）`);
    } catch (err) {
      showToast(err.message);
    } finally {
      state.isClippingGif = false;
      if (btn) btn.disabled = false;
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
    syncWorkDetailDialog();
  }

