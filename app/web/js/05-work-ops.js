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

  function openWorkDetail(workId, contextIds = null) {
    state.activeDetailWorkId = workId;
    state.detailShowOrig = false;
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

    const hasCapImg = Boolean(w.item.captionedImage);
    const hasCap = getWorkCaptionActive(w.item);
    const dispUrl = getWorkDisplayUrl(w.item);
    const showOrig = state.detailShowOrig && hasCapImg;
    $("#work-detail-title").textContent = `${w.charName} · ${w.sess.title}`;
    $("#work-detail-img").src = showOrig ? safeAssetUrl(w.item.image) : dispUrl;
    $("#work-detail-caption").dataset.skipIfRendered = "true";
    if (showOrig) {
      $("#work-detail-caption").hidden = true;
      $("#work-detail-caption").textContent = "";
    } else {
      applyCaptionOverlay($("#work-detail-caption"), w.item);
    }
    $("#work-detail-star-btn").classList.toggle("starred", !!w.item.starred);
    $("#work-detail-caption-btn").classList.toggle("has-caption", hasCap);
    const origToggle = $("#work-detail-orig-toggle-btn");
    if (origToggle) {
      origToggle.hidden = !hasCapImg;
      origToggle.setAttribute("aria-pressed", String(showOrig));
      origToggle.classList.toggle("active", showOrig);
    }
    const dlOrigBtn = $("#work-detail-download-orig-btn");
    if (dlOrigBtn) {
      dlOrigBtn.hidden = !hasCapImg;
      if (hasCapImg) dlOrigBtn.href = safeAssetUrl(w.item.image);
      else dlOrigBtn.removeAttribute("href");
    }
    $("#work-detail-download-btn").href = dispUrl;
    const dlLabel = $("#work-detail-download-label");
    if (dlLabel) dlLabel.textContent = hasCapImg ? "保存成图" : "下载原图";
    const sourceLabel =
      w.runKind === "batch"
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
    const extraMeta = [
      w.item.seed ? `<span>随机种子：<strong>${escHtml(w.item.seed)}</strong></span>` : "",
      w.item.elapsedSec ? `<span>耗时：<strong>${escHtml(w.item.elapsedSec)} 秒</strong></span>` : "",
      hasCap ? `<span>配字：<strong>${escHtml(capStyleLabel)}</strong></span>` : "",
    ].join("");
    $("#work-detail-meta").innerHTML = `
      <span>角色：<strong>${escHtml(w.charName)}</strong></span>
      <span>风格：<strong>${escHtml(w.worldName)}</strong></span>
      <span>比例：<strong>${escHtml(w.sess.ratio)}</strong></span>
      <span>来源：<strong>${escHtml(sourceLabel)}</strong></span>
      ${extraMeta}
    `;
  }

  function stepWorkDetail(delta) {
    const ids = (state.detailContextIds || []).filter((id) => Boolean(findWorkById(id)));
    if (ids.length <= 1) return;
    const idx = ids.indexOf(state.activeDetailWorkId);
    const base = idx >= 0 ? idx : 0;
    const nextIdx = (base + delta + ids.length) % ids.length;
    state.activeDetailWorkId = ids[nextIdx];
    state.detailShowOrig = false;
    syncWorkDetailDialog();
  }

