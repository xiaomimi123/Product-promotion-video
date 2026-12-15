const state = {
  view: "create", // create | tasks | products
  lanUrl: "",
  userName: localStorage.getItem("remake_submitter") || "",
  products: [],
  jobs: [],

  // 新建复刻表单状态
  videoFile: null,
  selectedProductId: "",
  tempProductFile: null,
  tempProductUrl: "",
  mode: "swap",

  // 任务与成片筛选状态
  doneScope: "all", // all | mine
  searchQuery: "",
  previewTrack: {},

  // 产品弹窗状态
  editingProductId: null,
  modalImageFile: null,
};

const $ = (id) => document.getElementById(id);

let toastTimer = null;
function showToast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 2600);
}

function escapeHtml(s) {
  return String(s || "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function formatTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

async function fetchJson(url, opts = {}) {
  const resp = await fetch(url, opts);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.detail || `请求失败 (${resp.status})`);
  return data;
}

/* ==================== 导航与身份 ==================== */
function switchView(view) {
  state.view = view;
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === view);
  });
  $("viewCreate").classList.toggle("hidden", view !== "create");
  $("viewTasks").classList.toggle("hidden", view !== "tasks");
  $("viewProducts").classList.toggle("hidden", view !== "products");
}

function syncUserDisplay() {
  const name = state.userName.trim();
  $("sidebarUserText").textContent = name ? `当前：${name}` : "设置昵称";
  $("submitterHint").textContent = name
    ? `将以「${name}」署名提交`
    : "未设置昵称（可在左下角填写，方便筛选自己的成片）";
}

