"use strict";

  // =========================================================================
  // Settings & Environment Sync
  // =========================================================================
  async function persistSettingPatch(patch, onRollback = null) {
    const prev = { ...serverSettings };
    Object.assign(serverSettings, patch);
    try {
      const updated = await apiJson("/api/settings", { method: "PUT", body: JSON.stringify(patch) });
      serverSettings = updated;
      return true;
    } catch (err) {
      serverSettings = prev;
      if (onRollback) onRollback(prev);
      showToast(`保存设置失败：${err.message}`);
      return false;
    }
  }

  function getSelectedLocalEngineMode() {
    return document.querySelector("#setting-local-engine-seg .mini-seg-btn.active")?.dataset.localEngine
      || serverSettings.local_backend_mode
      || "auto";
  }

  function syncLocalEngineModeVisibility(mode) {
    const m = mode || getSelectedLocalEngineMode();
    const qilRow = $("#local-qil-path-row");
    const sdGroup = $("#sdcpp-settings-group");
    if (qilRow) qilRow.hidden = m === "sdcpp";
    if (sdGroup) sdGroup.hidden = m === "qil";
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
    sel.textContent = "";
    items.forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.label || p.id;
      sel.appendChild(opt);
    });
  }

  function _resolvePreviewCloudProto(rawUrl, modelVal, protoSelVal) {
    if (protoSelVal && protoSelVal !== "auto") return protoSelVal;
    const low = String(rawUrl || "").toLowerCase();
    const lowM = String(modelVal || "").toLowerCase();
    let host = "";
    let path = "";
    let port = "";
    try {
      const u = new URL(rawUrl.replace(/#$/, ""));
      host = (u.hostname || "").toLowerCase();
      path = (u.pathname || "").toLowerCase();
      port = u.port || "";
    } catch {
      return "openai_edits";
    }
    if (path.includes("/compatible-mode")) return /edit|image-1|gpt-image/.test(lowM) ? "openai_edits" : "openai_generations";
    if (host === "bfl.ai" || host.endsWith(".bfl.ai")) return "bfl_flux";
    if (host === "fal.run" || host.endsWith(".fal.run") || host === "fal.ai" || host.endsWith(".fal.ai")) return "fal_queue";
    if (host === "pollinations.ai" || host.endsWith(".pollinations.ai")) return "pollinations";
    if (port === "8188" || path.replace(/\/+$/, "").endsWith("/prompt")) return "comfyui";
    if (host === "generativelanguage.googleapis.com") return "gemini_native";
    if ((host === "dashscope.aliyuncs.com" || host === "dashscope-intl.aliyuncs.com" || host.endsWith(".maas.aliyuncs.com")) && !path.includes("/compatible-mode")) {
      return "dashscope_image";
    }
    if (path.replace(/\/+$/, "").endsWith("/chat/completions") || host.includes("openrouter.ai")) return "openai_chat";
    if (lowM.includes("imagen") || lowM.includes("dall-e-3")) return "openai_generations";
    if (low.includes("/images/generations")) return "openai_generations";
    return "openai_edits";
  }

  function updateCloudEndpointPreview() {
    const previewEl = $("#cloud-endpoint-preview");
    const urlInput = $("#cloud-url-input");
    const modelInput = $("#cloud-model-input");
    const protoSel = $("#cloud-protocol-select");
    const exactSw = $("#cloud-exact-url-switch");
    if (!previewEl || !urlInput) return;
    const raw = (urlInput.value || "").trim();
    if (!raw) {
      previewEl.hidden = true;
      previewEl.textContent = "";
      return;
    }
    const modelVal = (modelInput?.value || "gpt-image-1").trim() || "gpt-image-1";
    const isExact = Boolean(exactSw?.checked) || raw.endsWith("#");
    const clean = raw.replace(/#$/, "").replace(/\/+$/, "");
    let finalUrl = clean;
    if (!isExact) {
      const effProto = _resolvePreviewCloudProto(clean, modelVal, protoSel?.value || "auto");
      const suffixMap = {
        openai_edits: "/v1/images/edits",
        openai_generations: "/v1/images/generations",
        openai_chat: "/v1/chat/completions",
        gemini_native: `/v1beta/models/${encodeURIComponent(modelVal.replace(/^models\//, ""))}:generateContent`,
        dashscope_image: /qwen-image|wan2\.6-image|edit/i.test(modelVal)
          ? "/api/v1/services/aigc/multimodal-generation/generation"
          : "/api/v1/services/aigc/text2image/image-synthesis",
        bfl_flux: `/v1/${modelVal.replace(/^\/+/, "")}`,
        fal_queue: `/${modelVal.replace(/^\/+/, "")}`,
        comfyui: "/prompt",
        pollinations: clean.toLowerCase().includes("gen.pollinations.ai") ? "/image/{prompt}" : "/prompt/{prompt}",
      };
      const suf = suffixMap[effProto] || "/v1/images/edits";
      try {
        const u = new URL(clean);
        let bp = u.pathname.replace(/\/{2,}/g, "/").replace(/\/+$/, "");
        const verMatch = suf.match(/^((?:\/api)?\/v\d+(?:(?:alpha|beta)\d*)?)(\/.*)$/i);
        if (bp.toLowerCase().endsWith(suf.toLowerCase())) {
          u.pathname = bp;
        } else if (verMatch && bp.toLowerCase().endsWith(verMatch[1].toLowerCase())) {
          u.pathname = `${bp}${verMatch[2]}`;
        } else if (verMatch && verMatch[1].toLowerCase() === "/v1" && /\/v\d+(?:(?:alpha|beta)\d*)?$/i.test(bp)) {
          u.pathname = `${bp}${verMatch[2]}`;
        } else {
          u.pathname = `${bp}${suf}`;
        }
        u.pathname = u.pathname.replace(/\/{2,}/g, "/");
        finalUrl = u.toString();
      } catch {
        finalUrl = `${clean}${suf}`;
      }
    }
    previewEl.textContent = `实际请求预览：${finalUrl}`;
    previewEl.hidden = false;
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
    const mode = serverSettings.local_backend_mode || "auto";
    $$("#setting-local-engine-seg .mini-seg-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.localEngine === mode);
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
    if (cloudProto) _setSelectValueSafe(cloudProto, serverSettings.cloud_protocol || "auto", "auto");
    if (cloudUrl) cloudUrl.value = serverSettings.cloud_api_base || "";
    if (cloudModel) cloudModel.value = serverSettings.cloud_model || "gpt-image-1";
    if (cloudAuth) _setSelectValueSafe(cloudAuth, serverSettings.cloud_auth_mode || "auto", "auto");
    if (cloudPool) _setSelectValueSafe(cloudPool, serverSettings.cloud_key_pool_mode || "client_rotate", "client_rotate");
    if (cloudBackup) cloudBackup.value = serverSettings.cloud_backup_base || "";
    if (cloudExact) cloudExact.checked = Boolean(serverSettings.cloud_exact_url);
    if (allowLan) allowLan.checked = Boolean(serverSettings.allow_private_cloud_relay);
    if (vAllowLan) vAllowLan.checked = Boolean(serverSettings.allow_private_cloud_relay);
    updateCloudEndpointPreview();
    if (cloudKey) {
      cloudKey.value = "";
      cloudKey.placeholder = serverSettings.cloud_api_key_set
        ? `已配置密钥（${serverSettings.cloud_api_key_masked}），留空则保持不变`
        : "请输入 API Key（未配置）";
    }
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
    $("#setting-gpu-status-text").textContent = `${statusTextBase}${igpuInlineWarn}`;

    const badge = $("#setting-local-badge");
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
          probs.push(...(doc?.problems || []));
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
        const list = needSdcppInstall ? (sdModels?.checklist || []) : (doc?.checklist || []);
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

    $("#setting-data-dir-pill").textContent = environment.data_dir || "_local/studio_data";

    $("#onboard-scan-gpu").textContent = primaryGpu.detected
      ? `${primaryGpu.name} · ${primaryGpu.vram_gb && !primaryGpu.vram_capped_4gb ? `${primaryGpu.vram_gb} GB` : "Vulkan 兼容"}${ramNote}`
      : `无可用显卡${ramNote}`;
    $("#onboard-scan-disk").textContent = `${disk.recommended_drive || "默认目录"}（剩余 ${disk.recommended_free_gb ?? "--"} GB）`;
    const scanEng = $("#onboard-scan-engine");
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

    if (doHydrateLocal) hydrateLocalEngineInputsFromSettings();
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
      sel.textContent = "";
      providers.forEach((p) => {
        const opt = document.createElement("option");
        opt.value = p.id;
        opt.textContent = p.label || p.id;
        sel.appendChild(opt);
      });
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
      if (customModelInput) {
        customModelInput.value = "";
        customModelInput.hidden = true;
      }
      const dialectReset = $("#video-dialect-select");
      if (dialectReset) dialectReset.value = "auto";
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
      dialectSel.value = keepModel ? (serverSettings.video_dialect || "auto") : "auto";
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
    if (!provSel) return;
    if (serverSettings.video_provider) provSel.value = serverSettings.video_provider;
    if (urlInput) urlInput.value = serverSettings.video_api_base || getVideoProviderMeta(provSel.value)?.default_api_base || "";
    syncVideoSettingsProviderControls({ keepBase: true, keepModel: true });
    if (dialectSel && provSel.value === "openai_video") dialectSel.value = serverSettings.video_dialect || "auto";
    if (authSel) authSel.value = serverSettings.video_auth_mode || "auto";
    if (poolSel) poolSel.value = serverSettings.video_key_pool_mode || "client_rotate";
    if (backupInput) backupInput.value = serverSettings.video_backup_base || "";
    if (exactSw) exactSw.checked = Boolean(serverSettings.video_exact_url);
    if (vLanSw) vLanSw.checked = Boolean(serverSettings.allow_private_cloud_relay);
    if (keyInput) {
      keyInput.value = "";
      keyInput.placeholder = serverSettings.video_api_key_set
        ? `已配置密钥（${serverSettings.video_api_key_masked}），留空则保持不变`
        : "请输入视频 API Key（未配置）";
    }
    if (clearBtn) clearBtn.hidden = !serverSettings.video_api_key_set;
    if (ffInput) {
      ffInput.value = serverSettings.saved_ffmpeg_path || "";
      ffInput.placeholder = environment?.ffmpeg_path
        ? `自动检测到：${environment.ffmpeg_path}`
        : "留空自动探测本机 FFmpeg";
    }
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
    $("#chat-channel-label").textContent = info.short;
    $("#wb-channel-select").value = state.channel;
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
        const preset = scoped.find((p) => p.id === state.scenePresetId);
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
    if (!strip) return;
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
    if (state.styleMode === "world") {
      styleThumb.src = world.board_path;
      styleThumb.hidden = false;
      styleLabel.textContent = world.name;
      $("#custom-style-inline").hidden = true;
    } else if (state.styleMode === "custom") {
      styleThumb.hidden = true;
      styleLabel.textContent = state.customStyleText ? state.customStyleText.slice(0, 8) : "自定义风格";
      $("#custom-style-inline").hidden = state.creationType === "sticker";
    } else {
      if (state.styleRefUrl) {
        styleThumb.src = safeAssetUrl(state.styleRefUrl);
        styleThumb.hidden = false;
        styleLabel.textContent = state.styleRefName ? state.styleRefName.slice(0, 8) : "风格参考图";
      } else {
        styleThumb.hidden = true;
        styleLabel.textContent = "未选参考图";
      }
      $("#custom-style-inline").hidden = true;
    }

    // Sync BOTH Workbench style tabs AND Chat style popover tabs + ARIA!
    $$("[data-wb-style-mode]").forEach((b) => {
      const active = b.dataset.wbStyleMode === state.styleMode;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    });
    $("#wb-style-world-box").hidden = state.styleMode !== "world";
    $("#wb-style-custom-box").hidden = state.styleMode !== "custom";
    $("#wb-style-ref-box").hidden = state.styleMode !== "ref";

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
      if (!info || !info.enabled || !info.hasUpdate || !info.latest || !info.url) return;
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
          window.pywebview.api.open_release_page(info.url);
        } else {
          window.open(info.url, "_blank", "noopener");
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

