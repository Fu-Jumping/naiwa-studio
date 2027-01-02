"use strict";

  // =========================================================================
  // Toast (Top-Layer Stacked Queue Safe & Error-Card Aware!) & Dialog Helpers
  // =========================================================================
  const TOAST_MAX_STACK = 3;
  const toastItems = [];
  let toastUidSeq = 1;
  const openDialogStack = [];
  const dialogOpenerMap = new WeakMap();

  function getTopmostOpenDialog() {
    for (let i = openDialogStack.length - 1; i >= 0; i--) {
      if (openDialogStack[i]?.open) return openDialogStack[i];
      openDialogStack.splice(i, 1);
    }
    const allOpen = $$("dialog.app-dialog[open]");
    return allOpen.length ? allOpen[allOpen.length - 1] : null;
  }

  function _getEffectiveTopmostDialog() {
    const allOpen = $$("dialog.app-dialog[open]");
    if (!allOpen.length) return null;
    for (let i = allOpen.length - 1; i >= 0; i--) {
      if (!openDialogStack.includes(allOpen[i])) return allOpen[i];
    }
    return getTopmostOpenDialog();
  }

  function _restoreDialogFocus(dialog) {
    const opener = dialogOpenerMap.get(dialog);
    dialogOpenerMap.delete(dialog);
    if (!opener || !opener.isConnected || opener.disabled) return;
    const active = document.activeElement;
    if (active && active !== document.body && active !== document.documentElement) return;
    const topDlg = _getEffectiveTopmostDialog();
    if (topDlg && !topDlg.contains(opener)) return;
    if (typeof opener.getClientRects === "function" && opener.getClientRects().length === 0) return;
    try { opener.focus({ preventScroll: true }); } catch (_) { try { opener.focus(); } catch (__) {} }
  }

  function openDialogModal(dialog) {
    if (!dialog || dialog.open) return;
    const prevActive = document.activeElement;
    if (
      prevActive &&
      prevActive !== document.body &&
      prevActive !== document.documentElement &&
      !dialog.contains(prevActive)
    ) {
      dialogOpenerMap.set(dialog, prevActive);
    } else {
      dialogOpenerMap.delete(dialog);
    }
    const idx = openDialogStack.indexOf(dialog);
    if (idx >= 0) openDialogStack.splice(idx, 1);
    openDialogStack.push(dialog);
    dialog.showModal();
    restoreToastHost();
  }

  function _dismissToastById(id) {
    const idx = toastItems.findIndex((t) => t.id === id);
    if (idx < 0) return;
    const item = toastItems[idx];
    clearTimeout(item.timer);
    toastItems.splice(idx, 1);
    _renderToastStack();
  }

  function _renderToastStack() {
    const toast = $("#app-toast");
    if (!toast) return;
    const topDlg = _getEffectiveTopmostDialog();
    const host = topDlg || $("#toast-region");
    if (host && toast.parentElement !== host) {
      host.appendChild(toast);
    }
    toast.style.marginBlockStart = "";

    if (toastItems.length === 0) {
      toast.querySelector(".toast-stack-extras")?.remove();
      try { if (toast.matches(":popover-open")) toast.hidePopover?.(); } catch (_) {}
      return;
    }

    const primary = toastItems[0];
    const msgEl = $("#toast-message");
    if (msgEl) msgEl.textContent = primary.msg;
    const actBtn = $("#toast-action-btn");
    if (actBtn) {
      if (primary.actionLabel && primary.onAction) {
        actBtn.textContent = primary.actionLabel;
        actBtn.hidden = false;
        actBtn.onclick = () => {
          const fn = primary.onAction;
          _dismissToastById(primary.id);
          fn();
        };
      } else {
        actBtn.hidden = true;
        actBtn.onclick = null;
      }
    }

    // Wire primary close button cleanly to dequeue head instead of wiping entire stack
    const headClose = toast.querySelector('button[popovertargetaction="hide"]');
    if (headClose && !headClose.dataset.stackBound) {
      headClose.dataset.stackBound = "1";
      headClose.addEventListener("click", (ev) => {
        ev.preventDefault();
        if (toastItems.length > 0) _dismissToastById(toastItems[0].id);
      });
    }

    let extras = toast.querySelector(".toast-stack-extras");
    if (toastItems.length > 1) {
      if (!extras) {
        extras = document.createElement("div");
        extras.className = "toast-stack-extras";
        extras.style.cssText = "display:flex;flex-direction:column;gap:6px;margin-block-start:6px;inline-size:100%;grid-column:1 / -1;border-block-start:1px solid var(--border);padding-block-start:6px;";
        toast.appendChild(extras);
      }
      extras.textContent = "";
      toastItems.slice(1).forEach((item) => {
        const row = document.createElement("div");
        row.className = "toast-stack-item";
        row.style.cssText = "display:flex;align-items:center;gap:8px;font-size:12.5px;min-inline-size:0;";
        const dot = document.createElement("span");
        dot.className = "toast-dot";
        dot.setAttribute("aria-hidden", "true");
        const msgSpan = document.createElement("span");
        msgSpan.className = "toast-message";
        msgSpan.style.flex = "1";
        msgSpan.textContent = item.msg;
        row.append(dot, msgSpan);
        if (item.actionLabel && item.onAction) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "toast-action-btn";
          btn.textContent = item.actionLabel;
          btn.addEventListener("click", () => {
            const fn = item.onAction;
            _dismissToastById(item.id);
            fn();
          });
          row.appendChild(btn);
        }
        const rm = document.createElement("button");
        rm.type = "button";
        rm.className = "icon-btn icon-btn-sm";
        rm.setAttribute("aria-label", "关闭提示");
        rm.innerHTML = '<i class="ph ph-x" aria-hidden="true"></i>';
        rm.addEventListener("click", () => _dismissToastById(item.id));
        row.appendChild(rm);
        extras.appendChild(row);
      });
      toast.style.flexWrap = "wrap";
    } else if (extras) {
      extras.remove();
      toast.style.flexWrap = "";
    }

    try {
      if (!toast.matches(":popover-open")) toast.showPopover?.();
    } catch (_) {}
  }

  function _scheduleToastDismiss(item, delayMs) {
    clearTimeout(item.timer);
    item.timer = setTimeout(() => {
      const toast = $("#app-toast");
      if (toast && toast.contains(document.activeElement)) {
        _scheduleToastDismiss(item, 2500);
        return;
      }
      _dismissToastById(item.id);
    }, delayMs);
  }

  function showToast(msg, actionLabel, onAction, options = {}) {
    const cleanMsg = String(msg || "").trim();
    if (!cleanMsg) return;
    // Skip duplicate plain toast when the same text is already shown on visible #studio-error-card (CS-EDGE-08)
    const errCard = $("#studio-error-card");
    const errMsgEl = $("#studio-error-msg");
    if (
      !actionLabel &&
      !options.forceToast &&
      !_getEffectiveTopmostDialog() &&
      errCard &&
      !errCard.hidden &&
      errMsgEl &&
      String(errMsgEl.textContent || "").trim() === cleanMsg
    ) {
      return;
    }

    // De-duplicate exact active message by refreshing its timer and action callback
    const existing = toastItems.find((t) => t.msg === cleanMsg && t.actionLabel === (actionLabel || ""));
    if (existing) {
      existing.onAction = typeof onAction === "function" ? onAction : null;
      existing.duration = actionLabel ? 8000 : (options.durationMs || 4400);
      _scheduleToastDismiss(existing, existing.duration);
      _renderToastStack();
      return;
    }

    const item = {
      id: toastUidSeq++,
      msg: cleanMsg,
      actionLabel: actionLabel || "",
      onAction: typeof onAction === "function" ? onAction : null,
      duration: actionLabel ? 8000 : (options.durationMs || 4400),
      timer: null,
    };

    if (toastItems.length >= TOAST_MAX_STACK) {
      // Never evict an action toast in favor of a plain info toast (CS-UX-13)
      const plainIdx = toastItems.findIndex((t) => !t.actionLabel);
      const evictIdx = plainIdx >= 0 ? plainIdx : (item.actionLabel ? 0 : -1);
      if (evictIdx < 0) {
        if (typeof document.ariaNotify === "function") document.ariaNotify(cleanMsg);
        else if ($("#sr-live")) $("#sr-live").textContent = cleanMsg;
        return;
      }
      clearTimeout(toastItems[evictIdx].timer);
      toastItems.splice(evictIdx, 1);
    }

    toastItems.push(item);
    _scheduleToastDismiss(item, item.duration);

    _renderToastStack();
    if (typeof document.ariaNotify === "function") document.ariaNotify(cleanMsg);
    else if ($("#sr-live")) $("#sr-live").textContent = cleanMsg;
  }

  function _ensureInlineModalErrorStructure(el, elId) {
    let icon = el.querySelector(":scope > i.ph-warning-circle");
    if (!icon) {
      icon = document.createElement("i");
      icon.className = "ph ph-warning-circle";
      icon.setAttribute("aria-hidden", "true");
      el.prepend(icon);
    }
    let msgSpan = el.querySelector(".dialog-inline-error-msg");
    if (!msgSpan) {
      msgSpan = document.createElement("span");
      msgSpan.className = "dialog-inline-error-msg";
      icon.after(msgSpan);
    }
    let actions = el.querySelector(".dialog-inline-error-actions");
    if (!actions) {
      actions = document.createElement("div");
      actions.className = "dialog-inline-error-actions";
      el.appendChild(actions);
    }
    let closeBtn = actions.querySelector("[data-dismiss-inline-error]");
    if (!closeBtn) {
      closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "icon-btn icon-btn-sm icon-btn-bordered";
      closeBtn.dataset.dismissInlineError = elId;
      closeBtn.setAttribute("aria-label", "关闭错误提示");
      closeBtn.innerHTML = '<i class="ph ph-x" aria-hidden="true"></i>';
      closeBtn.addEventListener("click", () => clearInlineModalError(elId));
      actions.appendChild(closeBtn);
    }
    return { msgSpan, actions, closeBtn };
  }

  function setInlineModalError(elId, message, { actionLabel = "", onAction = null, retryLabel = "", onRetry = null } = {}) {
    const el = document.getElementById(elId);
    if (!el) return;
    const { msgSpan, actions, closeBtn } = _ensureInlineModalErrorStructure(el, elId);
    msgSpan.textContent = String(message || "");
    actions.querySelectorAll('[data-dyn-inline-btn="1"]').forEach((btn) => btn.remove());
    const staticSettingsBtn = actions.querySelector("[data-inline-error-settings]");
    if (staticSettingsBtn) staticSettingsBtn.hidden = true;
    if (retryLabel && typeof onRetry === "function") {
      const rBtn = document.createElement("button");
      rBtn.type = "button";
      rBtn.className = "mini-action-btn";
      rBtn.dataset.dynInlineBtn = "1";
      rBtn.textContent = retryLabel;
      rBtn.addEventListener("click", onRetry);
      actions.insertBefore(rBtn, closeBtn);
    }
    if (actionLabel && typeof onAction === "function") {
      const aBtn = document.createElement("button");
      aBtn.type = "button";
      aBtn.className = "mini-action-btn";
      aBtn.dataset.dynInlineBtn = "1";
      aBtn.textContent = actionLabel;
      aBtn.addEventListener("click", onAction);
      actions.insertBefore(aBtn, closeBtn);
    }
    el.hidden = false;
  }

  function clearInlineModalError(elId) {
    const el = document.getElementById(elId);
    if (!el) return;
    el.hidden = true;
    const msgSpan = el.querySelector(".dialog-inline-error-msg");
    if (msgSpan) msgSpan.textContent = "";
    el.querySelectorAll('[data-dyn-inline-btn="1"]').forEach((btn) => btn.remove());
    const staticSettingsBtn = el.querySelector("[data-inline-error-settings]");
    if (staticSettingsBtn) staticSettingsBtn.hidden = true;
  }

  function restoreToastHost() {
    const toast = $("#app-toast");
    const region = $("#toast-region");
    if (!toast || !region) return;
    const topDlg = _getEffectiveTopmostDialog();
    const host = topDlg || region;
    if (toast.parentElement !== host) {
      const wasOpen = toast.matches(":popover-open");
      host.appendChild(toast);
      if (wasOpen && toastItems.length > 0) {
        try { toast.showPopover?.(); } catch (_) {}
      }
    }
  }

  let supportsDisplayTransition;
  function canTransitionDisplay() {
    if (supportsDisplayTransition !== undefined) return supportsDisplayTransition;
    if (!window.CSS?.supports?.("transition-behavior", "allow-discrete") || !document.body) return false;
    const probe = document.createElement("div");
    probe.style.cssText = "transition: display 1s allow-discrete !important; display: block;";
    document.body.appendChild(probe);
    getComputedStyle(probe).display;
    probe.style.display = "none";
    supportsDisplayTransition = getComputedStyle(probe).display === "block";
    probe.remove();
    return supportsDisplayTransition;
  }

  function closeDialogSmooth(dialog, opts = {}) {
    if (!dialog || !dialog.open) return Promise.resolve();
    if (
      dialog.id === "post-caption-dialog" &&
      !opts?.force &&
      (Boolean(state?.isApplyingCaption) ||
        (typeof isApplyingCaption !== "undefined" && Boolean(isApplyingCaption)))
    ) {
      return Promise.resolve();
    }
    if (
      dialog.id === "custom-char-dialog" &&
      !opts?.force &&
      typeof isSavingCustomChar !== "undefined" &&
      Boolean(isSavingCustomChar)
    ) {
      showToast("正在保存自创角色，请稍候完成后再关闭");
      return Promise.resolve();
    }
    if (matchMedia("(prefers-reduced-motion: reduce)").matches || !canTransitionDisplay()) {
      dialog.close();
      restoreToastHost();
      return Promise.resolve();
    }
    return new Promise((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        dialog.removeEventListener("transitionend", onEnd);
        clearTimeout(fallback);
        restoreToastHost();
        resolve();
      };
      const onEnd = (e) => { if (e.target === dialog) finish(); };
      dialog.addEventListener("transitionend", onEnd);
      const fallback = setTimeout(finish, 340);
      dialog.close();
    });
  }

  function setupDialogsAndPopovers() {
    $$("dialog.app-dialog").forEach((dialog) => {
      dialog.addEventListener("cancel", (e) => {
        if (
          dialog.id === "post-caption-dialog" &&
          (Boolean(state?.isApplyingCaption) ||
            (typeof isApplyingCaption !== "undefined" && Boolean(isApplyingCaption)))
        ) {
          e.preventDefault();
          e.stopImmediatePropagation();
          showToast("正在合成配字，请稍候完成后再关闭");
          return;
        }
        if (
          dialog.id === "custom-char-dialog" &&
          typeof isSavingCustomChar !== "undefined" &&
          Boolean(isSavingCustomChar)
        ) {
          e.preventDefault();
          e.stopImmediatePropagation();
          showToast("正在保存自创角色，请稍候完成后再关闭");
          return;
        }
        if (typeof isImeConfirmGuardActive === "function" && isImeConfirmGuardActive(e, document.activeElement)) {
          e.preventDefault();
          e.stopImmediatePropagation();
        }
      });
      dialog.addEventListener("close", () => {
        const idx = openDialogStack.indexOf(dialog);
        if (idx >= 0) openDialogStack.splice(idx, 1);
        restoreToastHost();
        _restoreDialogFocus(dialog);
      });
      if ("closedBy" in dialog || dialog.getAttribute("closedby") === "none") return;
      let pointerDownOnBackdrop = false;
      dialog.addEventListener("pointerdown", (e) => {
        pointerDownOnBackdrop = e.target === dialog;
      });
      dialog.addEventListener("click", (e) => {
        if (e.target === dialog && pointerDownOnBackdrop) closeDialogSmooth(dialog);
        pointerDownOnBackdrop = false;
      });
    });

    $$("[data-close-dialog]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.dataset.closeDialog;
        const dlg = id ? document.getElementById(id) : btn.closest("dialog");
        closeDialogSmooth(dlg);
      });
    });

    const supportsAnchor = CSS.supports("position-area", "block-start");
    const activePopoverTriggers = new Map();
    let dynAnchorUid = 1;

    const positionPopoverFallback = (pop, trigger) => {
      if (!pop || !trigger) return;
      const r = trigger.getBoundingClientRect();
      const pw = pop.offsetWidth || Math.min(350, window.innerWidth - 24);
      const ph = pop.offsetHeight || 240;
      const left = Math.max(12, Math.min(r.left, window.innerWidth - pw - 12));
      const preferAbove = !pop.classList.contains("wb-popover");
      let top = preferAbove ? r.top - ph - 8 : r.bottom + 8;
      if (top < 52) top = Math.min(window.innerHeight - ph - 12, r.bottom + 8);
      if (top + ph > window.innerHeight - 12) top = Math.max(52, r.top - ph - 8);
      pop.style.position = "fixed";
      pop.style.left = `${Math.round(left)}px`;
      pop.style.top = `${Math.round(top)}px`;
    };

    document.addEventListener("click", (e) => {
      const trigger = e.target.closest?.("[popovertarget]:not([popovertargetaction='hide'])");
      if (!trigger) return;
      const popId = trigger.getAttribute("popovertarget");
      const pop = popId ? document.getElementById(popId) : null;
      if (!pop || !pop.classList.contains("anchored-popover")) return;
      if (!trigger.id) trigger.id = `pop-dyn-trig-${dynAnchorUid++}`;
      activePopoverTriggers.set(pop.id, trigger);
      if (supportsAnchor) {
        const anchorName = `--anchor-${trigger.id}`;
        trigger.style.anchorName = anchorName;
        pop.style.positionAnchor = anchorName;
      }
    }, true);

    $$("[popover].anchored-popover").forEach((pop) => {
      if (!pop.id) return;
      pop.addEventListener("toggle", (e) => {
        const isOpen = e.newState === "open";
        $$(`[popovertarget="${pop.id}"]`).forEach((t) => t.setAttribute("aria-expanded", "false"));
        const savedTrigger = activePopoverTriggers.get(pop.id);
        const activeTrigger = (savedTrigger && savedTrigger.isConnected)
          ? savedTrigger
          : $(`[popovertarget="${pop.id}"]`);
        if (isOpen && activeTrigger) {
          activeTrigger.setAttribute("aria-expanded", "true");
          if (!supportsAnchor) positionPopoverFallback(pop, activeTrigger);
        }
      });
    });

    // Pre-assign initial anchor names for static triggers
    $$("[popovertarget]:not([popovertargetaction='hide'])").forEach((trigger) => {
      const pop = document.getElementById(trigger.getAttribute("popovertarget"));
      if (!pop || !pop.classList.contains("anchored-popover")) return;
      if (supportsAnchor && trigger.id && !pop.style.positionAnchor) {
        const anchorName = `--anchor-${trigger.id}`;
        trigger.style.anchorName = anchorName;
        pop.style.positionAnchor = anchorName;
      }
    });
  }

  function applyCaptionOverlay(el, item) {
    if (!el) return;
    if (item && item.captionedImage && el.dataset.skipIfRendered === "true") {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    const cfg = item?.captionConfig && typeof item.captionConfig === "object" ? item.captionConfig : null;
    let style = cfg?.style || item?.captionStyle || "none";
    let text = String(cfg?.text !== undefined && cfg?.text !== null ? cfg.text : (item?.captionText || "")).trim();
    let subText = String(cfg?.subText || "").trim();
    if ((style === "none" || (!text && !(style === "meme_duet" && subText))) && Array.isArray(cfg?.extraLayers)) {
      const firstExtra = cfg.extraLayers.find((l) => l && l.style && l.style !== "none" && String(l.text || "").trim());
      if (firstExtra) {
        style = firstExtra.style;
        text = String(firstExtra.text || "").trim();
        subText = "";
      }
    }
    if (style === "none" || (!text && !(style === "meme_duet" && subText))) {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    el.hidden = false;
    el.dataset.style = style;
    el.textContent = "";
    if (style === "meme_duet") {
      const top = document.createElement("span");
      top.textContent = text;
      const bot = document.createElement("span");
      bot.textContent = subText;
      el.append(top, bot);
    } else if (subText && (style === "bottom_sub" || style === "blackbar" || style === "polaroid")) {
      el.textContent = text ? `${text}\n${subText}` : subText;
    } else {
      el.textContent = text;
    }
  }

  function renderConflictBanner() {
    const banner = $("#studio-conflict-banner");
    const list = $("#studio-conflict-list");
    if (!banner || !list) return;
    const sess = getActiveSession();
    const ctx = typeof getSessionConflict === "function"
      ? getSessionConflict(sess?.id || state.activeSessionId)
      : state.lastConflictContext;
    if (!ctx || !ctx.conflicts?.length || (sess && ctx.sessionId && ctx.sessionId !== sess.id)) {
      banner.hidden = true;
      list.textContent = "";
      return;
    }
    banner.hidden = false;
    list.textContent = "";
    const hasOverridePayload = Boolean(ctx.payload && typeof ctx.payload === "object" && Object.keys(ctx.payload).length > 0);
    ctx.conflicts.forEach((c) => {
      const row = document.createElement("div");
      row.className = "conflict-banner-item";
      const msgSpan = document.createElement("span");
      msgSpan.textContent = c.message;
      row.appendChild(msgSpan);
      if (c.override_key && hasOverridePayload) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "mini-action-btn";
        btn.textContent = c.override_label || "按原设置重画";
        btn.addEventListener("click", async () => {
          if (btn.disabled) return;
          btn.disabled = true;
          try {
            const targetSid = ctx.sessionId || sess?.id || state.activeSessionId || null;
            const prevCtx = typeof getSessionConflict === "function"
              ? getSessionConflict(targetSid)
              : state.lastConflictContext;
            const overridePayload = { ...ctx.payload, replaceActive: true, replaceSessionId: targetSid };
            if (c.override_key === "force_preset_lighting") overridePayload.forcePresetLighting = true;
            if (c.override_key === "use_base_quality") overridePayload.quality = "base";
            if (typeof setSessionConflict === "function") setSessionConflict(targetSid, null);
            else state.lastConflictContext = null;
            renderConflictBanner();
            const ok = await runRealGeneration(overridePayload);
            const curCtx = typeof getSessionConflict === "function"
              ? getSessionConflict(targetSid)
              : state.lastConflictContext;
            if (!ok && !curCtx) {
              if (typeof setSessionConflict === "function") setSessionConflict(targetSid, prevCtx);
              else state.lastConflictContext = prevCtx;
              renderConflictBanner();
            }
          } finally {
            if (btn.isConnected) btn.disabled = false;
          }
        });
        row.appendChild(btn);
      }
      list.appendChild(row);
    });
  }

