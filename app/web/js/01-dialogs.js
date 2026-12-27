"use strict";

  // =========================================================================
  // Toast (Top-Layer Nested-Dialog Stack Safe!) & Dialog Helpers
  // =========================================================================
  let toastTimer = null;
  const openDialogStack = [];

  function getTopmostOpenDialog() {
    for (let i = openDialogStack.length - 1; i >= 0; i--) {
      if (openDialogStack[i]?.open) return openDialogStack[i];
      openDialogStack.splice(i, 1);
    }
    const fallback = $$("dialog.app-dialog[open]");
    return fallback.length ? fallback[fallback.length - 1] : null;
  }

  function openDialogModal(dialog) {
    if (!dialog || dialog.open) return;
    const idx = openDialogStack.indexOf(dialog);
    if (idx >= 0) openDialogStack.splice(idx, 1);
    openDialogStack.push(dialog);
    dialog.showModal();
    restoreToastHost();
  }

  function showToast(msg, actionLabel, onAction) {
    const toast = $("#app-toast");
    if (!toast) return;
    // Reparent toast inside ACTUAL topmost open modal <dialog> (open-order stack, not DOM order!)
    const topDlg = getTopmostOpenDialog();
    const host = topDlg || $("#toast-region");
    if (host && toast.parentElement !== host) {
      host.appendChild(toast);
    }

    $("#toast-message").textContent = msg;
    const actBtn = $("#toast-action-btn");
    if (actionLabel && onAction) {
      actBtn.textContent = actionLabel;
      actBtn.hidden = false;
      actBtn.onclick = () => {
        toast.hidePopover?.();
        onAction();
      };
    } else {
      actBtn.hidden = true;
      actBtn.onclick = null;
    }
    try {
      if (toast.matches(":popover-open")) toast.hidePopover?.();
      toast.showPopover?.();
    } catch (_) {}
    if (typeof document.ariaNotify === "function") document.ariaNotify(msg);
    else $("#sr-live").textContent = msg;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      if (!toast.contains(document.activeElement)) toast.hidePopover?.();
    }, 4400);
  }

  function restoreToastHost() {
    const toast = $("#app-toast");
    const region = $("#toast-region");
    if (!toast || !region) return;
    const host = getTopmostOpenDialog() || region;
    if (toast.parentElement !== host) {
      const wasOpen = toast.matches(":popover-open");
      host.appendChild(toast);
      if (wasOpen) {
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

  function closeDialogSmooth(dialog) {
    if (!dialog || !dialog.open) return Promise.resolve();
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
      dialog.addEventListener("close", () => {
        const idx = openDialogStack.indexOf(dialog);
        if (idx >= 0) openDialogStack.splice(idx, 1);
        restoreToastHost();
      });
      if ("closedBy" in dialog) return;
      dialog.addEventListener("click", (e) => {
        if (e.target === dialog) closeDialogSmooth(dialog);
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
      pop.addEventListener("toggle", (e) => {
        const isOpen = e.newState === "open";
        $$(`[popovertarget="${pop.id}"]`).forEach((t) => t.setAttribute("aria-expanded", "false"));
        const activeTrigger = activePopoverTriggers.get(pop.id) || $(`[popovertarget="${pop.id}"]`);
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
    let text = String(cfg?.text !== undefined ? cfg.text : (item?.captionText || "")).trim();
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
    const ctx = state.lastConflictContext;
    const sess = getActiveSession();
    if (!ctx || !ctx.conflicts?.length || (sess && ctx.sessionId && ctx.sessionId !== sess.id)) {
      banner.hidden = true;
      list.textContent = "";
      return;
    }
    banner.hidden = false;
    list.textContent = "";
    ctx.conflicts.forEach((c) => {
      const row = document.createElement("div");
      row.className = "conflict-banner-item";
      const msgSpan = document.createElement("span");
      msgSpan.textContent = c.message;
      row.appendChild(msgSpan);
      if (c.override_key) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "mini-action-btn";
        btn.textContent = c.override_label || "按原设置重画";
        btn.addEventListener("click", async () => {
          const prevCtx = state.lastConflictContext;
          const overridePayload = { ...ctx.payload, replaceActive: true };
          if (c.override_key === "force_solid_bg") overridePayload.forceSolidBg = true;
          if (c.override_key === "force_preset_lighting") overridePayload.forcePresetLighting = true;
          if (c.override_key === "use_base_quality") overridePayload.quality = "base";
          state.lastConflictContext = null;
          renderConflictBanner();
          const ok = await runRealGeneration(overridePayload);
          if (!ok && !state.lastConflictContext) {
            state.lastConflictContext = prevCtx;
            renderConflictBanner();
          }
        });
        row.appendChild(btn);
      }
      list.appendChild(row);
    });
  }

