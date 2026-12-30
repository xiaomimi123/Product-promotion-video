import { $, buildPageNumbers, debounce, escapeHtml, fetchJson, showToast, state } from "./state.js?v=1.29.0";
import { getSelectedLibraryProduct, renderCreateProducts } from "./create.js?v=1.29.0";
import { renderImageStudioProductOptions } from "./image_studio.js?v=1.29.0";

/**
 * 板块 3：公司共享产品库、单品尺寸规范、标准分页与专属音效绑定。
 */

export function renderLibraryPagination(totalItems, totalPages, startIdx, endIdx) {
  const wrap = $("libraryPagination");
  const rangeEl = $("libraryRangeInfo");
  if (rangeEl) {
    rangeEl.textContent =
      totalItems > 0
        ? `第 ${startIdx + 1}~${endIdx} 款 · 共 ${totalItems} 款`
        : "共 0 款";
  }
  if (!wrap) return;
  if (totalItems === 0 || totalPages <= 1) {
    wrap.classList.add("hidden");
    wrap.innerHTML = "";
    return;
  }
  const nums = buildPageNumbers(state.libProdPage, totalPages);
  const btnsHtml = nums
    .map((item) =>
      item === "..."
        ? `<span class="page-ellipsis">…</span>`
        : `<button type="button" class="page-btn ${item === state.libProdPage ? "active" : ""}" data-lib-page="${item}">${item}</button>`
    )
    .join("");
  wrap.classList.remove("hidden");
  wrap.innerHTML = `
    <div class="page-info">共 <strong>${totalItems}</strong> 款产品 · 第 <strong>${state.libProdPage}</strong> / ${totalPages} 页</div>
    <div class="page-controls">
      <button type="button" class="page-btn" data-lib-page="${state.libProdPage - 1}" ${state.libProdPage <= 1 ? "disabled" : ""}>上一页</button>
      ${btnsHtml}
      <button type="button" class="page-btn" data-lib-page="${state.libProdPage + 1}" ${state.libProdPage >= totalPages ? "disabled" : ""}>下一页</button>
      <span class="page-jump">
        <span>跳至</span>
        <input id="inpLibProdPageJump" class="page-jump-input" type="number" min="1" max="${totalPages}" value="${state.libProdPage}" aria-label="产品库跳转页码" />
        <button type="button" id="btnLibProdPageJump" class="page-btn">跳转</button>
      </span>
    </div>
  `;
}

