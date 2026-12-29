import { $, escapeHtml, fetchJson, formatBytes, isAdmin, showToast, state } from "./state.js?v=1.25.1";
import { closeGuideModal, handleAuthExpired, loadIntakeState, openGuideModal, switchView, syncIntakeUI } from "./auth.js?v=1.25.1";
import { loadProducts } from "./products.js?v=1.25.1";
import { loadJobs } from "./tasks_done.js?v=1.25.1";

/**
 * 板块 1：新建复刻任务（视频上传 H.265 转码预览、时长校验、产品选择、音效与备注模板）。
 */

export function renderCreateProducts() {
  const grid = $("createProductGrid");
  const searchEl = $("inpCreateProdSearch");
  if (searchEl) {
    searchEl.classList.toggle("hidden", state.products.length <= 4);
  }
  const q = state.createProdQuery.trim().toLowerCase();
  const filtered = q
    ? state.products.filter((p) => `${p.name} ${p.category || ""}`.toLowerCase().includes(q))
    : state.products;

  const cards = [];

  if (state.tempProductFile && state.tempProductUrl) {
    cards.push(`
      <div class="prod-pick selected" title="${escapeHtml(state.tempProductFile.name)}">
        <img class="prod-pick-img" src="${state.tempProductUrl}" alt="临时产品" />
        <div class="prod-pick-name">${escapeHtml(state.tempProductFile.name)}</div>
        <button type="button" class="icon-close" id="btnRemoveTempProd" title="取消">×</button>
      </div>
    `);
  }

  for (const p of filtered) {
    const selected = !state.tempProductFile && state.selectedProductId === p.product_id;
    cards.push(`
      <button type="button" class="prod-pick ${selected ? "selected" : ""}" data-pid="${escapeHtml(p.product_id)}" title="${escapeHtml(p.name)}${p.category ? ` (${escapeHtml(p.category)})` : ""}${p.size_spec ? ` · 尺寸：${escapeHtml(p.size_spec)}` : " · 待补尺寸"}${p.has_sfx ? " · 已绑定专属音效" : ""}">
        <img class="prod-pick-img" src="/api/remake/products/${encodeURIComponent(p.product_id)}/image" alt="${escapeHtml(p.name)}" loading="lazy" />
        ${p.has_sfx ? `<span class="prod-pick-sfx-badge" title="${escapeHtml(p.sfx_label || "专属音效")}">🔊</span>` : ""}
        <div class="prod-pick-name">${escapeHtml(p.name)}</div>
        <span class="check-dot">✓</span>
      </button>
    `);
  }

  cards.push(`
    <button type="button" class="prod-pick prod-pick-upload" id="btnPickTempProd">
      <span style="font-size:20px;line-height:1;">+</span>
      <span style="font-size:12px;">临时上传</span>
    </button>
  `);

  grid.innerHTML = cards.join("");

  $("tempProductSpecBox")?.classList.toggle("hidden", !state.tempProductFile);
  syncCreateProductSizeBar();

  $("btnPickTempProd")?.addEventListener("click", () => $("inpTempProduct").click());
  $("btnRemoveTempProd")?.addEventListener("click", (e) => {
    e.stopPropagation();
    clearTempProduct();
    renderCreateProducts();
  });

  grid.querySelectorAll("[data-pid]").forEach((btn) => {
    btn.addEventListener("click", () => {
      clearTempProduct();
      state.selectedProductId = btn.dataset.pid || "";
      renderCreateProducts();
      syncCreateProductSfxBar();
    });
  });
  syncCreateProductSfxBar();
}

