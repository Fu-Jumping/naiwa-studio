"use strict";

  // =========================================================================
  // Version Rail, History, Asset Library, Works Library
  // =========================================================================
  function renderVersionRail() {
    const sess = getActiveSession();
    if (!sess) return;
    $("#version-rail-count").textContent = `版本 ${sess.runs.length}`;
    const rail = $("#version-strip");
    rail.textContent = "";
    const isDraft = Boolean(state.draftVersionSessionId && state.draftVersionSessionId === sess.id && sess.runs.length > 0);
    const queuedRunIds = new Set(queuedJobRunIds.values());

    sess.runs.forEach((r, idx) => {
      const items = r.items || [];
      const hasStar = items.some((it) => it.starred);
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
      const draftIdx = sess.runs.length + 1;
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
  }

  function renderHistory() {
    const list = $("#history-list");
    list.textContent = "";
    sessions.forEach((sess) => {
      const activeRun = sess.runs[sess.activeRunIndex] || sess.runs[0] || { items: [] };
      const fallbackChar = getChar(sess.charIds?.[0] || "naiwa");
      const cover = activeRun.items[0] ? getWorkDisplayUrl(activeRun.items[0]) : safeAssetUrl(fallbackChar.thumb_path);
      const totalImgs = sess.runs.reduce((acc, r) => acc + (r.items?.length || 0), 0);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `history-item${sess.id === state.activeSessionId ? " active" : ""}`;
      btn.dataset.sessionId = sess.id;
      btn.setAttribute("role", "listitem");
      btn.innerHTML = `<img class="history-thumb" src="${escHtml(cover)}" alt="" /><span class="history-title">${escHtml(sess.title)}</span><span class="history-runs">×${totalImgs}</span>`;
      btn.addEventListener("click", () => {
        if (state.activeSessionId && state.activeSessionId !== sess.id && typeof _saveSessionDraftSnapshot === "function") {
          _saveSessionDraftSnapshot(state.activeSessionId);
        }
        state.activeSessionId = sess.id;
        loadSessionIntoState(sess);
        if (typeof saveTabSessionSnapshot === "function") saveTabSessionSnapshot();
        switchView("studio");
      });
      list.appendChild(btn);
    });
  }

  function applyComposerParams(src, { resetOtherMode = false } = {}) {
    if (!src) return;
    const validCharIds = (src.charIds || []).filter((id) => characters.some((c) => c.id === id));
    state.selectedCharIds = validCharIds.length ? [...validCharIds] : [characters[0]?.id || "naiwa"];
    let nextGenMode = src.genMode || (state.selectedCharIds.length >= 2 ? "batch" : "single");
    if (state.selectedCharIds.length < 2 && nextGenMode !== "single") {
      nextGenMode = "single";
    } else if (nextGenMode === "single" && state.selectedCharIds.length > 1) {
      state.selectedCharIds = [state.selectedCharIds[0]];
    }
    state.genMode = nextGenMode;
    state.genCount = src.genCount || 1;
    state.styleMode = src.styleMode || "world";
    state.worldId = src.worldId || "amber_noir_film";
    state.customStyleText = src.customStyleText || "";
    state.styleRefUrl = src.styleRefUrl || "";
    state.styleRefName = src.styleRefName
      ? String(src.styleRefName).trim()
      : (src.styleRefUrl ? (src.styleRefUrl.includes("azure_horizon") ? "晴空微风纯氛围板" : "已上传风格参考图") : "");
    state.creationType = src.creationType === "sticker" ? "sticker" : "scene";
    state.ratio = src.ratio || (state.creationType === "sticker" ? "1:1" : "3:4");
    if (state.creationType === "sticker") {
      state.stickerRatio = state.ratio;
      state.stickerDraftText = src.scene || "";
      if (resetOtherMode) {
        state.sceneRatio = "3:4";
        state.sceneDraftText = "";
      }
    } else {
      state.sceneRatio = state.ratio;
      state.sceneDraftText = src.scene || "";
      if (resetOtherMode) {
        state.stickerRatio = "1:1";
        state.stickerDraftText = "";
      }
    }
    state.scenePresetId = state.creationType === "sticker" ? "free" : (src.scenePresetId || "free");
    state.actionPresetId = src.actionPresetId || "none";
    state.outfitPresetId = src.outfitPresetId || "none";
    $("#scene-input").value = src.scene || "";
    $("#wb-scene-input").value = src.scene || "";
    $("#custom-style-input").value = state.customStyleText;
    $("#wb-custom-style-input").value = state.customStyleText;
    $("#popover-custom-style").value = state.customStyleText;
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
    const run = (sess.runs || [])[sess.activeRunIndex || 0];
    const src = run && run.kind !== "video" && run.params ? { ...sess, ...run.params } : sess;
    // Reset opposite mode draft & isolate autoPostCaption per session (CS-UX-08)
    applyComposerParams(src, { resetOtherMode: true });
    const savedDraft = preserveDraft ? state.draftBySessionId?.get(sess.id) : null;
    const isBlankSess = !sess.runs?.length;
    const shouldRestoreFullDraft = Boolean(
      savedDraft && (isBlankSess || savedDraft.isDraftRun)
    );
    state.multiStageView = "grid";
    state.multiFocusIndex = 0;
    lastMultiStageSig = "";
    if (shouldRestoreFullDraft && typeof _restoreSessionDraftSnapshot === "function") {
      const wantDraftRun = Boolean(savedDraft.isDraftRun && !isBlankSess);
      _restoreSessionDraftSnapshot(sess.id, { restoreDraftRun: wantDraftRun });
      renderHistory();
      return;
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
    const curVal = $("#scene-input")?.value ?? "";
    if (state.creationType === "sticker") {
      state.stickerDraftText = curVal;
      state.stickerRatio = state.ratio || state.stickerRatio || "1:1";
    } else {
      state.sceneDraftText = curVal;
      state.sceneRatio = state.ratio || state.sceneRatio || "3:4";
    }
    state.creationType = normalized;
    if (normalized === "sticker") {
      state.ratio = state.stickerRatio || "1:1";
      state.scenePresetId = "free";
      const nextText = state.stickerDraftText || "";
      if ($("#scene-input")) $("#scene-input").value = nextText;
      if ($("#wb-scene-input")) $("#wb-scene-input").value = nextText;
    } else {
      state.ratio = state.sceneRatio || "3:4";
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
    if (!silent) syncStudioUI();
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
    const freeItem = scenePresets.find((p) => p.id === "free") || scenePresets[0];
    if (state.styleMode !== "world") return freeItem ? [freeItem] : [];
    const matched = scenePresets.filter((p) => p.id !== "free" && p.style_id === state.worldId);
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
    const activePreset = scoped.find((p) => p.id === state.scenePresetId) || scoped[0];
    if (activePreset) {
      const isFree = activePreset.id === "free";
      const idle = isFree ? getIdleSceneDisplay() : null;
      setComposerSlotState("composer-slot-scene", !isFree, isFree ? idle.chip : activePreset.label, "clear-scene-preset-btn");
      $("#wb-scene-preset-label").textContent = isFree ? idle.wb : activePreset.label;
      const iconCls = `ph ${isFree ? idle.icon : activePreset.icon || "ph-pencil-simple"}`;
      $("#chip-scene-icon").className = iconCls;
      $("#wb-preset-icon").className = iconCls;
      $("#wb-scene-preset-trigger").classList.toggle("has-active", !isFree);
    }

    const targets = [
      { el: $("#scene-preset-list"), pop: $("#scene-preset-popover") },
      { el: $("#wb-scene-preset-list"), pop: $("#wb-scene-preset-popover") },
    ];

    targets.forEach(({ el, pop }) => {
      if (!el) return;
      el.textContent = "";
      scoped.forEach((p) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `pop-world-btn${state.scenePresetId === p.id ? " active" : ""}`;
        btn.dataset.presetId = p.id;
        btn.innerHTML = `<span class="pop-preset-icon-box"><i class="ph ${safeIconClass(p.icon, "ph-pencil-simple")}" aria-hidden="true"></i></span><span>${escHtml(p.label)}</span>`;
        btn.addEventListener("click", () => {
          applyScenePreset(p.id);
          pop.hidePopover?.();
        });
        el.appendChild(btn);
      });
      if (!isWorld) {
        const hint = document.createElement("div");
        hint.className = "pop-preset-empty";
        hint.textContent = "当前为自定义或参考图画风，可直接输入任意场景描述；切回风格库即可选用该风格专属场景。";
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
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `pop-world-btn${state.actionPresetId === act.id ? " active" : ""}`;
        btn.dataset.actionId = act.id;
        btn.innerHTML = `<span class="pop-preset-icon-box"><i class="ph ${safeIconClass(act.icon, "ph-user")}" aria-hidden="true"></i></span><span>${escHtml(act.label)}</span>`;
        btn.addEventListener("click", () => {
          applyActionPreset(act.id);
          pop.hidePopover?.();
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
    targets.forEach(({ el, pop }) => {
      if (!el) return;
      el.textContent = "";
      if (noneItem) {
        const noneRow = document.createElement("div");
        noneRow.className = "outfit-none-row";
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `pop-world-btn${state.outfitPresetId === "none" ? " active" : ""}`;
        btn.dataset.outfitId = "none";
        btn.innerHTML = `<span class="pop-preset-icon-box"><i class="ph ${safeIconClass(noneItem.icon, "ph-prohibit")}" aria-hidden="true"></i></span><span>${escHtml(noneItem.label)}</span>`;
        btn.addEventListener("click", () => {
          applyOutfitPreset("none");
          pop.hidePopover?.();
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
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = `pop-world-btn${state.outfitPresetId === item.id ? " active" : ""}`;
          btn.dataset.outfitId = item.id;
          btn.innerHTML = `<span class="pop-preset-icon-box"><i class="ph ${safeIconClass(item.icon, "ph-t-shirt")}" aria-hidden="true"></i></span><span>${escHtml(item.label)}</span>`;
          btn.addEventListener("click", () => {
            applyOutfitPreset(item.id);
            pop.hidePopover?.();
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
    ratioList.textContent = "";
    wbRatioSel.textContent = "";

    aspectRatios.forEach((ar) => {
      const opt = document.createElement("option");
      opt.value = ar;
      opt.textContent = ar;
      wbRatioSel.appendChild(opt);

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "popover-option";
      btn.dataset.ratio = ar;
      btn.textContent = ar;
      btn.addEventListener("click", () => {
        state.ratio = ar;
        if (state.creationType === "sticker") state.stickerRatio = ar;
        else state.sceneRatio = ar;
        syncStudioUI();
      });
      ratioList.appendChild(btn);
    });
  }

  function applyScenePreset(presetId) {
    state.scenePresetId = presetId;
    const scoped = getStyleScopedScenes();
    const preset = scoped.find((p) => p.id === presetId);
    if (preset && preset.text) {
      // Scene presets belong strictly to the selected style & NEVER overwrite chosen Character or Action!
      $("#scene-input").value = preset.text;
      $("#wb-scene-input").value = preset.text;
      if (state.creationType !== "sticker") state.sceneDraftText = preset.text;
    }
    syncStudioUI();
  }

  function applyActionPreset(actionId) {
    state.actionPresetId = actionId || "none";
    syncStudioUI();
  }

  function applyOutfitPreset(outfitId) {
    state.outfitPresetId = outfitId || "none";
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
    popGrid.textContent = "";
    wbGrid.textContent = "";

    characters.forEach((ch) => {
      const selected = state.selectedCharIds.includes(ch.id);

      const thumbSrc = safeAssetUrl(ch.thumb_path);
      const pBtn = document.createElement("button");
      pBtn.type = "button";
      pBtn.className = "pop-char-btn";
      pBtn.setAttribute("aria-pressed", String(selected));
      pBtn.innerHTML = `<img class="chip-thumb" src="${escHtml(thumbSrc)}" alt="" /><span>${escHtml(ch.name)}</span>`;
      pBtn.addEventListener("click", () => toggleChar(ch.id));
      popGrid.appendChild(pBtn);

      const wBtn = document.createElement("button");
      wBtn.type = "button";
      wBtn.className = "wb-char-btn";
      wBtn.setAttribute("aria-pressed", String(selected));
      wBtn.title = ch.name;
      wBtn.innerHTML = `<img src="${escHtml(thumbSrc)}" alt="" /><span>${escHtml(ch.name)}</span>`;
      wBtn.addEventListener("click", () => toggleChar(ch.id));
      wbGrid.appendChild(wBtn);
    });

    const wf = $("#works-char-filter");
    const curVal = wf.value || "all";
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
    wf.value = characters.some((c) => c.id === curVal) ? curVal : "all";
  }

  function renderWorldSelectors() {
    const popList = $("#popover-world-list");
    const wbGrid = $("#wb-world-grid");
    popList.textContent = "";
    wbGrid.textContent = "";

    styleWorlds.forEach((w) => {
      const active = state.styleMode === "world" && state.worldId === w.id;
      const boardSrc = safeAssetUrl(w.board_path);
      const pBtn = document.createElement("button");
      pBtn.type = "button";
      pBtn.className = `pop-world-btn${active ? " active" : ""}`;
      pBtn.dataset.worldId = w.id;
      pBtn.innerHTML = `<img class="pop-world-thumb" src="${escHtml(boardSrc)}" alt="" /><span>${escHtml(w.name)}</span>`;
      pBtn.addEventListener("click", () => {
        state.styleMode = "world";
        state.worldId = w.id;
        syncStudioUI();
        $("#style-popover").hidePopover?.();
      });
      popList.appendChild(pBtn);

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
    });
  }

  function openSheetLightboxForChar(charId) {
    const ch = getChar(charId);
    state.inspectSheetCharId = ch.id;
    state.inspectStyleId = null;
    $("#sheet-dialog-title").textContent = `${ch.name} · 三视图`;
    $("#sheet-dialog-img").src = safeAssetUrl(ch.sheet_path);
    openDialogModal($("#sheet-dialog"));
  }

  function openStyleLightbox(styleId) {
    const w = getWorld(styleId);
    state.inspectSheetCharId = null;
    state.inspectStyleId = w.id;
    $("#sheet-dialog-title").textContent = `${w.name} · 原创风格参考板`;
    $("#sheet-dialog-img").src = safeAssetUrl(w.board_path);
    openDialogModal($("#sheet-dialog"));
  }

  function renderAssetsView() {
    const charGrid = $("#characters-grid");
    charGrid.textContent = "";
    characters.forEach((ch) => {
      const card = document.createElement("article");
      card.className = "char-card";
      const delBtnHtml = ch.is_custom
        ? `<button type="button" class="icon-btn icon-btn-sm" data-del-custom-char="${escHtml(ch.id)}" title="删除自创角色" aria-label="删除 ${escHtml(ch.name)}"><i class="ph ph-trash" aria-hidden="true"></i></button>`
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
        if (btn.disabled) return;
        const cid = btn.dataset.delCustomChar;
        const ch = getChar(cid);
        if (!window.confirm(`确定要删除自创角色“${ch.name}”吗？`)) return;
        btn.disabled = true;
        try {
          await apiJson(`/api/custom-characters/${encodeURIComponent(cid)}`, { method: "DELETE" });
          characters = characters.filter((c) => c.id !== cid);
          state.selectedCharIds = state.selectedCharIds.filter((id) => id !== cid);
          if (!state.selectedCharIds.length && characters.length) state.selectedCharIds = [characters[0].id];
          if (state.selectedCharIds.length < 2 && state.genMode !== "single") state.genMode = "single";
          if (state.worksCharFilter === cid) state.worksCharFilter = "all";
          lastWorksRenderSig = "";
          renderAssetsView();
          renderCharacterSelectors();
          renderHistory();
          syncStudioUI();
          showToast(`已删除自创角色“${ch.name}”`);
        } catch (err) {
          btn.disabled = false;
          showToast(err.message);
        }
      });
    });

    $$("[data-use-char]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.genMode = "single";
        state.selectedCharIds = [btn.dataset.useChar];
        renderCharacterSelectors();
        syncStudioUI();
        switchView("studio");
      });
    });

    const worldGrid = $("#worlds-grid");
    worldGrid.textContent = "";
    const filteredWorlds =
      state.styleCatFilter === "all" ? styleWorlds : styleWorlds.filter((w) => w.category === state.styleCatFilter);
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
        if (state.creationType === "sticker") {
          switchCreationType("scene", { silent: true });
        }
        state.styleMode = "world";
        state.worldId = btn.dataset.applyWorld;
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

    if (state.worksSearch.trim()) {
      const q = state.worksSearch.trim().toLowerCase();
      list = list.filter((w) => {
        const extraTxt = (w.item.captionConfig?.extraLayers || []).map((l) => l.text || "").join(" ");
        const subTxt = w.item.captionConfig?.subText || "";
        return `${w.sess.title} ${w.scene || ""} ${w.customStyleText || ""} ${w.item.captionText || ""} ${subTxt} ${extraTxt} ${w.charName} ${w.worldName} ${w.item.videoModel || ""}`
          .toLowerCase()
          .includes(q);
      });
    }
    list.sort((a, b) => (state.worksSort === "newest" ? b.createdAt - a.createdAt : a.createdAt - b.createdAt));
    return list;
  }

  function renderWorksView() {
    const list = getFilteredWorks();
    // Prune hidden/deleted IDs from selection so batch delete can NEVER delete invisible works!
    const visibleIds = new Set(list.map((w) => w.id));
    for (const wid of [...state.worksSelectedIds]) {
      if (!visibleIds.has(wid)) state.worksSelectedIds.delete(wid);
    }

    $("#works-batch-toggle-btn").classList.toggle("active", state.worksBatchMode);
    $("#works-batch-bar").hidden = !state.worksBatchMode;
    $("#works-selected-count").textContent = `已选 ${state.worksSelectedIds.size} 张`;

    const selectedWorks = list.filter((w) => state.worksSelectedIds.has(w.id));
    const allSelStarred = selectedWorks.length > 0 && selectedWorks.every((w) => w.item.starred);
    const batchStarLabel = $("#works-batch-star-btn span");
    if (batchStarLabel) batchStarLabel.textContent = allSelStarred ? "取消收藏" : "批量收藏";
    $("#works-batch-star-btn").classList.toggle("starred", allSelStarred);

    // CS-UX-15: Skip full works grid DOM rebuild when nothing visible changed during background polling
    const worksSig = JSON.stringify({
      scope: state.worksScope,
      type: state.worksTypeFilter,
      char: state.worksCharFilter,
      sort: state.worksSort,
      q: state.worksSearch,
      batch: state.worksBatchMode,
      canReveal: Boolean(desktopCapabilities.canRevealWork),
      namingPreset: storageInfo?.namingPreset || "",
      customTpl: storageInfo?.customNamingTemplate || "",
      sel: [...state.worksSelectedIds].sort(),
      items: list.map((w) => [w.id, getWorkDisplayUrl(w.item), !!w.item.starred, getWorkCaptionActive(w.item), w.item.gif || "", w.item.captionedVideo || "", w.item.video || "", w.charName, w.worldName, w.creationType, w.ratio]),
    });
    if (worksSig === lastWorksRenderSig) return;
    lastWorksRenderSig = worksSig;

    const grid = $("#works-grid");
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
      const dlInfo = getWorkDownloadInfo(w.item);
      const isSticker = w.creationType === "sticker";
      const durNum = Number(w.item.durationSec);
      const durText = isVid ? (durNum > 0 ? `${durNum}s` : "视频") : "";
      const card = document.createElement("article");
      card.className = `work-card${isSel ? " selected" : ""}`;
      card.innerHTML = `
        <div class="work-card-media${hasCap ? " has-caption" : ""}${isSticker ? " is-sticker" : ""}" data-work-click="${escHtml(w.id)}" role="button" tabindex="0" aria-label="${state.worksBatchMode ? (isSel ? "取消勾选 " : "勾选 ") : "查看详情 "}${escHtml(w.charName)}">
          <img src="${escHtml(dispUrl)}" alt="${escHtml(w.sess.title)}" loading="lazy" />
          <div class="caption-overlay" data-work-cap="${escHtml(w.id)}" data-skip-if-rendered="true" hidden></div>
          ${state.worksBatchMode ? `<span class="work-select-badge" aria-hidden="true"><i class="ph ${isSel ? "ph-check" : "ph-square"}"></i></span>` : ""}
          ${isVid ? `<span class="work-video-pill"><i class="ph ph-film-strip" aria-hidden="true"></i> ${escHtml(durText)}</span>` : (w.batchLabel ? `<span class="work-batch-pill">${escHtml(w.batchLabel)}</span>` : "")}
          ${hasCap ? `<span class="work-caption-pill">已配字</span>` : ""}
        </div>
        <div class="work-card-body">
          <div class="work-card-meta">
            <strong>${escHtml(w.charName)} · ${escHtml(isVid ? (w.item.videoModel || "视频") : w.worldName)}</strong>
            <span>${escHtml(isVid ? (w.item.resolution || w.ratio || w.sess.ratio) : (w.ratio || w.sess.ratio))} · ${escHtml(w.sess.title)}</span>
          </div>
          <div class="work-card-actions">
            ${isVid ? "" : `<button type="button" class="icon-btn icon-btn-sm" data-work-video="${escHtml(w.id)}" title="生成视频/动图" aria-label="生成视频/动图"><i class="ph ph-film-strip" aria-hidden="true"></i></button>`}
            <button type="button" class="icon-btn icon-btn-sm${hasCap ? " has-caption" : ""}" data-work-caption="${escHtml(w.id)}" title="后期配字" aria-label="后期配字">
              <i class="ph ph-text-t" aria-hidden="true"></i>
            </button>
            <button type="button" class="icon-btn icon-btn-sm${w.item.starred ? " starred" : ""}" data-work-star="${escHtml(w.id)}" title="收藏" aria-label="收藏">
              <i class="ph ph-star" aria-hidden="true"></i>
            </button>
            <button type="button" class="icon-btn icon-btn-sm" data-work-reuse="${escHtml(w.id)}" title="同款再创作" aria-label="同款再创作">
              <i class="ph ph-sparkle" aria-hidden="true"></i>
            </button>
            ${desktopCapabilities.canRevealWork ? `<button type="button" class="icon-btn icon-btn-sm" data-work-reveal="${escHtml(w.id)}" title="在文件夹中显示" aria-label="在文件夹中显示"><svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 4.5A1.5 1.5 0 0 1 3.5 3h3l1.3 1.5h4.7A1.5 1.5 0 0 1 14 6v5.5a1.5 1.5 0 0 1-1.5 1.5h-9A1.5 1.5 0 0 1 2 11.5v-7Z"/><path d="M6.5 9.5 10 6m0 0H7.5M10 6v2.5"/></svg></button>` : ""}
            <a class="icon-btn icon-btn-sm${dlInfo.href ? "" : " disabled"}" ${dlInfo.href ? `href="${escHtml(dlInfo.href)}" download="${escHtml(dlInfo.filename)}" data-work-download="${escHtml(w.id)}"` : 'aria-disabled="true"'} title="${escHtml(dlInfo.label)}" aria-label="${escHtml(dlInfo.label)}">
              <i class="ph ph-download-simple" aria-hidden="true"></i>
            </a>
            <button type="button" class="icon-btn icon-btn-sm" data-work-del="${escHtml(w.id)}" title="删除" aria-label="删除">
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
    $$("[data-work-video]").forEach((btn) => btn.addEventListener("click", () => openVideoGenDialog(btn.dataset.workVideo)));
    $$("[data-work-caption]").forEach((btn) => btn.addEventListener("click", () => openPostCaptionFor(btn.dataset.workCaption)));
    $$("[data-work-star]").forEach((btn) => btn.addEventListener("click", () => toggleWorkStar(btn.dataset.workStar)));
    $$("[data-work-reuse]").forEach((btn) => btn.addEventListener("click", () => reuseWorkInStudio(btn.dataset.workReuse)));
    $$("[data-work-reveal]").forEach((btn) => btn.addEventListener("click", () => {
      if (typeof revealWorkInFolder === "function") revealWorkInFolder(btn.dataset.workReveal, false);
    }));
    $$("[data-work-download]").forEach((a) => a.addEventListener("click", (e) => {
      if (typeof saveWorkNativeOrFallback === "function") saveWorkNativeOrFallback(a.dataset.workDownload, false, e);
    }));
    $$("[data-work-del]").forEach((btn) => btn.addEventListener("click", () => deleteWorkItem(btn.dataset.workDel)));
  }

