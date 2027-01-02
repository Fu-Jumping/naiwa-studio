"use strict";

  // =========================================================================
  // Post-Caption Workshop (True Pillow Preview, Multi-Layer Drag & Batch)
  // =========================================================================
  function syncAutoCaptionUI() {
    const apc = state.autoPostCaption && typeof state.autoPostCaption === "object"
      ? state.autoPostCaption
      : { style: "none", text: "", subText: "" };
    const normStyle = normalizeCaptionStyleId(apc.style);
    const apcText = String(apc.text || "");
    const apcSub = String(apc.subText || "");
    const meta = getCaptionStyleMeta(normStyle);
    const active = normStyle !== "none";
    const trig = $("#auto-caption-trigger");
    const lbl = $("#auto-caption-label");
    const clr = $("#clear-auto-cap-slot-btn");
    if (trig) trig.classList.toggle("has-active", active);
    if (lbl) lbl.textContent = active ? meta.label : "自动配字";
    if (clr) clr.hidden = !active;

    $$("[data-auto-cap-style]").forEach((btn) => {
      const isAct = btn.dataset.autoCapStyle === normStyle;
      btn.classList.toggle("active", isAct);
      btn.setAttribute("aria-pressed", String(isAct));
    });
    const popTxt = $("#auto-cap-text-input");
    if (popTxt) {
      if (popTxt.value !== apcText) popTxt.value = apcText;
      popTxt.placeholder = meta.sampleText ? `如：${meta.sampleText}` : "输入生成后自动叠加的配字…";
    }
    const popSub = $("#auto-cap-sub-input");
    if (popSub && popSub.value !== apcSub) popSub.value = apcSub;
    const popSubWrap = $("#auto-cap-sub-wrap");
    if (popSubWrap) {
      popSubWrap.hidden = !meta.supportsSubText;
      if (popSub) {
        popSub.placeholder = meta.sampleSubText ? `如：${meta.sampleSubText}` : (meta.subPlaceholder || "副文案 / 下半句反转");
      }
    }

    const wbSel = $("#wb-auto-cap-style");
    if (wbSel && wbSel.value !== normStyle) wbSel.value = normStyle;
    const wbFields = $("#wb-auto-cap-fields");
    if (wbFields) wbFields.hidden = normStyle === "none";
    const wbTxt = $("#wb-auto-cap-text");
    if (wbTxt) {
      if (wbTxt.value !== apcText) wbTxt.value = apcText;
      wbTxt.placeholder = meta.sampleText ? `如：${meta.sampleText}` : "输入成图后自动叠加的文字…";
    }
    const wbSubWrap = $("#wb-auto-cap-sub-wrap");
    const wbSub = $("#wb-auto-cap-sub");
    if (wbSubWrap) wbSubWrap.hidden = !meta.supportsSubText;
    if (wbSub) {
      if (wbSub.value !== apcSub) wbSub.value = apcSub;
      wbSub.placeholder = meta.sampleSubText ? `如：${meta.sampleSubText}` : (meta.subPlaceholder || "副文案 / 下半句反转");
    }
  }

  function _toFiniteCaptionNum(val, fallback) {
    if (typeof _finiteOr === "function") return _finiteOr(val, fallback);
    if (val === null || val === undefined || typeof val === "boolean") return fallback;
    if (typeof val === "string" && val.trim() === "") return fallback;
    const n = Number(val);
    return Number.isFinite(n) ? n : fallback;
  }

  function _assignSafeCaptionProps(target, src) {
    if (typeof assignSafeProps === "function") return assignSafeProps(target, src);
    if (!target || typeof target !== "object" || !src || typeof src !== "object") return target;
    for (const [k, v] of Object.entries(src)) {
      if (k === "__proto__" || k === "constructor" || k === "prototype") continue;
      target[k] = v;
    }
    return target;
  }

  function getLivePostCapBatchIds() {
    return Array.isArray(state.postCapBatchIds)
      ? [...new Set(state.postCapBatchIds.filter((id) => Boolean(findWorkById(id))))]
      : [];
  }

  function getActiveCaptionLayer() {
    const draft = state.postCapDraft;
    if (!draft) return null;
    const extras = Array.isArray(draft.extraLayers) ? draft.extraLayers : [];
    const maxIdx = extras.length;
    if (!Number.isInteger(state.postCapActiveLayerIndex) || state.postCapActiveLayerIndex < 0) {
      state.postCapActiveLayerIndex = 0;
    } else if (state.postCapActiveLayerIndex > maxIdx) {
      state.postCapActiveLayerIndex = maxIdx;
    }
    if (state.postCapActiveLayerIndex === 0) return draft;
    const extra = extras[state.postCapActiveLayerIndex - 1];
    if (!extra || typeof extra !== "object") {
      state.postCapActiveLayerIndex = 0;
      return draft;
    }
    return extra;
  }

  function cancelCaptionPreview() {
    clearTimeout(postCapPreviewTimer);
    postCapPreviewTimer = null;
    clearTimeout(postCapLoadingTimer);
    postCapLoadingTimer = null;
    if (postCapPreviewAbort) {
      try { postCapPreviewAbort.abort(); } catch (_) {}
      postCapPreviewAbort = null;
    }
    postCapPreviewSeq += 1;
    const loader = $("#post-caption-loading");
    if (loader) loader.hidden = true;
  }

  function buildSmartCaptionPhrases(work) {
    const pool = [];
    const worldId = String(work?.sess?.worldId || "");
    const actionId = String(work?.sess?.actionPresetId || "");
    const outfitId = String(work?.sess?.outfitPresetId || "");
    const sceneTxt = String(work?.sess?.scene || "");
    const isMultiChar = Array.isArray(work?.item?.charIds) && work.item.charIds.length >= 2;
    const activeLayer = getActiveCaptionLayer() || state.postCapDraft;
    const activeStyle = activeLayer?.style || state.postCapDraft?.style || "none";
    const phrases = (typeof CAPTION_PHRASES === "object" && CAPTION_PHRASES) ? CAPTION_PHRASES : {};
    if (activeStyle === "burst") pool.push(...(phrases.burst || []));
    if (/shuimo|ink|dunhuang|ukiyo|gothic/.test(worldId)) pool.push(...(phrases.cinema || []));
    if (/雨|夜|灯|街|光|窗|雾|夕/.test(sceneTxt)) pool.push(...(phrases.cinema || []));
    if (/喝|吃|茶|咖啡|饮|饭|面|甜|饼/.test(sceneTxt) || /hot_drink|milk_tea|ramen_bowl/.test(outfitId)) pool.push(...(phrases.food || []));
    if (/墨镜|cool|叉腰|hips/.test(`${actionId} ${outfitId}`)) pool.push("稳住，其实我也慌", "没空忧伤。", "话放这儿了", "表面风平浪静｜其实很得意");
    if (isMultiChar || activeStyle === "bubble" || activeStyle === "burst") pool.push(...(phrases.social || []));
    pool.push(
      ...(phrases.mood || []),
      ...(phrases.work || []),
      ...(phrases.cinema || []),
      ...(phrases.food || []),
      ...(phrases.social || []),
      ...(phrases.burst || [])
    );
    return [...new Set(pool)];
  }

  let isDraggingCaptionBox = false;
  let pendingPreviewAfterDrag = null;
  let activeDragWindowCleanup = null;
  let lastPrimaryWasNone = true;

  function _clearCaptionDragListeners() {
    if (typeof activeDragWindowCleanup === "function") {
      const fn = activeDragWindowCleanup;
      activeDragWindowCleanup = null;
      fn();
    }
  }

  function _resetCaptionDragState() {
    isDraggingCaptionBox = false;
    pendingPreviewAfterDrag = null;
    _clearCaptionDragListeners();
  }

  function _setApplyingCaption(val) {
    isApplyingCaption = Boolean(val);
    state.isApplyingCaption = Boolean(val);
  }

  function _setCaptionEditingLocked(locked) {
    const isLocked = Boolean(locked);
    if (isLocked) {
      closeCaptionFlyouts();
      _resetCaptionDragState();
    }
    const stageCol = $("#post-caption-dialog .caption-stage-col");
    const ctrlCol = $("#post-caption-dialog .caption-controls-col");
    if (stageCol) stageCol.inert = isLocked;
    if (ctrlCol) ctrlCol.inert = isLocked;
    const origBtn = $("#toggle-caption-orig-btn");
    if (origBtn) origBtn.disabled = isLocked;
    const batchSwitch = $("#post-caption-apply-all-switch");
    if (batchSwitch) batchSwitch.disabled = isLocked;
  }

  function resetCaptionPendingDrop({ restoreComposite = true } = {}) {
    const hadPending = postCapPendingDrop;
    postCapPendingDrop = false;
    postCapPendingDropMap.clear();
    const spWrap = $("#post-caption-sprites");
    if (spWrap) {
      spWrap.querySelectorAll(".caption-layer-sprite").forEach((el) => { el.style.transform = ""; });
      spWrap.hidden = true;
    }
    if (hadPending && restoreComposite && postCapPreviewData?.dataUrl) {
      const imgEl = $("#post-caption-img");
      if (imgEl && imgEl.src !== postCapPreviewData.dataUrl) {
        imgEl.src = postCapPreviewData.dataUrl;
      }
    }
  }

  function syncCaptionBatchUI({ preserveError = false } = {}) {
    const w = findWorkById(state.postCapTargetId);
    const batchIds = getLivePostCapBatchIds();
    const showBatch = batchIds.length >= 2;
    if (!showBatch) state.postCapApplyAll = false;
    const batchWrap = $("#post-caption-batch-wrap");
    const batchSwitch = $("#post-caption-apply-all-switch");
    const batchLabel = $("#post-caption-apply-all-label");
    if (batchWrap) batchWrap.hidden = !showBatch;
    if (batchSwitch) batchSwitch.checked = Boolean(showBatch && state.postCapApplyAll);
    if (batchLabel) {
      batchLabel.textContent = showBatch
        ? (state.postCapBatchContext === "group"
          ? `同步应用到本组 ${batchIds.length} 张`
          : `同步应用到已选 ${batchIds.length} 张`)
        : "";
    }
    const batchActive = Boolean(state.postCapApplyAll && showBatch);
    const vidBatchCount = batchActive
      ? batchIds.filter((id) => isVideoWork(findWorkById(id)?.item)).length
      : 0;
    const applySpan = $("#apply-post-caption-btn span") || $("#apply-post-caption-btn");
    if (applySpan && !isApplyingCaption && !state.isApplyingCaption) {
      if (batchActive) {
        applySpan.textContent = vidBatchCount > 0 ? "批量应用配字" : "批量应用到图片";
      } else {
        applySpan.textContent = isVideoWork(w?.item) ? "应用到视频" : "应用到图片";
      }
    }
    const clearSpan = $("#clear-post-caption-btn span") || $("#clear-post-caption-btn");
    if (clearSpan && !isApplyingCaption && !state.isApplyingCaption) {
      clearSpan.textContent = batchActive ? "批量恢复无字" : "恢复无字";
    }
    const inlineErr = $("#caption-inline-error");
    if (preserveError && inlineErr && !inlineErr.hidden) {
      return;
    }
    if (batchActive && vidBatchCount > 0) {
      const msg = environment?.ffmpeg_found
        ? `当前批次包含 ${vidBatchCount} 个视频（需本机 FFmpeg 逐条重编码，耗时较久；若某视频失败将提示具体原因）`
        : `当前批次包含 ${vidBatchCount} 个视频，但本机尚未安装 FFmpeg，应用视频配字会失败，请先去设置安装 FFmpeg`;
      setInlineModalError("caption-inline-error", msg);
    } else if (inlineErr && !inlineErr.hidden && String(inlineErr.textContent || "").includes("当前批次包含")) {
      clearInlineModalError("caption-inline-error");
    }
  }

  function renderCaptionLayerBar() {
    const bar = $("#post-caption-layers-bar");
    const draft = state.postCapDraft;
    if (!bar || !draft) return;
    if (!Array.isArray(draft.extraLayers)) draft.extraLayers = [];
    const activeEl = document.activeElement;
    const focusedInBar = Boolean(activeEl && bar.contains(activeEl));
    const prevLayerTabIdx = focusedInBar && activeEl.dataset?.layerTabIdx !== undefined
      ? activeEl.dataset.layerTabIdx
      : null;
    const prevBarBtnId = focusedInBar ? (activeEl.id || "") : "";
    bar.textContent = "";

    const primaryMeta = draft.style === "none" ? { icon: "ph-text-t" } : getCaptionStyleMeta(draft.style);
    const primaryLabel = Array.from(String(draft.text || "").trim()).slice(0, 6).join("") || "文字 1";
    const primaryBtn = document.createElement("button");
    primaryBtn.type = "button";
    primaryBtn.dataset.layerTabIdx = "0";
    primaryBtn.className = `caption-layer-pill${state.postCapActiveLayerIndex === 0 ? " active" : ""}`;
    primaryBtn.setAttribute("role", "tab");
    primaryBtn.setAttribute("aria-selected", String(state.postCapActiveLayerIndex === 0));
    primaryBtn.innerHTML = `<i class="ph ${safeIconClass(primaryMeta.icon, "ph-text-t")}" aria-hidden="true"></i><span>${escHtml(primaryLabel)}</span>`;
    primaryBtn.addEventListener("click", () => {
      _resetCaptionDragState();
      state.postCapActiveLayerIndex = 0;
      state.postCapSelection = null;
      syncPostCaptionModal(false);
    });
    bar.appendChild(primaryBtn);

    draft.extraLayers.forEach((layer, idx) => {
      if (!layer || typeof layer !== "object") return;
      const layerIdx = idx + 1;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.dataset.layerTabIdx = String(layerIdx);
      btn.className = `caption-layer-pill${state.postCapActiveLayerIndex === layerIdx ? " active" : ""}`;
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", String(state.postCapActiveLayerIndex === layerIdx));
      const meta = getCaptionStyleMeta(layer.style);
      const shortTxt = Array.from(String(layer.text || "").trim()).slice(0, 6).join("") || `文字 ${layerIdx + 1}`;
      btn.innerHTML = `<i class="ph ${safeIconClass(meta.icon, "ph-text-t")}" aria-hidden="true"></i><span>${escHtml(shortTxt)}</span>`;
      btn.addEventListener("click", () => {
        _resetCaptionDragState();
        state.postCapActiveLayerIndex = layerIdx;
        state.postCapSelection = null;
        syncPostCaptionModal(false);
      });
      bar.appendChild(btn);
    });

    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.id = "add-caption-layer-btn";
    addBtn.className = "caption-layer-pill add-layer-btn";
    addBtn.disabled = draft.extraLayers.length >= 4;
    addBtn.innerHTML = `<i class="ph ph-plus" aria-hidden="true"></i><span>添加文字</span>`;
    addBtn.addEventListener("click", () => {
      _resetCaptionDragState();
      const d = state.postCapDraft;
      if (!d) return;
      if (!Array.isArray(d.extraLayers)) d.extraLayers = [];
      if (d.style === "none" && d.extraLayers.length === 0) {
        const defs = createDefaultLayerProps("topstroke");
        d.style = "topstroke";
        d.fontFamily = defs.fontFamily;
        d.fontBold = false;
        d.fontScale = 1.0;
        d.posX = 0.5;
        d.posY = 0.04;
        d.align = "center";
        d.textColor = "";
        d.accentColor = "";
        d.bgOpacity = defs.bgOpacity;
        d.strokeScale = defs.strokeScale;
        d.textDir = "horizontal";
        d.text = "";
        d.subText = "";
        d.textSpans = [];
        d.subTextSpans = [];
        state.postCapSelection = null;
        state.postCapActiveLayerIndex = 0;
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
        announceCaption("已添加文字 1");
        return;
      }
      if (d.extraLayers.length >= 4) return;
      const occupied = [];
      if (d.style !== "none") occupied.push([_toFiniteCaptionNum(d.posX, 0.5), _toFiniteCaptionNum(d.posY, 0.5)]);
      d.extraLayers.forEach((l) => {
        if (l && typeof l === "object") {
          occupied.push([_toFiniteCaptionNum(l.posX, 0.5), _toFiniteCaptionNum(l.posY, 0.5)]);
        }
      });
      let spot = EXTRA_LAYER_SPOTS[d.extraLayers.length % EXTRA_LAYER_SPOTS.length];
      if (occupied.length > 0) {
        let bestScore = -1;
        EXTRA_LAYER_SPOTS.forEach((cand) => {
          const minDist = Math.min(
            ...occupied.map(([ox, oy]) => Math.hypot((cand.posX - ox) * 0.85, (cand.posY - oy) * 1.25))
          );
          if (minDist > bestScore + 0.001) {
            bestScore = minDist;
            spot = cand;
          }
        });
      }
      const nextStyle = d.style === "bubble" ? "bubble" : (d.style === "burst" ? "burst" : "topstroke");
      const defaults = createDefaultLayerProps(nextStyle);
      const newLayer = {
        id: `layer-${Date.now()}-${Math.floor(Math.random() * 1000)}`,
        style: nextStyle,
        text: "",
        fontFamily: defaults.fontFamily,
        fontBold: false,
        fontScale: 0.95,
        align: "center",
        posX: spot.posX,
        posY: spot.posY,
        textColor: "",
        accentColor: "",
        bgOpacity: defaults.bgOpacity,
        strokeScale: defaults.strokeScale,
        textDir: "horizontal",
        tailDir: spot.tailDir,
        textSpans: [],
      };
      d.extraLayers.push(newLayer);
      state.postCapActiveLayerIndex = d.extraLayers.length;
      state.postCapSelection = null;
      state.postCapShowOrig = false;
      syncPostCaptionModal(true, 0);
      announceCaption(`已添加文字 ${state.postCapActiveLayerIndex + 1}`);
    });
    bar.appendChild(addBtn);

    if (draft.extraLayers.length >= 1) {
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.id = "del-caption-layer-btn";
      delBtn.className = "caption-layer-pill del-layer-btn";
      const delNum = state.postCapActiveLayerIndex + 1;
      delBtn.setAttribute("aria-label", `删除文字 ${delNum}`);
      delBtn.title = `删除文字 ${delNum}`;
      delBtn.innerHTML = `<i class="ph ph-trash" aria-hidden="true"></i><span>删除</span>`;
      delBtn.addEventListener("click", () => {
        _resetCaptionDragState();
        const d = state.postCapDraft;
        if (!d || !Array.isArray(d.extraLayers) || d.extraLayers.length < 1) return;
        const clearSpritesDom = () => {
          const spWrap = $("#post-caption-sprites");
          if (spWrap) { spWrap.hidden = true; spWrap.textContent = ""; }
        };
        if (state.postCapActiveLayerIndex === 0) {
          const promoted = d.extraLayers.shift();
          const normPromStyle = normalizeCaptionStyleId(promoted?.style);
          const promStyle = isOverlayCaptionStyle(normPromStyle) ? normPromStyle : "none";
          const promDefs = createDefaultLayerProps(promStyle);
          d.style = promStyle;
          d.text = String(promoted?.text || "");
          d.subText = "";
          d.fontFamily = VALID_FONT_IDS.has(promoted?.fontFamily) ? promoted.fontFamily : promDefs.fontFamily;
          d.fontBold = Boolean(promoted?.fontBold);
          d.fontScale = Math.max(0.5, Math.min(2.0, _toFiniteCaptionNum(promoted?.fontScale, promDefs.fontScale)));
          d.align = ["left", "center", "right"].includes(promoted?.align) ? promoted.align : promDefs.align;
          d.posX = Math.max(0, Math.min(1, _toFiniteCaptionNum(promoted?.posX, promDefs.posX)));
          d.posY = Math.max(0, Math.min(1, _toFiniteCaptionNum(promoted?.posY, promDefs.posY)));
          d.textColor = /^#[0-9a-fA-F]{6}$/.test(String(promoted?.textColor || "")) ? String(promoted.textColor).toUpperCase() : "";
          d.accentColor = /^#[0-9a-fA-F]{6}$/.test(String(promoted?.accentColor || "")) ? String(promoted.accentColor).toUpperCase() : "";
          d.bgOpacity = Math.max(0, Math.min(1, _toFiniteCaptionNum(promoted?.bgOpacity, promDefs.bgOpacity)));
          d.strokeScale = Math.max(0, Math.min(2.5, _toFiniteCaptionNum(promoted?.strokeScale, promDefs.strokeScale)));
          d.textDir = promoted?.textDir === "vertical" ? "vertical" : "horizontal";
          d.frameMode = "append";
          d.tailDir = ["down-left", "down-right", "up-left", "up-right", "none"].includes(promoted?.tailDir) ? promoted.tailDir : "down-left";
          d.textSpans = Array.isArray(promoted?.textSpans) ? promoted.textSpans.map((sp) => ({ ...sp })) : [];
          d.subTextSpans = [];
          postCapPreviewData = null;
          state.postCapPreviewBoxes = [];
          renderCaptionHitboxes([]);
          resetCaptionPendingDrop();
          clearSpritesDom();
          state.postCapActiveLayerIndex = 0;
          state.postCapSelection = null;
          announceCaption("已删除文字 1");
        } else {
          const rmIdx = Math.min(d.extraLayers.length - 1, state.postCapActiveLayerIndex - 1);
          d.extraLayers.splice(rmIdx, 1);
          postCapPreviewData = null;
          state.postCapPreviewBoxes = [];
          renderCaptionHitboxes([]);
          resetCaptionPendingDrop();
          clearSpritesDom();
          state.postCapActiveLayerIndex = Math.max(0, rmIdx);
          state.postCapSelection = null;
          announceCaption(`已删除文字 ${rmIdx + 2}`);
        }
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
      });
      bar.appendChild(delBtn);
    }

    if (focusedInBar && $("#post-caption-dialog")?.open) {
      let refocusBtn = null;
      if (prevLayerTabIdx !== null) {
        refocusBtn = bar.querySelector(`[data-layer-tab-idx="${prevLayerTabIdx}"]`);
      } else if (prevBarBtnId) {
        const sameBtn = bar.querySelector(`#${prevBarBtnId}`);
        if (sameBtn && !sameBtn.disabled) refocusBtn = sameBtn;
      }
      if (!refocusBtn) {
        refocusBtn = bar.querySelector(`[data-layer-tab-idx="${state.postCapActiveLayerIndex}"]`) || bar.querySelector("button:not([disabled])");
      }
      if (refocusBtn) {
        try { refocusBtn.focus({ preventScroll: true }); } catch (_) {}
      }
    }
  }

  function closeCaptionFlyouts() {
    ["#caption-inspire-popover", "#text-color-popover", "#accent-color-popover"].forEach((sel) => {
      const pop = $(sel);
      if (pop && pop.matches(":popover-open")) {
        try { pop.hidePopover?.(); } catch (_) {}
      }
    });
  }

  function syncCustomColorPanelUI(channel, hexColor) {
    const rawHex = String(hexColor || "#FFFFFF").trim().toUpperCase();
    const cleanHex = /^#[0-9A-F]{6}$/.test(rawHex) ? rawHex : "#FFFFFF";
    const hsv = customHsvState[channel] || hexToHsv(cleanHex);
    const pad = $(`#${channel}-color-sv-pad`);
    const thumb = $(`#${channel}-color-sv-thumb`);
    const hue = $(`#${channel}-color-hue-range`);
    const hexInput = $(`#${channel}-color-hex-input`);
    const hexSwatch = $(`#${channel}-color-hex-swatch`);
    const pureHueHex = hsvToHex(hsv.h, 1, 1);
    if (pad) {
      pad.style.backgroundColor = pureHueHex;
      pad.setAttribute("aria-valuemin", "0");
      pad.setAttribute("aria-valuemax", "100");
      pad.setAttribute("aria-valuenow", String(Math.round(hsv.s * 100)));
      pad.setAttribute(
        "aria-valuetext",
        `${cleanHex}，色相 ${Math.round(hsv.h)}°，饱和度 ${Math.round(hsv.s * 100)}%，明度 ${Math.round(hsv.v * 100)}%`
      );
    }
    if (thumb) {
      thumb.style.left = `${(hsv.s * 100).toFixed(2)}%`;
      thumb.style.top = `${((1 - hsv.v) * 100).toFixed(2)}%`;
      thumb.style.backgroundColor = cleanHex;
    }
    if (hue && document.activeElement !== hue) hue.value = String(Math.round(hsv.h));
    if (hexSwatch) hexSwatch.style.background = cleanHex;
    if (hexInput && document.activeElement !== hexInput) {
      hexInput.removeAttribute("aria-invalid");
      hexInput.value = cleanHex;
    }
  }

  function renderCaptionColorGrid({
    channel,
    popoverId,
    gridId,
    customToggleId,
    customSwatchId,
    customHexId,
    previewChipId,
    valueLabelId,
    displayValueText,
    previewChipHex,
    presets,
    selectedHex,
    defaultHex,
    defaultLabelText,
    onPick,
  }) {
    const grid = $(gridId);
    const customToggle = $(customToggleId);
    const customSwatch = $(customSwatchId);
    const customHex = $(customHexId);
    const previewChip = $(previewChipId);
    const valueLabel = $(valueLabelId);
    if (!grid) return;

    grid.textContent = "";

    const normDefaultRaw = String(defaultHex || "#FFFFFF").trim().toUpperCase();
    const normDefaultHex = /^#[0-9A-F]{6}$/.test(normDefaultRaw) ? normDefaultRaw : "#FFFFFF";
    const normSel = selectedHex === "__MIXED__" ? "__MIXED__" : String(selectedHex || "").trim().toUpperCase();
    const isPreset = normSel === "" || presets.includes(normSel);
    const activeDisplayHex = (normSel && normSel !== "__MIXED__" && /^#[0-9A-F]{6}$/.test(normSel)) ? normSel : normDefaultHex;
    const isCustomActive = normSel !== "__MIXED__" && !isPreset && /^#[0-9A-F]{6}$/.test(normSel);

    const makeSwatch = (colorVal, bgHex, label) => {
      const btn = document.createElement("button");
      btn.type = "button";
      const isSelected = normSel === colorVal;
      btn.className = `cap-color-cell${isSelected ? " active" : ""}`;
      btn.dataset.capSwatch = colorVal;
      btn.setAttribute("role", "radio");
      btn.setAttribute("aria-checked", String(isSelected));
      btn.setAttribute("aria-label", label);
      btn.title = label;
      btn.style.background = bgHex;
      btn.style.color = isLightHexColor(bgHex) ? "#18181B" : "#FFFFFF";
      if (isSelected) {
        btn.innerHTML = `<i class="ph ph-check" aria-hidden="true"></i>`;
      }
      btn.addEventListener("click", () => {
        onPick(colorVal);
        const pop = $(popoverId);
        if (pop && pop.matches(":popover-open")) {
          try { pop.hidePopover?.(); } catch (_) {}
        }
      });
      return btn;
    };

    grid.appendChild(makeSwatch("", normDefaultHex, defaultLabelText || `默认（${normDefaultHex}）`));
    presets.forEach((hex) => grid.appendChild(makeSwatch(hex, hex, hex)));

    if (previewChip) previewChip.style.background = previewChipHex || activeDisplayHex;
    if (valueLabel) valueLabel.textContent = displayValueText !== undefined ? displayValueText : (normSel || "默认");
    if (customToggle) customToggle.classList.toggle("active", isCustomActive);
    if (customSwatch) customSwatch.style.background = activeDisplayHex;
    if (customHex) customHex.textContent = activeDisplayHex;

    // Keep HSV memory synchronized when switching preset/layer unless user is actively dragging
    if (
      channel &&
      (!customHsvState[channel] ||
        activeDisplayHex !== hsvToHex(customHsvState[channel].h, customHsvState[channel].s, customHsvState[channel].v))
    ) {
      customHsvState[channel] = hexToHsv(activeDisplayHex);
    }
    if (channel) syncCustomColorPanelUI(channel, activeDisplayHex);
  }

  function applySpanColorToSelection(colorHexOrEmpty, { refreshModal = true, delayMs = 0 } = {}) {
    const selInfo = getActiveSelectionScaleInfo();
    const layer = getActiveCaptionLayer();
    const draft = state.postCapDraft;
    if (!selInfo || !layer || !draft) return false;
    const targetText = selInfo.isSub ? draft.subText : layer.text;
    const baseArr = selInfo.isSub ? [...(draft.subTextSpans || [])] : [...(layer.textSpans || [])];
    const cleanCol = colorHexOrEmpty ? String(colorHexOrEmpty).trim().toUpperCase() : "";
    if (cleanCol && !/^#[0-9A-F]{6}$/.test(cleanCol)) return false;
    // Omit scale/font/bold keys so existing per-char attributes are preserved independently!
    const patched = applyClientSpanPatch(baseArr, targetText, { start: selInfo.start, end: selInfo.end, color: cleanCol });
    if (!patched.ok) return false;
    if (selInfo.isSub) draft.subTextSpans = patched.spans;
    else layer.textSpans = patched.spans;
    state.postCapShowOrig = false;
    if (refreshModal) {
      syncPostCaptionModal(true, delayMs);
    } else {
      renderCaptionSpanChips();
      scheduleCaptionPreview(delayMs);
    }
    return true;
  }

  function applySpanFontToSelection(fontId) {
    const selInfo = getActiveSelectionScaleInfo();
    const layer = getActiveCaptionLayer();
    const draft = state.postCapDraft;
    if (!selInfo || !layer || !draft || !VALID_FONT_IDS.has(fontId)) return false;
    const targetText = selInfo.isSub ? draft.subText : layer.text;
    const baseArr = selInfo.isSub ? [...(draft.subTextSpans || [])] : [...(layer.textSpans || [])];
    const patchFont = fontId === layer.fontFamily ? "" : fontId;
    // Omit scale/color/bold keys so existing per-char attributes are preserved independently!
    const patched = applyClientSpanPatch(baseArr, targetText, { start: selInfo.start, end: selInfo.end, font: patchFont });
    if (!patched.ok) return false;
    if (selInfo.isSub) draft.subTextSpans = patched.spans;
    else layer.textSpans = patched.spans;
    state.postCapShowOrig = false;
    syncPostCaptionModal(true, 0);
    return true;
  }

  function toggleSpanBoldOnSelection() {
    const selInfo = getActiveSelectionScaleInfo();
    const layer = getActiveCaptionLayer();
    const draft = state.postCapDraft;
    if (!selInfo || !layer || !draft) return false;
    const targetText = selInfo.isSub ? draft.subText : layer.text;
    const baseArr = selInfo.isSub ? [...(draft.subTextSpans || [])] : [...(layer.textSpans || [])];
    const nextBold = !selInfo.allBold;
    const patchBold = nextBold === Boolean(layer.fontBold) ? null : nextBold;
    // Omit scale/color/font keys so existing per-char attributes are preserved independently!
    const patched = applyClientSpanPatch(baseArr, targetText, { start: selInfo.start, end: selInfo.end, bold: patchBold });
    if (!patched.ok) return false;
    if (selInfo.isSub) draft.subTextSpans = patched.spans;
    else layer.textSpans = patched.spans;
    state.postCapShowOrig = false;
    syncPostCaptionModal(true, 0);
    return true;
  }

  function renderCaptionColorGrids() {
    const layer = getActiveCaptionLayer();
    if (!layer) return;
    const meta = getCaptionStyleMeta(layer.style);
    const selInfo = getActiveSelectionScaleInfo();

    const textTrig = $("#text-color-picker-trigger");
    const textTrigLabel = $("#post-caption-text-color-label");
    const textScopePill = $("#text-color-scope-pill");
    const textScopeText = $("#text-color-scope-text");
    if (selInfo) {
      const shortSnip = Array.from(selInfo.snippet).slice(0, 6).join("") + (cpLen(selInfo.snippet) > 6 ? "…" : "");
      if (textTrig) textTrig.classList.add("is-partial-scope");
      if (textTrigLabel) textTrigLabel.textContent = "局部色";
      if (textScopePill) textScopePill.hidden = false;
      if (textScopeText) textScopeText.textContent = `局部「${shortSnip}」`;
      renderCaptionColorGrid({
        channel: "text",
        popoverId: "#text-color-popover",
        gridId: "#post-caption-text-color-grid",
        customToggleId: "#text-color-custom-toggle",
        customSwatchId: "#text-color-custom-swatch",
        customHexId: "#text-color-custom-hex",
        previewChipId: "#text-color-preview-chip",
        valueLabelId: "#text-color-value-label",
        displayValueText: selInfo.mixedColor ? "混色" : (selInfo.spanColor || "跟随整段"),
        previewChipHex: selInfo.spanColor || selInfo.baseTextHex,
        presets: TEXT_COLOR_PRESETS,
        selectedHex: selInfo.mixedColor ? "__MIXED__" : selInfo.spanColor,
        defaultHex: selInfo.baseTextHex,
        defaultLabelText: `跟随整段（${selInfo.baseTextHex}）`,
        onPick: (val) => applySpanColorToSelection(val, { refreshModal: true, delayMs: 0 }),
      });
    } else {
      if (textTrig) textTrig.classList.remove("is-partial-scope");
      if (textTrigLabel) textTrigLabel.textContent = "文字色";
      if (textScopePill) textScopePill.hidden = true;
      renderCaptionColorGrid({
        channel: "text",
        popoverId: "#text-color-popover",
        gridId: "#post-caption-text-color-grid",
        customToggleId: "#text-color-custom-toggle",
        customSwatchId: "#text-color-custom-swatch",
        customHexId: "#text-color-custom-hex",
        previewChipId: "#text-color-preview-chip",
        valueLabelId: "#text-color-value-label",
        presets: TEXT_COLOR_PRESETS,
        selectedHex: layer.textColor,
        defaultHex: meta.defaultTextColor,
        onPick: (val) => {
          const cur = getActiveCaptionLayer();
          if (!cur) return;
          cur.textColor = val;
          state.postCapShowOrig = false;
          syncPostCaptionModal(true, 0);
        },
      });
    }

    const accentShort =
      layer.style === "topstroke" || layer.style === "meme_duet"
        ? "描边色"
        : layer.style === "bottom_sub"
          ? "底条色"
          : "底框色";
    const accentFull =
      layer.style === "topstroke" || layer.style === "meme_duet"
        ? "描边颜色"
        : layer.style === "bottom_sub"
          ? "描边与底条颜色"
          : "底框颜色";
    const accentLabel = $("#post-caption-accent-label");
    if (accentLabel) accentLabel.textContent = accentShort;
    const accentTitle = $("#accent-color-popover-title");
    if (accentTitle) accentTitle.textContent = accentFull;

    renderCaptionColorGrid({
      channel: "accent",
      popoverId: "#accent-color-popover",
      gridId: "#post-caption-accent-color-grid",
      customToggleId: "#accent-color-custom-toggle",
      customSwatchId: "#accent-color-custom-swatch",
      customHexId: "#accent-color-custom-hex",
      previewChipId: "#accent-color-preview-chip",
      valueLabelId: "#accent-color-value-label",
      presets: ACCENT_COLOR_PRESETS,
      selectedHex: layer.accentColor,
      defaultHex: meta.defaultAccentColor,
      onPick: (val) => {
        const cur = getActiveCaptionLayer();
        if (!cur) return;
        cur.accentColor = val;
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
      },
    });
  }

  function getActiveSelectionScaleInfo() {
    const sel = state.postCapSelection;
    const draft = state.postCapDraft;
    if (!sel || !draft || sel.layerIndex !== state.postCapActiveLayerIndex) return null;
    const isPrimary = sel.layerIndex === 0;
    const layer = getActiveCaptionLayer();
    if (!layer || layer.style === "none") return null;
    const meta = getCaptionStyleMeta(layer.style);
    if (sel.field === "sub" && (!isPrimary || !meta.supportsSubText)) return null;
    const isSub = isPrimary && Boolean(meta.supportsSubText) && sel.field === "sub";
    const textVal = isSub ? draft.subText : layer.text;
    const len = cpLen(textVal);
    if (!len || !Number.isInteger(sel.start) || !Number.isInteger(sel.end)) return null;
    const clampedStart = Math.max(0, sel.start);
    const clampedEnd = Math.min(len, sel.end);
    if (clampedStart >= clampedEnd) return null;
    const spans = isSub ? (draft.subTextSpans || []) : (layer.textSpans || []);

    const charScales = new Array(len).fill(1.0);
    const charColors = new Array(len).fill("");
    const charFonts = new Array(len).fill("");
    const charBolds = new Array(len).fill(null);
    for (const sp of spans) {
      if (!sp || !Number.isInteger(sp.start) || !Number.isInteger(sp.end)) continue;
      const s = Math.max(0, Math.min(len, sp.start));
      const e = Math.max(0, Math.min(len, sp.end));
      const spScale = _toFiniteCaptionNum(sp.scale, null);
      const spCol = /^#[0-9a-fA-F]{6}$/.test(String(sp.color || "")) ? String(sp.color).toUpperCase() : "";
      const spFont = VALID_FONT_IDS.has(sp.font) ? sp.font : "";
      for (let i = s; i < e; i++) {
        if (spScale !== null) charScales[i] = Math.max(0.4, Math.min(2.5, spScale));
        if (spCol) charColors[i] = spCol;
        if (spFont) charFonts[i] = spFont;
        if (typeof sp.bold === "boolean") charBolds[i] = sp.bold;
      }
    }
    const spanScale = charScales[clampedStart] ?? 1.0;
    const firstCol = charColors[clampedStart] || "";
    let firstNonEmpty = firstCol;
    let mixedColor = false;
    const baseLayerFont = layer.fontFamily || "sans";
    const baseLayerBold = Boolean(layer.fontBold);
    const firstEffFont = charFonts[clampedStart] || baseLayerFont;
    let firstRawFont = charFonts[clampedStart] || "";
    let mixedFont = false;
    let mixedRawFont = false;
    let allBold = true;
    let anyBold = false;
    for (let i = clampedStart; i < clampedEnd; i++) {
      if (i > clampedStart) {
        const ci = charColors[i] || "";
        if (!firstNonEmpty && ci) firstNonEmpty = ci;
        if (ci !== firstCol) mixedColor = true;
        const ef = charFonts[i] || baseLayerFont;
        if (ef !== firstEffFont) mixedFont = true;
        const rf = charFonts[i] || "";
        if (rf !== firstRawFont) mixedRawFont = true;
      }
      const eb = charBolds[i] !== null ? charBolds[i] : baseLayerBold;
      if (eb) anyBold = true;
      else allBold = false;
    }
    const spanColor = mixedColor ? firstNonEmpty : firstCol;
    const effectiveFont = mixedFont ? "" : firstEffFont;
    const spanFont = mixedRawFont ? "" : firstRawFont;
    const mixedBold = anyBold && !allBold;

    let baseTextHex = layer.textColor || meta.defaultTextColor;
    if (isSub && layer.style !== "meme_duet") {
      if (layer.style === "bottom_sub") baseTextHex = "#F8FAFC";
      else if (layer.style === "blackbar") baseTextHex = "#D4B46A";
      else if (layer.style === "polaroid") baseTextHex = "#71717A";
    }

    return {
      field: sel.field,
      isSub,
      start: clampedStart,
      end: clampedEnd,
      snippet: cpSlice(textVal, clampedStart, clampedEnd).replace(/\n/g, " "),
      spanScale,
      baseTextHex,
      spanColor,
      mixedColor,
      effectiveFont,
      mixedFont,
      spanFont,
      allBold,
      anyBold,
      mixedBold,
      visualPct: Math.max(50, Math.min(220, Math.round((_toFiniteCaptionNum(layer.fontScale, 1) || 1) * spanScale * 100))),
    };
  }

  function renderCaptionSpanChips() {
    const wrap = $("#post-caption-span-chips");
    const draft = state.postCapDraft;
    const layer = getActiveCaptionLayer();
    if (!wrap || !draft || !layer || layer.style === "none") {
      if (wrap) { wrap.hidden = true; wrap.textContent = ""; }
      return;
    }
    const isPrimary = state.postCapActiveLayerIndex === 0;
    const entries = [];
    (layer.textSpans || []).forEach((sp) => entries.push({ field: "main", text: layer.text, sp }));
    if (isPrimary && getCaptionStyleMeta(layer.style).supportsSubText) {
      (draft.subTextSpans || []).forEach((sp) => entries.push({ field: "sub", text: draft.subText, sp }));
    }
    wrap.textContent = "";
    if (!entries.length) {
      wrap.hidden = true;
      return;
    }
    wrap.hidden = false;
    entries.forEach(({ field, text, sp }) => {
      const chip = document.createElement("span");
      chip.className = "caption-span-chip";
      const snippetRaw = cpSlice(text, sp.start, sp.end).replace(/\n/g, " ");
      const snippetShort = Array.from(snippetRaw).slice(0, 6).join("") + (cpLen(snippetRaw) > 6 ? "…" : "");
      const spScale = Math.max(0.4, Math.min(2.5, _toFiniteCaptionNum(sp.scale, 1.0)));
      const hasScale = Math.abs(spScale - 1.0) >= 0.01;
      const visualPct = Math.round((_toFiniteCaptionNum(layer.fontScale, 1) || 1) * spScale * 100);

      const mainBtn = document.createElement("button");
      mainBtn.type = "button";
      mainBtn.className = "caption-span-chip-main";
      if (sp.color && /^#[0-9a-fA-F]{6}$/.test(String(sp.color))) {
        const dot = document.createElement("span");
        dot.className = "caption-span-color-dot";
        dot.style.background = String(sp.color).toUpperCase();
        dot.setAttribute("aria-hidden", "true");
        mainBtn.appendChild(dot);
      }
      const lblSpan = document.createElement("span");
      const tokens = [snippetShort];
      if (sp.font && FONT_SHORT_LABELS[sp.font]) tokens.push(FONT_SHORT_LABELS[sp.font]);
      if (sp.bold === true) tokens.push("粗");
      else if (sp.bold === false) tokens.push("细");
      if (hasScale) tokens.push(`${visualPct}%`);
      lblSpan.textContent = tokens.join(" ");
      mainBtn.appendChild(lblSpan);
      mainBtn.addEventListener("click", () => {
        const inputEl = field === "sub" ? $("#post-caption-sub-input") : $("#post-caption-input");
        if (!inputEl) return;
        state.postCapSelection = {
          field,
          layerIndex: state.postCapActiveLayerIndex,
          start: sp.start,
          end: sp.end,
          previewText: snippetRaw,
        };
        inputEl.focus();
        inputEl.setSelectionRange(cpToUtf16Offset(text, sp.start), cpToUtf16Offset(text, sp.end));
        syncPostCaptionModal(false);
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "caption-span-chip-del";
      delBtn.setAttribute("aria-label", `移除「${snippetRaw}」局部样式`);
      delBtn.title = "恢复默认样式";
      delBtn.innerHTML = `<i class="ph ph-x" aria-hidden="true"></i>`;
      delBtn.addEventListener("click", () => {
        const targetArr = field === "sub" ? [...(draft.subTextSpans || [])] : [...(layer.textSpans || [])];
        targetArr.push({ start: sp.start, end: sp.end, scale: 1.0, color: "", font: "", bold: null });
        const resetNorm = normalizeClientSpans(targetArr, text);
        if (field === "sub") draft.subTextSpans = resetNorm;
        else layer.textSpans = resetNorm;
        if (
          state.postCapSelection &&
          state.postCapSelection.layerIndex === state.postCapActiveLayerIndex &&
          state.postCapSelection.field === field &&
          state.postCapSelection.start === sp.start &&
          state.postCapSelection.end === sp.end
        ) {
          state.postCapSelection = null;
        }
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
      });

      chip.append(mainBtn, delBtn);
      wrap.appendChild(chip);
    });
  }

  function renderCaptionPosGrid() {
    const grid = $("#post-caption-pos-grid");
    if (!grid) return;
    const activeEl = document.activeElement;
    const prevPosIdx = (activeEl && grid.contains(activeEl) && activeEl.dataset?.posIdx !== undefined)
      ? activeEl.dataset.posIdx
      : null;
    grid.textContent = "";
    const layer = getActiveCaptionLayer();
    const curPosX = layer ? _toFiniteCaptionNum(layer.posX, NaN) : NaN;
    const curPosY = layer ? _toFiniteCaptionNum(layer.posY, NaN) : NaN;
    let refocusBtn = null;
    CAPTION_POS_PRESETS.forEach((pos, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.dataset.posIdx = String(idx);
      const isAct = Boolean(layer && Number.isFinite(curPosX) && Number.isFinite(curPosY) && Math.abs(curPosX - pos.x) <= 0.16 && Math.abs(curPosY - pos.y) <= 0.16);
      btn.className = `caption-pos-dot${isAct ? " active" : ""}`;
      btn.setAttribute("aria-pressed", String(isAct));
      btn.title = pos.label;
      btn.setAttribute("aria-label", `移到${pos.label}`);
      if (prevPosIdx !== null && btn.dataset.posIdx === prevPosIdx) {
        refocusBtn = btn;
      }
      btn.addEventListener("click", () => {
        const cur = getActiveCaptionLayer();
        if (!cur) return;
        cur.posX = pos.x;
        cur.posY = pos.y;
        resetCaptionPendingDrop();
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
        announceCaption(`已将图层移到${pos.label}`);
      });
      grid.appendChild(btn);
    });
    if (refocusBtn && $("#post-caption-dialog")?.open) {
      try { refocusBtn.focus({ preventScroll: true }); } catch (_) {}
    }
  }

  function renderCaptionPhraseCats() {
    const wrap = $("#caption-phrase-cats");
    if (!wrap) return;
    wrap.textContent = "";
    CAPTION_PHRASE_CATS.forEach((cat) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `caption-cat-pill${state.postCapPhraseCat === cat.id ? " active" : ""}`;
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", String(state.postCapPhraseCat === cat.id));
      btn.textContent = cat.label;
      btn.addEventListener("click", () => {
        state.postCapPhraseCat = cat.id;
        state.postCapPhraseSeed = 0;
        renderCaptionPhraseCats();
        renderCaptionPhrases();
      });
      wrap.appendChild(btn);
    });
  }

  function applyCaptionPhrase(phrase) {
    const cur = getActiveCaptionLayer();
    const phraseStr = String(phrase || "");
    if (!cur || !phraseStr) return;
    const isPrimary = state.postCapActiveLayerIndex === 0;
    if (isPrimary && cur.style === "none") {
      const defs = createDefaultLayerProps("redbar");
      cur.style = "redbar";
      cur.fontFamily = defs.fontFamily;
      cur.fontBold = false;
      cur.fontScale = 1.0;
      cur.posX = defs.posX;
      cur.posY = defs.posY;
      cur.align = defs.align;
      cur.textColor = "";
      cur.accentColor = "";
      cur.bgOpacity = defs.bgOpacity;
      cur.strokeScale = defs.strokeScale;
      cur.textDir = "horizontal";
      cur.subText = "";
      cur.subTextSpans = [];
    }
    if (isPrimary && cur.style === "meme_duet" && phraseStr.includes("｜")) {
      const sepIdx = phraseStr.indexOf("｜");
      cur.text = phraseStr.slice(0, sepIdx).trim();
      cur.subText = phraseStr.slice(sepIdx + 1).replace(/｜/g, "\n").trim();
      cur.subTextSpans = [];
    } else {
      cur.text = phraseStr.replace(/｜/g, "\n");
    }
    cur.textSpans = [];
    state.postCapSelection = null;
    resetCaptionPendingDrop();
    state.postCapShowOrig = false;
    syncPostCaptionModal(true, 0);
  }

  function renderCaptionPhrases() {
    const list = $("#caption-phrase-list");
    if (!list) return;
    list.textContent = "";
    const work = findWorkById(state.postCapTargetId);
    const all = state.postCapPhraseCat === "smart"
      ? buildSmartCaptionPhrases(work)
      : (CAPTION_PHRASES[state.postCapPhraseCat] || CAPTION_PHRASES.mood);
    const pageSize = 5;
    const offset = all.length > pageSize ? (state.postCapPhraseSeed * pageSize) % all.length : 0;
    const chosen = [];
    for (let i = 0; i < Math.min(pageSize, all.length); i++) {
      chosen.push(all[(offset + i) % all.length]);
    }
    chosen.forEach((phrase) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "caption-phrase-chip";
      btn.textContent = phrase;
      btn.addEventListener("click", () => {
        applyCaptionPhrase(phrase);
        const pop = $("#caption-inspire-popover");
        if (pop && pop.matches(":popover-open")) {
          try { pop.hidePopover?.(); } catch (_) {}
        }
      });
      list.appendChild(btn);
    });
  }

  function preloadPreviewImage(src) {
    if (!src) return Promise.resolve(null);
    return new Promise((resolve) => {
      const img = new Image();
      let settled = false;
      const done = (val) => {
        if (settled) return;
        settled = true;
        img.onload = null;
        img.onerror = null;
        resolve(val);
      };
      img.onload = () => {
        if (typeof img.decode === "function") {
          img.decode().catch(() => {}).finally(() => done(src));
        } else {
          done(src);
        }
      };
      img.onerror = () => done(null);
      img.src = src;
    });
  }

  function renderCaptionSprites(boxes) {
    const wrap = $("#post-caption-sprites");
    if (!wrap) return;
    wrap.textContent = "";
    if (!Array.isArray(boxes)) return;
    boxes.forEach((box) => {
      if (!box || !box.draggable || !box.spriteDataUrl || !Number.isInteger(box.layerIndex)) return;
      const safeSprite = safePreviewImageUrl(box.spriteDataUrl, "");
      if (!safeSprite) return;
      const img = document.createElement("img");
      img.className = "caption-layer-sprite";
      img.dataset.layerIndex = String(box.layerIndex);
      img.alt = "";
      img.draggable = false;
      img.src = safeSprite;
      const bx = Math.max(0, Math.min(1, _toFiniteCaptionNum(box.x, 0)));
      const by = Math.max(0, Math.min(1, _toFiniteCaptionNum(box.y, 0)));
      const bw = Math.max(0, Math.min(1, _toFiniteCaptionNum(box.w, 0.1)));
      const bh = Math.max(0, Math.min(1, _toFiniteCaptionNum(box.h, 0.1)));
      const sx = Math.max(0, Math.min(1, _toFiniteCaptionNum(box.sx, bx)));
      const sy = Math.max(0, Math.min(1, _toFiniteCaptionNum(box.sy, by)));
      const sw = Math.max(0, Math.min(1, _toFiniteCaptionNum(box.sw, bw)));
      const sh = Math.max(0, Math.min(1, _toFiniteCaptionNum(box.sh, bh)));
      img.style.left = `${(sx * 100).toFixed(4)}%`;
      img.style.top = `${(sy * 100).toFixed(4)}%`;
      img.style.width = `${(sw * 100).toFixed(4)}%`;
      img.style.height = `${(sh * 100).toFixed(4)}%`;
      wrap.appendChild(img);
    });
  }

  function hideCaptionSpritesToComposite() {
    const wrap = $("#post-caption-sprites");
    const imgEl = $("#post-caption-img");
    if (wrap) {
      wrap.querySelectorAll(".caption-layer-sprite").forEach((el) => { el.style.transform = ""; });
      wrap.hidden = true;
    }
    if (imgEl && postCapPreviewData?.dataUrl) {
      imgEl.src = postCapPreviewData.dataUrl;
    }
  }

  function renderCaptionHitboxes(boxes) {
    const container = $("#post-caption-hitboxes");
    if (!container) return;
    const activeEl = document.activeElement;
    const prevFocusedLayerIdx = (
      activeEl &&
      container.contains(activeEl) &&
      activeEl.classList?.contains("caption-drag-box") &&
      activeEl.dataset?.layerIndex !== undefined
    )
      ? activeEl.dataset.layerIndex
      : null;
    _resetCaptionDragState();
    container.textContent = "";
    if (state.postCapShowOrig || !Array.isArray(boxes) || !boxes.length) return;

    let refocusBtn = null;
    boxes.forEach((box) => {
      if (!box || !box.draggable || !Number.isInteger(box.layerIndex) || box.layerIndex < 0) return;
      const resolveLiveLayer = () => {
        const d = state.postCapDraft;
        if (!d) return null;
        if (box.layerIndex === 0) return d.style !== "none" ? d : null;
        const extra = Array.isArray(d.extraLayers) ? d.extraLayers[box.layerIndex - 1] : null;
        return extra && typeof extra === "object" ? extra : null;
      };
      const initialLayer = resolveLiveLayer();
      if (!initialLayer) return;
      const bx = Math.max(0, Math.min(1, _toFiniteCaptionNum(box.x, 0)));
      const by = Math.max(0, Math.min(1, _toFiniteCaptionNum(box.y, 0)));
      const bw = Math.max(0, Math.min(1, _toFiniteCaptionNum(box.w, 0.1)));
      const bh = Math.max(0, Math.min(1, _toFiniteCaptionNum(box.h, 0.1)));
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `caption-drag-box${box.layerIndex === state.postCapActiveLayerIndex ? " active" : ""}`;
      btn.dataset.layerIndex = String(box.layerIndex);
      btn.style.left = `${(bx * 100).toFixed(3)}%`;
      btn.style.top = `${(by * 100).toFixed(3)}%`;
      btn.style.width = `${Math.max(4, Math.min(100, bw * 100)).toFixed(3)}%`;
      btn.style.height = `${Math.max(4, Math.min(100, bh * 100)).toFixed(3)}%`;
      const layerLabel = `文字 ${box.layerIndex + 1}`;
      btn.setAttribute("aria-label", `${layerLabel}，方向键微调位置或拖拽移动`);
      if (prevFocusedLayerIdx !== null && btn.dataset.layerIndex === prevFocusedLayerIdx) {
        refocusBtn = btn;
      }
      const pendingDrop = postCapPendingDrop ? postCapPendingDropMap.get(box.layerIndex) : null;
      if (pendingDrop && (pendingDrop.dx !== 0 || pendingDrop.dy !== 0)) {
        btn.style.transform = `translate3d(${pendingDrop.dx.toFixed(1)}px, ${pendingDrop.dy.toFixed(1)}px, 0)`;
      }

      let dragState = null;

      const getSpriteEl = () => $(`#post-caption-sprites .caption-layer-sprite[data-layer-index="${box.layerIndex}"]`);

      const finishDrag = (e, commit) => {
        _clearCaptionDragListeners();
        if (!$("#post-caption-dialog")?.open || !btn.isConnected) {
          if (dragState) {
            try { if (btn.hasPointerCapture?.(dragState.pointerId)) btn.releasePointerCapture(dragState.pointerId); } catch (_) {}
          }
          dragState = null;
          isDraggingCaptionBox = false;
          pendingPreviewAfterDrag = null;
          return;
        }
        if (!dragState || dragState.committed) {
          isDraggingCaptionBox = false;
          return;
        }
        dragState.committed = true;
        btn.classList.remove("dragging");
        const ds = dragState;
        dragState = null;
        try { if (btn.hasPointerCapture?.(ds.pointerId)) btn.releasePointerCapture(ds.pointerId); } catch (_) {}
        isDraggingCaptionBox = false;
        if (commit && ds.moved) {
          pendingPreviewAfterDrag = null;
          const liveLayer = resolveLiveLayer();
          if (!liveLayer) {
            hideCaptionSpritesToComposite();
            return;
          }
          liveLayer.posX = ds.nextPosX;
          liveLayer.posY = ds.nextPosY;
          state.postCapActiveLayerIndex = Math.min(box.layerIndex, state.postCapDraft?.extraLayers?.length || 0);
          state.postCapSelection = null;
          // Keep both sprite and rebuilt hitbox parked at dropped position until fresh composite dataUrl swaps in!
          if (ds.usingSprites) {
            postCapPendingDrop = true;
            postCapPendingDropMap.set(box.layerIndex, { dx: ds.dx, dy: ds.dy });
          } else {
            postCapPendingDropMap.delete(box.layerIndex);
            btn.style.transform = "";
          }
          announceCaption(`已移动${layerLabel}到横向 ${Math.round(liveLayer.posX * 100)}%、纵向 ${Math.round(liveLayer.posY * 100)}%`);
          syncPostCaptionModal(true, 0);
        } else {
          const prevTf = (ds.baseDx !== 0 || ds.baseDy !== 0)
            ? `translate3d(${ds.baseDx.toFixed(1)}px, ${ds.baseDy.toFixed(1)}px, 0)`
            : "";
          btn.style.transform = prevTf;
          if (ds.usingSprites) {
            if (postCapPendingDrop) {
              const sp = getSpriteEl();
              if (sp) sp.style.transform = prevTf;
            } else {
              hideCaptionSpritesToComposite();
            }
          }
          const maxLayerIdx = state.postCapDraft?.extraLayers?.length || 0;
          if (commit && !ds.moved && box.layerIndex <= maxLayerIdx && resolveLiveLayer() && state.postCapActiveLayerIndex !== box.layerIndex) {
            state.postCapActiveLayerIndex = box.layerIndex;
            state.postCapSelection = null;
            if (pendingPreviewAfterDrag) {
              const delay = pendingPreviewAfterDrag.delayMs;
              pendingPreviewAfterDrag = null;
              syncPostCaptionModal(true, delay);
            } else {
              syncPostCaptionModal(false);
            }
          } else if (pendingPreviewAfterDrag) {
            const delay = pendingPreviewAfterDrag.delayMs;
            pendingPreviewAfterDrag = null;
            scheduleCaptionPreview(delay);
          }
        }
      };

      const handleDragMove = (e) => {
        if (!dragState || e.pointerId !== dragState.pointerId) return;
        if (!Number.isFinite(e.clientX) || !Number.isFinite(e.clientY)) return;
        const rawDx = e.clientX - dragState.startX;
        const rawDy = e.clientY - dragState.startY;
        const totalDx = dragState.baseDx + rawDx;
        const totalDy = dragState.baseDy + rawDy;
        const clampedDx = Math.max(dragState.minLeft - dragState.boxLeft0, Math.min(dragState.maxLeft - dragState.boxLeft0, totalDx));
        const clampedDy = Math.max(dragState.minTop - dragState.boxTop0, Math.min(dragState.maxTop - dragState.boxTop0, totalDy));
        dragState.dx = clampedDx;
        dragState.dy = clampedDy;
        if (Math.hypot(rawDx, rawDy) >= 3) dragState.moved = true;
        const availW = dragState.maxLeft - dragState.minLeft;
        const availH = dragState.maxTop - dragState.minTop;
        dragState.nextPosX = availW > 0.5
          ? Math.max(0, Math.min(1, Math.round(((dragState.boxLeft0 + clampedDx - dragState.minLeft) / availW) * 1000) / 1000))
          : dragState.startPosX;
        dragState.nextPosY = availH > 0.5
          ? Math.max(0, Math.min(1, Math.round(((dragState.boxTop0 + clampedDy - dragState.minTop) / availH) * 1000) / 1000))
          : dragState.startPosY;
        const tf = `translate3d(${clampedDx.toFixed(1)}px, ${clampedDy.toFixed(1)}px, 0)`;
        btn.style.transform = tf;
        if (dragState.usingSprites) {
          const sp = getSpriteEl();
          if (sp) sp.style.transform = tf;
        }
      };

      btn.addEventListener("pointerdown", (e) => {
        if (e.button !== 0 || isDraggingCaptionBox || dragState) return;
        if (!Number.isFinite(e.clientX) || !Number.isFinite(e.clientY)) return;
        const liveLayer = resolveLiveLayer();
        if (!liveLayer) return;
        const imgEl = $("#post-caption-img");
        const imgRect = imgEl?.getBoundingClientRect();
        if (!imgRect || !(imgRect.width > 1) || !(imgRect.height > 1)) return;
        e.preventDefault();
        // UP-22: Lock drag & cancel pending/in-flight preview so hitboxes cannot be destroyed mid-drag
        const hadPendingPreview = Boolean(postCapPreviewTimer || postCapPreviewAbort);
        isDraggingCaptionBox = true;
        if (hadPendingPreview) pendingPreviewAfterDrag = { delayMs: 0 };
        cancelCaptionPreview();
        const spriteWrap = $("#post-caption-sprites");
        const usingSprites = Boolean(
          postCapPreviewData?.spriteUrlsReady &&
          postCapPreviewData.plateDataUrl &&
          spriteWrap &&
          getSpriteEl()
        );
        if (usingSprites && imgEl && spriteWrap) {
          imgEl.src = postCapPreviewData.plateDataUrl;
          spriteWrap.hidden = false;
        }
        const imgW = imgRect.width;
        const imgH = imgRect.height;
        const mx = Math.max(0, Math.min(0.5, _toFiniteCaptionNum(box.mx, 0.02)));
        const my = Math.max(0, Math.min(0.5, _toFiniteCaptionNum(box.my, 0.02)));
        const minLeft = mx * imgW;
        const maxLeft = Math.max(minLeft, (1 - mx - bw) * imgW);
        const minTop = my * imgH;
        const maxTop = Math.max(minTop, (1 - my - bh) * imgH);
        const curPending = postCapPendingDrop ? postCapPendingDropMap.get(box.layerIndex) : null;
        const baseDx = curPending ? curPending.dx : 0;
        const baseDy = curPending ? curPending.dy : 0;
        const safePosX = Math.max(0, Math.min(1, _toFiniteCaptionNum(liveLayer.posX, 0.5)));
        const safePosY = Math.max(0, Math.min(1, _toFiniteCaptionNum(liveLayer.posY, 0.5)));
        dragState = {
          pointerId: e.pointerId,
          startX: e.clientX,
          startY: e.clientY,
          startPosX: safePosX,
          startPosY: safePosY,
          nextPosX: safePosX,
          nextPosY: safePosY,
          boxLeft0: bx * imgW,
          boxTop0: by * imgH,
          baseDx,
          baseDy,
          minLeft,
          maxLeft,
          minTop,
          maxTop,
          usingSprites,
          dx: baseDx,
          dy: baseDy,
          moved: false,
          committed: false,
        };
        btn.classList.add("dragging");
        _clearCaptionDragListeners();
        const activePointerId = e.pointerId;
        const onWinPointerMove = (ev) => handleDragMove(ev);
        const onWinPointerUp = (ev) => {
          if (!dragState || ev.pointerId !== dragState.pointerId) return;
          finishDrag(ev, true);
        };
        const onWinPointerCancel = (ev) => {
          if (!dragState || (ev?.pointerId !== undefined && ev.pointerId !== dragState.pointerId)) return;
          finishDrag(ev, false);
        };
        const onWinBlur = () => finishDrag(null, false);
        activeDragWindowCleanup = () => {
          window.removeEventListener("pointermove", onWinPointerMove);
          window.removeEventListener("pointerup", onWinPointerUp);
          window.removeEventListener("pointercancel", onWinPointerCancel);
          window.removeEventListener("blur", onWinBlur);
          btn.classList.remove("dragging");
          try { if (btn.hasPointerCapture?.(activePointerId)) btn.releasePointerCapture(activePointerId); } catch (_) {}
        };
        window.addEventListener("pointermove", onWinPointerMove);
        window.addEventListener("pointerup", onWinPointerUp);
        window.addEventListener("pointercancel", onWinPointerCancel);
        window.addEventListener("blur", onWinBlur);
        try { btn.setPointerCapture(e.pointerId); } catch (_) {}
      });

      btn.addEventListener("pointermove", (e) => {
        if (!e.bubbles) handleDragMove(e);
      });

      btn.addEventListener("pointerup", (e) => {
        if (!dragState || e.pointerId !== dragState.pointerId) return;
        finishDrag(e, true);
      });
      btn.addEventListener("pointercancel", (e) => {
        if (!dragState || (e?.pointerId !== undefined && e.pointerId !== dragState.pointerId)) return;
        finishDrag(e, false);
      });
      btn.addEventListener("lostpointercapture", (e) => {
        if (!isDraggingCaptionBox || !dragState || (e?.pointerId !== undefined && e.pointerId !== dragState.pointerId)) return;
        finishDrag(e, false);
      });

      btn.addEventListener("keydown", (e) => {
        if (e.altKey || e.ctrlKey || e.metaKey) return;
        const liveLayer = resolveLiveLayer();
        if (!liveLayer) return;
        const step = e.shiftKey ? 0.01 : 0.04;
        const baseX = Math.max(0, Math.min(1, _toFiniteCaptionNum(liveLayer.posX, 0.5)));
        const baseY = Math.max(0, Math.min(1, _toFiniteCaptionNum(liveLayer.posY, 0.5)));
        let changed = false;
        if (e.key === "ArrowLeft") { liveLayer.posX = Math.max(0, Math.round((baseX - step) * 1000) / 1000); changed = true; }
        else if (e.key === "ArrowRight") { liveLayer.posX = Math.min(1, Math.round((baseX + step) * 1000) / 1000); changed = true; }
        else if (e.key === "ArrowUp") { liveLayer.posY = Math.max(0, Math.round((baseY - step) * 1000) / 1000); changed = true; }
        else if (e.key === "ArrowDown") { liveLayer.posY = Math.min(1, Math.round((baseY + step) * 1000) / 1000); changed = true; }
        if (changed) {
          e.preventDefault();
          e.stopPropagation();
          resetCaptionPendingDrop();
          state.postCapActiveLayerIndex = Math.min(box.layerIndex, state.postCapDraft?.extraLayers?.length || 0);
          announceCaption(`已微调${layerLabel}到横向 ${Math.round(liveLayer.posX * 100)}%、纵向 ${Math.round(liveLayer.posY * 100)}%`);
          syncPostCaptionModal(true, 100);
        }
      });

      container.appendChild(btn);
    });
    if (refocusBtn && $("#post-caption-dialog")?.open) {
      try { refocusBtn.focus({ preventScroll: true }); } catch (_) {}
    }
  }

  function _getWorkCaptionCoverUrl(item) {
    if (!item) return "";
    const raw = String(item.poster || item.image || "").trim();
    if (raw) return safeAssetUrl(raw, isVideoWork(item) ? VIDEO_PLACEHOLDER_POSTER : "assets/showcase/rainy_store_naiwa.png");
    if (isVideoWork(item)) return VIDEO_PLACEHOLDER_POSTER;
    return safeAssetUrl("assets/showcase/rainy_store_naiwa.png");
  }

  function releaseCaptionDialogMemory() {
    _setCaptionEditingLocked(false);
    closeCaptionFlyouts();
    cancelCaptionPreview();
    _resetCaptionDragState();
    state.postCapSelection = null;
    state.postCapPreviewBoxes = [];
    postCapPreviewData = null;
    resetCaptionPendingDrop({ restoreComposite: false });
    const imgEl = $("#post-caption-img");
    if (imgEl) imgEl.removeAttribute("src");
    const spWrap = $("#post-caption-sprites");
    if (spWrap) { spWrap.hidden = true; spWrap.textContent = ""; }
    const hbWrap = $("#post-caption-hitboxes");
    if (hbWrap) hbWrap.textContent = "";
    const ovEl = $("#post-caption-overlay");
    if (ovEl) { ovEl.hidden = true; ovEl.textContent = ""; }
    clearInlineModalError("caption-inline-error");
  }

  function scheduleCaptionPreview(delayMs = 140) {
    if (isApplyingCaption || state.isApplyingCaption) return;
    if (isDraggingCaptionBox) {
      const prevDelay = pendingPreviewAfterDrag?.delayMs;
      pendingPreviewAfterDrag = { delayMs: prevDelay !== undefined ? Math.min(prevDelay, delayMs) : delayMs };
      return;
    }
    cancelCaptionPreview();
    const w = findWorkById(state.postCapTargetId);
    const draft = state.postCapDraft;
    if (!w || !draft) return;

    const imgEl = $("#post-caption-img");
    const ovEl = $("#post-caption-overlay");
    const spriteWrap = $("#post-caption-sprites");
    const origUrl = _getWorkCaptionCoverUrl(w.item);

    if (state.postCapShowOrig || !isCaptionDraftActive(draft)) {
      postCapPreviewData = null;
      resetCaptionPendingDrop({ restoreComposite: false });
      if (spriteWrap) { spriteWrap.hidden = true; spriteWrap.textContent = ""; }
      if (imgEl) {
        if (origUrl) {
          if (imgEl.getAttribute("src") !== origUrl) imgEl.src = origUrl;
        } else {
          imgEl.removeAttribute("src");
        }
      }
      if (ovEl) { ovEl.hidden = true; ovEl.textContent = ""; }
      const inlineErr = $("#caption-inline-error");
      if (inlineErr && !inlineErr.hidden && /实时预览生成失败|暂无封面帧/.test(String(inlineErr.textContent || ""))) {
        clearInlineModalError("caption-inline-error");
        syncCaptionBatchUI();
      }
      state.postCapPreviewBoxes = [];
      renderCaptionHitboxes([]);
      return;
    }

    const targetId = state.postCapTargetId;
    const reqPayload = buildPayloadFromDraft(draft);
    const mySeq = postCapPreviewSeq;

    const runFetch = async () => {
      postCapPreviewTimer = null;
      if (mySeq !== postCapPreviewSeq || state.postCapTargetId !== targetId || !$("#post-caption-dialog")?.open || state.postCapShowOrig) return;
      const localAbort = new AbortController();
      postCapPreviewAbort = localAbort;
      postCapLoadingTimer = setTimeout(() => {
        if (mySeq === postCapPreviewSeq && !postCapPendingDrop && !isDraggingCaptionBox && $("#post-caption-loading")) {
          $("#post-caption-loading").hidden = false;
        }
      }, 180);
      try {
        const res = await apiJson(`/api/works/${encodeURIComponent(targetId)}/caption-preview`, {
          method: "POST",
          signal: localAbort.signal,
          body: JSON.stringify(reqPayload),
        });
        if (mySeq !== postCapPreviewSeq || state.postCapTargetId !== targetId || !$("#post-caption-dialog")?.open || state.postCapShowOrig) return;
        if (!res || typeof res !== "object") {
          throw new Error("预览响应异常");
        }

        const nextSrc = safePreviewImageUrl(res.dataUrl, "");
        if (!nextSrc) {
          throw new Error("预览响应异常");
        }
        const boxes = Array.isArray(res.boxes) ? res.boxes : [];
        const plateUrl = safePreviewImageUrl(res.plateDataUrl, "");
        const draggableBoxes = boxes.filter((b) => b && b.draggable);
        const spritePromises = draggableBoxes.map((b) => {
          const safeSp = safePreviewImageUrl(b.spriteDataUrl, "");
          return safeSp ? preloadPreviewImage(safeSp) : Promise.resolve(null);
        });

        const [decodedMain, decodedPlate, ...decodedSprites] = await Promise.all([
          preloadPreviewImage(nextSrc),
          plateUrl ? preloadPreviewImage(plateUrl) : Promise.resolve(null),
          ...spritePromises,
        ]);
        if (mySeq !== postCapPreviewSeq || state.postCapTargetId !== targetId || !$("#post-caption-dialog")?.open || state.postCapShowOrig || isDraggingCaptionBox) return;

        if (!decodedMain) {
          throw new Error("预览图解码失败");
        }
        if (imgEl) {
          const allSpritesReady = Boolean(decodedPlate) && draggableBoxes.length > 0 && decodedSprites.every(Boolean);
          postCapPreviewData = {
            dataUrl: decodedMain,
            plateDataUrl: decodedPlate || "",
            boxes,
            spriteUrlsReady: allSpritesReady,
          };
          resetCaptionPendingDrop({ restoreComposite: false });
          imgEl.src = decodedMain;
          if (spriteWrap) {
            spriteWrap.hidden = true;
            if (allSpritesReady) renderCaptionSprites(boxes);
            else spriteWrap.textContent = "";
          }
          if (ovEl) { ovEl.hidden = true; ovEl.textContent = ""; }
          const inlineErr = $("#caption-inline-error");
          if (inlineErr && !inlineErr.hidden && /实时预览生成失败|暂无封面帧/.test(String(inlineErr.textContent || ""))) {
            clearInlineModalError("caption-inline-error");
            syncCaptionBatchUI();
          }
          state.postCapPreviewBoxes = boxes;
          renderCaptionHitboxes(boxes);
        }
      } catch (err) {
        if (
          err?.name === "AbortError" ||
          localAbort.signal.aborted ||
          mySeq !== postCapPreviewSeq ||
          state.postCapTargetId !== targetId ||
          !$("#post-caption-dialog")?.open ||
          state.postCapShowOrig ||
          isDraggingCaptionBox
        ) return;
        postCapPreviewData = null;
        resetCaptionPendingDrop({ restoreComposite: false });
        if (spriteWrap) { spriteWrap.hidden = true; spriteWrap.textContent = ""; }
        if (imgEl) {
          if (origUrl) imgEl.src = origUrl;
          else imgEl.removeAttribute("src");
        }
        state.postCapPreviewBoxes = [];
        renderCaptionHitboxes([]);
        // UI-09: Surface preview errors clearly instead of silently swallowing them over a fallback demo image
        if (isVideoWork(w.item) && !String(w.item.poster || w.item.image || "").trim()) {
          setInlineModalError("caption-inline-error", `该视频暂无封面帧，无法生成实时配字预览（${err.message || "可直接点击应用到视频"}）`);
        } else {
          setInlineModalError("caption-inline-error", `实时预览生成失败：${err.message || "请重试"}`);
        }
        if (ovEl) {
          ovEl.dataset.skipIfRendered = "false";
          applyCaptionOverlay(ovEl, { captionStyle: draft.style, captionText: draft.text, captionConfig: draft });
        }
      } finally {
        if (postCapPreviewAbort === localAbort) postCapPreviewAbort = null;
        if (mySeq === postCapPreviewSeq) {
          clearTimeout(postCapLoadingTimer);
          postCapLoadingTimer = null;
          if ($("#post-caption-loading")) $("#post-caption-loading").hidden = true;
        }
      }
    };

    if (delayMs <= 0) runFetch();
    else postCapPreviewTimer = setTimeout(runFetch, delayMs);
  }

  function openPostCaptionFor(workId, { batchIds = null, batchContext = "" } = {}) {
    if (isApplyingCaption || state.isApplyingCaption) {
      showToast("正在合成配字，请稍候完成后再切换作品");
      return;
    }
    const capDlg = $("#post-caption-dialog");
    const w = findWorkById(workId);
    if (!capDlg || !w || !w.item) return;
    const stageVid = $("#stage-video");
    if (stageVid && !stageVid.paused) stageVid.pause();
    const detailVid = $("#work-detail-video");
    if (detailVid && !detailVid.paused) detailVid.pause();
    closeCaptionFlyouts();
    cancelCaptionPreview();
    _resetCaptionDragState();
    state.postCapPendingCloseAfterApply = false;
    state.postCapTargetId = workId;
    state.postCapBatchIds = Array.isArray(batchIds) ? [...new Set(batchIds.filter((id) => Boolean(findWorkById(id))))] : [];
    state.postCapBatchContext = batchContext || (state.postCapBatchIds.length >= 2 ? "selected" : "");
    state.postCapApplyAll = state.postCapBatchIds.length >= 2;
    state.postCapShowOrig = false;
    state.postCapActiveLayerIndex = 0;
    state.postCapDraft = cloneCaptionConfig(w.item.captionConfig, w.item.captionStyle || "none", w.item.captionText || "");
    lastPrimaryWasNone = state.postCapDraft.style === "none";
    state.postCapStyle = state.postCapDraft.style;
    state.postCapText = state.postCapDraft.text;
    state.postCapPreviewBoxes = [];
    state.postCapSelection = null;
    postCapPreviewData = null;
    resetCaptionPendingDrop({ restoreComposite: false });
    ["#text-color-custom-panel", "#accent-color-custom-panel"].forEach((s) => { const p = $(s); if (p) p.hidden = true; });
    ["#text-color-custom-toggle", "#accent-color-custom-toggle"].forEach((s) => { const b = $(s); if (b) b.setAttribute("aria-expanded", "false"); });
    const spWrap = $("#post-caption-sprites");
    if (spWrap) { spWrap.hidden = true; spWrap.textContent = ""; }
    const hbWrap = $("#post-caption-hitboxes");
    if (hbWrap) hbWrap.textContent = "";
    const ovEl = $("#post-caption-overlay");
    if (ovEl) { ovEl.hidden = true; ovEl.textContent = ""; }

    _setCaptionEditingLocked(false);
    clearInlineModalError("caption-inline-error");
    const coverUrl = _getWorkCaptionCoverUrl(w.item);
    const capImg = $("#post-caption-img");
    if (capImg) {
      if (coverUrl) capImg.src = coverUrl;
      else capImg.removeAttribute("src");
    }

    syncCaptionBatchUI();

    renderCaptionPhraseCats();
    renderCaptionPhrases();
    openDialogModal(capDlg);
    syncPostCaptionModal(true, 0);
  }

  function syncPostCaptionModal(refreshPreview = false, debounceMs = 140) {
    if (isApplyingCaption || state.isApplyingCaption) return;
    const draft = state.postCapDraft;
    if (!draft) return;
    const layer = getActiveCaptionLayer();
    if (!layer) return;
    const isPrimary = state.postCapActiveLayerIndex === 0;
    const meta = getCaptionStyleMeta(layer.style);

    state.postCapStyle = draft.style;
    state.postCapText = draft.text;

    renderCaptionLayerBar();
    const extras = Array.isArray(draft.extraLayers) ? draft.extraLayers : [];
    const hasExtraActive = extras.some((l) => l && l.style !== "none");
    if (state.postCapActiveLayerIndex === 0 && draft.style === "none" && hasExtraActive && !lastPrimaryWasNone) {
      showToast("主层已设为无配字，其他文字图层仍会保留；如需全部清空请点「恢复无字」");
    }
    lastPrimaryWasNone = draft.style === "none";
    const layerTag = $("#caption-editing-layer-label");
    if (layerTag) {
      const hasMultiple = extras.length >= 1;
      if (state.postCapActiveLayerIndex === 0 && draft.style === "none" && hasExtraActive) {
        layerTag.hidden = false;
        layerTag.textContent = "主层无配字 · 仍保留其他图层";
      } else {
        layerTag.hidden = !hasMultiple;
        layerTag.textContent = `文字 ${state.postCapActiveLayerIndex + 1}`;
      }
    }

    const origBtn = $("#toggle-caption-orig-btn");
    if (origBtn) {
      origBtn.setAttribute("aria-pressed", String(state.postCapShowOrig));
      origBtn.classList.toggle("active", state.postCapShowOrig);
    }

    $$("[data-post-cap]").forEach((b) => {
      const sid = b.dataset.postCap;
      const active = sid === layer.style;
      b.classList.toggle("active", active);
      b.setAttribute("aria-pressed", String(active));
      b.disabled = !isPrimary && !isOverlayCaptionStyle(sid);
    });

    const inputPair = $("#post-caption-input-pair");
    const mainTag = $("#post-caption-main-tag");
    const subWrap = $("#post-caption-sub-wrap");
    const subInput = $("#post-caption-sub-input");
    const showSub = isPrimary && meta.supportsSubText;
    if (inputPair) inputPair.classList.toggle("is-dual", showSub);
    if (mainTag) {
      mainTag.hidden = !showSub;
      if (showSub) {
        mainTag.textContent = layer.style === "meme_duet" ? "上句" : layer.style === "polaroid" ? "主文" : "主句";
      }
    }
    const inputEl = $("#post-caption-input");
    if (inputEl) {
      inputEl.maxLength = isPrimary ? 160 : 120;
      inputEl.rows = showSub ? 1 : 2;
      if (inputEl.value !== layer.text) inputEl.value = layer.text;
      if (layer.style === "none") {
        inputEl.placeholder = "输入配字内容…";
      } else {
        inputEl.placeholder = meta.sampleText ? `如：${meta.sampleText}` : "输入配字内容…";
      }
    }
    const inputLabel = $("#post-caption-input-label");
    if (inputLabel) inputLabel.textContent = "配字内容";
    if (subWrap) subWrap.hidden = !showSub;
    if (showSub && subInput) {
      if (subInput.value !== draft.subText) subInput.value = draft.subText;
      subInput.placeholder = meta.sampleSubText ? `如：${meta.sampleSubText}` : (meta.subPlaceholder || "副文案");
      const subLabel = $("#post-caption-sub-label");
      if (subLabel) {
        subLabel.textContent = layer.style === "meme_duet" ? "下句" : layer.style === "polaroid" ? "落款" : "副句";
      }
    }

    const selInfo = layer.style === "none" ? null : getActiveSelectionScaleInfo();
    const fontRow = $("#post-caption-font-row");
    if (fontRow) fontRow.classList.toggle("is-partial-scope", Boolean(selInfo));
    $$("[data-cap-font]").forEach((b) => {
      const active = selInfo
        ? (!selInfo.mixedFont && b.dataset.capFont === selInfo.effectiveFont)
        : (b.dataset.capFont === layer.fontFamily);
      b.setAttribute("aria-pressed", String(active));
      b.classList.toggle("active", active);
    });

    const boldBtn = $("#post-caption-bold-btn");
    if (boldBtn) {
      const isBoldActive = selInfo ? selInfo.allBold : Boolean(layer.fontBold);
      boldBtn.classList.toggle("is-partial-scope", Boolean(selInfo));
      boldBtn.setAttribute("aria-pressed", String(isBoldActive));
      boldBtn.classList.toggle("active", isBoldActive);
    }

    $$("[data-cap-align]").forEach((b) => {
      const active = b.dataset.capAlign === layer.align;
      b.setAttribute("aria-pressed", String(active));
      b.classList.toggle("active", active);
    });

    const isOverlayLayer = isOverlayCaptionStyle(layer.style);
    const dirBtn = $("#post-caption-dir-btn");
    if (dirBtn) {
      const isVert = layer.textDir === "vertical" && isOverlayLayer;
      dirBtn.disabled = !isOverlayLayer;
      dirBtn.setAttribute("aria-pressed", String(isVert));
      dirBtn.classList.toggle("active", isVert);
    }
    const formatToolbar = $("#caption-format-toolbar");
    if (formatToolbar && formatToolbar.querySelector("button[tabindex]")) {
      formatToolbar.querySelectorAll("button[disabled]").forEach((b) => { b.tabIndex = -1; });
      if (!formatToolbar.querySelector("button:not([disabled])[tabindex='0']")) {
        const firstEnabled = formatToolbar.querySelector("button:not([disabled])");
        if (firstEnabled) firstEnabled.tabIndex = 0;
      }
    }

    renderCaptionSpanChips();

    const inspector = $("#post-caption-inspector");
    const hideInspector = layer.style === "none";
    if (inspector) inspector.hidden = hideInspector;
    if (hideInspector) {
      state.postCapSelection = null;
      closeCaptionFlyouts();
    } else {
      const scopeEl = $("#post-caption-scale-scope");
      const scopeTxt = $("#post-caption-scale-scope-text");
      if (scopeEl && scopeTxt) {
        if (selInfo) {
          const shortSnip = Array.from(selInfo.snippet).slice(0, 6).join("") + (cpLen(selInfo.snippet) > 6 ? "…" : "");
          scopeTxt.textContent = `局部「${shortSnip}」`;
          scopeEl.hidden = false;
        } else {
          scopeEl.hidden = true;
        }
      }

      const maxScalePct = selInfo ? 220 : 200;
      const scaleInput = $("#post-caption-scale");
      const rawScalePct = selInfo ? selInfo.visualPct : Math.round((Number(layer.fontScale) || 1) * 100);
      const scalePct = Math.max(50, Math.min(maxScalePct, rawScalePct));
      if (scaleInput) {
        scaleInput.max = String(maxScalePct);
        scaleInput.value = String(scalePct);
        syncRangeTrackVars(scaleInput);
      }
      const scaleVal = $("#post-caption-scale-val");
      if (scaleVal) scaleVal.textContent = `${scalePct}%`;

      const strokeInput = $("#post-caption-stroke");
      const rawStroke = _toFiniteCaptionNum(layer.strokeScale, meta.defaultStrokeScale ?? 0);
      const strokePct = Math.max(0, Math.min(250, Math.round(rawStroke * 100)));
      if (strokeInput) {
        strokeInput.value = String(strokePct);
        syncRangeTrackVars(strokeInput);
      }
      const strokeVal = $("#post-caption-stroke-val");
      if (strokeVal) strokeVal.textContent = `${strokePct}%`;

      const posWrap = $("#post-caption-pos-wrap");
      if (posWrap) posWrap.hidden = !isOverlayLayer;
      renderCaptionPosGrid();

      const tailWrap = $("#post-caption-tail-wrap");
      if (tailWrap) tailWrap.hidden = layer.style !== "bubble";
      $$("[data-cap-tail]").forEach((b) => {
        const isAct = b.dataset.capTail === (layer.tailDir || "down-left");
        b.classList.toggle("active", isAct);
        b.setAttribute("aria-pressed", String(isAct));
      });

      const frameWrap = $("#post-caption-frame-mode-wrap");
      const showFrameMode = isPrimary && FRAME_MODE_STYLE_IDS.has(layer.style);
      if (frameWrap) frameWrap.hidden = !showFrameMode;
      $$("[data-cap-frame-mode]").forEach((b) => {
        const active = b.dataset.capFrameMode === (draft.frameMode === "overlay" ? "overlay" : "append");
        b.setAttribute("aria-pressed", String(active));
        b.classList.toggle("active", active);
      });

      renderCaptionColorGrids();

      const opRow = $("#post-caption-opacity-row");
      const hideOpacity =
        layer.style === "topstroke" ||
        layer.style === "meme_duet" ||
        (isPrimary && FRAME_MODE_STYLE_IDS.has(layer.style) && draft.frameMode !== "overlay");
      if (opRow) opRow.hidden = hideOpacity;
      const opInput = $("#post-caption-opacity");
      const opPct = Math.max(0, Math.min(100, Math.round(_toFiniteCaptionNum(layer.bgOpacity, meta.defaultBgOpacity) * 100)));
      if (opInput) {
        opInput.value = String(opPct);
        syncRangeTrackVars(opInput);
      }
      const opVal = $("#post-caption-opacity-val");
      if (opVal) opVal.textContent = `${opPct}%`;
    }

    if (refreshPreview) scheduleCaptionPreview(debounceMs);
    else renderCaptionHitboxes(state.postCapPreviewBoxes);
  }

  async function applyCaptionFromDialog(forceClear = false) {
    if (!state.postCapTargetId || isApplyingCaption || state.isApplyingCaption || !state.postCapDraft) return;
    const targetId = state.postCapTargetId;
    const applyBtn = $("#apply-post-caption-btn");
    const clearBtn = $("#clear-post-caption-btn");
    const closeBtns = $$('[data-close-dialog="post-caption-dialog"]');
    const applySpan = applyBtn?.querySelector("span") || applyBtn;
    const prevBtnText = applySpan ? applySpan.textContent : "";
    let transcodeIncremented = false;
    let applySucceeded = false;
    let shouldCloseAfterApply = false;
    let postApplySyncIds = null;
    let postApplyToastMsg = "";

    try {
      _setApplyingCaption(true);
      _setCaptionEditingLocked(true);
      // UP-48: Immediately abort any debounced/in-flight preview before applying
      cancelCaptionPreview();
      clearInlineModalError("caption-inline-error");

      const batchIds = getLivePostCapBatchIds();
      const useBatch = Boolean(state.postCapApplyAll && batchIds.length >= 2);
      if (applyBtn) applyBtn.disabled = true;
      if (clearBtn) clearBtn.disabled = true;
      closeBtns.forEach((b) => { b.disabled = true; });
      if (applySpan) applySpan.textContent = "正在合成…";

      const payload = forceClear
        ? { captionStyle: "none", captionText: "", captionConfig: null }
        : buildPayloadFromDraft(state.postCapDraft);
      const hasVideoTarget = useBatch
        ? batchIds.some((id) => isVideoWork(findWorkById(id)?.item))
        : isVideoWork(findWorkById(targetId)?.item);
      if (hasVideoTarget) {
        state.activeTranscodeCount += 1;
        transcodeIncremented = true;
        acquireWakeLockIfEnabled();
      }

      if (useBatch) {
        const res = await apiJson("/api/works/batch-caption", {
          method: "POST",
          timeoutMs: hasVideoTarget ? 180000 : 60000,
          body: JSON.stringify({ workIds: batchIds, ...payload }),
        });
        const items = Array.isArray(res?.items) ? res.items : [];
        items.forEach((updatedItem) => {
          if (!updatedItem || !updatedItem.id) return;
          const w = findWorkById(updatedItem.id);
          if (w) _assignSafeCaptionProps(w.item, updatedItem);
        });
        const updatedCount = _toFiniteCaptionNum(res?.updated, items.length);
        const skippedIds = Array.isArray(res?.skippedIds) ? res.skippedIds : [];
        if (updatedCount === 0) {
          const msg = skippedIds.length > 0
            ? `未能更新任何作品（${skippedIds.length} 张作品已不存在或已跳过）`
            : "未能更新任何作品，请确认所选作品仍存在后重试";
          setInlineModalError("caption-inline-error", msg);
          showToast(msg);
          return;
        }
        lastMultiStageSig = "";
        lastWorksRenderSig = "";
        renderHistory();
        syncStudioUI();
        if ($("#work-detail-dialog")?.open) {
          state.detailShowOrig = false;
          syncWorkDetailDialog();
        }
        applySucceeded = true;
        shouldCloseAfterApply = state.postCapTargetId === targetId;
        postApplySyncIds = items.filter((it) => it && it.id).map((it) => it.id);
        const skipNote = skippedIds.length > 0 ? `（另有 ${skippedIds.length} 张已跳过）` : "";
        postApplyToastMsg = payload.captionConfig
          ? `已批量为 ${updatedCount} 张作品合成配字${skipNote}`
          : `已批量清除 ${updatedCount} 张作品的配字${skipNote}`;
      } else {
        const updated = await apiJson(`/api/works/${encodeURIComponent(targetId)}/caption`, {
          method: "POST",
          timeoutMs: hasVideoTarget ? 180000 : 60000,
          body: JSON.stringify(payload),
        });
        const resolvedId = updated?.id || targetId;
        const w = findWorkById(resolvedId);
        if (w && updated && typeof updated === "object") _assignSafeCaptionProps(w.item, updated);
        lastMultiStageSig = "";
        lastWorksRenderSig = "";
        renderHistory();
        syncStudioUI();
        if ($("#work-detail-dialog")?.open) {
          state.detailShowOrig = false;
          syncWorkDetailDialog();
        }
        applySucceeded = true;
        shouldCloseAfterApply = state.postCapTargetId === targetId;
        postApplySyncIds = [resolvedId];
        if (updated && isVideoWork(updated)) {
          postApplyToastMsg = updated.captionedVideo ? "已合成视频配字（下载即为带字视频）" : "已清除视频配字";
        } else {
          postApplyToastMsg = updated?.captionedImage ? "已合成后期配字（下载即为带字成图）" : "已清除后期配字";
        }
      }
    } catch (err) {
      // CS-UX-13: Show persistent inline modal error with retry action!
      const errMsg = err?.message || "合成配字失败，请重试";
      if (state.postCapTargetId === targetId && $("#post-caption-dialog")?.open) {
        setInlineModalError("caption-inline-error", errMsg, {
          retryLabel: "重试",
          onRetry: () => applyCaptionFromDialog(forceClear),
        });
      }
      showToast(errMsg);
    } finally {
      _setApplyingCaption(false);
      _setCaptionEditingLocked(false);
      if (transcodeIncremented) {
        state.activeTranscodeCount = Math.max(0, state.activeTranscodeCount - 1);
        releaseWakeLockIfIdle();
      }
      if (applyBtn) applyBtn.disabled = false;
      if (clearBtn) clearBtn.disabled = false;
      closeBtns.forEach((b) => { b.disabled = false; });
      if (applySpan && prevBtnText) applySpan.textContent = prevBtnText;
      if (state.postCapPendingCloseAfterApply) {
        state.postCapPendingCloseAfterApply = false;
        state.postCapTargetId = null;
        state.postCapBatchIds = [];
        state.postCapSelection = null;
        if ($("#post-caption-dialog")?.open) {
          closeDialogSmooth($("#post-caption-dialog"), { force: true });
        }
      } else if (!shouldCloseAfterApply && $("#post-caption-dialog")?.open && state.postCapTargetId === targetId) {
        syncCaptionBatchUI({ preserveError: true });
      }
    }
    if (shouldCloseAfterApply && state.postCapTargetId === targetId) {
      closeDialogSmooth($("#post-caption-dialog"), { force: true });
    }
    if (applySucceeded) {
      if (postApplySyncIds && typeof broadcastSyncEvent === "function") {
        broadcastSyncEvent("sessions_changed", { workIds: postApplySyncIds });
      }
      if (postApplyToastMsg) showToast(postApplyToastMsg);
    }
  }