export function syncCreateProductSizeBar() {
  const bar = $("createProductSizeBar");
  const txt = $("createProductSizeText");
  const btnEdit = $("btnEditSelectedProdSize");
  const quickRow = $("quickSelectedProdSizeRow");
  const quickInp = $("inpQuickSelectedProdSize");
  if (!bar || !txt) return;
  const prod = getSelectedLibraryProduct();
  if (!prod) {
    bar.classList.add("hidden");
    quickRow?.classList.add("hidden");
    return;
  }
  const sz = (prod.size_spec || "").trim();
  bar.classList.remove("hidden");
  if (sz) {
    bar.classList.remove("missing");
    txt.textContent = `📐 已关联产品真实尺寸：${sz}（AI 写每镜提示词时将自动锁死比例）`;
    quickRow?.classList.add("hidden");
    btnEdit?.classList.add("hidden");
  } else {
    bar.classList.add("missing");
    txt.textContent = "⚠️ 该产品未填真实尺寸：";
    if (quickRow) quickRow.classList.remove("hidden");
    if (quickInp && quickInp.dataset.pid !== prod.product_id) {
      quickInp.dataset.pid = prod.product_id;
      quickInp.value = "";
    }
    btnEdit?.classList.remove("hidden");
  }
}

export function clearTempProductSfx() {
  state.tempProductSfxFile = null;
  if (state.tempProductSfxUrl) {
    URL.revokeObjectURL(state.tempProductSfxUrl);
    state.tempProductSfxUrl = "";
  }
  const inp = $("inpTempProductSfx");
  if (inp) inp.value = "";
}

export function getSelectedLibraryProduct() {
  if (state.tempProductFile || !state.selectedProductId) return null;
  return state.products.find((x) => x.product_id === state.selectedProductId) || null;
}

export function syncCreateProductSfxBar() {
  const bar = $("createProductSfxBar");
  const label = $("createProductSfxLabel");
  const audioEl = $("createProductSfxPreview");
  const btnPick = $("btnPickTempSfx");
  const btnClear = $("btnClearTempSfx");
  if (!bar || !label || !audioEl) return;

  const prod = getSelectedLibraryProduct();
  const hasTempSfx = Boolean(state.tempProductSfxFile);
  const hasBoundSfx = Boolean(prod && prod.has_sfx);
  const showBar = hasTempSfx || hasBoundSfx || state.audioMode === "product_sfx";
  bar.classList.toggle("hidden", !showBar);
  if (!showBar) {
    audioEl.pause();
    audioEl.removeAttribute("src");
    audioEl.classList.add("hidden");
    return;
  }

  if (hasTempSfx) {
    label.textContent = `🔊 本次临时专属音效：${state.tempProductSfxFile.name}`;
    if (audioEl.dataset.curSrc !== state.tempProductSfxUrl) {
      audioEl.src = state.tempProductSfxUrl;
      audioEl.dataset.curSrc = state.tempProductSfxUrl;
    }
    audioEl.classList.remove("hidden");
    if (btnPick) btnPick.textContent = "更换音效";
    btnClear?.classList.remove("hidden");
  } else if (hasBoundSfx) {
    const durTxt = prod.sfx_duration_sec ? ` (${prod.sfx_duration_sec}s)` : "";
    label.textContent = `🔊 已关联产品专属音效：${prod.sfx_label || prod.name}${durTxt}`;
    const url = `/api/remake/products/${encodeURIComponent(prod.product_id)}/sfx?t=${encodeURIComponent(prod.updated_at || "")}`;
    if (audioEl.dataset.curSrc !== url) {
      audioEl.src = url;
      audioEl.dataset.curSrc = url;
    }
    audioEl.classList.remove("hidden");
    if (btnPick) btnPick.textContent = "临时替换音效";
    btnClear?.classList.add("hidden");
  } else {
    label.textContent = "🔊 当前所选产品未绑定专属音效：请点击右侧上传干声/短视频，或去产品库永久绑定";
    audioEl.pause();
    audioEl.removeAttribute("src");
    audioEl.dataset.curSrc = "";
    audioEl.classList.add("hidden");
    if (btnPick) btnPick.textContent = "上传产品音效";
    btnClear?.classList.add("hidden");
  }
}

