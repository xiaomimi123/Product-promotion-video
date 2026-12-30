import { $, buildPageNumbers, escapeHtml, fetchJson, formatTime, isAdmin, showToast, state } from "./state.js?v=1.29.0";
import { loadProducts } from "./products.js?v=1.29.0";

function snapClientAspectRatio(w, h) {
  if (!w || !h) return "1:1";
  const r = w / h;
  const cands = [
    ["1:1", 1.0],
    ["4:5", 0.8],
    ["3:4", 0.75],
    ["9:16", 9 / 16],
    ["4:3", 4 / 3],
    ["16:9", 16 / 9],
  ];
  let best = "1:1";
  let bestDist = 999;
  for (const [name, target] of cands) {
    const d = Math.abs(Math.log(r / target));
    if (d < bestDist) {
      bestDist = d;
      best = name;
    }
  }
  return best;
}

function probeImageFileMeta(file) {
  return new Promise((resolve) => {
    const url = URL.createObjectURL(file);
    const im = new Image();
    im.onload = () => {
      const w = im.naturalWidth || 0;
      const h = im.naturalHeight || 0;
      const isTall = w > 0 && h / w > 2.35;
      resolve({
        file,
        url,
        width: w,
        height: h,
        aspect: snapClientAspectRatio(w, h),
        isTall,
      });
    };
    im.onerror = () => {
      resolve({ file, url, width: 0, height: 0, aspect: "1:1", isTall: false });
    };
    im.src = url;
  });
}

export function clearImgZhFiles() {
  for (const item of state.imgZhFiles || []) {
    if (item?.url) {
      try {
        URL.revokeObjectURL(item.url);
      } catch {
        // ignore
      }
    }
  }
  state.imgZhFiles = [];
  if ($("inpImgZhFiles")) $("inpImgZhFiles").value = "";
  renderImgZhThumbs();
}

export function renderImgZhThumbs() {
  const grid = $("imgZhThumbsGrid");
  const hint = $("imgZhCountHint");
  const btnClear = $("btnClearImgZhFiles");
  const list = state.imgZhFiles || [];
  if (hint) hint.textContent = `已选 ${list.length} / 10 张`;
  btnClear?.classList.toggle("hidden", list.length === 0);
  if (!grid) return;
  if (!list.length) {
    grid.classList.add("hidden");
    grid.innerHTML = "";
    if (state.imgStudioMode === "zh_to_en") {
      updateImageStudioRefPreview("", "请在左侧拖入或选择 1 ~ 10 张阿里巴巴/国内中文主图或详情图");
    }
    return;
  }
  grid.classList.remove("hidden");
  grid.innerHTML = list
    .map((item, idx) => {
      const badgeTxt = item.isTall
        ? `超长图自动分段 (${item.width}×${item.height})`
        : item.width && item.height
          ? `${item.aspect} · ${item.width}×${item.height}`
          : item.file.name;
      return `
        <div class="img-zh-thumb-card" title="${escapeHtml(item.file.name)}">
          <img src="${escapeHtml(item.url)}" alt="中文原图 ${idx + 1}" />
          <div class="img-zh-thumb-meta ${item.isTall ? "tall" : ""}">${escapeHtml(badgeTxt)}</div>
          <button type="button" class="img-zh-thumb-del" data-zh-idx="${idx}" title="移除该图">×</button>
        </div>
      `;
    })
    .join("");
  if (state.imgStudioMode === "zh_to_en" && list[0]?.url) {
    updateImageStudioRefPreview(list[0].url);
  }
}

export async function addImgZhFiles(rawFiles) {
  const picked = Array.from(rawFiles || []).filter(
    (f) => f && (f.type?.startsWith("image/") || /\.(png|jpe?g|webp|bmp)$/i.test(f.name || ""))
  );
  if (!picked.length) return;
  const remain = Math.max(0, 10 - (state.imgZhFiles?.length || 0));
  if (remain <= 0) {
    showToast("单次最多批量上传 10 张中文图，可分批提交");
    return;
  }
  if (picked.length > remain) {
    showToast(`单批上限 10 张，已自动取前 ${remain} 张`);
  }
  const metas = await Promise.all(picked.slice(0, remain).map((f) => probeImageFileMeta(f)));
  state.imgZhFiles.push(...metas);
  if ($("inpImgStudioName") && !$("inpImgStudioName").value.trim() && metas[0]?.file?.name) {
    $("inpImgStudioName").value = metas[0].file.name.replace(/\.[^.]+$/, "").slice(0, 40);
  }
  renderImgZhThumbs();
}

export function syncImgAdvSummaryUI() {
  const isZh = state.imgStudioMode === "zh_to_en";
  const sumEl = $("imgAdvSummaryText");
  const detailEl = $("imgAdvDetail");
  const toggleLbl = $("imgAdvToggleLabel");
  const toggleBtn = $("btnToggleImgAdv");

  const aspectVal = $("selImgStudioAspect")?.value || "auto";
  const aspectTxt = aspectVal === "auto" ? (isZh ? "自动匹配原图比例" : "智能配比") : `全部 ${aspectVal}`;
  const resTxt = ($("selImgStudioRes")?.value || "2K") === "1K" ? "1K 标准" : "2K 超清";

  if (sumEl) {
    if (isZh) {
      const unitTxt = ($("selImgUnitSystem")?.value || "dual") === "metric" ? "保留原数值公制单位" : "公英制双标";
      const wmTxt = $("chkImgCleanWatermarks")?.checked !== false ? "自动去 1688 水印" : "保留原图贴纸";
      sumEl.textContent = `${aspectTxt} · ${resTxt} · ${unitTxt} · ${wmTxt}`;
    } else {
      const langVal = $("selImgStudioLang")?.value || "en";
      const langTxt = langVal === "zh" ? "中文文案" : langVal === "none" ? "纯画面无字" : "英文文案";
      const skuRaw = ($("inpImgStudioSkus")?.value || "").trim();
      const skuExtra = skuRaw ? " · 已填多SKU" : "";
      sumEl.textContent = `${langTxt} · ${aspectTxt} · ${resTxt}${skuExtra}`;
    }
  }
  const open = Boolean(state.imgAdvOpen);
  detailEl?.classList.toggle("hidden", !open);
  if (toggleLbl) toggleLbl.textContent = open ? "收起参数" : "高级参数微调";
  if (toggleBtn) toggleBtn.setAttribute("aria-expanded", open ? "true" : "false");
}

export function syncImgStudioModeUI() {
  const isZh = state.imgStudioMode === "zh_to_en";
  document.querySelectorAll("#imgStudioModeBar .mode-card[data-img-mode]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.imgMode === state.imgStudioMode);
  });
  $("imgSuiteSourceField")?.classList.toggle("hidden", isZh);
  $("imgMainNameSizeRow")?.classList.toggle("hidden", isZh);
  $("imgSuiteCatField")?.classList.toggle("hidden", isZh);
  $("imgSuitePointsField")?.classList.toggle("hidden", isZh);
  $("imgZhToEnBox")?.classList.toggle("hidden", !isZh);
  $("imgSuiteSkuField")?.classList.toggle("hidden", isZh);
  $("imgSuiteLangCol")?.classList.toggle("hidden", isZh);
  $("imgZhAdvFields")?.classList.toggle("hidden", !isZh);
  if (isZh) {
    $("imgStudioMultiviewBox")?.classList.add("hidden");
  } else {
    syncImgStudioCatUI();
  }
  if ($("btnSubmitImgStudio") && !$("btnSubmitImgStudio").disabled) {
    $("btnSubmitImgStudio").textContent = isZh ? "一键批量生成英文版图片" : "开始生成产品套图";
  }
  if (isZh) {
    const firstZh = state.imgZhFiles?.[0]?.url || "";
    updateImageStudioRefPreview(firstZh, "请在左侧拖入或选择 1 ~ 10 张阿里巴巴/国内中文主图或详情图");
  } else {
    const pid = $("selImgStudioProduct")?.value || "";
    const curUrl = state.imgStudioFileUrl || (pid ? `/api/remake/products/${encodeURIComponent(pid)}/image` : "");
    updateImageStudioRefPreview(curUrl);
  }
  syncImgAdvSummaryUI();
}

