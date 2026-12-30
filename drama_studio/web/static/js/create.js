import { $, escapeHtml, fetchJson, formatBytes, isAdmin, showToast, state } from "./state.js?v=1.29.0";
import { closeGuideModal, handleAuthExpired, loadIntakeState, openGuideModal, switchView, syncIntakeUI } from "./auth.js?v=1.29.0";
import { loadProducts } from "./products.js?v=1.29.0";
import { loadJobs } from "./tasks_done.js?v=1.29.0";

/**
 * 板块 1：新建复刻任务（视频上传 H.265 转码预览、时长校验、产品选择、音效与备注模板）。
 */

export function renderCreateProducts() {
  const grid = $("createProductGrid");
  const searchEl = $("inpCreateProdSearch");
  const expandBtn = $("btnToggleMoreCreateProds");
  if (searchEl) {
    searchEl.classList.toggle("hidden", state.productAction === "keep_ref_product" || state.products.length <= 4);
  }
  const q = state.createProdQuery.trim().toLowerCase();
  const filtered = q
    ? state.products.filter((p) => `${p.name} ${p.category || ""}`.toLowerCase().includes(q))
    : state.products;

  // 默认紧凑显示前 7 款 +「+ 临时上传」刚好凑齐 2 排 8 格，绝不把页面撑长；若已选产品排在后面则自动前置显示
  const collapsedLimit = state.tempProductFile ? 6 : 7;
  let displayList = filtered;
  const canCollapse = !q && filtered.length > collapsedLimit;
  if (canCollapse && !state.createProdExpanded) {
    displayList = filtered.slice(0, collapsedLimit);
    if (!state.tempProductFile && state.selectedProductId && !displayList.some((x) => x.product_id === state.selectedProductId)) {
      const picked = filtered.find((x) => x.product_id === state.selectedProductId);
      if (picked) {
        displayList = [picked, ...displayList.slice(0, Math.max(0, collapsedLimit - 1))];
      }
    }
  }
  if (expandBtn) {
    if (canCollapse) {
      expandBtn.classList.remove("hidden");
      expandBtn.textContent = state.createProdExpanded
        ? `收起产品列表（共 ${filtered.length} 款）`
        : `展开全部 ${filtered.length} 款产品`;
    } else {
      expandBtn.classList.add("hidden");
    }
  }
  grid?.classList.toggle("expanded", Boolean((canCollapse && state.createProdExpanded) || (q && filtered.length > 7)));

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

  for (const p of displayList) {
    const selected = !state.tempProductFile && state.selectedProductId === p.product_id;
    cards.push(`
      <button type="button" class="prod-pick ${selected ? "selected" : ""}" data-pid="${escapeHtml(p.product_id)}" title="${escapeHtml(p.name)}${p.category ? ` (${escapeHtml(p.category)})` : ""}${p.size_spec ? ` · 尺寸：${escapeHtml(p.size_spec)}` : " · 待补尺寸"}${p.has_sfx ? " · 已绑定专属音效" : ""}">
        <img class="prod-pick-img" src="/api/remake/products/${encodeURIComponent(p.product_id)}/image?thumb=1&v=${encodeURIComponent(p.updated_at || "1")}" alt="${escapeHtml(p.name)}" decoding="async" loading="lazy" />
        ${p.has_sfx ? `<span class="prod-pick-sfx-badge" title="${escapeHtml(p.sfx_label || "专属音效")}">音效</span>` : ""}
        <div class="prod-pick-name">${escapeHtml(p.name)}</div>
        <span class="check-dot"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg></span>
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
    txt.textContent = `已关联真实尺寸：${sz}（AI 写词自动锁死比例）`;
    quickRow?.classList.add("hidden");
    btnEdit?.classList.add("hidden");
  } else {
    bar.classList.add("missing");
    txt.textContent = "该产品待补真实尺寸：";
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
    label.textContent = `本次临时专属音效：${state.tempProductSfxFile.name}`;
    if (audioEl.dataset.curSrc !== state.tempProductSfxUrl) {
      audioEl.src = state.tempProductSfxUrl;
      audioEl.dataset.curSrc = state.tempProductSfxUrl;
    }
    audioEl.classList.remove("hidden");
    if (btnPick) btnPick.textContent = "更换音效";
    btnClear?.classList.remove("hidden");
  } else if (hasBoundSfx) {
    const durTxt = prod.sfx_duration_sec ? ` (${prod.sfx_duration_sec}s)` : "";
    label.textContent = `已关联产品专属音效：${prod.sfx_label || prod.name}${durTxt}`;
    const url = `/api/remake/products/${encodeURIComponent(prod.product_id)}/sfx?t=${encodeURIComponent(prod.updated_at || "")}`;
    if (audioEl.dataset.curSrc !== url) {
      audioEl.src = url;
      audioEl.dataset.curSrc = url;
    }
    audioEl.classList.remove("hidden");
    if (btnPick) btnPick.textContent = "临时替换音效";
    btnClear?.classList.add("hidden");
  } else {
    label.textContent = "当前所选产品未绑定专属音效：请点击右侧上传干声/短视频，或去产品库绑定";
    audioEl.pause();
    audioEl.removeAttribute("src");
    audioEl.dataset.curSrc = "";
    audioEl.classList.add("hidden");
    if (btnPick) btnPick.textContent = "上传产品音效";
    btnClear?.classList.add("hidden");
  }
  syncAudioPolicySummary();
}

export function syncAudioPolicySummary() {
  const sumEl = $("audioPolicySummaryText");
  const detailEl = $("audioPolicyDetail");
  const toggleLbl = $("audioPolicyToggleLabel");
  const toggleBtn = $("btnToggleAudioPolicy");
  const modeNames = {
    auto: "智能保留原声",
    product_sfx: "融入产品音效",
    preserve_source: "强制保留原声",
    ai_generated: "AI 重做拟音",
  };
  const modeTxt = modeNames[state.audioMode] || "智能保留原声";
  const dedupeTxt =
    state.audioMode === "ai_generated"
      ? "轻 BGM"
      : $("chkAudioDedupe")?.checked !== false
        ? "防判重微调已开启"
        : "原声直出";
  const prod = getSelectedLibraryProduct();
  const sfxExtra = state.tempProductSfxFile
    ? " · 已挂临时音效"
    : prod?.has_sfx
      ? " · 已绑专属音效"
      : "";
  if (sumEl) {
    sumEl.textContent = `${modeTxt} · ${dedupeTxt}${sfxExtra}`;
  }
  const expanded = Boolean(state.createAudioExpanded);
  detailEl?.classList.toggle("hidden", !expanded);
  if (toggleLbl) toggleLbl.textContent = expanded ? "收起" : "展开修改";
  if (toggleBtn) toggleBtn.setAttribute("aria-expanded", expanded ? "true" : "false");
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
  $("videoDropzone")?.classList.add("has-video");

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
  $("videoDropzone")?.classList.remove("has-video");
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
  if (state.productAction === "keep_ref_product") {
    prodName = "";
  } else if (state.tempProductFile) {
    prodName = (state.tempProductFile.name || "").replace(/\.[^.]+$/, "").trim();
  } else if (state.selectedProductId) {
    const prod = state.products.find((p) => p.product_id === state.selectedProductId);
    prodName = (prod?.name || "").trim();
  }
  const modeLabel =
    state.productAction === "keep_ref_product"
      ? state.mode === "remix"
        ? "原品二创"
        : "保原品"
      : state.mode === "remix"
        ? "去重二创"
        : "纯换品";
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

export function setProductAction(action) {
  const valid = ["swap_product", "keep_ref_product", "transforming_swap"].includes(action)
    ? action
    : "swap_product";
  state.productAction = valid;
  document.querySelectorAll("#productActionBar .prod-action-pill[data-prod-action]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.prodAction === valid);
  });
  const isKeep = valid === "keep_ref_product";
  $("keepRefProductBox")?.classList.toggle("hidden", !isKeep);
  $("transformingProductHint")?.classList.toggle("hidden", valid !== "transforming_swap");
  $("createProductPickerWrap")?.classList.toggle("hidden", isKeep);
  $("inpCreateProdSearch")?.classList.toggle("hidden", isKeep || state.products.length <= 4);
  syncNoteRiskWarning();
}

export function syncNoteRiskWarning() {
  const box = $("noteRiskWarning");
  if (!box) return;
  const note = ($("inpNote")?.value || "").trim();
  if (!note) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  const warnings = [];
  if (/(拍摄角度|换机位|改机位|调整机位|切换视角|换视角|改视角|镜头拉近|镜头拉远|改为俯拍|改成俯拍|改为仰拍|改成仰拍|落地窗前)/.test(note)) {
    warnings.push("视频复刻严格沿用原片镜头机位，强行写「改拍摄角度 / 落地窗前」易导致画面畸变或重影，建议只描述新背景环境。");
  }
  if (/(藏獒|藏婪|伯恩山|阿拉斯加|苏俄牧羊犬|大丹犬|高加索犬|圣伯纳|马犬)/.test(note)) {
    warnings.push("替换宠物建议选择与原片体型相近的品种，跨体型换大型犬容易拉偏产品比例。");
  }
  const looksLikeKeepRef =
    state.productAction === "swap_product" &&
    /(不换产品|不更换产品|不替换产品|沿用参考|沿用原片|保持原产品|保留原片.*产品|产品.*保持不变|玩具.*不变|换一个?鞋子.*其他.*不变)/.test(note) &&
    !/(产品换成|换成.*颜色|飞碟球.*换)/.test(note);
  if (looksLikeKeepRef) {
    warnings.push(
      '检测到备注要求保留原片产品，建议切换为「沿用原片产品」防串色：<button type="button" id="btnQuickSwitchKeepRef" class="link-btn">一键切换</button>'
    );
  }
  if (!warnings.length) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  box.innerHTML = warnings.map((w) => `<div class="note-risk-item">${w}</div>`).join("");
  box.classList.remove("hidden");
}

export function setCreateMode(mode) {
  state.mode = mode === "remix" ? "remix" : "swap";
  document.querySelectorAll("#viewCreate .mode-card[data-mode]").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === state.mode);
  });
}

export function setAudioMode(audioMode) {
  const valid = ["auto", "preserve_source", "product_sfx", "ai_generated"].includes(audioMode) ? audioMode : "auto";
  state.audioMode = valid;
  if (valid === "product_sfx") {
    state.createAudioExpanded = true;
  }
  document.querySelectorAll(".audio-mode-card").forEach((b) => {
    b.classList.toggle("active", b.dataset.audioMode === valid);
  });
  $("audioDedupeRow")?.classList.toggle("hidden", valid === "ai_generated");
  syncCreateProductSfxBar();
  syncAudioPolicySummary();
}

export function switchGuideTab(tabName) {
  const cur = ["remake", "dubbing", "imagestudio"].includes(tabName) ? tabName : "remake";
  document.querySelectorAll("#guideModalTabs .guide-tab-btn").forEach((btn) => {
    const isAct = btn.dataset.guideTab === cur;
    btn.classList.toggle("active", isAct);
    btn.setAttribute("aria-selected", isAct ? "true" : "false");
  });
  $("guidePaneRemake")?.classList.toggle("hidden", cur !== "remake");
  $("guidePaneDubbing")?.classList.toggle("hidden", cur !== "dubbing");
  $("guidePaneImageStudio")?.classList.toggle("hidden", cur !== "imagestudio");
}

export function bindCreateEvents() {
  $("btnOpenGuideTop")?.addEventListener("click", () => {
    switchGuideTab("remake");
    openGuideModal();
  });
  $("btnOpenGuideStep3")?.addEventListener("click", () => {
    switchGuideTab("remake");
    openGuideModal();
  });
  $("guideModalTabs")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".guide-tab-btn[data-guide-tab]");
    if (btn) switchGuideTab(btn.dataset.guideTab || "remake");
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

  // 复刻方式选择（仅作用域在 #viewCreate，避免与产品生图模式卡冲突）
  document.querySelectorAll("#viewCreate .mode-card[data-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      setCreateMode(btn.dataset.mode || "swap");
    });
  });

  // 产品处理方式 3 段开关 & 快捷尺寸胶囊 & 备注物理红线实时提醒
  $("productActionBar")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".prod-action-pill[data-prod-action]");
    if (btn) setProductAction(btn.dataset.prodAction || "swap_product");
  });
  $("createProductPickerWrap")?.addEventListener("click", (e) => {
    const chip = e.target.closest(".size-preset-chip[data-size-target]");
    if (!chip) return;
    const targetEl = $(chip.dataset.sizeTarget || "");
    if (targetEl) {
      targetEl.value = chip.dataset.sizeVal || "";
      targetEl.focus();
    }
  });
  $("inpNote")?.addEventListener("input", () => syncNoteRiskWarning());
  $("noteRiskWarning")?.addEventListener("click", (e) => {
    if (e.target.closest("#btnQuickSwitchKeepRef")) {
      setProductAction("keep_ref_product");
      showToast("已切换为「沿用原片产品」模式（全片走原生 v2v 防串色）");
    }
  });

  // 产品网格展开 / 收起 & 音频高级设置折叠切换
  $("btnToggleMoreCreateProds")?.addEventListener("click", () => {
    state.createProdExpanded = !state.createProdExpanded;
    renderCreateProducts();
  });
  $("btnToggleAudioPolicy")?.addEventListener("click", () => {
    state.createAudioExpanded = !state.createAudioExpanded;
    syncAudioPolicySummary();
  });
  $("chkAudioDedupe")?.addEventListener("change", () => syncAudioPolicySummary());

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
    const isKeepRefProduct = state.productAction === "keep_ref_product";
    if (!isKeepRefProduct && !state.tempProductFile && !state.selectedProductId) {
      showToast("请选择一个产品，或临时上传产品图（不换产品请点「沿用原片产品」）");
      return;
    }
    const tempSizeSpec = !isKeepRefProduct && state.tempProductFile ? ($("inpTempProdSize")?.value.trim() || "") : "";
    if (!isKeepRefProduct && state.tempProductFile && !tempSizeSpec) {
      showToast("请填写临时产品的真实尺寸说明（如：直径约 15cm，成年人单手可握），防止成片产品忽大忽小");
      $("inpTempProdSize")?.focus();
      return;
    }

    const btn = $("btnSubmit");
    const progWrap = $("uploadProgressWrap");
    const progLabel = $("uploadProgressLabel");
    const progPct = $("uploadProgressPct");
    const progFill = $("uploadProgressFill");
    const saveTempToLib = Boolean(!isKeepRefProduct && state.tempProductFile && $("chkSaveTempProd")?.checked);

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
      fd.append("product_action", state.productAction);
      const selectedLibProd = getSelectedLibraryProduct();
      const quickLibSize =
        !isKeepRefProduct && !state.tempProductFile && selectedLibProd && !selectedLibProd.size_spec
          ? ($("inpQuickSelectedProdSize")?.value.trim() || "")
          : "";
      if (!isKeepRefProduct) {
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
      syncNoteRiskWarning();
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