export function isLikelyVideoFile(file) {
  if (!file) return false;
  if (file.type && file.type.startsWith("video/")) return true;
  return /\.(mp4|mov|m4v|webm|mkv|avi|flv|ts|wmv|3gp)$/i.test(file.name || "");
}

export function createLocalVideoUrl(file) {
  // Windows 上 .mov 或无 MIME 的 .mp4 直接传给 <video> 容易无法识别，改用 video/mp4 Blob 包装可原生播放 H.264 MOV
  const name = file.name || "";
  const isMp4Family = /\.(mp4|mov|m4v)$/i.test(name);
  const needsMp4Mime =
    isMp4Family &&
    (!file.type || file.type === "video/quicktime" || file.type === "application/octet-stream");
  if (needsMp4Mime) {
    return URL.createObjectURL(new Blob([file], { type: "video/mp4" }));
  }
  return URL.createObjectURL(file);
}

export function setVideoPreviewNotice(title, detail = "") {
  const box = $("videoPreviewNotice");
  if (!box) return;
  if (!title) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  box.innerHTML = `<strong>${escapeHtml(title)}</strong>${detail ? `<span>${escapeHtml(detail)}</span>` : ""}`;
  box.classList.remove("hidden");
}

export function setVideoLimitError(msg = "") {
  const box = $("videoDurationError");
  if (!box) return;
  if (!msg) {
    box.classList.add("hidden");
    box.textContent = "";
    return;
  }
  box.textContent = msg;
  box.classList.remove("hidden");
}

export function isVideoDurationExceeded(durationSec) {
  const limit = Number(state.maxVideoDurationSec) || 0;
  if (limit <= 0) return false;
  const dur = Number(durationSec);
  return Number.isFinite(dur) && dur > limit + 0.5;
}

export function rejectOversizedVideo(durationSec, customMsg = "") {
  const limit = Number(state.maxVideoDurationSec) || 30;
  const msg =
    customMsg ||
    `参考视频时长为 ${Number(durationSec).toFixed(1)} 秒，超过 ${limit} 秒限制，请先裁剪至 ${limit} 秒以内再上传。`;
  clearVideoFile();
  setVideoLimitError(msg);
  showToast(msg);
}

export async function requestCompatibleVideoPreview(file, token) {
  if (token !== state.videoPreviewToken || state.videoFallbackTried) return;
  state.videoFallbackTried = true;
  setVideoPreviewNotice(
    "正在生成 Windows 兼容预览...",
    "该视频为 H.265/MOV 或特殊编码，正在用服务端 FFmpeg 转码预览（文件已选中，可直接点下方「提交制作」）"
  );
  try {
    const fd = new FormData();
    fd.append("file", file, file.name || "video.mp4");
    const resp = await fetch("/api/remake/preview-video", { method: "POST", body: fd });
    if (resp.status === 400) {
      const errData = await resp.json().catch(() => ({}));
      if (token !== state.videoPreviewToken) return;
      rejectOversizedVideo(0, errData.detail || `参考视频时长超过 ${state.maxVideoDurationSec || 30} 秒限制，请先裁剪后再上传。`);
      return;
    }
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
    const compatBlob = await resp.blob();
    if (token !== state.videoPreviewToken) return;
    if (!compatBlob || compatBlob.size < 256) {
      throw new Error("预览流为空");
    }
    if (state.videoPreviewUrl) {
      URL.revokeObjectURL(state.videoPreviewUrl);
    }
    state.videoPreviewUrl = URL.createObjectURL(compatBlob);
    const preview = $("videoLocalPreview");
    preview.src = state.videoPreviewUrl;
    preview.load();
    setVideoPreviewNotice("");
    showToast("已自动转为兼容预览（提交仍使用原片画质）");
  } catch {
    if (token !== state.videoPreviewToken) return;
    setVideoPreviewNotice(
      "视频已选中，当前浏览器暂不支持直接预览该编码",
      `${file.name} (${formatBytes(file.size)}) · 可直接点击下方「提交制作」，后端 FFmpeg 支持完整解码`
    );
  }
}