export function openImgCompareModal(srcUrl, outUrl, title, dlUrl) {
  const modal = $("imgCompareModal");
  if (!modal) return;
  if ($("imgCompareTitle")) $("imgCompareTitle").textContent = `${title || "中文图转英文版"} · 左右对照`;
  if ($("imgCompareSrc")) $("imgCompareSrc").src = srcUrl || "";
  if ($("imgCompareOut")) $("imgCompareOut").src = outUrl || "";
  if ($("btnDownloadCompareOut")) {
    $("btnDownloadCompareOut").href = dlUrl || outUrl || "#";
  }
  modal.classList.remove("hidden");
}

export function closeImgCompareModal() {
  const modal = $("imgCompareModal");
  if (!modal) return;
  modal.classList.add("hidden");
  if ($("imgCompareSrc")) $("imgCompareSrc").removeAttribute("src");
  if ($("imgCompareOut")) $("imgCompareOut").removeAttribute("src");
}

/**
 * 板块 2.8：产品生图工坊（Ego Lite × Google Flow 电商套图与 3D 多角度四视图）。
 */

export function renderImageStudioProductOptions() {
  const sel = $("selImgStudioProduct");
  if (!sel) return;
  const prev = sel.value;
  const sig = state.products.map((p) => `${p.product_id}:${p.name}:${p.size_spec || ""}`).join("|");
  if (sel.dataset.optSig !== sig) {
    sel.dataset.optSig = sig;
    sel.innerHTML = [
      `<option value="">点击从产品库选择商品（自动带入图与尺寸）</option>`,
      ...state.products.map(
        (p) =>
          `<option value="${escapeHtml(p.product_id)}">${escapeHtml(p.name)}${p.size_spec ? `（${escapeHtml(p.size_spec)}）` : ""}</option>`,
      ),
    ].join("");
  }
  if (prev && state.products.some((p) => p.product_id === prev)) {
    sel.value = prev;
  }
}

export function updateImageStudioRefPreview(url, emptyText = "请先在左侧选产品库商品或上传 1 张清晰产品实拍图") {
  const img = $("imgStudioRefPreview");
  const emp = $("imgStudioRefEmpty");
  if (!img || !emp) return;
  if (url) {
    img.src = url;
    img.classList.remove("hidden");
    emp.classList.add("hidden");
  } else {
    img.removeAttribute("src");
    img.classList.add("hidden");
    emp.textContent = emptyText;
    emp.classList.remove("hidden");
  }
}

export function renderImageStudioStatusBadge() {
  const el = $("imgStudioEngineBadge");
  const pauseBanner = $("imgStudioPauseBanner");
  const pauseReasonEl = $("imgStudioPauseReason");
  const submitHintEl = $("imgSubmitQueueHint");
  const st = state.imgStudioStatus;
  if (!st) return;

  const isPaused = Boolean(st.queue_paused);
  const queuedN = Number(st.queued_count || 0);
  const genN = Number(st.generating_count || 0);
  const busy = genN + queuedN;
  const pendingImgs = Number(st.total_pending_images || 0);
  const etaMin = Number(st.queue_eta_minutes || 0);

  if (pauseBanner) {
    pauseBanner.classList.toggle("hidden", !isPaused);
    if (isPaused && pauseReasonEl) {
      const protectTail = queuedN > 0 ? `（当前已安全保护队列中 ${queuedN} 单未受波及）` : "";
      pauseReasonEl.textContent = `${st.pause_reason || "请在主机 Ego Lite 完成 Google Flow 登录或人机验证后点击右侧恢复。"}${protectTail}`;
    }
  }

  if (submitHintEl) {
    if (isPaused) {
      submitHintEl.textContent = `当前队列熔断暂停中（仍可先提交入队，恢复后按小单优先与员工轮转自动生成）`;
    } else if (busy > 0 && pendingImgs > 0) {
      submitHintEl.textContent = `当前队列 ${busy} 单（共 ${pendingImgs} 张待出，预计约 ${etaMin} 分钟清空）· 支持 ≤2 张小单优先与员工公平轮转`;
    } else {
      submitHintEl.textContent = "后台队列当前空闲（提交即刻开画 · 支持小单优先与多人公平轮转，不占双 5080 显卡）";
    }
  }

  if (!el) return;
  el.classList.remove("ready", "offline");
  if (isPaused) {
    el.classList.add("offline");
    el.textContent = `队列已熔断保护（待恢复 · 排队 ${queuedN} 单）`;
  } else if (st.ready) {
    el.classList.add("ready");
    el.textContent =
      busy > 0
        ? `Ego Lite 运行中 · 队列 ${busy} 单 (${pendingImgs}张 · 约${etaMin}分钟)`
        : "Ego Lite 已就绪 · Google Flow (Nano Banana 3)";
  } else {
    el.classList.add("offline");
    el.textContent = "未检测到 Ego Lite (ego-browser)";
  }
}

export function clearImgStudioExtraFiles() {
  for (const u of state.imgStudioExtraUrls || []) {
    try {
      URL.revokeObjectURL(u);
    } catch {
      // ignore
    }
  }
  state.imgStudioExtraFiles = [];
  state.imgStudioExtraUrls = [];
  if ($("inpImgStudioExtraFiles")) $("inpImgStudioExtraFiles").value = "";
  renderImgStudioExtraThumbs();
}

export function renderImgStudioExtraThumbs() {
  const wrap = $("imgStudioExtraThumbs");
  if (!wrap) return;
  const files = state.imgStudioExtraFiles || [];
  const urls = state.imgStudioExtraUrls || [];
  if (!files.length) {
    wrap.innerHTML = "";
    return;
  }
  wrap.innerHTML = files
    .map(
      (f, idx) => `
      <div class="img-extra-thumb-item" title="${escapeHtml(f.name)}">
        <img src="${escapeHtml(urls[idx] || "")}" alt="补充角度图" />
        <button type="button" class="img-extra-thumb-del" data-extra-idx="${idx}" title="移除该图">×</button>
      </div>
    `
    )
    .join("");
}

export function syncImgStudioCatUI() {
  document.querySelectorAll("#imgStudioCatChips .fb-tag-btn[data-img-cat]").forEach((btn) => {
    const cat = btn.dataset.imgCat || "";
    btn.classList.toggle("active", state.imgStudioCats.has(cat));
  });
  const cats = state.imgStudioCats;
  const isStd5 =
    cats.size === 5 &&
    ["main", "intro", "dimensions", "scenarios", "sku"].every((k) => cats.has(k));
  const isOnlyMain = cats.size === 1 && cats.has("main");
  const isOnlyMv = cats.size === 1 && cats.has("multiview");
  const activePreset = isStd5 ? "std5" : isOnlyMain ? "only_main" : isOnlyMv ? "only_mv" : "";
  document.querySelectorAll("#imgPresetCards .img-preset-btn[data-img-preset]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.imgPreset === activePreset);
  });
  $("imgStudioCatChips")?.classList.toggle("hidden", !state.imgCustomCatsOpen);
  if ($("btnToggleImgCustomCats")) {
    $("btnToggleImgCustomCats").textContent = state.imgCustomCatsOpen
      ? "收起细项勾选"
      : activePreset
        ? "自定义勾选细项"
        : `已自定义 ${cats.size} 项（点击展开）`;
  }
  $("imgStudioMultiviewBox")?.classList.toggle("hidden", state.imgStudioMode === "zh_to_en" || !cats.has("multiview"));
}

export function switchImgStudioSubtab(subtab) {
  state.imgStudioSubtab = subtab === "gallery" ? "gallery" : "create";
  syncImgStudioSubtabUI();
  if (state.imgStudioSubtab === "gallery") {
    renderImageStudioJobs();
  }
}

