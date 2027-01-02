"use strict";

  // =========================================================================
  // Event Binding
  // =========================================================================
  let isCreatingSession = false;

  function bumpEnhanceToken() {
    enhanceToken += 1;
    const b1 = $("#enhance-btn");
    const b2 = $("#wb-enhance-btn");
    if (b1) b1.disabled = false;
    if (b2) b2.disabled = false;
  }

  // Create an empty creation session (free scene, no action/outfit) and make it active.
  // Returns false when another creation request is already in flight.
  async function startBlankCreation() {
    if (isCreatingSession) return false;
    isCreatingSession = true;
    try {
      const ch = getSelectedChars()[0] || characters[0];
      if (!ch) return false;
      const newSess = await apiJson("/api/sessions", {
        method: "POST",
        body: JSON.stringify({
          title: `新创作 · ${ch.name}`,
          creationType: state.creationType,
          charIds: [ch.id],
          genMode: "single",
          genCount: state.genCount || 1,
          styleMode: "world",
          worldId: state.worldId,
          ratio: state.ratio,
          scenePresetId: "free",
          actionPresetId: "none",
          outfitPresetId: "none",
          scene: "",
        }),
      });
      if (state.activeSessionId && typeof _saveSessionDraftSnapshot === "function") {
        _saveSessionDraftSnapshot(state.activeSessionId);
      }
      if (typeof registerPendingLocalSession === "function") registerPendingLocalSession(newSess);
      sessions.unshift(newSess);
      state.activeSessionId = newSess.id;
      bumpEnhanceToken();
      state.lastConflictContext = null;
      loadSessionIntoState(newSess);
      if (typeof broadcastSyncEvent === "function") {
        broadcastSyncEvent("sessions_changed", { sessionId: newSess.id });
      }
      return true;
    } finally {
      isCreatingSession = false;
    }
  }

  function isBlankSession(sess) {
    return Boolean(sess) && !(sess.runs || []).some((r) => (r.items || []).length > 0);
  }

  let _bgInstallWatchTimer = null;
  let _bgInstallWatchAbort = null;
  let _bgInstallWatchSeq = 0;
  let _bgInstallWatchFailCount = 0;
  let _isDialogInstallPollActive = () => false;

  function _buildDirtySettingsPreserveKeys({ dirtyLocal = false, dirtyCloud = false, dirtyVideo = false, ffDirty = false } = {}) {
    const preserveKeys = new Set();
    if (typeof SETTINGS_SECTION_KEYS === "object" && SETTINGS_SECTION_KEYS) {
      if (dirtyLocal) (SETTINGS_SECTION_KEYS.local || []).forEach((k) => preserveKeys.add(k));
      if (dirtyCloud) (SETTINGS_SECTION_KEYS.cloud || []).forEach((k) => preserveKeys.add(k));
      if (dirtyVideo) (SETTINGS_SECTION_KEYS.video || []).forEach((k) => preserveKeys.add(k));
    }
    if (ffDirty) preserveKeys.add("saved_ffmpeg_path");
    return preserveKeys;
  }

  function _mergeFreshSettingsPreservingInFlight(freshSettings, preserveKeys = null) {
    if (!freshSettings || typeof freshSettings !== "object") return serverSettings;
    if (typeof _mergeServerSettingsSafe === "function") {
      return _mergeServerSettingsSafe(freshSettings, { preserveKeys });
    }
    const preserveSet = preserveKeys instanceof Set
      ? preserveKeys
      : (Array.isArray(preserveKeys) ? new Set(preserveKeys) : null);
    const next = assignSafeProps({}, serverSettings);
    for (const [k, v] of Object.entries(freshSettings)) {
      if (FORBIDDEN_OBJ_KEYS.has(k)) continue;
      if (preserveSet && preserveSet.has(k)) continue;
      if (typeof _settingPatchInFlightCounts === "object" && _settingPatchInFlightCounts && (_settingPatchInFlightCounts[k] || 0) > 0) {
        continue;
      }
      next[k] = v;
    }
    serverSettings = next;
    return serverSettings;
  }

  function stopBackgroundInstallWatcher() {
    _bgInstallWatchSeq += 1;
    clearTimeout(_bgInstallWatchTimer);
    _bgInstallWatchTimer = null;
    _bgInstallWatchFailCount = 0;
    if (_bgInstallWatchAbort) {
      try { _bgInstallWatchAbort.abort(); } catch (_) {}
      _bgInstallWatchAbort = null;
    }
  }

  function syncInstallButtonsState(running) {
    const lBtn = $("#install-local-models-btn");
    const fBtn = $("#install-ffmpeg-btn");
    if (lBtn) lBtn.disabled = Boolean(running);
    if (fBtn) fBtn.disabled = Boolean(running);
  }

  function ensureBackgroundInstallWatcher() {
    if (!state.isLocalInstallRunning) return;
    if (_isDialogInstallPollActive()) return;
    if (_bgInstallWatchTimer || _bgInstallWatchAbort) return;
    const mySeq = ++_bgInstallWatchSeq;
    const tick = async () => {
      _bgInstallWatchTimer = null;
      if (mySeq !== _bgInstallWatchSeq || !state.isLocalInstallRunning) return;
      if (_isDialogInstallPollActive()) {
        stopBackgroundInstallWatcher();
        return;
      }
      const ac = new AbortController();
      _bgInstallWatchAbort = ac;
      try {
        const st = await apiJson("/api/setup/install-status", { signal: ac.signal, timeoutMs: 8000 });
        if (mySeq !== _bgInstallWatchSeq || ac.signal.aborted || !state.isLocalInstallRunning) return;
        _bgInstallWatchFailCount = 0;
        if (st && st.running) {
          if (typeof acquireWakeLockIfEnabled === "function") acquireWakeLockIfEnabled();
          _bgInstallWatchTimer = setTimeout(tick, 2500);
          return;
        }
        state.isLocalInstallRunning = false;
        if (!_isDialogInstallPollActive()) syncInstallButtonsState(false);
        if (typeof releaseWakeLockIfIdle === "function") releaseWakeLockIfIdle();
        const [freshSettings, freshEnv] = await Promise.all([
          apiJson("/api/settings", { timeoutMs: 10000 }).catch(() => null),
          apiJson("/api/setup/inspect", { timeoutMs: 10000 }).catch(() => null),
        ]);
        if (mySeq !== _bgInstallWatchSeq) return;
        const settingsDlgOpen = Boolean($("#settings-dialog")?.open);
        const dirtyLocal = settingsDlgOpen && typeof isSettingsDirty === "function" ? isSettingsDirty("local") : false;
        const dirtyCloud = settingsDlgOpen && typeof isSettingsDirty === "function" ? isSettingsDirty("cloud") : false;
        const dirtyVideo = settingsDlgOpen && typeof isSettingsDirty === "function" ? isSettingsDirty("video") : false;
        const ffInput = $("#ffmpeg-path-input");
        const ffDirty = Boolean(settingsDlgOpen && ffInput && (ffInput.value || "").trim() !== (serverSettings.saved_ffmpeg_path || ""));
        const preserveKeys = _buildDirtySettingsPreserveKeys({ dirtyLocal, dirtyCloud, dirtyVideo, ffDirty });
        if (st?.engine === "ffmpeg" && !ffDirty) preserveKeys.delete("saved_ffmpeg_path");
        if (freshSettings) {
          if (typeof applyServerSettingsToUI === "function") {
            applyServerSettingsToUI(freshSettings, { broadcast: false, preserveKeys });
          } else {
            _mergeFreshSettingsPreservingInFlight(freshSettings, preserveKeys);
          }
        }
        if (freshEnv) environment = freshEnv;
        if (typeof syncEnvironmentUI === "function") {
          syncEnvironmentUI({
            hydrateLocal: !dirtyLocal,
            hydrateCloud: !dirtyCloud,
            hydrateVideo: !dirtyVideo,
          });
        }
        if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("settings_changed", {});
        if (st?.status === "completed") {
          if (st.engine === "ffmpeg") {
            showToast(st.stageText || "FFmpeg 安装完成");
          } else if (st.engine === "sdcpp") {
            showToast("低显存兼容引擎与权重安装完成，已自动切换为【本地模型】！");
          } else {
            showToast("本地运行环境与模型安装完成，已自动切换为【本地模型】！");
          }
        } else if (st?.status === "failed" || st?.status === "cancelled") {
          showToast(st.error || st.stageText || "本地组件安装已结束");
        }
      } catch (err) {
        if (err?.name === "AbortError" || mySeq !== _bgInstallWatchSeq) return;
        _bgInstallWatchFailCount += 1;
        const backoff = Math.min(5000, 1500 * _bgInstallWatchFailCount);
        _bgInstallWatchTimer = setTimeout(tick, backoff);
      } finally {
        if (_bgInstallWatchAbort === ac) _bgInstallWatchAbort = null;
      }
    };
    _bgInstallWatchTimer = setTimeout(tick, 2200);
  }

  function bindEvents() {
    if (typeof initImeConfirmGuard === "function") initImeConfirmGuard();
    $("#sidebar-toggle-btn").addEventListener("click", () => {
      const collapsed = $("#app-shell").classList.toggle("sidebar-collapsed");
      $("#sidebar-toggle-btn").setAttribute("aria-expanded", String(!collapsed));
    });

    const getDesktopApi = () => (window.pywebview && window.pywebview.api ? window.pywebview.api : null);
    let hasNativeSnap = false;
    let cloudBackupTouched = false;
    let videoBackupTouched = false;
    let lastTestedCloudSig = "";
    let lastTestedVideoSig = "";
    let isSavingEngineSettings = false;
    let isSavingVideoSettings = false;
    let isSavingLocalSettings = false;
    let isBatchDeletingWorks = false;
    let isBatchStarringWorks = false;
    let isBatchStarringRun = false;
    let isDeletingDetailWork = false;
    let isOpeningLorasDir = false;
    let isImportingLora = false;
    let isNativePickerOpen = false;
    const localLoraWriter = { saving: false, queued: null, confirmed: "" };
    const localEngineWriter = { saving: false, queued: null, confirmed: "" };
    let channelSwitchSeq = 0;
    let speedSwitchSeq = 0;
    let submitKeySwitchSeq = 0;
    let queueModeSwitchSeq = 0;
    const deletingRunIds = new Set();
    let cloudTestAbort = null;
    let videoTestAbort = null;
    let cloudImportAbort = null;
    let videoImportAbort = null;
    let localEngineProbeSeq = 0;
    let localEngineProbeAbort = null;
    let localInstallPollSeq = 0;
    let localInstallPollAbort = null;
    let ffmpegPollSeq = 0;
    let ffmpegPollAbort = null;
    let styleRefUploadSeq = 0;
    let isUploadingStyleRef = false;
    let worksSearchTimer = null;
    let fallbackCloudSnapshot = "";
    let fallbackVideoSnapshot = "";
    let customCharSaveEpoch = 0;

    const DASHSCOPE_CN_WORKSPACE_HOST_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)?\.maas\.aliyuncs\.com$/;
    const extractCredentialScope = (rawUrl) => {
      const cleaned = String(rawUrl || "").trim().replace(/#$/, "");
      if (!cleaned) return "";
      try {
        const u = new URL(cleaned);
        const protocol = u.protocol.toLowerCase();
        const hostname = u.hostname.toLowerCase().replace(/\.+$/, "");
        if (!hostname) return cleaned.toLowerCase().replace(/\/+$/, "");
        const effPort = u.port || (protocol === "https:" ? "443" : protocol === "http:" ? "80" : "");
        if (protocol === "https:" && effPort === "443") {
          if (hostname === "dashscope.aliyuncs.com" || DASHSCOPE_CN_WORKSPACE_HOST_RE.test(hostname)) {
            return "https://__dashscope_cn__";
          }
          if (hostname === "dashscope-intl.aliyuncs.com") {
            return "https://__dashscope_intl__";
          }
        }
        const hostPart = (hostname.includes(":") && !hostname.startsWith("[")) ? `[${hostname}]` : hostname;
        return effPort ? `${protocol}//${hostPart}:${effPort}` : `${protocol}//${hostPart}`;
      } catch (_) {
        return cleaned.toLowerCase().replace(/\/+$/, "");
      }
    };

    const putSettingsSequenced = async (patch, { signal = null } = {}) => {
      if (typeof putServerSettingsSequenced === "function") {
        return putServerSettingsSequenced(patch, { signal });
      }
      const rawPatch = assignSafeProps({}, patch);
      const opts = { method: "PUT", body: JSON.stringify(rawPatch) };
      if (signal) opts.signal = signal;
      const updated = await apiJson("/api/settings", opts);
      if (updated && typeof updated === "object") {
        _mergeFreshSettingsPreservingInFlight(updated);
      }
      return { settings: serverSettings, seq: typeof _settingPatchSeq === "number" ? _settingPatchSeq : 0 };
    };

    const focusInvalidHeadersInput = (el) => {
      if (!el) return;
      const details = el.closest("details");
      if (details) details.open = true;
      el.setAttribute("aria-invalid", "true");
      try { el.scrollIntoView({ behavior: "smooth", block: "center" }); } catch (_) {}
      try { el.focus(); } catch (_) {}
    };

    const updateUrlSchemeWarn = (inputEl, warnEl) => {
      if (!inputEl || !warnEl) return true;
      const val = String(inputEl.value || "").trim();
      if (!val) {
        warnEl.hidden = true;
        warnEl.textContent = "";
        return true;
      }
      const ok = /^https?:\/\//i.test(val);
      warnEl.hidden = ok;
      warnEl.textContent = ok ? "" : "请填写以 http:// 或 https:// 开头的完整地址";
      return ok;
    };

    const canonicalizeHeadersObj = (obj) => {
      if (!obj || typeof obj !== "object" || Array.isArray(obj)) return "";
      const keys = Object.keys(obj)
        .filter((k) => k !== "__proto__" && k !== "constructor" && k !== "prototype")
        .sort();
      if (!keys.length) return "";
      const out = Object.create(null);
      keys.forEach((k) => { out[k] = String(obj[k]); });
      return JSON.stringify(out);
    };

    const parseCustomHeadersInput = (el, label) => {
      const raw = String(el?.value || "").trim();
      if (!raw) return { ok: true, value: {}, canon: "" };
      if (typeof _parseCustomHeadersStrict === "function") {
        const res = _parseCustomHeadersStrict(raw, label);
        if (!res.ok) return res;
        const safeVal = {};
        for (const [k, v] of Object.entries(res.value || {})) {
          if (k === "__proto__" || k === "constructor" || k === "prototype") continue;
          if (/[\s:\r\n\x00-\x1f\x7f]/.test(k)) {
            return { ok: false, error: `${label}中的键名“${k}”不能包含空白、冒号或控制字符` };
          }
          const sv = String(v);
          if (/[\r\n\x00-\x1f\x7f]/.test(sv)) {
            return { ok: false, error: `${label}中“${k}”的值不能包含换行或控制字符` };
          }
          safeVal[k] = sv;
        }
        return { ok: true, value: safeVal, canon: canonicalizeHeadersObj(safeVal) };
      }
      let parsed;
      try {
        parsed = JSON.parse(raw);
      } catch (_) {
        return { ok: false, error: `${label}不是合法 JSON 对象（示例：{"X-Tenant":"demo"}）` };
      }
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        return { ok: false, error: `${label}必须是 JSON 键值对象（例如 {"X-Tenant":"demo"}）` };
      }
      const clean = {};
      for (const [k, v] of Object.entries(parsed)) {
        const key = String(k || "").trim();
        if (!key || key === "__proto__" || key === "constructor" || key === "prototype") continue;
        if (/[\s:\r\n\x00-\x1f\x7f]/.test(key)) {
          return { ok: false, error: `${label}中的键名“${key}”不能包含空白、冒号或控制字符` };
        }
        if (v === null || v === undefined) continue;
        if (typeof v === "object") {
          return { ok: false, error: `${label}中的值必须是文字或数字` };
        }
        const valStr = String(v);
        if (/[\r\n\x00-\x1f\x7f]/.test(valStr)) {
          return { ok: false, error: `${label}中“${key}”的值不能包含换行或控制字符` };
        }
        clean[key] = valStr;
      }
      return { ok: true, value: clean, canon: canonicalizeHeadersObj(clean) };
    };

    const canonicalHeadersForSig = (rawText) => {
      if (typeof _canonicalHeadersJson === "function") return _canonicalHeadersJson(rawText);
      const raw = String(rawText || "").trim();
      if (!raw) return "{}";
      try {
        const parsed = JSON.parse(raw);
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return `__INVALID__:${raw}`;
        return canonicalizeHeadersObj(parsed) || "{}";
      } catch (_) {
        return `__INVALID__:${raw}`;
      }
    };

    const getEffectiveSettingsVideoModel = () => {
      const sel = $("#video-model-select");
      const custom = $("#video-custom-model-input");
      return sel?.value === "__custom__" ? (custom?.value || "").trim() : (sel?.value || "").trim();
    };

    const hashKeyMarkerFallback = (raw) => {
      const s = String(raw || "");
      if (!s) return "empty";
      let h = 2166136261;
      for (let i = 0; i < s.length; i += 1) {
        h ^= s.charCodeAt(i);
        h = Math.imul(h, 16777619);
      }
      return `len${s.length}_${(h >>> 0).toString(16)}`;
    };

    const getLocalConfigSig = (mode) => {
      if (typeof computeCloudConfigSignature === "function") {
        return computeCloudConfigSignature(mode);
      }
      if (mode === "video") {
        return JSON.stringify({
          m: "video",
          provider: $("#video-provider-select")?.value || "dashscope_wan",
          dialect: $("#video-dialect-select")?.value || "auto",
          base: ($("#video-url-input")?.value || "").trim(),
          model: getEffectiveSettingsVideoModel(),
          auth: $("#video-auth-mode-select")?.value || "auto",
          pool: $("#video-key-pool-mode-select")?.value || "client_rotate",
          backup: ($("#video-backup-url-input")?.value || "").trim(),
          exact: Boolean($("#video-exact-url-switch")?.checked),
          lan: Boolean($("#video-allow-private-relay-switch")?.checked ?? $("#allow-private-relay-switch")?.checked),
          headers: canonicalHeadersForSig($("#video-custom-headers-input")?.value || ""),
          keySet: Boolean(serverSettings.video_api_key_set),
          key: hashKeyMarkerFallback(($("#video-key-input")?.value || "").trim()),
        });
      }
      return JSON.stringify({
        m: "image",
        protocol: $("#cloud-protocol-select")?.value || "auto",
        base: ($("#cloud-url-input")?.value || "").trim(),
        model: ($("#cloud-model-input")?.value || "").trim() || "gpt-image-1",
        auth: $("#cloud-auth-mode-select")?.value || "auto",
        pool: $("#cloud-key-pool-mode-select")?.value || "client_rotate",
        backup: ($("#cloud-backup-url-input")?.value || "").trim(),
        exact: Boolean($("#cloud-exact-url-switch")?.checked),
        lan: Boolean($("#allow-private-relay-switch")?.checked),
        headers: canonicalHeadersForSig($("#cloud-custom-headers-input")?.value || ""),
        keySet: Boolean(serverSettings.cloud_api_key_set),
        key: hashKeyMarkerFallback(($("#cloud-key-input")?.value || "").trim()),
      });
    };

    const snapshotSettingsFallback = (scope = "all") => {
      if (scope === "all" || scope === "image") fallbackCloudSnapshot = getLocalConfigSig("image");
      if (scope === "all" || scope === "video") fallbackVideoSnapshot = getLocalConfigSig("video");
    };

    const markCloudTestDirty = (mode) => {
      if (typeof abortCloudModelFetch === "function") abortCloudModelFetch();
      const isVid = mode === "video";
      const resBox = $(isVid ? "#video-test-result" : "#cloud-test-result");
      const lastSig = isVid ? lastTestedVideoSig : lastTestedCloudSig;
      const curSig = getLocalConfigSig(mode);
      const keyRes = isVid ? state.lastVideoKeyResults : state.lastCloudKeyResults;
      const keyResSig = isVid ? state.lastVideoKeyResultsSig : state.lastCloudKeyResultsSig;
      if (Array.isArray(keyRes) && keyRes.length > 0 && (!keyResSig || curSig !== keyResSig)) {
        if (isVid) {
          state.lastVideoKeyResults = [];
          state.lastVideoKeyResultsSig = "";
        } else {
          state.lastCloudKeyResults = [];
          state.lastCloudKeyResultsSig = "";
        }
        const kmPanel = $(isVid ? "#video-key-manager-panel" : "#cloud-key-manager-panel");
        if (kmPanel && !kmPanel.hidden && typeof renderKeyManagerPanel === "function") {
          renderKeyManagerPanel(mode);
        }
      }
      if (lastSig && curSig !== lastSig) {
        if (typeof invalidateCloudTestResult === "function") invalidateCloudTestResult(mode);
        if (resBox) {
          resBox.className = "cloud-test-result warn";
          resBox.textContent = "配置已修改，请重新测试连通";
          resBox.hidden = false;
        }
      } else if (!lastSig && resBox && !resBox.hidden && resBox.classList.contains("ok")) {
        if (typeof invalidateCloudTestResult === "function") invalidateCloudTestResult(mode);
        resBox.className = "cloud-test-result warn";
        resBox.textContent = "配置已修改，请重新测试连通";
      }
    };

    const triggerEndpointPreview = (mode) => {
      if (mode === "video") {
        updateUrlSchemeWarn($("#video-url-input"), $("#video-url-scheme-warn"));
        if (typeof syncEndpointPreview === "function") syncEndpointPreview("video");
      } else {
        updateUrlSchemeWarn($("#cloud-url-input"), $("#cloud-url-scheme-warn"));
        if (typeof syncEndpointPreview === "function") syncEndpointPreview("image");
        else if (typeof updateCloudEndpointPreview === "function") updateCloudEndpointPreview();
      }
    };

    const hideInlineError = (id) => {
      if (typeof clearInlineModalError === "function") {
        clearInlineModalError(id);
        return;
      }
      const box = document.getElementById(id);
      if (!box) return;
      box.hidden = true;
      const msgEl = box.querySelector(".dialog-inline-error-msg");
      if (msgEl) msgEl.textContent = "";
    };

    const hasCredentialQueryKey = (rawUrl, { allowMasked = false } = {}) => {
      const clean = String(rawUrl || "").trim();
      if (!clean || !clean.includes("?")) return false;
      const checkParams = (params) => {
        for (const [k, v] of params.entries()) {
          const kl = String(k || "").toLowerCase();
          if (kl !== "key" && kl !== "api_key" && kl !== "apikey") continue;
          const val = String(v || "").trim();
          if (!val) continue;
          if (!allowMasked && (val === "***" || val.startsWith("****"))) continue;
          return true;
        }
        return false;
      };
      try {
        return checkParams(new URL(clean).searchParams);
      } catch (_) {
        const noHash = clean.split("#", 1)[0];
        const qIdx = noHash.indexOf("?");
        if (qIdx < 0) return false;
        return checkParams(new URLSearchParams(noHash.slice(qIdx + 1)));
      }
    };

    const isCloudKeyOptionalFor = (baseVal, modelVal, protoVal, authVal, opts = {}) => {
      if (authVal === "none") return true;
      if (hasCredentialQueryKey(baseVal, opts)) return true;
      if (typeof _resolvePreviewCloudProto === "function") {
        const effProto = _resolvePreviewCloudProto(baseVal, modelVal, protoVal);
        return effProto === "pollinations" || effProto === "comfyui";
      }
      if (protoVal === "pollinations" || protoVal === "comfyui") return true;
      if (protoVal === "auto") {
        try {
          const u = new URL(String(baseVal || "").replace(/#$/, ""));
          const host = (u.hostname || "").toLowerCase();
          const path = (u.pathname || "").toLowerCase();
          if (host === "pollinations.ai" || host.endsWith(".pollinations.ai")) return true;
          if (u.port === "8188" || path.replace(/\/+$/, "").endsWith("/prompt")) return true;
        } catch (_) {}
      }
      return false;
    };

    const syncCloudReadinessInEnv = () => {
      if (!environment) return;
      const base = (serverSettings.cloud_api_base || "").trim();
      const model = (serverSettings.cloud_model || "gpt-image-1").trim();
      const proto = serverSettings.cloud_protocol || "auto";
      const auth = serverSettings.cloud_auth_mode || "auto";
      environment.cloud_configured = Boolean(
        base && (serverSettings.cloud_api_key_set || isCloudKeyOptionalFor(base, model, proto, auth, { allowMasked: true }))
      );
    };

    const syncVideoReadinessInEnv = () => {
      if (!environment) return;
      const base = (serverSettings.video_api_base || "").trim();
      const model = (serverSettings.video_model || "").trim();
      const auth = serverSettings.video_auth_mode || "auto";
      environment.video_configured = Boolean(
        base && model && (serverSettings.video_api_key_set || auth === "none" || hasCredentialQueryKey(base, { allowMasked: true }))
      );
    };

    const syncFfmpegStatusOnly = (ffmpegPathOverride = "") => {
      const ffBadge = $("#setting-ffmpeg-badge");
      const found = Boolean(environment?.ffmpeg_found);
      if (ffBadge) {
        ffBadge.classList.remove("ok", "warn");
        ffBadge.textContent = found ? "已就绪" : "未安装";
        ffBadge.classList.add(found ? "ok" : "warn");
      }
      const ffBtnSpan = $("#install-ffmpeg-btn span");
      if (ffBtnSpan) {
        ffBtnSpan.textContent = found ? "重新安装 / 更新" : "一键安装 FFmpeg";
      }
      const ffInput = $("#ffmpeg-path-input");
      if (ffInput) {
        if (ffmpegPathOverride) ffInput.value = ffmpegPathOverride;
        ffInput.placeholder = environment?.ffmpeg_path
          ? `自动检测到：${environment.ffmpeg_path}`
          : "留空自动探测本机 FFmpeg";
      }
    };

    const copyUrlWithFallback = async (mode) => {
      if (typeof copyEndpointPreview === "function") {
        await copyEndpointPreview(mode);
        return;
      }
      const isVid = mode === "video";
      const raw = ($(isVid ? "#video-url-input" : "#cloud-url-input")?.value || "").trim();
      if (!raw) {
        showToast("当前还没有可复制的接口地址");
        return;
      }
      try {
        await navigator.clipboard.writeText(raw);
        showToast("已复制接口地址");
      } catch (_) {
        showToast("当前环境不支持自动复制，请手动选中复制");
      }
    };

    const resetUrlWithFallback = (mode) => {
      if (typeof resetEndpointBaseUrl === "function") {
        resetEndpointBaseUrl(mode);
      } else if (mode === "video") {
        const prov = typeof getVideoProviderMeta === "function" ? getVideoProviderMeta($("#video-provider-select")?.value) : null;
        if (prov?.default_api_base && $("#video-url-input")) $("#video-url-input").value = prov.default_api_base;
      } else {
        const protos = imageModelsCatalog?.protocols || [];
        const meta = protos.find((p) => p.id === ($("#cloud-protocol-select")?.value || "auto"));
        const fallbackUrl = meta?.default_api_base || "https://api.openai.com/v1";
        if ($("#cloud-url-input")) $("#cloud-url-input").value = fallbackUrl;
      }
      if (mode === "video") {
        syncVideoRegionFromUrl();
        updateVideoDomainWarnBox($("#video-domain-warn"), $("#video-provider-select")?.value || "", getEffectiveSettingsVideoModel(), $("#video-url-input")?.value || "");
      } else if (typeof clearFetchedCloudModels === "function") {
        clearFetchedCloudModels("image");
      }
      triggerEndpointPreview(mode);
      markCloudTestDirty(mode);
    };

    const shouldAllowCloseSettings = () => {
      if (typeof isSettingsDirty === "function") {
        if (!isSettingsDirty()) return true;
        if (typeof confirmDiscardUnsavedSettings === "function") return Boolean(confirmDiscardUnsavedSettings());
        return window.confirm("有尚未保存的接口设置修改，确定放弃修改并关闭吗？");
      }
      const dirty = (fallbackCloudSnapshot && getLocalConfigSig("image") !== fallbackCloudSnapshot)
        || (fallbackVideoSnapshot && getLocalConfigSig("video") !== fallbackVideoSnapshot);
      if (!dirty) return true;
      return window.confirm("有尚未保存的接口设置修改，确定放弃修改并关闭吗？");
    };

    const hydrateCustomHeadersInputs = (scope = "all") => {
      if (scope === "all" || scope === "image") {
        const cEl = $("#cloud-custom-headers-input");
        if (cEl) {
          const obj = serverSettings.cloud_custom_headers;
          cEl.value = obj && typeof obj === "object" && Object.keys(obj).length ? JSON.stringify(obj, null, 2) : "";
          cEl.removeAttribute("aria-invalid");
        }
      }
      if (scope === "all" || scope === "video") {
        const vEl = $("#video-custom-headers-input");
        if (vEl) {
          const obj = serverSettings.video_custom_headers;
          vEl.value = obj && typeof obj === "object" && Object.keys(obj).length ? JSON.stringify(obj, null, 2) : "";
          vEl.removeAttribute("aria-invalid");
        }
      }
    };
    const updateMaxBtnIcon = (isMax) => {
      document.documentElement.classList.toggle("is-window-maximized", !!isMax);
      const btn = $("#win-max-btn");
      const icon = btn?.querySelector("i");
      if (!btn || !icon) return;
      icon.classList.toggle("ph-copy", !!isMax);
      icon.classList.toggle("ph-square", !isMax);
      btn.title = isMax ? "还原窗口" : "最大化窗口";
      btn.setAttribute("aria-label", isMax ? "还原窗口" : "最大化窗口");
    };
    const syncDesktopWindowChrome = async () => {
      const api = getDesktopApi();
      document.documentElement.classList.toggle("is-desktop-app", !!api);
      if (!api) return;
      const dirPill = $("#setting-data-dir-pill");
      if (dirPill) {
        dirPill.title = "点击在资源管理器中打开本地数据目录";
        dirPill.setAttribute("role", "button");
        dirPill.tabIndex = 0;
        dirPill.setAttribute("aria-label", "在资源管理器中打开本地数据目录");
      }
      const browseBtn = $("#browse-qil-btn");
      if (browseBtn) browseBtn.hidden = typeof api.pick_qil_file !== "function";
      const browseSdBtn = $("#browse-sdcpp-btn");
      if (browseSdBtn) browseSdBtn.hidden = typeof api.pick_sdcpp_file !== "function";
      const browseSdModelsBtn = $("#browse-sdcpp-models-btn");
      if (browseSdModelsBtn) browseSdModelsBtn.hidden = typeof api.pick_folder !== "function";
      const browseFfBtn = $("#browse-ffmpeg-btn");
      if (browseFfBtn) browseFfBtn.hidden = typeof api.pick_ffmpeg_file !== "function";
      const obBrowse = $("#onboard-browse-qil-btn");
      if (obBrowse) obBrowse.hidden = typeof api.pick_qil_file !== "function";
      try {
        if (typeof api.get_window_state === "function") {
          const st = await api.get_window_state();
          if (st && typeof st.nativeSnap === "boolean") hasNativeSnap = st.nativeSnap;
          if (st && typeof st.maximized === "boolean") updateMaxBtnIcon(st.maximized);
        }
      } catch (_) {}
    };
    window.addEventListener("pywebviewready", syncDesktopWindowChrome);
    syncDesktopWindowChrome();

    let resizeSyncTimer = null;
    window.addEventListener("resize", () => {
      if (!getDesktopApi()) return;
      clearTimeout(resizeSyncTimer);
      resizeSyncTimer = setTimeout(syncDesktopWindowChrome, 140);
    });

    // Native Windows Aero Snap titlebar drag (hand off to Win32 WM_NCLBUTTONDOWN(HTCAPTION) after 3px move,
    // preserving snappy native double-click maximize/restore!)
    $(".app-titlebar")?.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || e.detail > 1) return;
      if (!e.target?.classList?.contains("pywebview-drag-region")) return;
      const api = getDesktopApi();
      if (!api || !hasNativeSnap || typeof api.start_drag !== "function") return;
      const startX = e.screenX;
      const startY = e.screenY;
      const cleanup = () => {
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", cleanup);
        window.removeEventListener("blur", cleanup);
      };
      const onMove = (mv) => {
        if (Math.hypot(mv.screenX - startX, mv.screenY - startY) >= 3) {
          cleanup();
          api.start_drag();
        }
      };
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", cleanup);
      window.addEventListener("blur", cleanup);
    });

    // Top-edge native Win32 resize handles
    $$(".win-resize-edge").forEach((edgeEl) => {
      edgeEl.addEventListener("mousedown", (e) => {
        if (e.button !== 0) return;
        const api = getDesktopApi();
        if (api && typeof api.start_resize === "function") {
          e.preventDefault();
          api.start_resize(edgeEl.dataset.resizeEdge);
        }
      });
    });

    const callDesktopMethod = (api, name) => {
      if (!api || typeof api[name] !== "function") return false;
      try {
        const ret = api[name]();
        if (ret && typeof ret.catch === "function") ret.catch(() => {});
        return true;
      } catch (_) {
        return false;
      }
    };

    $("#win-min-btn")?.addEventListener("click", () => {
      const api = getDesktopApi();
      if (api) callDesktopMethod(api, "minimize");
      else showToast("桌面窗口最小化（浏览器模式请直接折叠标签）");
    });
    $("#win-max-btn")?.addEventListener("click", async () => {
      const api = getDesktopApi();
      if (api) {
        if (typeof api.toggle_maximize !== "function") return;
        try {
          const res = await api.toggle_maximize();
          updateMaxBtnIcon(Boolean(res?.maximized));
        } catch (_) {}
      } else if (!document.fullscreenElement) {
        document.documentElement.requestFullscreen?.().catch(() => {});
      } else {
        document.exitFullscreen?.()?.catch?.(() => {});
      }
    });
    $("#win-close-btn")?.addEventListener("click", () => {
      const api = getDesktopApi();
      if (api) callDesktopMethod(api, "close");
      else showToast("如需退出本地服务，关闭终端窗口即可");
    });
    $(".app-titlebar")?.addEventListener("dblclick", async (e) => {
      if (!e.target?.classList?.contains("pywebview-drag-region")) return;
      const api = getDesktopApi();
      if (!api || typeof api.toggle_maximize !== "function") return;
      try {
        const res = await api.toggle_maximize();
        updateMaxBtnIcon(Boolean(res?.maximized));
      } catch (_) {}
    });
    const openDataDirPill = $("#setting-data-dir-pill");
    openDataDirPill?.addEventListener("click", () => {
      const api = getDesktopApi();
      if (api) callDesktopMethod(api, "open_data_folder");
    });
    openDataDirPill?.addEventListener("keydown", (e) => {
      if (typeof isImeConfirmGuardActive === "function" ? isImeConfirmGuardActive(e, e.currentTarget) : (e.isComposing || e.keyCode === 229)) return;
      if (e.key !== "Enter" && e.key !== " ") return;
      const api = getDesktopApi();
      if (!api || typeof api.open_data_folder !== "function") return;
      e.preventDefault();
      callDesktopMethod(api, "open_data_folder");
    });

    $("#dismiss-conflict-banner-btn").addEventListener("click", () => {
      state.lastConflictContext = null;
      renderConflictBanner();
    });
    $("#ver-add-btn").addEventListener("click", () => {
      const sess = getActiveSession();
      const useChatInput = state.layout === "chat" || window.innerWidth <= 960;
      const inputEl = useChatInput ? $("#scene-input") : $("#wb-scene-input");
      if (!sess || !sess.runs?.length) {
        inputEl?.focus();
        return;
      }
      if (state.draftVersionSessionId === sess.id) {
        inputEl?.focus();
        return;
      }
      bumpEnhanceToken();
      state.draftVersionSessionId = sess.id;
      state.multiStageView = "grid";
      state.multiFocusIndex = 0;
      lastMultiStageSig = "";
      const savedDraft = state.draftBySessionId?.get(sess.id);
      const restored = Boolean(
        savedDraft?.isDraftRun
        && typeof _restoreSessionDraftSnapshot === "function"
        && _restoreSessionDraftSnapshot(sess.id, { restoreDraftRun: true }) !== false
      );
      if (!restored) syncStudioUI();
      inputEl?.focus();
    });

    $$(".sidebar-nav .nav-item").forEach((b) => b.addEventListener("click", () => switchView(b.dataset.view)));
    $$("#titlebar-layout-switch .mini-seg-btn").forEach((b) => b.addEventListener("click", () => setStudioLayout(b.dataset.layout)));
    $$("[data-layout-card]").forEach((c) => c.addEventListener("click", () => setStudioLayout(c.dataset.layoutCard)));
    $$("#assets-tab-seg .mini-seg-btn").forEach((b) => b.addEventListener("click", () => switchAssetTab(b.dataset.assetTab)));

    $$("#style-cat-bar [data-style-cat]").forEach((b) => {
      b.addEventListener("click", () => {
        state.styleCatFilter = b.dataset.styleCat;
        $$("#style-cat-bar [data-style-cat]").forEach((x) => {
          const active = x === b;
          x.classList.toggle("active", active);
          x.setAttribute("aria-selected", String(active));
        });
        renderAssetsView();
      });
    });

    $$("[data-gen-mode]").forEach((btn) => btn.addEventListener("click", () => {
      setGenMode(btn.dataset.genMode);
      if (btn.closest("#mode-popover")) $("#mode-popover")?.hidePopover?.();
    }));
    $$("[data-gen-count]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.genCount = Number(btn.dataset.genCount) || 1;
        syncStudioUI();
        $("#spec-bundle-popover")?.hidePopover?.();
      });
    });

    const setCreationType = (nextType, { silent = false } = {}) => {
      if (nextType !== "scene" && nextType !== "sticker") return;
      if (state.creationType === nextType) {
        $("#creation-type-popover")?.hidePopover?.();
        return;
      }
      bumpEnhanceToken();
      if (typeof switchCreationType === "function") {
        switchCreationType(nextType, { silent });
        $("#creation-type-popover")?.hidePopover?.();
        return;
      }
      if (state.creationType === "sticker") {
        state.stickerRatio = state.ratio;
        state.stickerDraftText = $("#scene-input").value;
      } else {
        state.sceneRatio = state.ratio;
        state.sceneDraftText = $("#scene-input").value;
      }
      state.creationType = nextType;
      const targetRatio = nextType === "sticker" ? (state.stickerRatio || "1:1") : (state.sceneRatio || "3:4");
      const targetText = nextType === "sticker" ? (state.stickerDraftText || "") : (state.sceneDraftText || "");
      state.ratio = targetRatio;
      $("#scene-input").value = targetText;
      $("#wb-scene-input").value = targetText;
      $("#creation-type-popover")?.hidePopover?.();
      syncStudioUI();
      if (!silent) {
        showToast(nextType === "sticker" ? `已切至纯白表情包 · 默认 ${targetRatio}` : `已切至场景画作 · 恢复 ${targetRatio}`);
      }
    };
    $$("[data-creation-type]").forEach((btn) => {
      btn.addEventListener("click", () => setCreationType(btn.dataset.creationType));
    });

    $("#clear-action-preset-btn")?.addEventListener("click", () => {
      applyActionPreset("none");
      showToast("已清除动作与表情");
    });
    $("#clear-outfit-preset-btn")?.addEventListener("click", () => {
      applyOutfitPreset("none");
      showToast("已清除装扮与道具");
    });
    $("#clear-scene-preset-btn")?.addEventListener("click", () => {
      state.scenePresetId = "free";
      syncStudioUI();
      showToast("已清除场景预设");
    });
    $("#clear-custom-style-btn")?.addEventListener("click", () => {
      state.styleMode = "world";
      syncStyleModeControls();
      showToast("已切回风格库");
    });

    const toggleComposerDeck = () => {
      state.composerDeckCollapsed = !state.composerDeckCollapsed;
      try { localStorage.setItem("nawa-v2-composer-deck-collapsed", String(state.composerDeckCollapsed)); } catch (_) {}
      syncComposerDeckState();
    };
    $("#composer-deck-toggle-btn")?.addEventListener("click", toggleComposerDeck);
    $("#composer-deck-summary")?.addEventListener("click", () => {
      state.composerDeckCollapsed = false;
      try { localStorage.setItem("nawa-v2-composer-deck-collapsed", "false"); } catch (_) {}
      syncComposerDeckState();
    });
    $("#composer-expand-btn")?.addEventListener("click", () => {
      state.composerInputExpanded = !state.composerInputExpanded;
      const ta = $("#scene-input");
      const btn = $("#composer-expand-btn");
      if (ta) ta.classList.toggle("is-expanded", state.composerInputExpanded);
      if (btn) {
        btn.setAttribute("aria-pressed", String(state.composerInputExpanded));
        btn.setAttribute("aria-label", state.composerInputExpanded ? "恢复输入区域" : "展开输入区域");
        const ic = btn.querySelector("i");
        if (ic) ic.className = state.composerInputExpanded ? "ph ph-arrows-in-simple" : "ph ph-arrows-out-simple";
      }
    });

    $$("#multi-view-seg .mini-seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.disabled) return;
        state.multiStageView = btn.dataset.multiView;
        syncStudioUI();
      });
    });

    const bindCancelBtnGuard = (btn) => {
      if (!btn) return;
      btn.addEventListener("click", async () => {
        if (btn.disabled || btn.dataset.cancelling === "true") return;
        const prevText = btn.textContent;
        const explicitJobId = btn.dataset.queuedJobId || "";
        btn.dataset.cancelling = "true";
        btn.disabled = true;
        btn.textContent = "取消中…";
        try {
          await cancelActiveJob(explicitJobId);
        } finally {
          btn.dataset.cancelling = "";
          if (typeof syncStudioUI === "function") {
            syncStudioUI();
          } else {
            const activeRun = typeof getActiveRun === "function" ? getActiveRun() : null;
            const curRunId = activeRun?.id || null;
            const curRunJob =
              (typeof getActiveVideoJobForRun === "function" ? getActiveVideoJobForRun(curRunId) : null)
              || (typeof getActiveImageJobForRun === "function" ? getActiveImageJobForRun(curRunId) : null)
              || (typeof getActiveRerollJobForRun === "function" ? getActiveRerollJobForRun(activeRun) : null)
              || (curRunId && state.activeJob?.runId === curRunId ? state.activeJob : (!explicitJobId ? state.activeJob : null));
            const checkId = curRunJob?.id || explicitJobId || "";
            const stillCancelling = Boolean(
              (checkId && state.cancellingJobIds && state.cancellingJobIds.has(checkId))
              || curRunJob?.cancelRequested === true
              || curRunJob?.status === "cancelling"
            );
            if (stillCancelling) {
              btn.disabled = true;
              btn.textContent = "取消中…";
            } else {
              btn.disabled = false;
              btn.textContent = prevText;
            }
          }
        }
      });
    };
    bindCancelBtnGuard($("#single-cancel-gen-btn"));
    bindCancelBtnGuard($("#multi-cancel-gen-btn"));

    $("#blank-t2v-btn")?.addEventListener("click", () => {
      if (typeof openVideoGenDialog === "function") openVideoGenDialog({ mode: "t2v" });
    });

    $("#multi-focus-lightbox-btn")?.addEventListener("click", () => {
      const items = getActiveRun()?.items || [];
      const it = items[state.multiFocusIndex];
      if (it) openWorkDetail(it.id, items.map((x) => x.id));
    });
    $("#multi-focus-star-btn")?.addEventListener("click", () => {
      const it = getActiveRun()?.items?.[state.multiFocusIndex];
      if (it) toggleWorkStar(it.id);
    });
    $("#multi-focus-caption-btn")?.addEventListener("click", () => {
      const it = getActiveRun()?.items?.[state.multiFocusIndex];
      if (it) openPostCaptionFor(it.id);
    });
    $("#multi-focus-copy-btn")?.addEventListener("click", () => {
      const it = getActiveRun()?.items?.[state.multiFocusIndex];
      if (it) copyImageToClipboard(getWorkDisplayUrl(it));
    });
    $("#multi-focus-reroll-btn")?.addEventListener("click", () => {
      const it = getActiveRun()?.items?.[state.multiFocusIndex];
      if (it) rerollSingleWorkItem(it.id);
    });

    $("#new-creation-btn")?.addEventListener("click", async () => {
      if (!characters.length) {
        showToast("正在等待数据加载，请稍候");
        return;
      }
      try {
        if (!(await startBlankCreation())) return;
        switchView("studio");
        const useChatInput = state.layout === "chat" || window.innerWidth <= 960;
        (useChatInput ? $("#scene-input") : $("#wb-scene-input"))?.focus();
      } catch (err) {
        showToast(err.message);
      }
    });

    const syncSceneInput = (val, sourceId) => {
      const chatIn = $("#scene-input");
      const wbIn = $("#wb-scene-input");
      if (sourceId !== "scene-input" && chatIn) chatIn.value = val;
      if (sourceId !== "wb-scene-input" && wbIn) wbIn.value = val;
      if (state.creationType === "sticker") {
        state.stickerDraftText = val;
        syncComposerDeckState();
        return;
      }
      state.sceneDraftText = val;
      state.scenePresetId = "free";
      const idle = getIdleSceneDisplay();
      setComposerSlotState("composer-slot-scene", false, idle.chip, "clear-scene-preset-btn");
      $("#wb-scene-preset-label").textContent = idle.wb;
      $("#chip-scene-icon").className = `ph ${idle.icon}`;
      $("#wb-preset-icon").className = `ph ${idle.icon}`;
      $("#wb-scene-preset-trigger").classList.remove("has-active");
      $$("[data-preset-id]").forEach((o) => o.classList.toggle("active", o.dataset.presetId === "free"));
      syncComposerDeckState();
    };
    $("#scene-input").addEventListener("input", (e) => syncSceneInput(e.target.value, "scene-input"));
    $("#wb-scene-input").addEventListener("input", (e) => syncSceneInput(e.target.value, "wb-scene-input"));
    $("#wb-ratio-select").addEventListener("change", (e) => {
      state.ratio = e.target.value;
      if (state.creationType === "sticker") state.stickerRatio = state.ratio;
      else state.sceneRatio = state.ratio;
      syncStudioUI();
    });

    const setChannel = (ch, save = true) => {
      if (save && typeof ensureBootReady === "function" && !ensureBootReady()) return;
      const mySeq = save ? ++channelSwitchSeq : channelSwitchSeq;
      const prev = state.channel;
      state.channel = ch;
      syncChannelUI();
      if (save) {
        persistSettingPatch({ channel: ch }, () => {
          if (mySeq !== channelSwitchSeq) return;
          setChannel(prev, false);
        });
      }
    };
    $$("#channel-list .popover-option").forEach((o) => o.addEventListener("click", () => { setChannel(o.dataset.channel); $("#channel-popover").hidePopover?.(); }));
    $("#wb-channel-select").addEventListener("change", (e) => setChannel(e.target.value));
    $$("[data-engine-choice]").forEach((card) => card.addEventListener("click", () => setChannel(card.dataset.engineChoice)));

    const abortCloudTestProbe = () => {
      const wasActive = Boolean(cloudTestAbort);
      if (cloudTestAbort) {
        try { cloudTestAbort.abort(); } catch (_) {}
        cloudTestAbort = null;
      }
      const cTestBtn = $("#test-cloud-btn");
      if (cTestBtn) cTestBtn.disabled = false;
      if (wasActive) {
        const resBox = $("#cloud-test-result");
        if (resBox && !resBox.hidden && !resBox.classList.contains("ok") && !resBox.classList.contains("err") && !resBox.classList.contains("warn")) {
          resBox.hidden = true;
          resBox.textContent = "";
        }
      }
    };
    const abortVideoTestProbe = () => {
      const wasActive = Boolean(videoTestAbort);
      if (videoTestAbort) {
        try { videoTestAbort.abort(); } catch (_) {}
        videoTestAbort = null;
      }
      const vTestBtn = $("#test-video-btn");
      if (vTestBtn) vTestBtn.disabled = false;
      if (wasActive) {
        const resBox = $("#video-test-result");
        if (resBox && !resBox.hidden && !resBox.classList.contains("ok") && !resBox.classList.contains("err") && !resBox.classList.contains("warn")) {
          resBox.hidden = true;
          resBox.textContent = "";
        }
      }
    };
    const abortCloudImport = () => {
      if (cloudImportAbort) {
        try { cloudImportAbort.abort(); } catch (_) {}
        cloudImportAbort = null;
      }
      const btn = $("#apply-cloud-import-btn");
      if (btn) btn.disabled = false;
    };
    const abortVideoImport = () => {
      if (videoImportAbort) {
        try { videoImportAbort.abort(); } catch (_) {}
        videoImportAbort = null;
      }
      const btn = $("#apply-video-import-btn");
      if (btn) btn.disabled = false;
    };
    const abortLocalEngineProbe = () => {
      localEngineProbeSeq += 1;
      if (localEngineProbeAbort) {
        try { localEngineProbeAbort.abort(); } catch (_) {}
        localEngineProbeAbort = null;
      }
      const lTestBtn = $("#test-engine-btn");
      if (lTestBtn) lTestBtn.disabled = false;
    };

    const handleSubmitKey = (event) => {
      // Check IME composing & post-compositionend race BEFORE preventDefault so Chinese input selection is never broken!
      if (event.isComposing || event.keyCode === 229) return;
      if (typeof isImeConfirmGuardActive === "function" && isImeConfirmGuardActive(event, event.currentTarget)) {
        if (event.key === "Enter") event.preventDefault();
        return;
      }
      const wantEnter = state.submitKey === "enter" && event.key === "Enter" && !event.shiftKey && !event.altKey;
      const wantCtrlEnter = state.submitKey === "ctrl-enter" && event.key === "Enter" && !event.altKey && (event.ctrlKey || event.metaKey);
      if (wantEnter || wantCtrlEnter) {
        event.preventDefault();
        runRealGeneration();
      }
    };
    $("#scene-input")?.addEventListener("keydown", handleSubmitKey);
    $("#wb-scene-input")?.addEventListener("keydown", handleSubmitKey);
    $("#custom-style-input")?.addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (typeof isImeConfirmGuardActive === "function" && isImeConfirmGuardActive(e, e.currentTarget)) {
        if (e.key === "Enter") e.preventDefault();
        return;
      }
      if (e.key === "Enter") {
        e.preventDefault();
        if (!e.altKey && ((state.submitKey === "enter" && !e.shiftKey) || e.ctrlKey || e.metaKey)) {
          runRealGeneration();
        }
      }
    });

    $("#composer-form").addEventListener("submit", (e) => {
      e.preventDefault();
      if (typeof isImeConfirmGuardActive === "function" && isImeConfirmGuardActive(e, e.currentTarget)) return;
      runRealGeneration();
    });
    $("#regenerate-btn").addEventListener("click", () => runRealGeneration());
    $("#batch-regenerate-btn").addEventListener("click", () => runRealGeneration());
    $("#wb-generate-btn").addEventListener("click", () => runRealGeneration());

    document.addEventListener("keydown", (e) => {
      if ((typeof isImeConfirmGuardActive === "function" ? isImeConfirmGuardActive(e) : (e.isComposing || e.keyCode === 229)) || e.altKey || e.ctrlKey || e.metaKey) return;
      const activeEl = document.activeElement;
      if (
        activeEl?.isContentEditable
        || ["INPUT", "TEXTAREA", "SELECT", "VIDEO", "AUDIO"].includes(activeEl?.tagName)
        || activeEl?.closest?.('[contenteditable="true"], [role="textbox"], [role="slider"]')
      ) {
        return;
      }
      const hasOpenPopover = $$("[popover]:popover-open:not(#app-toast)").length > 0 || Boolean(document.querySelector(".popover-panel:not([hidden])"));
      const topDlg = typeof getTopmostOpenDialog === "function"
        ? getTopmostOpenDialog()
        : (() => {
            const openDlgs = $$("dialog[open]");
            return openDlgs.length ? openDlgs[openDlgs.length - 1] : null;
          })();
      if (topDlg === $("#work-detail-dialog")) {
        if (hasOpenPopover) return;
        if (e.key === "ArrowLeft") { e.preventDefault(); stepWorkDetail(-1); }
        else if (e.key === "ArrowRight") { e.preventDefault(); stepWorkDetail(1); }
        return;
      }
      if (state.view !== "studio" || $$("dialog[open]").length > 0 || hasOpenPopover) return;
      const sess = getActiveSession();
      if (!sess || !sess.runs?.length) return;
      const run = getActiveRun();
      if (!run) return;
      if (run.id === "draft") {
        if (e.key === "ArrowUp" || e.key === "ArrowLeft") {
          e.preventDefault();
          switchRunInActiveSession(sess.runs.length - 1);
        }
        return;
      }
      if (Array.isArray(run.items) && run.items.length > 1 && state.multiStageView === "focus" && (e.key === "ArrowLeft" || e.key === "ArrowRight")) {
        e.preventDefault();
        state.multiFocusIndex = (state.multiFocusIndex + (e.key === "ArrowRight" ? 1 : -1) + run.items.length) % run.items.length;
        syncStudioUI();
        return;
      }
      if ((e.key === "ArrowUp" || e.key === "ArrowLeft") && sess.activeRunIndex > 0) {
        e.preventDefault();
        switchRunInActiveSession(sess.activeRunIndex - 1);
      } else if ((e.key === "ArrowDown" || e.key === "ArrowRight") && sess.activeRunIndex < sess.runs.length - 1) {
        e.preventDefault();
        switchRunInActiveSession(sess.activeRunIndex + 1);
      }
    });

    // Single Stage actions
    $("#star-run-btn")?.addEventListener("click", () => {
      const item = getActiveRun()?.items?.[0];
      if (item) toggleWorkStar(item.id);
    });
    $("#open-post-caption-btn")?.addEventListener("click", () => {
      const item = getActiveRun()?.items?.[0];
      if (item) openPostCaptionFor(item.id);
    });
    $("#copy-stage-btn")?.addEventListener("click", () => {
      const item = getActiveRun()?.items?.[0];
      if (item) copyImageToClipboard(getWorkDisplayUrl(item));
    });

    const openTrashPanelSafe = () => {
      if (typeof openTrashPanel === "function") {
        openTrashPanel();
        return;
      }
      if (state.view !== "works") switchView("works");
      const panel = $("#trash-panel");
      const btn = $("#open-trash-btn");
      if (panel) panel.hidden = false;
      if (btn) btn.setAttribute("aria-expanded", "true");
      if (typeof loadTrashItems === "function") loadTrashItems();
    };

    const refreshTrashPanelSafe = () => {
      if (typeof refreshTrashPanelIfOpen === "function") {
        refreshTrashPanelIfOpen();
      } else if (!$("#trash-panel")?.hidden && typeof loadTrashItems === "function") {
        loadTrashItems({ silent: true });
      }
    };

    const deleteCurrentRun = async () => {
      const sess = getActiveSession();
      const run = getActiveRun();
      if (!run) return;
      if (run.id === "draft") {
        bumpEnhanceToken();
        state.draftVersionSessionId = null;
        lastMultiStageSig = "";
        syncStudioUI();
        showToast("已取消新建版本");
        return;
      }
      if (!sess || sess.runs.length <= 1) {
        showToast("当前只剩 1 个版本，无法删除");
        return;
      }
      const deletingRunId = run.id;
      if (deletingRunIds.has(deletingRunId)) return;
      deletingRunIds.add(deletingRunId);
      const delBtn1 = $("#delete-run-btn");
      const delBtn2 = $("#batch-delete-run-btn");
      if (delBtn1) delBtn1.disabled = true;
      if (delBtn2) delBtn2.disabled = true;
      const deletedWorkIds = (run.items || []).map((it) => it?.id).filter(Boolean);
      let deleteSucceeded = false;
      let deletedActiveJob = false;
      let hadVidJobs = false;
      try {
        // Server atomically cancels run-scoped jobs/FFmpeg before deleting and returns fresh sessions.
        const seq = typeof nextSessionsSyncSeq === "function" ? nextSessionsSyncSeq() : 0;
        const res = await apiJson(`/api/sessions/${encodeURIComponent(sess.id)}/runs/${encodeURIComponent(deletingRunId)}`, { method: "DELETE" });
        deleteSucceeded = true;
        if (state.activeJob?.runId === deletingRunId) {
          const legacyActiveJobId = state.activeJob.id;
          deletedActiveJob = true;
          if (legacyActiveJobId) {
            if (typeof _dropTrackedImageJob === "function") {
              _dropTrackedImageJob(legacyActiveJobId);
            } else {
              if (typeof stopSingleImagePoll === "function") stopSingleImagePoll(legacyActiveJobId);
              state.activeImageJobs?.delete?.(legacyActiveJobId);
              state.cancellingJobIds?.delete?.(legacyActiveJobId);
            }
          }
          if (state.activeJob?.runId === deletingRunId) {
            state.activeJob = null;
            state.jobStartedAt = 0;
          }
          if (typeof syncLegacyActiveImageJob === "function") syncLegacyActiveImageJob();
        }
        if (state.activeImageJobs instanceof Map) {
          for (const [jid, imgJob] of [...state.activeImageJobs.entries()]) {
            if (imgJob?.runId === deletingRunId) {
              deletedActiveJob = true;
              if (typeof _dropTrackedImageJob === "function") {
                _dropTrackedImageJob(jid);
              } else {
                if (typeof stopSingleImagePoll === "function") stopSingleImagePoll(jid);
                state.activeImageJobs.delete(jid);
                state.cancellingJobIds?.delete?.(jid);
              }
            }
          }
          if (typeof syncLegacyActiveImageJob === "function") syncLegacyActiveImageJob();
        }
        const runVidJobs = [...(state.activeVideoJobs?.values() || [])].filter((vj) => vj.runId === deletingRunId);
        const legacyVidJob = (!runVidJobs.length && state.activeVideoJob && state.activeVideoJob.runId === deletingRunId)
          ? state.activeVideoJob
          : null;
        hadVidJobs = Boolean(runVidJobs.length || legacyVidJob);
        for (const vj of runVidJobs) {
          _dropTrackedVideoJob(vj.id);
        }
        if (legacyVidJob && state.activeVideoJob?.runId === deletingRunId) {
          state.activeVideoJob = null;
          state.videoJobStartedAt = 0;
        }
        if (state.activeVideoJobs && state.activeVideoJobs.size === 0) stopVideoPolling();
        state.queuedJobIds = state.queuedJobIds.filter((jid) => {
          if (queuedJobRunIds.get(jid) === deletingRunId) {
            queuedJobRunIds.delete(jid);
            if (typeof queuedJobSessionIds !== "undefined" && queuedJobSessionIds instanceof Map) {
              queuedJobSessionIds.delete(jid);
            }
            return false;
          }
          return true;
        });
        const excludeDeletedRunLocally = () => {
          const curSess = sessions.find((s) => s.id === sess.id);
          if (!curSess || !Array.isArray(curSess.runs)) return false;
          const idx = curSess.runs.findIndex((r) => r?.id === deletingRunId);
          if (idx < 0) return false;
          curSess.runs.splice(idx, 1);
          curSess.activeRunIndex = Math.max(0, Math.min(curSess.activeRunIndex || 0, Math.max(0, curSess.runs.length - 1)));
          return true;
        };
        let refreshFailed = false;
        if (Array.isArray(res?.sessions)) {
          if (!res.sessions.some((s) => s?.id === sess.id) && typeof clearPendingLocalSession === "function") {
            clearPendingLocalSession(sess.id);
          }
          if (typeof isSessionsSyncSuperseded === "function" && isSessionsSyncSuperseded(seq)) {
            if (typeof scheduleFollowUpSessionsRefresh === "function") {
              const ok = await scheduleFollowUpSessionsRefresh({
                removedWorkIds: deletedWorkIds,
                removedSessionIds: [sess.id],
              });
              refreshFailed = !ok;
            } else {
              refreshFailed = true;
            }
            const removedLocally = excludeDeletedRunLocally();
            if ((refreshFailed || removedLocally) && typeof pruneDeletedRunAndWorkState === "function") {
              pruneDeletedRunAndWorkState(deletedWorkIds, null, [sess.id]);
            }
          } else {
            if (typeof pruneDeletedRunAndWorkState === "function") {
              pruneDeletedRunAndWorkState(deletedWorkIds, res.sessions, [sess.id]);
            }
            mergeSessionsFromServer(res.sessions);
            if (typeof markSessionsSyncApplied === "function") markSessionsSyncApplied(seq);
          }
        } else {
          excludeDeletedRunLocally();
          if (typeof pruneDeletedRunAndWorkState === "function") {
            pruneDeletedRunAndWorkState(deletedWorkIds, null, [sess.id]);
          }
        }
        if (state.activeSessionId === sess.id) {
          bumpEnhanceToken();
          const afterSess = getActiveSession();
          if (afterSess && afterSess.runs?.length) {
            switchRunInActiveSession(afterSess.activeRunIndex);
          } else {
            lastMultiStageSig = "";
            syncStudioUI();
          }
        } else {
          lastMultiStageSig = "";
          syncStudioUI();
        }
        lastWorksRenderSig = "";
        renderHistory();
        refreshTrashPanelSafe();
        if (typeof broadcastSyncEvent === "function") {
          if (deletedWorkIds.length > 0) {
            broadcastSyncEvent("works_deleted", { workIds: deletedWorkIds, sessionIds: [sess.id] });
          }
          broadcastSyncEvent("sessions_changed", { sessionId: sess.id });
          broadcastSyncEvent("trash_changed", {});
        }
        const refreshFailNote = refreshFailed ? "（列表刷新失败，请稍后刷新查看）" : "";
        const delRunMsg = `已删除该版本（已移入回收站，7 天内可恢复）${refreshFailNote}`;
        if (typeof openTrashPanel === "function" || ($("#open-trash-btn") && typeof loadTrashItems === "function")) {
          showToast(delRunMsg, "查看回收站", openTrashPanelSafe);
        } else {
          showToast(delRunMsg);
        }
      } catch (err) {
        showToast(err.message);
      } finally {
        deletingRunIds.delete(deletingRunId);
        if (deletingRunIds.size === 0) {
          if (delBtn1) delBtn1.disabled = false;
          if (delBtn2) delBtn2.disabled = false;
        }
        if (deleteSucceeded) {
          let promotedQueue = false;
          if (deletedActiveJob && state.queuedJobIds.length > 0) {
            if (typeof _advanceLocalQueueImmediately === "function") {
              promotedQueue = Boolean(_advanceLocalQueueImmediately());
            } else if (!state.activeJob) {
              const nextJobId = state.queuedJobIds.shift();
              queuedJobRunIds.delete(nextJobId);
              if (typeof queuedJobSessionIds !== "undefined" && queuedJobSessionIds instanceof Map) {
                queuedJobSessionIds.delete(nextJobId);
              }
              state.jobStartedAt = Date.now();
              startPollingJob(nextJobId, { fromQueue: true });
              promotedQueue = true;
            }
          }
          if (!promotedQueue && (deletedActiveJob || hadVidJobs)) {
            if (typeof releaseWakeLockIfIdle === "function") {
              releaseWakeLockIfIdle();
            } else {
              releaseWakeLock();
            }
          }
        }
      }
    };
    $("#delete-run-btn").addEventListener("click", deleteCurrentRun);
    $("#batch-delete-run-btn").addEventListener("click", deleteCurrentRun);

    // Batch Stage actions
    $("#batch-star-all-btn")?.addEventListener("click", async () => {
      if (isBatchStarringRun) return;
      const run = getActiveRun();
      if (!run?.items?.length) return;
      const target = !run.items.every((it) => it.starred);
      const ids = run.items.map((it) => it.id);
      const btn = $("#batch-star-all-btn");
      isBatchStarringRun = true;
      if (btn) btn.disabled = true;
      try {
        await apiJson("/api/works/batch-star", { method: "POST", body: JSON.stringify({ workIds: ids, starred: target }) });
        ids.forEach((id) => {
          const live = findWorkById(id);
          if (live?.item) live.item.starred = target;
        });
        lastMultiStageSig = "";
        lastWorksRenderSig = "";
        syncStudioUI();
        if (typeof broadcastSyncEvent === "function") {
          broadcastSyncEvent("sessions_changed", { sessionId: state.activeSessionId || "" });
        }
        showToast(target ? `已将整组 ${ids.length} 张作品全部收藏` : "已取消整组收藏");
      } catch (err) {
        showToast(err.message);
      } finally {
        isBatchStarringRun = false;
        if (btn) btn.disabled = (getActiveRun()?.items?.length || 0) === 0;
      }
    });
    $("#batch-download-all-btn")?.addEventListener("click", () => {
      const run = getActiveRun();
      if (!run?.items?.length) return;
      downloadWorksZip(run.items.map((it) => it.id), `naiwa-batch-${run.items.length}.zip`);
    });
    $("#batch-caption-all-btn")?.addEventListener("click", () => {
      const items = getActiveRun()?.items || [];
      if (!items.length) return;
      openPostCaptionFor(items[0].id, { batchIds: items.map((it) => it.id), batchContext: "group" });
    });

    // Auto Post-Caption (Chat Popover + Workbench Synced)
    const setAutoCapStyle = (style) => {
      state.autoPostCaption.style = CAPTION_STYLES_META.some((m) => m.id === style) ? style : "none";
      syncAutoCaptionUI();
    };
    $$("[data-auto-cap-style]").forEach((btn) => {
      btn.addEventListener("click", () => setAutoCapStyle(btn.dataset.autoCapStyle));
    });
    $("#wb-auto-cap-style")?.addEventListener("change", (e) => setAutoCapStyle(e.target.value));
    const syncAutoCapText = (val) => {
      state.autoPostCaption.text = val;
      if (val.trim() && state.autoPostCaption.style === "none") state.autoPostCaption.style = "redbar";
      syncAutoCaptionUI();
    };
    const syncAutoCapSub = (val) => {
      state.autoPostCaption.subText = val;
      syncAutoCaptionUI();
    };
    $("#auto-cap-text-input")?.addEventListener("input", (e) => syncAutoCapText(e.target.value));
    $("#wb-auto-cap-text")?.addEventListener("input", (e) => syncAutoCapText(e.target.value));
    $("#auto-cap-sub-input")?.addEventListener("input", (e) => syncAutoCapSub(e.target.value));
    $("#wb-auto-cap-sub")?.addEventListener("input", (e) => syncAutoCapSub(e.target.value));
    const clearAutoCap = () => {
      state.autoPostCaption = { style: "none", text: "", subText: "" };
      syncAutoCaptionUI();
    };
    $("#clear-auto-cap-btn")?.addEventListener("click", clearAutoCap);
    $("#clear-auto-cap-slot-btn")?.addEventListener("click", () => {
      clearAutoCap();
      showToast("已关闭自动配字");
    });
    $("#wb-auto-cap-clear-btn")?.addEventListener("click", clearAutoCap);

    // Post-Caption Workshop Controls
    const clearPendingDropHelper = () => {
      if (typeof resetCaptionPendingDrop === "function") {
        resetCaptionPendingDrop();
      } else {
        postCapPendingDrop = false;
        postCapPendingDropMap.clear();
        const spWrap = $("#post-caption-sprites");
        if (spWrap) { spWrap.hidden = true; spWrap.textContent = ""; }
      }
    };

    $("#post-caption-dialog").addEventListener("close", () => {
      if (typeof releaseCaptionDialogMemory === "function") {
        releaseCaptionDialogMemory();
      } else {
        closeCaptionFlyouts();
        cancelCaptionPreview();
        state.postCapSelection = null;
        postCapPreviewData = null;
        const hb = $("#post-caption-hitboxes");
        if (hb) hb.textContent = "";
        const ov = $("#post-caption-overlay");
        if (ov) { ov.textContent = ""; ov.hidden = true; }
        clearPendingDropHelper();
        $("#post-caption-img")?.removeAttribute("src");
        hideInlineError("caption-inline-error");
      }
    });

    // Keep aria-expanded synced on the 3 child flyout popovers inside the modal dialog
    [
      ["#caption-inspire-popover", "#open-caption-inspire-btn"],
      ["#text-color-popover", "#text-color-picker-trigger"],
      ["#accent-color-popover", "#accent-color-picker-trigger"],
    ].forEach(([popSel, trigSel]) => {
      const pop = $(popSel);
      const trig = $(trigSel);
      if (!pop || !trig) return;
      pop.addEventListener("toggle", (e) => {
        trig.setAttribute("aria-expanded", String(e.newState === "open"));
      });
    });

    // Roving-tabindex keyboard fallback for role="toolbar" when native focusgroup is unsupported
    const formatToolbar = $("#caption-format-toolbar");
    if (formatToolbar && !("focusGroup" in HTMLElement.prototype)) {
      const getTbButtons = () => Array.from(formatToolbar.querySelectorAll("button:not([disabled])"));
      const setTbTabindex = (activeBtn) => {
        getTbButtons().forEach((b) => { b.tabIndex = b === activeBtn ? 0 : -1; });
      };
      const initButtons = getTbButtons();
      if (initButtons.length) setTbTabindex(initButtons[0]);
      formatToolbar.addEventListener("focusin", (e) => {
        const btn = e.target.closest("button");
        if (btn && formatToolbar.contains(btn)) setTbTabindex(btn);
      });
      formatToolbar.addEventListener("keydown", (e) => {
        if ((typeof isImeConfirmGuardActive === "function" ? isImeConfirmGuardActive(e, e.currentTarget) : (e.isComposing || e.keyCode === 229)) || e.altKey || e.ctrlKey || e.metaKey) return;
        if (!["ArrowRight", "ArrowLeft", "Home", "End"].includes(e.key)) return;
        const buttons = getTbButtons();
        if (!buttons.length) return;
        const idx = buttons.indexOf(document.activeElement);
        let nextIdx = idx >= 0 ? idx : 0;
        if (e.key === "ArrowRight") nextIdx = (nextIdx + 1) % buttons.length;
        else if (e.key === "ArrowLeft") nextIdx = (nextIdx - 1 + buttons.length) % buttons.length;
        else if (e.key === "Home") nextIdx = 0;
        else if (e.key === "End") nextIdx = buttons.length - 1;
        e.preventDefault();
        setTbTabindex(buttons[nextIdx]);
        buttons[nextIdx].focus();
      });
    }
    $("#toggle-caption-orig-btn")?.addEventListener("click", () => {
      state.postCapShowOrig = !state.postCapShowOrig;
      syncPostCaptionModal(true, 0);
    });
    $$("[data-post-cap]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const layer = getActiveCaptionLayer();
        if (!layer) return;
        const prevStyle = layer.style;
        const nextStyle = btn.dataset.postCap;
        if (state.postCapActiveLayerIndex > 0 && !isOverlayCaptionStyle(nextStyle)) return;
        layer.style = nextStyle;
        const meta = getCaptionStyleMeta(nextStyle);
        if (isOverlayCaptionStyle(nextStyle) && state.postCapActiveLayerIndex === 0) {
          layer.posX = meta.defaultPos[0];
          layer.posY = meta.defaultPos[1];
          layer.align = meta.defaultAlign;
        }
        if (nextStyle !== prevStyle) {
          layer.bgOpacity = meta.defaultBgOpacity ?? 0.95;
          layer.strokeScale = meta.defaultStrokeScale ?? 0.0;
        }
        if (!isOverlayCaptionStyle(nextStyle)) {
          layer.textDir = "horizontal";
          postCapPreviewData = null;
          state.postCapPreviewBoxes = [];
          renderCaptionHitboxes([]);
        }
        state.postCapSelection = null;
        clearPendingDropHelper();
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
      });
    });
    $("#post-caption-input").addEventListener("input", (e) => {
      const layer = getActiveCaptionLayer();
      if (!layer) return;
      const prevText = layer.text;
      layer.text = e.target.value;
      layer.textSpans = reconcileTextSpans(prevText, layer.text, layer.textSpans);
      if (state.postCapSelection && state.postCapSelection.field === "main") {
        state.postCapSelection = null;
      }
      if (state.postCapActiveLayerIndex === 0 && layer.text.trim() && layer.style === "none") {
        const defs = createDefaultLayerProps("redbar");
        layer.style = "redbar";
        layer.fontFamily = defs.fontFamily;
        layer.fontBold = false;
        layer.fontScale = 1.0;
        layer.posX = defs.posX;
        layer.posY = defs.posY;
        layer.align = defs.align;
        layer.textColor = "";
        layer.accentColor = "";
        layer.bgOpacity = defs.bgOpacity;
        layer.strokeScale = defs.strokeScale;
        layer.textDir = "horizontal";
        layer.subText = "";
        layer.subTextSpans = [];
      }
      state.postCapShowOrig = false;
      syncPostCaptionModal(true, 140);
    });
    $("#post-caption-sub-input")?.addEventListener("input", (e) => {
      if (!state.postCapDraft) return;
      const prevSub = state.postCapDraft.subText;
      state.postCapDraft.subText = e.target.value;
      state.postCapDraft.subTextSpans = reconcileTextSpans(prevSub, state.postCapDraft.subText, state.postCapDraft.subTextSpans);
      if (state.postCapSelection && state.postCapSelection.field === "sub") {
        state.postCapSelection = null;
      }
      state.postCapShowOrig = false;
      syncPostCaptionModal(true, 140);
    });

    // Capture text selection for partial font-size editing (NEVER clear on blur!)
    const captureCaptionSelection = (el, field, clearOnEmpty) => {
      if (!el || !state.postCapDraft) return;
      const val = el.value;
      const s = el.selectionStart ?? 0;
      const e = el.selectionEnd ?? 0;
      if (e > s && val.trim().length > 0) {
        const cpS = utf16ToCpOffset(val, s);
        const cpE = utf16ToCpOffset(val, e);
        if (cpE > cpS) {
          state.postCapSelection = {
            field,
            layerIndex: state.postCapActiveLayerIndex,
            start: cpS,
            end: cpE,
            previewText: cpSlice(val, cpS, cpE),
          };
          syncPostCaptionModal(false);
        }
      } else if (clearOnEmpty && state.postCapSelection && state.postCapSelection.field === field) {
        state.postCapSelection = null;
        syncPostCaptionModal(false);
      }
    };
    ["select", "mouseup", "keyup"].forEach((evtName) => {
      const clearEmpty = evtName !== "select";
      $("#post-caption-input")?.addEventListener(evtName, (e) => captureCaptionSelection(e.target, "main", clearEmpty));
      $("#post-caption-sub-input")?.addEventListener(evtName, (e) => captureCaptionSelection(e.target, "sub", clearEmpty));
    });
    const handleBoldShortcut = (e, field) => {
      if (typeof isImeConfirmGuardActive === "function" ? isImeConfirmGuardActive(e, e.currentTarget) : (e.isComposing || e.keyCode === 229)) return;
      if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && String(e.key || "").toLowerCase() === "b") {
        e.preventDefault();
        captureCaptionSelection(e.target, field, true);
        if (getActiveSelectionScaleInfo()) {
          toggleSpanBoldOnSelection();
        } else {
          const layer = getActiveCaptionLayer();
          if (!layer || layer.style === "none") return;
          layer.fontBold = !layer.fontBold;
          state.postCapShowOrig = false;
          syncPostCaptionModal(true, 0);
        }
      }
    };
    $("#post-caption-input")?.addEventListener("keydown", (e) => handleBoldShortcut(e, "main"));
    $("#post-caption-sub-input")?.addEventListener("keydown", (e) => handleBoldShortcut(e, "sub"));
    $("#exit-partial-scale-btn")?.addEventListener("click", () => {
      state.postCapSelection = null;
      syncPostCaptionModal(false);
    });
    $("#exit-partial-color-btn")?.addEventListener("click", (e) => {
      e.stopPropagation();
      state.postCapSelection = null;
      syncPostCaptionModal(false);
    });
    $("#shuffle-caption-phrases-btn")?.addEventListener("click", () => {
      const work = findWorkById(state.postCapTargetId);
      const pool = buildSmartCaptionPhrases(work);
      if (!pool.length) return;
      const cur = getActiveCaptionLayer();
      const curTxt = String(cur?.text || "").trim();
      const curIdx = pool.findIndex((p) => p.replace(/｜/g, "\n") === curTxt || p.split("｜")[0]?.trim() === curTxt);
      let pickIdx = Math.floor(Math.random() * pool.length);
      if (pool.length > 1 && pickIdx === curIdx) pickIdx = (pickIdx + 1) % pool.length;
      applyCaptionPhrase(pool[pickIdx]);
    });
    $("#popover-shuffle-phrases-btn")?.addEventListener("click", () => {
      state.postCapPhraseSeed += 1;
      renderCaptionPhrases();
    });
    $$("[data-cap-font]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (getActiveSelectionScaleInfo()) {
          applySpanFontToSelection(btn.dataset.capFont);
          return;
        }
        const layer = getActiveCaptionLayer();
        if (!layer) return;
        layer.fontFamily = btn.dataset.capFont;
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
      });
    });
    $("#post-caption-bold-btn")?.addEventListener("click", () => {
      if (getActiveSelectionScaleInfo()) {
        toggleSpanBoldOnSelection();
        return;
      }
      const layer = getActiveCaptionLayer();
      if (!layer || layer.style === "none") return;
      layer.fontBold = !layer.fontBold;
      state.postCapShowOrig = false;
      syncPostCaptionModal(true, 0);
    });
    $("#post-caption-scale")?.addEventListener("input", (e) => {
      const layer = getActiveCaptionLayer();
      const draft = state.postCapDraft;
      if (!layer || !draft) return;
      const selInfo = getActiveSelectionScaleInfo();
      const maxPct = selInfo ? 220 : 200;
      const rawVal = Number(e.target.value);
      const pct = Math.max(50, Math.min(maxPct, rawVal));
      if (String(e.target.max) !== String(maxPct)) e.target.max = String(maxPct);
      if (rawVal > maxPct) e.target.value = String(pct);
      syncRangeTrackVars(e.target);
      const valEl = $("#post-caption-scale-val");
      if (valEl) valEl.textContent = `${Math.round(pct)}%`;

      if (selInfo) {
        const relScale = Math.max(0.4, Math.min(2.5, (pct / 100) / Math.max(0.5, Number(layer.fontScale) || 1)));
        const targetText = selInfo.isSub ? draft.subText : layer.text;
        const baseArr = selInfo.isSub ? [...(draft.subTextSpans || [])] : [...(layer.textSpans || [])];
        const patched = applyClientSpanPatch(baseArr, targetText, { start: selInfo.start, end: selInfo.end, scale: relScale });
        if (!patched.ok) return;
        if (selInfo.isSub) draft.subTextSpans = patched.spans;
        else layer.textSpans = patched.spans;
        renderCaptionSpanChips();
      } else {
        layer.fontScale = Math.max(0.5, Math.min(2.0, pct / 100));
        renderCaptionSpanChips();
      }
      state.postCapShowOrig = false;
      scheduleCaptionPreview(120);
    });
    $$("[data-cap-align]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const layer = getActiveCaptionLayer();
        if (!layer) return;
        layer.align = btn.dataset.capAlign;
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
      });
    });
    $("#post-caption-dir-btn")?.addEventListener("click", () => {
      const layer = getActiveCaptionLayer();
      if (!layer || !isOverlayCaptionStyle(layer.style)) return;
      layer.textDir = layer.textDir === "vertical" ? "horizontal" : "vertical";
      clearPendingDropHelper();
      state.postCapShowOrig = false;
      syncPostCaptionModal(true, 0);
    });
    $$("[data-cap-frame-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (!state.postCapDraft) return;
        state.postCapDraft.frameMode = btn.dataset.capFrameMode === "overlay" ? "overlay" : "append";
        clearPendingDropHelper();
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
      });
    });
    $("#post-caption-stroke")?.addEventListener("input", (e) => {
      const layer = getActiveCaptionLayer();
      if (!layer) return;
      layer.strokeScale = Math.max(0, Math.min(2.5, Number(e.target.value) / 100));
      syncRangeTrackVars(e.target);
      const valEl = $("#post-caption-stroke-val");
      if (valEl) valEl.textContent = `${Math.round(layer.strokeScale * 100)}%`;
      state.postCapShowOrig = false;
      scheduleCaptionPreview(120);
    });
    $$("[data-cap-tail]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const layer = getActiveCaptionLayer();
        if (!layer) return;
        layer.tailDir = btn.dataset.capTail;
        state.postCapShowOrig = false;
        syncPostCaptionModal(true, 0);
      });
    });

    // Custom Rounded HSV Color Pickers (Zero native <input type="color">)
    ["text", "accent"].forEach((channel) => {
      const toggleBtn = $(`#${channel}-color-custom-toggle`);
      const panel = $(`#${channel}-color-custom-panel`);
      const pad = $(`#${channel}-color-sv-pad`);
      const hue = $(`#${channel}-color-hue-range`);
      const hexInput = $(`#${channel}-color-hex-input`);
      const eyeBtn = $(`#${channel}-color-eyedropper-btn`);

      if (eyeBtn && "EyeDropper" in window) {
        eyeBtn.hidden = false;
        eyeBtn.addEventListener("click", async () => {
          try {
            const res = await new window.EyeDropper().open();
            const picked = String(res?.sRGBHex || "").toUpperCase();
            if (/^#[0-9A-F]{6}$/.test(picked)) applyCustomHex(picked, 0);
          } catch (_) {}
        });
      }

      const applyCustomHex = (hex, delayMs = 90, { preserveHsv = false } = {}) => {
        const layer = getActiveCaptionLayer();
        if (!layer) return;
        const up = String(hex).toUpperCase();
        const selInfo = channel === "text" ? getActiveSelectionScaleInfo() : null;
        if (selInfo) {
          const ok = applySpanColorToSelection(up, { refreshModal: false, delayMs });
          if (!ok) return;
        } else {
          if (channel === "text") layer.textColor = up;
          else layer.accentColor = up;
          state.postCapShowOrig = false;
          scheduleCaptionPreview(delayMs);
        }
        if (!preserveHsv) {
          customHsvState[channel] = hexToHsv(up);
        }
        const swatch = $(`#${channel}-color-custom-swatch`);
        const hexLbl = $(`#${channel}-color-custom-hex`);
        const chip = $(`#${channel}-color-preview-chip`);
        const valLbl = $(`#${channel}-color-value-label`);
        if (swatch) swatch.style.background = up;
        if (hexLbl) hexLbl.textContent = up;
        if (chip) chip.style.background = up;
        if (valLbl) valLbl.textContent = up;
        if (toggleBtn) toggleBtn.classList.add("active");
        const grid = $(`#post-caption-${channel}-color-grid`);
        if (grid) {
          grid.querySelectorAll(".cap-color-cell").forEach((cell) => {
            const match = cell.dataset.capSwatch === up;
            cell.classList.toggle("active", match);
            cell.setAttribute("aria-checked", String(match));
            cell.innerHTML = match ? `<i class="ph ph-check" aria-hidden="true"></i>` : "";
          });
        }
        syncCustomColorPanelUI(channel, up);
      };

      toggleBtn?.addEventListener("click", (e) => {
        e.stopPropagation();
        if (!panel) return;
        const willOpen = panel.hidden;
        panel.hidden = !willOpen;
        toggleBtn.setAttribute("aria-expanded", String(willOpen));
        if (willOpen) {
          const layer = getActiveCaptionLayer();
          const meta = getCaptionStyleMeta(layer?.style || "none");
          const selInfo = channel === "text" ? getActiveSelectionScaleInfo() : null;
          const curHex = selInfo
            ? (selInfo.spanColor || selInfo.baseTextHex)
            : ((channel === "text" ? layer?.textColor : layer?.accentColor)
              || (channel === "text" ? meta.defaultTextColor : meta.defaultAccentColor));
          customHsvState[channel] = hexToHsv(curHex);
          syncCustomColorPanelUI(channel, curHex);
        }
      });

      if (pad) {
        let svDragging = false;
        let svPointerId = null;
        let svWinCleanup = null;
        const clearSvWinListeners = () => {
          if (typeof svWinCleanup === "function") {
            const fn = svWinCleanup;
            svWinCleanup = null;
            fn();
          }
        };
        const updateFromPointer = (ev) => {
          if (!Number.isFinite(ev.clientX) || !Number.isFinite(ev.clientY)) return;
          const r = pad.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0) return;
          const s = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width));
          const v = Math.max(0, Math.min(1, 1 - (ev.clientY - r.top) / r.height));
          customHsvState[channel].s = s;
          customHsvState[channel].v = v;
          const hex = hsvToHex(customHsvState[channel].h, s, v);
          applyCustomHex(hex, 80, { preserveHsv: true });
        };
        const stopSv = (e) => {
          if (!svDragging) return;
          if (e?.pointerId !== undefined && svPointerId !== null && e.pointerId !== svPointerId) return;
          if (e && typeof e.stopPropagation === "function") e.stopPropagation();
          const pid = svPointerId;
          svDragging = false;
          svPointerId = null;
          clearSvWinListeners();
          if (pid !== null) {
            try { if (pad.hasPointerCapture?.(pid)) pad.releasePointerCapture(pid); } catch (_) {}
          }
        };
        pad.addEventListener("pointerdown", (e) => {
          if (e.button !== 0) return;
          if (!Number.isFinite(e.clientX) || !Number.isFinite(e.clientY)) return;
          e.preventDefault();
          e.stopPropagation();
          svDragging = true;
          svPointerId = e.pointerId;
          clearSvWinListeners();
          const onWinMove = (ev) => {
            if (!svDragging || ev.pointerId !== svPointerId) return;
            if (!pad.isConnected || !pad.getClientRects().length) {
              stopSv(null);
              return;
            }
            ev.preventDefault();
            updateFromPointer(ev);
          };
          const onWinUp = (ev) => stopSv(ev);
          const onWinBlur = () => stopSv(null);
          svWinCleanup = () => {
            window.removeEventListener("pointermove", onWinMove);
            window.removeEventListener("pointerup", onWinUp);
            window.removeEventListener("pointercancel", onWinUp);
            window.removeEventListener("blur", onWinBlur);
          };
          window.addEventListener("pointermove", onWinMove);
          window.addEventListener("pointerup", onWinUp);
          window.addEventListener("pointercancel", onWinUp);
          window.addEventListener("blur", onWinBlur);
          try { pad.setPointerCapture(e.pointerId); } catch (_) {}
          updateFromPointer(e);
        });
        pad.addEventListener("pointermove", (e) => {
          if (!svDragging || e.pointerId !== svPointerId) return;
          if (!e.bubbles) {
            e.preventDefault();
            updateFromPointer(e);
          }
        });
        pad.addEventListener("pointerup", stopSv);
        pad.addEventListener("pointercancel", stopSv);
        pad.addEventListener("lostpointercapture", stopSv);
        pad.addEventListener("keydown", (e) => {
          if ((typeof isImeConfirmGuardActive === "function" ? isImeConfirmGuardActive(e, e.currentTarget) : (e.isComposing || e.keyCode === 229)) || e.altKey || e.ctrlKey || e.metaKey) return;
          const step = e.shiftKey ? 0.01 : 0.04;
          const hsv = customHsvState[channel];
          let changed = false;
          if (e.key === "ArrowLeft") { hsv.s = Math.max(0, hsv.s - step); changed = true; }
          else if (e.key === "ArrowRight") { hsv.s = Math.min(1, hsv.s + step); changed = true; }
          else if (e.key === "ArrowUp") { hsv.v = Math.min(1, hsv.v + step); changed = true; }
          else if (e.key === "ArrowDown") { hsv.v = Math.max(0, hsv.v - step); changed = true; }
          if (changed) {
            e.preventDefault();
            e.stopPropagation();
            applyCustomHex(hsvToHex(hsv.h, hsv.s, hsv.v), 80, { preserveHsv: true });
          }
        });
      }

      hue?.addEventListener("pointerdown", (e) => e.stopPropagation());
      hue?.addEventListener("input", (e) => {
        e.stopPropagation();
        const hVal = Math.max(0, Math.min(360, Number(e.target.value) || 0));
        customHsvState[channel].h = hVal;
        const hex = hsvToHex(hVal, customHsvState[channel].s, customHsvState[channel].v);
        applyCustomHex(hex, 80, { preserveHsv: true });
      });

      const normalizeHexCommit = (val) => {
        const raw = String(val || "").trim().toUpperCase();
        const noHash = raw.startsWith("#") ? raw.slice(1) : raw;
        if (/^[0-9A-F]{6}$/.test(noHash)) return `#${noHash}`;
        if (/^[0-9A-F]{3}$/.test(noHash)) {
          return `#${noHash[0]}${noHash[0]}${noHash[1]}${noHash[1]}${noHash[2]}${noHash[2]}`;
        }
        return "";
      };
      const getCurrentChannelHex = () => {
        const layer = getActiveCaptionLayer();
        const meta = getCaptionStyleMeta(layer?.style || "none");
        const selInfo = channel === "text" ? getActiveSelectionScaleInfo() : null;
        return String(
          selInfo
            ? (selInfo.spanColor || selInfo.baseTextHex)
            : ((channel === "text" ? layer?.textColor : layer?.accentColor)
              || (channel === "text" ? meta.defaultTextColor : meta.defaultAccentColor))
        ).toUpperCase();
      };
      hexInput?.addEventListener("input", (e) => {
        let raw = String(e.target.value || "").trim().toUpperCase();
        if (/^[0-9A-F]{6}$/.test(raw)) raw = `#${raw}`;
        if (/^#[0-9A-F]{6}$/.test(raw)) {
          hexInput.removeAttribute("aria-invalid");
          applyCustomHex(raw, 80);
        } else {
          const maybePartial = /^#?[0-9A-F]{0,6}$/.test(raw);
          if (maybePartial) hexInput.removeAttribute("aria-invalid");
          else hexInput.setAttribute("aria-invalid", "true");
        }
      });
      const commitHexInput = () => {
        if (!hexInput) return;
        const resolved = normalizeHexCommit(hexInput.value);
        if (resolved) {
          hexInput.removeAttribute("aria-invalid");
          hexInput.value = resolved;
          applyCustomHex(resolved, 0);
        } else {
          const fallbackHex = getCurrentChannelHex();
          hexInput.removeAttribute("aria-invalid");
          hexInput.value = fallbackHex;
          showToast("请输入有效的 3 位或 6 位十六进制色值（如 #FFF 或 #DC2626）");
        }
      };
      hexInput?.addEventListener("change", commitHexInput);
      hexInput?.addEventListener("blur", () => {
        if (!hexInput) return;
        const resolved = normalizeHexCommit(hexInput.value);
        if (resolved) {
          hexInput.removeAttribute("aria-invalid");
          if (hexInput.value.trim().toUpperCase() !== resolved) {
            hexInput.value = resolved;
            applyCustomHex(resolved, 0);
          }
        } else {
          hexInput.removeAttribute("aria-invalid");
          hexInput.value = getCurrentChannelHex();
        }
      });
      hexInput?.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !(typeof isImeConfirmGuardActive === "function" ? isImeConfirmGuardActive(e, hexInput) : (e.isComposing || e.keyCode === 229))) {
          e.preventDefault();
          commitHexInput();
        }
      });
    });
    $("#post-caption-opacity")?.addEventListener("input", (e) => {
      const layer = getActiveCaptionLayer();
      if (!layer) return;
      layer.bgOpacity = Math.max(0, Math.min(1, Number(e.target.value) / 100));
      syncRangeTrackVars(e.target);
      const valEl = $("#post-caption-opacity-val");
      if (valEl) valEl.textContent = `${Math.round(layer.bgOpacity * 100)}%`;
      state.postCapShowOrig = false;
      scheduleCaptionPreview(120);
    });
    $("#reset-post-caption-style-btn")?.addEventListener("click", () => {
      const layer = getActiveCaptionLayer();
      if (!layer) return;
      const defaults = createDefaultLayerProps(layer.style);
      layer.fontFamily = defaults.fontFamily;
      layer.fontBold = false;
      layer.fontScale = defaults.fontScale;
      layer.align = defaults.align;
      layer.posX = defaults.posX;
      layer.posY = defaults.posY;
      layer.textColor = "";
      layer.accentColor = "";
      layer.bgOpacity = defaults.bgOpacity;
      layer.strokeScale = defaults.strokeScale;
      layer.textDir = "horizontal";
      layer.textSpans = [];
      if (state.postCapActiveLayerIndex === 0) {
        layer.frameMode = "append";
        layer.subTextSpans = [];
      }
      state.postCapSelection = null;
      layer.tailDir = defaults.tailDir;
      clearPendingDropHelper();
      state.postCapShowOrig = false;
      syncPostCaptionModal(true, 0);
    });
    $("#post-caption-apply-all-switch")?.addEventListener("change", (e) => {
      state.postCapApplyAll = e.target.checked;
      if (typeof syncCaptionBatchUI === "function") syncCaptionBatchUI();
    });
    $("#clear-post-caption-btn")?.addEventListener("click", () => {
      const liveBatchIds = typeof getLivePostCapBatchIds === "function"
        ? getLivePostCapBatchIds()
        : (Array.isArray(state.postCapBatchIds)
          ? [...new Set(state.postCapBatchIds.filter((id) => Boolean(findWorkById(id))))]
          : []);
      const isBatch = Boolean(state.postCapApplyAll && liveBatchIds.length >= 2);
      if (isBatch && !window.confirm(`确定要清空并恢复这 ${liveBatchIds.length} 张作品为无字原图/原视频吗？`)) {
        return;
      }
      applyCaptionFromDialog(true);
    });
    $("#apply-post-caption-btn").addEventListener("click", () => applyCaptionFromDialog(false));

    // Works Library controls
    $$("#works-scope-seg .mini-seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        state.worksScope = b.dataset.worksScope;
        $$("#works-scope-seg .mini-seg-btn").forEach((x) => {
          const active = x === b;
          x.classList.toggle("active", active);
          x.setAttribute("aria-selected", String(active));
        });
        renderWorksView();
      });
    });
    const flushPendingWorksSearch = () => {
      const inp = $("#works-search-input");
      if (!inp) return;
      const val = inp.value;
      if (worksSearchTimer || state.worksSearch !== val) {
        clearTimeout(worksSearchTimer);
        worksSearchTimer = null;
        state.worksSearch = val;
        renderWorksView();
      }
    };
    $("#works-search-input").addEventListener("input", (e) => {
      const val = e.target.value;
      clearTimeout(worksSearchTimer);
      worksSearchTimer = setTimeout(() => {
        worksSearchTimer = null;
        state.worksSearch = val;
        renderWorksView();
      }, 150);
    });
    $("#open-trash-btn")?.addEventListener("click", () => {
      const panel = $("#trash-panel");
      const btn = $("#open-trash-btn");
      if (!panel) return;
      const willOpen = panel.hidden;
      if (willOpen && typeof openTrashPanel === "function") {
        openTrashPanel();
        return;
      }
      panel.hidden = !willOpen;
      if (btn) btn.setAttribute("aria-expanded", String(willOpen));
      if (willOpen && typeof loadTrashItems === "function") loadTrashItems();
    });
    $("#works-char-filter").addEventListener("change", (e) => { state.worksCharFilter = e.target.value; renderWorksView(); });
    $("#works-type-filter").addEventListener("change", (e) => { state.worksTypeFilter = e.target.value; renderWorksView(); });
    $("#works-sort-select").addEventListener("change", (e) => { state.worksSort = e.target.value; renderWorksView(); });

    $("#works-batch-toggle-btn").addEventListener("click", () => {
      state.worksBatchMode = !state.worksBatchMode;
      if (!state.worksBatchMode) state.worksSelectedIds.clear();
      renderWorksView();
    });
    $("#works-select-all-btn").addEventListener("click", () => {
      flushPendingWorksSearch();
      getFilteredWorks().forEach((w) => state.worksSelectedIds.add(w.id));
      renderWorksView();
    });
    $("#works-clear-sel-btn").addEventListener("click", () => {
      flushPendingWorksSearch();
      state.worksSelectedIds.clear();
      renderWorksView();
    });
    $("#works-batch-caption-btn")?.addEventListener("click", () => {
      flushPendingWorksSearch();
      const ids = getFilteredWorks().filter((w) => state.worksSelectedIds.has(w.id)).map((w) => w.id);
      if (!ids.length) { showToast("请先勾选作品"); return; }
      openPostCaptionFor(ids[0], { batchIds: ids, batchContext: "selected" });
    });
    $("#works-batch-star-btn").addEventListener("click", async () => {
      if (isBatchStarringWorks) return;
      flushPendingWorksSearch();
      const visible = getFilteredWorks().filter((w) => state.worksSelectedIds.has(w.id));
      const ids = visible.map((w) => w.id);
      if (!ids.length) { showToast("请先勾选作品"); return; }
      const targetStar = !visible.every((w) => w.item.starred);
      const btn = $("#works-batch-star-btn");
      isBatchStarringWorks = true;
      if (btn) btn.disabled = true;
      try {
        const res = await apiJson("/api/works/batch-star", { method: "POST", body: JSON.stringify({ workIds: ids, starred: targetStar }) });
        ids.forEach((id) => {
          const live = findWorkById(id);
          if (live) live.item.starred = targetStar;
        });
        lastMultiStageSig = "";
        syncStudioUI();
        renderWorksView();
        if (typeof broadcastSyncEvent === "function") {
          broadcastSyncEvent("sessions_changed", {});
        }
        showToast(targetStar ? `已收藏 ${res.updated} 张作品` : `已取消收藏 ${res.updated} 张作品`);
      } catch (err) {
        showToast(err.message);
      } finally {
        isBatchStarringWorks = false;
        if (btn) btn.disabled = false;
      }
    });
    $("#works-batch-export-btn").addEventListener("click", () => {
      flushPendingWorksSearch();
      const ids = getFilteredWorks().filter((w) => state.worksSelectedIds.has(w.id)).map((w) => w.id);
      if (!ids.length) { showToast("请先勾选作品"); return; }
      downloadWorksZip(ids, `naiwa-selected-${ids.length}.zip`);
    });
    $("#works-batch-delete-btn").addEventListener("click", async () => {
      if (isBatchDeletingWorks) return;
      flushPendingWorksSearch();
      const ids = getFilteredWorks().filter((w) => state.worksSelectedIds.has(w.id)).map((w) => w.id);
      if (!ids.length) { showToast("请先勾选作品"); return; }
      if (!window.confirm(`确定要删除选中的 ${ids.length} 张作品吗？（移入回收站，7 天内可恢复）`)) return;
      const btn = $("#works-batch-delete-btn");
      isBatchDeletingWorks = true;
      if (btn) btn.disabled = true;
      try {
        const idSet = new Set(ids);
        const affectedSessionIds = [...new Set(
          ids.map((wid) => (typeof findWorkById === "function" ? findWorkById(wid)?.sess?.id : null)).filter(Boolean)
        )];
        const hasRefVideoJob = (() => {
          if (!(state.activeVideoJobs instanceof Map)) return false;
          for (const vj of state.activeVideoJobs.values()) {
            if (!isJobRunningStatus(vj)) continue;
            const refs = Array.isArray(vj.referencedWorkIds) ? vj.referencedWorkIds : [];
            if ((vj.sourceWorkId && idSet.has(vj.sourceWorkId)) || refs.some((rid) => idSet.has(rid))) return true;
          }
          return false;
        })();
        const prevSessId = getActiveSession()?.id || null;
        const prevSessTitle = getActiveSession()?.title;
        const seq = typeof nextSessionsSyncSeq === "function" ? nextSessionsSyncSeq() : 0;
        const res = await apiJson("/api/works/batch-delete", { method: "POST", body: JSON.stringify({ workIds: ids }) });
        ids.forEach((id) => state.deletedWorkIds.add(id));
        let refreshFailed = false;
        if (Array.isArray(res?.sessions)) {
          if (typeof clearPendingLocalSession === "function" && affectedSessionIds.length) {
            const returnedIds = new Set(res.sessions.map((s) => s?.id).filter(Boolean));
            affectedSessionIds.forEach((sid) => {
              if (!returnedIds.has(sid)) clearPendingLocalSession(sid);
            });
          }
          if (typeof isSessionsSyncSuperseded === "function" && isSessionsSyncSuperseded(seq)) {
            if (typeof scheduleFollowUpSessionsRefresh === "function") {
              const ok = await scheduleFollowUpSessionsRefresh({
                removedWorkIds: ids,
                removedSessionIds: affectedSessionIds,
              });
              refreshFailed = !ok;
            } else {
              refreshFailed = true;
            }
            const stillDeleted = ids.filter((id) => state.deletedWorkIds.has(id));
            const removedLocally =
              stillDeleted.length && typeof excludeDeletedWorksLocally === "function"
                ? excludeDeletedWorksLocally(stillDeleted)
                : 0;
            if ((refreshFailed || removedLocally > 0) && stillDeleted.length && typeof pruneDeletedRunAndWorkState === "function") {
              pruneDeletedRunAndWorkState(stillDeleted, null, affectedSessionIds);
            }
          } else {
            if (typeof pruneDeletedRunAndWorkState === "function") {
              pruneDeletedRunAndWorkState(ids, res.sessions, affectedSessionIds);
            }
            mergeSessionsFromServer(res.sessions);
            if (typeof markSessionsSyncApplied === "function") markSessionsSyncApplied(seq);
          }
        } else {
          if (typeof excludeDeletedWorksLocally === "function") excludeDeletedWorksLocally(ids);
          if (typeof pruneDeletedRunAndWorkState === "function") {
            pruneDeletedRunAndWorkState(ids, null, affectedSessionIds);
          }
        }
        state.worksSelectedIds.clear();
        if (!sessions.some((s) => s.id === state.activeSessionId)) {
          state.activeSessionId = sessions[0]?.id || null;
          loadSessionIntoState(sessions[0]);
        } else if (getActiveSession()?.id === prevSessId && getActiveSession()?.title !== prevSessTitle) {
          loadSessionIntoState(getActiveSession());
        }
        if (state.draftVersionSessionId && !getActiveSession()?.runs?.length) {
          state.draftVersionSessionId = null;
        }
        lastMultiStageSig = "";
        lastWorksRenderSig = "";
        renderHistory();
        syncStudioUI();
        renderWorksView();
        refreshTrashPanelSafe();
        if (typeof broadcastSyncEvent === "function") {
          broadcastSyncEvent("works_deleted", { workIds: ids, sessionIds: affectedSessionIds });
          broadcastSyncEvent("trash_changed", {});
        }
        const refreshFailNote = refreshFailed ? "（列表刷新失败，请稍后刷新查看）" : "";
        const delCount = Number.isFinite(Number(res.deleted)) ? Number(res.deleted) : ids.length;
        if (delCount <= 0) {
          showToast(`所选作品已不存在${refreshFailNote}`);
        } else {
          const msg = (hasRefVideoJob
            ? `已删除 ${delCount} 张作品（移入回收站），关联的已提交视频任务将继续完成`
            : `已删除 ${delCount} 张作品（已移入回收站，7 天内可恢复）`) + refreshFailNote;
          if (typeof openTrashPanel === "function" || ($("#open-trash-btn") && typeof loadTrashItems === "function")) {
            showToast(msg, "查看回收站", openTrashPanelSafe);
          } else {
            showToast(hasRefVideoJob ? msg : `已删除 ${delCount} 张作品${refreshFailNote}`);
          }
        }
      } catch (err) {
        showToast(err.message);
      } finally {
        isBatchDeletingWorks = false;
        if (btn) btn.disabled = false;
      }
    });

    // Work Detail Lightbox Actions
    $("#work-prev-btn").addEventListener("click", () => stepWorkDetail(-1));
    $("#work-next-btn").addEventListener("click", () => stepWorkDetail(1));
    $("#work-detail-star-btn").addEventListener("click", () => toggleWorkStar(state.activeDetailWorkId));
    $("#work-detail-caption-btn").addEventListener("click", () => openPostCaptionFor(state.activeDetailWorkId));
    $("#work-detail-copy-btn")?.addEventListener("click", () => {
      const w = findWorkById(state.activeDetailWorkId);
      if (w) copyImageToClipboard(state.detailShowOrig && w.item.captionedImage ? w.item.image : getWorkDisplayUrl(w.item));
    });
    $("#work-detail-orig-toggle-btn")?.addEventListener("click", () => {
      state.detailShowOrig = !state.detailShowOrig;
      syncWorkDetailDialog();
    });
    $("#work-detail-reuse-btn").addEventListener("click", () => reuseWorkInStudio(state.activeDetailWorkId));
    $("#work-detail-delete-btn").addEventListener("click", async () => {
      if (isDeletingDetailWork) return;
      const btn = $("#work-detail-delete-btn");
      const id = state.activeDetailWorkId;
      if (!id) return;
      isDeletingDetailWork = true;
      if (btn) btn.disabled = true;
      try {
        const ok = await deleteWorkItem(id);
        if (ok && state.activeDetailWorkId === id) closeDialogSmooth($("#work-detail-dialog"));
      } finally {
        isDeletingDetailWork = false;
        if (btn) btn.disabled = false;
      }
    });

    // Race-free Backend Prompt Enhancer (scene mode only)
    const doEnhance = async () => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      if (state.creationType === "sticker") return;
      const myToken = ++enhanceToken;
      const startSessionId = state.activeSessionId;
      const startCreationType = state.creationType;
      const startRunId = getActiveRun()?.id || null;
      const sceneEl = $("#scene-input");
      const origText = sceneEl?.value || "";
      const enhBtn1 = $("#enhance-btn");
      const enhBtn2 = $("#wb-enhance-btn");
      if (enhBtn1) enhBtn1.disabled = true;
      if (enhBtn2) enhBtn2.disabled = true;
      const isStillValid = () => (
        myToken === enhanceToken
        && state.activeSessionId === startSessionId
        && state.creationType === "scene"
        && startCreationType === "scene"
        && (getActiveRun()?.id || null) === startRunId
      );
      try {
        const res = await apiJson("/api/enhance-prompt", {
          method: "POST",
          body: JSON.stringify({
            creationType: startCreationType,
            scene: origText,
            styleMode: state.styleMode,
            worldId: state.styleMode === "world" ? state.worldId : null,
          }),
        });
        if (!isStillValid() || ($("#scene-input")?.value || "") !== origText) {
          return;
        }
        syncSceneInput(res.enhanced);
        showToast("已智能补充环境与光影细节");
      } catch (err) {
        if (!isStillValid()) return;
        showToast(err.message);
      } finally {
        if (myToken === enhanceToken) {
          if (enhBtn1) enhBtn1.disabled = false;
          if (enhBtn2) enhBtn2.disabled = false;
        }
      }
    };
    $("#enhance-btn")?.addEventListener("click", doEnhance);
    $("#wb-enhance-btn")?.addEventListener("click", doEnhance);

    // Style mode tabs (fully synced both directions!)
    $$(".mode-tab[data-style-mode]").forEach((tab) => {
      tab.addEventListener("click", () => {
        state.styleMode = tab.dataset.styleMode;
        syncStyleModeControls();
      });
    });
    $$("[data-wb-style-mode]").forEach((b) => {
      b.addEventListener("click", () => {
        state.styleMode = b.dataset.wbStyleMode;
        syncStyleModeControls();
      });
    });

    $("#apply-custom-style-btn")?.addEventListener("click", () => {
      state.styleMode = "custom";
      state.customStyleText = ($("#popover-custom-style")?.value || "").trim();
      if ($("#custom-style-input")) $("#custom-style-input").value = state.customStyleText;
      if ($("#wb-custom-style-input")) $("#wb-custom-style-input").value = state.customStyleText;
      syncStyleModeControls();
      $("#style-popover")?.hidePopover?.();
    });
    const onCustomStyle = (v, sourceId) => {
      state.styleMode = "custom";
      state.customStyleText = v;
      if (sourceId !== "custom-style-input" && $("#custom-style-input")) $("#custom-style-input").value = v;
      if (sourceId !== "wb-custom-style-input" && $("#wb-custom-style-input")) $("#wb-custom-style-input").value = v;
      if (sourceId !== "popover-custom-style" && $("#popover-custom-style")) $("#popover-custom-style").value = v;
      syncStyleModeControls();
    };
    $("#custom-style-input")?.addEventListener("input", (e) => onCustomStyle(e.target.value, "custom-style-input"));
    $("#wb-custom-style-input")?.addEventListener("input", (e) => onCustomStyle(e.target.value, "wb-custom-style-input"));
    $("#popover-custom-style")?.addEventListener("input", (e) => onCustomStyle(e.target.value, "popover-custom-style"));

    // Real file upload to `/api/uploads/style-ref` (supports file picker & drag-and-drop)
    const styleRefDropzone = $('.upload-dropzone[for="style-ref-file"]');
    const uploadStyleRefFile = async (file, fileInputEl = null) => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) {
        if (fileInputEl) fileInputEl.value = "";
        state.pendingUploadReturnToStudio = false;
        return;
      }
      if (!file) {
        state.pendingUploadReturnToStudio = false;
        return;
      }
      if (isUploadingStyleRef) {
        if (fileInputEl) fileInputEl.value = "";
        showToast("正在上传上一张风格参考图，请稍候");
        return;
      }
      const allowedExts = /\.(png|jpe?g|webp)$/i;
      const mimeOk = !file.type || /^image\/(png|jpe?g|webp)$/i.test(file.type);
      const extOk = file.name ? allowedExts.test(file.name) : Boolean(file.type);
      if (!mimeOk || !extOk) {
        if (fileInputEl) fileInputEl.value = "";
        state.pendingUploadReturnToStudio = false;
        showToast("仅支持 PNG、JPG、JPEG 或 WebP 格式的图片");
        return;
      }
      if (!(file.size > 0)) {
        if (fileInputEl) fileInputEl.value = "";
        state.pendingUploadReturnToStudio = false;
        showToast("所选图片文件为空，请重新选择");
        return;
      }
      if (file.size > 15 * 1024 * 1024) {
        if (fileInputEl) fileInputEl.value = "";
        state.pendingUploadReturnToStudio = false;
        showToast("风格参考图不能超过 15 MB，请压缩后再试");
        return;
      }
      const startSessionId = state.activeSessionId;
      const myUploadSeq = ++styleRefUploadSeq;
      const wbPickBtn = $("#wb-pick-style-ref-btn");
      const goUpBtn = $("#go-upload-style-btn");
      isUploadingStyleRef = true;
      if (wbPickBtn) wbPickBtn.disabled = true;
      if (goUpBtn) goUpBtn.disabled = true;
      showToast("正在上传风格参考图…");
      const fd = new FormData();
      fd.append("file", file);
      const merged = typeof _createMergedTimeoutSignal === "function"
        ? _createMergedTimeoutSignal(null, 30000)
        : { signal: undefined, cleanup: () => {}, didTimeout: () => false };
      try {
        const resp = await fetch("/api/uploads/style-ref", { method: "POST", body: fd, signal: merged.signal });
        let data = {};
        try {
          data = await resp.json();
        } catch (parseErr) {
          if (merged.didTimeout() || parseErr?.name === "AbortError") throw parseErr;
          data = {};
        }
        if (!resp.ok) throw new Error(data.error || "上传失败");
        if (myUploadSeq !== styleRefUploadSeq || state.activeSessionId !== startSessionId) {
          state.pendingUploadReturnToStudio = false;
          showToast("风格参考图已上传，但你已切换创作会话，未自动覆盖当前画风");
          return;
        }
        const safeUrl = safeAssetUrl(data.url, "");
        if (!safeUrl) throw new Error("上传返回的参考图地址无效");
        if (state.creationType === "sticker") {
          setCreationType("scene", { silent: true });
        }
        state.styleMode = "ref";
        state.styleRefUrl = safeUrl;
        state.styleRefName = data.name;
        syncStudioUI();
        $("#style-popover").hidePopover?.();
        if (state.pendingUploadReturnToStudio) {
          state.pendingUploadReturnToStudio = false;
          switchView("studio");
        }
        showToast(`已上传风格参考图：${data.name}`);
      } catch (err) {
        state.pendingUploadReturnToStudio = false;
        showToast(merged.didTimeout() ? "风格参考图上传超时，请检查本地服务或网络后重试" : err.message);
      } finally {
        merged.cleanup();
        isUploadingStyleRef = false;
        if (wbPickBtn) wbPickBtn.disabled = false;
        if (goUpBtn) goUpBtn.disabled = false;
        if (fileInputEl) fileInputEl.value = "";
      }
    };
    $("#style-ref-file")?.addEventListener("cancel", () => {
      state.pendingUploadReturnToStudio = false;
    });
    styleRefDropzone?.addEventListener("click", (e) => {
      if (e.target === $("#style-ref-file")) return;
      state.pendingUploadReturnToStudio = false;
    });
    styleRefDropzone?.addEventListener("dragover", (e) => {
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
    });
    styleRefDropzone?.addEventListener("drop", (e) => {
      e.preventDefault();
      state.pendingUploadReturnToStudio = false;
      const droppedFile = e.dataTransfer?.files?.[0] || null;
      if (droppedFile) uploadStyleRefFile(droppedFile, $("#style-ref-file"));
    });
    $("#style-ref-file")?.addEventListener("change", (e) => {
      uploadStyleRefFile(e.target.files?.[0] || null, e.target);
    });

    const applyMoodBoard = () => {
      state.styleMode = "ref";
      state.styleRefUrl = "assets/styles/azure_horizon.jpg";
      state.styleRefName = "晴空微风纯氛围板";
      syncStudioUI();
      $("#style-popover")?.hidePopover?.();
      showToast("已载入晴空微风纯氛围板");
    };
    $("#use-builtin-mood-btn")?.addEventListener("click", applyMoodBoard);
    $("#wb-use-mood-board-btn")?.addEventListener("click", applyMoodBoard);
    $("#wb-pick-style-ref-btn")?.addEventListener("click", () => {
      state.pendingUploadReturnToStudio = false;
      $("#style-ref-file")?.click();
    });
    $("#go-upload-style-btn")?.addEventListener("click", () => {
      state.pendingUploadReturnToStudio = true;
      $("#style-ref-file")?.click();
    });

    $$("[data-speed]").forEach((b) => {
      b.addEventListener("click", () => {
        if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
        const mySeq = ++speedSwitchSeq;
        const prev = state.speed;
        state.speed = b.dataset.speed;
        syncStudioUI();
        persistSettingPatch({ quality: state.speed }, () => {
          if (mySeq !== speedSwitchSeq) return;
          state.speed = prev;
          syncStudioUI();
        });
      });
    });

    // Settings Dialog
    let resumeLocalInstallIfRunning = () => {};
    let abortAllInstallPolls = () => {};
    const syncLocalInstallRunningOnClose = () => {
      if (!state.isLocalInstallRunning) return;
      ensureBackgroundInstallWatcher();
    };
    const resetSettingsTransientUI = () => {
      if (typeof cancelEndpointPreviews === "function") cancelEndpointPreviews("all");
      if (typeof abortCloudModelFetch === "function") abortCloudModelFetch();
      abortCloudTestProbe();
      abortVideoTestProbe();
      abortCloudImport();
      abortVideoImport();
      abortLocalEngineProbe();
      lastTestedCloudSig = "";
      lastTestedVideoSig = "";
      state.lastCloudTestSig = "";
      state.lastVideoTestSig = "";
      state.lastCloudKeyResults = [];
      state.lastVideoKeyResults = [];
      state.lastCloudKeyResultsSig = "";
      state.lastVideoKeyResultsSig = "";
      const cRes = $("#cloud-test-result");
      if (cRes) { cRes.hidden = true; cRes.textContent = ""; cRes.className = "cloud-test-result"; }
      const vRes = $("#video-test-result");
      if (vRes) { vRes.hidden = true; vRes.textContent = ""; vRes.className = "cloud-test-result"; }
      const cImpBox = $("#cloud-import-box");
      if (cImpBox) cImpBox.hidden = true;
      const cImpBtn = $("#toggle-cloud-import-btn");
      if (cImpBtn) cImpBtn.setAttribute("aria-expanded", "false");
      const cImpTa = $("#cloud-import-textarea");
      if (cImpTa) cImpTa.value = "";
      const vImpBox = $("#video-import-box");
      if (vImpBox) vImpBox.hidden = true;
      const vImpBtn = $("#toggle-video-import-btn");
      if (vImpBtn) vImpBtn.setAttribute("aria-expanded", "false");
      const vImpTa = $("#video-import-textarea");
      if (vImpTa) vImpTa.value = "";
    };
    const openSettingsAt = (tabId = "general") => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      applyScheme(getCurrentScheme(), false, { broadcast: false });
      switchSettingsTab(tabId);
      resetSettingsTransientUI();
      cloudBackupTouched = false;
      videoBackupTouched = false;
      syncEnvironmentUI(true);
      hydrateCustomHeadersInputs();
      updateUrlSchemeWarn($("#cloud-url-input"), $("#cloud-url-scheme-warn"));
      updateUrlSchemeWarn($("#video-url-input"), $("#video-url-scheme-warn"));
      if (typeof syncEndpointPreview === "function") {
        syncEndpointPreview("image");
        syncEndpointPreview("video");
      }
      snapshotSettingsFallback("all");
      openDialogModal($("#settings-dialog"));
      if (tabId === "engine") resumeLocalInstallIfRunning();
    };
    const resetDiscardedSettingsInputs = () => {
      if (typeof clearKeyManagerMeta === "function") clearKeyManagerMeta("all");
      cloudBackupTouched = false;
      videoBackupTouched = false;
      if (environment && typeof syncEnvironmentUI === "function") {
        syncEnvironmentUI(true);
      } else {
        if (typeof hydrateEngineInputsFromSettings === "function") hydrateEngineInputsFromSettings();
        if (typeof hydrateVideoSettingsInputs === "function") hydrateVideoSettingsInputs();
      }
      hydrateCustomHeadersInputs();
      if (typeof cancelEndpointPreviews === "function") cancelEndpointPreviews("all");
    };
    const cleanupAndCloseSettings = (dlg = $("#settings-dialog")) => {
      abortAllInstallPolls();
      resetSettingsTransientUI();
      resetDiscardedSettingsInputs();
      closeDialogSmooth(dlg);
    };
    $("#close-settings-btn")?.addEventListener("click", () => {
      if (!shouldAllowCloseSettings()) return;
      cleanupAndCloseSettings($("#settings-dialog"));
    });
    $("#settings-dialog")?.addEventListener("cancel", (e) => {
      if (e.defaultPrevented || (typeof isImeConfirmGuardActive === "function" && isImeConfirmGuardActive(e, document.activeElement))) {
        e.preventDefault();
        return;
      }
      if (!shouldAllowCloseSettings()) {
        e.preventDefault();
        return;
      }
      abortAllInstallPolls();
      resetSettingsTransientUI();
      resetDiscardedSettingsInputs();
    });
    // CS-UX-21: closedby="none" suppresses native cancel events on Escape in Chromium;
    // listen on document so Escape still works after a save button disables and blurs focus to body.
    document.addEventListener("keydown", (e) => {
      if (typeof isImeConfirmGuardActive === "function" ? isImeConfirmGuardActive(e, document.activeElement) : (e.isComposing || e.keyCode === 229)) return;
      if (e.key !== "Escape") return;
      const dlg = $("#settings-dialog");
      if (!dlg?.open) return;
      if (document.querySelector("[popover]:popover-open:not(#app-toast)") || document.querySelector(".popover-panel:not([hidden])")) return;
      const topDlg = typeof getTopmostOpenDialog === "function"
        ? getTopmostOpenDialog()
        : (() => {
            const openDialogs = [...document.querySelectorAll("dialog[open]")];
            return openDialogs.length ? openDialogs[openDialogs.length - 1] : null;
          })();
      if (topDlg !== dlg) return;
      const searchEl = $("#settings-search");
      if (searchEl && e.target === searchEl && searchEl.value) {
        searchEl.value = "";
        searchEl.dispatchEvent(new Event("input", { bubbles: true }));
        e.preventDefault();
        e.stopPropagation();
        return;
      }
      e.preventDefault();
      e.stopPropagation();
      if (!shouldAllowCloseSettings()) return;
      cleanupAndCloseSettings(dlg);
    });
    let settingsInnerPointerDown = false;
    $("#settings-dialog")?.addEventListener("pointerdown", (e) => {
      settingsInnerPointerDown = e.target !== e.currentTarget;
    });
    $("#settings-dialog")?.addEventListener("click", (e) => {
      const startedInside = settingsInnerPointerDown;
      settingsInnerPointerDown = false;
      if (e.target !== e.currentTarget || startedInside) return;
      if (!shouldAllowCloseSettings()) return;
      cleanupAndCloseSettings($("#settings-dialog"));
    });
    $("#settings-dialog")?.addEventListener("close", () => {
      abortAllInstallPolls();
      resetSettingsTransientUI();
      resetDiscardedSettingsInputs();
      syncLocalInstallRunningOnClose();
    });
    $$("[data-dismiss-inline-error]").forEach((btn) => {
      btn.addEventListener("click", () => hideInlineError(btn.dataset.dismissInlineError));
    });
    $$("[data-inline-error-settings]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const targetTab = btn.dataset.inlineErrorSettings || "engine";
        if ($("#video-gen-dialog")?.open) closeDialogSmooth($("#video-gen-dialog"));
        openSettingsAt(targetTab);
      });
    });
    $("#open-settings-btn").addEventListener("click", () => openSettingsAt("general"));
    $("#open-engine-btn").addEventListener("click", () => openSettingsAt("engine"));
    $$(".settings-nav-item").forEach((b) => b.addEventListener("click", () => {
      switchSettingsTab(b.dataset.settingsTab);
      if (b.dataset.settingsTab === "engine") resumeLocalInstallIfRunning();
    }));

    $("#settings-search").addEventListener("input", (e) => {
      const q = e.target.value.trim().toLowerCase();
      if (!q) {
        switchSettingsTab(state.activeSettingsTab || "general");
        return;
      }
      $("#settings-section-title").textContent = "搜索结果";
      $("#settings-section-desc").textContent = `包含“${e.target.value.trim()}”的设置项`;
      $$(".settings-nav-item").forEach((b) => b.classList.remove("active"));
      let totalMatches = 0;
      $$(".settings-pane").forEach((pane) => {
        let paneHits = 0;
        pane.querySelectorAll(".settings-block").forEach((blk) => {
          const hit = `${blk.dataset.searchText || ""} ${blk.textContent}`.toLowerCase().includes(q);
          blk.hidden = !hit;
          if (hit) paneHits += 1;
        });
        pane.hidden = paneHits === 0;
        totalMatches += paneHits;
      });
      $("#settings-empty-state").hidden = totalMatches > 0;
    });

    $$("#setting-scheme-seg .mini-seg-btn").forEach((b) => b.addEventListener("click", () => applyScheme(b.dataset.scheme, true)));
    $$("#setting-submit-key-seg .mini-seg-btn").forEach((b) => b.addEventListener("click", () => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      const mySeq = ++submitKeySwitchSeq;
      const prev = state.submitKey;
      state.submitKey = b.dataset.submitKey;
      $$("#setting-submit-key-seg .mini-seg-btn").forEach((x) => {
        const active = x === b;
        x.classList.toggle("active", active);
        x.setAttribute("aria-pressed", String(active));
      });
      persistSettingPatch({ submit_key: state.submitKey }, () => {
        if (mySeq !== submitKeySwitchSeq) return;
        state.submitKey = prev;
        $$("#setting-submit-key-seg .mini-seg-btn").forEach((x) => {
          const active = x.dataset.submitKey === prev;
          x.classList.toggle("active", active);
          x.setAttribute("aria-pressed", String(active));
        });
      });
    }));
    $$("#setting-queue-seg .mini-seg-btn").forEach((b) => b.addEventListener("click", () => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      const mySeq = ++queueModeSwitchSeq;
      const prev = serverSettings.queue_mode || "queue";
      const qm = b.dataset.queueMode;
      $$("#setting-queue-seg .mini-seg-btn").forEach((x) => {
        const active = x === b;
        x.classList.toggle("active", active);
        x.setAttribute("aria-pressed", String(active));
      });
      persistSettingPatch({ queue_mode: qm }, () => {
        if (mySeq !== queueModeSwitchSeq) return;
        $$("#setting-queue-seg .mini-seg-btn").forEach((x) => {
          const active = x.dataset.queueMode === prev;
          x.classList.toggle("active", active);
          x.setAttribute("aria-pressed", String(active));
        });
      });
    }));
    $("#setting-keep-versions").addEventListener("change", (e) => {
      const checked = e.target.checked;
      persistSettingPatch({ keep_versions: checked }, () => { e.target.checked = !checked; });
    });
    $("#setting-prevent-sleep")?.addEventListener("change", (e) => {
      const checked = e.target.checked;
      persistSettingPatch({ prevent_sleep: checked }, () => {
        e.target.checked = !checked;
        if (!checked) {
          if (typeof hasAnyLongRunningTask === "function" && hasAnyLongRunningTask()) {
            acquireWakeLockIfEnabled();
          }
        } else {
          releaseWakeLock();
        }
      });
      if (checked) {
        if (typeof hasAnyLongRunningTask === "function" && hasAnyLongRunningTask()) {
          acquireWakeLockIfEnabled();
        }
      } else {
        releaseWakeLock();
      }
    });
    $("#setting-update-check")?.addEventListener("change", (e) => {
      const checked = e.target.checked;
      if (!checked) {
        const banner = $("#update-banner");
        if (banner) banner.hidden = true;
      }
      persistSettingPatch({ update_check_enabled: checked }, () => { e.target.checked = !checked; });
    });
    $("#setting-auto-yield-light").addEventListener("change", (e) => {
      const checked = e.target.checked;
      state.autoYieldLight = checked;
      persistSettingPatch({ auto_yield_light: checked }, () => { state.autoYieldLight = !checked; e.target.checked = !checked; });
    });

    $("#clear-cloud-key-btn")?.addEventListener("click", async () => {
      const btn = $("#clear-cloud-key-btn");
      if (!btn || btn.disabled || isSavingEngineSettings) return;
      if (!window.confirm("确定要清除本地保存的云端 API Key 吗？清除后需重新填写密钥才能使用云端生图。")) return;
      abortCloudTestProbe();
      abortCloudImport();
      if (typeof abortCloudModelFetch === "function") abortCloudModelFetch();
      const saveBtn = $("#save-engine-settings-btn");
      isSavingEngineSettings = true;
      btn.disabled = true;
      if (saveBtn) saveBtn.disabled = true;
      try {
        await putSettingsSequenced({ clear_cloud_api_key: true });
        syncCloudReadinessInEnv();
        const cloudKey = $("#cloud-key-input");
        if (cloudKey) {
          cloudKey.value = "";
          cloudKey.placeholder = serverSettings.cloud_api_key_set
            ? `已配置密钥（${serverSettings.cloud_api_key_masked}），留空则保持不变`
            : "请输入 API Key（未配置）";
        }
        btn.hidden = !serverSettings.cloud_api_key_set;
        const cloudBadge = $("#setting-cloud-badge");
        if (cloudBadge) {
          cloudBadge.textContent = environment?.cloud_configured ? "已配置" : "未配置";
          cloudBadge.classList.toggle("ok", Boolean(environment?.cloud_configured));
        }
        syncChannelUI();
        lastTestedCloudSig = "";
        state.lastCloudTestSig = "";
        state.lastCloudKeyResults = [];
        state.lastCloudKeyResultsSig = "";
        if (typeof clearKeyManagerMeta === "function") clearKeyManagerMeta("image");
        if (typeof invalidateCloudTestResult === "function") invalidateCloudTestResult("image");
        if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("settings_changed", {});
        const resBox = $("#cloud-test-result");
        if (resBox) { resBox.hidden = true; resBox.textContent = ""; }
        snapshotSettingsFallback("image");
        if (serverSettings.cloud_api_key_from_env) {
          showToast("已清除界面保存的密钥（当前仍由 .env 中的 NAIWA_CLOUD_API_KEY 提供，如需彻底移除请编辑 .env）");
        } else {
          showToast("已清除本地保存的云端 API Key");
        }
      } catch (err) {
        showToast(err.message);
      } finally {
        isSavingEngineSettings = false;
        btn.disabled = false;
        if (saveBtn) saveBtn.disabled = false;
      }
    });

    // Persistent stage error diagnostic card actions
    $("#dismiss-error-card-btn")?.addEventListener("click", () => {
      state.lastErrorDiagnostic = null;
      renderErrorDiagnosticCard();
    });
    $("#studio-error-settings-btn")?.addEventListener("click", () => {
      openSettingsAt("engine");
    });
    $("#studio-error-copy-trace-btn")?.addEventListener("click", async () => {
      const diag = state.lastErrorDiagnostic;
      if (!diag?.traceIds) return;
      const lines = Object.entries(diag.traceIds).map(([k, v]) => `${k}: ${v}`).join("\n");
      const text = `错误类型: ${diag.category || "relay"}\n错误说明: ${diag.message || ""}\n${lines}`;
      try {
        await navigator.clipboard.writeText(text);
        showToast("已复制排查凭据，可直接发给平台客服核对记录");
      } catch (_) {
        showToast("当前环境不支持自动复制，请手动截屏保存");
      }
    });

    // 5-in-1 Cloud Config Import
    $("#toggle-cloud-import-btn")?.addEventListener("click", () => {
      const box = $("#cloud-import-box");
      const btn = $("#toggle-cloud-import-btn");
      if (!box) return;
      box.hidden = !box.hidden;
      if (btn) btn.setAttribute("aria-expanded", String(!box.hidden));
      if (!box.hidden) $("#cloud-import-textarea")?.focus();
    });
    $("#cancel-cloud-import-btn")?.addEventListener("click", () => {
      const box = $("#cloud-import-box");
      const btn = $("#toggle-cloud-import-btn");
      if (box) box.hidden = true;
      if (btn) btn.setAttribute("aria-expanded", "false");
    });
    $("#apply-cloud-import-btn")?.addEventListener("click", async () => {
      const raw = ($("#cloud-import-textarea")?.value || "").trim();
      if (!raw) {
        showToast("请先粘贴配置文本（支持 cURL / cherrystudio:// / chatbox:// / NextChat / .env）");
        return;
      }
      const parseBtn = $("#apply-cloud-import-btn");
      abortCloudImport();
      const ctrl = new AbortController();
      cloudImportAbort = ctrl;
      if (parseBtn) parseBtn.disabled = true;
      abortCloudTestProbe();
      if (typeof abortCloudModelFetch === "function") abortCloudModelFetch();
      try {
        const parsed = await apiJson("/api/setup/parse-import", {
          method: "POST",
          body: JSON.stringify({ text: raw }),
          signal: ctrl.signal,
        });
        if (cloudImportAbort !== ctrl || !$("#settings-dialog")?.open) return;
        const prevUrlVal = ($("#cloud-url-input")?.value || "").trim();
        const prevScope = extractCredentialScope(prevUrlVal);
        const nextScope = parsed.api_base ? extractCredentialScope(parsed.api_base) : prevScope;
        const switchedDomain = Boolean(parsed.api_base && prevUrlVal && nextScope !== prevScope);
        const extraWarnings = [];
        const filled = [];
        if (parsed.api_base && $("#cloud-url-input")) {
          $("#cloud-url-input").value = parsed.api_base;
          filled.push("接口地址");
        }
        if (switchedDomain) {
          if (!parsed.api_key && $("#cloud-key-input")) {
            $("#cloud-key-input").value = "";
            extraWarnings.push("已切换域名且导入文本不含密钥，请重新填写 API Key");
          }
          if (typeof clearKeyManagerMeta === "function") clearKeyManagerMeta("image");
          const cKeyIn = $("#cloud-key-input");
          if (cKeyIn) cKeyIn.placeholder = "请输入 API Key（已切换域名）";
          const cClr = $("#clear-cloud-key-btn");
          if (cClr) cClr.hidden = true;
          if ($("#cloud-backup-url-input")) $("#cloud-backup-url-input").value = "";
          cloudBackupTouched = false;
          if ($("#cloud-key-pool-mode-select")) $("#cloud-key-pool-mode-select").value = "client_rotate";
          if ($("#cloud-custom-headers-input")) $("#cloud-custom-headers-input").value = "";
          if (typeof parsed.exact_url !== "boolean" && $("#cloud-exact-url-switch")) {
            $("#cloud-exact-url-switch").checked = Boolean(parsed.api_base && parsed.api_base.endsWith("#"));
          }
          if (!parsed.auth_mode && $("#cloud-auth-mode-select")) {
            $("#cloud-auth-mode-select").value = "auto";
          }
        }
        if (parsed.api_key && $("#cloud-key-input")) {
          if (typeof clearKeyManagerMeta === "function") clearKeyManagerMeta("image");
          $("#cloud-key-input").value = parsed.api_key;
          filled.push("密钥");
        }
        if (parsed.model && $("#cloud-model-input")) {
          $("#cloud-model-input").value = parsed.model;
          filled.push("模型名");
        }
        if (parsed.protocol && $("#cloud-protocol-select")) {
          _setSelectValueSafe($("#cloud-protocol-select"), parsed.protocol, "auto");
          filled.push("接口协议");
        }
        if (parsed.auth_mode && $("#cloud-auth-mode-select")) {
          _setSelectValueSafe($("#cloud-auth-mode-select"), parsed.auth_mode, "auto");
        }
        if (typeof parsed.exact_url === "boolean" && $("#cloud-exact-url-switch")) {
          $("#cloud-exact-url-switch").checked = parsed.exact_url;
        }
        lastTestedCloudSig = "";
        state.lastCloudTestSig = "";
        state.lastCloudKeyResults = [];
        state.lastCloudKeyResultsSig = "";
        if (parsed.api_base && typeof clearFetchedCloudModels === "function") clearFetchedCloudModels("image");
        if (typeof invalidateCloudTestResult === "function") invalidateCloudTestResult("image");
        const cResBox = $("#cloud-test-result");
        if (cResBox) { cResBox.hidden = true; cResBox.textContent = ""; }
        triggerEndpointPreview("image");
        const box = $("#cloud-import-box");
        if (box) box.hidden = true;
        $("#toggle-cloud-import-btn")?.setAttribute("aria-expanded", "false");
        if ($("#cloud-import-textarea")) $("#cloud-import-textarea").value = "";
        const mergedWarns = [
          ...(Array.isArray(parsed.warnings) ? parsed.warnings : []),
          ...extraWarnings,
        ];
        const warnText = mergedWarns.length
          ? `；注意：${mergedWarns.join(" / ")}`
          : "";
        showToast(
          filled.length
            ? `已解析填入 ${filled.join("、")}（请点击「测试云端连通」后保存）${warnText}`
            : `未能从文本中识别出接口地址或密钥，请检查粘贴内容${warnText}`
        );
      } catch (err) {
        if (err?.name === "AbortError" || cloudImportAbort !== ctrl) return;
        showToast(err.message);
      } finally {
        if (cloudImportAbort === ctrl) {
          cloudImportAbort = null;
          if (parseBtn) parseBtn.disabled = false;
        }
      }
    });

    $("#copy-cloud-url-btn")?.addEventListener("click", () => copyUrlWithFallback("image"));
    $("#reset-cloud-url-btn")?.addEventListener("click", () => resetUrlWithFallback("image"));
    $("#fetch-cloud-models-btn")?.addEventListener("click", async () => {
      const btn = $("#fetch-cloud-models-btn");
      if (!btn || btn.disabled) return;
      if (typeof fetchCloudModelList !== "function") {
        showToast("当前版本暂未挂载模型列表拉取功能");
        return;
      }
      try {
        await fetchCloudModelList("image");
      } catch (err) {
        showToast(err.message || "拉取模型列表失败");
      }
    });
    $("#cloud-key-manager-btn")?.addEventListener("click", () => {
      const panel = $("#cloud-key-manager-panel");
      const btn = $("#cloud-key-manager-btn");
      if (!panel) return;
      const willOpen = panel.hidden;
      panel.hidden = !willOpen;
      if (btn) btn.setAttribute("aria-expanded", String(willOpen));
      if (willOpen && typeof renderKeyManagerPanel === "function") renderKeyManagerPanel("image");
    });

    $("#cloud-url-input")?.addEventListener("input", () => {
      if (typeof clearFetchedCloudModels === "function") clearFetchedCloudModels("image");
      triggerEndpointPreview("image");
      markCloudTestDirty("image");
    });
    $("#cloud-model-input")?.addEventListener("input", () => {
      triggerEndpointPreview("image");
      markCloudTestDirty("image");
    });
    $("#cloud-key-input")?.addEventListener("input", () => {
      markCloudTestDirty("image");
      const kmPanel = $("#cloud-key-manager-panel");
      if (kmPanel && !kmPanel.hidden && typeof renderKeyManagerPanel === "function") renderKeyManagerPanel("image");
    });
    $("#cloud-auth-mode-select")?.addEventListener("change", () => markCloudTestDirty("image"));
    $("#cloud-key-pool-mode-select")?.addEventListener("change", () => {
      markCloudTestDirty("image");
      const kmPanel = $("#cloud-key-manager-panel");
      if (kmPanel && !kmPanel.hidden && typeof renderKeyManagerPanel === "function") renderKeyManagerPanel("image");
    });
    $("#cloud-backup-url-input")?.addEventListener("input", () => {
      cloudBackupTouched = true;
      markCloudTestDirty("image");
    });
    $("#cloud-custom-headers-input")?.addEventListener("input", (e) => {
      e.currentTarget?.removeAttribute("aria-invalid");
      markCloudTestDirty("image");
    });
    $("#cloud-protocol-select")?.addEventListener("change", () => {
      abortCloudTestProbe();
      abortCloudImport();
      if (typeof abortCloudModelFetch === "function") abortCloudModelFetch();
      if (typeof clearKeyManagerMeta === "function") clearKeyManagerMeta("image");
      const prevCloudUrl = ($("#cloud-url-input")?.value || "").trim();
      const pId = $("#cloud-protocol-select")?.value || "auto";
      const protos = imageModelsCatalog?.protocols || [];
      const meta = protos.find((p) => p.id === pId);
      if (meta) {
        const knownBases = new Set(protos.map((p) => String(p.default_api_base || "").trim()));
        const knownModels = new Set(protos.map((p) => String(p.default_model || "").trim()));
        const uIn = $("#cloud-url-input");
        if (uIn) {
          const curU = (uIn.value || "").trim();
          if (meta.default_api_base) {
            uIn.placeholder = meta.default_api_base;
            if (!curU || knownBases.has(curU)) uIn.value = meta.default_api_base;
          }
        }
        const mIn = $("#cloud-model-input");
        if (mIn) {
          const curM = (mIn.value || "").trim();
          if (meta.default_model) {
            mIn.placeholder = meta.default_model;
            if (!curM || knownModels.has(curM)) mIn.value = meta.default_model;
          }
        }
        const aSel = $("#cloud-auth-mode-select");
        if (aSel && meta.default_auth_mode) {
          _setSelectValueSafe(aSel, meta.default_auth_mode, "auto");
        }
      }
      if ((($("#cloud-url-input")?.value || "").trim()) !== prevCloudUrl && typeof clearFetchedCloudModels === "function") {
        clearFetchedCloudModels("image");
      }
      triggerEndpointPreview("image");
      markCloudTestDirty("image");
    });
    $("#cloud-exact-url-switch")?.addEventListener("change", () => {
      triggerEndpointPreview("image");
      markCloudTestDirty("image");
    });

    const scheduleCoalescedSetting = async (writer, key, nextVal, { defaultVal = "auto", applyUI, onFinalSuccess, onFinalRollback } = {}) => {
      if (!writer.saving) {
        writer.confirmed = serverSettings[key] || defaultVal;
      }
      if (!writer.saving && nextVal === writer.confirmed) return;
      writer.applyUI = applyUI;
      writer.onFinalSuccess = onFinalSuccess;
      writer.onFinalRollback = onFinalRollback;
      if (typeof writer.applyUI === "function") writer.applyUI(nextVal);
      writer.queued = nextVal;
      if (writer.saving) return;
      writer.saving = true;
      try {
        while (writer.queued !== null) {
          const target = writer.queued;
          writer.queued = null;
          if (target === writer.confirmed) {
            if (writer.queued === null && typeof writer.onFinalSuccess === "function") {
              writer.onFinalSuccess(target, false);
            }
            continue;
          }
          const ok = await persistSettingPatch({ [key]: target });
          if (ok) writer.confirmed = target;
          if (writer.queued !== null) continue;
          if (ok) {
            if (typeof writer.onFinalSuccess === "function") writer.onFinalSuccess(target, true);
          } else {
            if (typeof writer.applyUI === "function") writer.applyUI(writer.confirmed);
            if (typeof writer.onFinalRollback === "function") writer.onFinalRollback(writer.confirmed);
          }
        }
      } finally {
        writer.saving = false;
      }
    };

    const MAX_LORA_UPLOAD_BYTES = 512 * 1024 * 1024;
    const LORA_IMPORT_TIMEOUT_MS = 120000;
    const createTimeoutSignalSafe = (ms) => {
      if (typeof _createMergedTimeoutSignal === "function") {
        return _createMergedTimeoutSignal(null, ms);
      }
      const ctrl = new AbortController();
      let timedOut = false;
      const timer = setTimeout(() => {
        timedOut = true;
        try { ctrl.abort(); } catch (_) {}
      }, ms);
      return {
        signal: ctrl.signal,
        didTimeout: () => timedOut,
        cleanup: () => clearTimeout(timer),
      };
    };

    $("#save-local-settings-btn")?.addEventListener("click", async () => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      if (isSavingLocalSettings) return;
      const btn = $("#save-local-settings-btn");
      isSavingLocalSettings = true;
      if (btn) btn.disabled = true;
      const patch = {
        local_backend_mode: getSelectedLocalEngineMode(),
        local_lora_mode: getSelectedLocalLoraMode(),
        local_qil_path: ($("#local-qil-path-input")?.value || "").trim(),
        local_sdcpp_path: ($("#local-sdcpp-path-input")?.value || "").trim(),
        local_sdcpp_models_dir: ($("#local-sdcpp-models-dir-input")?.value || "").trim(),
        local_sdcpp_vram_gb: $("#local-sdcpp-vram-select")?.value || "auto",
      };
      try {
        const { seq } = await putSettingsSequenced(patch);
        if (typeof _settingPatchKeySeqs !== "object" || !_settingPatchKeySeqs || (_settingPatchKeySeqs.local_backend_mode || 0) <= seq) {
          localEngineWriter.confirmed = serverSettings.local_backend_mode || "auto";
        }
        if (typeof _settingPatchKeySeqs !== "object" || !_settingPatchKeySeqs || (_settingPatchKeySeqs.local_lora_mode || 0) <= seq) {
          localLoraWriter.confirmed = serverSettings.local_lora_mode || "auto";
        }
        let inspectFailed = false;
        try {
          environment = await apiJson("/api/setup/inspect");
        } catch (_) {
          inspectFailed = true;
        }
        syncEnvironmentUI({ hydrateLocal: true, hydrateCloud: false, hydrateVideo: false });
        if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("settings_changed", {});
        showToast(inspectFailed ? "已保存本地引擎设置，但环境重新检测失败，请稍后刷新" : "已保存本地引擎设置");
      } catch (err) {
        showToast(err.message);
      } finally {
        isSavingLocalSettings = false;
        if (btn) btn.disabled = false;
      }
    });

    const pickLocalQilWithNativeDialog = async (autoSave = false, triggerBtn = null) => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      const api = getDesktopApi();
      if (!api || typeof api.pick_qil_file !== "function") return;
      if (isNativePickerOpen || triggerBtn?.disabled) return;
      isNativePickerOpen = true;
      if (triggerBtn) triggerBtn.disabled = true;
      try {
        const picked = await api.pick_qil_file();
        if (!picked) return;
        const qilInput = $("#local-qil-path-input");
        if (qilInput) qilInput.value = picked;
        environment = await apiJson("/api/setup/test-engine", {
          method: "POST",
          body: JSON.stringify({ local_qil_path: picked, local_lora_mode: getSelectedLocalLoraMode() }),
        });
        if (autoSave) {
          await putSettingsSequenced({ local_qil_path: picked });
          if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("settings_changed", {});
        }
        if (qilInput) {
          qilInput.placeholder = environment?.qil_path
            ? `自动检测到：${environment.qil_path}（留空即自动使用）`
            : "例如：D:\\qwen-image-local\\qil.exe（留空自动查找）";
        }
        syncEnvironmentUI(false);
        showToast(
          environment.local_ready
            ? "已定位本地千问引擎且体检通过"
            : environment.qil_found
              ? "已找到 qil.exe，请继续补齐模型权重"
              : "所选路径未能识别为有效的 qil.exe"
        );
      } catch (err) {
        showToast(err.message);
      } finally {
        isNativePickerOpen = false;
        if (triggerBtn) triggerBtn.disabled = false;
      }
    };
    $("#browse-qil-btn")?.addEventListener("click", (e) => pickLocalQilWithNativeDialog(true, e.currentTarget));
    $("#onboard-browse-qil-btn")?.addEventListener("click", (e) => pickLocalQilWithNativeDialog(true, e.currentTarget));

    $("#browse-sdcpp-btn")?.addEventListener("click", async (e) => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      const btn = e.currentTarget || $("#browse-sdcpp-btn");
      const api = getDesktopApi();
      if (!api || typeof api.pick_sdcpp_file !== "function") return;
      if (isNativePickerOpen || btn?.disabled) return;
      isNativePickerOpen = true;
      if (btn) btn.disabled = true;
      try {
        const picked = await api.pick_sdcpp_file();
        if (!picked) return;
        const sdInput = $("#local-sdcpp-path-input");
        if (sdInput) sdInput.value = picked;
        const mode = getSelectedLocalEngineMode();
        environment = await apiJson("/api/setup/test-engine", {
          method: "POST",
          body: JSON.stringify({
            local_backend_mode: mode,
            local_lora_mode: getSelectedLocalLoraMode(),
            local_sdcpp_path: picked,
            local_sdcpp_models_dir: ($("#local-sdcpp-models-dir-input")?.value || "").trim(),
            local_sdcpp_vram_gb: $("#local-sdcpp-vram-select")?.value || "auto",
          }),
        });
        await putSettingsSequenced({ local_sdcpp_path: picked });
        if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("settings_changed", {});
        if (sdInput) {
          sdInput.placeholder = environment?.sdcpp_path
            ? `自动检测到：${environment.sdcpp_path}（留空即自动使用）`
            : "例如：D:\\qwen-image-local\\sdcpp\\sd-cli.exe（留空自动查找）";
        }
        syncEnvironmentUI(false);
        showToast(environment.sdcpp_ready ? "已定位低显存兼容引擎且权重就绪" : "已定位 sd-cli.exe，请继续补齐模型权重");
      } catch (err) {
        showToast(err.message);
      } finally {
        isNativePickerOpen = false;
        if (btn) btn.disabled = false;
      }
    });

    $("#browse-sdcpp-models-btn")?.addEventListener("click", async (e) => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      const btn = e.currentTarget || $("#browse-sdcpp-models-btn");
      const api = getDesktopApi();
      if (!api || typeof api.pick_folder !== "function") return;
      if (isNativePickerOpen || btn?.disabled) return;
      isNativePickerOpen = true;
      if (btn) btn.disabled = true;
      try {
        const picked = await api.pick_folder();
        if (!picked) return;
        const modelsInput = $("#local-sdcpp-models-dir-input");
        if (modelsInput) modelsInput.value = picked;
        await putSettingsSequenced({ local_sdcpp_models_dir: picked });
        if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("settings_changed", {});
        let probeFailed = false;
        try {
          environment = await apiJson("/api/setup/test-engine", {
            method: "POST",
            body: JSON.stringify({
              local_backend_mode: getSelectedLocalEngineMode(),
              local_lora_mode: getSelectedLocalLoraMode(),
              local_sdcpp_path: ($("#local-sdcpp-path-input")?.value || "").trim(),
              local_sdcpp_models_dir: picked,
              local_sdcpp_vram_gb: $("#local-sdcpp-vram-select")?.value || "auto",
            }),
          });
        } catch (_) {
          probeFailed = true;
        }
        if (modelsInput) {
          modelsInput.placeholder = environment?.sdcpp_models?.models_dir
            ? `自动检测到：${environment.sdcpp_models.models_dir}（留空即自动使用）`
            : "留空默认存放在数据目录或一键安装目录";
        }
        syncEnvironmentUI(false);
        showToast(probeFailed ? "已更新模型权重目录，但重新检测失败，请稍后重试" : "已更新模型权重目录并重新检测");
      } catch (err) {
        showToast(err.message);
      } finally {
        isNativePickerOpen = false;
        if (btn) btn.disabled = false;
      }
    });

    const probeLocalEngineForMode = async (mode, mySeq) => {
      const ctrl = new AbortController();
      localEngineProbeAbort = ctrl;
      try {
        const freshEnv = await apiJson("/api/setup/test-engine", {
          method: "POST",
          signal: ctrl.signal,
          body: JSON.stringify({
            local_backend_mode: mode,
            local_lora_mode: getSelectedLocalLoraMode(),
            local_qil_path: ($("#local-qil-path-input")?.value || "").trim(),
            local_sdcpp_path: ($("#local-sdcpp-path-input")?.value || "").trim(),
            local_sdcpp_models_dir: ($("#local-sdcpp-models-dir-input")?.value || "").trim(),
            local_sdcpp_vram_gb: $("#local-sdcpp-vram-select")?.value || "auto",
          }),
        });
        if (mySeq !== localEngineProbeSeq || ctrl.signal.aborted) return;
        environment = freshEnv;
        syncEnvironmentUI(false);
      } catch (err) {
        if (err?.name === "AbortError" || mySeq !== localEngineProbeSeq) return;
        showToast(err.message);
      } finally {
        if (localEngineProbeAbort === ctrl) localEngineProbeAbort = null;
      }
    };

    const applyLocalEngineModeUI = (mode) => {
      $$("#setting-local-engine-seg .mini-seg-btn").forEach((b) => {
        const active = b.dataset.localEngine === mode;
        b.classList.toggle("active", active);
        b.setAttribute("aria-pressed", String(active));
      });
      syncLocalEngineModeVisibility(mode);
    };

    $$("#setting-local-engine-seg .mini-seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
        const nextMode = btn.dataset.localEngine || "auto";
        abortLocalEngineProbe();
        const mySeq = localEngineProbeSeq;
        scheduleCoalescedSetting(localEngineWriter, "local_backend_mode", nextMode, {
          defaultVal: "auto",
          applyUI: applyLocalEngineModeUI,
          onFinalSuccess: (target, changed) => {
            if (!changed || mySeq !== localEngineProbeSeq) return;
            probeLocalEngineForMode(target, mySeq);
          },
        });
      });
    });

    const applyLocalLoraModeUI = (mode) => {
      $$("#setting-local-lora-seg .mini-seg-btn").forEach((b) => {
        const active = b.dataset.localLora === mode;
        b.classList.toggle("active", active);
        b.setAttribute("aria-pressed", String(active));
      });
      syncEnvironmentUI(false);
    };

    $$("#setting-local-lora-seg .mini-seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
        const nextMode = btn.dataset.localLora || "auto";
        scheduleCoalescedSetting(localLoraWriter, "local_lora_mode", nextMode, {
          defaultVal: "auto",
          applyUI: applyLocalLoraModeUI,
          onFinalSuccess: (target, changed) => {
            if (!changed) return;
            showToast(target === "auto" ? "已切换为自动优先使用角色专属增强" : "已切换为仅用参考图模式");
          },
        });
      });
    });

    $("#open-loras-dir-btn")?.addEventListener("click", async () => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      const btn = $("#open-loras-dir-btn");
      if (isOpeningLorasDir || btn?.disabled) return;
      isOpeningLorasDir = true;
      if (btn) btn.disabled = true;
      try {
        const res = await apiJson("/api/setup/open-loras-dir", {
          method: "POST",
          body: JSON.stringify({}),
        });
        const dirText = res?.loras_dir || "模型目录下的 loras 文件夹";
        showToast(res?.opened ? `已打开增强包目录：${dirText}` : `增强包目录位置：${dirText}`);
      } catch (err) {
        showToast(err.message);
      } finally {
        isOpeningLorasDir = false;
        if (btn) btn.disabled = false;
      }
    });

    const handleLoraImportResult = (res) => {
      if (res?.environment) {
        environment = res.environment;
        syncEnvironmentUI(false);
        if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("settings_changed", {});
      }
      const imp = res?.imported || {};
      const mc = res?.matched_char || null;
      if (mc) {
        showToast(`已导入「${mc.char_name}」专属增强补丁（${imp.size_mb ?? 0} MB）`);
      } else {
        showToast(`已导入 ${imp.filename || "补丁文件"}，但文件名未匹配内置角色前缀`);
      }
    };

    $("#import-lora-btn")?.addEventListener("click", async () => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      const btn = $("#import-lora-btn");
      if (isImportingLora || btn?.disabled) return;
      const api = getDesktopApi();
      if (api && typeof api.pick_lora_file === "function") {
        if (isNativePickerOpen) return;
        isImportingLora = true;
        isNativePickerOpen = true;
        if (btn) btn.disabled = true;
        try {
          const picked = await api.pick_lora_file();
          if (!picked) return;
          showToast("正在校验并导入补丁文件…");
          const res = await apiJson("/api/setup/import-lora", {
            method: "POST",
            body: JSON.stringify({ path: picked }),
            timeoutMs: LORA_IMPORT_TIMEOUT_MS,
          });
          handleLoraImportResult(res);
        } catch (err) {
          showToast(err.message);
        } finally {
          isNativePickerOpen = false;
          isImportingLora = false;
          if (btn) btn.disabled = false;
        }
        return;
      }
      const fileInput = $("#lora-file-input");
      if (fileInput) {
        fileInput.value = "";
        fileInput.click();
      }
    });

    $("#lora-file-input")?.addEventListener("change", async (e) => {
      const inputEl = e.target;
      const file = inputEl?.files?.[0];
      if (!file) return;
      if (typeof ensureBootReady === "function" && !ensureBootReady()) {
        if (inputEl) inputEl.value = "";
        return;
      }
      if (isImportingLora) {
        if (inputEl) inputEl.value = "";
        showToast("正在导入上一份补丁文件，请稍候");
        return;
      }
      if (!/\.safetensors$/i.test(String(file.name || ""))) {
        if (inputEl) inputEl.value = "";
        showToast("仅支持导入 .safetensors 格式的角色增强补丁文件");
        return;
      }
      if (!(file.size > 0)) {
        if (inputEl) inputEl.value = "";
        showToast("所选补丁文件为空，请重新选择");
        return;
      }
      if (file.size > MAX_LORA_UPLOAD_BYTES) {
        if (inputEl) inputEl.value = "";
        showToast("补丁文件超过大小上限（最大 512 MB）");
        return;
      }
      const btn = $("#import-lora-btn");
      isImportingLora = true;
      if (btn) btn.disabled = true;
      showToast(`正在校验并导入 ${file.name}…`);
      const merged = createTimeoutSignalSafe(LORA_IMPORT_TIMEOUT_MS);
      try {
        const resp = await fetch("/api/setup/import-lora", {
          method: "POST",
          headers: {
            "Content-Type": "application/octet-stream",
            "X-Lora-Filename": encodeURIComponent(file.name),
          },
          body: file,
          signal: merged.signal,
        });
        let data = {};
        try {
          data = await resp.json();
        } catch (parseErr) {
          if (merged.didTimeout() || parseErr?.name === "AbortError") throw parseErr;
          data = {};
        }
        if (!resp.ok) {
          throw new Error(data.error || `导入失败（HTTP ${resp.status}）`);
        }
        handleLoraImportResult(data);
      } catch (err) {
        showToast(
          merged.didTimeout()
            ? "导入补丁文件超时，请检查文件大小或本地服务状态后重试"
            : (err?.message || "导入补丁失败")
        );
      } finally {
        merged.cleanup();
        isImportingLora = false;
        if (btn) btn.disabled = false;
        if (inputEl) inputEl.value = "";
      }
    });

    $("#save-engine-settings-btn")?.addEventListener("click", async () => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      if (isSavingEngineSettings) return;
      const btn = $("#save-engine-settings-btn");
      const clearBtn = $("#clear-cloud-key-btn");
      const headersEl = $("#cloud-custom-headers-input");
      const headersParsed = parseCustomHeadersInput(headersEl, "生图自定义请求头");
      if (!headersParsed.ok) {
        showToast(headersParsed.error);
        focusInvalidHeadersInput(headersEl);
        return;
      }
      headersEl?.removeAttribute("aria-invalid");
      const hadKey = Boolean(serverSettings.cloud_api_key_set);
      const prevBase = (serverSettings.cloud_api_base || "").trim();
      const nextBase = ($("#cloud-url-input")?.value || "").trim();
      const rawKey = ($("#cloud-key-input")?.value || "").trim();
      const prevBackup = (serverSettings.cloud_backup_base || "").trim();
      const backupVal = ($("#cloud-backup-url-input")?.value || "").trim();
      const scopeChanged = Boolean(prevBase) && extractCredentialScope(prevBase) !== extractCredentialScope(nextBase);
      const preSaveSig = getLocalConfigSig("image");
      const patch = {
        cloud_api_base: nextBase,
        cloud_model: ($("#cloud-model-input")?.value || "").trim() || "gpt-image-1",
        cloud_protocol: $("#cloud-protocol-select")?.value || "auto",
        cloud_auth_mode: $("#cloud-auth-mode-select")?.value || "auto",
        cloud_key_pool_mode: $("#cloud-key-pool-mode-select")?.value || "client_rotate",
        cloud_exact_url: Boolean($("#cloud-exact-url-switch")?.checked) || nextBase.endsWith("#"),
        allow_private_cloud_relay: Boolean($("#allow-private-relay-switch")?.checked),
        cloud_custom_headers: headersParsed.value,
      };
      // UI-01: Never send back stale backup URL when primary host scope changed unless user explicitly edited it.
      const clearedBackupForScope = scopeChanged && (!cloudBackupTouched || backupVal === prevBackup);
      if (!clearedBackupForScope) {
        patch.cloud_backup_base = backupVal;
      }
      if (rawKey) patch.cloud_api_key = rawKey;
      const prevBtnText = btn.textContent;
      isSavingEngineSettings = true;
      btn.disabled = true;
      if (clearBtn) clearBtn.disabled = true;
      btn.textContent = "保存中…";
      try {
        await putSettingsSequenced(patch);
        if (clearedBackupForScope && $("#cloud-backup-url-input")) {
          $("#cloud-backup-url-input").value = "";
        }
        syncCloudReadinessInEnv();
        cloudBackupTouched = false;
        if (typeof clearKeyManagerMeta === "function") clearKeyManagerMeta("image");
        syncEnvironmentUI({ hydrateLocal: false, hydrateCloud: true, hydrateVideo: false });
        hydrateCustomHeadersInputs("image");
        triggerEndpointPreview("image");
        const cResBox = $("#cloud-test-result");
        if (cResBox && !cResBox.hidden && cResBox.classList.contains("ok")) {
          if (lastTestedCloudSig && lastTestedCloudSig === preSaveSig) {
            cResBox.textContent = (cResBox.textContent || "").replace(/（测试通过，尚未保存[^）]*）/g, "");
            lastTestedCloudSig = getLocalConfigSig("image");
            state.lastCloudTestSig = lastTestedCloudSig;
          } else {
            cResBox.className = "cloud-test-result warn";
            cResBox.textContent = "配置已修改，请重新测试连通";
            lastTestedCloudSig = "";
            state.lastCloudTestSig = "";
          }
        }
        if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("settings_changed", {});
        snapshotSettingsFallback("image");
        if (hadKey && nextBase !== prevBase && !rawKey && !serverSettings.cloud_api_key_set) {
          showToast("接口地址已变更，为防密钥外泄已自动清空旧 API Key，请重新填写新密钥");
        } else {
          showToast("已保存生图引擎配置");
        }
      } catch (err) {
        showToast(err.message);
      } finally {
        isSavingEngineSettings = false;
        btn.disabled = false;
        if (clearBtn) clearBtn.disabled = false;
        btn.textContent = prevBtnText;
      }
    });

    $("#test-engine-btn")?.addEventListener("click", async () => {
      const btn = $("#test-engine-btn");
      if (!btn || btn.disabled) return;
      abortLocalEngineProbe();
      const mySeq = localEngineProbeSeq;
      const ctrl = new AbortController();
      localEngineProbeAbort = ctrl;
      btn.disabled = true;
      try {
        const probeMode = getSelectedLocalEngineMode();
        const probePath = ($("#local-qil-path-input")?.value || "").trim();
        const probeSdPath = ($("#local-sdcpp-path-input")?.value || "").trim();
        const probeSdModels = ($("#local-sdcpp-models-dir-input")?.value || "").trim();
        const probeVram = $("#local-sdcpp-vram-select")?.value || "auto";
        const freshEnv = await apiJson("/api/setup/test-engine", {
          method: "POST",
          signal: ctrl.signal,
          body: JSON.stringify({
            local_backend_mode: probeMode,
            local_lora_mode: getSelectedLocalLoraMode(),
            local_qil_path: probePath,
            local_sdcpp_path: probeSdPath,
            local_sdcpp_models_dir: probeSdModels,
            local_sdcpp_vram_gb: probeVram,
          }),
        });
        if (mySeq !== localEngineProbeSeq || ctrl.signal.aborted) return;
        environment = freshEnv;
        const prevSavedPath = (serverSettings.saved_local_qil_path || "").trim();
        const prevSavedSd = (serverSettings.saved_local_sdcpp_path || "").trim();
        const savePatch = {};
        if (probePath && environment.qil_found && probePath !== prevSavedPath) savePatch.local_qil_path = probePath;
        if (probeSdPath && environment.sdcpp_found && probeSdPath !== prevSavedSd) savePatch.local_sdcpp_path = probeSdPath;
        if (Object.keys(savePatch).length > 0) {
          await putSettingsSequenced(savePatch, { signal: ctrl.signal });
          if (mySeq !== localEngineProbeSeq || ctrl.signal.aborted) return;
          if (savePatch.local_qil_path !== undefined) {
            const qIn = $("#local-qil-path-input");
            if (qIn) {
              qIn.placeholder = environment?.qil_path
                ? `自动检测到：${environment.qil_path}（留空即自动使用）`
                : "例如：D:\\qwen-image-local\\qil.exe（留空自动查找）";
            }
          }
          if (savePatch.local_sdcpp_path !== undefined) {
            const sdIn = $("#local-sdcpp-path-input");
            if (sdIn) {
              sdIn.placeholder = environment?.sdcpp_path
                ? `自动检测到：${environment.sdcpp_path}（留空即自动使用）`
                : "例如：D:\\qwen-image-local\\sdcpp\\sd-cli.exe（留空自动查找）";
            }
          }
          if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("settings_changed", {});
        }
        syncEnvironmentUI(false);
        if (environment.local_ready) {
          showToast(
            environment.effective_local_engine === "sdcpp"
              ? "低显存兼容引擎与权重检测通过，可直接出图"
              : "本机千问引擎与模型权重检测通过，可直接出图"
          );
        } else if (environment.preferred_install_engine === "sdcpp" && environment.sdcpp_eligible) {
          showToast("当前显卡可使用低显存兼容引擎，可点击下方「一键安装」补齐程序与权重");
        } else if (environment.qil_found) {
          showToast("已找到 qil.exe，但缺少部分运行组件或模型权重，可点击「一键安装模型」补齐");
        } else {
          showToast("未检测到可用本地引擎，可浏览指定路径、一键安装或改用云端接口");
        }
      } catch (err) {
        if (err?.name === "AbortError" || mySeq !== localEngineProbeSeq) return;
        showToast(err.message);
      } finally {
        if (localEngineProbeAbort === ctrl) {
          localEngineProbeAbort = null;
          btn.disabled = false;
        }
      }
    });

    $("#test-cloud-btn")?.addEventListener("click", async () => {
      const btn = $("#test-cloud-btn");
      if (!btn || btn.disabled) return;
      const resBox = $("#cloud-test-result");
      const baseVal = ($("#cloud-url-input")?.value || "").trim();
      const modelVal = ($("#cloud-model-input")?.value || "").trim() || "gpt-image-1";
      const keyVal = ($("#cloud-key-input")?.value || "").trim();
      if (!baseVal) {
        const msg = "请先填写云端接口地址（例如 https://api.openai.com/v1）";
        if (resBox) { resBox.hidden = false; resBox.className = "cloud-test-result err"; resBox.textContent = msg; }
        showToast(msg);
        return;
      }
      const headersEl = $("#cloud-custom-headers-input");
      const headersParsed = parseCustomHeadersInput(headersEl, "生图自定义请求头");
      if (!headersParsed.ok) {
        if (resBox) { resBox.hidden = false; resBox.className = "cloud-test-result err"; resBox.textContent = headersParsed.error; }
        showToast(headersParsed.error);
        focusInvalidHeadersInput(headersEl);
        return;
      }
      headersEl?.removeAttribute("aria-invalid");
      const protoVal = $("#cloud-protocol-select")?.value || "auto";
      const authVal = $("#cloud-auth-mode-select")?.value || "auto";
      const poolVal = $("#cloud-key-pool-mode-select")?.value || "client_rotate";
      const exactVal = Boolean($("#cloud-exact-url-switch")?.checked) || baseVal.endsWith("#");
      const allowLanVal = Boolean($("#allow-private-relay-switch")?.checked);
      // UI-04: Reuse unified protocol resolver so auto mode with Pollinations or query-key isn't falsely blocked.
      const allowMaskedCloudQuery = Boolean(baseVal && baseVal === (serverSettings.cloud_api_base || "").trim());
      const keyOptional = isCloudKeyOptionalFor(baseVal, modelVal, protoVal, authVal, { allowMasked: allowMaskedCloudQuery });
      if (!keyVal && !keyOptional && !serverSettings.cloud_api_key_set) {
        const msg = "请先填写云端 API Key 后再测试连通";
        if (resBox) { resBox.hidden = false; resBox.className = "cloud-test-result err"; resBox.textContent = msg; }
        showToast(msg);
        return;
      }
      if (typeof abortCloudModelFetch === "function") abortCloudModelFetch();
      const testedSig = getLocalConfigSig("image");
      if (cloudTestAbort) { try { cloudTestAbort.abort(); } catch (_) {} }
      const ctrl = new AbortController();
      cloudTestAbort = ctrl;
      btn.disabled = true;
      if (resBox) {
        resBox.hidden = false;
        resBox.className = "cloud-test-result";
        resBox.textContent = "正在测试云端接口连通与密钥有效性…";
      }
      try {
        const payload = {
          cloud_api_base: baseVal,
          cloud_model: modelVal,
          cloud_api_key: keyVal,
          cloud_protocol: protoVal,
          cloud_auth_mode: authVal,
          cloud_key_pool_mode: poolVal,
          cloud_exact_url: exactVal,
          allow_private_cloud_relay: allowLanVal,
          check_all_keys: Boolean($("#cloud-check-all-keys-switch")?.checked),
          cloud_custom_headers: headersParsed.value,
        };
        const res = await apiJson("/api/setup/test-cloud", { method: "POST", body: JSON.stringify(payload), signal: ctrl.signal });
        if (cloudTestAbort !== ctrl) return;
        const drifted = getLocalConfigSig("image") !== testedSig;
        if (drifted) {
          lastTestedCloudSig = "";
          state.lastCloudTestSig = "";
          if (resBox) {
            resBox.className = "cloud-test-result warn";
            resBox.textContent = "测试已返回，但期间配置已修改，请重新测试连通";
          }
          showToast("测试完成，但期间配置已修改，请重新测试");
          return;
        }
        lastTestedCloudSig = res.ok ? testedSig : "";
        state.lastCloudTestSig = lastTestedCloudSig;
        if (Array.isArray(res.key_results)) {
          state.lastCloudKeyResults = res.key_results;
          state.lastCloudKeyResultsSig = testedSig;
          const kmPanel = $("#cloud-key-manager-panel");
          if (kmPanel && !kmPanel.hidden && typeof renderKeyManagerPanel === "function") {
            renderKeyManagerPanel("image");
          }
        }
        const hasUnsaved = Boolean(
          keyVal
          || baseVal !== (serverSettings.cloud_api_base || "")
          || payload.cloud_model !== (serverSettings.cloud_model || "gpt-image-1")
          || protoVal !== (serverSettings.cloud_protocol || "auto")
          || authVal !== (serverSettings.cloud_auth_mode || "auto")
          || poolVal !== (serverSettings.cloud_key_pool_mode || "client_rotate")
          || (($("#cloud-backup-url-input")?.value || "").trim() !== (serverSettings.cloud_backup_base || ""))
          || exactVal !== Boolean(serverSettings.cloud_exact_url)
          || allowLanVal !== Boolean(serverSettings.allow_private_cloud_relay)
          || headersParsed.canon !== canonicalizeHeadersObj(serverSettings.cloud_custom_headers)
        );
        const unsavedSuffix = res.ok && hasUnsaved ? "（测试通过，尚未保存，请点击「保存引擎配置」）" : "";
        if (resBox) {
          resBox.className = `cloud-test-result ${res.ok ? "ok" : "err"}`;
          resBox.textContent = `${res.message}${unsavedSuffix}`;
        }
        showToast(res.ok ? (hasUnsaved ? "云端接口测试通过（记得点“保存引擎配置”）" : "云端接口连通正常") : res.message);
      } catch (err) {
        if (err?.name === "AbortError" || cloudTestAbort !== ctrl) return;
        lastTestedCloudSig = "";
        state.lastCloudTestSig = "";
        if (resBox) {
          resBox.className = "cloud-test-result err";
          resBox.textContent = err.message;
        }
        showToast(err.message);
      } finally {
        if (cloudTestAbort === ctrl) {
          cloudTestAbort = null;
          btn.disabled = false;
        }
      }
    });

    let installPollTimer = null;
    let installPollFailCount = 0;
    const renderLocalInstallProgress = (st) => {
      const wrap = $("#local-install-progress-wrap");
      const txt = $("#local-install-status-text");
      const pctEl = $("#local-install-pct");
      const barEl = $("#local-install-bar-fill");
      const cancelBtn = $("#cancel-local-install-btn");
      if (wrap) wrap.hidden = false;
      const pct = Math.max(0, Math.min(100, Number(st.progressPct) || 0));
      const dlSuffix = st.downloadedGb > 0 ? `（已下载权重 ${st.downloadedGb} GB）` : "";
      if (txt) {
        txt.textContent = st.error
          ? `${st.stageText}：${st.error}`
          : `${st.stageText || "正在安装…"}${dlSuffix}`;
      }
      if (pctEl) pctEl.textContent = `${pct}%`;
      if (barEl) barEl.style.inlineSize = `${pct}%`;
      syncInstallButtonsState(Boolean(st.running));
      if (cancelBtn) cancelBtn.hidden = !st.running;
    };
    let ffmpegPollTimer = null;
    let ffmpegPollFailCount = 0;
    let renderFfmpegProgress = () => {};
    let pollFfmpegInstall = () => {};
    _isDialogInstallPollActive = () => Boolean(
      $("#settings-dialog")?.open && (installPollTimer || ffmpegPollTimer || localInstallPollAbort || ffmpegPollAbort)
    );
    const refreshAfterInstallCompleted = async (st, seqs = null) => {
      const [freshSettings, freshEnv] = await Promise.all([
        apiJson("/api/settings").catch(() => null),
        apiJson("/api/setup/inspect").catch(() => null),
      ]);
      if (seqs && (seqs.myLocalSeq !== localInstallPollSeq || seqs.myFfSeq !== ffmpegPollSeq)) return;
      const dirtyLocal = typeof isSettingsDirty === "function" ? isSettingsDirty("local") : false;
      const dirtyCloud = typeof isSettingsDirty === "function" ? isSettingsDirty("cloud") : false;
      const dirtyVideo = typeof isSettingsDirty === "function" ? isSettingsDirty("video") : false;
      const ffInput = $("#ffmpeg-path-input");
      const ffDirty = Boolean(ffInput && (ffInput.value || "").trim() !== (serverSettings.saved_ffmpeg_path || ""));
      const preserveKeys = _buildDirtySettingsPreserveKeys({ dirtyLocal, dirtyCloud, dirtyVideo, ffDirty });
      if (st?.engine === "ffmpeg" && !ffDirty) preserveKeys.delete("saved_ffmpeg_path");
      if (freshSettings) {
        if (typeof applyServerSettingsToUI === "function") {
          applyServerSettingsToUI(freshSettings, { broadcast: false, preserveKeys });
        } else {
          _mergeFreshSettingsPreservingInFlight(freshSettings, preserveKeys);
        }
      }
      if (freshEnv) environment = freshEnv;
      if (st?.engine === "ffmpeg") {
        const nextFfPath = ffDirty ? "" : (st.ffmpegPath || serverSettings.saved_ffmpeg_path || "");
        syncFfmpegStatusOnly(nextFfPath);
      } else {
        if (freshSettings?.channel === "local_qwen" && !(typeof _settingPatchInFlightCounts === "object" && _settingPatchInFlightCounts && (_settingPatchInFlightCounts.channel || 0) > 0)) {
          state.channel = "local_qwen";
          if (typeof syncChannelUI === "function") syncChannelUI();
        }
        syncEnvironmentUI({ hydrateLocal: !dirtyLocal, hydrateCloud: false, hydrateVideo: false });
      }
    };
    abortAllInstallPolls = () => {
      localInstallPollSeq += 1;
      ffmpegPollSeq += 1;
      clearTimeout(installPollTimer);
      clearTimeout(ffmpegPollTimer);
      installPollTimer = null;
      ffmpegPollTimer = null;
      if (localInstallPollAbort) { try { localInstallPollAbort.abort(); } catch (_) {} localInstallPollAbort = null; }
      if (ffmpegPollAbort) { try { ffmpegPollAbort.abort(); } catch (_) {} ffmpegPollAbort = null; }
    };
    const pollLocalInstall = async () => {
      stopBackgroundInstallWatcher();
      clearTimeout(installPollTimer);
      installPollTimer = null;
      if (localInstallPollAbort) { try { localInstallPollAbort.abort(); } catch (_) {} }
      const ctrl = new AbortController();
      localInstallPollAbort = ctrl;
      const mySeq = ++localInstallPollSeq;
      try {
        const st = await apiJson("/api/setup/install-status", { signal: ctrl.signal });
        if (mySeq !== localInstallPollSeq) return;
        installPollFailCount = 0;
        if (st.engine === "ffmpeg") {
          localInstallPollAbort = null;
          pollFfmpegInstall();
          return;
        }
        renderLocalInstallProgress(st);
        if (st.running) {
          state.isLocalInstallRunning = true;
          if (typeof acquireWakeLockIfEnabled === "function") acquireWakeLockIfEnabled();
          installPollTimer = setTimeout(pollLocalInstall, 1000);
          return;
        }
        localInstallPollAbort = null;
        state.isLocalInstallRunning = false;
        if (typeof releaseWakeLockIfIdle === "function") releaseWakeLockIfIdle();
        if (st.status === "completed") {
          const freshSettings = await apiJson("/api/settings", { signal: ctrl.signal }).catch(() => null);
          if (mySeq !== localInstallPollSeq) return;
          const dirtyLocal = typeof isSettingsDirty === "function" ? isSettingsDirty("local") : false;
          const dirtyCloud = typeof isSettingsDirty === "function" ? isSettingsDirty("cloud") : false;
          const dirtyVideo = typeof isSettingsDirty === "function" ? isSettingsDirty("video") : false;
          const preserveKeys = _buildDirtySettingsPreserveKeys({ dirtyLocal, dirtyCloud, dirtyVideo });
          if (freshSettings) {
            if (typeof applyServerSettingsToUI === "function") {
              applyServerSettingsToUI(freshSettings, { broadcast: false, preserveKeys });
            } else {
              _mergeFreshSettingsPreservingInFlight(freshSettings, preserveKeys);
            }
          }
          environment = await apiJson("/api/setup/inspect", { signal: ctrl.signal });
          if (mySeq !== localInstallPollSeq) return;
          if (environment.local_ready || (st.engine === "sdcpp" && st.sdcppPath) || (st.engine === "qil" && st.qilPath)) {
            const patch = {};
            if (serverSettings.channel !== "local_qwen") patch.channel = "local_qwen";
            if (!serverSettings.onboarding_done) patch.onboarding_done = true;
            if (st.engine === "sdcpp") {
              if (st.sdcppPath && !serverSettings.saved_local_sdcpp_path) patch.local_sdcpp_path = st.sdcppPath;
              if (st.modelsDir && !serverSettings.saved_local_sdcpp_models_dir) patch.local_sdcpp_models_dir = st.modelsDir;
            } else if (st.engine === "qil" && st.qilPath && !serverSettings.saved_local_qil_path) {
              patch.local_qil_path = st.qilPath;
            }
            if (Object.keys(patch).length > 0) {
              await persistSettingPatch(patch);
              if (mySeq !== localInstallPollSeq) return;
              environment = await apiJson("/api/setup/inspect", { signal: ctrl.signal });
              if (mySeq !== localInstallPollSeq) return;
            }
            if (environment.local_ready) {
              setChannel("local_qwen", false);
              syncEnvironmentUI({ hydrateLocal: !dirtyLocal, hydrateCloud: false, hydrateVideo: false });
              if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("settings_changed", {});
              showToast(
                st.engine === "sdcpp"
                  ? "低显存兼容引擎与权重安装完成，已自动切换为【本地模型】！"
                  : "本地运行环境与模型安装完成，已自动切换为【本地模型】，现在就可以直接生成啦！"
              );
              return;
            }
          }
          syncEnvironmentUI({ hydrateLocal: !dirtyLocal, hydrateCloud: false, hydrateVideo: false });
          if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("settings_changed", {});
          showToast(st.error || st.stageText || "安装已结束");
          return;
        }
        environment = await apiJson("/api/setup/inspect", { signal: ctrl.signal });
        if (mySeq !== localInstallPollSeq) return;
        syncEnvironmentUI(false);
        showToast(st.error || st.stageText || "安装已结束");
      } catch (err) {
        if (err?.name === "AbortError" || mySeq !== localInstallPollSeq) return;
        localInstallPollAbort = null;
        installPollFailCount += 1;
        if (!$("#settings-dialog")?.open) {
          if (state.isLocalInstallRunning) ensureBackgroundInstallWatcher();
          return;
        }
        const wrap = $("#local-install-progress-wrap");
        const txt = $("#local-install-status-text");
        const cancelBtn = $("#cancel-local-install-btn");
        if (wrap) wrap.hidden = false;
        if (txt) {
          txt.textContent = `查询安装进度暂时受阻（第 ${installPollFailCount} 次重试中）：${err?.message || "连接异常"}`;
        }
        if (state.isLocalInstallRunning) {
          syncInstallButtonsState(true);
          if (cancelBtn) cancelBtn.hidden = false;
        }
        if (installPollFailCount === 4) {
          showToast(`查询安装进度暂时受阻，仍在自动重试：${err?.message || "连接异常"}`);
        }
        const backoff = Math.min(5000, 1200 * installPollFailCount);
        installPollTimer = setTimeout(pollLocalInstall, backoff);
      }
    };
    resumeLocalInstallIfRunning = async () => {
      abortAllInstallPolls();
      stopBackgroundInstallWatcher();
      const myLocalSeq = localInstallPollSeq;
      const myFfSeq = ffmpegPollSeq;
      try {
        const st = await apiJson("/api/setup/install-status");
        if (myLocalSeq !== localInstallPollSeq || myFfSeq !== ffmpegPollSeq) return;
        state.isLocalInstallRunning = Boolean(st.running);
        if (st.running) {
          if (typeof acquireWakeLockIfEnabled === "function") acquireWakeLockIfEnabled();
        } else if (typeof releaseWakeLockIfIdle === "function") {
          releaseWakeLockIfIdle();
        }
        if (st.engine === "ffmpeg") {
          if (st.running) {
            ffmpegPollFailCount = 0;
            renderFfmpegProgress(st);
            clearTimeout(ffmpegPollTimer);
            ffmpegPollTimer = setTimeout(pollFfmpegInstall, 900);
          } else if (st.status && st.status !== "idle") {
            renderFfmpegProgress(st);
            if (st.status === "completed") {
              await refreshAfterInstallCompleted(st, { myLocalSeq, myFfSeq });
            }
          }
          return;
        }
        if (st.running) {
          installPollFailCount = 0;
          renderLocalInstallProgress(st);
          clearTimeout(installPollTimer);
          installPollTimer = setTimeout(pollLocalInstall, 1000);
        } else if (st.status && st.status !== "idle") {
          renderLocalInstallProgress(st);
          if (st.status === "completed") {
            await refreshAfterInstallCompleted(st, { myLocalSeq, myFfSeq });
          }
        }
      } catch (_) {}
    };
    $("#install-local-models-btn")?.addEventListener("click", async () => {
      const btn = $("#install-local-models-btn");
      if (!btn || btn.disabled) return;
      const hadActivePoll = Boolean(installPollTimer || ffmpegPollTimer || localInstallPollAbort || ffmpegPollAbort);
      syncInstallButtonsState(true);
      let started = false;
      let probeFailed = false;
      try {
        if (state.isLocalInstallRunning) {
          let curSt = null;
          try {
            curSt = await apiJson("/api/setup/install-status", { timeoutMs: 5000 });
          } catch (_) {
            probeFailed = true;
            showToast("无法确认当前安装状态，请稍后重试");
            return;
          }
          if (curSt && curSt.running) {
            if (curSt.engine === "ffmpeg") {
              renderFfmpegProgress(curSt);
              if (!$("#ffmpeg-install-progress-wrap")?.hidden && !ffmpegPollTimer && !ffmpegPollAbort) {
                pollFfmpegInstall();
              }
            } else {
              renderLocalInstallProgress(curSt);
              if (!installPollTimer && !localInstallPollAbort) {
                pollLocalInstall();
              }
            }
            showToast("已有本地组件安装任务正在运行，请等待完成或先取消");
            return;
          }
          state.isLocalInstallRunning = false;
          if (typeof releaseWakeLockIfIdle === "function") releaseWakeLockIfIdle();
        }
        const startLocalSeq = localInstallPollSeq;
        const startFfSeq = ffmpegPollSeq;
        await apiJson("/api/setup/install-local", {
          method: "POST",
          body: JSON.stringify({
            engine: getSelectedLocalEngineMode(),
            local_qil_path: ($("#local-qil-path-input")?.value || "").trim(),
            local_sdcpp_path: ($("#local-sdcpp-path-input")?.value || "").trim(),
            local_sdcpp_models_dir: ($("#local-sdcpp-models-dir-input")?.value || "").trim(),
            installDir: ($("#install-models-dir-input")?.value || "").trim(),
            source: $("#install-source-select")?.value || "mirror",
            speed: $("#install-speed-select")?.value || "turbo",
          }),
        });
        started = true;
        state.isLocalInstallRunning = true;
        if (typeof acquireWakeLockIfEnabled === "function") acquireWakeLockIfEnabled();
        showToast("已启动本地引擎与模型一键安装（支持断点续传）");
        if ($("#settings-dialog")?.open && startLocalSeq === localInstallPollSeq && startFfSeq === ffmpegPollSeq) {
          abortAllInstallPolls();
          installPollFailCount = 0;
          syncInstallButtonsState(true);
          pollLocalInstall();
        } else {
          ensureBackgroundInstallWatcher();
        }
      } catch (err) {
        showToast(err.message);
      } finally {
        if (!started && (probeFailed || !state.isLocalInstallRunning) && !hadActivePoll && !_isDialogInstallPollActive()) {
          syncInstallButtonsState(false);
        }
      }
    });
    $("#cancel-local-install-btn")?.addEventListener("click", async () => {
      const btn = $("#cancel-local-install-btn");
      if (!btn || btn.disabled) return;
      btn.disabled = true;
      try {
        await apiJson("/api/setup/install-cancel", { method: "POST", body: "{}" });
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    // Video Interface Settings & FFmpeg Installer
    const refreshVideoDomainWarn = () => {
      updateVideoDomainWarnBox(
        $("#video-domain-warn"),
        $("#video-provider-select")?.value || "",
        getEffectiveSettingsVideoModel(),
        $("#video-url-input")?.value || ""
      );
    };
    $("#copy-video-url-btn")?.addEventListener("click", () => copyUrlWithFallback("video"));
    $("#reset-video-url-btn")?.addEventListener("click", () => resetUrlWithFallback("video"));
    $("#video-key-manager-btn")?.addEventListener("click", () => {
      const panel = $("#video-key-manager-panel");
      const btn = $("#video-key-manager-btn");
      if (!panel) return;
      const willOpen = panel.hidden;
      panel.hidden = !willOpen;
      if (btn) btn.setAttribute("aria-expanded", String(willOpen));
      if (willOpen && typeof renderKeyManagerPanel === "function") renderKeyManagerPanel("video");
    });
    $("#open-recovery-jobs-btn")?.addEventListener("click", () => {
      const panel = $("#recovery-jobs-panel");
      const btn = $("#open-recovery-jobs-btn");
      if (!panel) return;
      const willOpen = panel.hidden;
      panel.hidden = !willOpen;
      if (btn) btn.setAttribute("aria-expanded", String(willOpen));
      if (willOpen && typeof loadRecoveryJobs === "function") loadRecoveryJobs();
    });
    $("#video-provider-select")?.addEventListener("change", () => {
      abortVideoTestProbe();
      abortVideoImport();
      if (typeof abortCloudModelFetch === "function") abortCloudModelFetch();
      // UI-01: Clear stale backup URL when switching video providers.
      if ($("#video-backup-url-input")) $("#video-backup-url-input").value = "";
      videoBackupTouched = false;
      lastTestedVideoSig = "";
      state.lastVideoTestSig = "";
      state.lastVideoKeyResults = [];
      state.lastVideoKeyResultsSig = "";
      if (typeof invalidateCloudTestResult === "function") invalidateCloudTestResult("video");
      syncVideoSettingsProviderControls({ keepBase: false, keepModel: false });
      triggerEndpointPreview("video");
    });
    $("#video-region-select")?.addEventListener("change", (e) => {
      const opt = e.target.selectedOptions?.[0];
      const apiBase = opt?.dataset.apiBase || "";
      const urlInput = $("#video-url-input");
      if (urlInput) {
        if (apiBase) urlInput.value = apiBase;
        else {
          urlInput.value = "";
          urlInput.placeholder = opt?.dataset.placeholder || "请输入专属接口地址";
        }
      }
      refreshVideoDomainWarn();
      triggerEndpointPreview("video");
      markCloudTestDirty("video");
    });
    $("#video-model-select")?.addEventListener("change", (e) => {
      const customInput = $("#video-custom-model-input");
      if (customInput) customInput.hidden = e.target.value !== "__custom__";
      refreshVideoDomainWarn();
      triggerEndpointPreview("video");
      markCloudTestDirty("video");
    });
    $("#video-custom-model-input")?.addEventListener("input", () => {
      refreshVideoDomainWarn();
      triggerEndpointPreview("video");
      markCloudTestDirty("video");
    });
    $("#video-url-input")?.addEventListener("input", () => {
      syncVideoRegionFromUrl();
      refreshVideoDomainWarn();
      triggerEndpointPreview("video");
      markCloudTestDirty("video");
    });
    $("#video-dialect-select")?.addEventListener("change", () => {
      triggerEndpointPreview("video");
      markCloudTestDirty("video");
    });
    $("#video-key-input")?.addEventListener("input", () => {
      markCloudTestDirty("video");
      const vkmPanel = $("#video-key-manager-panel");
      if (vkmPanel && !vkmPanel.hidden && typeof renderKeyManagerPanel === "function") renderKeyManagerPanel("video");
    });
    $("#video-auth-mode-select")?.addEventListener("change", () => markCloudTestDirty("video"));
    $("#video-key-pool-mode-select")?.addEventListener("change", () => {
      markCloudTestDirty("video");
      const vkmPanel = $("#video-key-manager-panel");
      if (vkmPanel && !vkmPanel.hidden && typeof renderKeyManagerPanel === "function") renderKeyManagerPanel("video");
    });
    $("#video-backup-url-input")?.addEventListener("input", () => {
      videoBackupTouched = true;
      markCloudTestDirty("video");
    });
    $("#video-exact-url-switch")?.addEventListener("change", () => {
      triggerEndpointPreview("video");
      markCloudTestDirty("video");
    });
    $("#video-custom-headers-input")?.addEventListener("input", (e) => {
      e.currentTarget?.removeAttribute("aria-invalid");
      markCloudTestDirty("video");
    });
    $("#toggle-video-import-btn")?.addEventListener("click", () => {
      const box = $("#video-import-box");
      const btn = $("#toggle-video-import-btn");
      if (!box) return;
      box.hidden = !box.hidden;
      if (btn) btn.setAttribute("aria-expanded", String(!box.hidden));
      if (!box.hidden) $("#video-import-textarea")?.focus();
    });
    $("#cancel-video-import-btn")?.addEventListener("click", () => {
      const box = $("#video-import-box");
      const btn = $("#toggle-video-import-btn");
      if (box) box.hidden = true;
      if (btn) btn.setAttribute("aria-expanded", "false");
    });
    $("#apply-video-import-btn")?.addEventListener("click", async () => {
      const raw = ($("#video-import-textarea")?.value || "").trim();
      if (!raw) {
        showToast("请先粘贴视频接口配置文本（支持 cURL / cherrystudio:// / chatbox:// / NextChat / .env）");
        return;
      }
      const parseBtn = $("#apply-video-import-btn");
      abortVideoImport();
      const ctrl = new AbortController();
      videoImportAbort = ctrl;
      if (parseBtn) parseBtn.disabled = true;
      abortVideoTestProbe();
      try {
        const parsed = await apiJson("/api/setup/parse-import", {
          method: "POST",
          body: JSON.stringify({ text: raw }),
          signal: ctrl.signal,
        });
        if (videoImportAbort !== ctrl || !$("#settings-dialog")?.open) return;
        const prevVidUrl = ($("#video-url-input")?.value || "").trim();
        const vidSwitchedDomain = Boolean(parsed.api_base && prevVidUrl && extractCredentialScope(prevVidUrl) !== extractCredentialScope(parsed.api_base));
        const extraVidWarnings = [];
        const filled = [];
        if (parsed.api_base && $("#video-url-input")) {
          $("#video-url-input").value = parsed.api_base;
          syncVideoRegionFromUrl();
          filled.push("接口地址");
        }
        // UI-05: Auto-infer & switch video provider and dialect using BOTH raw input text and parsed fields
        const lowRaw = raw.toLowerCase();
        const lowB = String(parsed.api_base || "").toLowerCase();
        const lowCombined = `${lowB}\n${lowRaw}`;
        const rawHasExactHash = !/^(?:cherrystudio|chatbox):\/\//i.test(raw)
          && !lowRaw.includes("settings=")
          && /https?:\/\/[^\s"'`,;<>]+#(?=\s|["'`,;<>]|$)/i.test(raw);
        const provSel = $("#video-provider-select");
        let provSwitched = false;
        if (provSel) {
          let inferredProv = String(parsed.video_provider || parsed.provider || "").trim().toLowerCase();
          let inferredDialect = String(parsed.video_dialect || parsed.dialect || "").trim().toLowerCase();
          if (!inferredProv && (parsed.api_base || raw)) {
            if (lowCombined.includes("dashscope") || lowCombined.includes("maas.aliyuncs.com") || lowCombined.includes("qianwenaiapi.com")) {
              inferredProv = "dashscope_wan";
            } else if (lowCombined.includes("minimaxi.com") || lowCombined.includes("minimax.io") || lowCombined.includes("minimax.chat")) {
              inferredProv = "minimax_video";
            } else if (lowCombined.includes("ark.cn-") || lowCombined.includes("ark.ap-") || lowCombined.includes("volces.com") || lowCombined.includes("bytepluses.com")) {
              inferredProv = "volc_seedance";
            } else if (
              lowCombined.includes("openai.com")
              || lowCombined.includes("generativelanguage.googleapis.com")
              || lowCombined.includes("klingai.com")
              || lowCombined.includes("/v1/videos")
              || lowCombined.includes("/video/generations")
              || lowCombined.includes("predictlongrunning")
            ) {
              inferredProv = "openai_video";
            }
          }
          if (inferredProv && Array.from(provSel.options || []).some((o) => o.value === inferredProv)) {
            if (provSel.value !== inferredProv) {
              provSel.value = inferredProv;
              provSwitched = true;
              // Never carry old provider's model (e.g. wan2.6-i2v-flash) into the newly inferred provider
              syncVideoSettingsProviderControls({ keepBase: Boolean(parsed.api_base), keepModel: false });
              const cIn = $("#video-custom-model-input");
              if (cIn) {
                cIn.value = "";
                cIn.hidden = true;
              }
              filled.push("视频平台");
            }
          }
          if (!inferredDialect && (parsed.api_base || raw)) {
            if (lowCombined.includes("generativelanguage.googleapis.com") || lowCombined.includes("predictlongrunning")) {
              inferredDialect = "gemini_veo";
            } else if (lowCombined.includes("klingai.com") || lowCombined.includes("image2video") || lowCombined.includes("text2video")) {
              inferredDialect = "kling_video";
            } else if (lowCombined.includes("/video/generations")) {
              inferredDialect = "newapi_video";
            }
          }
          const dSel = $("#video-dialect-select");
          if (dSel) {
            if (inferredDialect && Array.from(dSel.options || []).some((o) => o.value === inferredDialect)) {
              dSel.value = inferredDialect;
              filled.push("兼容方言");
            } else if (provSwitched || vidSwitchedDomain) {
              dSel.value = "auto";
            }
          }
        }
        if (provSwitched || vidSwitchedDomain) {
          if (typeof clearKeyManagerMeta === "function") clearKeyManagerMeta("video");
          state.lastVideoKeyResults = [];
          state.lastVideoKeyResultsSig = "";
          if (!parsed.api_key && $("#video-key-input")) {
            $("#video-key-input").value = "";
            extraVidWarnings.push("已切换平台或域名且导入文本不含密钥，请重新填写视频 API Key");
          }
          const vKeyIn = $("#video-key-input");
          if (vKeyIn) vKeyIn.placeholder = "请输入该平台的视频 API Key（切换平台需重新填写）";
          const vClearBtn = $("#clear-video-key-btn");
          if (vClearBtn) vClearBtn.hidden = true;
          if ($("#video-backup-url-input")) $("#video-backup-url-input").value = "";
          videoBackupTouched = false;
          if ($("#video-key-pool-mode-select")) $("#video-key-pool-mode-select").value = "client_rotate";
          if ($("#video-custom-headers-input")) $("#video-custom-headers-input").value = "";
          if (!parsed.auth_mode && $("#video-auth-mode-select")) $("#video-auth-mode-select").value = "auto";
        }
        if (parsed.api_key && $("#video-key-input")) {
          if (typeof clearKeyManagerMeta === "function") clearKeyManagerMeta("video");
          $("#video-key-input").value = parsed.api_key;
          filled.push("密钥");
        }
        if (parsed.model && $("#video-model-select")) {
          const mSel = $("#video-model-select");
          const cIn = $("#video-custom-model-input");
          const matched = Array.from(mSel.options || []).some((o) => o.value === parsed.model);
          if (matched) {
            mSel.value = parsed.model;
            if (cIn) {
              cIn.value = "";
              cIn.hidden = true;
            }
          } else {
            mSel.value = "__custom__";
            if (cIn) {
              cIn.value = parsed.model;
              cIn.hidden = false;
            }
          }
          filled.push("模型名");
        }
        if (parsed.auth_mode && $("#video-auth-mode-select")) {
          _setSelectValueSafe($("#video-auth-mode-select"), parsed.auth_mode, "auto");
        }
        if ($("#video-exact-url-switch")) {
          if (rawHasExactHash || parsed.exact_url === true || (parsed.api_base && parsed.api_base.endsWith("#"))) {
            $("#video-exact-url-switch").checked = true;
          } else if (typeof parsed.exact_url === "boolean" || provSwitched || vidSwitchedDomain) {
            $("#video-exact-url-switch").checked = Boolean(parsed.exact_url);
          }
        }
        lastTestedVideoSig = "";
        state.lastVideoTestSig = "";
        state.lastVideoKeyResults = [];
        state.lastVideoKeyResultsSig = "";
        if (typeof invalidateCloudTestResult === "function") invalidateCloudTestResult("video");
        const vResBox = $("#video-test-result");
        if (vResBox) { vResBox.hidden = true; vResBox.textContent = ""; }
        refreshVideoDomainWarn();
        triggerEndpointPreview("video");
        const box = $("#video-import-box");
        const btn = $("#toggle-video-import-btn");
        if (box) box.hidden = true;
        if (btn) btn.setAttribute("aria-expanded", "false");
        if ($("#video-import-textarea")) $("#video-import-textarea").value = "";
        const mergedWarns = [
          ...(Array.isArray(parsed.warnings) ? parsed.warnings : []),
          ...extraVidWarnings,
        ];
        const warnText = mergedWarns.length
          ? `；注意：${mergedWarns.join(" / ")}`
          : "";
        showToast(
          filled.length
            ? `已解析填入 ${filled.join("、")}（请点击「测试视频连通」后保存）${warnText}`
            : `未能从文本中识别出视频接口地址或密钥，请检查粘贴内容${warnText}`
        );
      } catch (err) {
        if (err?.name === "AbortError" || videoImportAbort !== ctrl) return;
        showToast(err.message);
      } finally {
        if (videoImportAbort === ctrl) {
          videoImportAbort = null;
          if (parseBtn) parseBtn.disabled = false;
        }
      }
    });

    $("#clear-video-key-btn")?.addEventListener("click", async () => {
      const btn = $("#clear-video-key-btn");
      if (!btn || btn.disabled || isSavingVideoSettings) return;
      if (!window.confirm("确定要清除本地保存的视频 API Key 吗？清除后需重新填写密钥才能生成视频。")) return;
      abortVideoTestProbe();
      abortVideoImport();
      if (typeof abortCloudModelFetch === "function") abortCloudModelFetch();
      const saveBtn = $("#save-video-settings-btn");
      isSavingVideoSettings = true;
      btn.disabled = true;
      if (saveBtn) saveBtn.disabled = true;
      try {
        await putSettingsSequenced({ clear_video_api_key: true });
        syncVideoReadinessInEnv();
        const vKeyInput = $("#video-key-input");
        if (vKeyInput) {
          vKeyInput.value = "";
          vKeyInput.placeholder = serverSettings.video_api_key_set
            ? `已配置密钥（${serverSettings.video_api_key_masked}），留空则保持不变`
            : "请输入视频 API Key（未配置）";
        }
        btn.hidden = !serverSettings.video_api_key_set;
        const vBadge = $("#setting-video-badge");
        if (vBadge) {
          vBadge.textContent = environment?.video_configured ? "已配置" : "未配置";
          vBadge.classList.toggle("ok", Boolean(environment?.video_configured));
        }
        lastTestedVideoSig = "";
        state.lastVideoTestSig = "";
        state.lastVideoKeyResults = [];
        state.lastVideoKeyResultsSig = "";
        if (typeof clearKeyManagerMeta === "function") clearKeyManagerMeta("video");
        if (typeof invalidateCloudTestResult === "function") invalidateCloudTestResult("video");
        if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("settings_changed", {});
        const resBox = $("#video-test-result");
        if (resBox) { resBox.hidden = true; resBox.textContent = ""; }
        snapshotSettingsFallback("video");
        if (serverSettings.video_api_key_from_env) {
          showToast("已清除界面保存的密钥（当前仍由 .env 中的 NAIWA_VIDEO_API_KEY 提供，如需彻底移除请编辑 .env）");
        } else {
          showToast("已清除本地保存的视频 API Key");
        }
      } catch (err) {
        showToast(err.message);
      } finally {
        isSavingVideoSettings = false;
        btn.disabled = false;
        if (saveBtn) saveBtn.disabled = false;
      }
    });

    $("#save-video-settings-btn")?.addEventListener("click", async () => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      if (isSavingVideoSettings) return;
      const btn = $("#save-video-settings-btn");
      const clearBtn = $("#clear-video-key-btn");
      const headersEl = $("#video-custom-headers-input");
      const headersParsed = parseCustomHeadersInput(headersEl, "视频自定义请求头");
      if (!headersParsed.ok) {
        showToast(headersParsed.error);
        focusInvalidHeadersInput(headersEl);
        return;
      }
      headersEl?.removeAttribute("aria-invalid");
      const hadKey = Boolean(serverSettings.video_api_key_set);
      const prevBase = (serverSettings.video_api_base || "").trim();
      const nextBase = ($("#video-url-input")?.value || "").trim();
      const rawKey = ($("#video-key-input")?.value || "").trim();
      const prevBackup = (serverSettings.video_backup_base || "").trim();
      const backupVal = ($("#video-backup-url-input")?.value || "").trim();
      const scopeChanged = Boolean(prevBase) && extractCredentialScope(prevBase) !== extractCredentialScope(nextBase);
      const effModel = getEffectiveSettingsVideoModel();
      if (!nextBase) {
        showToast("请先填写视频接口地址（Base URL）");
        return;
      }
      if (!effModel) {
        showToast("请选择或填写视频模型名称");
        return;
      }
      const preSaveSig = getLocalConfigSig("video");
      const nextFfmpegPath = ($("#ffmpeg-path-input")?.value || "").trim();
      const ffmpegChanged = nextFfmpegPath !== (serverSettings.saved_ffmpeg_path || "").trim();
      const patch = {
        video_provider: $("#video-provider-select")?.value || "dashscope_wan",
        video_dialect: $("#video-dialect-select")?.value || "auto",
        video_api_base: nextBase,
        video_auth_mode: $("#video-auth-mode-select")?.value || "auto",
        video_key_pool_mode: $("#video-key-pool-mode-select")?.value || "client_rotate",
        video_exact_url: Boolean($("#video-exact-url-switch")?.checked) || nextBase.endsWith("#"),
        allow_private_cloud_relay: Boolean($("#video-allow-private-relay-switch")?.checked ?? $("#allow-private-relay-switch")?.checked),
        video_custom_headers: headersParsed.value,
        video_model: effModel,
        ffmpeg_path: nextFfmpegPath,
      };
      // UI-01: Never send back stale video backup URL when primary host scope changed unless user explicitly edited it.
      const clearedBackupForScope = scopeChanged && (!videoBackupTouched || backupVal === prevBackup);
      if (!clearedBackupForScope) {
        patch.video_backup_base = backupVal;
      }
      if (rawKey) patch.video_api_key = rawKey;
      const prevBtnText = btn.textContent;
      isSavingVideoSettings = true;
      btn.disabled = true;
      if (clearBtn) clearBtn.disabled = true;
      btn.textContent = "保存中…";
      try {
        await putSettingsSequenced(patch);
        if (clearedBackupForScope && $("#video-backup-url-input")) {
          $("#video-backup-url-input").value = "";
        }
        let inspectFailed = false;
        if (ffmpegChanged) {
          try {
            environment = await apiJson("/api/setup/inspect");
          } catch (_) {
            inspectFailed = true;
            syncVideoReadinessInEnv();
          }
        } else {
          syncVideoReadinessInEnv();
        }
        videoBackupTouched = false;
        if (typeof clearKeyManagerMeta === "function") clearKeyManagerMeta("video");
        syncEnvironmentUI({ hydrateLocal: false, hydrateCloud: false, hydrateVideo: true });
        hydrateCustomHeadersInputs("video");
        triggerEndpointPreview("video");
        const vResBox = $("#video-test-result");
        if (vResBox && !vResBox.hidden && vResBox.classList.contains("ok")) {
          if (lastTestedVideoSig && lastTestedVideoSig === preSaveSig) {
            vResBox.textContent = (vResBox.textContent || "").replace(/（测试通过，尚未保存[^）]*）/g, "");
            lastTestedVideoSig = getLocalConfigSig("video");
            state.lastVideoTestSig = lastTestedVideoSig;
          } else {
            vResBox.className = "cloud-test-result warn";
            vResBox.textContent = "配置已修改，请重新测试连通";
            lastTestedVideoSig = "";
            state.lastVideoTestSig = "";
          }
        }
        if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("settings_changed", {});
        snapshotSettingsFallback("video");
        if (hadKey && nextBase !== prevBase && !rawKey && !serverSettings.video_api_key_set) {
          showToast(
            inspectFailed
              ? "视频接口地址已变更，为防密钥外泄已自动清空旧密钥，请重新填写（环境重新检测失败，请稍后刷新）"
              : "视频接口地址已变更，为防密钥外泄已自动清空旧密钥，请重新填写"
          );
        } else if (inspectFailed) {
          showToast("已保存视频接口配置，但环境重新检测失败，请稍后刷新");
        } else {
          showToast("已保存视频接口配置");
        }
      } catch (err) {
        showToast(err.message);
      } finally {
        isSavingVideoSettings = false;
        btn.disabled = false;
        if (clearBtn) clearBtn.disabled = false;
        btn.textContent = prevBtnText;
      }
    });

    $("#allow-private-relay-switch")?.addEventListener("change", (ev) => {
      const vSw = $("#video-allow-private-relay-switch");
      if (vSw) vSw.checked = Boolean(ev.target?.checked);
      markCloudTestDirty("image");
      markCloudTestDirty("video");
    });
    $("#video-allow-private-relay-switch")?.addEventListener("change", (ev) => {
      const iSw = $("#allow-private-relay-switch");
      if (iSw) iSw.checked = Boolean(ev.target?.checked);
      markCloudTestDirty("image");
      markCloudTestDirty("video");
    });
    $("#test-video-btn")?.addEventListener("click", async () => {
      const btn = $("#test-video-btn");
      if (!btn || btn.disabled) return;
      const resBox = $("#video-test-result");
      const provider = $("#video-provider-select")?.value || "dashscope_wan";
      const dialectVal = $("#video-dialect-select")?.value || "auto";
      const authVal = $("#video-auth-mode-select")?.value || "auto";
      const poolVal = $("#video-key-pool-mode-select")?.value || "client_rotate";
      const baseVal = ($("#video-url-input")?.value || "").trim();
      const backupVal = ($("#video-backup-url-input")?.value || "").trim();
      const keyVal = ($("#video-key-input")?.value || "").trim();
      const modelVal = getEffectiveSettingsVideoModel();
      const exactVal = Boolean($("#video-exact-url-switch")?.checked) || baseVal.endsWith("#");
      const allowLanVal = Boolean($("#video-allow-private-relay-switch")?.checked ?? $("#allow-private-relay-switch")?.checked);
      if (!baseVal) {
        showToast("请先填写视频接口地址");
        return;
      }
      const headersEl = $("#video-custom-headers-input");
      const headersParsed = parseCustomHeadersInput(headersEl, "视频自定义请求头");
      if (!headersParsed.ok) {
        if (resBox) { resBox.hidden = false; resBox.className = "cloud-test-result err"; resBox.textContent = headersParsed.error; }
        showToast(headersParsed.error);
        focusInvalidHeadersInput(headersEl);
        return;
      }
      headersEl?.removeAttribute("aria-invalid");
      const allowMaskedVideoQuery = Boolean(baseVal && baseVal === (serverSettings.video_api_base || "").trim());
      const hasQueryKey = hasCredentialQueryKey(baseVal, { allowMasked: allowMaskedVideoQuery });
      if (!keyVal && authVal !== "none" && !hasQueryKey && !serverSettings.video_api_key_set) {
        showToast("请先填写视频 API Key 后再测试连通");
        return;
      }
      if (typeof abortCloudModelFetch === "function") abortCloudModelFetch();
      const testedSig = getLocalConfigSig("video");
      if (videoTestAbort) { try { videoTestAbort.abort(); } catch (_) {} }
      const ctrl = new AbortController();
      videoTestAbort = ctrl;
      btn.disabled = true;
      if (resBox) {
        resBox.hidden = false;
        resBox.className = "cloud-test-result";
        resBox.textContent = "正在测试视频接口连通与密钥有效性…";
      }
      try {
        const res = await apiJson("/api/setup/test-video", {
          method: "POST",
          signal: ctrl.signal,
          body: JSON.stringify({
            video_provider: provider,
            video_dialect: dialectVal,
            video_auth_mode: authVal,
            video_key_pool_mode: poolVal,
            video_exact_url: exactVal,
            allow_private_cloud_relay: allowLanVal,
            check_all_keys: Boolean($("#video-check-all-keys-switch")?.checked),
            video_api_base: baseVal,
            video_model: modelVal,
            video_api_key: keyVal,
            video_custom_headers: headersParsed.value,
          }),
        });
        if (videoTestAbort !== ctrl) return;
        const drifted = getLocalConfigSig("video") !== testedSig;
        if (drifted) {
          lastTestedVideoSig = "";
          state.lastVideoTestSig = "";
          if (resBox) {
            resBox.className = "cloud-test-result warn";
            resBox.textContent = "测试已返回，但期间配置已修改，请重新测试连通";
          }
          showToast("测试完成，但期间配置已修改，请重新测试");
          return;
        }
        lastTestedVideoSig = res.ok ? testedSig : "";
        state.lastVideoTestSig = lastTestedVideoSig;
        if (Array.isArray(res.key_results)) {
          state.lastVideoKeyResults = res.key_results;
          state.lastVideoKeyResultsSig = testedSig;
          const vkmPanel = $("#video-key-manager-panel");
          if (vkmPanel && !vkmPanel.hidden && typeof renderKeyManagerPanel === "function") {
            renderKeyManagerPanel("video");
          }
        }
        const hasUnsaved = Boolean(
          keyVal
          || provider !== (serverSettings.video_provider || "dashscope_wan")
          || baseVal !== (serverSettings.video_api_base || "")
          || modelVal !== (serverSettings.video_model || "")
          || dialectVal !== (serverSettings.video_dialect || "auto")
          || authVal !== (serverSettings.video_auth_mode || "auto")
          || poolVal !== (serverSettings.video_key_pool_mode || "client_rotate")
          || backupVal !== (serverSettings.video_backup_base || "")
          || allowLanVal !== Boolean(serverSettings.allow_private_cloud_relay)
          || exactVal !== Boolean(serverSettings.video_exact_url)
          || headersParsed.canon !== canonicalizeHeadersObj(serverSettings.video_custom_headers)
        );
        const unsavedSuffix = res.ok && hasUnsaved ? "（测试通过，尚未保存，请点击「保存视频配置」）" : "";
        if (resBox) {
          resBox.className = `cloud-test-result ${res.ok ? "ok" : "err"}`;
          resBox.textContent = `${res.message}${unsavedSuffix}`;
        }
        showToast(res.ok ? (hasUnsaved ? "视频接口测试通过（记得点“保存视频配置”）" : "视频接口连通正常") : res.message);
      } catch (err) {
        if (err?.name === "AbortError" || videoTestAbort !== ctrl) return;
        lastTestedVideoSig = "";
        state.lastVideoTestSig = "";
        if (resBox) {
          resBox.className = "cloud-test-result err";
          resBox.textContent = err.message;
        }
        showToast(err.message);
      } finally {
        if (videoTestAbort === ctrl) {
          videoTestAbort = null;
          btn.disabled = false;
        }
      }
    });

    renderFfmpegProgress = (st) => {
      const wrap = $("#ffmpeg-install-progress-wrap");
      const txt = $("#ffmpeg-install-status-text");
      const pctEl = $("#ffmpeg-install-pct");
      const barEl = $("#ffmpeg-install-bar-fill");
      const cancelBtn = $("#cancel-ffmpeg-install-btn");
      if (wrap) wrap.hidden = false;
      const pct = Math.max(0, Math.min(100, Number(st.progressPct) || 0));
      if (txt) txt.textContent = st.error ? `${st.stageText}：${st.error}` : (st.stageText || "正在安装 FFmpeg…");
      if (pctEl) pctEl.textContent = `${pct}%`;
      if (barEl) barEl.style.inlineSize = `${pct}%`;
      syncInstallButtonsState(Boolean(st.running));
      if (cancelBtn) cancelBtn.hidden = !st.running;
    };
    pollFfmpegInstall = async () => {
      stopBackgroundInstallWatcher();
      clearTimeout(ffmpegPollTimer);
      ffmpegPollTimer = null;
      if (ffmpegPollAbort) { try { ffmpegPollAbort.abort(); } catch (_) {} }
      const ctrl = new AbortController();
      ffmpegPollAbort = ctrl;
      const mySeq = ++ffmpegPollSeq;
      try {
        const st = await apiJson("/api/setup/install-status", { signal: ctrl.signal });
        if (mySeq !== ffmpegPollSeq) return;
        ffmpegPollFailCount = 0;
        if (st.engine !== "ffmpeg") {
          ffmpegPollAbort = null;
          if ($("#cancel-ffmpeg-install-btn")) $("#cancel-ffmpeg-install-btn").hidden = true;
          if (st.running) {
            state.isLocalInstallRunning = true;
            renderLocalInstallProgress(st);
            if (typeof acquireWakeLockIfEnabled === "function") acquireWakeLockIfEnabled();
            pollLocalInstall();
          } else {
            state.isLocalInstallRunning = false;
            syncInstallButtonsState(false);
            if (typeof releaseWakeLockIfIdle === "function") releaseWakeLockIfIdle();
          }
          return;
        }
        renderFfmpegProgress(st);
        if (st.running) {
          state.isLocalInstallRunning = true;
          if (typeof acquireWakeLockIfEnabled === "function") acquireWakeLockIfEnabled();
          ffmpegPollTimer = setTimeout(pollFfmpegInstall, 900);
          return;
        }
        ffmpegPollAbort = null;
        state.isLocalInstallRunning = false;
        if (typeof releaseWakeLockIfIdle === "function") releaseWakeLockIfIdle();
        let savedPath = "";
        if (st.status === "completed") {
          const freshSettings = await apiJson("/api/settings", { signal: ctrl.signal }).catch(() => null);
          if (mySeq !== ffmpegPollSeq) return;
          const dirtyLocal = typeof isSettingsDirty === "function" ? isSettingsDirty("local") : false;
          const dirtyCloud = typeof isSettingsDirty === "function" ? isSettingsDirty("cloud") : false;
          const dirtyVideo = typeof isSettingsDirty === "function" ? isSettingsDirty("video") : false;
          const ffInput = $("#ffmpeg-path-input");
          const ffDirty = Boolean(ffInput && (ffInput.value || "").trim() !== (serverSettings.saved_ffmpeg_path || ""));
          const preserveKeys = _buildDirtySettingsPreserveKeys({ dirtyLocal, dirtyCloud, dirtyVideo, ffDirty });
          if (!ffDirty) preserveKeys.delete("saved_ffmpeg_path");
          if (freshSettings) {
            if (typeof applyServerSettingsToUI === "function") {
              applyServerSettingsToUI(freshSettings, { broadcast: false, preserveKeys });
            } else {
              _mergeFreshSettingsPreservingInFlight(freshSettings, preserveKeys);
            }
          }
          savedPath = ffDirty ? "" : (st.ffmpegPath || serverSettings.saved_ffmpeg_path || "");
          environment = await apiJson("/api/setup/inspect", { signal: ctrl.signal });
          if (mySeq !== ffmpegPollSeq) return;
          // UI-10: Update only FFmpeg status/path; never wipe unsaved video form edits.
          syncFfmpegStatusOnly(savedPath);
          if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("settings_changed", {});
          showToast(st.error || st.stageText || "FFmpeg 安装已结束");
          return;
        }
        environment = await apiJson("/api/setup/inspect", { signal: ctrl.signal });
        if (mySeq !== ffmpegPollSeq) return;
        syncFfmpegStatusOnly(savedPath);
        showToast(st.error || st.stageText || "FFmpeg 安装已结束");
      } catch (err) {
        if (err?.name === "AbortError" || mySeq !== ffmpegPollSeq) return;
        ffmpegPollAbort = null;
        ffmpegPollFailCount += 1;
        if (!$("#settings-dialog")?.open) {
          if (state.isLocalInstallRunning) ensureBackgroundInstallWatcher();
          return;
        }
        const wrap = $("#ffmpeg-install-progress-wrap");
        const txt = $("#ffmpeg-install-status-text");
        const cancelBtn = $("#cancel-ffmpeg-install-btn");
        if (wrap) wrap.hidden = false;
        if (txt) {
          txt.textContent = `查询 FFmpeg 安装进度暂时受阻（第 ${ffmpegPollFailCount} 次重试中）：${err?.message || "连接异常"}`;
        }
        if (state.isLocalInstallRunning) {
          syncInstallButtonsState(true);
          if (cancelBtn) cancelBtn.hidden = false;
        }
        if (ffmpegPollFailCount === 4) {
          showToast(`查询 FFmpeg 安装进度暂时受阻，仍在自动重试：${err?.message || "连接异常"}`);
        }
        const backoff = Math.min(5000, 1200 * ffmpegPollFailCount);
        ffmpegPollTimer = setTimeout(pollFfmpegInstall, backoff);
      }
    };
    $("#browse-ffmpeg-btn")?.addEventListener("click", async (e) => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      const btn = e.currentTarget || $("#browse-ffmpeg-btn");
      const api = getDesktopApi();
      if (!api || typeof api.pick_ffmpeg_file !== "function") return;
      if (isNativePickerOpen || btn?.disabled) return;
      isNativePickerOpen = true;
      if (btn) btn.disabled = true;
      try {
        const picked = await api.pick_ffmpeg_file();
        if (!picked) return;
        const input = $("#ffmpeg-path-input");
        if (input) input.value = picked;
        showToast("已选择 FFmpeg 路径，请点击「保存视频配置」生效");
      } catch (err) {
        showToast(err.message);
      } finally {
        isNativePickerOpen = false;
        if (btn) btn.disabled = false;
      }
    });
    $("#install-ffmpeg-btn")?.addEventListener("click", async () => {
      const btn = $("#install-ffmpeg-btn");
      if (!btn || btn.disabled) return;
      const hadActivePoll = Boolean(installPollTimer || ffmpegPollTimer || localInstallPollAbort || ffmpegPollAbort);
      syncInstallButtonsState(true);
      let started = false;
      let probeFailed = false;
      try {
        if (state.isLocalInstallRunning) {
          let curSt = null;
          try {
            curSt = await apiJson("/api/setup/install-status", { timeoutMs: 5000 });
          } catch (_) {
            probeFailed = true;
            showToast("无法确认当前安装状态，请稍后重试");
            return;
          }
          if (curSt && curSt.running) {
            if (curSt.engine === "ffmpeg") {
              renderFfmpegProgress(curSt);
              if (!ffmpegPollTimer && !ffmpegPollAbort) pollFfmpegInstall();
            } else {
              renderLocalInstallProgress(curSt);
              if (!installPollTimer && !localInstallPollAbort) pollLocalInstall();
            }
            showToast("已有本地组件安装任务正在运行，请等待完成或先取消");
            return;
          }
          state.isLocalInstallRunning = false;
          if (typeof releaseWakeLockIfIdle === "function") releaseWakeLockIfIdle();
        }
        const startLocalSeq = localInstallPollSeq;
        const startFfSeq = ffmpegPollSeq;
        await apiJson("/api/setup/install-ffmpeg", { method: "POST", body: "{}" });
        started = true;
        state.isLocalInstallRunning = true;
        if (typeof acquireWakeLockIfEnabled === "function") acquireWakeLockIfEnabled();
        showToast("已启动精简版 FFmpeg 下载安装");
        if ($("#settings-dialog")?.open && startLocalSeq === localInstallPollSeq && startFfSeq === ffmpegPollSeq) {
          abortAllInstallPolls();
          ffmpegPollFailCount = 0;
          syncInstallButtonsState(true);
          pollFfmpegInstall();
        } else {
          ensureBackgroundInstallWatcher();
        }
      } catch (err) {
        showToast(err.message);
      } finally {
        if (!started && (probeFailed || !state.isLocalInstallRunning) && !hadActivePoll && !_isDialogInstallPollActive()) {
          syncInstallButtonsState(false);
        }
      }
    });
    $("#cancel-ffmpeg-install-btn")?.addEventListener("click", async () => {
      const btn = $("#cancel-ffmpeg-install-btn");
      if (!btn || btn.disabled) return;
      btn.disabled = true;
      try {
        await apiJson("/api/setup/install-cancel", { method: "POST", body: "{}" });
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    // Video Generation Entry Buttons (4 entry points)
    $("#open-video-gen-stage-btn")?.addEventListener("click", () => {
      const it = getActiveRun()?.items?.[0];
      openVideoGenDialog(it && !isVideoWork(it) ? it.id : null);
    });
    $("#open-video-detail-stage-btn")?.addEventListener("click", () => {
      const it = getActiveRun()?.items?.[0];
      if (it) openWorkDetail(it.id, [it.id]);
    });
    $("#multi-focus-video-btn")?.addEventListener("click", () => {
      const it = getActiveRun()?.items?.[state.multiFocusIndex];
      openVideoGenDialog(it && !isVideoWork(it) ? it.id : null);
    });
    $("#work-detail-video-btn")?.addEventListener("click", () => {
      const w = findWorkById(state.activeDetailWorkId);
      if (w && !isVideoWork(w.item)) openVideoGenDialog(w.id);
    });

    // Work Detail Video Controls & Pause on Close
    $("#work-detail-dialog")?.addEventListener("close", () => {
      const v = $("#work-detail-video");
      if (v) {
        v.pause();
        if (typeof _unbindDetailVideoStateListeners === "function") _unbindDetailVideoStateListeners(v);
      }
      if (typeof _setDetailVideoStatus === "function") _setDetailVideoStatus("idle");
      hideInlineError("clip-gif-inline-error");
    });
    $("#video-gen-dialog")?.addEventListener("close", () => {
      hideInlineError("video-gen-inline-error");
    });
    $$("#detail-media-mode-seg .mini-seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.disabled) return;
        state.detailMediaMode = btn.dataset.mediaMode || "mp4";
        syncWorkDetailDialog();
      });
    });
    $("#clip-gif-submit-btn")?.addEventListener("click", clipWorkToGif);

    // Dynamic Video Generation Modal Controls
    $$("#vgen-mode-seg [data-vgen-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.disabled) return;
        state.vgenMode = btn.dataset.vgenMode || "i2v";
        syncVideoGenModal();
      });
    });
    $("#vgen-provider-select")?.addEventListener("change", () => {
      populateVgenModels("");
      syncVideoGenModal();
    });
    $("#vgen-model-select")?.addEventListener("change", (e) => {
      const customInput = $("#vgen-custom-model-input");
      if (customInput) customInput.hidden = e.target.value !== "__custom__";
      syncVideoGenModal();
    });
    $("#vgen-custom-model-input")?.addEventListener("input", () => updateVgenDynamicReadouts());
    $("#vgen-last-frame-select")?.addEventListener("change", (e) => {
      const img = $("#vgen-last-frame-img");
      const w = e.target.value ? findWorkById(e.target.value) : null;
      if (img) {
        if (w) {
          img.src = typeof _getVgenSrcPreviewUrl === "function" ? _getVgenSrcPreviewUrl(w) : getWorkDisplayUrl(w.item);
          img.hidden = false;
        } else {
          img.hidden = true;
          img.removeAttribute("src");
        }
      }
      if (typeof _syncVgenUseOrigWrap === "function") _syncVgenUseOrigWrap();
    });
    const parseVgenDurInput = (val) => {
      const spec = getVideoModelMeta(
        $("#vgen-provider-select")?.value || state.vgenProvider,
        getEffectiveVgenModel()
      );
      const minD = Number(spec?.min_duration) || 1;
      const n = Number(val);
      return Number.isFinite(n) ? n : minD;
    };
    $("#vgen-dur-range")?.addEventListener("input", (e) => {
      state.vgenDurationSec = parseVgenDurInput(e.target.value);
      syncRangeTrackVars(e.target);
      updateVgenDynamicReadouts();
    });
    $("#vgen-dur-input")?.addEventListener("input", (e) => {
      const trimmed = String(e.target.value ?? "").trim();
      if (trimmed !== "") {
        state.vgenDurationSec = parseVgenDurInput(trimmed);
      }
      updateVgenDynamicReadouts({ syncDurInputValue: false });
    });
    $("#vgen-dur-input")?.addEventListener("change", (e) => {
      state.vgenDurationSec = parseVgenDurInput(e.target.value);
      updateVgenDynamicReadouts({ syncDurInputValue: true });
    });
    $("#vgen-resolution-select")?.addEventListener("change", syncVideoGenModal);
    $("#vgen-ratio-select")?.addEventListener("change", () => updateVgenDynamicReadouts());
    $("#vgen-audio-switch")?.addEventListener("change", () => updateVgenDynamicReadouts());
    $("#vgen-autogif-switch")?.addEventListener("change", () => { state.vgenAutoGifTouched = true; });
    $("#vgen-open-settings-btn")?.addEventListener("click", () => {
      closeDialogSmooth($("#video-gen-dialog"));
      openSettingsAt("engine");
    });
    $("#vgen-warn-open-settings-btn")?.addEventListener("click", () => {
      closeDialogSmooth($("#video-gen-dialog"));
      openSettingsAt("engine");
    });
    $("#vgen-submit-btn")?.addEventListener("click", submitVideoGeneration);

    // Onboarding Wizard (2 Routes: Local / Cloud)
    let userPickedOnboardRoute = false;
    let onboardOpenSeq = 0;
    let activeOnboardRunSeq = 0;
    const selectOnboardRoute = (route) => {
      $$("[data-onboard-route]").forEach((x) => x.classList.toggle("active", x.dataset.onboardRoute === route));
    };
    const openOnboarding = async () => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      if ($("#settings-dialog")?.open && !shouldAllowCloseSettings()) return;
      const myOpenSeq = ++onboardOpenSeq;
      userPickedOnboardRoute = false;
      closeDialogSmooth($("#settings-dialog"));
      if ($("#onboard-progress-box")) $("#onboard-progress-box").hidden = true;
      if ($("#start-onboard-btn")) $("#start-onboard-btn").disabled = false;
      openDialogModal($("#onboarding-dialog"));
      try {
        const freshEnv = await apiJson("/api/setup/inspect");
        if (myOpenSeq !== onboardOpenSeq || !$("#onboarding-dialog")?.open) return;
        environment = freshEnv;
        syncEnvironmentUI(false);
        const defaultRoute = environment.local_ready
          ? "local"
          : environment.cloud_configured
            ? "cloud"
            : environment.recommended_channel
              ? (environment.recommended_channel === "cloud_ref" ? "cloud" : "local")
              : (environment.can_run_local ? "local" : "cloud");
        if (!userPickedOnboardRoute) selectOnboardRoute(defaultRoute);
      } catch (err) {
        if (myOpenSeq !== onboardOpenSeq || !$("#onboarding-dialog")?.open) return;
        if ($("#onboard-scan-gpu")) $("#onboard-scan-gpu").textContent = "检测失败";
        if ($("#onboard-scan-engine")) $("#onboard-scan-engine").textContent = err.message;
      }
    };
    $("#open-onboarding-btn").addEventListener("click", openOnboarding);
    $("#reopen-onboarding-btn").addEventListener("click", openOnboarding);
    const exportDiagBtn = $("#export-diagnostics-btn");
    if (exportDiagBtn) exportDiagBtn.addEventListener("click", exportDiagnosticsZip);
    $$("[data-onboard-route]").forEach((c) => c.addEventListener("click", () => {
      userPickedOnboardRoute = true;
      selectOnboardRoute(c.dataset.onboardRoute);
    }));
    $("#start-onboard-btn").addEventListener("click", async () => {
      const mySeq = onboardOpenSeq;
      if (isOnboardingRunning && activeOnboardRunSeq === mySeq) return;
      isOnboardingRunning = true;
      activeOnboardRunSeq = mySeq;
      $("#start-onboard-btn").disabled = true;
      const selectedRoute = document.querySelector("[data-onboard-route].active")?.dataset.onboardRoute || "local";
      $("#onboard-progress-box").hidden = false;
      $("#onboard-progress-text").textContent = "正在核验当前通道与硬件状态…";
      $("#onboard-progress-pct").textContent = "45%";
      $("#onboard-progress-fill").style.inlineSize = "45%";
      try {
        const freshEnv = await apiJson("/api/setup/test-engine", { method: "POST", body: "{}" });
        if (mySeq !== onboardOpenSeq || !$("#onboarding-dialog")?.open) return;
        environment = freshEnv;
        syncEnvironmentUI(false);

        if (selectedRoute === "cloud" && !environment.cloud_configured) {
          await persistSettingPatch({ onboarding_done: true, channel: "cloud_ref" });
          if (mySeq !== onboardOpenSeq || !$("#onboarding-dialog")?.open) return;
          setChannel("cloud_ref", false);
          await closeDialogSmooth($("#onboarding-dialog"));
          if (mySeq !== onboardOpenSeq) return;
          openSettingsAt("engine");
          showToast("请填写云端接口地址与 API Key，点「测试云端连通」通过后保存即可");
          return;
        }

        if (selectedRoute === "local" && !environment.local_ready) {
          const prefEngine = environment.preferred_install_engine || environment.effective_local_engine || "none";
          await persistSettingPatch({ onboarding_done: true, channel: "local_qwen" });
          if (mySeq !== onboardOpenSeq || !$("#onboarding-dialog")?.open) return;
          setChannel("local_qwen", false);
          await closeDialogSmooth($("#onboarding-dialog"));
          if (mySeq !== onboardOpenSeq) return;
          openSettingsAt("engine");
          let msg = "未检测到兼容本地生图显卡，建议在设置中改选「云端接口」并填写 API Key";
          if (prefEngine === "sdcpp" && environment.sdcpp_eligible) {
            msg = environment.sdcpp_found
              ? "已找到低显存兼容引擎（sd-cli.exe），请点击下方「一键安装低显存引擎与模型」补齐权重"
              : "当前显卡支持低显存兼容引擎，请点击下方「一键安装低显存引擎与模型」自动部署";
          } else if (environment.qil_found) {
            msg = "已找到 qil.exe，请点击下方「一键安装运行环境与模型」补齐运行环境与权重";
          } else if (environment.can_run_local) {
            msg = "显卡满足本地运行条件，请浏览指定 qil.exe 路径，或切换为低显存兼容引擎一键安装";
          }
          showToast(msg);
          return;
        }

        const chosenChannel = selectedRoute === "cloud" ? "cloud_ref" : "local_qwen";
        await persistSettingPatch({ onboarding_done: true, channel: chosenChannel });
        if (mySeq !== onboardOpenSeq || !$("#onboarding-dialog")?.open) return;
        setChannel(chosenChannel, false);
        $("#onboard-progress-text").textContent = "环境体检完成";
        $("#onboard-progress-pct").textContent = "100%";
        $("#onboard-progress-fill").style.inlineSize = "100%";
        await new Promise((r) => setTimeout(r, 200));
        if (mySeq !== onboardOpenSeq || !$("#onboarding-dialog")?.open) return;
        await closeDialogSmooth($("#onboarding-dialog"));
        if (mySeq !== onboardOpenSeq) return;
        showToast(`已就绪：当前通道【${CHANNEL_LABELS[chosenChannel]?.short}】`);
      } catch (err) {
        if (mySeq !== onboardOpenSeq || !$("#onboarding-dialog")?.open) return;
        $("#onboard-progress-box").hidden = true;
        $("#onboard-progress-fill").style.inlineSize = "0%";
        showToast(err.message);
      } finally {
        if (activeOnboardRunSeq === mySeq) {
          isOnboardingRunning = false;
        }
        if (mySeq === onboardOpenSeq) {
          $("#start-onboard-btn").disabled = false;
        }
      }
    });

    // Sheet & Style Lightbox + Two-Step Custom Character Modal
    $("#use-sheet-char-btn").addEventListener("click", () => {
      if (state.inspectSheetCharId) {
        state.genMode = "single";
        state.selectedCharIds = [state.inspectSheetCharId];
        renderCharacterSelectors();
        syncStudioUI();
        switchView("studio");
      } else if (state.inspectStyleId) {
        if (state.creationType === "sticker") {
          setCreationType("scene", { silent: true });
        }
        state.styleMode = "world";
        state.worldId = state.inspectStyleId;
        syncStudioUI();
        switchView("studio");
      }
      closeDialogSmooth($("#sheet-dialog"));
    });

    $("#open-custom-char-btn").addEventListener("click", () => {
      resetCustomCreator();
      openDialogModal($("#custom-char-dialog"));
      $("#new-char-name").focus();
    });
    $("#custom-char-dialog").addEventListener("close", () => {
      customCharSaveEpoch += 1;
      resetCustomCreator();
    });

    $$("[data-base-char]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.ccBaseChar = btn.dataset.baseChar;
        $$("[data-base-char]").forEach((b) => b.classList.toggle("active", b === btn));
      });
    });

    const generateCustomPreview = async () => {
      if (typeof ensureBootReady === "function" && !ensureBootReady()) return;
      if (isSavingCustomChar) {
        showToast("正在保存角色，请稍候完成后再操作");
        return;
      }
      const nameEl = $("#new-char-name");
      const traitEl = $("#new-char-trait");
      const suffix = (nameEl?.value || "").trim().replace(/^奶/, "").trim();
      const trait = (traitEl?.value || "").trim();
      if (!suffix) {
        showToast("请输入有效的角色名称（不能只填空格或单个“奶”字）");
        nameEl?.focus();
        return;
      }
      if (!trait) {
        showToast("请描述新角色的外形特征");
        traitEl?.focus();
        return;
      }
      if (!isChannelConfigured(state.channel)) {
        showToast(
          state.channel === "cloud_ref"
            ? "云端接口尚未配置完成，请先填写并保存 API Key 后再生成角色预览"
            : "本地生图引擎尚未就绪，请先前往设置完成配置后再生成角色预览",
          "去配置",
          () => {
            $("#open-engine-btn")?.click();
          }
        );
        return;
      }

      const fullName = `奶${suffix}`;
      const mySeq = ++ccPreviewSeq;
      if (ccPreviewAbort) {
        try { ccPreviewAbort.abort(); } catch (_) {}
      }
      const localAbort = new AbortController();
      ccPreviewAbort = localAbort;
      state.ccPendingName = fullName;
      state.ccPendingTrait = trait;
      state.ccPreviewUrl = "";
      const base = getChar(state.ccBaseChar);
      $("#cc-preview-sheet").hidden = true;
      $("#cc-preview-placeholder").hidden = false;
      $("#cc-preview-summary").textContent = `正在生成 ${fullName} 三视图预览，请稍候…`;
      $("#cc-back-btn").disabled = true;
      $("#cc-reroll-btn").disabled = true;
      $("#cc-confirm-save-btn").disabled = true;
      setCustomCharStep(2);
      try {
        const res = await apiJson("/api/custom-characters/preview", {
          method: "POST",
          signal: localAbort.signal,
          timeoutMs: 380000,
          body: JSON.stringify({
            name: fullName,
            trait,
            baseCharId: state.ccBaseChar,
            channel: state.channel,
          }),
        });
        if (mySeq !== ccPreviewSeq) return;
        const safePreview = safeAssetUrl(res.previewUrl, "");
        if (!safePreview) throw new Error("角色预览地址无效");
        state.ccPendingName = res.name || fullName;
        state.ccPreviewUrl = safePreview;
        $("#cc-preview-sheet").src = safePreview;
        $("#cc-preview-sheet").hidden = false;
        $("#cc-preview-placeholder").hidden = true;
        $("#cc-preview-summary").textContent = `名称：${state.ccPendingName} · 底座：${base.name} · 特征：${trait}`;
        $("#cc-confirm-save-btn").disabled = false;
      } catch (err) {
        if (err?.name === "AbortError" && !err.isTimeout) return;
        if (mySeq !== ccPreviewSeq) return;
        $("#cc-preview-placeholder").hidden = true;
        $("#cc-preview-summary").textContent = `预览生成失败：${err.message}`;
        showToast(err.message);
      } finally {
        if (ccPreviewAbort === localAbort) ccPreviewAbort = null;
        if (mySeq === ccPreviewSeq) {
          $("#cc-back-btn").disabled = false;
          $("#cc-reroll-btn").disabled = false;
        }
      }
    };

    $("#new-char-name")?.addEventListener("keydown", (e) => {
      if (e.key !== "Enter") return;
      if (e.isComposing || e.keyCode === 229) return;
      if (typeof isImeConfirmGuardActive === "function" && isImeConfirmGuardActive(e, e.currentTarget)) {
        e.preventDefault();
      }
    });
    $("#custom-char-step1").addEventListener("submit", (e) => {
      e.preventDefault();
      if (typeof isImeConfirmGuardActive === "function" && isImeConfirmGuardActive(e, e.currentTarget)) return;
      generateCustomPreview();
    });
    $("#cc-back-btn").addEventListener("click", () => {
      if (isSavingCustomChar) return;
      ccPreviewSeq += 1;
      if (ccPreviewAbort) {
        try { ccPreviewAbort.abort(); } catch (_) {}
        ccPreviewAbort = null;
      }
      setCustomCharStep(1);
    });
    $("#cc-reroll-btn").addEventListener("click", () => {
      if (isSavingCustomChar) return;
      generateCustomPreview();
    });

    $("#cc-confirm-save-btn").addEventListener("click", async () => {
      if (!state.ccPreviewUrl || isSavingCustomChar) return;
      isSavingCustomChar = true;
      const mySaveEpoch = ++customCharSaveEpoch;
      const closeBtns = $$('#custom-char-dialog [data-close-dialog]');
      closeBtns.forEach((b) => { b.disabled = true; });
      $("#cc-confirm-save-btn").disabled = true;
      $("#cc-back-btn").disabled = true;
      $("#cc-reroll-btn").disabled = true;
      const savePayload = {
        name: state.ccPendingName,
        trait: state.ccPendingTrait,
        baseCharId: state.ccBaseChar,
        previewUrl: state.ccPreviewUrl,
      };
      try {
        const newChar = await apiJson("/api/custom-characters/save", {
          method: "POST",
          body: JSON.stringify(savePayload),
        });
        characters.push(newChar);
        renderAssetsView();
        renderCharacterSelectors();
        const dlg = $("#custom-char-dialog");
        const isSameOpenSession = mySaveEpoch === customCharSaveEpoch && Boolean(dlg?.open);
        if (isSameOpenSession) {
          state.selectedCharIds = [newChar.id];
          state.genMode = "single";
          resetCustomCreator();
          renderCharacterSelectors();
          syncStudioUI();
          switchView("studio");
          await closeDialogSmooth(dlg, { force: true });
        }
        showToast(`已将“${newChar.name}”永久存入素材库`);
      } catch (err) {
        showToast(err.message);
      } finally {
        isSavingCustomChar = false;
        closeBtns.forEach((b) => { b.disabled = false; });
        if ($("#cc-back-btn")) $("#cc-back-btn").disabled = false;
        if ($("#cc-reroll-btn")) $("#cc-reroll-btn").disabled = false;
        if ($("#cc-confirm-save-btn")) $("#cc-confirm-save-btn").disabled = !state.ccPreviewUrl;
      }
    });
  }