export function renderProductLibrary() {
  $("navProdCount").textContent = String(state.products.length);
  const grid = $("libraryGrid");
  const empty = $("libraryEmpty");
  const toolbar = $("libraryToolbar");
  const catWrap = $("libraryCatChips");

  if (!state.products.length) {
    toolbar?.classList.add("hidden");
    grid.innerHTML = "";
    empty.textContent = "产品库还是空的，点击右上角「+ 添加产品」上传第一张公司产品图。";
    empty.classList.remove("hidden");
    renderLibraryPagination(0, 1, 0, 0);
    return;
  }

  toolbar?.classList.remove("hidden");
  const pageSizeSel = $("selLibraryPageSize");
  if (pageSizeSel && String(pageSizeSel.value) !== String(state.libProdPageSize)) {
    pageSizeSel.value = String(state.libProdPageSize);
  }
  const missingSizeCount = state.products.filter((p) => !(p.size_spec || "").trim()).length;
  const categories = Array.from(new Set(state.products.map((p) => (p.category || "").trim()).filter(Boolean)));
  if (state.libProdCat && state.libProdCat !== "__missing_size__" && !categories.includes(state.libProdCat)) {
    state.libProdCat = "";
  }
  if (state.libProdCat === "__missing_size__" && missingSizeCount === 0) {
    state.libProdCat = "";
  }
  if (catWrap) {
    const chips = [
      `<button type="button" class="cat-chip-btn ${state.libProdCat === "" ? "active" : ""}" data-cat="">全部 (${state.products.length})</button>`,
      ...(missingSizeCount > 0
        ? [
            `<button type="button" class="cat-chip-btn warn ${state.libProdCat === "__missing_size__" ? "active" : ""}" data-cat="__missing_size__">待补尺寸 (${missingSizeCount})</button>`,
          ]
        : []),
      ...categories.map(
        (c) =>
          `<button type="button" class="cat-chip-btn ${state.libProdCat === c ? "active" : ""}" data-cat="${escapeHtml(c)}">${escapeHtml(c)}</button>`
      ),
    ];
    catWrap.innerHTML = chips.join("");
  }

  const q = state.libProdQuery.trim().toLowerCase();
  const visibleProducts = state.products.filter((p) => {
    if (state.libProdCat === "__missing_size__" && (p.size_spec || "").trim()) return false;
    if (state.libProdCat && state.libProdCat !== "__missing_size__" && (p.category || "").trim() !== state.libProdCat) return false;
    if (q && !`${p.name} ${p.category || ""}`.toLowerCase().includes(q)) return false;
    return true;
  });

  if (!visibleProducts.length) {
    grid.innerHTML = "";
    empty.textContent = "没有匹配筛选条件的产品。";
    empty.classList.remove("hidden");
    renderLibraryPagination(0, 1, 0, 0);
    return;
  }
  empty.classList.add("hidden");

  const totalItems = visibleProducts.length;
  const pageSize = Math.max(8, Number(state.libProdPageSize || 16));
  const totalPages = Math.max(1, Math.ceil(totalItems / pageSize));
  if (state.libProdPage > totalPages) state.libProdPage = totalPages;
  if (state.libProdPage < 1) state.libProdPage = 1;
  const startIdx = (state.libProdPage - 1) * pageSize;
  const endIdx = Math.min(totalItems, startIdx + pageSize);
  const pageProducts = visibleProducts.slice(startIdx, endIdx);
  renderLibraryPagination(totalItems, totalPages, startIdx, endIdx);

  grid.innerHTML = pageProducts
    .map(
      (p) => `
      <article class="lib-card">
        <div class="lib-img-box">
          <img src="/api/remake/products/${encodeURIComponent(p.product_id)}/image?thumb=1&v=${encodeURIComponent(p.updated_at || "1")}" alt="${escapeHtml(p.name)}" decoding="async" loading="lazy" />
        </div>
        <div class="lib-body">
          <div class="lib-name" title="${escapeHtml(p.name)}">${escapeHtml(p.name)}</div>
          ${
            p.size_spec
              ? `<div class="lib-size-line" title="${escapeHtml(p.size_spec)}">尺寸：${escapeHtml(p.size_spec)}</div>`
              : `<div class="lib-quick-size-row">
                  <input type="text" class="lib-quick-size-inp" data-pid="${escapeHtml(p.product_id)}" maxlength="80" placeholder="补真实尺寸（回车即存）：如 直径5.5cm" />
                  <button type="button" class="btn-quick-save-size" data-pid="${escapeHtml(p.product_id)}">保存</button>
                </div>`
          }
          <div class="lib-footer">
            <span>
              ${p.category ? `<span class="cat-tag">${escapeHtml(p.category)}</span>` : ""}
              ${p.has_sfx ? `<span class="sfx-pill-badge" title="${escapeHtml(p.sfx_label || "专属音效")}">音效 ${p.sfx_duration_sec ? `${p.sfx_duration_sec}s` : ""}</span>` : ""}
            </span>
            <div class="lib-actions">
              <button type="button" class="text-action btn-edit-prod" data-pid="${escapeHtml(p.product_id)}">编辑/音效</button>
              <button type="button" class="text-action danger btn-del-prod" data-pid="${escapeHtml(p.product_id)}">删除</button>
            </div>
          </div>
        </div>
      </article>
    `
    )
    .join("");

  const saveQuickLibProductSize = async (pid, rawSize, btnEl = null) => {
    const clean = (rawSize || "").trim();
    if (!clean) {
      showToast("请先输入产品真实尺寸（如：直径约 5.5cm，单手可握）");
      return false;
    }
    if (btnEl) btnEl.disabled = true;
    try {
      await fetchJson(`/api/remake/products/${encodeURIComponent(pid)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ size_spec: clean }),
      });
      showToast("产品真实尺寸已保存并同步全员产品库");
      await loadProducts();
      renderImageStudioProductOptions();
      return true;
    } catch (err) {
      showToast(err.message);
      return false;
    } finally {
      if (btnEl) btnEl.disabled = false;
    }
  };

  grid.querySelectorAll(".btn-quick-save-size").forEach((btn) => {
    btn.addEventListener("click", () => {
      const pid = btn.dataset.pid || "";
      const inp = btn.closest(".lib-quick-size-row")?.querySelector(".lib-quick-size-inp");
      saveQuickLibProductSize(pid, inp?.value || "", btn);
    });
  });

  grid.querySelectorAll(".lib-quick-size-inp").forEach((inp) => {
    inp.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        const btn = inp.closest(".lib-quick-size-row")?.querySelector(".btn-quick-save-size");
        saveQuickLibProductSize(inp.dataset.pid || "", inp.value, btn);
      }
    });
  });

  grid.querySelectorAll(".btn-edit-prod").forEach((btn) => {
    btn.addEventListener("click", () => {
      const prod = state.products.find((x) => x.product_id === btn.dataset.pid);
      if (prod) openProductModal(prod);
    });
  });

  grid.querySelectorAll(".btn-del-prod").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!window.confirm("从产品库删除该产品？（不影响已提交的历史任务）")) return;
      try {
        await fetchJson(`/api/remake/products/${encodeURIComponent(btn.dataset.pid)}`, { method: "DELETE" });
        if (state.selectedProductId === btn.dataset.pid) state.selectedProductId = "";
        showToast("已从产品库移除");
        await loadProducts();
      } catch (err) {
        showToast(err.message);
      }
    });
  });
}

export function revokeModalImageUrl() {
  if (state.modalImageUrl) {
    URL.revokeObjectURL(state.modalImageUrl);
    state.modalImageUrl = "";
  }
}

export function revokeModalSfxUrl() {
  if (state.modalSfxUrl) {
    URL.revokeObjectURL(state.modalSfxUrl);
    state.modalSfxUrl = "";
  }
}

export function syncModalSfxUi(existingProduct = null) {
  const statusEl = $("modalSfxStatus");
  const audioEl = $("modalSfxPreview");
  const labelInp = $("inpModalSfxLabel");
  const btnRemove = $("btnRemoveModalSfx");
  const btnPick = $("btnPickModalSfx");
  if (!statusEl || !audioEl) return;

  if (state.modalSfxFile) {
    statusEl.textContent = `待上传音效：${state.modalSfxFile.name}`;
    audioEl.src = state.modalSfxUrl;
    audioEl.classList.remove("hidden");
    labelInp?.classList.remove("hidden");
    btnRemove?.classList.remove("hidden");
    if (btnPick) btnPick.textContent = "重选音效";
  } else if (existingProduct && existingProduct.has_sfx && !state.modalSfxRemoved) {
    const durTxt = existingProduct.sfx_duration_sec ? ` (${existingProduct.sfx_duration_sec}s)` : "";
    statusEl.textContent = `已绑定：${existingProduct.sfx_label || "产品专属音效"}${durTxt}`;
    audioEl.src = `/api/remake/products/${encodeURIComponent(existingProduct.product_id)}/sfx?t=${encodeURIComponent(existingProduct.updated_at || "")}`;
    audioEl.classList.remove("hidden");
    labelInp?.classList.add("hidden");
    btnRemove?.classList.remove("hidden");
    if (btnPick) btnPick.textContent = "替换音效";
  } else {
    statusEl.textContent = "未绑定专属音效（支持上传 WAV/MP3 或纯发声短视频自动提取）";
    audioEl.pause();
    audioEl.removeAttribute("src");
    audioEl.classList.add("hidden");
    labelInp?.classList.add("hidden");
    btnRemove?.classList.add("hidden");
    if (btnPick) btnPick.textContent = "上传音效";
  }
}

export function openProductModal(product = null) {
  state.editingProductId = product ? product.product_id : null;
  state.modalImageFile = null;
  state.modalSfxFile = null;
  state.modalSfxRemoved = false;
  state.modalHasExistingSfx = Boolean(product && product.has_sfx);
  revokeModalImageUrl();
  revokeModalSfxUrl();
  $("inpModalProdImg").value = "";
  if ($("inpModalProdSfx")) $("inpModalProdSfx").value = "";
  if ($("inpModalSfxLabel")) $("inpModalSfxLabel").value = product?.sfx_label || "";
  $("modalImgPreview").removeAttribute("src");
  $("modalImgPreview").classList.add("hidden");
  $("modalImgPlaceholder").classList.remove("hidden");

  if (product) {
    $("productModalTitle").textContent = "编辑产品、尺寸与专属音效";
    $("modalImageField").classList.add("hidden");
    $("modalSingleSkuRow")?.classList.add("hidden");
    $("inpModalProdName").value = product.name || "";
    $("inpModalProdSize").value = product.size_spec || "";
    $("inpModalProdCat").value = product.category || "";
  } else {
    $("productModalTitle").textContent = "添加单品到产品库";
    $("modalImageField").classList.remove("hidden");
    $("modalSingleSkuRow")?.classList.remove("hidden");
    if ($("chkModalSingleSku")) $("chkModalSingleSku").checked = false;
    $("inpModalProdName").value = "";
    $("inpModalProdSize").value = "";
    $("inpModalProdCat").value = "";
  }
  syncModalSfxUi(product);
  $("productModal").classList.remove("hidden");
  $("inpModalProdName").focus();
}

export function closeProductModal() {
  revokeModalImageUrl();
  revokeModalSfxUrl();
  const audioEl = $("modalSfxPreview");
  if (audioEl) {
    audioEl.pause();
    audioEl.removeAttribute("src");
  }
  $("productModal").classList.add("hidden");
}

/* ==================== 数据拉取 ==================== */
export async function loadProducts() {
  try {
    state.products = await fetchJson("/api/remake/products");
    if (state.selectedProductId && !state.products.some((p) => p.product_id === state.selectedProductId)) {
      state.selectedProductId = "";
    }
    renderCreateProducts();
    renderProductLibrary();
  } catch {
    // ignore
  }
}

export function bindProductsEvents() {
  const debouncedLibSearch = debounce(() => renderProductLibrary(), 80);
  $("inpSearchProducts")?.addEventListener("input", (e) => {
    state.libProdQuery = e.target.value;
    state.libProdPage = 1;
    debouncedLibSearch();
  });
  $("libraryCatChips")?.addEventListener("click", (e) => {
    const chip = e.target.closest(".cat-chip-btn");
    if (!chip) return;
    state.libProdCat = chip.dataset.cat || "";
    state.libProdPage = 1;
    renderProductLibrary();
  });
  $("selLibraryPageSize")?.addEventListener("change", (e) => {
    const val = Number(e.target.value || "16");
    if ([16, 32, 48].includes(val)) {
      state.libProdPageSize = val;
      state.libProdPage = 1;
      try {
        localStorage.setItem("remake_lib_prod_page_size", String(val));
      } catch {
        // ignore
      }
      renderProductLibrary();
    }
  });
  const jumpLibProdPage = (nextPage) => {
    const n = Number(nextPage);
    if (!Number.isFinite(n) || n < 1) return;
    state.libProdPage = Math.floor(n);
    renderProductLibrary();
    $("viewProducts")?.scrollIntoView({ behavior: "smooth", block: "start" });
  };
  $("libraryPagination")?.addEventListener("click", (e) => {
    if (e.target.closest("#btnLibProdPageJump")) {
      jumpLibProdPage($("inpLibProdPageJump")?.value);
      return;
    }
    const pageBtn = e.target.closest(".page-btn[data-lib-page]");
    if (!pageBtn || pageBtn.disabled) return;
    jumpLibProdPage(pageBtn.dataset.libPage);
  });
  $("libraryPagination")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target?.id === "inpLibProdPageJump") {
      e.preventDefault();
      jumpLibProdPage(e.target.value);
    }
  });

  // 产品库弹窗与新建页快捷补尺寸
  $("btnAddProduct").addEventListener("click", () => openProductModal(null));
  $("btnEditSelectedProdSize")?.addEventListener("click", () => {
    const prod = getSelectedLibraryProduct();
    if (prod) openProductModal(prod);
  });
  const handleSaveQuickSelectedSize = async () => {
    const prod = getSelectedLibraryProduct();
    const inp = $("inpQuickSelectedProdSize");
    const btn = $("btnSaveQuickSelectedProdSize");
    if (!prod || !inp) return;
    const clean = inp.value.trim();
    if (!clean) {
      showToast("请先输入产品真实尺寸（如：直径约 5.5cm）");
      inp.focus();
      return;
    }
    if (btn) btn.disabled = true;
    try {
      await fetchJson(`/api/remake/products/${encodeURIComponent(prod.product_id)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ size_spec: clean }),
      });
      showToast("尺寸已保存至产品库，已为当前任务锁定比例");
      await loadProducts();
    } catch (err) {
      showToast(err.message);
    } finally {
      if (btn) btn.disabled = false;
    }
  };
  $("btnSaveQuickSelectedProdSize")?.addEventListener("click", handleSaveQuickSelectedSize);
  $("inpQuickSelectedProdSize")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      handleSaveQuickSelectedSize();
    }
  });
  document.querySelectorAll(".size-chip-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const inp = $("inpModalProdSize");
      if (inp) {
        inp.value = btn.dataset.sizeTpl || "";
        inp.focus();
      }
    });
  });
  $("btnCloseProdModal").addEventListener("click", closeProductModal);
  $("btnCancelProdModal").addEventListener("click", closeProductModal);
  $("productModal").addEventListener("click", (e) => {
    if (e.target === $("productModal")) closeProductModal();
  });
  $("modalImgDrop").addEventListener("click", () => $("inpModalProdImg").click());
  $("inpModalProdImg").addEventListener("change", (e) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    if (!f) return;
    state.modalImageFile = f;
    revokeModalImageUrl();
    state.modalImageUrl = URL.createObjectURL(f);
    $("modalImgPreview").src = state.modalImageUrl;
    $("modalImgPreview").classList.remove("hidden");
    $("modalImgPlaceholder").classList.add("hidden");
    if (!$("inpModalProdName").value.trim()) {
      $("inpModalProdName").value = f.name.replace(/\.[^.]+$/, "");
    }
  });
  $("btnPickModalSfx")?.addEventListener("click", () => $("inpModalProdSfx")?.click());
  $("inpModalProdSfx")?.addEventListener("change", (e) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    if (!f) return;
    revokeModalSfxUrl();
    state.modalSfxFile = f;
    state.modalSfxUrl = URL.createObjectURL(f);
    state.modalSfxRemoved = false;
    if ($("inpModalSfxLabel") && !$("inpModalSfxLabel").value.trim()) {
      $("inpModalSfxLabel").value = f.name.replace(/\.[^.]+$/, "");
    }
    syncModalSfxUi(state.products.find((x) => x.product_id === state.editingProductId) || null);
  });
  $("btnRemoveModalSfx")?.addEventListener("click", () => {
    revokeModalSfxUrl();
    state.modalSfxFile = null;
    state.modalSfxRemoved = true;
    syncModalSfxUi(null);
  });
  $("productModalForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const name = $("inpModalProdName").value.trim();
    const sizeSpec = $("inpModalProdSize")?.value.trim() || "";
    const category = $("inpModalProdCat").value.trim();
    const sfxLabel = $("inpModalSfxLabel")?.value.trim() || "";
    if (!name) {
      showToast("请填写产品名称");
      return;
    }
    if (!sizeSpec) {
      showToast("请填写产品真实尺寸/比例说明（如：直径约 15cm，成年人单手可握）");
      $("inpModalProdSize")?.focus();
      return;
    }

    const saveBtn = $("btnSaveProdModal");
    saveBtn.disabled = true;
    try {
      if (state.editingProductId) {
        await fetchJson(`/api/remake/products/${encodeURIComponent(state.editingProductId)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name, category, size_spec: sizeSpec }),
        });
        if (state.modalSfxFile) {
          const sfd = new FormData();
          sfd.append("file", state.modalSfxFile);
          sfd.append("label", sfxLabel);
          await fetchJson(`/api/remake/products/${encodeURIComponent(state.editingProductId)}/sfx`, {
            method: "POST",
            body: sfd,
          });
        } else if (state.modalSfxRemoved && state.modalHasExistingSfx) {
          await fetchJson(`/api/remake/products/${encodeURIComponent(state.editingProductId)}/sfx`, {
            method: "DELETE",
          });
        }
        showToast("产品信息、尺寸与音效已更新");
      } else {
        if (!state.modalImageFile) {
          showToast("请先上传单品产品图片");
          saveBtn.disabled = false;
          return;
        }
        if ($("chkModalSingleSku") && !$("chkModalSingleSku").checked) {
          showToast("请先勾选确认上传的是「单品单色纯图」（非 4 色合集/多图拼接）");
          saveBtn.disabled = false;
          return;
        }
        const fd = new FormData();
        fd.append("file", state.modalImageFile);
        fd.append("name", name);
        fd.append("size_spec", sizeSpec);
        fd.append("category", category);
        if (state.modalSfxFile) {
          fd.append("sfx_file", state.modalSfxFile);
          fd.append("sfx_label", sfxLabel);
        }
        await fetchJson("/api/remake/products", { method: "POST", body: fd });
        showToast("已添加到产品库");
      }
      closeProductModal();
      await loadProducts();
    } catch (err) {
      showToast(err.message);
    } finally {
      saveBtn.disabled = false;
    }
  });
}
