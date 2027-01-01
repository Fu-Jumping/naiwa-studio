"use strict";

  // =========================================================================
  // Settings & Environment Sync
  // =========================================================================
  const _settingPatchKeySeqs = Object.create(null);
  let _settingPatchSeq = 0;

  async function persistSettingPatch(patch, onRollback = null) {
    const keys = Object.keys(patch || {});
    const prev = { ...serverSettings };
    const mySeq = ++_settingPatchSeq;
    keys.forEach((k) => { _settingPatchKeySeqs[k] = mySeq; });
    Object.assign(serverSettings, patch);
    try {
      const updated = await apiJson("/api/settings", { method: "PUT", body: JSON.stringify(patch) });
      const merged = updated && typeof updated === "object" ? { ...updated } : { ...serverSettings };
      // Preserve optimistic values for keys superseded by a newer in-flight patch
      Object.keys(_settingPatchKeySeqs).forEach((k) => {
        if (_settingPatchKeySeqs[k] > mySeq && Object.prototype.hasOwnProperty.call(serverSettings, k)) {
          merged[k] = serverSettings[k];
        }
      });
      serverSettings = merged;
      if (typeof broadcastSyncEvent === "function") {
        broadcastSyncEvent("settings_changed", { keys });
      }
      return true;
    } catch (err) {
      // Roll back only keys still owned by this patch; preserve unrelated or newer edits
      let hasSuperseded = false;
      keys.forEach((k) => {
        if (_settingPatchKeySeqs[k] === mySeq) {
          if (Object.prototype.hasOwnProperty.call(prev, k)) serverSettings[k] = prev[k];
          else delete serverSettings[k];
        } else if ((_settingPatchKeySeqs[k] || 0) > mySeq) {
          hasSuperseded = true;
        }
      });
      if (onRollback && !hasSuperseded) onRollback(prev);
      showToast(`保存设置失败：${err.message}`);
      return false;
    }
  }

  function _normalizeLocalEngineMode(val) {
    return val === "qil" || val === "sdcpp" ? val : "auto";
  }

  function _normalizeLocalLoraMode(val) {
    return val === "off" ? "off" : "auto";
  }

  function getSelectedLocalEngineMode() {
    const raw = document.querySelector("#setting-local-engine-seg .mini-seg-btn.active")?.dataset.localEngine
      || serverSettings.local_backend_mode
      || "auto";
    return _normalizeLocalEngineMode(raw);
  }

  function getSelectedLocalLoraMode() {
    const raw = document.querySelector("#setting-local-lora-seg .mini-seg-btn.active")?.dataset.localLora
      || serverSettings.local_lora_mode
      || "auto";
    return _normalizeLocalLoraMode(raw);
  }

  function syncLocalLoraStatusUI(engineModeOverride = null) {
    if (!environment) return;
    const loraStatusEl = $("#setting-lora-status-text");
    const loraDirEl = $("#setting-lora-dir-note");
    const loraBadge = $("#setting-lora-badge");
    const rawInstalled = environment.installed_loras;
    const installedLoras = rawInstalled && typeof rawInstalled === "object" && !Array.isArray(rawInstalled) ? rawInstalled : {};
    const loraItems = Object.values(installedLoras).filter((it) => it && typeof it === "object");
    const loraCount = loraItems.length;
    const loraTotal = Math.max(loraCount, Number(environment.lora_total_variants) || 8);
    const curLoraMode = getSelectedLocalLoraMode();
    const curEngMode = engineModeOverride ? _normalizeLocalEngineMode(engineModeOverride) : getSelectedLocalEngineMode();
    if (loraStatusEl) {
      if (loraCount > 0) {
        const names = loraItems.map((it) => it.char_name || it.char_id || "角色").join("、");
        if (curLoraMode === "off") {
          loraStatusEl.textContent = `已安装 ${loraCount}/${loraTotal} 个角色（${names}），当前已暂停使用`;
        } else if (curEngMode === "qil") {
          loraStatusEl.textContent = `已安装 ${loraCount}/${loraTotal} 个角色（${names}），将运行引擎设为「自动推荐」或「低显存兼容」即可生效`;
        } else if (!environment.sdcpp_ready) {
          loraStatusEl.textContent = `已安装 ${loraCount}/${loraTotal} 个角色（${names}），安装低显存兼容引擎后自动生效`;
        } else {
          loraStatusEl.textContent = `已就绪 ${loraCount}/${loraTotal} 个角色（${names}），单人出图自动启用零参考图增强`;
        }
      } else if (curLoraMode === "off") {
        loraStatusEl.textContent = "暂未安装补丁，当前已设为仅用参考图模式";
      } else {
        loraStatusEl.textContent = "暂未安装补丁，当前使用参考图模式；导入 .safetensors 补丁后自动生效";
      }
    }
    if (loraDirEl) {
      loraDirEl.textContent = environment.loras_dir
        ? `增强包目录：${environment.loras_dir}`
        : "增强包目录：将自动创建于模型目录下的 loras 文件夹";
    }
    if (loraBadge) {
      loraBadge.classList.remove("ok", "warn");
      if (loraCount > 0 && curLoraMode === "auto" && environment.sdcpp_ready && curEngMode !== "qil") {
        loraBadge.textContent = `已就绪 ${loraCount}/${loraTotal}`;
        loraBadge.classList.add("ok");
      } else if (loraCount > 0 && curLoraMode === "off") {
        loraBadge.textContent = "已暂停";
      } else if (loraCount > 0) {
        loraBadge.textContent = `已导入 ${loraCount}/${loraTotal}`;
        loraBadge.classList.add("warn");
      } else {
        loraBadge.textContent = "未安装";
      }
    }
  }

  function syncLocalEngineModeVisibility(mode) {
    const m = _normalizeLocalEngineMode(mode || getSelectedLocalEngineMode());
    const qilRow = $("#local-qil-path-row");
    const sdGroup = $("#sdcpp-settings-group");
    if (qilRow) qilRow.hidden = m === "sdcpp";
    if (sdGroup) sdGroup.hidden = m === "qil";
    syncLocalLoraStatusUI(m);
  }

  function populateCloudProtocolSelect() {
    const sel = $("#cloud-protocol-select");
    if (!sel) return;
    const fallback = [
      { id: "auto", label: "自动识别（推荐）" },
      { id: "openai_edits", label: "OpenAI 图片编辑 (/images/edits)" },
      { id: "openai_generations", label: "OpenAI 图片生成 (/images/generations)" },
      { id: "openai_chat", label: "对话接口出图 (/chat/completions)" },
      { id: "gemini_native", label: "Google Gemini 原生" },
      { id: "dashscope_image", label: "阿里云百炼生图" },
      { id: "bfl_flux", label: "BFL Flux" },
      { id: "fal_queue", label: "Fal.ai 异步队列" },
      { id: "comfyui", label: "ComfyUI 本机或局域网" },
      { id: "pollinations", label: "Pollinations 免费接口" },
    ];
    const items = (imageModelsCatalog?.protocols && imageModelsCatalog.protocols.length)
      ? imageModelsCatalog.protocols
      : fallback;
    const prevVal = sel.value;
    sel.textContent = "";
    items.forEach((p) => {
      if (!p || !p.id) return;
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.label || p.id;
      sel.appendChild(opt);
    });
    _setSelectValueSafe(sel, prevVal || serverSettings.cloud_protocol || "auto", "auto");
  }

  const _endpointPreviewTimers = { image: null, video: null };
  const _endpointPreviewAborts = { image: null, video: null };
  const _endpointPreviewSeqs = { image: 0, video: 0 };
  const _endpointPreviewCache = { image: "", video: "" };
  const _keyManagerMeta = { image: [], video: [] };
  let _keySlotUidSeq = 1;
  let _recoveryLoadSeq = 0;
  let _trashLoadSeq = 0;

  function cancelEndpointPreviews(mode = "all") {
    const modes = mode === "all" ? ["image", "video"] : [mode];
    modes.forEach((m) => {
      clearTimeout(_endpointPreviewTimers[m]);
      _endpointPreviewTimers[m] = null;
      _endpointPreviewSeqs[m] += 1;
      if (_endpointPreviewAborts[m]) {
        try { _endpointPreviewAborts[m].abort(); } catch (_) {}
        _endpointPreviewAborts[m] = null;
      }
    });
  }

  function clearKeyManagerMeta(mode = "all") {
    const modes = mode === "all" ? ["image", "video"] : [mode];
    modes.forEach((m) => {
      if (Array.isArray(_keyManagerMeta[m])) {
        _keyManagerMeta[m].forEach((slot) => {
          if (slot && typeof slot === "object") slot.raw = "";
        });
        _keyManagerMeta[m].length = 0;
      }
      const isVid = m === "video";
      const panel = $(isVid ? "#video-key-manager-panel" : "#cloud-key-manager-panel");
      const trigBtn = $(isVid ? "#video-key-manager-btn" : "#cloud-key-manager-btn");
      if (panel) {
        panel.querySelectorAll("input").forEach((inp) => { inp.value = ""; });
        panel.textContent = "";
        panel.hidden = true;
      }
      if (trigBtn) trigBtn.setAttribute("aria-expanded", "false");
    });
  }

  function _hashKeyMarker(raw) {
    const s = String(raw || "");
    if (!s) return "empty";
    let h = 2166136261;
    for (let i = 0; i < s.length; i++) {
      h ^= s.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return `len${s.length}_${(h >>> 0).toString(16)}`;
  }

  function _parseCustomHeadersText(rawText) {
    const txt = String(rawText || "").trim();
    if (!txt) return {};
    if (txt.startsWith("{")) {
      try {
        const obj = JSON.parse(txt);
        if (obj && typeof obj === "object" && !Array.isArray(obj)) {
          const out = {};
          for (const [k, v] of Object.entries(obj)) {
            if (String(k).trim()) out[String(k).trim()] = String(v ?? "").trim();
          }
          return out;
        }
      } catch (_) {
        return {};
      }
    }
    const out = {};
    txt.split(/\r?\n/).forEach((line) => {
      const idx = line.indexOf(":");
      if (idx > 0) {
        const k = line.slice(0, idx).trim();
        const v = line.slice(idx + 1).trim();
        if (k) out[k] = v;
      }
    });
    return out;
  }

  function _canonicalHeadersJson(objOrRaw) {
    if (objOrRaw === null || objOrRaw === undefined) return "{}";
    let obj = objOrRaw;
    if (typeof objOrRaw === "string") {
      const txt = objOrRaw.trim();
      if (!txt) return "{}";
      if (!txt.startsWith("{")) return `__INVALID__:${txt}`;
      try {
        obj = JSON.parse(txt);
      } catch (_) {
        return `__INVALID__:${txt}`;
      }
    }
    if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
      return typeof objOrRaw === "string" ? `__INVALID__:${objOrRaw.trim()}` : "{}";
    }
    const invalidToken = () => (typeof objOrRaw === "string" ? `__INVALID__:${objOrRaw.trim()}` : `__INVALID__:${JSON.stringify(obj)}`);
    const sorted = {};
    const keys = Object.keys(obj).map((k) => [k, String(k).trim()]).filter(([, tk]) => tk);
    keys.sort((a, b) => a[1].localeCompare(b[1]));
    for (const [origK, tk] of keys) {
      const v = obj[origK];
      if (v === null || v === undefined) continue;
      if (typeof v === "object") return invalidToken();
      const sv = String(v);
      if (/[\r\n:\s]/.test(tk) || /[\r\n]/.test(sv)) return invalidToken();
      sorted[tk] = sv;
    }
    return JSON.stringify(sorted);
  }

  function _formatCustomHeadersForInput(headersObj) {
    if (!headersObj || typeof headersObj !== "object" || Array.isArray(headersObj)) return "";
    const sorted = {};
    Object.keys(headersObj)
      .filter((k) => String(k).trim())
      .sort()
      .forEach((k) => {
        sorted[String(k).trim()] = String(headersObj[k] ?? "");
      });
    if (!Object.keys(sorted).length) return "";
    return JSON.stringify(sorted, null, 2);
  }

  function _resolvePreviewCloudProto(rawUrl, modelVal, protoSelVal) {
    if (protoSelVal && protoSelVal !== "auto") return protoSelVal;
    const baseClean = String(rawUrl || "").trim().replace(/#$/, "");
    const lowM = String(modelVal || "").trim().toLowerCase();
    let parseTarget = baseClean.toLowerCase();
    if (parseTarget && !parseTarget.includes("://")) {
      const firstSeg = parseTarget.split("/", 1)[0];
      if (firstSeg.includes(".") || firstSeg.includes(":") || firstSeg === "localhost") {
        parseTarget = `https://${parseTarget}`;
      }
    }
    let host = "";
    let path = "";
    let port = "";
    try {
      const u = new URL(parseTarget);
      host = (u.hostname || "").toLowerCase();
      path = (u.pathname || "").toLowerCase();
      port = u.port || "";
    } catch {
      return "openai_edits";
    }
    const hasV1Seg = /\/v1(?=\/|$)/.test(path);
    const hasV1BetaSeg = /\/v1beta(?=\/|$)/.test(path);
    const isGeminiImageModel = lowM.includes("nano-banana") || (lowM.includes("gemini") && lowM.includes("image"));

    if (path.includes("/compatible-mode")) {
      return /edit|image-1|gpt-image/.test(lowM) ? "openai_edits" : "openai_generations";
    }
    if (host === "openrouter.ai" || host.endsWith(".openrouter.ai") || path.replace(/\/+$/, "").endsWith("/chat/completions")) {
      return "openai_chat";
    }
    if (host === "bfl.ai" || host.endsWith(".bfl.ai")) return "bfl_flux";
    if (host === "fal.run" || host.endsWith(".fal.run") || host === "fal.ai" || host.endsWith(".fal.ai")) return "fal_queue";
    if (host === "pollinations.ai" || host.endsWith(".pollinations.ai")) return "pollinations";
    if (port === "8188" || path.replace(/\/+$/, "").endsWith("/prompt")) return "comfyui";
    if (
      host === "dashscope.aliyuncs.com" ||
      host === "dashscope-intl.aliyuncs.com" ||
      host === "maas.qianwenaiapi.com" ||
      host.endsWith(".maas.aliyuncs.com")
    ) {
      return "dashscope_image";
    }
    if (host === "siliconflow.cn" || host === "siliconflow.com" || host.endsWith(".siliconflow.cn") || host.endsWith(".siliconflow.com")) {
      return "openai_generations";
    }
    if (host.startsWith("ark.") || host === "volces.com" || host.endsWith(".volces.com") || host === "bytepluses.com" || host.endsWith(".bytepluses.com")) {
      return "openai_generations";
    }
    if (host === "open.bigmodel.cn") return "openai_generations";
    if (host === "generativelanguage.googleapis.com") {
      if (path.includes("/openai")) return isGeminiImageModel ? "openai_chat" : "openai_generations";
      if (lowM.includes("imagen")) return "openai_generations";
      return "gemini_native";
    }
    if (hasV1BetaSeg && !path.includes("/openai")) return "gemini_native";
    if (path.replace(/\/+$/, "").endsWith("/images/generations")) return "openai_generations";
    if (path.replace(/\/+$/, "").endsWith("/images/edits")) return "openai_edits";
    if (
      lowM.includes("flux-kontext") &&
      !hasV1Seg &&
      !host.includes("fal") &&
      !host.includes("openai") &&
      !host.includes("siliconflow") &&
      !host.includes("openrouter") &&
      !host.includes("aihubmix")
    ) {
      return "bfl_flux";
    }
    if (isGeminiImageModel) return hasV1Seg ? "openai_chat" : "gemini_native";
    if (/seedream|kolors|imagen|dall-e-3|cogview|flux-kontext|wanx/.test(lowM)) return "openai_generations";
    if (/dall-e-2|gpt-image|qwen-image/.test(lowM)) return "openai_edits";
    return "openai_edits";
  }

  function _localJoinEndpointPreview(baseRaw, suffix, { exactUrl = false, protocol = "" } = {}) {
    const trimmed = String(baseRaw || "").trim();
    if (!trimmed) return "";
    const hashExact = trimmed.endsWith("#");
    const isExact = Boolean(exactUrl) || hashExact;
    const clean = trimmed.replace(/#+$/, "").replace(/\/+$/, "");
    if (!clean || isExact) return clean;
    const suf = suffix ? (suffix.startsWith("/") ? suffix : `/${suffix}`) : "";
    if (!suf) return clean;
    try {
      const u = new URL(clean);
      let bp = u.pathname.replace(/\/{2,}/g, "/").replace(/\/+$/, "");
      const lowBase = bp.toLowerCase();
      const lowSuf = suf.toLowerCase();
      const protoLow = String(protocol || "").toLowerCase();
      const isOpenAiTarget = ["/v1/chat/completions", "/v1/images/generations", "/v1/images/edits"].includes(lowSuf) ||
        ["openai_chat", "openai_generations", "openai_edits"].includes(protoLow);
      if (u.hostname.toLowerCase() === "generativelanguage.googleapis.com" && /\/v1beta$/.test(lowBase) && !lowBase.includes("/openai") && isOpenAiTarget) {
        bp = `${bp}/openai`;
      }
      const nextLow = bp.toLowerCase();
      const verMatch = suf.match(/^((?:\/api)?\/v\d+(?:(?:alpha|beta)\d*)?)(\/.*)$/i);
      if (nextLow.endsWith(lowSuf)) {
        u.pathname = bp;
      } else if (verMatch) {
        const verPrefix = verMatch[1];
        const restSuf = verMatch[2];
        const lowVer = verPrefix.toLowerCase();
        if (nextLow.endsWith(lowVer)) {
          u.pathname = `${bp}${restSuf}`;
        } else if ((lowVer === "/v1beta" || lowVer === "/api/v1") && /\/v1$/.test(nextLow)) {
          u.pathname = `${bp.slice(0, -3)}${suf}`;
        } else if (lowVer === "/v1" && /\/v\d+(?:(?:alpha|beta)\d*)?(?=\/|$)/i.test(nextLow)) {
          u.pathname = `${bp}${restSuf}`;
        } else if (/^\/v\d+(?:(?:alpha|beta)\d*)?$/i.test(lowVer) && /\/v\d+(?:(?:alpha|beta)\d*)?$/i.test(nextLow)) {
          u.pathname = `${bp}${restSuf}`;
        } else {
          u.pathname = `${bp}${suf}`;
        }
      } else {
        u.pathname = `${bp}${suf}`;
      }
      u.pathname = u.pathname.replace(/\/{2,}/g, "/");
      return u.toString().replace(/%7Bprompt%7D/gi, "{prompt}");
    } catch {
      return `${clean}${suf}`;
    }
  }

  function _updateSchemeWarn(warnElId, rawUrl) {
    const el = document.getElementById(warnElId);
    if (!el) return;
    const trimmed = String(rawUrl || "").trim();
    if (trimmed && !/^https?:\/\//i.test(trimmed)) {
      el.textContent = "提醒：接口地址缺少 http:// 或 https:// 协议头，建议补全完整地址（如 https://api.openai.com/v1）";
      el.hidden = false;
    } else {
      el.hidden = true;
      el.textContent = "";
    }
  }

  function _getSettingsVideoModelVal() {
    const sel = $("#video-model-select");
    const custom = $("#video-custom-model-input");
    return sel?.value === "__custom__" ? (custom?.value || "").trim() : (sel?.value || "").trim();
  }

  function _getEndpointSuffixLocal(mode, { protocol = "auto", provider = "", dialect = "auto", model = "" } = {}) {
    const safeModel = String(model || "").trim().replace(/^\/+|\/+$/g, "");
    if (mode === "video") {
      const dLow = String(dialect || "auto").toLowerCase();
      if (dLow && dLow !== "auto") {
        if (dLow === "kling_video") return "/v1/videos/image2video";
        if (dLow === "gemini_veo") return `/v1beta/models/${safeModel || "veo-2.0-generate-001"}:predictLongRunning`;
        const dMap = { openai_videos: "/v1/videos", newapi_video: "/v1/video/generations", chat_video: "/v1/chat/completions", duomi_video: "/v1/videos", grsai_video: "/v1/videos", suchuang_video: "/v1/videos" };
        if (dMap[dLow]) return dMap[dLow];
      }
      const pLow = String(provider || "").toLowerCase();
      if (pLow === "minimax_video" && /^(minimax-hailuo|i2v-01|t2v-01|s2v-01)/i.test(safeModel)) return "/v1/video_generation";
      const pMap = { dashscope_wan: "/api/v1/services/aigc/video-generation/video-synthesis", minimax_video: "/v2/video_generation", volc_seedance: "/api/v3/contents/generations/tasks", openai_video: "/v1/videos" };
      return pMap[pLow] || "/v1/videos";
    }
    const prLow = String(protocol || "auto").toLowerCase();
    if (prLow === "gemini_native") return `/v1beta/models/${safeModel || "gemini-2.5-flash-image"}:generateContent`;
    if (prLow === "bfl_flux") return `/v1/${safeModel || "flux-pro-1.1"}`;
    if (prLow === "fal_queue") return `/${safeModel || "fal-ai/flux/dev"}`;
    if (prLow === "dashscope_image") {
      return /qwen-image|wan2\.6-image|edit/i.test(safeModel)
        ? "/api/v1/services/aigc/multimodal-generation/generation"
        : "/api/v1/services/aigc/text2image/image-synthesis";
    }
    if (prLow === "pollinations") return "/image/{prompt}";
    const iMap = { openai_generations: "/v1/images/generations", openai_edits: "/v1/images/edits", openai_chat: "/v1/chat/completions", comfyui: "/prompt" };
    return iMap[prLow] || "/v1/images/edits";
  }

  function syncEndpointPreview(mode = "image") {
    const isVideo = mode === "video";
    const previewEl = $(isVideo ? "#video-endpoint-preview" : "#cloud-endpoint-preview");
    const urlInput = $(isVideo ? "#video-url-input" : "#cloud-url-input");
    const warnId = isVideo ? "video-url-scheme-warn" : "cloud-url-scheme-warn";
    if (!urlInput) return;
    const raw = (urlInput.value || "").trim();
    _updateSchemeWarn(warnId, raw);
    if (!previewEl) return;
    if (!raw) {
      cancelEndpointPreviews(mode);
      _endpointPreviewCache[mode] = "";
      previewEl.hidden = true;
      previewEl.textContent = "";
      return;
    }

    const exactSw = $(isVideo ? "#video-exact-url-switch" : "#cloud-exact-url-switch");
    const isExact = Boolean(exactSw?.checked) || raw.endsWith("#");
    const modelVal = isVideo
      ? (_getSettingsVideoModelVal() || "")
      : (($("#cloud-model-input")?.value || "gpt-image-1").trim() || "gpt-image-1");
    const providerVal = isVideo ? ($("#video-provider-select")?.value || "dashscope_wan") : "";
    const dialectVal = isVideo ? ($("#video-dialect-select")?.value || "auto") : "";
    const rawProto = isVideo ? dialectVal : ($("#cloud-protocol-select")?.value || "auto");
    const effProto = isVideo ? dialectVal : _resolvePreviewCloudProto(raw, modelVal, rawProto);

    // Suppress static preview for protocols whose final route depends dynamically on runtime workflow (CS-UX-16)
    if (!isVideo && !isExact && effProto === "comfyui") {
      cancelEndpointPreviews(mode);
      const comfyBase = raw.replace(/#+$/, "").replace(/\/+$/, "");
      const comfyUrl = /\/prompt$/i.test(comfyBase) ? comfyBase : `${comfyBase}/prompt`;
      _endpointPreviewCache[mode] = comfyUrl;
      previewEl.textContent = `实际请求预览：${comfyUrl}（ComfyUI 将按本地工作流动态提交）`;
      previewEl.hidden = false;
      return;
    }

    const suffix = _getEndpointSuffixLocal(mode, { protocol: effProto, provider: providerVal, dialect: dialectVal, model: modelVal });
    const localUrl = _localJoinEndpointPreview(raw, suffix, { exactUrl: isExact, protocol: effProto });
    _endpointPreviewCache[mode] = localUrl;
    const extraNote = (!isVideo && effProto === "pollinations")
      ? "（实际会附带 width/height/seed/model/nologo 参数）"
      : "";
    previewEl.textContent = `实际请求预览：${localUrl}${extraNote}`;
    previewEl.hidden = false;

    // Debounced authoritative preview from backend POST /api/setup/preview-endpoint (UI-03)
    clearTimeout(_endpointPreviewTimers[mode]);
    if (_endpointPreviewAborts[mode]) {
      try { _endpointPreviewAborts[mode].abort(); } catch (_) {}
      _endpointPreviewAborts[mode] = null;
    }
    const mySeq = ++_endpointPreviewSeqs[mode];
    _endpointPreviewTimers[mode] = setTimeout(async () => {
      _endpointPreviewTimers[mode] = null;
      const ac = new AbortController();
      _endpointPreviewAborts[mode] = ac;
      try {
        const body = isVideo
          ? { mode: "video", base_url: raw, provider: providerVal, dialect: dialectVal, model: modelVal, exact_url: isExact }
          : { mode: "image", base_url: raw, protocol: effProto, model: modelVal, exact_url: isExact };
        const res = await apiJson("/api/setup/preview-endpoint", {
          method: "POST",
          body: JSON.stringify(body),
          signal: ac.signal,
          timeoutMs: 8000,
        });
        if (ac.signal.aborted || mySeq !== _endpointPreviewSeqs[mode] || !res?.url) return;
        const shownUrl = String(res.url).replace(/%7Bprompt%7D/gi, "{prompt}");
        _endpointPreviewCache[mode] = shownUrl;
        previewEl.textContent = `实际请求预览：${shownUrl}${extraNote}`;
        previewEl.hidden = false;
      } catch (_) {
        // Keep exact local mirror fallback silently if backend preview endpoint is busy
      } finally {
        if (_endpointPreviewAborts[mode] === ac) _endpointPreviewAborts[mode] = null;
      }
    }, 180);
  }

  function updateCloudEndpointPreview() {
    syncEndpointPreview("image");
  }

  async function copyEndpointPreview(mode = "image") {
    const isVideo = mode === "video";
    const url = _endpointPreviewCache[mode] || ($(isVideo ? "#video-url-input" : "#cloud-url-input")?.value || "").trim();
    if (!url) {
      showToast("当前没有可复制的接口地址");
      return;
    }
    try {
      await navigator.clipboard.writeText(url);
      showToast("已复制接口地址预览");
    } catch (_) {
      showToast("当前环境不支持自动复制，请手动选择复制");
    }
  }

  function resetEndpointBaseUrl(mode = "image") {
    const isVideo = mode === "video";
    if (isVideo) {
      const provSel = $("#video-provider-select");
      const urlInput = $("#video-url-input");
      const exactSw = $("#video-exact-url-switch");
      const provider = getVideoProviderMeta(provSel?.value || "") || getDefaultVideoProviderMeta();
      if (urlInput && provider) urlInput.value = provider.default_api_base || "";
      if (exactSw) exactSw.checked = false;
      syncVideoRegionFromUrl();
      updateVideoDomainWarnBox($("#video-domain-warn"), provider?.id || "", _getSettingsVideoModelVal(), urlInput?.value || "");
    } else {
      const protoSel = $("#cloud-protocol-select");
      const urlInput = $("#cloud-url-input");
      const exactSw = $("#cloud-exact-url-switch");
      const pId = protoSel?.value || "auto";
      const protos = imageModelsCatalog?.protocols || [];
      const meta = protos.find((p) => p.id === pId);
      if (urlInput) urlInput.value = meta?.default_api_base || "https://api.openai.com/v1";
      if (exactSw) exactSw.checked = false;
    }
    syncEndpointPreview(mode);
    invalidateCloudTestResult(mode);
    showToast("已恢复预设默认地址");
  }

  function computeCloudConfigSignature(mode = "image") {
    const isVideo = mode === "video";
    if (isVideo) {
      return JSON.stringify({
        m: "video",
        provider: $("#video-provider-select")?.value || "dashscope_wan",
        dialect: $("#video-dialect-select")?.value || "auto",
        base: ($("#video-url-input")?.value || "").trim(),
        model: _getSettingsVideoModelVal(),
        auth: $("#video-auth-mode-select")?.value || "auto",
        pool: $("#video-key-pool-mode-select")?.value || "client_rotate",
        backup: ($("#video-backup-url-input")?.value || "").trim(),
        exact: Boolean($("#video-exact-url-switch")?.checked),
        lan: Boolean($("#video-allow-private-relay-switch")?.checked ?? $("#allow-private-relay-switch")?.checked),
        headers: ($("#video-custom-headers-input")?.value || "").trim(),
        keySet: Boolean(serverSettings.video_api_key_set),
        key: _hashKeyMarker(($("#video-key-input")?.value || "").trim()),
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
      headers: ($("#cloud-custom-headers-input")?.value || "").trim(),
      keySet: Boolean(serverSettings.cloud_api_key_set),
      key: _hashKeyMarker(($("#cloud-key-input")?.value || "").trim()),
    });
  }

  function invalidateCloudTestResult(mode = "image") {
    const isVideo = mode === "video";
    const resBox = $(isVideo ? "#video-test-result" : "#cloud-test-result");
    const lastSig = isVideo ? state.lastVideoTestSig : state.lastCloudTestSig;
    const curSig = computeCloudConfigSignature(mode);
    if (lastSig && curSig !== lastSig) {
      if (isVideo) {
        state.lastVideoTestSig = "";
        state.lastVideoKeyResults = [];
      } else {
        state.lastCloudTestSig = "";
        state.lastCloudKeyResults = [];
      }
      if (resBox && !resBox.hidden) {
        resBox.className = "cloud-test-result";
        resBox.textContent = "配置已修改，请重新点击测试连通以核验新设置。";
      }
    }
  }

  function isSettingsDirty(scope = "all") {
    const checkLocal = scope === "all" || scope === "local";
    const checkCloud = scope === "all" || scope === "cloud";
    const checkVideo = scope === "all" || scope === "video";
    if (checkLocal) {
      if (getSelectedLocalEngineMode() !== _normalizeLocalEngineMode(serverSettings.local_backend_mode || "auto")) return true;
      if (getSelectedLocalLoraMode() !== _normalizeLocalLoraMode(serverSettings.local_lora_mode || "auto")) return true;
      if ($("#local-qil-path-input") && ($("#local-qil-path-input").value || "").trim() !== (serverSettings.saved_local_qil_path || "")) return true;
      if ($("#local-sdcpp-path-input") && ($("#local-sdcpp-path-input").value || "").trim() !== (serverSettings.saved_local_sdcpp_path || "")) return true;
      if ($("#local-sdcpp-models-dir-input") && ($("#local-sdcpp-models-dir-input").value || "").trim() !== (serverSettings.saved_local_sdcpp_models_dir || "")) return true;
      if ($("#local-sdcpp-vram-select") && ($("#local-sdcpp-vram-select").value || "auto") !== String(serverSettings.local_sdcpp_vram_gb || "auto")) return true;
    }
    if (checkCloud) {
      if ($("#cloud-url-input") && ($("#cloud-url-input").value || "").trim() !== (serverSettings.cloud_api_base || "")) return true;
      if ($("#cloud-model-input") && ($("#cloud-model-input").value || "").trim() !== (serverSettings.cloud_model || "gpt-image-1")) return true;
      if ($("#cloud-protocol-select") && ($("#cloud-protocol-select").value || "auto") !== (serverSettings.cloud_protocol || "auto")) return true;
      if ($("#cloud-auth-mode-select") && ($("#cloud-auth-mode-select").value || "auto") !== (serverSettings.cloud_auth_mode || "auto")) return true;
      if ($("#cloud-key-pool-mode-select") && ($("#cloud-key-pool-mode-select").value || "client_rotate") !== (serverSettings.cloud_key_pool_mode || "client_rotate")) return true;
      if ($("#cloud-backup-url-input") && ($("#cloud-backup-url-input").value || "").trim() !== (serverSettings.cloud_backup_base || "")) return true;
      if ($("#cloud-exact-url-switch") && Boolean($("#cloud-exact-url-switch").checked) !== Boolean(serverSettings.cloud_exact_url)) return true;
      if ($("#allow-private-relay-switch") && Boolean($("#allow-private-relay-switch").checked) !== Boolean(serverSettings.allow_private_cloud_relay)) return true;
      if ($("#cloud-key-input") && ($("#cloud-key-input").value || "").trim() !== "") return true;
      if ($("#cloud-custom-headers-input")) {
        const curH = _canonicalHeadersJson($("#cloud-custom-headers-input").value);
        const savedH = _canonicalHeadersJson(serverSettings.cloud_custom_headers || {});
        if (curH !== savedH) return true;
      }
    }
    if (checkVideo) {
      const rawSavedProvId = serverSettings.video_provider || "";
      const savedProvId = (rawSavedProvId && getVideoProviderMeta(rawSavedProvId))
        ? rawSavedProvId
        : (getDefaultVideoProviderMeta()?.id || $("#video-provider-select")?.value || "");
      if ($("#video-provider-select") && ($("#video-provider-select").value || "") !== savedProvId) return true;
      const savedProvMeta = getVideoProviderMeta(savedProvId);
      if ($("#video-url-input") && ($("#video-url-input").value || "").trim() !== (serverSettings.video_api_base || (savedProvMeta?.default_api_base || ""))) return true;
      const curVm = _getSettingsVideoModelVal();
      const baselineVm = serverSettings.video_model || savedProvMeta?.default_model || "";
      if ($("#video-model-select") && curVm !== baselineVm) return true;
      if ($("#video-dialect-select") && $("#video-provider-select")?.value === "openai_video" && ($("#video-dialect-select").value || "auto") !== (serverSettings.video_dialect || "auto")) return true;
      if ($("#video-auth-mode-select") && ($("#video-auth-mode-select").value || "auto") !== (serverSettings.video_auth_mode || "auto")) return true;
      if ($("#video-key-pool-mode-select") && ($("#video-key-pool-mode-select").value || "client_rotate") !== (serverSettings.video_key_pool_mode || "client_rotate")) return true;
      if ($("#video-backup-url-input") && ($("#video-backup-url-input").value || "").trim() !== (serverSettings.video_backup_base || "")) return true;
      if ($("#video-exact-url-switch") && Boolean($("#video-exact-url-switch").checked) !== Boolean(serverSettings.video_exact_url)) return true;
      if ($("#video-allow-private-relay-switch") && Boolean($("#video-allow-private-relay-switch").checked) !== Boolean(serverSettings.allow_private_cloud_relay)) return true;
      if ($("#video-key-input") && ($("#video-key-input").value || "").trim() !== "") return true;
      if ($("#ffmpeg-path-input") && ($("#ffmpeg-path-input").value || "").trim() !== (serverSettings.saved_ffmpeg_path || "")) return true;
      if ($("#video-custom-headers-input")) {
        const curH = _canonicalHeadersJson($("#video-custom-headers-input").value);
        const savedH = _canonicalHeadersJson(serverSettings.video_custom_headers || {});
        if (curH !== savedH) return true;
      }
    }
    return false;
  }

  function confirmDiscardUnsavedSettings() {
    if (!isSettingsDirty("all")) return true;
    return window.confirm("设置中有尚未保存的修改，确定放弃修改并关闭吗？");
  }

  function _parseCustomHeadersStrict(rawText, label = "自定义请求头") {
    const raw = String(rawText ?? "").trim();
    if (!raw) return { ok: true, value: {} };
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
      if (!key || v === null || v === undefined) continue;
      if (/[\r\n:\s]/.test(key)) {
        return { ok: false, error: `${label}中的键名不能包含空格、冒号或换行` };
      }
      if (typeof v === "object") {
        return { ok: false, error: `${label}中的值必须是文字或数字` };
      }
      const strVal = String(v);
      if (/[\r\n]/.test(strVal)) {
        return { ok: false, error: `${label}中的值不能包含换行符` };
      }
      clean[key] = strVal;
    }
    return { ok: true, value: clean };
  }

  function applyServerSettingsToUI(freshSettings, { broadcast = false } = {}) {
    if (!freshSettings || typeof freshSettings !== "object") return;
    serverSettings = freshSettings;
    if (freshSettings.color_scheme && typeof applyScheme === "function") {
      applyScheme(freshSettings.color_scheme, false, { broadcast });
    }
    if (freshSettings.layout && typeof setStudioLayout === "function") {
      setStudioLayout(freshSettings.layout, false);
    }
    if (freshSettings.channel && (freshSettings.channel === "local_qwen" || freshSettings.channel === "cloud_ref")) {
      state.channel = freshSettings.channel;
    }
    if (freshSettings.quality === "turbo" || freshSettings.quality === "base") {
      state.speed = freshSettings.quality;
    }
    if (freshSettings.submit_key === "enter" || freshSettings.submit_key === "ctrl-enter") {
      state.submitKey = freshSettings.submit_key;
    }
    if (typeof freshSettings.auto_yield_light === "boolean") {
      state.autoYieldLight = freshSettings.auto_yield_light;
    }
    if ($("#setting-keep-versions")) {
      $("#setting-keep-versions").checked = freshSettings.keep_versions !== false;
    }
    if ($("#setting-prevent-sleep")) {
      $("#setting-prevent-sleep").checked = freshSettings.prevent_sleep !== false;
    }
    if ($("#setting-update-check")) {
      $("#setting-update-check").checked = freshSettings.update_check_enabled !== false;
    }
    if ($("#setting-auto-yield-light")) {
      $("#setting-auto-yield-light").checked = state.autoYieldLight;
    }
    $$("#setting-submit-key-seg .mini-seg-btn").forEach((x) => {
      x.classList.toggle("active", x.dataset.submitKey === state.submitKey);
    });
    const qMode = freshSettings.queue_mode || "queue";
    $$("#setting-queue-seg .mini-seg-btn").forEach((x) => {
      x.classList.toggle("active", x.dataset.queueMode === qMode);
    });
    if (typeof syncChannelUI === "function") syncChannelUI();
    if (typeof syncStudioUI === "function") syncStudioUI();
  }

  let _cloudModelFetchAbort = null;
  let _cloudModelFetchSeq = 0;
  let _cloudModelFetchBtn = null;

  function abortCloudModelFetch() {
    _cloudModelFetchSeq += 1;
    if (_cloudModelFetchAbort) {
      try { _cloudModelFetchAbort.abort(); } catch (_) {}
      _cloudModelFetchAbort = null;
    }
    if (_cloudModelFetchBtn) {
      _cloudModelFetchBtn.disabled = false;
      _cloudModelFetchBtn = null;
    }
  }

  async function fetchCloudModelList(mode = "image") {
    const isVideo = mode === "video";
    const btn = $(isVideo ? "#fetch-video-models-btn" : "#fetch-cloud-models-btn");
    const resBox = $(isVideo ? "#video-test-result" : "#cloud-test-result");
    const baseVal = ($(isVideo ? "#video-url-input" : "#cloud-url-input")?.value || "").trim();
    const keyVal = ($(isVideo ? "#video-key-input" : "#cloud-key-input")?.value || "").trim();
    if (!baseVal) {
      showToast("请先填写接口地址后再拉取模型列表");
      $(isVideo ? "#video-url-input" : "#cloud-url-input")?.focus();
      return;
    }
    const hdrInput = $(isVideo ? "#video-custom-headers-input" : "#cloud-custom-headers-input");
    const hdrLabel = isVideo ? "视频自定义请求头" : "生图自定义请求头";
    const parsedHeaders = _parseCustomHeadersStrict(hdrInput?.value || "", hdrLabel);
    if (!parsedHeaders.ok) {
      if (resBox) { resBox.hidden = false; resBox.className = "cloud-test-result err"; resBox.textContent = parsedHeaders.error; }
      showToast(parsedHeaders.error);
      hdrInput?.focus();
      return;
    }
    abortCloudModelFetch();
    const mySeq = _cloudModelFetchSeq;
    const ac = new AbortController();
    _cloudModelFetchAbort = ac;
    _cloudModelFetchBtn = btn || null;
    if (btn) btn.disabled = true;
    try {
      const payload = {
        mode: isVideo ? "video" : "image",
        api_base: baseVal,
        api_key: keyVal,
        protocol: isVideo ? "auto" : ($("#cloud-protocol-select")?.value || "auto"),
        auth_mode: $(isVideo ? "#video-auth-mode-select" : "#cloud-auth-mode-select")?.value || "auto",
        key_pool_mode: $(isVideo ? "#video-key-pool-mode-select" : "#cloud-key-pool-mode-select")?.value || "client_rotate",
        exact_url: Boolean($(isVideo ? "#video-exact-url-switch" : "#cloud-exact-url-switch")?.checked) || baseVal.endsWith("#"),
        allow_private_cloud_relay: Boolean($(isVideo ? "#video-allow-private-relay-switch" : "#allow-private-relay-switch")?.checked),
        custom_headers: parsedHeaders.value,
      };
      const res = await apiJson("/api/setup/list-models", {
        method: "POST",
        body: JSON.stringify(payload),
        timeoutMs: 25000,
        signal: ac.signal,
      });
      if (ac.signal.aborted || mySeq !== _cloudModelFetchSeq) return;
      if (!res || !res.ok) {
        const msg = res?.message || "拉取模型列表失败";
        if (resBox) { resBox.hidden = false; resBox.className = "cloud-test-result err"; resBox.textContent = msg; }
        showToast(msg);
        return;
      }
      if (!res.supported) {
        const msg = res.message || "当前协议不提供免扣费模型列表接口，请手动填写模型名";
        if (resBox) { resBox.hidden = false; resBox.className = "cloud-test-result"; resBox.textContent = msg; }
        showToast(msg);
        return;
      }
      const models = Array.isArray(res.models) ? res.models : [];
      if (isVideo) state.lastFetchedVideoModels = models;
      else state.lastFetchedCloudModels = models;

      const b = res.model_buckets && typeof res.model_buckets === "object" ? res.model_buckets : {};
      const imgCount = Array.isArray(b.image) ? b.image.length : (Number(b.image) || 0);
      const vidCount = Array.isArray(b.video) ? b.video.length : (Number(b.video) || 0);
      const chatCount = Array.isArray(b.chat) ? b.chat.length : (Number(b.chat) || 0);
      const dl = $(isVideo ? "#video-models-datalist" : "#cloud-models-datalist");
      if (dl) {
        dl.textContent = "";
        const targetBucket = isVideo ? "video" : "image";
        const bucketSet = new Set(Array.isArray(b[targetBucket]) ? b[targetBucket].map((x) => String(x || "").trim()) : []);
        const modelIdOf = (m) => (typeof m === "string" ? m : String(m?.id || m?.name || "")).trim();
        const isInBucket = (m) => {
          const mid = modelIdOf(m);
          return bucketSet.size > 0 ? bucketSet.has(mid) : ((m?.bucket || m?.type) === targetBucket);
        };
        const ordered = [
          ...models.filter((m) => isInBucket(m)),
          ...models.filter((m) => !isInBucket(m)),
        ];
        const seenIds = new Set();
        ordered.forEach((m) => {
          const mid = modelIdOf(m);
          if (!mid || seenIds.has(mid)) return;
          seenIds.add(mid);
          const opt = document.createElement("option");
          opt.value = mid;
          dl.appendChild(opt);
        });
      }
      const bucketNote = `（生图 ${imgCount} / 视频 ${vidCount} / 对话 ${chatCount}）`;
      const zeroNote = res.zero_charge_notice ? ` · ${res.zero_charge_notice}` : " · 仅只读查询，不会触发付费生成";
      const okMsg = `已获取 ${res.model_count ?? models.length} 个模型${bucketNote}${zeroNote}`;
      if (resBox) { resBox.hidden = false; resBox.className = "cloud-test-result ok"; resBox.textContent = okMsg; }
      showToast(`已拉取 ${res.model_count ?? models.length} 个模型，点击模型框可下拉选择`);
    } catch (err) {
      if (ac.signal.aborted || mySeq !== _cloudModelFetchSeq || err?.name === "AbortError") {
        return;
      }
      if (resBox) { resBox.hidden = false; resBox.className = "cloud-test-result err"; resBox.textContent = err.message; }
      showToast(err.message);
    } finally {
      if (_cloudModelFetchAbort === ac) {
        _cloudModelFetchAbort = null;
        _cloudModelFetchBtn = null;
        if (btn) btn.disabled = false;
      }
    }
  }

  function _maskKeyPreview(rawKey) {
    const s = String(rawKey || "").trim();
    if (!s) return "(空)";
    if (s.length <= 8) return `${s.slice(0, 2)}****`;
    return `${s.slice(0, 4)}…${s.slice(-4)}`;
  }

  function _splitRawKeyInput(raw) {
    return String(raw || "")
      .split(/[,，;\n\r]+/)
      .map((s) => s.trim())
      .filter(Boolean);
  }

  function renderKeyManagerPanel(mode = "image") {
    const isVideo = mode === "video";
    const panel = $(isVideo ? "#video-key-manager-panel" : "#cloud-key-manager-panel");
    const keyInput = $(isVideo ? "#video-key-input" : "#cloud-key-input");
    if (!panel || !keyInput) return;

    const slots = _keyManagerMeta[mode];
    const rawProbes = isVideo ? state.lastVideoKeyResults : state.lastCloudKeyResults;
    const probeResults = Array.isArray(rawProbes) ? rawProbes : [];
    const activeKeys = _splitRawKeyInput(keyInput.value);

    // Reconcile slot list in place against activeKeys so duplicates keep exact row order
    // and unchecked rows stay at their original position until removed, saved, or closed.
    const remaining = activeKeys.map((raw, i) => ({ raw, i, used: false }));
    const nextSlots = [];
    slots.forEach((slot) => {
      if (!slot || typeof slot.raw !== "string") return;
      if (slot.enabled === false) {
        nextSlots.push(slot);
        return;
      }
      const match = remaining.find((item) => !item.used && item.raw === slot.raw);
      if (match) {
        match.used = true;
        nextSlots.push(slot);
      }
    });
    remaining.forEach((item) => {
      if (!item.used) {
        nextSlots.push({ uid: _keySlotUidSeq++, raw: item.raw, enabled: true, note: "" });
      }
    });
    slots.length = 0;
    nextSlots.forEach((s) => slots.push(s));

    const seen = new Set();
    let activeCursor = 0;
    const rows = slots.map((slot, idx) => {
      const isDup = seen.has(slot.raw);
      seen.add(slot.raw);
      const activeIdx = slot.enabled !== false ? activeCursor++ : -1;
      const probe = activeIdx >= 0 ? (probeResults[activeIdx] || null) : null;
      return {
        raw: slot.raw,
        uid: slot.uid,
        idx,
        activeIdx,
        isDup,
        enabled: slot.enabled !== false,
        note: slot.note || "",
        probe,
      };
    });

    panel.textContent = "";
    const head = document.createElement("div");
    head.className = "key-manager-head";
    head.style.cssText = "display:flex;align-items:center;justify-content:space-between;gap:8px;margin-block-end:8px;";
    const title = document.createElement("strong");
    const enabledCount = activeCursor;
    title.textContent = enabledCount === rows.length
      ? `多密钥管理（当前待保存 ${rows.length} 把）`
      : `多密钥管理（已启用 ${enabledCount} / 共 ${rows.length} 把）`;
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "mini-action-btn";
    closeBtn.textContent = "收起";
    closeBtn.addEventListener("click", () => {
      panel.hidden = true;
      const trigBtn = $(isVideo ? "#video-key-manager-btn" : "#cloud-key-manager-btn");
      if (trigBtn) trigBtn.setAttribute("aria-expanded", "false");
    });
    head.append(title, closeBtn);
    panel.appendChild(head);

    if (rows.length === 0 && probeResults.length > 0) {
      const hint = document.createElement("div");
      hint.style.cssText = "font-size:12px;color:var(--text-muted);margin-block-end:6px;";
      hint.textContent = "以下为已保存密钥池的最近测活结果：";
      panel.appendChild(hint);
      probeResults.forEach((pr, idx) => {
        const line = document.createElement("div");
        line.style.cssText = "display:flex;align-items:center;gap:8px;padding:4px 0;font-size:12px;";
        const pill = document.createElement("span");
        pill.className = `status-pill ${pr.ok ? "ok" : "warn"}`;
        pill.textContent = pr.ok ? "可用" : "异常";
        const keySpan = document.createElement("span");
        keySpan.textContent = `#${idx + 1} ${String(pr.key_masked || pr.masked || "密钥")}`;
        const detailSpan = document.createElement("span");
        detailSpan.style.color = "var(--text-muted)";
        detailSpan.textContent = `${pr.latency_ms ? `${pr.latency_ms}ms ` : ""}${String(pr.message || pr.error || "")}`.trim();
        line.append(pill, keySpan, detailSpan);
        panel.appendChild(line);
      });
    } else if (rows.length === 0) {
      const empty = document.createElement("div");
      empty.style.cssText = "font-size:12px;color:var(--text-muted);margin-block-end:6px;";
      empty.textContent = "当前输入框暂无新密钥；可在下方逐把添加，或直接在主密码框粘贴（支持逗号/换行分隔）。";
      panel.appendChild(empty);
    }

    const syncBackFromSlots = () => {
      const nextList = slots.filter((s) => s.enabled !== false).map((s) => s.raw);
      keyInput.value = nextList.join(", ");
      invalidateCloudTestResult(mode);
      renderKeyManagerPanel(mode);
    };

    rows.forEach((r) => {
      const rowEl = document.createElement("div");
      rowEl.className = "key-manager-row";
      rowEl.style.cssText = "display:grid;grid-template-columns:auto 1fr 110px auto auto;gap:6px;align-items:center;margin-block-end:6px;";
      const enCb = document.createElement("input");
      enCb.type = "checkbox";
      enCb.checked = r.enabled;
      enCb.title = "启用或暂存（取消勾选会移出待保存池）";
      enCb.setAttribute("aria-label", `启用密钥 #${r.idx + 1}`);
      enCb.addEventListener("change", () => {
        const nextEnabled = enCb.checked;
        if (slots[r.idx]) slots[r.idx].enabled = nextEnabled;
        const nextList = slots.filter((s) => s.enabled !== false).map((s) => s.raw);
        keyInput.value = nextList.join(", ");
        invalidateCloudTestResult(mode);
        if (!nextEnabled) showToast(`已停用 #${r.idx + 1} ${_maskKeyPreview(r.raw)}（保存时不会下发，可随时勾选恢复原位）`);
        renderKeyManagerPanel(mode);
      });

      const codeSpan = document.createElement("span");
      codeSpan.style.cssText = "font-size:12px;font-family:monospace;";
      codeSpan.textContent = `#${r.idx + 1} ${_maskKeyPreview(r.raw)}${r.isDup ? "（重复）" : ""}`;

      const noteIn = document.createElement("input");
      noteIn.type = "text";
      noteIn.className = "popover-input";
      noteIn.placeholder = "备注";
      noteIn.value = r.note;
      noteIn.addEventListener("input", () => {
        if (slots[r.idx]) slots[r.idx].note = noteIn.value;
      });

      const stBadge = document.createElement("span");
      stBadge.className = `status-pill${r.probe ? (r.probe.ok ? " ok" : " warn") : ""}`;
      if (!r.enabled) {
        stBadge.textContent = "已停用";
      } else if (r.probe) {
        stBadge.textContent = r.probe.ok ? `正常${r.probe.latency_ms ? ` ${r.probe.latency_ms}ms` : ""}` : "异常";
        if (r.probe.message || r.probe.error) stBadge.title = r.probe.message || r.probe.error;
      } else {
        stBadge.textContent = "未测";
      }

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "icon-btn icon-btn-sm";
      delBtn.title = "移除此密钥";
      delBtn.setAttribute("aria-label", `移除密钥 #${r.idx + 1}`);
      delBtn.innerHTML = '<i class="ph ph-trash" aria-hidden="true"></i>';
      delBtn.addEventListener("click", () => {
        slots.splice(r.idx, 1);
        syncBackFromSlots();
      });

      rowEl.append(enCb, codeSpan, noteIn, stBadge, delBtn);
      panel.appendChild(rowEl);
    });

    const addBar = document.createElement("div");
    addBar.style.cssText = "display:flex;gap:6px;margin-block-start:8px;";
    const addIn = document.createElement("input");
    addIn.type = "password";
    addIn.className = "popover-input";
    addIn.placeholder = "粘贴一把新密钥…";
    addIn.autocomplete = "off";
    addIn.spellcheck = false;
    addIn.style.flex = "1";
    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.className = "pill-btn";
    addBtn.textContent = "添加";
    addBtn.addEventListener("click", () => {
      const tokens = _splitRawKeyInput(addIn.value);
      if (!tokens.length) return;
      const existingByRaw = new Map(slots.map((s) => [s.raw, s]));
      let added = 0;
      let hasDisabledDup = false;
      tokens.forEach((tok) => {
        const hit = existingByRaw.get(tok);
        if (!hit) {
          const slot = { uid: _keySlotUidSeq++, raw: tok, enabled: true, note: "" };
          slots.push(slot);
          existingByRaw.set(tok, slot);
          added += 1;
        } else if (hit.enabled === false) {
          hasDisabledDup = true;
        }
      });
      if (!added) {
        showToast(hasDisabledDup ? "这把密钥已在列表中（当前已停用，勾选即可重新启用）" : "这把密钥已在列表中");
        return;
      }
      addIn.value = "";
      syncBackFromSlots();
    });
    addBar.append(addIn, addBtn);
    panel.appendChild(addBar);
  }

  async function loadRecoveryJobs({ silent = false } = {}) {
    const listEl = $("#recovery-jobs-list");
    const badgeBtn = $("#open-recovery-jobs-btn");
    const mySeq = ++_recoveryLoadSeq;
    try {
      const res = await apiJson("/api/video/recovery-jobs", { timeoutMs: 15000 });
      if (mySeq !== _recoveryLoadSeq) return [];
      const jobs = Array.isArray(res?.jobs) ? res.jobs : [];
      if (badgeBtn) {
        const count = jobs.length;
        const lbl = badgeBtn.querySelector("span") || badgeBtn;
        lbl.textContent = count > 0 ? `待恢复视频 (${count})` : "待恢复视频";
      }
      if (!listEl) return jobs;
      listEl.textContent = "";
      if (!jobs.length) {
        const empty = document.createElement("div");
        empty.className = "empty-state";
        empty.textContent = "当前没有待恢复的云端视频任务。";
        listEl.appendChild(empty);
        return jobs;
      }
      jobs.forEach((job) => {
        const row = document.createElement("div");
        row.className = "recovery-job-row";
        row.style.cssText = "display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 10px;border:1px solid var(--border);border-radius:10px;margin-block-end:6px;";
        const meta = document.createElement("div");
        meta.style.cssText = "display:flex;flex-direction:column;gap:2px;min-inline-size:0;flex:1;";
        const subNum = Number(job.submittedAt);
        const tsStr = Number.isFinite(subNum) && subNum > 0 ? new Date(subNum * 1000).toLocaleString() : "时间未知";
        const liveStatus = String(job.liveStatus || "pending");
        const isLiveActive = liveStatus === "running" || liveStatus === "queued";
        const isUnrecoverable = job.recoverable === false;
        const tags = [
          liveStatus === "running" ? "正在恢复中" : (liveStatus === "queued" ? "排队恢复中" : ""),
          job.hasLocalMp4 ? "已下载到本地" : "",
          job.expired ? "已过期" : "",
          isUnrecoverable && !job.expired ? "暂不可恢复" : "",
          job.pausedReason === "shutdown" ? "退出前暂停" : "",
        ].filter(Boolean).join(" · ");
        const titleEl = document.createElement("strong");
        titleEl.textContent = `${job.label || "云端视频"} · ${job.model || job.provider || ""}`;
        const subEl = document.createElement("span");
        subEl.style.cssText = "font-size:12px;color:var(--text-muted)";
        subEl.textContent = `${tsStr} · ${job.resolution || ""}${tags ? ` · ${tags}` : ""}${job.skipReason ? ` · ${job.skipReason}` : ""}`;
        meta.append(titleEl, subEl);

        const acts = document.createElement("div");
        acts.style.cssText = "display:flex;gap:6px;";
        const retryBtn = document.createElement("button");
        retryBtn.type = "button";
        retryBtn.className = "pill-btn pill-btn-accent";
        retryBtn.textContent = liveStatus === "running" ? "恢复中…" : (liveStatus === "queued" ? "排队中…" : "重试恢复");
        retryBtn.disabled = isLiveActive || isUnrecoverable || (Boolean(job.expired) && !job.hasLocalMp4);
        retryBtn.addEventListener("click", async () => {
          if (!job.jobId || retryBtn.disabled) return;
          retryBtn.disabled = true;
          try {
            const ret = await apiJson(`/api/video/recovery-jobs/${encodeURIComponent(job.jobId)}/retry`, { method: "POST", body: "{}" });
            const jobObj = ret?.job || (ret?.id ? ret : null);
            if (jobObj) {
              if (typeof trackVideoJob === "function") trackVideoJob(jobObj, Date.now());
              if (typeof ensureOptimisticRunInSession === "function") {
                ensureOptimisticRunInSession(jobObj, { kind: "video", focus: state.activeSessionId === jobObj.sessionId });
              }
              if (typeof acquireWakeLockIfEnabled === "function") acquireWakeLockIfEnabled();
              if (typeof syncStudioUI === "function") syncStudioUI();
              if (typeof ensureVideoPolling === "function") ensureVideoPolling();
            }
            showToast(ret?.message || "已重新拉起视频恢复轮询");
            if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("recovery_changed", {});
            loadRecoveryJobs({ silent: true });
          } catch (err) {
            showToast(err.message);
            retryBtn.disabled = false;
          }
        });

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "pill-btn";
        delBtn.textContent = "放弃";
        delBtn.addEventListener("click", async () => {
          if (!job.jobId || delBtn.disabled) return;
          if (!window.confirm(`确定放弃并移除待恢复任务“${job.label || job.jobId}”吗？`)) return;
          delBtn.disabled = true;
          try {
            await apiJson(`/api/video/recovery-jobs/${encodeURIComponent(job.jobId)}`, { method: "DELETE" });
            const tracked = state.activeVideoJobs instanceof Map ? state.activeVideoJobs.get(job.jobId) : null;
            if (typeof _dropTrackedVideoJob === "function") _dropTrackedVideoJob(job.jobId);
            const resSess = await apiJson("/api/sessions", { timeoutMs: 15000 }).catch(() => null);
            if (resSess && Array.isArray(resSess.sessions)) {
              if (typeof mergeSessionsFromServer === "function") mergeSessionsFromServer(resSess.sessions);
              lastMultiStageSig = "";
              lastWorksRenderSig = "";
              if (typeof renderHistory === "function") renderHistory();
              if (typeof syncStudioUI === "function") syncStudioUI();
              if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("sessions_changed", {});
            } else if (typeof cleanupOptimisticRunInSession === "function") {
              cleanupOptimisticRunInSession(tracked?.sessionId || job.sessionId, tracked?.runId || job.runId);
              if (typeof renderHistory === "function") renderHistory();
              if (typeof syncStudioUI === "function") syncStudioUI();
            }
            showToast("已移除待恢复视频任务");
            if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("recovery_changed", {});
            loadRecoveryJobs({ silent: true });
          } catch (err) {
            delBtn.disabled = false;
            showToast(err.message);
          }
        });
        acts.append(retryBtn, delBtn);
        row.append(meta, acts);
        listEl.appendChild(row);
      });
      return jobs;
    } catch (err) {
      if (!silent) showToast(`读取待恢复视频失败：${err.message}`);
      return [];
    }
  }

  function openTrashPanel() {
    if (state.view !== "works" && typeof switchView === "function") {
      switchView("works");
    }
    const panel = $("#trash-panel");
    const btn = $("#open-trash-btn");
    if (panel) panel.hidden = false;
    if (btn) btn.setAttribute("aria-expanded", "true");
    if (typeof loadTrashItems === "function") loadTrashItems();
  }

  function refreshTrashPanelIfOpen() {
    const panel = $("#trash-panel");
    if (panel && !panel.hidden && typeof loadTrashItems === "function") {
      loadTrashItems({ silent: true });
    }
  }

  async function loadTrashItems({ silent = false } = {}) {
    const listEl = $("#trash-list");
    if (!listEl) return [];
    const mySeq = ++_trashLoadSeq;
    try {
      const res = await apiJson("/api/trash", { timeoutMs: 15000 });
      if (mySeq !== _trashLoadSeq) return [];
      const items = Array.isArray(res?.items) ? res.items : [];
      listEl.textContent = "";
      if (!items.length) {
        const empty = document.createElement("div");
        empty.className = "empty-state";
        empty.textContent = "回收站是空的（删除的作品会在这里保留 7 天）。";
        listEl.appendChild(empty);
        return items;
      }
      const nowSec = Date.now() / 1000;
      items.forEach((entry) => {
        const firstWork = Array.isArray(entry.items) && entry.items[0] ? entry.items[0] : null;
        const row = document.createElement("div");
        row.className = "trash-item-row";
        row.style.cssText = "display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 10px;border:1px solid var(--border);border-radius:10px;margin-block-end:6px;";
        const meta = document.createElement("div");
        meta.style.cssText = "display:flex;align-items:center;gap:10px;min-inline-size:0;flex:1;";
        const thumbUrl = firstWork ? getWorkDisplayUrl(firstWork) : VIDEO_PLACEHOLDER_POSTER;
        const expNum = Number(entry.expiresAt);
        const remainDays = Number.isFinite(expNum) && expNum > 0 ? Math.max(0, Math.ceil((expNum - nowSec) / 86400)) : 7;
        const itemCount = Array.isArray(entry.items) ? entry.items.length : 0;
        const isMultiRun = entry.kind === "run" && itemCount > 1;
        const kindNote = isMultiRun ? ` · 整组版本 · 共 ${itemCount} 张` : "";
        const label = firstWork?.label || entry.sessionTitle || (entry.kind === "run" ? "已删除版本" : "已删除作品");
        const img = document.createElement("img");
        img.src = thumbUrl;
        img.alt = "";
        img.style.cssText = "width:42px;height:42px;border-radius:8px;object-fit:cover;flex-shrink:0;";
        const textWrap = document.createElement("div");
        textWrap.style.cssText = "display:flex;flex-direction:column;gap:2px;min-inline-size:0;";
        const strongEl = document.createElement("strong");
        strongEl.textContent = String(label);
        const subEl = document.createElement("span");
        subEl.style.cssText = "font-size:12px;color:var(--text-muted)";
        subEl.textContent = `来自「${entry.sessionTitle || "创作会话"}」${kindNote} · 约剩 ${remainDays} 天`;
        textWrap.append(strongEl, subEl);
        meta.append(img, textWrap);

        const acts = document.createElement("div");
        acts.style.cssText = "display:flex;gap:6px;";
        const restoreBtn = document.createElement("button");
        restoreBtn.type = "button";
        restoreBtn.className = "pill-btn pill-btn-accent";
        restoreBtn.textContent = "恢复";
        restoreBtn.addEventListener("click", async () => {
          restoreBtn.disabled = true;
          try {
            const ret = await apiJson(`/api/trash/${encodeURIComponent(entry.id)}/restore`, { method: "POST", body: "{}" });
            const restoredWorkIds = (Array.isArray(entry.items) ? entry.items : []).map((it) => it?.id).filter(Boolean);
            restoredWorkIds.forEach((id) => state.deletedWorkIds.delete(id));
            if (Array.isArray(ret?.sessions)) {
              if (typeof mergeSessionsFromServer === "function") mergeSessionsFromServer(ret.sessions);
              lastMultiStageSig = "";
              lastWorksRenderSig = "";
              if (typeof renderHistory === "function") renderHistory();
              if (typeof syncStudioUI === "function") syncStudioUI();
            }
            if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("trash_changed", { restoredWorkIds });
            showToast("已恢复到原创作会话");
            loadTrashItems({ silent: true });
          } catch (err) {
            showToast(err.message);
            restoreBtn.disabled = false;
          }
        });
        const purgeBtn = document.createElement("button");
        purgeBtn.type = "button";
        purgeBtn.className = "pill-btn";
        purgeBtn.textContent = "永久删除";
        purgeBtn.addEventListener("click", async () => {
          if (purgeBtn.disabled) return;
          if (!window.confirm(`确定永久删除“${label}”吗？删除后无法恢复。`)) return;
          purgeBtn.disabled = true;
          try {
            await apiJson(`/api/trash/${encodeURIComponent(entry.id)}`, { method: "DELETE" });
            if (typeof broadcastSyncEvent === "function") broadcastSyncEvent("trash_changed", {});
            showToast("已永久删除");
            loadTrashItems({ silent: true });
          } catch (err) {
            purgeBtn.disabled = false;
            showToast(err.message);
          }
        });
        acts.append(restoreBtn, purgeBtn);
        row.append(meta, acts);
        listEl.appendChild(row);
      });
      return items;
    } catch (err) {
      if (!silent) showToast(`读取回收站失败：${err.message}`);
      return [];
    }
  }

  function _setSelectValueSafe(sel, val, fallback = "auto") {
    if (!sel) return;
    const target = String(val ?? "");
    const hasOpt = Array.from(sel.options || []).some((o) => o.value === target);
    sel.value = hasOpt ? target : fallback;
  }

  function hydrateLocalEngineInputsFromSettings() {
    const qilInput = $("#local-qil-path-input");
    const sdInput = $("#local-sdcpp-path-input");
    const sdModelsInput = $("#local-sdcpp-models-dir-input");
    const sdVramSel = $("#local-sdcpp-vram-select");
    const mode = _normalizeLocalEngineMode(serverSettings.local_backend_mode || "auto");
    $$("#setting-local-engine-seg .mini-seg-btn").forEach((btn) => {
      const isActive = btn.dataset.localEngine === mode;
      btn.classList.toggle("active", isActive);
      btn.setAttribute("aria-pressed", String(isActive));
    });
    const loraMode = _normalizeLocalLoraMode(serverSettings.local_lora_mode || "auto");
    $$("#setting-local-lora-seg .mini-seg-btn").forEach((btn) => {
      const isActive = btn.dataset.localLora === loraMode;
      btn.classList.toggle("active", isActive);
      btn.setAttribute("aria-pressed", String(isActive));
    });
    if (qilInput) {
      qilInput.value = serverSettings.saved_local_qil_path || "";
      qilInput.placeholder = environment?.qil_path
        ? `自动检测到：${environment.qil_path}（留空即自动使用）`
        : "例如：D:\\qwen-image-local\\qil.exe（留空自动查找）";
    }
    if (sdInput) {
      sdInput.value = serverSettings.saved_local_sdcpp_path || "";
      sdInput.placeholder = environment?.sdcpp_path
        ? `自动检测到：${environment.sdcpp_path}（留空即自动使用）`
        : "例如：D:\\qwen-image-local\\sdcpp\\sd-cli.exe（留空自动查找）";
    }
    if (sdModelsInput) {
      sdModelsInput.value = serverSettings.saved_local_sdcpp_models_dir || "";
      const detectedModelsDir = environment?.sdcpp_models?.models_dir || "";
      sdModelsInput.placeholder = detectedModelsDir
        ? `自动复用：${detectedModelsDir}（留空即自动复用）`
        : "例如：D:\\qwen-image-local\\models（留空自动复用）";
    }
    if (sdVramSel) _setSelectValueSafe(sdVramSel, serverSettings.local_sdcpp_vram_gb || "auto", "auto");
    syncLocalEngineModeVisibility(mode);
  }

  function hydrateCloudEngineInputsFromSettings() {
    const cloudUrl = $("#cloud-url-input");
    const cloudModel = $("#cloud-model-input");
    const cloudKey = $("#cloud-key-input");
    const cloudProto = $("#cloud-protocol-select");
    const cloudAuth = $("#cloud-auth-mode-select");
    const cloudPool = $("#cloud-key-pool-mode-select");
    const cloudBackup = $("#cloud-backup-url-input");
    const cloudExact = $("#cloud-exact-url-switch");
    const allowLan = $("#allow-private-relay-switch");
    const vAllowLan = $("#video-allow-private-relay-switch");
    const clearKeyBtn = $("#clear-cloud-key-btn");
    const customHeadersIn = $("#cloud-custom-headers-input");
    if (cloudProto) _setSelectValueSafe(cloudProto, serverSettings.cloud_protocol || "auto", "auto");
    if (cloudUrl) cloudUrl.value = serverSettings.cloud_api_base || "";
    if (cloudModel) cloudModel.value = serverSettings.cloud_model || "gpt-image-1";
    if (cloudAuth) _setSelectValueSafe(cloudAuth, serverSettings.cloud_auth_mode || "auto", "auto");
    if (cloudPool) _setSelectValueSafe(cloudPool, serverSettings.cloud_key_pool_mode || "client_rotate", "client_rotate");
    if (cloudBackup) cloudBackup.value = serverSettings.cloud_backup_base || "";
    if (cloudExact) cloudExact.checked = Boolean(serverSettings.cloud_exact_url);
    if (allowLan) allowLan.checked = Boolean(serverSettings.allow_private_cloud_relay);
    if (vAllowLan) vAllowLan.checked = Boolean(serverSettings.allow_private_cloud_relay);
    if (customHeadersIn) customHeadersIn.value = _formatCustomHeadersForInput(serverSettings.cloud_custom_headers);
    syncEndpointPreview("image");
    if (cloudKey) {
      cloudKey.value = "";
      cloudKey.placeholder = serverSettings.cloud_api_key_set
        ? `已配置密钥（${serverSettings.cloud_api_key_masked}），留空则保持不变`
        : "请输入 API Key（未配置）";
    }
    clearKeyManagerMeta("image");
    if (clearKeyBtn) clearKeyBtn.hidden = !serverSettings.cloud_api_key_set;
  }

  function hydrateEngineInputsFromSettings() {
    hydrateLocalEngineInputsFromSettings();
    hydrateCloudEngineInputsFromSettings();
  }

  function syncEnvironmentUI(hydrateOpts = false) {
    if (!environment) return;
    const doHydrateLocal = typeof hydrateOpts === "boolean"
      ? hydrateOpts
      : Boolean(hydrateOpts?.hydrateLocal ?? hydrateOpts?.hydrateLocalCloud);
    const doHydrateCloud = typeof hydrateOpts === "boolean"
      ? hydrateOpts
      : Boolean(hydrateOpts?.hydrateCloud ?? hydrateOpts?.hydrateLocalCloud);
    const doHydrateVideo = typeof hydrateOpts === "boolean" ? hydrateOpts : Boolean(hydrateOpts?.hydrateVideo);
    const gpu = environment.gpu || {};
    const primaryGpu = environment.primary_gpu || gpu;
    const disk = environment.disk || {};
    const doc = environment.qil_doctor || null;
    const sdModels = environment.sdcpp_models || null;
    const effEngine = environment.effective_local_engine || "none";
    const prefEngine = environment.preferred_install_engine || effEngine;
    const ramNote = environment.system_ram_gb > 0 ? ` · 内存 ${environment.system_ram_gb} GB` : "";
    const gpuText = primaryGpu.detected
      ? `${primaryGpu.name} · ${primaryGpu.vram_gb && !primaryGpu.vram_capped_4gb ? `${primaryGpu.vram_gb} GB 显存` : "Vulkan 兼容显卡"}${ramNote}`
      : `未检测到可用显卡${ramNote}`;
    const statusTextBase = environment.local_status_text || gpuText;
    const igpuInlineWarn =
      environment.sdcpp_entry_igpu_warning && effEngine !== "qil" && !/核显|集成显卡/.test(statusTextBase)
        ? "（入门核显本地生图极慢且易超时，建议优先使用云端接口）"
        : "";
    const gpuStatusEl = $("#setting-gpu-status-text");
    if (gpuStatusEl) gpuStatusEl.textContent = `${statusTextBase}${igpuInlineWarn}`;

    const badge = $("#setting-local-badge");
    if (badge) {
      badge.classList.remove("ok", "warn");
      if (environment.local_ready) {
        badge.textContent = effEngine === "sdcpp" ? "低显存已就绪" : "已就绪";
        badge.classList.add("ok");
      } else if (prefEngine === "sdcpp" && environment.sdcpp_eligible) {
        badge.textContent = environment.sdcpp_found ? "待补齐模型" : "可安装低显存版";
        badge.classList.add("warn");
      } else if (environment.qil_found) {
        badge.textContent = "待补齐模型";
        badge.classList.add("warn");
      } else {
        badge.textContent = "未检测到";
      }
    }

    const chkEl = $("#setting-qil-checklist");
    if (chkEl) {
      if (effEngine === "sdcpp" && sdModels) {
        const missing = (sdModels.missing_items || []).slice(0, 3);
        const dirNote = sdModels.models_dir ? ` · 模型目录：${sdModels.models_dir}` : "";
        chkEl.textContent = environment.sdcpp_models_ready
          ? `低显存权重：${sdModels.installed_count}/${sdModels.total_count} 项就绪（显存上限 ${environment.sdcpp_recommended_vram_gb} GB）${dirNote}`
          : `低显存权重：${sdModels.installed_count}/${sdModels.total_count}，缺少：${missing.join("、")}`;
        chkEl.hidden = false;
      } else if (doc && doc.total_count > 0) {
        const missing = (doc.missing_items || []).slice(0, 3);
        const dirNote = doc.models_dir ? ` · 模型目录：${doc.models_dir}` : "";
        chkEl.textContent = environment.qil_ready
          ? `体检通过：${doc.installed_count}/${doc.total_count} 项组件就绪${dirNote}`
          : `组件进度：${doc.installed_count}/${doc.total_count}，缺少：${missing.join("、")}`;
        chkEl.hidden = false;
      } else if (environment.qil_path) {
        chkEl.textContent = `当前程序：${environment.qil_path}`;
        chkEl.hidden = false;
      } else {
        chkEl.hidden = true;
      }
    }

    // Show one-click local runtime + model install box when active preferred engine needs setup
    const installBox = $("#local-install-box");
    if (installBox) {
      const needQilInstall = prefEngine === "qil" && environment.qil_found && !environment.qil_ready;
      const needSdcppInstall = prefEngine === "sdcpp" && environment.sdcpp_eligible && !environment.sdcpp_ready;
      installBox.hidden = !(needQilInstall || needSdcppInstall);
      const dirInput = $("#install-models-dir-input");
      if (dirInput && !dirInput.value.trim() && (environment.recommended_install_dir || environment.recommended_models_dir)) {
        dirInput.value = environment.recommended_install_dir || environment.recommended_models_dir;
      }
      const headEl = $("#local-install-heading");
      const startBtn = $("#install-local-models-btn");
      if (needSdcppInstall) {
        if (headEl) {
          const dlNote = sdModels?.download_text ? `预计还需下载约 ${sdModels.download_text}` : "预计需下载约 13.3 GB";
          headEl.textContent = `低显存兼容安装目录（无需 Python/CUDA，与经典引擎共用权重；${dlNote}，支持断点续传）`;
        }
        if (startBtn) startBtn.textContent = "一键安装低显存引擎与模型";
      } else {
        if (headEl) {
          const dlNote = doc?.download_text ? `预计还需下载约 ${doc.download_text}` : "预计需下载约 17 GB";
          headEl.textContent = `一键安装目录（运行环境 + 权重统一存放于此，不占 C 盘；${dlNote}，支持断点续传）`;
        }
        if (startBtn) startBtn.textContent = "一键安装运行环境与模型";
      }
      const probBox = $("#local-doctor-problems");
      if (probBox) {
        const probs = [];
        if (needSdcppInstall) {
          if (environment.sdcpp_entry_igpu_warning) {
            probs.push("检测到入门级核显，本地生图极慢且易超时，强烈建议优先使用云端接口");
          }
          if (environment.sdcpp_low_ram_warning) {
            probs.push("当前系统内存低于 16 GB，使用低显存兼容引擎时出图可能明显变慢");
          }
        } else {
          probs.push(...(Array.isArray(doc?.problems) ? doc.problems : []));
          if (environment.sdcpp_entry_igpu_warning && effEngine !== "qil") {
            probs.push("检测到入门级核显，本地生图极慢且易超时，强烈建议优先使用云端接口");
          }
        }
        if (probs.length > 0) {
          probBox.textContent = probs.join("；");
          probBox.hidden = false;
        } else {
          probBox.hidden = true;
        }
      }
      const chkGrid = $("#local-doctor-checklist");
      if (chkGrid) {
        const rawList = needSdcppInstall ? sdModels?.checklist : doc?.checklist;
        const list = Array.isArray(rawList) ? rawList : [];
        chkGrid.textContent = "";
        if (list.length > 0) {
          list.forEach((it) => {
            const chip = document.createElement("span");
            chip.className = `doc-chip${it.ok ? " ok" : ""}`;
            chip.textContent = `${it.ok ? "✓" : "○"} ${it.label}`;
            chkGrid.appendChild(chip);
          });
          chkGrid.hidden = false;
        } else {
          chkGrid.hidden = true;
        }
      }
    }

    const cloudBadge = $("#setting-cloud-badge");
    if (cloudBadge) {
      cloudBadge.textContent = environment.cloud_configured ? "已配置" : "未配置";
      cloudBadge.classList.toggle("ok", !!environment.cloud_configured);
    }

    const videoBadge = $("#setting-video-badge");
    if (videoBadge) {
      videoBadge.textContent = environment.video_configured ? "已配置" : "未配置";
      videoBadge.classList.toggle("ok", !!environment.video_configured);
    }

    const ffBadge = $("#setting-ffmpeg-badge");
    if (ffBadge) {
      ffBadge.classList.remove("ok", "warn");
      ffBadge.textContent = environment.ffmpeg_found ? "已就绪" : "未安装";
      ffBadge.classList.add(environment.ffmpeg_found ? "ok" : "warn");
    }
    const ffBtnSpan = $("#install-ffmpeg-btn span");
    if (ffBtnSpan) {
      ffBtnSpan.textContent = environment.ffmpeg_found ? "重新安装 / 更新" : "一键安装 FFmpeg";
    }
    const ffInput = $("#ffmpeg-path-input");
    if (ffInput && doHydrateVideo) {
      ffInput.value = serverSettings.saved_ffmpeg_path || "";
      ffInput.placeholder = environment.ffmpeg_path
        ? `自动检测到：${environment.ffmpeg_path}`
        : "留空自动探测本机 FFmpeg";
    }

    if (doHydrateLocal) hydrateLocalEngineInputsFromSettings();
    syncLocalLoraStatusUI();

    const dataDirPill = $("#setting-data-dir-pill");
    if (dataDirPill) dataDirPill.textContent = environment.data_dir || "_local/studio_data";

    const scanGpuEl = $("#onboard-scan-gpu");
    if (scanGpuEl) {
      scanGpuEl.textContent = primaryGpu.detected
        ? `${primaryGpu.name} · ${primaryGpu.vram_gb && !primaryGpu.vram_capped_4gb ? `${primaryGpu.vram_gb} GB` : "Vulkan 兼容"}${ramNote}`
        : `无可用显卡${ramNote}`;
    }
    const scanDiskEl = $("#onboard-scan-disk");
    if (scanDiskEl) {
      scanDiskEl.textContent = `${disk.recommended_drive || "默认目录"}（剩余 ${disk.recommended_free_gb ?? "--"} GB）`;
    }
    const scanEng = $("#onboard-scan-engine");
    if (scanEng) {
      if (environment.local_ready) {
        scanEng.textContent = effEngine === "sdcpp" ? "低显存兼容引擎与权重已就绪" : "本地千问与权重已就绪";
        scanEng.classList.add("ok-text");
      } else if (prefEngine === "sdcpp" && environment.sdcpp_eligible) {
        scanEng.textContent = environment.sdcpp_found ? "已找到 sd-cli.exe（待下载权重）" : "可一键安装低显存兼容版";
        scanEng.classList.remove("ok-text");
      } else if (environment.qil_found) {
        scanEng.textContent = "已找到 qil.exe（待下载模型）";
        scanEng.classList.remove("ok-text");
      } else if (environment.cloud_configured) {
        scanEng.textContent = "已配置云端多图参考接口";
        scanEng.classList.add("ok-text");
      } else {
        scanEng.textContent = "尚未配置本地或云端引擎（请按下方路线完成配置）";
        scanEng.classList.remove("ok-text");
      }
    }

    const onboardLocalBadge = $("#onboard-local-badge");
    if (onboardLocalBadge) {
      onboardLocalBadge.classList.remove("ok", "warn");
      if (environment.local_ready) {
        onboardLocalBadge.textContent = effEngine === "sdcpp" ? "低显存就绪" : "已就绪";
        onboardLocalBadge.classList.add("ok");
      } else if (prefEngine === "sdcpp" && environment.sdcpp_eligible) {
        onboardLocalBadge.textContent = "支持低显存版";
        onboardLocalBadge.classList.add("warn");
      } else if (environment.qil_found) {
        onboardLocalBadge.textContent = "待补模型";
        onboardLocalBadge.classList.add("warn");
      } else if (environment.can_run_local) {
        onboardLocalBadge.textContent = "显卡满足条件";
        onboardLocalBadge.classList.add("warn");
      } else {
        onboardLocalBadge.textContent = "未检测到";
      }
    }
    const onboardCloudBadge = $("#onboard-cloud-badge");
    if (onboardCloudBadge) {
      onboardCloudBadge.textContent = environment.cloud_configured ? "已配置" : "轻薄本首选";
      onboardCloudBadge.classList.toggle("ok", !!environment.cloud_configured);
    }

    if (doHydrateCloud) hydrateCloudEngineInputsFromSettings();
    if (doHydrateVideo) hydrateVideoSettingsInputs();
    syncChannelUI();
  }

  function populateVideoSettingsSelects() {
    const provSel = $("#video-provider-select");
    const vgenProvSel = $("#vgen-provider-select");
    const providers = videoModelsCatalog?.providers || [];
    [provSel, vgenProvSel].forEach((sel) => {
      if (!sel) return;
      const prevVal = sel.value;
      sel.textContent = "";
      providers.forEach((p) => {
        if (!p || !p.id) return;
        const opt = document.createElement("option");
        opt.value = p.id;
        opt.textContent = p.label || p.id;
        sel.appendChild(opt);
      });
      if (providers.length) {
        const fallbackId = sel.id === "video-provider-select"
          ? (serverSettings.video_provider || providers[0].id)
          : (state.vgenProvider || providers[0].id);
        _setSelectValueSafe(sel, prevVal || fallbackId, providers[0].id);
      }
    });
    syncVideoSettingsProviderControls();
  }

  function updateVideoDomainWarnBox(boxEl, providerId, modelId, apiBaseUrl) {
    if (!boxEl) return;
    const needWs = requiresWorkspaceDomain(providerId, modelId);
    const trimmed = String(apiBaseUrl || "").trim();
    const badHost = isDashScopePublicHost(trimmed);
    if (needWs && (badHost || !trimmed)) {
      const msg = !trimmed
        ? `模型 ${modelId} 需要填写工作空间专属地址：https://{WorkspaceId}.{region}.maas.aliyuncs.com/api/v1`
        : `模型 ${modelId} 不支持百炼公共域名，请将接口地址改为控制台中的工作空间专属地址：https://{WorkspaceId}.{region}.maas.aliyuncs.com/api/v1`;
      const txtEl = boxEl.querySelector("span") || boxEl;
      if (boxEl.id === "vgen-domain-warn") {
        const t = $("#vgen-domain-warn-text");
        if (t) t.textContent = msg;
      } else {
        txtEl.textContent = msg;
      }
      boxEl.hidden = false;
    } else {
      boxEl.hidden = true;
    }
  }

  function syncVideoRegionFromUrl() {
    const provSel = $("#video-provider-select");
    const regSel = $("#video-region-select");
    const urlInput = $("#video-url-input");
    if (!provSel || !regSel || !urlInput || !videoModelsCatalog) return;
    const provider = getVideoProviderMeta(provSel.value);
    if (!provider || !(provider.regions || []).length) return;
    const curBase = (urlInput.value || "").trim().replace(/\/+$/, "");
    const matched = (provider.regions || []).find((r) => (r.api_base || "").replace(/\/+$/, "") === curBase && curBase);
    if (matched) {
      regSel.value = matched.id;
    } else if (curBase) {
      const customOpt = (provider.regions || []).find((r) => r.id === "custom" || !r.api_base);
      if (customOpt) regSel.value = customOpt.id;
    }
  }

  function syncVideoSettingsProviderControls({ keepBase = false, keepModel = false } = {}) {
    const provSel = $("#video-provider-select");
    const regSel = $("#video-region-select");
    const urlInput = $("#video-url-input");
    const modelSel = $("#video-model-select");
    const customModelInput = $("#video-custom-model-input");
    if (!provSel || !videoModelsCatalog) return;
    const provider = getVideoProviderMeta(provSel.value);
    if (!provider) return;

    if (!keepBase && !keepModel) {
      const exactSw = $("#video-exact-url-switch");
      if (exactSw) exactSw.checked = false;
      const resBox = $("#video-test-result");
      if (resBox) {
        resBox.hidden = true;
        resBox.textContent = "";
      }
      state.lastVideoTestSig = "";
      state.lastVideoKeyResults = [];
      clearKeyManagerMeta("video");
      if (customModelInput) {
        customModelInput.value = "";
        customModelInput.hidden = true;
      }
      const dialectReset = $("#video-dialect-select");
      if (dialectReset) dialectReset.value = "auto";
      // UI-05: Reset previous provider's auth mode, key pool, backup URL, key input, placeholder, clear button, custom headers
      const authSel = $("#video-auth-mode-select");
      if (authSel) authSel.value = "auto";
      const poolSel = $("#video-key-pool-mode-select");
      if (poolSel) poolSel.value = "client_rotate";
      const backupIn = $("#video-backup-url-input");
      if (backupIn) backupIn.value = "";
      const vHdrIn = $("#video-custom-headers-input");
      if (vHdrIn) vHdrIn.value = "";
      const keyIn = $("#video-key-input");
      const clearBtn = $("#clear-video-key-btn");
      const matchesSavedProv = Boolean(serverSettings.video_provider && provider.id === serverSettings.video_provider);
      if (keyIn) {
        keyIn.value = "";
        keyIn.placeholder = (matchesSavedProv && serverSettings.video_api_key_set)
          ? `已配置密钥（${serverSettings.video_api_key_masked}），留空则保持不变`
          : "请输入该平台的视频 API Key（切换平台需重新填写）";
      }
      if (clearBtn) clearBtn.hidden = !(matchesSavedProv && serverSettings.video_api_key_set);
    } else if (!keepModel) {
      state.lastVideoTestSig = "";
      state.lastVideoKeyResults = [];
      clearKeyManagerMeta("video");
      if (customModelInput) {
        customModelInput.value = "";
        customModelInput.hidden = true;
      }
      const keyIn = $("#video-key-input");
      const clearBtn = $("#clear-video-key-btn");
      const matchesSavedProv = Boolean(serverSettings.video_provider && provider.id === serverSettings.video_provider);
      if (keyIn) {
        keyIn.placeholder = (matchesSavedProv && serverSettings.video_api_key_set)
          ? `已配置密钥（${serverSettings.video_api_key_masked}），留空则保持不变`
          : "请输入该平台的视频 API Key（切换平台需重新填写）";
      }
      if (clearBtn) clearBtn.hidden = !(matchesSavedProv && serverSettings.video_api_key_set);
    }

    if (regSel) {
      regSel.textContent = "";
      (provider.regions || []).forEach((reg) => {
        const opt = document.createElement("option");
        opt.value = reg.id;
        opt.textContent = reg.label || reg.id;
        opt.dataset.apiBase = reg.api_base || "";
        opt.dataset.placeholder = reg.placeholder || "";
        regSel.appendChild(opt);
      });
    }

    if (urlInput && !keepBase) {
      urlInput.value = provider.default_api_base || "";
    }

    syncVideoRegionFromUrl();

    const dialectRow = $("#video-dialect-row");
    const dialectSel = $("#video-dialect-select");
    const showDialect = provider.id === "openai_video";
    if (dialectRow) dialectRow.hidden = !showDialect;
    if (dialectSel && showDialect) {
      const dialects = (provider.dialects && provider.dialects.length)
        ? provider.dialects
        : [{ id: "auto", label: "自动识别（推荐）" }];
      dialectSel.textContent = "";
      dialects.forEach((d) => {
        const opt = document.createElement("option");
        opt.value = d.id;
        opt.textContent = d.label || d.id;
        dialectSel.appendChild(opt);
      });
      _setSelectValueSafe(dialectSel, keepModel ? (serverSettings.video_dialect || "auto") : "auto", "auto");
    }

    if (modelSel) {
      const prevModel = keepModel ? (serverSettings.video_model || modelSel.value) : (provider.default_model || "");
      modelSel.textContent = "";
      const models = provider.models || [];
      models.forEach((m) => {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = m.label || m.id;
        modelSel.appendChild(opt);
      });
      if (provider.supports_custom_model !== false) {
        const cOpt = document.createElement("option");
        cOpt.value = "__custom__";
        cOpt.textContent = "自定义模型名称…";
        modelSel.appendChild(cOpt);
      }
      const inList = models.some((m) => m.id === prevModel);
      if (inList) {
        modelSel.value = prevModel;
        if (customModelInput) customModelInput.hidden = true;
      } else if (prevModel && provider.supports_custom_model !== false) {
        modelSel.value = "__custom__";
        if (customModelInput) {
          customModelInput.value = prevModel;
          customModelInput.hidden = false;
        }
      } else {
        modelSel.value = provider.default_model || models[0]?.id || "";
        if (customModelInput) customModelInput.hidden = true;
      }
    }

    const effModel = modelSel?.value === "__custom__"
      ? (customModelInput?.value || "").trim()
      : (modelSel?.value || "");
    updateVideoDomainWarnBox($("#video-domain-warn"), provider.id, effModel, urlInput?.value || "");
    syncEndpointPreview("video");
  }

  function hydrateVideoSettingsInputs() {
    const provSel = $("#video-provider-select");
    const urlInput = $("#video-url-input");
    const keyInput = $("#video-key-input");
    const clearBtn = $("#clear-video-key-btn");
    const ffInput = $("#ffmpeg-path-input");
    const dialectSel = $("#video-dialect-select");
    const authSel = $("#video-auth-mode-select");
    const poolSel = $("#video-key-pool-mode-select");
    const backupInput = $("#video-backup-url-input");
    const exactSw = $("#video-exact-url-switch");
    const vLanSw = $("#video-allow-private-relay-switch");
    const vHdrIn = $("#video-custom-headers-input");
    if (!provSel) return;
    const defaultProvId = getDefaultVideoProviderMeta()?.id || "";
    _setSelectValueSafe(provSel, serverSettings.video_provider || defaultProvId, defaultProvId);
    const effProvId = provSel.value || defaultProvId;
    if (urlInput) urlInput.value = serverSettings.video_api_base || getVideoProviderMeta(effProvId)?.default_api_base || "";
    syncVideoSettingsProviderControls({ keepBase: true, keepModel: true });
    if (dialectSel && provSel.value === "openai_video") _setSelectValueSafe(dialectSel, serverSettings.video_dialect || "auto", "auto");
    if (authSel) _setSelectValueSafe(authSel, serverSettings.video_auth_mode || "auto", "auto");
    if (poolSel) _setSelectValueSafe(poolSel, serverSettings.video_key_pool_mode || "client_rotate", "client_rotate");
    if (backupInput) backupInput.value = serverSettings.video_backup_base || "";
    if (exactSw) exactSw.checked = Boolean(serverSettings.video_exact_url);
    if (vLanSw) vLanSw.checked = Boolean(serverSettings.allow_private_cloud_relay);
    if (vHdrIn) vHdrIn.value = _formatCustomHeadersForInput(serverSettings.video_custom_headers);
    if (keyInput) {
      keyInput.value = "";
      keyInput.placeholder = serverSettings.video_api_key_set
        ? `已配置密钥（${serverSettings.video_api_key_masked}），留空则保持不变`
        : "请输入视频 API Key（未配置）";
    }
    clearKeyManagerMeta("video");
    if (clearBtn) clearBtn.hidden = !serverSettings.video_api_key_set;
    if (ffInput) {
      ffInput.value = serverSettings.saved_ffmpeg_path || "";
      ffInput.placeholder = environment?.ffmpeg_path
        ? `自动检测到：${environment.ffmpeg_path}`
        : "留空自动探测本机 FFmpeg";
    }
    syncEndpointPreview("video");
  }

  function isChannelConfigured(channel) {
    if (!environment) return true;
    if (channel === "local_qwen") return Boolean(environment.local_ready);
    if (channel === "cloud_ref") return Boolean(environment.cloud_configured);
    return false;
  }

  function syncChannelUI() {
    const info = CHANNEL_LABELS[state.channel] || CHANNEL_LABELS.local_qwen;
    const ready = isChannelConfigured(state.channel);
    const tb = $("#engine-label");
    if (tb) tb.textContent = info.titlebar;
    const dot = $("#engine-status-dot");
    if (dot) dot.classList.toggle("warn", !ready);
    const engBtn = $("#open-engine-btn");
    if (engBtn) {
      engBtn.title = ready
        ? `当前引擎：${info.titlebar}（已就绪，点击切换或配置）`
        : `当前引擎：${info.titlebar}（尚未配置完成，点击立即配置）`;
    }
    const chatChanLabel = $("#chat-channel-label");
    if (chatChanLabel) chatChanLabel.textContent = info.short;
    const wbChanSel = $("#wb-channel-select");
    if (wbChanSel) wbChanSel.value = state.channel;
    $$("#channel-list .popover-option").forEach((o) => o.classList.toggle("active", o.dataset.channel === state.channel));
    $$("[data-engine-choice]").forEach((c) => c.classList.toggle("active", c.dataset.engineChoice === state.channel));
  }

  function syncStyleRefPreviews() {
    const hasRef = Boolean(state.styleRefUrl);
    const popImg = $("#style-ref-preview");
    const popPh = $("#style-ref-placeholder");
    if (popImg && popPh) {
      if (hasRef) {
        popImg.src = safeAssetUrl(state.styleRefUrl);
        popImg.hidden = false;
        popPh.textContent = state.styleRefName || "已选风格参考图";
      } else {
        popImg.hidden = true;
        popImg.removeAttribute("src");
        popPh.textContent = "点击选择本地风格参考图";
      }
    }
    const wbWrap = $("#wb-style-ref-preview-wrap");
    const wbImg = $("#wb-style-ref-preview");
    const wbName = $("#wb-style-ref-name");
    if (wbWrap && wbImg && wbName) {
      if (hasRef) {
        wbImg.src = safeAssetUrl(state.styleRefUrl);
        wbName.textContent = state.styleRefName || "已选风格参考图";
        wbWrap.hidden = false;
      } else {
        wbWrap.hidden = true;
      }
    }
  }

  function setComposerSlotState(slotId, active, text, clearBtnId) {
    const slot = document.getElementById(slotId);
    if (!slot) return;
    slot.classList.toggle("active", Boolean(active));
    const mainBtn = slot.querySelector(".slot-main-btn");
    const textEl = slot.querySelector(".slot-text");
    const plusEl = slot.querySelector(".slot-plus");
    const clearBtn = clearBtnId ? document.getElementById(clearBtnId) : slot.querySelector(".slot-clear-btn");
    if (textEl) textEl.textContent = text;
    if (mainBtn && !mainBtn.dataset.keepTitle) mainBtn.title = text;
    if (plusEl) plusEl.hidden = Boolean(active);
    if (clearBtn) clearBtn.hidden = !active;
  }

  function syncComposerDeckState() {
    const grid = $("#composer-deck-grid");
    const summary = $("#composer-deck-summary");
    const summaryText = $("#composer-deck-summary-text");
    const toggleBtn = $("#composer-deck-toggle-btn");
    const collapsed = Boolean(state.composerDeckCollapsed);
    if (grid) grid.hidden = collapsed;
    if (summary) summary.hidden = !collapsed;
    if (toggleBtn) {
      toggleBtn.setAttribute("aria-expanded", String(!collapsed));
      toggleBtn.setAttribute("aria-label", collapsed ? "展开预设栏" : "收起预设栏");
      const ic = toggleBtn.querySelector("i");
      if (ic) ic.className = collapsed ? "ph ph-caret-down" : "ph ph-caret-up";
    }
    if (summaryText) {
      const parts = [];
      if (state.creationType === "sticker") {
        parts.push("纯白表情包");
      } else {
        if (state.styleMode === "world") {
          parts.push(getWorld(state.worldId)?.name || "风格库");
        } else if (state.styleMode === "custom") {
          parts.push(state.customStyleText ? state.customStyleText.slice(0, 10) : "自定义风格");
        } else {
          parts.push(state.styleRefName ? state.styleRefName.slice(0, 10) : "风格参考图");
        }
        const scoped = getStyleScopedScenes();
        const preset = Array.isArray(scoped) ? scoped.find((p) => p.id === state.scenePresetId) : null;
        if (preset && preset.id !== "free") parts.push(preset.label);
      }
      const action = actionPresets.find((a) => a.id === state.actionPresetId);
      if (action && action.id !== "none") parts.push(action.label);
      const outfit = outfitPresets.find((o) => o.id === state.outfitPresetId);
      if (outfit && outfit.id !== "none") parts.push(outfit.label);
      summaryText.textContent = parts.join(" · ");
    }
  }

  function renderComposerCharStrip(chars) {
    const strip = $("#composer-char-strip");
    if (!strip || !Array.isArray(chars)) return;
    strip.textContent = "";
    chars.forEach((ch) => {
      const card = document.createElement("div");
      card.className = "char-ref-card";

      const trig = document.createElement("button");
      trig.type = "button";
      trig.className = "char-ref-trigger";
      trig.setAttribute("popovertarget", "char-popover");
      trig.setAttribute("aria-label", `切换角色：${ch.name}`);
      trig.title = ch.name;
      const img = document.createElement("img");
      img.src = safeAssetUrl(ch.thumb_path);
      img.alt = ch.name;
      img.width = 42;
      img.height = 42;
      trig.appendChild(img);
      card.appendChild(trig);

      if (chars.length > 1) {
        const rm = document.createElement("button");
        rm.type = "button";
        rm.className = "char-ref-remove";
        rm.setAttribute("aria-label", `移出 ${ch.name}`);
        rm.title = `移出 ${ch.name}`;
        rm.innerHTML = '<i class="ph ph-x" aria-hidden="true"></i>';
        rm.addEventListener("click", (e) => {
          e.stopPropagation();
          if (state.selectedCharIds.length <= 1) return;
          state.selectedCharIds = state.selectedCharIds.filter((id) => id !== ch.id);
          if (state.selectedCharIds.length === 1 && state.genMode !== "single") {
            state.genMode = "single";
            showToast("仅剩 1 位角色，已自动切回单图模式");
          }
          renderCharacterSelectors();
          syncStudioUI();
        });
        card.appendChild(rm);
      }
      strip.appendChild(card);
    });

    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.id = "char-picker-trigger";
    addBtn.className = "char-add-btn";
    addBtn.setAttribute("popovertarget", "char-popover");
    addBtn.setAttribute("aria-label", state.genMode === "single" ? "选择参考角色" : "添加参考角色");
    addBtn.title = state.genMode === "single" ? "选择参考角色" : "添加参考角色";
    addBtn.innerHTML = '<i class="ph ph-plus" aria-hidden="true"></i>';
    strip.appendChild(addBtn);
  }

  function syncStyleModeControls() {
    const world = getWorld(state.worldId);
    const styleThumb = $("#chip-style-thumb");
    const styleLabel = $("#chip-style-label");
    const customStyleInline = $("#custom-style-inline");
    if (state.styleMode === "world") {
      if (styleThumb) {
        styleThumb.src = safeAssetUrl(world.board_path);
        styleThumb.hidden = false;
      }
      if (styleLabel) styleLabel.textContent = world.name;
      if (customStyleInline) customStyleInline.hidden = true;
    } else if (state.styleMode === "custom") {
      if (styleThumb) styleThumb.hidden = true;
      if (styleLabel) styleLabel.textContent = state.customStyleText ? state.customStyleText.slice(0, 8) : "自定义风格";
      if (customStyleInline) customStyleInline.hidden = state.creationType === "sticker";
    } else {
      if (state.styleRefUrl) {
        if (styleThumb) {
          styleThumb.src = safeAssetUrl(state.styleRefUrl);
          styleThumb.hidden = false;
        }
        if (styleLabel) styleLabel.textContent = state.styleRefName ? state.styleRefName.slice(0, 8) : "风格参考图";
      } else {
        if (styleThumb) styleThumb.hidden = true;
        if (styleLabel) styleLabel.textContent = "未选参考图";
      }
      if (customStyleInline) customStyleInline.hidden = true;
    }

    // Sync BOTH Workbench style tabs AND Chat style popover tabs + ARIA!
    $$("[data-wb-style-mode]").forEach((b) => {
      const active = b.dataset.wbStyleMode === state.styleMode;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    });
    const wbWorldBox = $("#wb-style-world-box");
    const wbCustomBox = $("#wb-style-custom-box");
    const wbRefBox = $("#wb-style-ref-box");
    if (wbWorldBox) wbWorldBox.hidden = state.styleMode !== "world";
    if (wbCustomBox) wbCustomBox.hidden = state.styleMode !== "custom";
    if (wbRefBox) wbRefBox.hidden = state.styleMode !== "ref";

    $$(".mode-tab[data-style-mode]").forEach((tab) => {
      const active = tab.dataset.styleMode === state.styleMode;
      tab.classList.toggle("active", active);
      tab.setAttribute("aria-selected", String(active));
    });
    $$(".style-tab-pane").forEach((pane) => {
      pane.hidden = pane.id !== `style-pane-${state.styleMode}`;
    });

    // Sync world active highlights in both Chat popover and Workbench grid
    $$("#popover-world-list .pop-world-btn, #wb-world-grid .wb-world-btn").forEach((btn) => {
      btn.classList.toggle("active", state.styleMode === "world" && btn.dataset.worldId === state.worldId);
    });

    syncStyleRefPreviews();
    renderScenePresetsForCurrentStyle();
    syncComposerDeckState();
  }

  async function checkForUpdates() {
    if (serverSettings.update_check_enabled === false) return;
    try {
      const info = await apiJson("/api/update-check");
      const safeReleaseUrl = safeHttpUrl(info?.url);
      if (!info || !info.enabled || !info.hasUpdate || !info.latest || !safeReleaseUrl) return;
      let dismissed = "";
      try { dismissed = localStorage.getItem("naiwa.dismissedUpdate") || ""; } catch (_) {}
      if (dismissed === info.latest) return;

      const banner = $("#update-banner");
      const label = $("#update-banner-label");
      const openBtn = $("#update-banner-open-btn");
      const dismissBtn = $("#update-banner-dismiss-btn");
      if (!banner || !label || !openBtn || !dismissBtn) return;

      label.textContent = `发现新版本 v${info.latest}`;
      openBtn.onclick = () => {
        if (window.pywebview?.api?.open_release_page) {
          window.pywebview.api.open_release_page(safeReleaseUrl);
        } else {
          window.open(safeReleaseUrl, "_blank", "noopener,noreferrer");
        }
      };
      dismissBtn.onclick = () => {
        try { localStorage.setItem("naiwa.dismissedUpdate", info.latest); } catch (_) {}
        banner.hidden = true;
      };
      banner.hidden = false;
    } catch (_) {
      // Quietly ignore transient network failures on background update check
    }
  }