export function setVideoFile(file) {
  if (!file) return;
  if (!isLikelyVideoFile(file)) {
    showToast("请上传视频文件（支持 MP4 / MOV / MKV 等格式）");
    return;
  }
  setVideoLimitError("");
  if (state.videoPreviewUrl) {
    URL.revokeObjectURL(state.videoPreviewUrl);
    state.videoPreviewUrl = "";
  }
  state.videoPreviewToken += 1;
  const token = state.videoPreviewToken;
  state.videoFallbackTried = false;
  state.videoFile = file;
  state.videoDurationSec = 0;
  state.videoPreviewUrl = createLocalVideoUrl(file);

  $("videoFileName").textContent = `${file.name} (${formatBytes(file.size)})`;
  setVideoPreviewNotice("");
  $("videoPlaceholder").classList.add("hidden");
  $("videoSelected").classList.remove("hidden");

  const preview = $("videoLocalPreview");
  preview.onloadedmetadata = () => {
    if (token !== state.videoPreviewToken) return;
    const dur = Number(preview.duration);
    if (Number.isFinite(dur) && dur > 0) {
      if (isVideoDurationExceeded(dur)) {
        rejectOversizedVideo(dur);
        return;
      }
      state.videoDurationSec = dur;
      $("videoFileName").textContent = `${file.name} (${formatBytes(file.size)} · ${dur.toFixed(1)} 秒)`;
    }
    // Windows 浏览器遇到 H.265/HEVC 常出现“有音轨但无画面”（videoWidth === 0）
    if (preview.videoWidth === 0 || preview.videoHeight === 0) {
      requestCompatibleVideoPreview(file, token);
      return;
    }
    setVideoPreviewNotice("");
    if (preview.readyState < 2 && preview.duration > 0.1) {
      try {
        preview.currentTime = Math.min(0.1, preview.duration / 10);
      } catch {
        // ignore seek before buffered
      }
    }
  };
  preview.onloadeddata = () => {
    if (token !== state.videoPreviewToken) return;
    if (preview.videoWidth > 0 && preview.videoHeight > 0) {
      setVideoPreviewNotice("");
    }
  };
  preview.onerror = () => {
    if (token !== state.videoPreviewToken) return;
    requestCompatibleVideoPreview(file, token);
  };

  preview.src = state.videoPreviewUrl;
  preview.load();
}

export function clearVideoFile() {
  state.videoPreviewToken += 1;
  state.videoFallbackTried = false;
  if (state.videoPreviewUrl) {
    URL.revokeObjectURL(state.videoPreviewUrl);
    state.videoPreviewUrl = "";
  }
  state.videoFile = null;
  state.videoDurationSec = 0;
  $("inpVideo").value = "";
  const preview = $("videoLocalPreview");
  preview.onloadedmetadata = null;
  preview.onloadeddata = null;
  preview.onerror = null;
  preview.pause();
  preview.removeAttribute("src");
  preview.load();
  setVideoPreviewNotice("");
  setVideoLimitError("");
  $("videoSelected").classList.add("hidden");
  $("videoPlaceholder").classList.remove("hidden");
}

export function setTempProduct(file) {
  if (!file) return;
  if (state.tempProductUrl) {
    URL.revokeObjectURL(state.tempProductUrl);
  }
  state.tempProductFile = file;
  state.selectedProductId = "";
  state.tempProductUrl = URL.createObjectURL(file);
  renderCreateProducts();
}

export function clearTempProduct() {
  if (state.tempProductUrl) {
    URL.revokeObjectURL(state.tempProductUrl);
  }
  state.tempProductFile = null;
  state.tempProductUrl = "";
  $("inpTempProduct").value = "";
  if ($("inpTempProdSize")) $("inpTempProdSize").value = "";
  $("tempProductSpecBox")?.classList.add("hidden");
}

