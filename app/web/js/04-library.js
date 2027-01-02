"use strict";

  // =========================================================================
  // Version Rail, History, Asset Library, Works Library
  // =========================================================================
  function renderVersionRail() {
    const sess = getActiveSession();
    if (!sess) return;
    const runs = Array.isArray(sess.runs) ? sess.runs : [];
    const countEl = $("#version-rail-count");
    if (countEl) countEl.textContent = `版本 ${runs.length}`;
    const rail = $("#version-strip");
    if (!rail) return;
    const hadRailFocus = Boolean(document.activeElement && rail.contains(document.activeElement));
    let prevRailIdx = -1;
    if (hadRailFocus) {
      const focusedBtn = document.activeElement.closest?.(".ver-thumb-btn");
      if (focusedBtn) {
        prevRailIdx = Array.from(rail.querySelectorAll(".ver-thumb-btn")).indexOf(focusedBtn);
      }
    }
    rail.textContent = "";
    const isDraft = Boolean(state.draftVersionSessionId && state.draftVersionSessionId === sess.id && runs.length > 0);
    const queuedRunIds = new Set(queuedJobRunIds.values());

    runs.forEach((r, idx) => {
      const items = Array.isArray(r?.items) ? r.items : [];
      const hasStar = items.some((it) => Boolean(it?.starred));
      const isBatch = items.length > 1;
      const isImgRunning = Boolean(
        typeof getActiveImageJobForRun === "function"
          ? getActiveImageJobForRun(r.id)
          : (isJobRunningStatus(state.activeJob) && state.activeJob.runId === r.id && !state.activeJob.rerollWorkId)
      );
      const isVidRunning = Boolean(getActiveVideoJobForRun(r.id));
      const isLoading = isImgRunning || queuedRunIds.has(r.id) || isVidRunning;
      const isActive = !isDraft && idx === sess.activeRunIndex;

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `ver-thumb-btn${isActive ? " active" : ""}`;
      btn.setAttribute("role", "option");
      btn.setAttribute("aria-selected", String(isActive));
      const baseTitle = r.kind === "video"
        ? `视频版本 #${idx + 1}`
        : r.kind === "batch"
          ? `套图版本 #${idx + 1}（${items.length} 张）`
          : isBatch
            ? `多张版本 #${idx + 1}（${items.length} 张）`
            : `版本 #${idx + 1}`;
      btn.title = !items[0] && isLoading ? `${baseTitle}（生成中）` : baseTitle;
      const thumbHtml = items[0]
        ? `<img src="${escHtml(getWorkDisplayUrl(items[0]))}" alt="版本 ${idx + 1}" />`
        : isLoading
          ? '<span class="ver-thumb-placeholder is-loading" aria-label="生成中"><i class="ph ph-circle-notch" aria-hidden="true"></i></span>'
          : '<span class="ver-thumb-placeholder" aria-label="无画面"><i class="ph ph-image" aria-hidden="true"></i></span>';
      btn.innerHTML = `${thumbHtml}${isBatch ? `<span class="ver-badge-batch">×${items.length}</span>` : ""}<span class="ver-index">#${idx + 1}</span>${hasStar ? '<span class="ver-star" aria-hidden="true">★</span>' : ""}`;
      btn.addEventListener("click", () => switchRunInActiveSession(idx));
      rail.appendChild(btn);
    });

    if (isDraft) {
      const draftIdx = runs.length + 1;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "ver-thumb-btn active is-draft";
      btn.setAttribute("role", "option");
      btn.setAttribute("aria-selected", "true");
      btn.title = "新版本（未生成）";
      btn.setAttribute("aria-label", "新版本（未生成）");
      btn.innerHTML = `<span class="ver-thumb-placeholder"><i class="ph ph-plus" aria-hidden="true"></i></span><span class="ver-index">#${draftIdx}</span>`;
      btn.addEventListener("click", () => {
        const useChatInput = state.layout === "chat" || window.innerWidth <= 960;
        (useChatInput ? $("#scene-input") : $("#wb-scene-input"))?.focus();
      });
      rail.appendChild(btn);
    }

    if (hadRailFocus && prevRailIdx >= 0) {
      const nextBtns = rail.querySelectorAll(".ver-thumb-btn");
      const targetIdx = Math.min(prevRailIdx, nextBtns.length - 1);
      if (targetIdx >= 0) nextBtns[targetIdx]?.focus?.({ preventScroll: true });
    }
  }

  let lastHistoryRenderSig = "";

  function renderHistory() {
    const list = $("#history-list");
    if (!list) {
      lastHistoryRenderSig = "";
      return;
    }
    const rows = sessions.map((sess) => {
      const runs = Array.isArray(sess?.runs) ? sess.runs : [];
      const activeIdx = runs.length ? Math.max(0, Math.min(sess.activeRunIndex || 0, runs.length - 1)) : 0;
      const activeRun = runs[activeIdx] || runs[0] || { items: [] };
      const runItems = Array.isArray(activeRun.items) ? activeRun.items : [];
      const fallbackChar = getChar(sess.charIds?.[0] || "naiwa");
      const cover = runItems[0] ? getWorkDisplayUrl(runItems[0]) : safeAssetUrl(fallbackChar.thumb_path);
      const totalImgs = runs.reduce((acc, r) => acc + (Array.isArray(r?.items) ? r.items.length : 0), 0);
      const isCurrent = sess.id === state.activeSessionId;
      return { sess, cover, totalImgs, isCurrent };
    });
    const sig = JSON.stringify(rows.map((r) => [r.sess.id, r.sess.title || "", r.cover, r.totalImgs, r.isCurrent]));
    if (sig === lastHistoryRenderSig && list.childElementCount === rows.length) return;
    lastHistoryRenderSig = sig;

    const focusedSid = document.activeElement && list.contains(document.activeElement)
      ? (document.activeElement.closest?.(".history-item")?.dataset?.sessionId || null)
      : null;

    list.textContent = "";
    rows.forEach(({ sess, cover, totalImgs, isCurrent }) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `history-item${isCurrent ? " active" : ""}`;
      btn.dataset.sessionId = sess.id;
      btn.setAttribute("role", "listitem");
      if (isCurrent) btn.setAttribute("aria-current", "true");
      btn.innerHTML = `<img class="history-thumb" src="${escHtml(cover)}" alt="" loading="lazy" /><span class="history-title">${escHtml(sess.title)}</span><span class="history-runs">×${totalImgs}</span>`;
      btn.addEventListener("click", () => {
        if (state.activeSessionId === sess.id) {
          switchView("studio");
          return;
        }
        if (state.activeSessionId && typeof _saveSessionDraftSnapshot === "function") {
          _saveSessionDraftSnapshot(state.activeSessionId);
        }
        state.activeSessionId = sess.id;
        loadSessionIntoState(sess);
        if (typeof saveTabSessionSnapshot === "function") saveTabSessionSnapshot();
        switchView("studio");
      });
      list.appendChild(btn);
    });

    if (focusedSid) {
      const target = Array.from(list.querySelectorAll(".history-item")).find((el) => el.dataset.sessionId === focusedSid);
      target?.focus?.({ preventScroll: true });
    }
  }

  function applyComposerParams(src, { resetOtherMode = false } = {}) {
    if (!src) return;
    const rawCharIds = Array.isArray(src.charIds) ? src.charIds : [];
    const validCharIds = rawCharIds.filter((id) => characters.some((c) => c.id === id));
    state.selectedCharIds = validCharIds.length ? [...validCharIds] : [characters[0]?.id || "naiwa"];
    let nextGenMode = ["single", "batch", "group"].includes(src.genMode)
      ? src.genMode
      : (state.selectedCharIds.length >= 2 ? "batch" : "single");
    if (state.selectedCharIds.length < 2 && nextGenMode !== "single") {
      nextGenMode = "single";
    } else if (nextGenMode === "single" && state.selectedCharIds.length > 1) {
      state.selectedCharIds = [state.selectedCharIds[0]];
    } else if (nextGenMode === "group" && state.selectedCharIds.length > 4) {
      state.selectedCharIds = state.selectedCharIds.slice(0, 4);
    }
    state.genMode = nextGenMode;
    const rawCount = Number(src.genCount);
    state.genCount = [1, 2, 4].includes(rawCount) ? rawCount : 1;
    state.styleMode = ["world", "custom", "ref"].includes(src.styleMode) ? src.styleMode : "world";
    const fallbackWorldId = styleWorlds[0]?.id || "amber_noir_film";
    state.worldId = styleWorlds.length
      ? (styleWorlds.some((w) => w.id === src.worldId) ? src.worldId : fallbackWorldId)
      : (src.worldId || fallbackWorldId);
    state.customStyleText = typeof src.customStyleText === "string" ? src.customStyleText : "";
    state.styleRefUrl = src.styleRefUrl ? safeAssetUrl(src.styleRefUrl, "") : "";
    state.styleRefName = state.styleRefUrl
      ? (String(src.styleRefName || "").trim() || (state.styleRefUrl.includes("azure_horizon") ? "晴空微风纯氛围板" : "已上传风格参考图"))
      : "";
    state.creationType = src.creationType === "sticker" ? "sticker" : "scene";
    const defaultRatio = state.creationType === "sticker" ? "1:1" : "3:4";
    const candidateRatio = src.ratio || defaultRatio;
    state.ratio = aspectRatios.length
      ? (aspectRatios.includes(candidateRatio) ? candidateRatio : (aspectRatios.includes(defaultRatio) ? defaultRatio : aspectRatios[0]))
      : candidateRatio;
    const sceneText = typeof src.scene === "string" ? src.scene : "";
    if (state.creationType === "sticker") {
      state.stickerRatio = state.ratio;
      state.stickerDraftText = sceneText;
      if (resetOtherMode) {
        state.sceneRatio = aspectRatios.includes("3:4") ? "3:4" : (aspectRatios[0] || "3:4");
        state.sceneDraftText = "";
      }
    } else {
      state.sceneRatio = state.ratio;
      state.sceneDraftText = sceneText;
      if (resetOtherMode) {
        state.stickerRatio = aspectRatios.includes("1:1") ? "1:1" : (aspectRatios[0] || "1:1");
        state.stickerDraftText = "";
      }
    }
    const rawScenePreset = src.scenePresetId || "free";
    if (state.creationType === "sticker" || state.styleMode !== "world" || rawScenePreset === "free") {
      state.scenePresetId = "free";
    } else if (!scenePresets.length) {
      state.scenePresetId = rawScenePreset;
    } else {
      const matchedScene = scenePresets.find((p) => p.id === rawScenePreset && p.style_id === state.worldId);
      state.scenePresetId = matchedScene ? matchedScene.id : "free";
    }
    const rawActionPreset = src.actionPresetId || "none";
    state.actionPresetId = !actionPresets.length || actionPresets.some((a) => a.id === rawActionPreset)
      ? rawActionPreset
      : "none";
    const rawOutfitPreset = src.outfitPresetId || "none";
    state.outfitPresetId = !outfitPresets.length || outfitPresets.some((o) => o.id === rawOutfitPreset)
      ? rawOutfitPreset
      : "none";
    if ($("#scene-input")) $("#scene-input").value = sceneText;
    if ($("#wb-scene-input")) $("#wb-scene-input").value = sceneText;
    if ($("#custom-style-input")) $("#custom-style-input").value = state.customStyleText;
    if ($("#wb-custom-style-input")) $("#wb-custom-style-input").value = state.customStyleText;
    if ($("#popover-custom-style")) $("#popover-custom-style").value = state.customStyleText;
  }

  function loadSessionIntoState(sess, { preserveDraft = true, restoreDraftRun = false } = {}) {
    if (!sess) return;
    state.draftVersionSessionId = null;
    if (typeof bumpEnhanceToken === "function") {
      bumpEnhanceToken();
    } else if (typeof enhanceToken === "number") {
      enhanceToken += 1;
      if ($("#enhance-btn")) $("#enhance-btn").disabled = false;
      if ($("#wb-enhance-btn")) $("#wb-enhance-btn").disabled = false;
    }
    // Only clear unattributed global error; per-session errors stay isolated in state.errorBySessionId (UP-41)
    if (state.errorBySessionId?.has("__global__")) {
      state.errorBySessionId.delete("__global__");
    }
    const runs = Array.isArray(sess.runs) ? sess.runs : [];
    const clampedIdx = runs.length ? Math.max(0, Math.min(sess.activeRunIndex || 0, runs.length - 1)) : 0;
    sess.activeRunIndex = clampedIdx;
    const run = runs[clampedIdx];
    const src = run && run.kind !== "video" && run.params ? { ...sess, ...run.params } : sess;
    // Reset opposite mode draft & isolate autoPostCaption per session (CS-UX-08)
    applyComposerParams(src, { resetOtherMode: true });
    const savedDraft = preserveDraft ? state.draftBySessionId?.get(sess.id) : null;
    const isBlankSess = runs.length === 0;
    const shouldRestoreFullDraft = Boolean(
      savedDraft && (isBlankSess || savedDraft.isDraftRun)
    );
    state.multiStageView = "grid";
    state.multiFocusIndex = 0;
    lastMultiStageSig = "";
    if (shouldRestoreFullDraft && typeof _restoreSessionDraftSnapshot === "function") {
      const wantDraftRun = Boolean(savedDraft.isDraftRun && !isBlankSess);
      if (_restoreSessionDraftSnapshot(sess.id, { restoreDraftRun: wantDraftRun }) !== false) {
        renderHistory();
        return;
      }
    }
    if (savedDraft?.autoPostCaption) {
      state.autoPostCaption = { ...savedDraft.autoPostCaption };
    } else {
      state.autoPostCaption = { style: "none", text: "", subText: "" };
    }
    renderCharacterSelectors();
    renderWorldSelectors();
    renderHistory();
    syncStudioUI();
  }

  function switchCreationType(nextType, { silent = false } = {}) {
    const normalized = nextType === "sticker" ? "sticker" : "scene";
    if (state.creationType === normalized) return false;
    const curVal = $("#scene-input")?.value ?? $("#wb-scene-input")?.value ?? "";
    if (state.creationType === "sticker") {
      state.stickerDraftText = curVal;
      state.stickerRatio = state.ratio || state.stickerRatio || "1:1";
    } else {
      state.sceneDraftText = curVal;
      state.sceneRatio = state.ratio || state.sceneRatio || "3:4";
    }
    state.creationType = normalized;
    const resolveRatio = (preferred, fallback) => {
      const cand = preferred || fallback;
      if (!aspectRatios.length || aspectRatios.includes(cand)) return cand;
      return aspectRatios.includes(fallback) ? fallback : aspectRatios[0];
    };
    if (normalized === "sticker") {
      state.ratio = resolveRatio(state.stickerRatio, "1:1");
      state.scenePresetId = "free";
      const nextText = state.stickerDraftText || "";
      if ($("#scene-input")) $("#scene-input").value = nextText;
      if ($("#wb-scene-input")) $("#wb-scene-input").value = nextText;
    } else {
      state.ratio = resolveRatio(state.sceneRatio, "3:4");
      const nextText = state.sceneDraftText || "";
      if ($("#scene-input")) $("#scene-input").value = nextText;
      if ($("#wb-scene-input")) $("#wb-scene-input").value = nextText;
    }
    if (typeof bumpEnhanceToken === "function") {
      bumpEnhanceToken();
    } else if (typeof enhanceToken === "number") {
      enhanceToken += 1;
      if ($("#enhance-btn")) $("#enhance-btn").disabled = false;
      if ($("#wb-enhance-btn")) $("#wb-enhance-btn").disabled = false;
    }
    if (!silent) {
      syncStudioUI();
      showToast(normalized === "sticker" ? `已切至纯白表情包 · ${state.ratio}` : `已切至场景画作 · ${state.ratio}`);
    }
    return true;
  }

  function getIdleSceneDisplay() {
    const isAuto =
      state.creationType !== "sticker" &&
      state.styleMode === "world" &&
      !String($("#scene-input")?.value || "").trim();
    return isAuto
      ? { chip: "自动场景", wb: "自动场景", icon: "ph-mountains" }
      : { chip: "场景", wb: "自由描述", icon: "ph-pencil-simple" };
  }

  function getStyleScopedScenes() {
    if (!scenePresets.length) return [];
    const freeItem = scenePresets.find((p) => p.id === "free") || null;
    if (state.styleMode !== "world") return freeItem ? [freeItem] : [];
    const effWorldId = styleWorlds.some((w) => w.id === state.worldId)
      ? state.worldId
      : (styleWorlds[0]?.id || state.worldId);
    const matched = scenePresets.filter((p) => p.id !== "free" && p.style_id === effWorldId);
    return freeItem ? [freeItem, ...matched] : matched;
  }

  function renderScenePresetsForCurrentStyle() {
    const scoped = getStyleScopedScenes();
    const isWorld = state.styleMode === "world";
    const world = isWorld ? getWorld(state.worldId) : null;
    const titleText = world ? `${world.name} · 专属场景` : "场景预设";
    if ($("#scene-popover-title")) $("#scene-popover-title").textContent = titleText;
    if ($("#wb-scene-popover-title")) $("#wb-scene-popover-title").textContent = titleText;
    if ($("#wb-scene-section-title")) $("#wb-scene-section-title").textContent = world ? `场景预设（${world.name}）` : "场景预设";

    // If previously chosen preset belonged to another style, reset active preset ID to "free" without clobbering user's text!
    if (state.scenePresetId !== "free" && !scoped.some((p) => p.id === state.scenePresetId)) {
      state.scenePresetId = "free";
    }
    const activePreset = scoped.find((p) => p.id === state.scenePresetId) || null;
    const isFree = !activePreset || activePreset.id === "free";
    if (isFree) {
      const idle = getIdleSceneDisplay();
      setComposerSlotState("composer-slot-scene", false, idle.chip, "clear-scene-preset-btn");
      if ($("#wb-scene-preset-label")) $("#wb-scene-preset-label").textContent = idle.wb;
      const iconCls = `ph ${safeIconClass(idle.icon, "ph-pencil-simple")}`;
      if ($("#chip-scene-icon")) $("#chip-scene-icon").className = iconCls;
      if ($("#wb-preset-icon")) $("#wb-preset-icon").className = iconCls;
      if ($("#wb-scene-preset-trigger")) $("#wb-scene-preset-trigger").classList.remove("has-active");
    } else {
      setComposerSlotState("composer-slot-scene", true, activePreset.label, "clear-scene-preset-btn");
      if ($("#wb-scene-preset-label")) $("#wb-scene-preset-label").textContent = activePreset.label;
      const iconCls = `ph ${safeIconClass(activePreset.icon, "ph-pencil-simple")}`;
      if ($("#chip-scene-icon")) $("#chip-scene-icon").className = iconCls;
      if ($("#wb-preset-icon")) $("#wb-preset-icon").className = iconCls;
      if ($("#wb-scene-preset-trigger")) $("#wb-scene-preset-trigger").classList.add("has-active");
    }

    const targets = [
      { el: $("#scene-preset-list"), pop: $("#scene-preset-popover") },
      { el: $("#wb-scene-preset-list"), pop: $("#wb-scene-preset-popover") },
    ];

    targets.forEach(({ el, pop }) => {
      if (!el) return;
      el.textContent = "";
      scoped.forEach((p) => {
        const active = state.scenePresetId === p.id;
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `pop-world-btn${active ? " active" : ""}`;
        btn.dataset.presetId = p.id;
        btn.setAttribute("aria-pressed", String(active));
        btn.innerHTML = `<span class="pop-preset-icon-box"><i class="ph ${safeIconClass(p.icon, "ph-pencil-simple")}" aria-hidden="true"></i></span><span>${escHtml(p.label)}</span>`;
        btn.addEventListener("click", () => {
          applyScenePreset(p.id);
          pop?.hidePopover?.();
        });
        el.appendChild(btn);
      });
      if (!isWorld) {
        const hint = document.createElement("div");
        hint.className = "pop-preset-empty";
        hint.textContent = "当前为自定义或参考图画风，可直接输入任意场景描述；切回风格库即可选用该风格专属场景。";
        el.appendChild(hint);
      } else if (!scoped.length) {
        const hint = document.createElement("div");
        hint.className = "pop-preset-empty";
        hint.textContent = "当前风格暂无专属场景预设，可直接输入画面描述。";
        el.appendChild(hint);
      }
    });
  }

  function renderActionPresets() {
    const targets = [
      { el: $("#action-preset-list"), pop: $("#action-popover") },
      { el: $("#wb-action-preset-list"), pop: $("#wb-action-preset-popover") },
    ];
    targets.forEach(({ el, pop }) => {
      if (!el) return;
      el.textContent = "";
      actionPresets.forEach((act) => {
        const active = state.actionPresetId === act.id;
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `pop-world-btn${active ? " active" : ""}`;
        btn.dataset.actionId = act.id;
        btn.setAttribute("aria-pressed", String(active));
        btn.innerHTML = `<span class="pop-preset-icon-box"><i class="ph ${safeIconClass(act.icon, "ph-user")}" aria-hidden="true"></i></span><span>${escHtml(act.label)}</span>`;
        btn.addEventListener("click", () => {
          applyActionPreset(act.id);
          pop?.hidePopover?.();
        });
        el.appendChild(btn);
      });
    });
  }

  function renderOutfitPresets() {
    const targets = [
      { el: $("#outfit-preset-list"), pop: $("#outfit-popover") },
      { el: $("#wb-outfit-preset-list"), pop: $("#wb-outfit-preset-popover") },
    ];
    const noneItem = outfitPresets.find((o) => o.id === "none");
    const groups = (outfitCategories || []).filter((c) => c.id !== "all");
    const groupedIds = new Set(groups.map((g) => g.id));
    targets.forEach(({ el, pop }) => {
      if (!el) return;
      el.textContent = "";
      if (noneItem) {
        const active = state.outfitPresetId === "none";
        const noneRow = document.createElement("div");
        noneRow.className = "outfit-none-row";
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `pop-world-btn${active ? " active" : ""}`;
        btn.dataset.outfitId = "none";
        btn.setAttribute("aria-pressed", String(active));
        btn.innerHTML = `<span class="pop-preset-icon-box"><i class="ph ${safeIconClass(noneItem.icon, "ph-prohibit")}" aria-hidden="true"></i></span><span>${escHtml(noneItem.label)}</span>`;
        btn.addEventListener("click", () => {
          applyOutfitPreset("none");
          pop?.hidePopover?.();
        });
        noneRow.appendChild(btn);
        el.appendChild(noneRow);
      }

      const renderGroup = (label, items) => {
        if (!items.length) return;
        const sec = document.createElement("div");
        sec.className = "outfit-group";
        if (label) {
          const head = document.createElement("div");
          head.className = "outfit-group-label";
          head.textContent = label;
          sec.appendChild(head);
        }
        const grid = document.createElement("div");
        grid.className = "popover-action-grid";
        items.forEach((item) => {
          const active = state.outfitPresetId === item.id;
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = `pop-world-btn${active ? " active" : ""}`;
          btn.dataset.outfitId = item.id;
          btn.setAttribute("aria-pressed", String(active));
          btn.innerHTML = `<span class="pop-preset-icon-box"><i class="ph ${safeIconClass(item.icon, "ph-t-shirt")}" aria-hidden="true"></i></span><span>${escHtml(item.label)}</span>`;
          btn.addEventListener("click", () => {
            applyOutfitPreset(item.id);
            pop?.hidePopover?.();
          });
          grid.appendChild(btn);
        });
        sec.appendChild(grid);
        el.appendChild(sec);
      };

      if (groups.length > 0) {
        groups.forEach((g) => {
          renderGroup(g.label, outfitPresets.filter((o) => o.id !== "none" && o.category === g.id));
        });
        renderGroup("其他", outfitPresets.filter((o) => o.id !== "none" && !groupedIds.has(o.category)));
      } else {
        renderGroup("", outfitPresets.filter((o) => o.id !== "none"));
      }
    });
  }

  function renderScenePresetsAndRatios() {
    renderScenePresetsForCurrentStyle();
    renderActionPresets();
    renderOutfitPresets();

    const ratioList = $("#ratio-list");
    const wbRatioSel = $("#wb-ratio-select");
    if (ratioList) ratioList.textContent = "";
    if (wbRatioSel) wbRatioSel.textContent = "";

    aspectRatios.forEach((ar) => {
      if (wbRatioSel) {
        const opt = document.createElement("option");
        opt.value = ar;
        opt.textContent = ar;
        wbRatioSel.appendChild(opt);
      }

      if (ratioList) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `popover-option${ar === state.ratio ? " active" : ""}`;
        btn.dataset.ratio = ar;
        btn.textContent = ar;
        btn.addEventListener("click", () => {
          state.ratio = ar;
          if (state.creationType === "sticker") state.stickerRatio = ar;
          else state.sceneRatio = ar;
          syncStudioUI();
        });
        ratioList.appendChild(btn);
      }
    });
    if (wbRatioSel && aspectRatios.includes(state.ratio)) {
      wbRatioSel.value = state.ratio;
    }
  }

  function applyScenePreset(presetId) {
    const scoped = getStyleScopedScenes();
    const preset = scoped.find((p) => p.id === presetId) || null;
    state.scenePresetId = preset ? preset.id : "free";
    if (preset && preset.text) {
      // Scene presets belong strictly to the selected style & NEVER overwrite chosen Character or Action!
      if (typeof bumpEnhanceToken === "function") bumpEnhanceToken();
      if ($("#scene-input")) $("#scene-input").value = preset.text;
      if ($("#wb-scene-input")) $("#wb-scene-input").value = preset.text;
      if (state.creationType !== "sticker") state.sceneDraftText = preset.text;
    }
    syncStudioUI();
  }

  function applyActionPreset(actionId) {
    const valid = Boolean(actionId) && (!actionPresets.length || actionPresets.some((a) => a.id === actionId));
    state.actionPresetId = valid ? actionId : "none";
    syncStudioUI();
  }

  function applyOutfitPreset(outfitId) {
    const valid = Boolean(outfitId) && (!outfitPresets.length || outfitPresets.some((o) => o.id === outfitId));
    state.outfitPresetId = valid ? outfitId : "none";
    syncStudioUI();
  }

  function renderCharacterSelectors() {
    const toggleChar = (chId) => {
      if (state.genMode === "single") {
        state.selectedCharIds = [chId];
      } else if (state.selectedCharIds.includes(chId)) {
        if (state.selectedCharIds.length > 2) {
          state.selectedCharIds = state.selectedCharIds.filter((id) => id !== chId);
        } else {
          showToast("套图 / 多人同框至少保留 2 位角色，单人请切回「单图」");
        }
      } else {
        if (state.genMode === "group" && state.selectedCharIds.length >= 4) {
          showToast("多人同框最多同时选择 4 位角色，以保证画面构图清晰");
          return;
        }
        if (state.selectedCharIds.length >= 8) {
          showToast("单次最多选择 8 位角色");
          return;
        }
        state.selectedCharIds = [...state.selectedCharIds, chId];
      }
      renderCharacterSelectors();
      syncStudioUI();
    };

    const popGrid = $("#popover-char-grid");
    const wbGrid = $("#wb-char-grid");
    const activeEl = document.activeElement;
    const focusedPopCharId = activeEl && popGrid && popGrid.contains(activeEl)
      ? (activeEl.closest?.("[data-char-id]")?.dataset?.charId || null)
      : null;
    const focusedWbCharId = activeEl && wbGrid && wbGrid.contains(activeEl)
      ? (activeEl.closest?.("[data-char-id]")?.dataset?.charId || null)
      : null;
    if (popGrid) popGrid.textContent = "";
    if (wbGrid) wbGrid.textContent = "";

    characters.forEach((ch) => {
      const selected = state.selectedCharIds.includes(ch.id);

      const thumbSrc = safeAssetUrl(ch.thumb_path);
      if (popGrid) {
        const pBtn = document.createElement("button");
        pBtn.type = "button";
        pBtn.className = "pop-char-btn";
        pBtn.dataset.charId = ch.id;
        pBtn.setAttribute("aria-pressed", String(selected));
        pBtn.innerHTML = `<img class="chip-thumb" src="${escHtml(thumbSrc)}" alt="" /><span>${escHtml(ch.name)}</span>`;
        pBtn.addEventListener("click", () => toggleChar(ch.id));
        popGrid.appendChild(pBtn);
      }

      if (wbGrid) {
        const wBtn = document.createElement("button");
        wBtn.type = "button";
        wBtn.className = "wb-char-btn";
        wBtn.dataset.charId = ch.id;
        wBtn.setAttribute("aria-pressed", String(selected));
        wBtn.title = ch.name;
        wBtn.innerHTML = `<img src="${escHtml(thumbSrc)}" alt="" /><span>${escHtml(ch.name)}</span>`;
        wBtn.addEventListener("click", () => toggleChar(ch.id));
        wbGrid.appendChild(wBtn);
      }
    });

    if (focusedPopCharId && popGrid) {
      const target = Array.from(popGrid.querySelectorAll("[data-char-id]")).find((el) => el.dataset.charId === focusedPopCharId);
      target?.focus?.({ preventScroll: true });
    } else if (focusedWbCharId && wbGrid) {
      const target = Array.from(wbGrid.querySelectorAll("[data-char-id]")).find((el) => el.dataset.charId === focusedWbCharId);
      target?.focus?.({ preventScroll: true });
    }

    const wf = $("#works-char-filter");
    if (wf) {
      const preferred = state.worksCharFilter || wf.value || "all";
      wf.textContent = "";
      const optAll = document.createElement("option");
      optAll.value = "all";
      optAll.textContent = "全部角色";
      wf.appendChild(optAll);
      characters.forEach((ch) => {
        const opt = document.createElement("option");
        opt.value = ch.id;
        opt.textContent = ch.name;
        wf.appendChild(opt);
      });
      const nextVal = characters.some((c) => c.id === preferred) ? preferred : "all";
      wf.value = nextVal;
      state.worksCharFilter = nextVal;
    }
  }

  function renderWorldSelectors() {
    const popList = $("#popover-world-list");
    const wbGrid = $("#wb-world-grid");
    if (popList) popList.textContent = "";
    if (wbGrid) wbGrid.textContent = "";

    styleWorlds.forEach((w) => {
      const active = state.styleMode === "world" && state.worldId === w.id;
      const boardSrc = safeAssetUrl(w.board_path);
      if (popList) {
        const pBtn = document.createElement("button");
        pBtn.type = "button";
        pBtn.className = `pop-world-btn${active ? " active" : ""}`;
        pBtn.dataset.worldId = w.id;
        pBtn.innerHTML = `<img class="pop-world-thumb" src="${escHtml(boardSrc)}" alt="" /><span>${escHtml(w.name)}</span>`;
        pBtn.addEventListener("click", () => {
          state.styleMode = "world";
          state.worldId = w.id;
          syncStudioUI();
          $("#style-popover")?.hidePopover?.();
        });
        popList.appendChild(pBtn);
      }

      if (wbGrid) {
        const wBtn = document.createElement("button");
        wBtn.type = "button";
        wBtn.className = `wb-world-btn${active ? " active" : ""}`;
        wBtn.dataset.worldId = w.id;
        wBtn.title = w.name;
        wBtn.innerHTML = `<img src="${escHtml(boardSrc)}" alt="" /><span>${escHtml(w.name)}</span>`;
        wBtn.addEventListener("click", () => {
          state.styleMode = "world";
          state.worldId = w.id;
          syncStudioUI();
        });
        wbGrid.appendChild(wBtn);
      }
    });
  }

  const deletingCustomCharIds = new Set();

  function openSheetLightboxForChar(charId) {
    const ch = characters.find((c) => c.id === charId);
    if (!ch) {
      showToast("未找到该角色，可能已被删除");
      return;
    }
    const dlg = $("#sheet-dialog");
    const titleEl = $("#sheet-dialog-title");
    const imgEl = $("#sheet-dialog-img");
    if (!dlg) return;
    state.inspectSheetCharId = ch.id;
    state.inspectStyleId = null;
    if (titleEl) titleEl.textContent = `${ch.name} · 三视图`;
    if (imgEl) {
      imgEl.src = safeAssetUrl(ch.sheet_path);
      imgEl.alt = `${ch.name} 三视图`;
    }
    openDialogModal(dlg);
  }

  function openStyleLightbox(styleId) {
    const w = styleWorlds.find((item) => item.id === styleId);
    if (!w) {
      showToast("未找到该风格预设");
      return;
    }
    const dlg = $("#sheet-dialog");
    const titleEl = $("#sheet-dialog-title");
    const imgEl = $("#sheet-dialog-img");
    if (!dlg) return;
    state.inspectSheetCharId = null;
    state.inspectStyleId = w.id;
    if (titleEl) titleEl.textContent = `${w.name} · 原创风格参考板`;
    if (imgEl) {
      imgEl.src = safeAssetUrl(w.board_path);
      imgEl.alt = `${w.name} 原创风格参考板`;
    }
    openDialogModal(dlg);
  }

  function renderAssetsView() {
    const charGrid = $("#characters-grid");
    if (charGrid) {
      charGrid.textContent = "";
      characters.forEach((ch) => {
        const card = document.createElement("article");
        card.className = "char-card";
        const isDeleting = deletingCustomCharIds.has(ch.id);
        const delBtnHtml = ch.is_custom
          ? `<button type="button" class="icon-btn icon-btn-sm" data-del-custom-char="${escHtml(ch.id)}" title="删除自创角色" aria-label="删除 ${escHtml(ch.name)}"${isDeleting ? " disabled" : ""}><i class="ph ph-trash" aria-hidden="true"></i></button>`
          : "";
        const sheetSrc = safeAssetUrl(ch.sheet_path);
        card.innerHTML = `
          <div class="char-card-media" data-inspect-sheet="${escHtml(ch.id)}">
            <img src="${escHtml(sheetSrc)}" alt="${escHtml(ch.name)}" loading="lazy" />
            <button type="button" class="corner-zoom-btn" data-inspect-sheet="${escHtml(ch.id)}" aria-label="放大查看 ${escHtml(ch.name)} 三视图" title="放大查看三视图">
              <i class="ph ph-magnifying-glass-plus" aria-hidden="true"></i>
            </button>
          </div>
          <div class="char-card-body">
            <span class="char-card-name">${escHtml(ch.name)}</span>
            <div class="char-card-actions">
              ${delBtnHtml}
              <button type="button" class="tool-btn tool-btn-accent" data-use-char="${escHtml(ch.id)}">
                <span>选用</span>
                <i class="ph ph-arrow-right" aria-hidden="true"></i>
              </button>
            </div>
          </div>
        `;
        charGrid.appendChild(card);
      });

      $$("#characters-grid [data-inspect-sheet]").forEach((el) => {
        el.addEventListener("click", (e) => {
          e.stopPropagation();
          openSheetLightboxForChar(el.dataset.inspectSheet);
        });
      });

      $$("[data-del-custom-char]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const cid = btn.dataset.delCustomChar;
          if (!cid || btn.disabled || deletingCustomCharIds.has(cid)) return;
          const ch = characters.find((c) => c.id === cid);
          if (!ch) return;
          if (!window.confirm(`确定要删除自创角色“${ch.name}”吗？`)) return;
          deletingCustomCharIds.add(cid);
          btn.disabled = true;
          try {
            await apiJson(`/api/custom-characters/${encodeURIComponent(cid)}`, { method: "DELETE" });
            characters = characters.filter((c) => c.id !== cid);
            state.selectedCharIds = state.selectedCharIds.filter((id) => id !== cid);
            if (!state.selectedCharIds.length && characters.length) state.selectedCharIds = [characters[0].id];
            if (state.selectedCharIds.length < 2 && state.genMode !== "single") state.genMode = "single";
            if (state.worksCharFilter === cid) state.worksCharFilter = "all";
            if (state.inspectSheetCharId === cid) {
              state.inspectSheetCharId = null;
              if ($("#sheet-dialog")?.open) closeDialogSmooth($("#sheet-dialog"));
            }
            lastMultiStageSig = "";
            lastWorksRenderSig = "";
            renderAssetsView();
            renderCharacterSelectors();
            renderHistory();
            syncStudioUI();
            showToast(`已删除自创角色“${ch.name}”`);
          } catch (err) {
            btn.disabled = false;
            showToast(err?.message || "删除自创角色失败");
          } finally {
            deletingCustomCharIds.delete(cid);
          }
        });
      });

      $$("[data-use-char]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const cid = btn.dataset.useChar;
          if (!characters.some((c) => c.id === cid)) return;
          state.genMode = "single";
          state.selectedCharIds = [cid];
          renderCharacterSelectors();
          syncStudioUI();
          switchView("studio");
        });
      });
    }

    const worldGrid = $("#worlds-grid");
    if (!worldGrid) return;
    worldGrid.textContent = "";
    const filteredWorlds =
      state.styleCatFilter === "all" ? styleWorlds : styleWorlds.filter((w) => w.category === state.styleCatFilter);
    if (!filteredWorlds.length) {
      worldGrid.innerHTML = '<div class="empty-state">该分类下暂无风格预设。</div>';
      return;
    }
    filteredWorlds.forEach((w) => {
      const card = document.createElement("article");
      card.className = "world-card";
      const boardSrc = safeAssetUrl(w.board_path);
      card.innerHTML = `
        <div class="world-card-media" data-inspect-style="${escHtml(w.id)}">
          <img src="${escHtml(boardSrc)}" alt="${escHtml(w.name)}" loading="lazy" />
          <button type="button" class="corner-zoom-btn" data-inspect-style="${escHtml(w.id)}" aria-label="放大查看 ${escHtml(w.name)} 风格板" title="放大查看风格参考板">
            <i class="ph ph-magnifying-glass-plus" aria-hidden="true"></i>
          </button>
        </div>
        <div class="world-card-body">
          <span class="char-card-name">${escHtml(w.name)}</span>
          <button type="button" class="tool-btn tool-btn-accent" data-apply-world="${escHtml(w.id)}">
            <span>选用</span>
            <i class="ph ph-arrow-right" aria-hidden="true"></i>
          </button>
        </div>
      `;
      worldGrid.appendChild(card);
    });

    $$("#worlds-grid [data-inspect-style]").forEach((el) => {
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        openStyleLightbox(el.dataset.inspectStyle);
      });
    });

    $$("[data-apply-world]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const wid = btn.dataset.applyWorld;
        if (!styleWorlds.some((w) => w.id === wid)) return;
        if (state.creationType === "sticker") {
          switchCreationType("scene", { silent: true });
        }
        state.styleMode = "world";
        state.worldId = wid;
        syncStudioUI();
        switchView("studio");
      });
    });
  }

  function getFilteredWorks() {
    let list = getAllWorks();
    if (state.worksScope === "starred") list = list.filter((w) => w.item.starred);
    if (state.worksCharFilter !== "all") {
      list = list.filter((w) => {
        const ids = Array.isArray(w.item.charIds) && w.item.charIds.length ? w.item.charIds : [w.item.charId];
        return ids.includes(state.worksCharFilter);
      });
    }
    if (state.worksTypeFilter === "scene") list = list.filter((w) => !isVideoWork(w.item) && (w.creationType || "scene") !== "sticker");
    else if (state.worksTypeFilter === "sticker") list = list.filter((w) => !isVideoWork(w.item) && w.creationType === "sticker");
    else if (state.worksTypeFilter === "single") list = list.filter((w) => !isVideoWork(w.item) && w.runKind === "single");
    else if (state.worksTypeFilter === "multi") list = list.filter((w) => w.runKind === "multi");
    else if (state.worksTypeFilter === "batch") list = list.filter((w) => w.runKind === "batch");
    else if (state.worksTypeFilter === "captioned") list = list.filter((w) => getWorkCaptionActive(w.item));
    else if (state.worksTypeFilter === "video") list = list.filter((w) => isVideoWork(w.item));

    const searchQ = String(state.worksSearch || "").trim().toLowerCase();
    if (searchQ) {
      list = list.filter((w) => {
        const extraTxt = (Array.isArray(w.item.captionConfig?.extraLayers) ? w.item.captionConfig.extraLayers : [])
          .map((l) => l?.text || "")
          .join(" ");
        const capMain = w.item.captionConfig?.text || "";
        const subTxt = w.item.captionConfig?.subText || "";
        const autoLabel = w.item.autoScene?.label || "";
        const loraChar = w.item.loraUsed?.charName || "";
        return `${w.sess?.title || ""} ${w.scene || ""} ${w.customStyleText || ""} ${w.item.captionText || ""} ${capMain} ${subTxt} ${extraTxt} ${w.charName} ${w.worldName} ${w.item.videoModel || ""} ${autoLabel} ${loraChar}`
          .toLowerCase()
          .includes(searchQ);
      });
    }
    list.sort((a, b) => (state.worksSort === "newest" ? (Number(b.createdAt) || 0) - (Number(a.createdAt) || 0) : (Number(a.createdAt) || 0) - (Number(b.createdAt) || 0)));
    return list;
  }

  function renderWorksView() {
    const list = getFilteredWorks();
    // Prune hidden/deleted IDs from selection so batch delete can NEVER delete invisible works!
    const visibleIds = new Set(list.map((w) => w.id));
    for (const wid of [...state.worksSelectedIds]) {
      if (!visibleIds.has(wid)) state.worksSelectedIds.delete(wid);
    }

    $("#works-batch-toggle-btn")?.classList.toggle("active", state.worksBatchMode);
    if ($("#works-batch-bar")) $("#works-batch-bar").hidden = !state.worksBatchMode;
    if ($("#works-selected-count")) $("#works-selected-count").textContent = `已选 ${state.worksSelectedIds.size} 张`;

    const selectedWorks = list.filter((w) => state.worksSelectedIds.has(w.id));
    const allSelStarred = selectedWorks.length > 0 && selectedWorks.every((w) => w.item.starred);
    const batchStarLabel = $("#works-batch-star-btn span");
    if (batchStarLabel) batchStarLabel.textContent = allSelStarred ? "取消收藏" : "批量收藏";
    $("#works-batch-star-btn")?.classList.toggle("starred", allSelStarred);

    const checkRerolling = (wid) => typeof _isWorkRerolling === "function" && _isWorkRerolling(wid);

    // CS-UX-15: Skip full works grid DOM rebuild when nothing visible changed during background polling
    const worksSig = JSON.stringify({
      scope: state.worksScope,
      type: state.worksTypeFilter,
      char: state.worksCharFilter,
      sort: state.worksSort,
      q: String(state.worksSearch || ""),
      batch: state.worksBatchMode,
      sel: [...state.worksSelectedIds].sort(),
      items: list.map((w) => [
        w.id,
        getWorkDisplayUrl(w.item),
        !!w.item.starred,
        getWorkCaptionActive(w.item),
        w.item.captionStyle || "",
        w.item.captionText || "",
        w.item.captionConfig?.style || "",
        w.item.captionConfig?.text || "",
        w.item.captionConfig?.subText || "",
        (Array.isArray(w.item.captionConfig?.extraLayers) ? w.item.captionConfig.extraLayers : []).map((l) => `${l?.style || ""}:${l?.text || ""}`).join("|"),
        w.item.gif || "",
        w.item.captionedGif || "",
        w.item.captionedVideo || "",
        w.item.video || "",
        Number(w.item.durationSec) || 0,
        w.item.videoModel || "",
        w.item.resolution || "",
        w.charName,
        w.worldName,
        w.creationType,
        w.ratio,
        w.sess?.title || "",
        w.batchLabel || "",
        checkRerolling(w.id),
      ]),
    });
    if (worksSig === lastWorksRenderSig) return;
    lastWorksRenderSig = worksSig;

    const grid = $("#works-grid");
    if (!grid) return;
    const focusedWid = document.activeElement?.closest?.("[data-work-click]")?.dataset?.workClick || null;
    grid.textContent = "";

    if (list.length === 0) {
      grid.innerHTML = `<div class="empty-state">${state.worksScope === "starred" ? "还没有收藏的作品，点击任意作品上的星标即可加入收藏。" : "当前筛选条件下暂无作品。"}</div>`;
      return;
    }

    list.forEach((w) => {
      const isSel = state.worksSelectedIds.has(w.id);
      const dispUrl = getWorkDisplayUrl(w.item);
      const hasCap = getWorkCaptionActive(w.item);
      const isVid = isVideoWork(w.item);
      const isRerolling = !isVid && checkRerolling(w.id);
      const dlInfo = getWorkDownloadInfo(w.item);
      const isSticker = w.creationType === "sticker";
      const durNum = Number(w.item.durationSec);
      const durText = isVid ? (durNum > 0 ? `${durNum}s` : "视频") : "";
      const card = document.createElement("article");
      card.className = `work-card${isSel ? " selected" : ""}`;
      card.innerHTML = `
        <div class="work-card-media${hasCap ? " has-caption" : ""}${isSticker ? " is-sticker" : ""}" data-work-click="${escHtml(w.id)}" role="button" tabindex="0"${state.worksBatchMode ? ` aria-pressed="${String(isSel)}"` : ""} aria-label="${state.worksBatchMode ? (isSel ? "取消勾选 " : "勾选 ") : "查看详情 "}${escHtml(w.charName)}">
          <img src="${escHtml(dispUrl)}" alt="${escHtml(w.sess?.title || w.charName)}" loading="lazy" />
          <div class="caption-overlay" data-work-cap="${escHtml(w.id)}" data-skip-if-rendered="true" hidden></div>
          ${state.worksBatchMode ? `<span class="work-select-badge" aria-hidden="true"><i class="ph ${isSel ? "ph-check" : "ph-square"}"></i></span>` : ""}
          ${isVid ? `<span class="work-video-pill"><i class="ph ph-film-strip" aria-hidden="true"></i> ${escHtml(durText)}</span>` : (w.batchLabel ? `<span class="work-batch-pill">${escHtml(w.batchLabel)}</span>` : "")}
          ${hasCap ? `<span class="work-caption-pill">已配字</span>` : ""}
        </div>
        <div class="work-card-body">
          <div class="work-card-meta">
            <strong>${escHtml(w.charName)} · ${escHtml(isVid ? (w.item.videoModel || "视频") : w.worldName)}</strong>
            <span>${escHtml(isVid ? (w.item.resolution || w.ratio || w.sess?.ratio || "") : (w.ratio || w.sess?.ratio || ""))} · ${escHtml(w.sess?.title || "")}</span>
          </div>
          <div class="work-card-actions">
            ${isVid ? "" : `<button type="button" class="icon-btn icon-btn-sm" data-work-video="${escHtml(w.id)}" title="${isRerolling ? "该作品正在重抽中，完成后可操作" : "生成视频/动图"}" aria-label="生成视频/动图 ${escHtml(w.charName)}"${isRerolling ? " disabled" : ""}><i class="ph ph-film-strip" aria-hidden="true"></i></button>`}
            <button type="button" class="icon-btn icon-btn-sm${hasCap ? " has-caption" : ""}" data-work-caption="${escHtml(w.id)}" title="${isRerolling ? "该作品正在重抽中，完成后可操作" : "后期配字"}" aria-label="后期配字 ${escHtml(w.charName)}"${isRerolling ? " disabled" : ""}>
              <i class="ph ph-text-t" aria-hidden="true"></i>
            </button>
            <button type="button" class="icon-btn icon-btn-sm${w.item.starred ? " starred" : ""}" data-work-star="${escHtml(w.id)}" title="收藏" aria-label="收藏 ${escHtml(w.charName)}" aria-pressed="${String(!!w.item.starred)}">
              <i class="ph ph-star" aria-hidden="true"></i>
            </button>
            <button type="button" class="icon-btn icon-btn-sm" data-work-reuse="${escHtml(w.id)}" title="同款再创作" aria-label="同款再创作 ${escHtml(w.charName)}">
              <i class="ph ph-sparkle" aria-hidden="true"></i>
            </button>
            <a class="icon-btn icon-btn-sm${dlInfo.href ? "" : " disabled"}" ${dlInfo.href ? `href="${escHtml(dlInfo.href)}" download="${escHtml(dlInfo.filename)}"` : 'aria-disabled="true"'} title="${escHtml(dlInfo.label)}" aria-label="${escHtml(dlInfo.label)} ${escHtml(w.charName)}">
              <i class="ph ph-download-simple" aria-hidden="true"></i>
            </a>
            <button type="button" class="icon-btn icon-btn-sm" data-work-del="${escHtml(w.id)}" title="删除" aria-label="删除 ${escHtml(w.charName)}">
              <i class="ph ph-trash" aria-hidden="true"></i>
            </button>
          </div>
        </div>
      `;
      grid.appendChild(card);
      applyCaptionOverlay(card.querySelector(".caption-overlay"), w.item);
    });

    const handleWorkCardActivate = (wid) => {
      if (state.worksBatchMode) {
        if (state.worksSelectedIds.has(wid)) state.worksSelectedIds.delete(wid);
        else state.worksSelectedIds.add(wid);
        renderWorksView();
      } else {
        openWorkDetail(wid, list.map((x) => x.id));
      }
    };
    $$("[data-work-click]").forEach((el) => {
      el.addEventListener("click", () => handleWorkCardActivate(el.dataset.workClick));
      el.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          handleWorkCardActivate(el.dataset.workClick);
        }
      });
    });
    if (focusedWid && state.worksBatchMode) {
      const targetEl = $$("[data-work-click]").find((el) => el.dataset.workClick === focusedWid);
      targetEl?.focus?.();
    }
    $$("[data-work-video]").forEach((btn) => btn.addEventListener("click", () => openVideoGenDialog(btn.dataset.workVideo)));
    $$("[data-work-caption]").forEach((btn) => btn.addEventListener("click", () => openPostCaptionFor(btn.dataset.workCaption)));
    $$("[data-work-star]").forEach((btn) => btn.addEventListener("click", () => toggleWorkStar(btn.dataset.workStar)));
    $$("[data-work-reuse]").forEach((btn) => btn.addEventListener("click", () => reuseWorkInStudio(btn.dataset.workReuse)));
    $$("[data-work-del]").forEach((btn) => btn.addEventListener("click", () => deleteWorkItem(btn.dataset.workDel)));
  }