export function syncImgStudioSubtabUI() {
  const cur = state.imgStudioSubtab === "gallery" ? "gallery" : "create";
  document.querySelectorAll(".img-subtab").forEach((btn) => {
    const isAct = btn.dataset.imgSubtab === cur;
    btn.classList.toggle("active", isAct);
    btn.setAttribute("aria-selected", isAct ? "true" : "false");
  });
  $("imgStudioCreatePane")?.classList.toggle("hidden", cur !== "create");
  $("imgStudioGalleryPane")?.classList.toggle("hidden", cur !== "gallery");
}

export function syncImgStudioOwnerControls(allJobs) {
  const sel = $("selImgStudioOwner");
  const chipsWrap = $("imgStudioOwnerChips");
  if (!isAdmin()) {
    sel?.classList.add("hidden");
    chipsWrap?.classList.add("hidden");
    return;
  }
  sel?.classList.remove("hidden");

  const myUid = state.user?.user_id || "";
  const countByOwner = new Map();
  const nameByOwner = new Map();
  let legacyCount = 0;

  for (const u of state.users) {
    if (u.user_id) {
      nameByOwner.set(u.user_id, u.display_name || u.username || u.user_id);
      countByOwner.set(u.user_id, 0);
    }
  }
  for (const j of allJobs) {
    const oid = (j.owner_user_id || "").trim();
    if (!oid) {
      legacyCount += 1;
      continue;
    }
    countByOwner.set(oid, (countByOwner.get(oid) || 0) + 1);
    if (!nameByOwner.has(oid)) {
      nameByOwner.set(oid, j.submitter || "同事");
    }
  }

  const ownerEntries = Array.from(nameByOwner.entries())
    .map(([uid, name]) => ({ uid, name, count: countByOwner.get(uid) || 0 }))
    .sort((a, b) => b.count - a.count || a.name.localeCompare(b.name, "zh-CN"));

  if (sel) {
    const opts = [
      { value: "", label: `全部员工 (${allJobs.length})` },
      ...ownerEntries.map((e) => ({ value: e.uid, label: `${e.name} (${e.count}批)` })),
    ];
    if (legacyCount > 0) {
      opts.push({ value: "__legacy__", label: `历史未归属 (${legacyCount}批)` });
    }
    const sig = opts.map((o) => `${o.value}:${o.label}`).join("|");
    if (sel.dataset.optSig !== sig) {
      sel.dataset.optSig = sig;
      sel.innerHTML = opts.map((o) => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`).join("");
    }
    if (state.imgStudioOwnerFilter && !opts.some((o) => o.value === state.imgStudioOwnerFilter)) {
      state.imgStudioOwnerFilter = "";
    }
    sel.value = state.imgStudioOwnerFilter;
  }

  if (chipsWrap) {
    const myCount = myUid ? countByOwner.get(myUid) || 0 : 0;
    const activeSubmitters = ownerEntries.filter((e) => e.count > 0 && e.uid !== myUid).slice(0, 10);
    const isAllActive = state.imgStudioScope === "all" && !state.imgStudioOwnerFilter;
    const isMineActive = state.imgStudioScope === "mine" || (myUid && state.imgStudioOwnerFilter === myUid);

    const pills = [
      `<button type="button" class="img-owner-chip ${isAllActive ? "active" : ""}" data-owner-chip="__all__"><span>全部员工</span><span class="img-owner-chip-num">${allJobs.length}</span></button>`,
      `<button type="button" class="img-owner-chip ${isMineActive ? "active" : ""}" data-owner-chip="__mine__"><span>只看我的</span><span class="img-owner-chip-num">${myCount}</span></button>`,
      ...activeSubmitters.map((e) => {
        const isPicked = state.imgStudioOwnerFilter === e.uid && state.imgStudioScope !== "mine";
        return `<button type="button" class="img-owner-chip ${isPicked ? "active" : ""}" data-owner-chip="${escapeHtml(e.uid)}"><span>${escapeHtml(e.name)}</span><span class="img-owner-chip-num">${e.count}</span></button>`;
      }),
    ];
    if (legacyCount > 0) {
      const isLeg = state.imgStudioOwnerFilter === "__legacy__";
      pills.push(
        `<button type="button" class="img-owner-chip ${isLeg ? "active" : ""}" data-owner-chip="__legacy__"><span>未归属</span><span class="img-owner-chip-num">${legacyCount}</span></button>`
      );
    }
    const chipSig = `${state.imgStudioScope}|${state.imgStudioOwnerFilter}|` + pills.join("");
    if (chipsWrap.dataset.chipSig !== chipSig) {
      chipsWrap.dataset.chipSig = chipSig;
      chipsWrap.innerHTML = pills.join("");
    }
    chipsWrap.classList.remove("hidden");
  }
}

export function renderImageStudioPagination(totalItems, totalPages, startIdx, endIdx) {
  const wrap = $("imgStudioPagination");
  const rangeEl = $("imgStudioRangeInfo");
  if (rangeEl) {
    rangeEl.textContent =
      totalItems > 0
        ? `显示第 ${startIdx + 1}~${endIdx} 批 · 共 ${totalItems} 批（第 ${state.imgStudioPage}/${totalPages} 页）`
        : "共 0 批";
  }
  if (!wrap) return;
  if (totalItems === 0 || totalPages <= 1) {
    wrap.classList.add("hidden");
    wrap.innerHTML = "";
    return;
  }
  const nums = buildPageNumbers(state.imgStudioPage, totalPages);
  const btnsHtml = nums
    .map((item) =>
      item === "..."
        ? `<span class="page-ellipsis">…</span>`
        : `<button type="button" class="page-btn ${item === state.imgStudioPage ? "active" : ""}" data-img-page="${item}">${item}</button>`
    )
    .join("");
  wrap.classList.remove("hidden");
  wrap.innerHTML = `
    <div class="page-info">共 <strong>${totalItems}</strong> 批套图 · 第 <strong>${state.imgStudioPage}</strong> / ${totalPages} 页</div>
    <div class="page-controls">
      <button type="button" class="page-btn" data-img-page="${state.imgStudioPage - 1}" ${state.imgStudioPage <= 1 ? "disabled" : ""}>上一页</button>
      ${btnsHtml}
      <button type="button" class="page-btn" data-img-page="${state.imgStudioPage + 1}" ${state.imgStudioPage >= totalPages ? "disabled" : ""}>下一页</button>
      <span class="page-jump">
        <span>跳至</span>
        <input id="inpImgStudioPageJump" class="page-jump-input" type="number" min="1" max="${totalPages}" value="${state.imgStudioPage}" aria-label="生图跳转页码" />
        <button type="button" id="btnImgStudioPageJump" class="page-btn">跳转</button>
      </span>
    </div>
  `;
}

export function buildImgStudioItemViewModel(j, it) {
  const isDone = it.status === "done" && Boolean(it.output_rel);
  const stamp = it.completed_at || "";
  const imgUrl = isDone
    ? `/image-studio-files/${j.job_id}/${it.output_rel}${stamp ? `?t=${encodeURIComponent(stamp)}` : ""}`
    : "";
  const extMatch = String(it.output_rel || "").match(/\.[a-z0-9]+$/i);
  const dlExt = extMatch ? extMatch[0] : ".jpg";
  const dlName = `${j.product_name || j.job_id}_${it.title || it.item_id}${dlExt}`;
  const dlUrl = isDone
    ? `/image-studio-files/${j.job_id}/${it.output_rel}?download=1&name=${encodeURIComponent(dlName)}`
    : "";
  const isSliced = Boolean(it.is_sliced || it.category === "multiview_slice");
  const canRegen = j.status !== "generating" && !isSliced;
  const canSplitMv = isDone && it.category === "multiview";
  const hasCompareSrc = isDone && Boolean(it.source_rel);
  const sig = JSON.stringify([
    it.status,
    it.output_rel || "",
    it.source_rel || "",
    stamp,
    it.width || 0,
    it.height || 0,
    it.error || "",
    it.title || "",
    it.aspect_ratio || "",
    it.resolution || j.resolution || "2K",
    canRegen,
    canSplitMv,
    hasCompareSrc,
  ]);

  let stageHtml = "";
  if (isDone && imgUrl) {
    stageHtml = `<a href="${escapeHtml(imgUrl)}" target="_blank" rel="noopener" title="点击查看高清原图"><img src="${escapeHtml(imgUrl)}" alt="${escapeHtml(it.title)}" loading="lazy" /></a>`;
  } else if (it.status === "generating") {
    stageHtml = `<div class="img-item-placeholder"><span class="live-spinner"></span><span>Google Flow 生成中...</span></div>`;
  } else if (it.status === "failed") {
    stageHtml = `<div class="img-item-placeholder" style="color:#b91c1c;"><span>生成失败</span><span style="font-size:11px;">${escapeHtml((it.error || "").slice(0, 60))}</span></div>`;
  } else {
    stageHtml = `<div class="img-item-placeholder"><span>排队等待生成...</span></div>`;
  }

  const html = `
    <div class="img-item-stage">
      <span class="img-item-badge">${escapeHtml(it.category_label || it.category)} · ${escapeHtml(it.aspect_ratio || "1:1")}</span>
      ${stageHtml}
    </div>
    <div class="img-item-body">
      <div class="img-item-title" title="${escapeHtml(it.title)}">${escapeHtml(it.title)}</div>
      <div class="img-item-sub">${it.width && it.height ? `${it.width}×${it.height} · ` : ""}${escapeHtml(it.resolution || j.resolution || "2K")}</div>
      <div class="img-item-actions">
        ${dlUrl ? `<a class="text-action" href="${escapeHtml(dlUrl)}">下载</a>` : ""}
        ${hasCompareSrc ? `<button type="button" class="text-action btn-img-compare" style="color:#1d4ed8;font-weight:600;" data-jid="${escapeHtml(j.job_id)}" data-iid="${escapeHtml(it.item_id)}" title="左右对比上传的阿里巴巴原中文图与 2K 英文版成图">对比原图</button>` : ""}
        ${canSplitMv ? `<button type="button" class="text-action btn-img-split-mv" style="color:#1d4ed8;font-weight:600;" data-jid="${escapeHtml(j.job_id)}" data-iid="${escapeHtml(it.item_id)}" title="本地0.1秒无损切出正/左/背/右4张独立单视角白底图">切分4视角</button>` : ""}
        ${isDone && imgUrl ? `<button type="button" class="text-action btn-img-save-lib" data-jid="${escapeHtml(j.job_id)}" data-iid="${escapeHtml(it.item_id)}">存产品库</button>` : ""}
        ${canRegen ? `<button type="button" class="text-action btn-img-regen" data-jid="${escapeHtml(j.job_id)}" data-iid="${escapeHtml(it.item_id)}">改词重抽</button>` : ""}
      </div>
    </div>
  `;
  return { sig, html };
}

export function renderImageStudioJobs() {
  const list = $("imgStudioJobList");
  const empty = $("imgStudioEmpty");
  const cntTag = $("imgStudioCountTag");
  const navBadge = $("navImgStudioBadge");
  if (!list || !empty) return;

  const allJobs = state.imgStudioJobs || [];
  const activeCount = allJobs.filter((j) => j.status === "queued" || j.status === "generating").length;
  const doneCount = allJobs.filter((j) => j.status === "done").length;
  if (navBadge) {
    if (activeCount > 0) {
      navBadge.textContent = String(activeCount);
      navBadge.classList.remove("hidden");
    } else {
      navBadge.classList.add("hidden");
    }
  }
  if ($("imgSubtabTotalCount")) $("imgSubtabTotalCount").textContent = String(allJobs.length);
  const liveTag = $("imgSubtabActiveTag");
  if (liveTag) {
    if (activeCount > 0) {
      liveTag.textContent = `生图中 ${activeCount}`;
      liveTag.classList.remove("hidden");
    } else {
      liveTag.classList.add("hidden");
    }
  }
  const stInfo = state.imgStudioStatus || {};
  const totalQueueImages = Number(stInfo.total_pending_images || 0);
  const totalQueueEta = Number(stInfo.queue_eta_minutes || 0);
  const isQueuePaused = Boolean(stInfo.queue_paused);
  const queuedOnlyCount = allJobs.filter((j) => j.status === "queued").length;

  const subSummary = $("imgSubtabSummary");
  if (subSummary) {
    subSummary.textContent = isQueuePaused
      ? `队列已自动熔断保护（${queuedOnlyCount} 批安全排队等待恢复）`
      : activeCount > 0
        ? `当前 ${activeCount} 批（共 ${totalQueueImages || activeCount} 张图 · 预计约 ${Math.max(1, totalQueueEta)} 分钟出完）· 累计完成 ${doneCount} 批`
        : allJobs.length > 0
          ? `累计已生成 ${doneCount} 批产品套图 · 队列空闲即提即画`
          : "零本地显卡占用 · 自动生成 5 大电商高清套图";
  }
  const activeStrip = $("imgStudioActiveStrip");
  const activeStripTxt = $("imgStudioActiveStripText");
  if (activeStrip) {
    if (activeCount > 0 && !isQueuePaused) {
      const runningJob = allJobs.find((j) => j.status === "generating") || allJobs.find((j) => j.status === "queued");
      const etaTail = totalQueueImages > 0 ? `（全队列共剩 ${totalQueueImages} 张 · 预计约 ${Math.max(1, totalQueueEta)} 分钟）` : "";
      if (activeStripTxt) {
        activeStripTxt.textContent = runningJob
          ? `正在处理「${runningJob.product_name}」等 ${activeCount} 批任务${etaTail}：${runningJob.progress_text || "排队中..."}`
          : `当前有 ${activeCount} 批产品套图正在排队/生成中${etaTail}`;
      }
      activeStrip.classList.remove("hidden");
    } else {
      activeStrip.classList.add("hidden");
    }
  }

  const pageSizeSel = $("selImgStudioPageSize");
  if (pageSizeSel && String(pageSizeSel.value) !== String(state.imgStudioPageSize)) {
    pageSizeSel.value = String(state.imgStudioPageSize);
  }
  syncImgStudioOwnerControls(allJobs);

  const myUid = state.user?.user_id || "";
  const q = (state.imgStudioQuery || "").trim().toLowerCase();
  const filteredJobs = allJobs
    .filter((j) => {
      if (isAdmin()) {
        if (state.imgStudioScope === "mine" && myUid && j.owner_user_id !== myUid) {
          return false;
        }
        if (state.imgStudioOwnerFilter === "__legacy__" && j.owner_user_id) {
          return false;
        }
        if (
          state.imgStudioOwnerFilter &&
          state.imgStudioOwnerFilter !== "__legacy__" &&
          j.owner_user_id !== state.imgStudioOwnerFilter
        ) {
          return false;
        }
      }
      if (state.imgStudioStatusFilter === "active" && j.status !== "queued" && j.status !== "generating") {
        return false;
      }
      if (state.imgStudioStatusFilter === "done" && j.status !== "done") {
        return false;
      }
      if (state.imgStudioStatusFilter === "failed" && j.status !== "failed" && j.status !== "needs_login") {
        return false;
      }
      if (state.imgStudioLangFilter && (j.target_language || "en") !== state.imgStudioLangFilter) {
        return false;
      }
      if (q) {
        const hay = `${j.product_name || ""} ${j.submitter || ""} ${j.size_spec || ""} ${j.selling_points || ""} ${j.sku_specs || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    })
    .sort((a, b) => {
      // 将正在生图 / 排队中的批次（含对旧套图发起单张改词重抽的任务）自动置顶到第 1 页，其余按创建时间倒序
      const rank = (st) => (st === "generating" ? 0 : st === "queued" ? 1 : st === "needs_login" ? 2 : 3);
      const ra = rank(a.status);
      const rb = rank(b.status);
      if (ra !== rb) return ra - rb;
      // 同为 queued 时严格按后端真实调度顺序（queue_jobs_ahead 升序）排列，让员工一眼看清真实出图先后
      if (a.status === "queued" && b.status === "queued") {
        const qa = Number(a.queue_jobs_ahead ?? 9999);
        const qb = Number(b.queue_jobs_ahead ?? 9999);
        if (qa !== qb) return qa - qb;
      }
      return String(b.created_at || "").localeCompare(String(a.created_at || ""));
    });

  if (cntTag) cntTag.textContent = String(filteredJobs.length);

  // 非「产品生图 -> 套图队列与画廊」视图时仅更新顶部计数与提示条，不挂载大图 DOM
  if (state.view !== "imageStudio" || state.imgStudioSubtab !== "gallery") {
    return;
  }

  const totalItems = filteredJobs.length;
  const pageSize = Math.max(3, Number(state.imgStudioPageSize || 6));
  const totalPages = Math.max(1, Math.ceil(totalItems / pageSize));
  if (state.imgStudioPage > totalPages) state.imgStudioPage = totalPages;
  if (state.imgStudioPage < 1) state.imgStudioPage = 1;

  if (!totalItems) {
    list.innerHTML = "";
    const emptyTxt = $("imgStudioEmptyText");
    if (emptyTxt) {
      emptyTxt.textContent = allJobs.length > 0 ? "没有符合当前人员/状态筛选条件的产品套图。" : "暂无产品套图任务，点击下方按钮即可创建第一套产品电商图。";
    }
    empty.classList.remove("hidden");
    renderImageStudioPagination(0, 1, 0, 0);
    return;
  }
  empty.classList.add("hidden");

  const startIdx = (state.imgStudioPage - 1) * pageSize;
  const endIdx = Math.min(totalItems, startIdx + pageSize);
  const pageJobs = filteredJobs.slice(startIdx, endIdx);
  renderImageStudioPagination(totalItems, totalPages, startIdx, endIdx);

  const stMap = {
    queued: { text: "排队等 Ego Lite", cls: "waiting" },
    generating: { text: "Google Flow 生图中", cls: "running" },
    done: { text: "已完成", cls: "done" },
    failed: { text: "生图失败", cls: "failed" },
    needs_login: { text: "需在 Ego Lite 登录/验证", cls: "failed" },
  };
  const langMap = { en: "英文文案", zh: "中文文案", none: "纯无字图" };

  // 按 job_id + item_id 双层增量复用 DOM：已出好的 2K <img> 在后续轮询中永不销毁、永不闪屏或重复下载
  const existingCards = new Map();
  for (const el of Array.from(list.children)) {
    const jid = el.dataset?.imgJid;
    if (jid) existingCards.set(jid, el);
    else el.remove();
  }
  const pageIds = new Set(pageJobs.map((j) => j.job_id));
  for (const [jid, card] of existingCards.entries()) {
    if (!pageIds.has(jid)) {
      card.remove();
      existingCards.delete(jid);
    }
  }

  pageJobs.forEach((j, idx) => {
    const st = stMap[j.status] || { text: j.status, cls: "running" };
    const refUrl = j.source_image_rel ? `/image-studio-files/${j.job_id}/${j.source_image_rel}` : "";
    const items = Array.isArray(j.items) ? j.items : [];
    const doneN = Number(j.items_done || 0);
    const totalN = Number(j.items_total || items.length);
    const canRetry = j.status === "failed" || j.status === "needs_login" || (j.status === "done" && doneN < totalN);
    const canDel = j.status !== "generating";
    const delLabel = j.status === "queued" ? "取消排队" : "删除";
    const pct = totalN > 0 ? Math.round((doneN / totalN) * 100) : 0;
    const aheadJobs = Number(j.queue_jobs_ahead || 0);
    const aheadImgs = Number(j.images_ahead || 0);
    const ownPending = Number(j.pending_items || Math.max(1, totalN - doneN));
    const etaMin = Number(j.eta_minutes || 0);
    const isExpress = Boolean(j.is_express) && (j.status === "queued" || j.status === "generating");
    const jobQueuePaused = Boolean(j.queue_paused || isQueuePaused);

    let queueEtaText = "";
    let queueEtaCls = "";
    if (j.status === "generating" && etaMin > 0) {
      queueEtaText = `本单剩 ${ownPending} 张 · 预计约 ${etaMin} 分钟完成`;
      queueEtaCls = "running-eta";
    } else if (j.status === "queued") {
      if (jobQueuePaused) {
        queueEtaText = aheadJobs > 0 ? `熔断保护中 · 恢复后排第 ${aheadJobs + 1} 位` : "熔断保护中 · 恢复后首单执行";
        queueEtaCls = "queued";
      } else if (aheadJobs > 0) {
        queueEtaText = `前方 ${aheadJobs} 单（${aheadImgs} 张图）${etaMin > 0 ? ` · 预计约 ${etaMin} 分钟` : ""}`;
        queueEtaCls = "queued";
      } else {
        queueEtaText = `即将接单（本单 ${ownPending} 张）${etaMin > 0 ? ` · 预计约 ${etaMin} 分钟` : ""}`;
        queueEtaCls = "queued";
      }
    }

    const headSig = JSON.stringify([j.product_name, j.submitter, j.created_at, j.target_language, j.studio_mode || "suite", j.resolution, doneN, totalN, j.size_spec, j.status, canRetry, canDel, queueEtaText, isExpress]);
    const modeMetaText = j.studio_mode === "zh_to_en" ? "1688中文转英文" : (langMap[j.target_language] || "英文文案");
    const headHtml = `
      <div class="img-job-head-left">
        ${refUrl ? `<img class="img-job-ref-thumb" src="${escapeHtml(refUrl)}" alt="参考图" loading="lazy" />` : ""}
        <div style="min-width:0;">
          <div class="img-title-row">
            <div class="img-job-title">${escapeHtml(j.product_name)}</div>
            ${isExpress ? `<span class="img-express-badge" title="待生成 ≤2 张（如单张主图或改词重抽），享有极速优先通道">小单优先</span>` : ""}
            ${queueEtaText ? `<span class="eta-badge ${queueEtaCls}">${escapeHtml(queueEtaText)}</span>` : ""}
          </div>
          <div class="img-job-meta">
            ${escapeHtml(j.submitter || "同事")} · ${formatTime(j.created_at)} · ${escapeHtml(modeMetaText)} · ${escapeHtml(j.resolution || "2K")} · 已出 ${doneN}/${totalN} 张
            ${j.size_spec ? ` · 尺寸：${escapeHtml(j.size_spec)}` : ""}
          </div>
        </div>
      </div>
      <div class="fb-card-actions">
        <span class="status-pill ${st.cls === "done" ? "" : st.cls}" ${st.cls === "done" ? 'style="background:#dcfce7;color:#15803d;"' : ""}>
          ${st.cls === "running" ? '<span class="pulse-dot"></span>' : ""}
          ${escapeHtml(st.text)}
        </span>
        ${doneN > 0 ? `<a class="btn-secondary btn-sm" href="/api/image-studio/jobs/${encodeURIComponent(j.job_id)}/download-zip">打包下载 (${doneN}张)</a>` : ""}
        ${canRetry ? `<button type="button" class="text-action btn-img-retry" data-jid="${escapeHtml(j.job_id)}">重试未完成</button>` : ""}
        ${canDel ? `<button type="button" class="text-action danger btn-img-del" data-jid="${escapeHtml(j.job_id)}">${delLabel}</button>` : ""}
      </div>
    `;

    const statusHtml = `
      ${
        j.status === "queued" || j.status === "generating"
          ? `
        <div class="progress-track"><div class="progress-fill ${st.cls}" style="width:${Math.max(8, pct)}%"></div></div>
        <div class="live-status-banner ${j.status === "queued" ? "waiting" : ""}" style="margin-top:8px;">
          <div class="live-status-left">
            ${j.status === "generating" ? `<span class="live-spinner"></span>` : `<span class="pulse-dot amber"></span>`}
            <span class="live-status-text">${escapeHtml(j.progress_text || "正在处理中...")}</span>
          </div>
        </div>
      `
          : ""
      }
      ${j.error_text ? `<div class="row-err" style="margin-top:6px;">${escapeHtml(j.error_text)}</div>` : ""}
    `;

    let card = existingCards.get(j.job_id);
    if (!card) {
      card = document.createElement("article");
      card.className = "img-job-card";
      card.dataset.imgJid = j.job_id;
      card.innerHTML = `<div class="img-job-head"></div><div class="img-job-status-wrap"></div><div class="img-items-grid"></div>`;
    }

    const headEl = card.querySelector(".img-job-head");
    if (headEl && card.dataset.headSig !== headSig) {
      card.dataset.headSig = headSig;
      headEl.innerHTML = headHtml;
    }
    const statusEl = card.querySelector(".img-job-status-wrap");
    if (statusEl && card.dataset.statusHtml !== statusHtml) {
      card.dataset.statusHtml = statusHtml;
      statusEl.innerHTML = statusHtml;
      statusEl.classList.toggle("hidden", !statusHtml.trim());
    }

    const gridEl = card.querySelector(".img-items-grid");
    if (gridEl) {
      const existingItems = new Map();
      for (const itemEl of Array.from(gridEl.children)) {
        const iid = itemEl.dataset?.iid;
        if (iid) existingItems.set(iid, itemEl);
        else itemEl.remove();
      }
      const curItemIds = new Set(items.map((x) => x.item_id));
      for (const [iid, itemEl] of existingItems.entries()) {
        if (!curItemIds.has(iid)) {
          itemEl.remove();
          existingItems.delete(iid);
        }
      }
      items.forEach((it, itemIdx) => {
        const vm = buildImgStudioItemViewModel(j, it);
        let itemCard = existingItems.get(it.item_id);
        if (!itemCard) {
          itemCard = document.createElement("div");
          itemCard.className = "img-item-card";
          itemCard.dataset.iid = it.item_id;
        }
        if (itemCard.dataset.itemSig !== vm.sig) {
          itemCard.dataset.itemSig = vm.sig;
          itemCard.innerHTML = vm.html;
        }
        const curAt = gridEl.children[itemIdx];
        if (curAt !== itemCard) {
          gridEl.insertBefore(itemCard, curAt || null);
        }
      });
    }

    const curCardAt = list.children[idx];
    if (curCardAt !== card) {
      list.insertBefore(card, curCardAt || null);
    }
  });
}

export async function loadImageStudioJobs() {
  if (!state.user) return;
  try {
    const jobsPromise = fetchJson("/api/image-studio/jobs?limit=2000").catch(() =>
      fetchJson("/api/image-studio/jobs?limit=500")
    );
    const [jobs, st] = await Promise.all([
      jobsPromise,
      fetchJson("/api/image-studio/status"),
    ]);
    state.imgStudioJobs = Array.isArray(jobs) ? jobs : [];
    state.imgStudioStatus = st || null;
    renderImageStudioStatusBadge();
    renderImageStudioJobs();
  } catch {
    // ignore transient poll error
  }
}

export function bindImageStudioEvents() {
  // 队列熔断一键恢复按钮（在 Ego Lite 完成 Google 登录或人机验证后一键续跑）
  $("btnResumeImgQueue")?.addEventListener("click", async () => {
    const btn = $("btnResumeImgQueue");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "正在恢复队列...";
    }
    try {
      const res = await fetchJson("/api/image-studio/queue/resume", { method: "POST" });
      const n = Array.isArray(res?.requeued_job_ids) ? res.requeued_job_ids.length : 0;
      showToast(n > 0 ? `已恢复生图队列，${n} 条受阻任务与排队任务已自动续跑！` : "生图队列已恢复正常出队！");
      await loadImageStudioJobs();
    } catch (err) {
      showToast(`恢复队列失败：${err.message}`);
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "已完成验证 · 恢复生图队列";
      }
    }
  });

  // 顶部双模式切换（全新生成电商套图 vs 1688/中文图直转英文版）
  $("imgStudioModeBar")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".mode-card[data-img-mode]");
    if (!btn) return;
    const nextMode = btn.dataset.imgMode === "zh_to_en" ? "zh_to_en" : "suite";
    if (state.imgStudioMode !== nextMode) {
      state.imgStudioMode = nextMode;
      syncImgStudioModeUI();
    }
  });

  // 1688 / 国内中文图批量拖拽与多选上传
  $("btnPickImgZhFiles")?.addEventListener("click", (e) => {
    e.stopPropagation();
    $("inpImgZhFiles")?.click();
  });
  $("imgZhDropzone")?.addEventListener("click", (e) => {
    if (e.target.closest("button")) return;
    $("inpImgZhFiles")?.click();
  });
  $("imgZhDropzone")?.addEventListener("dragover", (e) => {
    e.preventDefault();
    $("imgZhDropzone")?.classList.add("dragover");
  });
  $("imgZhDropzone")?.addEventListener("dragleave", () => {
    $("imgZhDropzone")?.classList.remove("dragover");
  });
  $("imgZhDropzone")?.addEventListener("drop", (e) => {
    e.preventDefault();
    $("imgZhDropzone")?.classList.remove("dragover");
    if (e.dataTransfer?.files?.length) {
      addImgZhFiles(e.dataTransfer.files);
    }
  });
  $("inpImgZhFiles")?.addEventListener("change", (e) => {
    const files = e.target.files;
    if (files?.length) addImgZhFiles(files);
    e.target.value = "";
  });
  $("btnClearImgZhFiles")?.addEventListener("click", () => clearImgZhFiles());
  $("imgZhThumbsGrid")?.addEventListener("click", (e) => {
    const delBtn = e.target.closest(".img-zh-thumb-del[data-zh-idx]");
    if (!delBtn) return;
    const idx = Number(delBtn.dataset.zhIdx);
    if (Number.isFinite(idx) && idx >= 0 && idx < state.imgZhFiles.length) {
      const [removed] = state.imgZhFiles.splice(idx, 1);
      if (removed?.url) {
        try {
          URL.revokeObjectURL(removed.url);
        } catch {
          // ignore
        }
      }
      renderImgZhThumbs();
    }
  });

  // 原中文图 vs 英文成图对比弹窗关闭
  $("btnCloseImgCompare")?.addEventListener("click", () => closeImgCompareModal());
  $("imgCompareModal")?.addEventListener("click", (e) => {
    if (e.target.id === "imgCompareModal") closeImgCompareModal();
  });
  // 产品生图工坊事件
  $("selImgStudioProduct")?.addEventListener("change", (e) => {
    const pid = e.target.value || "";
    if (!pid) {
      if (!state.imgStudioFile) updateImageStudioRefPreview("");
      return;
    }
    const prod = state.products.find((p) => p.product_id === pid);
    if (prod) {
      state.imgStudioFile = null;
      if (state.imgStudioFileUrl) {
        URL.revokeObjectURL(state.imgStudioFileUrl);
        state.imgStudioFileUrl = "";
      }
      if ($("inpImgStudioFile")) $("inpImgStudioFile").value = "";
      if ($("inpImgStudioName")) $("inpImgStudioName").value = prod.name || "";
      if ($("inpImgStudioSize") && prod.size_spec) $("inpImgStudioSize").value = prod.size_spec;
      updateImageStudioRefPreview(`/api/remake/products/${encodeURIComponent(prod.product_id)}/image`);
    }
  });
  $("btnPickImgStudioFile")?.addEventListener("click", () => $("inpImgStudioFile")?.click());
  $("inpImgStudioFile")?.addEventListener("change", (e) => {
    const f = e.target.files?.[0];
    if (!f) return;
    state.imgStudioFile = f;
    if (state.imgStudioFileUrl) URL.revokeObjectURL(state.imgStudioFileUrl);
    state.imgStudioFileUrl = URL.createObjectURL(f);
    if ($("selImgStudioProduct")) $("selImgStudioProduct").value = "";
    if ($("inpImgStudioName") && !$("inpImgStudioName").value.trim()) {
      $("inpImgStudioName").value = f.name.replace(/\.[^.]+$/, "").slice(0, 40);
    }
    updateImageStudioRefPreview(state.imgStudioFileUrl);
  });
  $("imgPresetCards")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".img-preset-btn[data-img-preset]");
    if (!btn) return;
    const p = btn.dataset.imgPreset;
    if (p === "only_main") {
      state.imgStudioCats = new Set(["main"]);
    } else if (p === "only_mv") {
      state.imgStudioCats = new Set(["multiview"]);
    } else {
      state.imgStudioCats = new Set(["main", "intro", "dimensions", "scenarios", "sku"]);
    }
    syncImgStudioCatUI();
  });
  $("btnToggleImgCustomCats")?.addEventListener("click", () => {
    state.imgCustomCatsOpen = !state.imgCustomCatsOpen;
    syncImgStudioCatUI();
  });
  $("btnToggleImgAdv")?.addEventListener("click", () => {
    state.imgAdvOpen = !state.imgAdvOpen;
    syncImgAdvSummaryUI();
  });
  for (const id of ["selImgStudioLang", "selImgStudioAspect", "selImgStudioRes", "selImgUnitSystem", "chkImgCleanWatermarks"]) {
    $(id)?.addEventListener("change", () => syncImgAdvSummaryUI());
  }
  $("inpImgStudioSkus")?.addEventListener("input", () => syncImgAdvSummaryUI());
  $("imgStudioCatChips")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".fb-tag-btn[data-img-cat]");
    if (!btn) return;
    const cat = btn.dataset.imgCat || "";
    if (!cat) return;
    if (state.imgStudioCats.has(cat)) {
      if (state.imgStudioCats.size <= 1) {
        showToast("请至少保留 1 个生图模块");
        return;
      }
      state.imgStudioCats.delete(cat);
    } else {
      state.imgStudioCats.add(cat);
    }
    syncImgStudioCatUI();
  });
  $("btnPickImgStudioExtra")?.addEventListener("click", () => $("inpImgStudioExtraFiles")?.click());
  $("inpImgStudioExtraFiles")?.addEventListener("change", (e) => {
    const picked = Array.from(e.target.files || []).filter((f) => f && f.type.startsWith("image/"));
    e.target.value = "";
    if (!picked.length) return;
    for (const f of picked) {
      if (state.imgStudioExtraFiles.length >= 2) {
        showToast("最多补传 2 张侧面/背面参考图");
        break;
      }
      state.imgStudioExtraFiles.push(f);
      state.imgStudioExtraUrls.push(URL.createObjectURL(f));
    }
    renderImgStudioExtraThumbs();
  });
  $("imgStudioExtraThumbs")?.addEventListener("click", (e) => {
    const delBtn = e.target.closest(".img-extra-thumb-del[data-extra-idx]");
    if (!delBtn) return;
    const idx = Number(delBtn.dataset.extraIdx);
    if (Number.isFinite(idx) && idx >= 0 && idx < state.imgStudioExtraFiles.length) {
      const [removedUrl] = state.imgStudioExtraUrls.splice(idx, 1);
      state.imgStudioExtraFiles.splice(idx, 1);
      if (removedUrl) {
        try {
          URL.revokeObjectURL(removedUrl);
        } catch {
          // ignore
        }
      }
      renderImgStudioExtraThumbs();
    }
  });
  $("imgStudioForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const isZh = state.imgStudioMode === "zh_to_en";
    const pid = $("selImgStudioProduct")?.value || "";
    const name = $("inpImgStudioName")?.value.trim() || "";
    const fd = new FormData();

    if (isZh) {
      if (!state.imgZhFiles.length) {
        showToast("请先拖入或选择至少 1 张需要转英文版的中文主图/详情图");
        return;
      }
      fd.append("studio_mode", "zh_to_en");
      for (const item of state.imgZhFiles.slice(0, 10)) {
        fd.append("zh_images", item.file);
      }
      fd.append("product_name", name || state.imgZhFiles[0].file.name.replace(/\.[^.]+$/, "").slice(0, 40));
      fd.append("size_spec", $("inpImgStudioSize")?.value.trim() || "");
      fd.append("selling_points", $("inpImgZhGlossary")?.value.trim() || "");
      fd.append("categories", "zh_to_en");
      fd.append("target_language", "en");
      fd.append("aspect_ratio", $("selImgStudioAspect")?.value || "auto");
      fd.append("resolution", $("selImgStudioRes")?.value || "2K");
      fd.append("unit_system", $("selImgUnitSystem")?.value || "dual");
      fd.append("clean_watermarks", $("chkImgCleanWatermarks")?.checked !== false ? "true" : "false");
    } else {
      if (!pid && !state.imgStudioFile) {
        showToast("请先从产品库选商品，或上传一张产品图");
        return;
      }
      if (!name) {
        showToast("请填写产品名称");
        $("inpImgStudioName")?.focus();
        return;
      }
      fd.append("studio_mode", "suite");
      if (state.imgStudioFile) fd.append("product_image", state.imgStudioFile);
      if (pid) fd.append("product_id", pid);
      fd.append("product_name", name);
      fd.append("size_spec", $("inpImgStudioSize")?.value.trim() || "");
      fd.append("selling_points", $("inpImgStudioPoints")?.value.trim() || "");
      fd.append("sku_specs", $("inpImgStudioSkus")?.value.trim() || "");
      fd.append("categories", Array.from(state.imgStudioCats).join(","));
      fd.append("target_language", $("selImgStudioLang")?.value || "en");
      fd.append("aspect_ratio", $("selImgStudioAspect")?.value || "auto");
      fd.append("resolution", $("selImgStudioRes")?.value || "2K");
      if (state.imgStudioCats.has("multiview")) {
        fd.append("multiview_style", $("selImgStudioMvStyle")?.value || "ortho_4");
        fd.append("back_detail_notes", $("inpImgStudioBackNotes")?.value.trim() || "");
        for (const exf of state.imgStudioExtraFiles.slice(0, 2)) {
          fd.append("extra_images", exf);
        }
      }
    }

    const btn = $("btnSubmitImgStudio");
    btn.disabled = true;
    btn.textContent = "提交中...";
    try {
      const typedSize = $("inpImgStudioSize")?.value.trim() || "";
      if (!isZh && pid && typedSize) {
        const libProd = state.products.find((p) => p.product_id === pid);
        if (libProd && !(libProd.size_spec || "").trim()) {
          fetchJson(`/api/remake/products/${encodeURIComponent(pid)}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ size_spec: typedSize }),
          })
            .then(() => loadProducts())
            .catch(() => {});
        }
      }
      await fetchJson("/api/image-studio/jobs", { method: "POST", body: fd });
      if (isZh) {
        clearImgZhFiles();
      }
      state.imgStudioPage = 1;
      state.imgStudioStatusFilter = "";
      if ($("selImgStudioStatus")) $("selImgStudioStatus").value = "";
      await loadImageStudioJobs();
      switchImgStudioSubtab("gallery");
      showToast(
        isZh
          ? "已提交中文图批量转英文版队列，正在通过 Google Flow 逐张生成！"
          : "已提交至 Ego Lite · Google Flow 生图队列，正在实时跟踪出图！"
      );
    } catch (err) {
      showToast(`提交失败：${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = isZh ? "一键批量生成英文版图片" : "开始生成产品套图";
    }
  });
  document.querySelectorAll(".img-subtab").forEach((btn) => {
    btn.addEventListener("click", () => {
      switchImgStudioSubtab(btn.dataset.imgSubtab || "create");
    });
  });
  $("imgStudioActiveStrip")?.addEventListener("click", () => switchImgStudioSubtab("gallery"));
  $("btnGoImgCreate")?.addEventListener("click", () => switchImgStudioSubtab("create"));
  $("btnEmptyGoImgCreate")?.addEventListener("click", () => switchImgStudioSubtab("create"));
  document.querySelectorAll(".img-seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.imgStudioScope = btn.dataset.imgScope || "all";
      state.imgStudioPage = 1;
      if (state.imgStudioScope === "mine") {
        state.imgStudioOwnerFilter = "";
        if ($("selImgStudioOwner")) $("selImgStudioOwner").value = "";
      }
      document.querySelectorAll(".img-seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      renderImageStudioJobs();
    });
  });
  $("selImgStudioOwner")?.addEventListener("change", (e) => {
    state.imgStudioOwnerFilter = e.target.value || "";
    state.imgStudioPage = 1;
    if (state.imgStudioOwnerFilter) {
      state.imgStudioScope = "all";
      document.querySelectorAll(".img-seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.imgScope === "all"));
    }
    renderImageStudioJobs();
  });
  $("imgStudioOwnerChips")?.addEventListener("click", (e) => {
    const chip = e.target.closest(".img-owner-chip[data-owner-chip]");
    if (!chip) return;
    const key = chip.dataset.ownerChip || "__all__";
    state.imgStudioPage = 1;
    if (key === "__all__") {
      state.imgStudioScope = "all";
      state.imgStudioOwnerFilter = "";
    } else if (key === "__mine__") {
      state.imgStudioScope = "mine";
      state.imgStudioOwnerFilter = "";
    } else {
      state.imgStudioScope = "all";
      state.imgStudioOwnerFilter = key;
    }
    document.querySelectorAll(".img-seg-btn").forEach((b) =>
      b.classList.toggle("active", b.dataset.imgScope === state.imgStudioScope)
    );
    if ($("selImgStudioOwner")) $("selImgStudioOwner").value = state.imgStudioOwnerFilter;
    renderImageStudioJobs();
  });
  $("selImgStudioStatus")?.addEventListener("change", (e) => {
    state.imgStudioStatusFilter = e.target.value || "";
    state.imgStudioPage = 1;
    renderImageStudioJobs();
  });
  $("selImgStudioLangFilter")?.addEventListener("change", (e) => {
    state.imgStudioLangFilter = e.target.value || "";
    state.imgStudioPage = 1;
    renderImageStudioJobs();
  });
  $("inpSearchImgStudio")?.addEventListener("input", (e) => {
    state.imgStudioQuery = e.target.value || "";
    state.imgStudioPage = 1;
    renderImageStudioJobs();
  });
  $("selImgStudioPageSize")?.addEventListener("change", (e) => {
    const val = Number(e.target.value || "6");
    if ([6, 12, 24].includes(val)) {
      state.imgStudioPageSize = val;
      state.imgStudioPage = 1;
      try {
        localStorage.setItem("remake_img_studio_page_size", String(val));
      } catch {
        // ignore
      }
      renderImageStudioJobs();
    }
  });
  const jumpImgStudioPage = (nextPage) => {
    const n = Number(nextPage);
    if (!Number.isFinite(n) || n < 1) return;
    state.imgStudioPage = Math.floor(n);
    renderImageStudioJobs();
    $("imgStudioGalleryPane")?.scrollIntoView({ behavior: "smooth", block: "start" });
  };
  $("imgStudioPagination")?.addEventListener("click", (e) => {
    const jumpBtn = e.target.closest("#btnImgStudioPageJump");
    if (jumpBtn) {
      jumpImgStudioPage($("inpImgStudioPageJump")?.value);
      return;
    }
    const pageBtn = e.target.closest(".page-btn[data-img-page]");
    if (!pageBtn || pageBtn.disabled) return;
    jumpImgStudioPage(pageBtn.dataset.imgPage);
  });
  $("imgStudioPagination")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target?.id === "inpImgStudioPageJump") {
      e.preventDefault();
      jumpImgStudioPage(e.target.value);
    }
  });
  $("imgStudioJobList")?.addEventListener("click", async (e) => {
    const compareBtn = e.target.closest(".btn-img-compare");
    if (compareBtn) {
      const jid = compareBtn.dataset.jid;
      const iid = compareBtn.dataset.iid;
      const job = state.imgStudioJobs.find((x) => x.job_id === jid);
      const item = (job?.items || []).find((x) => x.item_id === iid);
      if (job && item && item.source_rel && item.output_rel) {
        const srcUrl = `/image-studio-files/${job.job_id}/${item.source_rel}`;
        const stamp = item.completed_at ? `?t=${encodeURIComponent(item.completed_at)}` : "";
        const outUrl = `/image-studio-files/${job.job_id}/${item.output_rel}${stamp}`;
        const extMatch = String(item.output_rel || "").match(/\.[a-z0-9]+$/i);
        const dlExt = extMatch ? extMatch[0] : ".jpg";
        const dlName = `${job.product_name || job.job_id}_${item.title || item.item_id}${dlExt}`;
        const dlUrl = `/image-studio-files/${job.job_id}/${item.output_rel}?download=1&name=${encodeURIComponent(dlName)}`;
        openImgCompareModal(srcUrl, outUrl, item.title || job.product_name, dlUrl);
      }
      return;
    }
    const retryBtn = e.target.closest(".btn-img-retry");
    if (retryBtn) {
      try {
        await fetchJson(`/api/image-studio/jobs/${encodeURIComponent(retryBtn.dataset.jid)}/retry`, { method: "POST" });
        showToast("已重新排队生图（已完成图片自动保留）");
        await loadImageStudioJobs();
      } catch (err) {
        showToast(err.message);
      }
      return;
    }
    const delBtn = e.target.closest(".btn-img-del");
    if (delBtn) {
      const targetJob = state.imgStudioJobs.find((x) => x.job_id === delBtn.dataset.jid);
      const confirmMsg = targetJob?.status === "queued" ? "确定取消并移除这条排队中的生图任务？" : "确定删除这条产品生图任务及成图？";
      if (!window.confirm(confirmMsg)) return;
      try {
        await fetchJson(`/api/image-studio/jobs/${encodeURIComponent(delBtn.dataset.jid)}`, { method: "DELETE" });
        showToast(targetJob?.status === "queued" ? "已取消排队生图任务" : "已删除生图任务");
        await loadImageStudioJobs();
      } catch (err) {
        showToast(err.message);
      }
      return;
    }
    const regenBtn = e.target.closest(".btn-img-regen");
    if (regenBtn) {
      const jid = regenBtn.dataset.jid;
      const iid = regenBtn.dataset.iid;
      const job = state.imgStudioJobs.find((x) => x.job_id === jid);
      const item = (job?.items || []).find((x) => x.item_id === iid);
      const nextPrompt = window.prompt("修改或直接确认该张图片的生图提示词（留空保持原词重抽）：", item?.prompt || "");
      if (nextPrompt === null) return;
      try {
        await fetchJson(`/api/image-studio/jobs/${encodeURIComponent(jid)}/items/${encodeURIComponent(iid)}/regenerate`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ prompt: nextPrompt.trim() || null }),
        });
        showToast("已排队单张重抽");
        await loadImageStudioJobs();
      } catch (err) {
        showToast(err.message);
      }
      return;
    }
    const splitBtn = e.target.closest(".btn-img-split-mv");
    if (splitBtn && !splitBtn.disabled) {
      splitBtn.disabled = true;
      const origTxt = splitBtn.textContent;
      splitBtn.textContent = "切分中...";
      try {
        await fetchJson(
          `/api/image-studio/jobs/${encodeURIComponent(splitBtn.dataset.jid)}/items/${encodeURIComponent(splitBtn.dataset.iid)}/split-views`,
          { method: "POST" }
        );
        showToast("已无损切分为 4 张独立单视角高清白底图（支持单独下载或存入产品库）！");
        await loadImageStudioJobs();
      } catch (err) {
        showToast(`切分失败：${err.message}`);
      } finally {
        splitBtn.disabled = false;
        splitBtn.textContent = origTxt;
      }
      return;
    }
    const saveBtn = e.target.closest(".btn-img-save-lib");
    if (saveBtn) {
      const jid = saveBtn.dataset.jid;
      const iid = saveBtn.dataset.iid;
      const job = state.imgStudioJobs.find((x) => x.job_id === jid);
      const item = (job?.items || []).find((x) => x.item_id === iid);
      const name = window.prompt("请输入存入公司产品库的名称：", (item?.title || job?.product_name || "").slice(0, 40));
      if (name === null) return;
      try {
        await fetchJson(`/api/image-studio/jobs/${encodeURIComponent(jid)}/items/${encodeURIComponent(iid)}/save-to-library`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: name.trim(), size_spec: job?.size_spec || "" }),
        });
        showToast("已存入公司共享产品库，可在视频复刻直接选用！");
        await loadProducts();
      } catch (err) {
        showToast(err.message);
      }
    }
  });
}