export function buildAutoJobTitle() {
  let prodName = "";
  if (state.tempProductFile) {
    prodName = (state.tempProductFile.name || "").replace(/\.[^.]+$/, "").trim();
  } else if (state.selectedProductId) {
    const prod = state.products.find((p) => p.product_id === state.selectedProductId);
    prodName = (prod?.name || "").trim();
  }
  const modeLabel = state.mode === "remix" ? "去重二创" : "纯换品";
  const now = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  const stamp = `${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}`;
  const videoStem = (state.videoFile?.name || "").replace(/\.[^.]+$/, "").trim();
  const base = prodName ? prodName.slice(0, 22) : videoStem.slice(0, 22) || "视频复刻";
  return `${base} · ${modeLabel} · ${stamp}`;
}

export function uploadJobWithProgress(formData, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/remake/jobs");
    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable && typeof onProgress === "function") {
        onProgress(Math.min(100, Math.round((ev.loaded / ev.total) * 100)), ev.loaded, ev.total);
      }
    };
    xhr.onload = () => {
      let data = {};
      try {
        data = xhr.responseText ? JSON.parse(xhr.responseText) : {};
      } catch {
        data = {};
      }
      if (xhr.status === 401) {
        handleAuthExpired();
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(data);
      } else {
        reject(new Error(data.detail || `提交失败 (${xhr.status})`));
      }
    };
    xhr.onerror = () => reject(new Error("网络中断，请重试"));
    xhr.send(formData);
  });
}

export function setCreateMode(mode) {
  state.mode = mode === "remix" ? "remix" : "swap";
  document.querySelectorAll(".mode-card").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === state.mode);
  });
}

export function setAudioMode(audioMode) {
  const valid = ["auto", "preserve_source", "product_sfx", "ai_generated"].includes(audioMode) ? audioMode : "auto";
  state.audioMode = valid;
  document.querySelectorAll(".audio-mode-card").forEach((b) => {
    b.classList.toggle("active", b.dataset.audioMode === valid);
  });
  $("audioDedupeRow")?.classList.toggle("hidden", valid === "ai_generated");
  syncCreateProductSfxBar();
}