/* ==================== 板块 1：新建复刻 ==================== */
function renderCreateProducts() {
  const grid = $("createProductGrid");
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

  for (const p of state.products) {
    const selected = !state.tempProductFile && state.selectedProductId === p.product_id;
    cards.push(`
      <button type="button" class="prod-pick ${selected ? "selected" : ""}" data-pid="${escapeHtml(p.product_id)}" title="${escapeHtml(p.name)}">
        <img class="prod-pick-img" src="/api/remake/products/${encodeURIComponent(p.product_id)}/image" alt="${escapeHtml(p.name)}" loading="lazy" />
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
    });
  });
}

function setVideoFile(file) {
  if (!file) return;
  state.videoFile = file;
  $("videoFileName").textContent = file.name;
  $("videoLocalPreview").src = URL.createObjectURL(file);
  $("videoPlaceholder").classList.add("hidden");
  $("videoSelected").classList.remove("hidden");
}

function clearVideoFile() {
  state.videoFile = null;
  $("inpVideo").value = "";
  $("videoLocalPreview").removeAttribute("src");
  $("videoSelected").classList.add("hidden");
  $("videoPlaceholder").classList.remove("hidden");
}

function setTempProduct(file) {
  if (!file) return;
  state.tempProductFile = file;
  state.selectedProductId = "";
  state.tempProductUrl = URL.createObjectURL(file);
  renderCreateProducts();
}

function clearTempProduct() {
  state.tempProductFile = null;
  state.tempProductUrl = "";
  $("inpTempProduct").value = "";
}

/* ==================== 板块 2：任务与成片 ==================== */
function getStatusInfo(job) {
  switch (job.status) {
    case "queued_preprocess":
    case "preprocessing":
      return { text: "切镜中", cls: "running", pct: 20 };
    case "waiting_analysis":
      return { text: "待本机分析", cls: "waiting", pct: 40 };
    case "queued_render":
      return { text: "排队等副机", cls: "running", pct: 55 };
    case "generating": {
      const done = job.shots_done || 0;
      const total = job.shots_total || 1;
      const pct = Math.min(88, 55 + Math.round((done / total) * 33));
      return { text: `副机生成 ${done}/${total}`, cls: "running", pct };
    }
    case "compositing":
      return { text: "精修合成中", cls: "running", pct: 94 };
    case "failed":
      return { text: "失败", cls: "failed", pct: 100 };
    default:
      return { text: "处理中", cls: "running", pct: 30 };
  }
}

function renderTasksAndDone() {
  const activeJobs = state.jobs.filter((j) => j.status !== "done");
  const allDone = state.jobs.filter((j) => j.status === "done");

  // 左侧导航角标
  const badge = $("navActiveBadge");
  if (activeJobs.length > 0) {
    badge.textContent = String(activeJobs.length);
    badge.classList.remove("hidden");
  } else {
    badge.classList.add("hidden");
  }

  // 上区：进行中（无任务时隐藏）
  const activeSection = $("activeSection");
  const activeList = $("activeList");
  $("activeCountTag").textContent = String(activeJobs.length);

  if (!activeJobs.length) {
    activeSection.classList.add("hidden");
    activeList.innerHTML = "";
  } else {
    activeSection.classList.remove("hidden");
    activeList.innerHTML = activeJobs
      .map((j) => {
        const st = getStatusInfo(j);
        const modeText = j.mode === "remix" ? "去重二创" : "纯换品";
        const thumb = j.product_image_rel
          ? `<img class="mini-thumb" src="/remake-files/${j.job_id}/${j.product_image_rel}" alt="" />`
          : "";
        const canDel = !["preprocessing", "generating", "compositing"].includes(j.status);
        return `
          <div class="active-row">
            <div class="active-row-top">
              ${thumb}
              <div class="row-info">
                <div class="row-title">${escapeHtml(j.title)}</div>
                <div class="row-sub">${escapeHtml(j.submitter)} · ${modeText} · ${formatTime(j.created_at)}${j.note ? ` · ${escapeHtml(j.note)}` : ""}</div>
              </div>
              <div class="row-right">
                <span class="status-pill ${st.cls}">${st.text}</span>
                ${j.status === "failed" ? `<button type="button" class="text-action btn-retry" data-jid="${j.job_id}">重试</button>` : ""}
                ${canDel ? `<button type="button" class="text-action danger btn-del-job" data-jid="${j.job_id}">删除</button>` : ""}
              </div>
            </div>
            ${j.status !== "failed" ? `<div class="thin-bar"><div class="thin-bar-fill ${st.cls === "waiting" ? "waiting" : ""}" style="width:${st.pct}%"></div></div>` : ""}
            ${j.error_text ? `<div class="row-err">${escapeHtml(j.error_text)}</div>` : ""}
          </div>
        `;
      })
      .join("");
  }

  // 下区：成片库
  const me = state.userName.trim();
  const q = state.searchQuery.trim().toLowerCase();
  const visibleDone = allDone.filter((j) => {
    if (state.doneScope === "mine" && (!me || j.submitter !== me)) return false;
    if (q) {
      const hay = `${j.title} ${j.submitter} ${j.note}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  $("doneCountTag").textContent = String(visibleDone.length);
  const doneGrid = $("doneGrid");
  const doneEmpty = $("doneEmpty");

  if (!visibleDone.length) {
    doneGrid.innerHTML = "";
    doneEmpty.classList.remove("hidden");
  } else {
    doneEmpty.classList.add("hidden");
    doneGrid.innerHTML = visibleDone
      .map((j) => {
        const defaultTrack = j.output_subtitled_rel ? "sub" : "clean";
        const track = state.previewTrack[j.job_id] || defaultTrack;
        let srcRel = j.output_clean_rel;
        if (track === "sub" && j.output_subtitled_rel) srcRel = j.output_subtitled_rel;
        if (track === "ref" && j.reference_video_rel) srcRel = j.reference_video_rel;

        const safeName = (j.title || j.job_id).replace(/[\\/:*?"<>|]/g, "_");
        const subUrl = j.output_subtitled_rel
          ? `/remake-files/${j.job_id}/${j.output_subtitled_rel}?download=1&name=${encodeURIComponent(`${safeName}_贴字版.mp4`)}`
          : "";
        const cleanUrl = j.output_clean_rel
          ? `/remake-files/${j.job_id}/${j.output_clean_rel}?download=1&name=${encodeURIComponent(`${safeName}_纯净版.mp4`)}`
          : "";

        return `
          <article class="done-card">
            <div class="done-video-wrap">
              <video src="/remake-files/${j.job_id}/${srcRel}" controls playsinline preload="metadata"></video>
              <div class="track-switch">
                ${j.output_subtitled_rel ? `<button type="button" class="track-btn ${track === "sub" ? "active" : ""}" data-jid="${j.job_id}" data-track="sub">贴字</button>` : ""}
                <button type="button" class="track-btn ${track === "clean" ? "active" : ""}" data-jid="${j.job_id}" data-track="clean">纯净</button>
                <button type="button" class="track-btn ${track === "ref" ? "active" : ""}" data-jid="${j.job_id}" data-track="ref">原片</button>
              </div>
            </div>
            <div class="done-body">
              <div class="done-title-row">
                <div style="min-width:0;">
                  <div class="done-title" title="${escapeHtml(j.title)}">${escapeHtml(j.title)}</div>
                  <div class="done-meta">${escapeHtml(j.submitter)} · ${formatTime(j.created_at)}</div>
                </div>
                <button type="button" class="text-action danger btn-del-job" data-jid="${j.job_id}">删除</button>
              </div>
              <div class="dl-row">
                ${subUrl ? `<a class="btn-dl" href="${subUrl}">下载贴字版</a>` : ""}
                ${cleanUrl ? `<a class="btn-dl ${subUrl ? "outline" : ""}" href="${cleanUrl}">下载纯净版</a>` : ""}
              </div>
            </div>
          </article>
        `;
      })
      .join("");
  }

  doneGrid.querySelectorAll(".track-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.previewTrack[btn.dataset.jid] = btn.dataset.track;
      renderTasksAndDone();
    });
  });

  document.querySelectorAll(".btn-retry").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await fetchJson(`/api/remake/jobs/${btn.dataset.jid}/retry`, { method: "POST" });
        showToast("已重新排队");
        await loadJobs();
      } catch (err) {
        showToast(err.message);
      }
    });
  });

  document.querySelectorAll(".btn-del-job").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!window.confirm("确定删除这条任务记录？")) return;
      try {
        await fetchJson(`/api/remake/jobs/${btn.dataset.jid}`, { method: "DELETE" });
        showToast("已删除任务");
        await loadJobs();
      } catch (err) {
        showToast(err.message);
      }
    });
  });
}