export function bindCreateEvents() {
  $("btnOpenGuideTop")?.addEventListener("click", openGuideModal);
  $("btnOpenGuideStep3")?.addEventListener("click", openGuideModal);
  $("createGuideBanner")?.addEventListener("click", openGuideModal);
  $("createGuideBanner")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      openGuideModal();
    }
  });
  $("btnCloseGuideModal")?.addEventListener("click", closeGuideModal);
  $("btnConfirmGuideModal")?.addEventListener("click", closeGuideModal);
  $("guideModal")?.addEventListener("click", (e) => {
    if (e.target === $("guideModal")) closeGuideModal();
  });
  document.querySelectorAll(".guide-tpl-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tplMode = btn.dataset.tplMode || "swap";
      const tplNote = btn.dataset.tplNote || "";
      setCreateMode(tplMode);
      const noteEl = $("inpNote");
      if (noteEl) {
        noteEl.value = tplNote;
        noteEl.focus();
      }
      closeGuideModal();
      showToast(`已套用「${tplMode === "remix" ? "去重二创" : "纯换品"}」备注模板，可按需微调`);
    });
  });

  // 管理员一键暂停 / 恢复接单开关
  $("btnToggleIntake")?.addEventListener("click", async () => {
    if (!isAdmin()) return;
    const nextPaused = !Boolean(state.intake?.paused);
    let reason = "";
    if (nextPaused) {
      const input = window.prompt(
        "暂停前端新任务接单提示文案（留空使用默认提示）：",
        state.intake?.reason || "当前排队任务较多，已临时暂停前端新任务接单；已有任务继续正常渲染，已完成成片可正常预览与下载。"
      );
      if (input === null) return;
      reason = input.trim();
    } else if (!window.confirm("确定恢复前端新任务接单吗？")) {
      return;
    }
    try {
      const res = await fetchJson("/api/remake/intake", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ paused: nextPaused, reason }),
      });
      state.intake = { paused: Boolean(res.paused), reason: String(res.reason || "") };
      syncIntakeUI();
      showToast(state.intake.paused ? "已暂停前端新任务接单" : "已恢复前端新任务接单");
    } catch (err) {
      showToast(err.message);
    }
  });

  // 防止文件拖到上传区边缘时浏览器直接整页打开本地视频
  window.addEventListener("dragover", (e) => e.preventDefault());
  window.addEventListener("drop", (e) => {
    if (!e.target.closest("#videoDropzone")) {
      e.preventDefault();
    }
  });

  // 新建复刻：视频上传
  const dz = $("videoDropzone");
  dz.addEventListener("click", (e) => {
    if (e.target.closest("button") || e.target.tagName === "VIDEO" || e.target.tagName === "INPUT") return;
    $("inpVideo").click();
  });
  dz.addEventListener("dragover", (e) => {
    e.preventDefault();
    dz.classList.add("dragover");
  });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("dragover");
    const f = e.dataTransfer?.files?.[0];
    if (f) setVideoFile(f);
  });
  $("inpVideo").addEventListener("change", (e) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    if (f) setVideoFile(f);
  });
  $("btnClearVideo").addEventListener("click", (e) => {
    e.stopPropagation();
    clearVideoFile();
  });

  // 临时产品上传
  $("inpTempProduct").addEventListener("change", (e) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    if (f) setTempProduct(f);
  });

  // 复刻方式选择
  document.querySelectorAll(".mode-card").forEach((btn) => {
    btn.addEventListener("click", () => {
      setCreateMode(btn.dataset.mode || "swap");
    });
  });

  // 音频处理方式选择 & 临时产品专属音效上传
  document.querySelectorAll(".audio-mode-card").forEach((btn) => {
    btn.addEventListener("click", () => {
      setAudioMode(btn.dataset.audioMode || "auto");
    });
  });
  $("btnPickTempSfx")?.addEventListener("click", () => $("inpTempProductSfx")?.click());
  $("inpTempProductSfx")?.addEventListener("change", (e) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    if (!f) return;
    clearTempProductSfx();
    state.tempProductSfxFile = f;
    state.tempProductSfxUrl = URL.createObjectURL(f);
    syncCreateProductSfxBar();
  });
  $("btnClearTempSfx")?.addEventListener("click", () => {
    clearTempProductSfx();
    syncCreateProductSfxBar();
  });

  // 新建页与产品库搜索/分类筛选
  $("inpCreateProdSearch")?.addEventListener("input", (e) => {
    state.createProdQuery = e.target.value;
    renderCreateProducts();
  });

  // 视频配音工作台联动开关
  $("chkAutoDubbing")?.addEventListener("change", (e) => {
    $("autoDubbingOptions")?.classList.toggle("hidden", !e.target.checked);
  });

  // 提交复刻任务（支持实时上传进度百分比、自定义标题、临时产品同步入库）
  $("submitForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const latestIntake = await loadIntakeState();
    if (latestIntake?.paused) {
      showToast(latestIntake.reason || "当前已暂停接单，请稍后再试");
      return;
    }
    if (!state.videoFile) {
      showToast("请先上传参考视频");
      return;
    }
    if (isVideoDurationExceeded(state.videoDurationSec)) {
      rejectOversizedVideo(state.videoDurationSec);
      return;
    }
    if (!state.tempProductFile && !state.selectedProductId) {
      showToast("请选择一个产品，或临时上传产品图");
      return;
    }
    const tempSizeSpec = state.tempProductFile ? ($("inpTempProdSize")?.value.trim() || "") : "";
    if (state.tempProductFile && !tempSizeSpec) {
      showToast("请填写临时产品的真实尺寸说明（如：直径约 15cm，成年人单手可握），防止成片产品忽大忽小");
      $("inpTempProdSize")?.focus();
      return;
    }

    const btn = $("btnSubmit");
    const progWrap = $("uploadProgressWrap");
    const progLabel = $("uploadProgressLabel");
    const progPct = $("uploadProgressPct");
    const progFill = $("uploadProgressFill");
    const saveTempToLib = Boolean(state.tempProductFile && $("chkSaveTempProd")?.checked);

    btn.dataset.uploading = "1";
    btn.disabled = true;
    btn.textContent = "上传中 0%...";
    progWrap?.classList.remove("hidden");
    if (progLabel) progLabel.textContent = `正在上传参考视频 (${formatBytes(state.videoFile.size)})...`;
    if (progPct) progPct.textContent = "0%";
    if (progFill) progFill.style.width = "0%";

    try {
      const fd = new FormData();
      fd.append("reference_video", state.videoFile);
      const selectedLibProd = getSelectedLibraryProduct();
      const quickLibSize = !state.tempProductFile && selectedLibProd && !selectedLibProd.size_spec
        ? ($("inpQuickSelectedProdSize")?.value.trim() || "")
        : "";
      if (state.tempProductFile) {
        fd.append("product_image", state.tempProductFile);
        if (tempSizeSpec) {
          fd.append("product_size_spec", tempSizeSpec);
        }
        if (saveTempToLib) {
          fd.append("save_to_library", "true");
        }
      } else {
        fd.append("product_id", state.selectedProductId);
        if (quickLibSize) {
          fd.append("product_size_spec", quickLibSize);
          fetchJson(`/api/remake/products/${encodeURIComponent(state.selectedProductId)}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ size_spec: quickLibSize }),
          })
            .then(() => loadProducts())
            .catch(() => {});
        }
      }
      fd.append("mode", state.mode);
      fd.append("audio_mode", state.audioMode);
      fd.append("audio_dedupe", $("chkAudioDedupe")?.checked ? "true" : "false");
      if (state.tempProductSfxFile) {
        fd.append("product_sfx", state.tempProductSfxFile);
      }
      fd.append("title", buildAutoJobTitle());
      fd.append("note", $("inpNote").value.trim());
      const autoDub = Boolean($("chkAutoDubbing")?.checked);
      fd.append("auto_dubbing", autoDub ? "true" : "false");
      if (autoDub) {
        fd.append("auto_dub_style", $("selAutoDubStyle")?.value || "solo_hook");
        fd.append("auto_dub_bg_mode", $("selAutoDubBgMode")?.value || "keep_all");
        fd.append("auto_dub_auto_script", $("chkAutoDubScript")?.checked !== false ? "true" : "false");
      }

      await uploadJobWithProgress(fd, (pct) => {
        if (progPct) progPct.textContent = `${pct}%`;
        if (progFill) progFill.style.width = `${pct}%`;
        if (pct >= 100) {
          if (progLabel) progLabel.textContent = "上传完成，正在创建任务...";
          btn.textContent = "创建任务中...";
        } else {
          btn.textContent = `上传中 ${pct}%...`;
        }
      });

      clearVideoFile();
      clearTempProduct();
      clearTempProductSfx();
      $("inpNote").value = "";
      if ($("chkAutoDubbing")) $("chkAutoDubbing").checked = false;
      $("autoDubbingOptions")?.classList.add("hidden");
      if (saveTempToLib) {
        await loadProducts();
      } else {
        renderCreateProducts();
      }
      await loadJobs();
      switchView("tasks");
      if (autoDub) {
        showToast("任务已提交！成片渲染完成后将自动载入「视频配音」工作台");
      } else {
        showToast(saveTempToLib ? "任务已提交，且产品图已存入公司产品库" : "任务已提交，正在排队切镜");
      }
    } catch (err) {
      showToast(`提交失败：${err.message}`);
    } finally {
      delete btn.dataset.uploading;
      progWrap?.classList.add("hidden");
      syncIntakeUI();
    }
  });
}