/* ==================== 板块 3：产品库 ==================== */
function renderProductLibrary() {
  $("navProdCount").textContent = String(state.products.length);
  const grid = $("libraryGrid");
  const empty = $("libraryEmpty");

  if (!state.products.length) {
    grid.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  grid.innerHTML = state.products
    .map(
      (p) => `
      <article class="lib-card">
        <div class="lib-img-box">
          <img src="/api/remake/products/${encodeURIComponent(p.product_id)}/image" alt="${escapeHtml(p.name)}" loading="lazy" />
        </div>
        <div class="lib-body">
          <div class="lib-name" title="${escapeHtml(p.name)}">${escapeHtml(p.name)}</div>
          <div class="lib-footer">
            <span>${p.category ? `<span class="cat-tag">${escapeHtml(p.category)}</span>` : ""}</span>
            <div class="lib-actions">
              <button type="button" class="text-action btn-edit-prod" data-pid="${escapeHtml(p.product_id)}">改名</button>
              <button type="button" class="text-action danger btn-del-prod" data-pid="${escapeHtml(p.product_id)}">删除</button>
            </div>
          </div>
        </div>
      </article>
    `
    )
    .join("");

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

function openProductModal(product = null) {
  state.editingProductId = product ? product.product_id : null;
  state.modalImageFile = null;
  $("inpModalProdImg").value = "";
  $("modalImgPreview").classList.add("hidden");
  $("modalImgPlaceholder").classList.remove("hidden");

  if (product) {
    $("productModalTitle").textContent = "编辑产品信息";
    $("modalImageField").classList.add("hidden");
    $("inpModalProdName").value = product.name || "";
    $("inpModalProdCat").value = product.category || "";
  } else {
    $("productModalTitle").textContent = "添加产品到产品库";
    $("modalImageField").classList.remove("hidden");
    $("inpModalProdName").value = "";
    $("inpModalProdCat").value = "";
  }
  $("productModal").classList.remove("hidden");
  $("inpModalProdName").focus();
}

function closeProductModal() {
  $("productModal").classList.add("hidden");
}

/* ==================== 数据拉取 ==================== */
async function loadProducts() {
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

async function loadInfo() {
  try {
    const info = await fetchJson("/api/remake/info");
    state.lanUrl = info.lan_url || window.location.origin;
    $("lanUrlText").textContent = state.lanUrl.replace(/^https?:\/\//, "");
    state.products = info.products || [];
    renderCreateProducts();
    renderProductLibrary();
  } catch {
    // ignore
  }
}

async function probeH3(notify = false) {
  const dot = $("h3Dot");
  const label = $("h3Label");
  try {
    const st = await fetchJson("/api/h3/status?probe=true");
    dot.classList.remove("online", "offline");
    if (st.online) {
      dot.classList.add("online");
      label.textContent = "副机在线";
    } else {
      dot.classList.add("offline");
      label.textContent = "副机离线";
    }
    if (notify) showToast(label.textContent);
  } catch {
    dot.classList.remove("online");
    dot.classList.add("offline");
    label.textContent = "副机离线";
    if (notify) showToast("副机探测失败");
  }
}

async function loadJobs() {
  try {
    state.jobs = await fetchJson("/api/remake/jobs");
    renderTasksAndDone();
  } catch {
    // silent poll
  }
}

/* ==================== 事件绑定 ==================== */
function bindEvents() {
  // 侧边栏切换
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });
  $("btnGoProducts").addEventListener("click", () => switchView("products"));
  $("btnNewFromTasks").addEventListener("click", () => switchView("create"));

  // 副机状态 & 复制地址
  $("btnProbeH3").addEventListener("click", () => probeH3(true));
  $("btnCopyLan").addEventListener("click", async () => {
    if (!state.lanUrl) return;
    try {
      await navigator.clipboard.writeText(state.lanUrl);
      showToast(`已复制 ${state.lanUrl}`);
    } catch {
      showToast(state.lanUrl);
    }
  });

  // 昵称弹窗
  $("btnEditUser").addEventListener("click", () => {
    $("inpUserModalName").value = state.userName;
    $("userModal").classList.remove("hidden");
    $("inpUserModalName").focus();
  });
  const closeUserModal = () => $("userModal").classList.add("hidden");
  $("btnCloseUserModal").addEventListener("click", closeUserModal);
  $("btnCancelUserModal").addEventListener("click", closeUserModal);
  $("userModal").addEventListener("click", (e) => {
    if (e.target === $("userModal")) closeUserModal();
  });
  $("userModalForm").addEventListener("submit", (e) => {
    e.preventDefault();
    state.userName = $("inpUserModalName").value.trim();
    localStorage.setItem("remake_submitter", state.userName);
    syncUserDisplay();
    renderTasksAndDone();
    closeUserModal();
    showToast(state.userName ? `已设置昵称：${state.userName}` : "已清空昵称");
  });

  // 新建复刻：视频上传
  const dz = $("videoDropzone");
  dz.addEventListener("click", (e) => {
    if (e.target.closest("button") || e.target.tagName === "VIDEO") return;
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
    if (f) setVideoFile(f);
  });
  $("btnClearVideo").addEventListener("click", (e) => {
    e.stopPropagation();
    clearVideoFile();
  });

  // 临时产品上传
  $("inpTempProduct").addEventListener("change", (e) => {
    const f = e.target.files?.[0];
    if (f) setTempProduct(f);
  });

  // 复刻方式选择
  document.querySelectorAll(".mode-card").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.mode = btn.dataset.mode || "swap";
      document.querySelectorAll(".mode-card").forEach((b) => b.classList.toggle("active", b === btn));
    });
  });

  // 提交复刻任务
  $("submitForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.videoFile) {
      showToast("请先上传参考视频");
      return;
    }
    if (!state.tempProductFile && !state.selectedProductId) {
      showToast("请选择一个产品，或临时上传产品图");
      return;
    }

    const btn = $("btnSubmit");
    btn.disabled = true;
    btn.textContent = "提交中...";
    try {
      const fd = new FormData();
      fd.append("reference_video", state.videoFile);
      if (state.tempProductFile) {
        fd.append("product_image", state.tempProductFile);
      } else {
        fd.append("product_id", state.selectedProductId);
      }
      fd.append("mode", state.mode);
      fd.append("submitter", state.userName.trim() || "同事");
      fd.append("note", $("inpNote").value.trim());

      await fetchJson("/api/remake/jobs", { method: "POST", body: fd });
      clearVideoFile();
      clearTempProduct();
      $("inpNote").value = "";
      renderCreateProducts();
      await loadJobs();
      switchView("tasks");
      showToast("任务已提交，正在排队切镜");
    } catch (err) {
      showToast(`提交失败：${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "提交制作";
    }
  });

  // 成片库筛选与搜索
  document.querySelectorAll(".seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.doneScope = btn.dataset.scope || "all";
      if (state.doneScope === "mine" && !state.userName.trim()) {
        showToast("请先在左下角设置你的名字");
      }
      document.querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      renderTasksAndDone();
    });
  });
  $("inpSearchDone").addEventListener("input", (e) => {
    state.searchQuery = e.target.value;
    renderTasksAndDone();
  });

  // 产品库弹窗
  $("btnAddProduct").addEventListener("click", () => openProductModal(null));
  $("btnCloseProdModal").addEventListener("click", closeProductModal);
  $("btnCancelProdModal").addEventListener("click", closeProductModal);
  $("productModal").addEventListener("click", (e) => {
    if (e.target === $("productModal")) closeProductModal();
  });
  $("modalImgDrop").addEventListener("click", () => $("inpModalProdImg").click());
  $("inpModalProdImg").addEventListener("change", (e) => {
    const f = e.target.files?.[0];
    if (!f) return;
    state.modalImageFile = f;
    $("modalImgPreview").src = URL.createObjectURL(f);
    $("modalImgPreview").classList.remove("hidden");
    $("modalImgPlaceholder").classList.add("hidden");
    if (!$("inpModalProdName").value.trim()) {
      $("inpModalProdName").value = f.name.replace(/\.[^.]+$/, "");
    }
  });
  $("productModalForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const name = $("inpModalProdName").value.trim();
    const category = $("inpModalProdCat").value.trim();
    if (!name) {
      showToast("请填写产品名称");
      return;
    }

    const saveBtn = $("btnSaveProdModal");
    saveBtn.disabled = true;
    try {
      if (state.editingProductId) {
        await fetchJson(`/api/remake/products/${encodeURIComponent(state.editingProductId)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name, category }),
        });
        showToast("产品信息已更新");
      } else {
        if (!state.modalImageFile) {
          showToast("请先上传产品图片");
          saveBtn.disabled = false;
          return;
        }
        const fd = new FormData();
        fd.append("file", state.modalImageFile);
        fd.append("name", name);
        fd.append("category", category);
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

async function init() {
  syncUserDisplay();
  bindEvents();
  await loadInfo();
  probeH3(false);
  await loadJobs();
  setInterval(loadJobs, 4000);
}

init();
