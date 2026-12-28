const FRONTEND_VERSION = "1.23.3";

function loadSavedDonePageSize() {
  try {
    const raw = Number(localStorage.getItem("remake_done_page_size") || "12");
    if ([12, 24, 48].includes(raw)) return raw;
  } catch {
    // ignore storage error
  }
  return 12;
}

function loadSavedImgStudioPageSize() {
  try {
    const raw = Number(localStorage.getItem("remake_img_studio_page_size") || "6");
    if ([6, 12, 24].includes(raw)) return raw;
  } catch {
    // ignore storage error
  }
  return 6;
}

const state = {
  view: "create", // create | tasks | done | products | feedback | users
  lanUrl: "",
  maxVideoDurationSec: 30,
  versionInfo: null,
  intake: { paused: false, reason: "" },
  user: null,
  hasUsers: true,
  users: [],
  products: [],
  jobs: [],
  detailJobId: null,

  // 新建复刻表单状态
  videoFile: null,
  videoDurationSec: 0,
  videoPreviewUrl: "",
  videoPreviewToken: 0,
  videoFallbackTried: false,
  selectedProductId: "",
  createProdQuery: "",
  tempProductFile: null,
  tempProductUrl: "",
  tempProductSfxFile: null,
  tempProductSfxUrl: "",
  mode: "swap",
  audioMode: "auto",

  // 任务队列与成片库筛选/分页状态
  taskTab: "running", // running | queued | failed
  taskTabUserPicked: false,
  doneScope: "all", // all | mine
  doneOwnerFilter: "",
  doneModeFilter: "", // "" | "swap" | "remix"
  donePage: 1,
  donePageSize: loadSavedDonePageSize(),
  searchQuery: "",
  previewTrack: {},
  prevStatuses: {},
  justFinishedIds: new Set(),
  isLoadingJobs: false,

  // 产品库筛选与弹窗状态
  libProdQuery: "",
  libProdCat: "",
  editingProductId: null,
  modalImageFile: null,
  modalImageUrl: "",
  modalSfxFile: null,
  modalSfxUrl: "",
  modalSfxRemoved: false,
  modalHasExistingSfx: false,

  // 产品生图工坊状态
  imgStudioSubtab: "create", // create | gallery
  imgStudioJobs: [],
  imgStudioStatus: null,
  imgStudioFile: null,
  imgStudioFileUrl: "",
  imgStudioExtraFiles: [],
  imgStudioExtraUrls: [],
  imgStudioCats: new Set(["main", "intro", "dimensions", "scenarios", "sku"]),
  imgStudioScope: "all", // all | mine
  imgStudioOwnerFilter: "",
  imgStudioStatusFilter: "", // "" | "active" | "done" | "failed"
  imgStudioLangFilter: "", // "" | "en" | "zh" | "none"
  imgStudioQuery: "",
  imgStudioPage: 1,
  imgStudioPageSize: loadSavedImgStudioPageSize(),

  // 视频配音工坊状态（本地 Kokoro-82M + UVR5 保原产品声 + AI 写脚本）
  dubSubtab: "studio", // studio | gallery
  dubJobs: [],
  dubStatus: null,
  dubFile: null,
  dubActiveId: "",
  dubActiveTrack: "src", // src | out
  dubDraftLines: [],
  dubDirty: false,
  dubPreviewAudio: null,
  dubOwnerFilter: "",
  dubStatusFilter: "",
  dubQuery: "",
  dubPage: 1,
  dubPageSize: 6,

  // 问题反馈与 AI 质检状态
  feedbacks: [],
  feedbackStats: null,
  autofixStatus: null,
  feedbackSelectedJobId: "",
  feedbackPreviewTrack: "sub",
  feedbackSelectedTags: new Set(),
  feedbackFilterCat: "",
  feedbackFilterFixState: "", // "" | "pending_fix" | "fixed"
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
  if (resp.status === 401 && !url.startsWith("/api/auth/login") && !url.startsWith("/api/auth/register")) {
    handleAuthExpired();
  }
  if (!resp.ok) throw new Error(data.detail || `请求失败 (${resp.status})`);
  return data;
}

/* ==================== 导航与员工认证 ==================== */
function isAdmin() {
  return Boolean(state.user && state.user.role === "admin");
}

function setAuthTab(tab) {
  document.querySelectorAll(".auth-tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.authTab === tab);
  });
  $("loginForm").classList.toggle("hidden", tab !== "login");
  $("registerForm").classList.toggle("hidden", tab !== "register");
  $("loginError").classList.add("hidden");
  $("registerError").classList.add("hidden");
  if (tab === "login") {
    $("inpLoginUser")?.focus();
  } else {
    $("inpRegUser")?.focus();
  }
}

function showAuthGate(hasUsers = true) {
  state.hasUsers = hasUsers;
  $("appShell").classList.add("hidden");
  $("authGate").classList.remove("hidden");
  $("firstAdminBanner").classList.toggle("hidden", hasUsers);
  setAuthTab(hasUsers ? "login" : "register");
}

function showWorkspace() {
  $("authGate").classList.add("hidden");
  $("appShell").classList.remove("hidden");
  syncUserDisplay();
}

function clearWorkspaceMedia() {
  const doneGrid = $("doneGrid");
  if (doneGrid) {
    for (const card of Array.from(doneGrid.children)) {
      releaseCardMedia(card);
    }
    doneGrid.innerHTML = "";
  }
  const activeList = $("activeList");
  if (activeList) activeList.innerHTML = "";
  state.jobs = [];
  state.products = [];
  state.users = [];
  state.prevStatuses = {};
  state.justFinishedIds = new Set();
  state.previewTrack = {};
  state.doneScope = "all";
  state.doneOwnerFilter = "";
  state.doneModeFilter = "";
  state.donePage = 1;
  state.taskTab = "running";
  state.taskTabUserPicked = false;
  state.feedbacks = [];
  state.feedbackStats = null;
  state.autofixStatus = null;
  state.feedbackSelectedJobId = "";
  state.feedbackSelectedTags = new Set();
  state.feedbackFilterCat = "";
  state.feedbackFilterFixState = "";
  state.imgStudioJobs = [];
  state.imgStudioSubtab = "create";
  clearImgStudioExtraFiles();
  state.imgStudioScope = "all";
  state.imgStudioOwnerFilter = "";
  state.imgStudioStatusFilter = "";
  state.imgStudioLangFilter = "";
  state.imgStudioQuery = "";
  state.imgStudioPage = 1;
  state.dubJobs = [];
  state.dubActiveId = "";
  state.dubDraftLines = [];
  state.dubDirty = false;
  state.dubFile = null;
  state.dubOwnerFilter = "";
  state.dubStatusFilter = "";
  state.dubQuery = "";
  state.dubPage = 1;
  const imgList = $("imgStudioJobList");
  if (imgList) imgList.innerHTML = "";
  const fbList = $("feedbackList");
  if (fbList) fbList.innerHTML = "";
  closeJobDetailModal();
  clearVideoFile();
  clearTempProduct();
}

function handleAuthExpired() {
  if (!state.user) return;
  state.user = null;
  clearWorkspaceMedia();
  showAuthGate(true);
  showToast("登录状态已失效，请重新登录");
}

function switchView(view) {
  if (view === "users" && !isAdmin()) {
    view = "create";
  }
  const prevView = state.view;
  state.view = view;
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === view);
  });
  $("viewCreate").classList.toggle("hidden", view !== "create");
  $("viewTasks").classList.toggle("hidden", view !== "tasks");
  $("viewDone")?.classList.toggle("hidden", view !== "done");
  $("viewImageStudio")?.classList.toggle("hidden", view !== "imageStudio");
  $("viewDubbing")?.classList.toggle("hidden", view !== "dubbing");
  $("viewProducts").classList.toggle("hidden", view !== "products");
  $("viewFeedback")?.classList.toggle("hidden", view !== "feedback");
  $("viewUsers")?.classList.toggle("hidden", view !== "users");

  // 离开成片库或视频配音时自动暂停播放中的视频，避免切去别的页签还在后台出声
  if (prevView === "done" && view !== "done") {
    $("doneGrid")
      ?.querySelectorAll("video")
      .forEach((v) => {
        if (!v.paused) v.pause();
      });
  }
  if (prevView === "dubbing" && view !== "dubbing") {
    const dv = $("dubPreviewVideo");
    if (dv && !dv.paused) dv.pause();
    $("dubGalleryList")
      ?.querySelectorAll("video")
      .forEach((v) => {
        if (!v.paused) v.pause();
      });
  }
  if (view === "done" && state.user) {
    renderDoneGrid(state.jobs.filter((j) => j.status === "done"));
  }
  if (view === "imageStudio" && state.user) {
    syncImgStudioSubtabUI();
    renderImageStudioProductOptions();
    if (isAdmin() && !state.users.length) {
      loadUsers();
    }
    loadImageStudioJobs();
  }
  if (view === "dubbing" && state.user) {
    syncDubSubtabUI();
    renderDubRemakeJobOptions();
    if (isAdmin() && !state.users.length) {
      loadUsers();
    }
    loadDubbingJobs();
  }
  if ((view === "create" || view === "products") && state.user) {
    loadProducts();
  }
  if (view === "feedback" && state.user) {
    renderFeedbackJobOptions();
    loadFeedbacks();
  }
  if (view === "users" && isAdmin()) {
    loadUsers();
  }
}

function syncUserDisplay() {
  const user = state.user;
  const admin = isAdmin();
  const displayName = user ? user.display_name || user.username : "";
  $("sidebarUserText").textContent = user ? displayName : "未登录";
  const roleTag = $("sidebarRoleTag");
  if (roleTag) {
    if (user) {
      roleTag.textContent = admin ? "管理员" : "员工";
      roleTag.classList.toggle("admin", admin);
      roleTag.classList.remove("hidden");
    } else {
      roleTag.classList.add("hidden");
    }
  }
  $("navUsersBtn")?.classList.toggle("hidden", !admin);
  $("btnToggleIntake")?.classList.toggle("hidden", !admin);
  $("doneScopeControl")?.classList.toggle("hidden", !admin);
  $("imgStudioScopeControl")?.classList.toggle("hidden", !admin);
  $("selImgStudioOwner")?.classList.toggle("hidden", !admin);
  $("imgStudioOwnerChips")?.classList.toggle("hidden", !admin);
  $("selDubOwner")?.classList.toggle("hidden", !admin);
  $("dubOwnerChips")?.classList.toggle("hidden", !admin);
  $("selDoneOwner")?.classList.toggle("hidden", !admin);
  $("feedbackStatsBar")?.classList.toggle("hidden", !admin);
  $("feedbackAdminToolbar")?.classList.toggle("hidden", !admin);
  const fbSub = $("feedbackViewSubtitle");
  if (fbSub) {
    fbSub.textContent = admin
      ? "管理员视角：查看全员反馈与 6 大归因统计，核查具体 plan.json 证据并定位需系统/AI修复的问题。"
      : "选择你生成的成片提交异常现象，专属「成片质检员」将自动排查原因并给出下次填写建议。";
  }
  syncIntakeUI();
  const sub = $("tasksViewSubtitle");
  if (sub) {
    sub.textContent = admin
      ? "管理员视角：实时监控全员进行中、排队中与异常任务，掌控出片倒计时。"
      : "实时查看本人提交的处理进度与出片倒计时，完成后自动进入左侧「成片库」。";
  }
  const doneSub = $("doneViewSubtitle");
  if (doneSub) {
    doneSub.textContent = admin
      ? "管理员视角：分页浏览全员已生成成片，支持按员工、模式与关键词筛选，也可切换「只看我的」。"
      : "分页浏览你生成的全部成片（按员工账号隔离），支持贴字 / 纯净 / 原片一键切换预览与下载。";
  }
  const imgSub = $("imgStudioViewSubtitle");
  if (imgSub) {
    imgSub.textContent = admin
      ? "管理员视角：基于 Ego Lite 自动驱动 Google Flow 生成 5 大电商套图，可在「套图队列与画廊」按员工分类、状态与分页查看全员成图。"
      : "基于 Ego Lite 自动驱动 Google Flow 生成主图、介绍、尺寸、场景与 SKU 套图（按员工账号隔离，仅本人可见，支持一键存入公共产品库）。";
  }
  $("submitterHint").textContent = user
    ? `当前登录：${displayName}（@${user.username}），提交后仅本人${admin ? "" : "及管理员"}可见`
    : "请先登录员工账号";
  if (!admin && state.view === "users") {
    switchView("create");
  }
}

/* ==================== 板块 1：新建复刻 ==================== */
function renderCreateProducts() {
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

function syncCreateProductSizeBar() {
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

function clearTempProductSfx() {
  state.tempProductSfxFile = null;
  if (state.tempProductSfxUrl) {
    URL.revokeObjectURL(state.tempProductSfxUrl);
    state.tempProductSfxUrl = "";
  }
  const inp = $("inpTempProductSfx");
  if (inp) inp.value = "";
}

function getSelectedLibraryProduct() {
  if (state.tempProductFile || !state.selectedProductId) return null;
  return state.products.find((x) => x.product_id === state.selectedProductId) || null;
}

function syncCreateProductSfxBar() {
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

function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function isLikelyVideoFile(file) {
  if (!file) return false;
  if (file.type && file.type.startsWith("video/")) return true;
  return /\.(mp4|mov|m4v|webm|mkv|avi|flv|ts|wmv|3gp)$/i.test(file.name || "");
}

function createLocalVideoUrl(file) {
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

function setVideoPreviewNotice(title, detail = "") {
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

function setVideoLimitError(msg = "") {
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

function isVideoDurationExceeded(durationSec) {
  const limit = Number(state.maxVideoDurationSec) || 0;
  if (limit <= 0) return false;
  const dur = Number(durationSec);
  return Number.isFinite(dur) && dur > limit + 0.5;
}

function rejectOversizedVideo(durationSec, customMsg = "") {
  const limit = Number(state.maxVideoDurationSec) || 30;
  const msg =
    customMsg ||
    `参考视频时长为 ${Number(durationSec).toFixed(1)} 秒，超过 ${limit} 秒限制，请先裁剪至 ${limit} 秒以内再上传。`;
  clearVideoFile();
  setVideoLimitError(msg);
  showToast(msg);
}

async function requestCompatibleVideoPreview(file, token) {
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

function setVideoFile(file) {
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

function clearVideoFile() {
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

function setTempProduct(file) {
  if (!file) return;
  if (state.tempProductUrl) {
    URL.revokeObjectURL(state.tempProductUrl);
  }
  state.tempProductFile = file;
  state.selectedProductId = "";
  state.tempProductUrl = URL.createObjectURL(file);
  renderCreateProducts();
}

function clearTempProduct() {
  if (state.tempProductUrl) {
    URL.revokeObjectURL(state.tempProductUrl);
  }
  state.tempProductFile = null;
  state.tempProductUrl = "";
  $("inpTempProduct").value = "";
  if ($("inpTempProdSize")) $("inpTempProdSize").value = "";
  $("tempProductSpecBox")?.classList.add("hidden");
}

function buildAutoJobTitle() {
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

function uploadJobWithProgress(formData, onProgress) {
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

/* ==================== 板块 2：任务与成片 ==================== */
function formatDurationSec(totalSec) {
  const sec = Math.max(0, Math.floor(Number(totalSec) || 0));
  if (sec < 60) return `${sec}秒`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  if (m < 60) return `${m}分${String(s).padStart(2, "0")}秒`;
  const h = Math.floor(m / 60);
  return `${h}小时${m % 60}分`;
}

function formatElapsed(iso) {
  if (!iso) return "";
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return "";
  return formatDurationSec(Math.floor((Date.now() - t) / 1000));
}

function buildLiveStatusMeta(j, elapsedStr, agoStr, aheadN) {
  const total = Math.max(1, j.shots_total || 1);
  const done = Math.min(total, j.shots_done || 0);
  if (j.status === "queued_preprocess" || j.status === "waiting_analysis" || j.status === "queued_render") {
    const queueHint = aheadN > 0 ? `前方 ${aheadN} 单处理中` : "等待调度接单";
    return `已排队 ${elapsedStr} · ${queueHint}`;
  }
  if (j.status === "generating") {
    const states = j.shot_states && typeof j.shot_states === "object" ? j.shot_states : {};
    const runningEntries = Object.values(states).filter((s) => s?.status === "running");
    if (done === 0 && runningEntries.length === 0) {
      return `已排队 ${elapsedStr} · 等待前单释放空闲显卡`;
    }
    let maxShotSec = 0;
    for (const item of runningEntries) {
      const m = String(item?.detail || "").match(/(\d+)\s*s/);
      if (m) {
        maxShotSec = Math.max(maxShotSec, Number(m[1]) || 0);
      }
    }
    if (maxShotSec > 0) {
      return `当前镜已画 ${formatDurationSec(maxShotSec)} · 含排队共 ${elapsedStr} · ${agoStr}`;
    }
    return `渲染中 ${done}/${total} 镜 · 含排队共 ${elapsedStr} · ${agoStr}`;
  }
  if (j.status === "preprocessing") return `切镜中 · 已提交 ${elapsedStr} · ${agoStr}`;
  if (j.status === "analyzing") return `拉片写词中 · 含排队共 ${elapsedStr} · ${agoStr}`;
  if (j.status === "compositing") return `光学精修合成中 · 含排队共 ${elapsedStr} · ${agoStr}`;
  return `含排队共 ${elapsedStr} · ${agoStr}`;
}

function formatAgo(iso) {
  if (!iso) return "";
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return "";
  const sec = Math.max(0, Math.floor((Date.now() - t) / 1000));
  if (sec < 5) return "刚刚更新";
  if (sec < 60) return `${sec}秒前更新`;
  const m = Math.floor(sec / 60);
  return `${m}分钟前更新`;
}

function getStatusInfo(job) {
  const total = Math.max(1, job.shots_total || 1);
  const done = Math.min(total, job.shots_done || 0);
  switch (job.status) {
    case "queued_preprocess":
      return { text: "排队切镜", cls: "running", pct: 8, stageIdx: 0 };
    case "preprocessing":
      return { text: "自动切镜中", cls: "running", pct: 18, stageIdx: 0 };
    case "waiting_analysis":
      return { text: "待智能体分析", cls: "waiting", pct: 28, stageIdx: 1 };
    case "analyzing":
      return { text: "智能体拉片中", cls: "running", pct: 40, stageIdx: 1 };
    case "queued_render":
      return { text: "排队等副机", cls: "running", pct: 48, stageIdx: 2 };
    case "generating": {
      const states = job.shot_states && typeof job.shot_states === "object" ? job.shot_states : {};
      const runningIds = Object.keys(states)
        .filter((k) => states[k]?.status === "running")
        .sort();
      const runningCount = runningIds.length;
      if (done === 0 && runningCount === 0) {
        return { text: "已预取 · 等待空闲显卡", cls: "waiting", pct: 49, stageIdx: 2 };
      }
      const activeOffset = done < total ? Math.min(total - done, Math.max(1, runningCount)) * 0.35 : 0;
      const pct = Math.min(90, Math.round(48 + ((done + activeOffset) / total) * 42));
      if (runningCount >= 2) {
        return {
          text: `${runningCount}机并发 ${done}/${total} 镜 (${runningIds.join(", ")})`,
          cls: "running",
          pct,
          stageIdx: 2,
        };
      }
      const curLabel = runningIds[0] || `S${String(Math.min(total, done + 1)).padStart(2, "0")}`;
      return { text: `算力渲染 ${done}/${total} 镜 (${curLabel})`, cls: "running", pct, stageIdx: 2 };
    }
    case "compositing":
      return { text: "光学精修合成中", cls: "running", pct: 95, stageIdx: 3 };
    case "failed":
      return { text: "任务失败", cls: "failed", pct: 100, stageIdx: -1 };
    default:
      return { text: "处理中", cls: "running", pct: 30, stageIdx: 0 };
  }
}

function renderStageStepper(job, st) {
  const stages = [
    { name: "自动切镜" },
    { name: "智能体拉片" },
    {
      name:
        job.shots_total > 0
          ? `副机渲染 (${job.shots_done || 0}/${job.shots_total})`
          : "副机渲染",
    },
    { name: "精修合成" },
  ];
  return `
    <div class="stage-stepper">
      ${stages
        .map((item, idx) => {
          let cls = "";
          let icon = String(idx + 1);
          if (st.stageIdx > idx) {
            cls = "done";
            icon = "✓";
          } else if (st.stageIdx === idx) {
            cls = st.cls === "waiting" ? "waiting" : "active";
          }
          return `
            <div class="stage-step ${cls}">
              <span class="step-dot">${icon}</span>
              <span class="step-name">${escapeHtml(item.name)}</span>
            </div>
          `;
        })
        .join("")}
    </div>
  `;
}

function renderShotChips(job) {
  const total = job.shots_total || 0;
  if (total <= 0 || !["queued_render", "generating", "compositing"].includes(job.status)) {
    return "";
  }
  const done = job.shots_done || 0;
  const states = job.shot_states && typeof job.shot_states === "object" ? job.shot_states : {};
  const hasExplicitStates = Object.keys(states).length > 0;
  const chips = [];
  for (let i = 1; i <= total; i++) {
    const label = `S${String(i).padStart(2, "0")}`;
    const st = states[label];
    let cls = "";
    let titleText = label;
    let extra = "";
    if (job.status === "compositing") {
      cls = "done";
      titleText = `${label} · 已完成`;
    } else if (hasExplicitStates && st) {
      if (st.status === "done") {
        cls = "done";
        titleText = `${label} · 已完成${st.node ? ` (${st.node})` : ""}`;
      } else if (st.status === "running") {
        cls = "current";
        const shortNode = st.node ? st.node.replace(/\(.*?\)/g, "").trim() : "";
        titleText = `${label} · ${st.node || "算力机"} ${st.detail || "渲染中"}`;
        if (shortNode) {
          extra = `<span class="shot-node-tag">${escapeHtml(shortNode)}</span>`;
        }
      } else if (st.status === "failed") {
        cls = "failed";
        titleText = `${label} · 失败${st.detail ? ` (${st.detail})` : ""}`;
      }
    } else if (i <= done) {
      cls = "done";
    } else if (job.status === "generating" && i === done + 1) {
      cls = "current";
    }
    chips.push(`<span class="shot-chip ${cls}" title="${escapeHtml(titleText)}">${label}${extra}</span>`);
  }
  return `
    <div class="shot-dots-wrap">
      <span class="shot-dots-label">分镜进度：</span>
      ${chips.join("")}
    </div>
  `;
}

function formatEtaMinutes(minutes) {
  const m = Math.max(0, Math.round(Number(minutes) || 0));
  if (m <= 0) return "";
  if (m < 60) return `${m} 分钟`;
  const h = Math.floor(m / 60);
  const rem = m % 60;
  return rem > 0 ? `${h}小时${String(rem).padStart(2, "0")}分` : `${h}小时`;
}

function formatEtaClock(minutes) {
  const m = Math.max(1, Math.round(Number(minutes) || 0));
  const d = new Date(Date.now() + m * 60000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function isRunningJobStatus(status) {
  return ["compositing", "generating", "analyzing", "preprocessing"].includes(status);
}

function splitActiveJobs(jobs) {
  const runningRank = { compositing: 0, generating: 1, analyzing: 2, preprocessing: 3 };
  const queuedRank = { queued_render: 0, waiting_analysis: 1, queued_preprocess: 2 };
  const runningJobs = [];
  const queuedJobs = [];
  const failedJobs = [];

  for (const j of jobs) {
    if (j.status === "done") continue;
    if (j.status === "failed") {
      failedJobs.push(j);
    } else if (isRunningJobStatus(j.status)) {
      runningJobs.push(j);
    } else {
      queuedJobs.push(j);
    }
  }

  const byCreatedAsc = (a, b) => String(a.created_at || "").localeCompare(String(b.created_at || ""));
  runningJobs.sort((a, b) => {
    const rDiff = (runningRank[a.status] ?? 9) - (runningRank[b.status] ?? 9);
    if (rDiff !== 0) return rDiff;
    return byCreatedAsc(a, b);
  });
  queuedJobs.sort((a, b) => {
    const rDiff = (queuedRank[a.status] ?? 9) - (queuedRank[b.status] ?? 9);
    if (rDiff !== 0) return rDiff;
    const aheadDiff = Number(a.queue_jobs_ahead || 0) - Number(b.queue_jobs_ahead || 0);
    if (aheadDiff !== 0) return aheadDiff;
    return byCreatedAsc(a, b);
  });
  failedJobs.sort((a, b) => String(b.updated_at || b.created_at || "").localeCompare(String(a.updated_at || a.created_at || "")));

  return { runningJobs, queuedJobs, failedJobs };
}

function renderSidebarProgress(runningJobs, queuedJobs, failedJobs) {
  const card = $("sidebarProgressCard");
  if (!card) return;
  const totalCount = runningJobs.length + queuedJobs.length + failedJobs.length;
  const featured = runningJobs[0] || queuedJobs[0] || failedJobs[0];
  if (!featured) {
    card.classList.add("hidden");
    delete card.dataset.targetTab;
    return;
  }
  const targetTab = runningJobs[0] ? "running" : queuedJobs[0] ? "queued" : "failed";
  card.dataset.targetTab = targetTab;
  const st = getStatusInfo(featured);
  card.classList.remove("hidden");
  $("sideProgStage").textContent =
    totalCount > 1 ? `${st.text} (+${totalCount - 1})` : st.text;
  $("sideProgPct").textContent = featured.status === "failed" ? "失败" : `${st.pct}%`;
  $("sideProgTitle").textContent = featured.title || featured.job_id;
  $("sideProgFill").style.width = `${st.pct}%`;
  const etaMin = Number(featured.eta_minutes || 0);
  const etaPrefix =
    ["generating", "compositing"].includes(featured.status) && etaMin > 0
      ? `预计约 ${formatEtaMinutes(etaMin)} 后出片 · `
      : "";
  $("sideProgDetail").textContent = `${etaPrefix}${featured.progress_text || "后台处理中..."}`;
}

function buildDoneCardViewModel(j) {
  const defaultTrack = j.output_subtitled_rel ? "sub" : "clean";
  let track = state.previewTrack[j.job_id] || defaultTrack;
  if (track === "sub" && !j.output_subtitled_rel) track = "clean";
  if (track === "ref" && !j.reference_video_rel) track = defaultTrack;

  let srcRel = j.output_clean_rel;
  if (track === "sub" && j.output_subtitled_rel) srcRel = j.output_subtitled_rel;
  if (track === "ref" && j.reference_video_rel) srcRel = j.reference_video_rel;

  const ver = j.updated_at ? `?v=${encodeURIComponent(j.updated_at)}` : "";
  const videoSrc = srcRel ? `/remake-files/${j.job_id}/${srcRel}${ver}` : "";

  const safeName = (j.title || j.job_id).replace(/[\\/:*?"<>|]/g, "_");
  const subUrl = j.output_subtitled_rel
    ? `/remake-files/${j.job_id}/${j.output_subtitled_rel}?download=1&name=${encodeURIComponent(`${safeName}_贴字版.mp4`)}`
    : "";
  const cleanUrl = j.output_clean_rel
    ? `/remake-files/${j.job_id}/${j.output_clean_rel}?download=1&name=${encodeURIComponent(`${safeName}_纯净版.mp4`)}`
    : "";

  const isNew = state.justFinishedIds.has(j.job_id);
  const trackSig = `${track}|${Boolean(j.output_subtitled_rel)}|${Boolean(j.reference_video_rel)}`;
  const bodySig = JSON.stringify([j.title || "", j.submitter || "", j.created_at || "", isNew, subUrl, cleanUrl]);

  return { track, videoSrc, subUrl, cleanUrl, isNew, trackSig, bodySig };
}

function renderTrackSwitchHtml(j, track) {
  return `
    ${j.output_subtitled_rel ? `<button type="button" class="track-btn ${track === "sub" ? "active" : ""}" data-jid="${escapeHtml(j.job_id)}" data-track="sub">贴字</button>` : ""}
    <button type="button" class="track-btn ${track === "clean" ? "active" : ""}" data-jid="${escapeHtml(j.job_id)}" data-track="clean">纯净</button>
    ${j.reference_video_rel ? `<button type="button" class="track-btn ${track === "ref" ? "active" : ""}" data-jid="${escapeHtml(j.job_id)}" data-track="ref">原片</button>` : ""}
  `;
}

function renderDoneBodyHtml(j, vm) {
  return `
    <div class="done-title-row">
      <div style="min-width:0;">
        <div class="done-title" title="${escapeHtml(j.title)}">${escapeHtml(j.title)}${vm.isNew ? `<span class="new-done-badge">刚刚完成</span>` : ""}</div>
        <div class="done-meta">${escapeHtml(j.submitter)} · ${formatTime(j.created_at)}</div>
      </div>
      <div class="done-card-actions">
        <button type="button" class="text-action btn-dub-job" data-jid="${escapeHtml(j.job_id)}" style="color:#1d4ed8;font-weight:600;" title="为该成片配欧美真人英文口播或多人对话（保留原产品声）">配音</button>
        <button type="button" class="text-action btn-feedback-job" data-jid="${escapeHtml(j.job_id)}" title="反馈该成片的生成问题，交由成片质检员排查">反馈</button>
        <button type="button" class="text-action btn-view-detail" data-jid="${escapeHtml(j.job_id)}" title="查看提交的参考视频、产品图与备注">素材</button>
        <button type="button" class="text-action danger btn-del-job" data-jid="${escapeHtml(j.job_id)}">删除</button>
      </div>
    </div>
    <div class="dl-row">
      ${vm.subUrl ? `<a class="btn-dl" href="${vm.subUrl}">下载贴字版</a>` : ""}
      ${vm.cleanUrl ? `<a class="btn-dl ${vm.subUrl ? "outline" : ""}" href="${vm.cleanUrl}">下载纯净版</a>` : ""}
    </div>
  `;
}

function createDoneCard(j, vm) {
  const card = document.createElement("article");
  card.className = "done-card";
  card.dataset.jid = j.job_id;
  card.dataset.videoSrc = vm.videoSrc;
  card.dataset.trackSig = vm.trackSig;
  card.dataset.bodySig = vm.bodySig;
  card.innerHTML = `
    <div class="done-video-wrap">
      <video ${vm.videoSrc ? `src="${escapeHtml(vm.videoSrc)}"` : ""} controls playsinline preload="metadata"></video>
      <div class="done-video-notice hidden"></div>
      <div class="track-switch">${renderTrackSwitchHtml(j, vm.track)}</div>
    </div>
    <div class="done-body">${renderDoneBodyHtml(j, vm)}</div>
  `;
  return card;
}

function updateDoneCard(card, j, vm) {
  // 仅当视频地址实际变化（如手动切换贴字/纯净/原片，或任务重跑后更新）时才更新 <video>，绝不中断正在播放的视频
  if (card.dataset.videoSrc !== vm.videoSrc) {
    const video = card.querySelector("video");
    const notice = card.querySelector(".done-video-notice");
    if (notice) {
      notice.classList.add("hidden");
      notice.innerHTML = "";
    }
    card.dataset.videoSrc = vm.videoSrc;
    if (video) {
      const wasPlaying = !video.paused && !video.ended;
      if (vm.videoSrc) {
        video.src = vm.videoSrc;
        video.load();
        if (wasPlaying) {
          video.play().catch(() => {});
        }
      } else {
        video.pause();
        video.removeAttribute("src");
        video.load();
      }
    }
  }

  if (card.dataset.trackSig !== vm.trackSig) {
    card.dataset.trackSig = vm.trackSig;
    const trackWrap = card.querySelector(".track-switch");
    if (trackWrap) {
      trackWrap.innerHTML = renderTrackSwitchHtml(j, vm.track);
    }
  }

  if (card.dataset.bodySig !== vm.bodySig) {
    card.dataset.bodySig = vm.bodySig;
    const bodyEl = card.querySelector(".done-body");
    if (bodyEl) {
      bodyEl.innerHTML = renderDoneBodyHtml(j, vm);
    }
  }
}

function releaseCardMedia(card) {
  const video = card.querySelector("video");
  if (video) {
    video.pause();
    video.removeAttribute("src");
    video.load();
  }
}

function syncDoneOwnerOptions() {
  const sel = $("selDoneOwner");
  if (!sel || !isAdmin()) return;
  const opts = [{ value: "", label: "全部员工" }];
  const seen = new Set();
  for (const u of state.users) {
    if (!seen.has(u.user_id)) {
      seen.add(u.user_id);
      opts.push({ value: u.user_id, label: `${u.display_name || u.username}` });
    }
  }
  const hasLegacy = state.jobs.some((j) => j.status === "done" && !j.owner_user_id);
  if (hasLegacy) {
    opts.push({ value: "__legacy__", label: "历史未归属任务" });
  }
  const prevVal = state.doneOwnerFilter;
  const sig = opts.map((o) => `${o.value}:${o.label}`).join("|");
  if (sel.dataset.optSig !== sig) {
    sel.dataset.optSig = sig;
    sel.innerHTML = opts.map((o) => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`).join("");
  }
  sel.value = opts.some((o) => o.value === prevVal) ? prevVal : "";
}

function buildPageNumbers(current, total) {
  if (total <= 7) {
    return Array.from({ length: total }, (_, i) => i + 1);
  }
  const pages = [1];
  const left = Math.max(2, current - 1);
  const right = Math.min(total - 1, current + 1);
  if (left > 2) pages.push("...");
  for (let p = left; p <= right; p += 1) pages.push(p);
  if (right < total - 1) pages.push("...");
  pages.push(total);
  return pages;
}

function renderDonePagination(totalItems, totalPages, startIdx, endIdx) {
  const wrap = $("donePagination");
  const rangeEl = $("doneRangeInfo");
  if (rangeEl) {
    rangeEl.textContent =
      totalItems > 0
        ? `显示第 ${startIdx + 1}~${endIdx} 条 · 共 ${totalItems} 条（第 ${state.donePage}/${totalPages} 页）`
        : "共 0 条";
  }
  if (!wrap) return;
  if (totalItems === 0 || totalPages <= 1) {
    wrap.classList.add("hidden");
    wrap.innerHTML = "";
    return;
  }
  const nums = buildPageNumbers(state.donePage, totalPages);
  const btnsHtml = nums
    .map((item) => {
      if (item === "...") {
        return `<span class="page-ellipsis">…</span>`;
      }
      return `<button type="button" class="page-btn ${item === state.donePage ? "active" : ""}" data-page="${item}">${item}</button>`;
    })
    .join("");
  wrap.classList.remove("hidden");
  wrap.innerHTML = `
    <div class="page-info">共 <strong>${totalItems}</strong> 条成片 · 第 <strong>${state.donePage}</strong> / ${totalPages} 页</div>
    <div class="page-controls">
      <button type="button" class="page-btn" data-page="${state.donePage - 1}" ${state.donePage <= 1 ? "disabled" : ""}>上一页</button>
      ${btnsHtml}
      <button type="button" class="page-btn" data-page="${state.donePage + 1}" ${state.donePage >= totalPages ? "disabled" : ""}>下一页</button>
      <span class="page-jump">
        <span>跳至</span>
        <input id="inpDonePageJump" class="page-jump-input" type="number" min="1" max="${totalPages}" value="${state.donePage}" aria-label="跳转页码" />
        <button type="button" id="btnDonePageJump" class="page-btn">跳转</button>
      </span>
    </div>
  `;
}

function renderDoneGrid(allDone) {
  syncDoneOwnerOptions();
  const navDone = $("navDoneCount");
  if (navDone) {
    navDone.textContent = String(allDone.length);
  }
  const pageSizeSel = $("selDonePageSize");
  if (pageSizeSel && String(pageSizeSel.value) !== String(state.donePageSize)) {
    pageSizeSel.value = String(state.donePageSize);
  }

  const myUid = state.user?.user_id || "";
  const q = state.searchQuery.trim().toLowerCase();
  const visibleDone = allDone.filter((j) => {
    if (isAdmin()) {
      if (state.doneScope === "mine" && myUid && j.owner_user_id !== myUid) return false;
      if (state.doneOwnerFilter === "__legacy__" && j.owner_user_id) return false;
      if (state.doneOwnerFilter && state.doneOwnerFilter !== "__legacy__" && j.owner_user_id !== state.doneOwnerFilter) {
        return false;
      }
    }
    if (state.doneModeFilter && j.mode !== state.doneModeFilter) return false;
    if (q) {
      const hay = `${j.title} ${j.submitter} ${j.note}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  $("doneCountTag").textContent = String(visibleDone.length);
  const doneGrid = $("doneGrid");
  const doneEmpty = $("doneEmpty");

  const totalItems = visibleDone.length;
  const pageSize = Math.max(6, Number(state.donePageSize || 12));
  const totalPages = Math.max(1, Math.ceil(totalItems / pageSize));
  if (state.donePage > totalPages) state.donePage = totalPages;
  if (state.donePage < 1) state.donePage = 1;

  // 非「成片库」页签时仅更新计数与角标，不挂载本页 <video> 节点，大幅降低内存与局域网视频元信息请求
  if (state.view !== "done") {
    return;
  }

  if (!totalItems) {
    for (const card of Array.from(doneGrid.children)) {
      releaseCardMedia(card);
    }
    doneGrid.innerHTML = "";
    doneEmpty.classList.remove("hidden");
    renderDonePagination(0, 1, 0, 0);
    return;
  }

  doneEmpty.classList.add("hidden");
  const startIdx = (state.donePage - 1) * pageSize;
  const endIdx = Math.min(totalItems, startIdx + pageSize);
  const pageItems = visibleDone.slice(startIdx, endIdx);
  renderDonePagination(totalItems, totalPages, startIdx, endIdx);

  // 仅挂载当前页的 12/24/48 条视频卡片，按 job_id 增量复用 DOM，翻页自动释放上一页媒体缓冲
  const existingMap = new Map();
  for (const el of Array.from(doneGrid.children)) {
    const jid = el.dataset?.jid;
    if (jid) {
      existingMap.set(jid, el);
    } else {
      el.remove();
    }
  }

  const pageIds = new Set(pageItems.map((j) => j.job_id));
  for (const [jid, card] of existingMap.entries()) {
    if (!pageIds.has(jid)) {
      releaseCardMedia(card);
      card.remove();
      existingMap.delete(jid);
    }
  }

  pageItems.forEach((j, idx) => {
    const vm = buildDoneCardViewModel(j);
    let card = existingMap.get(j.job_id);
    if (card) {
      updateDoneCard(card, j, vm);
    } else {
      card = createDoneCard(j, vm);
    }
    const currentAtIdx = doneGrid.children[idx];
    if (currentAtIdx !== card) {
      doneGrid.insertBefore(card, currentAtIdx || null);
    }
  });
}

function buildActiveRowParts(j, bucket = "running") {
  const st = getStatusInfo(j);
  const modeText = j.mode === "remix" ? "去重二创" : "纯换品";
  const thumb = j.product_image_rel
    ? `<img class="mini-thumb" src="/remake-files/${j.job_id}/${j.product_image_rel}" alt="" />`
    : "";
  const canDel = !["preprocessing", "generating", "compositing"].includes(j.status);
  const rowStateCls =
    j.status === "failed" ? "state-failed" : st.cls === "waiting" ? "state-waiting" : "";
  const dotCls =
    j.status === "failed" ? "red" : st.cls === "waiting" ? "amber" : "";
  const elapsedStr = formatElapsed(j.created_at);
  const agoStr = formatAgo(j.updated_at);
  const aheadN = Number(j.queue_jobs_ahead || 0);
  const etaMin = Number(j.eta_minutes || 0);
  const etaStr = formatEtaMinutes(etaMin);
  let queueMetaText = "";
  let etaBadgeCls = "";
  if (j.status !== "failed") {
    if (bucket === "running" && ["generating", "compositing"].includes(j.status)) {
      queueMetaText = etaStr ? `预计约 ${etaStr} 完成（约 ${formatEtaClock(etaMin)}）` : "";
      etaBadgeCls = "running-eta";
    } else if (aheadN > 0) {
      queueMetaText = `前方 ${aheadN} 单排队${etaStr ? ` · 预计约 ${etaStr}` : ""}`;
      etaBadgeCls = "queued";
    } else if (etaStr) {
      queueMetaText = bucket === "queued" ? `即将接单 · 预计约 ${etaStr}` : `预计剩余约 ${etaStr}`;
      etaBadgeCls = bucket === "queued" ? "queued" : "running-eta";
    }
  }

  const topHtml = `
    ${thumb}
    <div class="row-info">
      <div class="row-title-line">
        <div class="row-title">${escapeHtml(j.title)}</div>
        <span class="mode-badge">${modeText}</span>
        ${queueMetaText ? `<span class="eta-badge ${etaBadgeCls}">${escapeHtml(queueMetaText)}</span>` : ""}
      </div>
      <div class="row-sub">${escapeHtml(j.submitter)} · 提交于 ${formatTime(j.created_at)}${j.note ? ` · 备注：${escapeHtml(j.note)}` : ""}</div>
    </div>
    <div class="row-right">
      <span class="status-pill ${st.cls}"><span class="pulse-dot ${dotCls}"></span>${st.text}</span>
      ${j.status !== "failed" ? `<span class="pct-big ${st.cls === "waiting" ? "waiting" : ""}">${st.pct}%</span>` : ""}
      <button type="button" class="text-action btn-view-detail" data-jid="${escapeHtml(j.job_id)}">查看素材</button>
      ${j.status === "waiting_analysis" ? `<button type="button" class="text-action btn-analyze" data-jid="${j.job_id}">智能体分析</button>` : ""}
      ${j.status === "analyzing" ? `<button type="button" class="text-action btn-analyze" data-jid="${j.job_id}">重新分析</button>` : ""}
      ${j.status === "failed" ? `<button type="button" class="text-action btn-retry" data-jid="${j.job_id}">重试</button>` : ""}
      ${canDel ? `<button type="button" class="text-action danger btn-del-job" data-jid="${j.job_id}">删除</button>` : ""}
    </div>
  `;

  const liveMetaText = buildLiveStatusMeta(j, elapsedStr, agoStr, aheadN);
  const progressHtml = `
    ${j.status !== "failed" ? renderStageStepper(j, st) : ""}
    ${j.status !== "failed" ? `<div class="progress-track"><div class="progress-fill ${st.cls}" style="width:${st.pct}%"></div></div>` : ""}
    ${renderShotChips(j)}
    ${j.status !== "failed" && j.progress_text ? `
      <div class="live-status-banner ${st.cls === "waiting" ? "waiting" : ""}">
        <div class="live-status-left">
          ${st.cls === "running" ? `<span class="live-spinner"></span>` : `<span class="pulse-dot amber"></span>`}
          <span class="live-status-text">${escapeHtml(j.progress_text)}</span>
        </div>
        <div class="live-status-meta">${escapeHtml(liveMetaText)}</div>
      </div>
    ` : ""}
    ${j.error_text ? `<div class="row-err">${escapeHtml(j.error_text)}</div>` : ""}
  `;

  const topSig = JSON.stringify([j.title, j.mode, j.submitter, j.note, j.status, st.text, st.pct, j.product_image_rel, aheadN, etaMin, bucket, queueMetaText]);
  return { rowStateCls, topHtml, progressHtml, topSig };
}

function renderActiveListIncremental(runningJobs, queuedJobs, failedJobs) {
  const activeSection = $("activeSection");
  const activeList = $("activeList");
  const emptyBox = $("taskTabEmpty");
  const summaryEl = $("taskTabSummary");
  const totalActive = runningJobs.length + queuedJobs.length + failedJobs.length;

  if ($("runningCountTag")) $("runningCountTag").textContent = String(runningJobs.length);
  if ($("queuedCountTag")) $("queuedCountTag").textContent = String(queuedJobs.length);
  if ($("failedCountTag")) $("failedCountTag").textContent = String(failedJobs.length);
  $("tabFailedJobs")?.classList.toggle("hidden", failedJobs.length === 0);

  if (totalActive === 0) {
    activeSection.classList.add("hidden");
    if (activeList.childElementCount > 0) {
      activeList.innerHTML = "";
    }
    emptyBox?.classList.add("hidden");
    $("tasksAllEmpty")?.classList.remove("hidden");
    return;
  }

  $("tasksAllEmpty")?.classList.add("hidden");
  activeSection.classList.remove("hidden");

  if (state.taskTab === "failed" && failedJobs.length === 0) {
    state.taskTab = runningJobs.length > 0 ? "running" : "queued";
  }
  if (!state.taskTabUserPicked) {
    if (runningJobs.length > 0) {
      state.taskTab = "running";
    } else if (queuedJobs.length > 0) {
      state.taskTab = "queued";
    } else if (failedJobs.length > 0) {
      state.taskTab = "failed";
    }
  }

  const curTab = state.taskTab;
  document.querySelectorAll(".task-tab").forEach((btn) => {
    const isAct = btn.dataset.taskTab === curTab;
    btn.classList.toggle("active", isAct);
    btn.setAttribute("aria-selected", isAct ? "true" : "false");
  });

  if (summaryEl) {
    if (curTab === "running") {
      const gpuJobs = runningJobs.filter((j) => ["compositing", "generating"].includes(j.status));
      const etas = gpuJobs.map((j) => Number(j.eta_minutes || 0)).filter((n) => n > 0);
      if (gpuJobs.length > 0 && etas.length > 0) {
        const minEta = Math.min(...etas);
        summaryEl.textContent = `当前 ${gpuJobs.length} 条渲染中 · 预计约 ${formatEtaMinutes(minEta)} 后出片（约 ${formatEtaClock(minEta)}）`;
      } else if (runningJobs.length > 0) {
        summaryEl.textContent = `当前 ${runningJobs.length} 条任务正在切镜 / 拉片处理中`;
      } else {
        summaryEl.textContent = "当前暂无正在渲染的任务";
      }
    } else if (curTab === "queued") {
      summaryEl.textContent = queuedJobs.length > 0
        ? `共 ${queuedJobs.length} 条排队等待 · 按先后顺序自动接单`
        : "当前暂无排队中的任务";
    } else {
      summaryEl.textContent = `共 ${failedJobs.length} 条异常任务 · 可点击重试或查看报错`;
    }
  }

  const displayJobs =
    curTab === "running" ? runningJobs : curTab === "queued" ? queuedJobs : failedJobs;

  if (!displayJobs.length) {
    if (activeList.childElementCount > 0) {
      activeList.innerHTML = "";
    }
    if (emptyBox) {
      if (curTab === "running") {
        emptyBox.innerHTML =
          queuedJobs.length > 0
            ? `当前暂无正在执行的任务，队列中还有 <strong>${queuedJobs.length}</strong> 条任务等待调度。<button type="button" class="link-btn task-empty-switch" data-jump-tab="queued">查看排队中 →</button>`
            : "当前暂无正在执行的任务。";
      } else if (curTab === "queued") {
        emptyBox.innerHTML =
          runningJobs.length > 0
            ? `当前暂无排队等待的任务，正在执行 <strong>${runningJobs.length}</strong> 条任务。<button type="button" class="link-btn task-empty-switch" data-jump-tab="running">查看进行中 →</button>`
            : "当前暂无排队中的任务。";
      } else {
        emptyBox.textContent = "当前无异常失败任务。";
      }
      emptyBox.classList.remove("hidden");
    }
    return;
  }

  emptyBox?.classList.add("hidden");

  const existingMap = new Map();
  for (const el of Array.from(activeList.children)) {
    const jid = el.dataset?.jid;
    if (jid) existingMap.set(jid, el);
    else el.remove();
  }
  const visibleIds = new Set(displayJobs.map((j) => j.job_id));
  for (const [jid, row] of existingMap.entries()) {
    if (!visibleIds.has(jid)) {
      row.remove();
      existingMap.delete(jid);
    }
  }

  displayJobs.forEach((j, idx) => {
    const parts = buildActiveRowParts(j, curTab);
    let row = existingMap.get(j.job_id);
    if (!row) {
      row = document.createElement("div");
      row.dataset.jid = j.job_id;
      row.title = "点击查看提交的参考视频与产品图";
      row.innerHTML = `<div class="active-row-top"></div><div class="active-row-progress"></div>`;
    }
    row.className = `active-row clickable ${parts.rowStateCls}`.trim();
    // 顶部操作区仅在标题/状态/按钮变化时重绘，避免每 4 秒计时刷新时吞掉按钮点击
    if (row.dataset.topSig !== parts.topSig) {
      row.dataset.topSig = parts.topSig;
      const topEl = row.querySelector(".active-row-top");
      if (topEl) topEl.innerHTML = parts.topHtml;
    }
    const progEl = row.querySelector(".active-row-progress");
    if (progEl && row.dataset.progHtml !== parts.progressHtml) {
      row.dataset.progHtml = parts.progressHtml;
      progEl.innerHTML = parts.progressHtml;
    }
    const cur = activeList.children[idx];
    if (cur !== row) {
      activeList.insertBefore(row, cur || null);
    }
  });
}

function renderTasksAndDone() {
  const { runningJobs, queuedJobs, failedJobs } = splitActiveJobs(state.jobs);
  const activeCount = runningJobs.length + queuedJobs.length + failedJobs.length;
  const allDone = state.jobs.filter((j) => j.status === "done");

  renderSidebarProgress(runningJobs, queuedJobs, failedJobs);

  // 左侧导航角标
  const badge = $("navActiveBadge");
  if (activeCount > 0) {
    badge.textContent = String(activeCount);
    badge.classList.remove("hidden");
  } else {
    badge.classList.add("hidden");
  }

  // 上区：进行中 / 排队中 / 异常失败 状态页（按 job_id 增量更新）
  renderActiveListIncremental(runningJobs, queuedJobs, failedJobs);

  // 下区：成片库（增量更新，避免破坏正在播放的视频）
  renderDoneGrid(allDone);
  renderFeedbackJobOptions();
  renderDubRemakeJobOptions();
  // 若正在查看某个任务的素材详情弹窗，仅同步状态文字，不打断视频播放
  syncOpenJobDetailModal();
}

/* ==================== 板块 2.8：产品生图工坊（Ego Lite × Google Flow） ==================== */
function renderImageStudioProductOptions() {
  const sel = $("selImgStudioProduct");
  if (!sel) return;
  const prev = sel.value;
  const sig = state.products.map((p) => `${p.product_id}:${p.name}:${p.size_spec || ""}`).join("|");
  if (sel.dataset.optSig !== sig) {
    sel.dataset.optSig = sig;
    sel.innerHTML = [
      `<option value="">-- 从产品库选择商品（自动带入图与尺寸）--</option>`,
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

function updateImageStudioRefPreview(url, emptyText = "请先在左侧选产品库商品或上传 1 张清晰产品实拍图") {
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

function renderImageStudioStatusBadge() {
  const el = $("imgStudioEngineBadge");
  if (!el || !state.imgStudioStatus) return;
  const st = state.imgStudioStatus;
  el.classList.remove("ready", "offline");
  if (st.ready) {
    el.classList.add("ready");
    const busy = Number(st.generating_count || 0) + Number(st.queued_count || 0);
    el.textContent = busy > 0 ? `Ego Lite 就绪 · 生图队列 ${busy} 单` : "Ego Lite 已就绪 · Google Flow (Nano Banana 3)";
  } else {
    el.classList.add("offline");
    el.textContent = "未检测到 Ego Lite (ego-browser)";
  }
}

function clearImgStudioExtraFiles() {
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

function renderImgStudioExtraThumbs() {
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

function syncImgStudioCatUI() {
  document.querySelectorAll("#imgStudioCatChips .fb-tag-btn[data-img-cat]").forEach((btn) => {
    const cat = btn.dataset.imgCat || "";
    btn.classList.toggle("active", state.imgStudioCats.has(cat));
  });
  $("imgStudioMultiviewBox")?.classList.toggle("hidden", !state.imgStudioCats.has("multiview"));
}

function switchImgStudioSubtab(subtab) {
  state.imgStudioSubtab = subtab === "gallery" ? "gallery" : "create";
  syncImgStudioSubtabUI();
  if (state.imgStudioSubtab === "gallery") {
    renderImageStudioJobs();
  }
}

function syncImgStudioSubtabUI() {
  const cur = state.imgStudioSubtab === "gallery" ? "gallery" : "create";
  document.querySelectorAll(".img-subtab").forEach((btn) => {
    const isAct = btn.dataset.imgSubtab === cur;
    btn.classList.toggle("active", isAct);
    btn.setAttribute("aria-selected", isAct ? "true" : "false");
  });
  $("imgStudioCreatePane")?.classList.toggle("hidden", cur !== "create");
  $("imgStudioGalleryPane")?.classList.toggle("hidden", cur !== "gallery");
}

function syncImgStudioOwnerControls(allJobs) {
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

function renderImageStudioPagination(totalItems, totalPages, startIdx, endIdx) {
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

function buildImgStudioItemViewModel(j, it) {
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
  const sig = JSON.stringify([
    it.status,
    it.output_rel || "",
    stamp,
    it.width || 0,
    it.height || 0,
    it.error || "",
    it.title || "",
    it.aspect_ratio || "",
    it.resolution || j.resolution || "2K",
    canRegen,
    canSplitMv,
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
        ${canSplitMv ? `<button type="button" class="text-action btn-img-split-mv" style="color:#1d4ed8;font-weight:600;" data-jid="${escapeHtml(j.job_id)}" data-iid="${escapeHtml(it.item_id)}" title="本地0.1秒无损切出正/左/背/右4张独立单视角白底图">切分4视角</button>` : ""}
        ${isDone && imgUrl ? `<button type="button" class="text-action btn-img-save-lib" data-jid="${escapeHtml(j.job_id)}" data-iid="${escapeHtml(it.item_id)}">存产品库</button>` : ""}
        ${canRegen ? `<button type="button" class="text-action btn-img-regen" data-jid="${escapeHtml(j.job_id)}" data-iid="${escapeHtml(it.item_id)}">改词重抽</button>` : ""}
      </div>
    </div>
  `;
  return { sig, html };
}

function renderImageStudioJobs() {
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
  const subSummary = $("imgSubtabSummary");
  if (subSummary) {
    subSummary.textContent =
      activeCount > 0
        ? `当前 ${activeCount} 批正在排队/出图中 · 累计已完成 ${doneCount} 批`
        : allJobs.length > 0
          ? `累计已生成 ${doneCount} 批产品套图`
          : "零本地显卡占用 · 自动生成 5 大电商高清套图";
  }
  const activeStrip = $("imgStudioActiveStrip");
  const activeStripTxt = $("imgStudioActiveStripText");
  if (activeStrip) {
    if (activeCount > 0) {
      const runningJob = allJobs.find((j) => j.status === "generating") || allJobs.find((j) => j.status === "queued");
      if (activeStripTxt) {
        activeStripTxt.textContent = runningJob
          ? `正在处理「${runningJob.product_name}」等 ${activeCount} 批生图任务：${runningJob.progress_text || "排队中..."}`
          : `当前有 ${activeCount} 批产品套图正在排队/生成中`;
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

    const headSig = JSON.stringify([j.product_name, j.submitter, j.created_at, j.target_language, j.resolution, doneN, totalN, j.size_spec, j.status, canRetry, canDel]);
    const headHtml = `
      <div class="img-job-head-left">
        ${refUrl ? `<img class="img-job-ref-thumb" src="${escapeHtml(refUrl)}" alt="参考图" loading="lazy" />` : ""}
        <div style="min-width:0;">
          <div class="img-job-title">${escapeHtml(j.product_name)}</div>
          <div class="img-job-meta">
            ${escapeHtml(j.submitter || "同事")} · ${formatTime(j.created_at)} · ${langMap[j.target_language] || "英文文案"} · ${escapeHtml(j.resolution || "2K")} · 已出 ${doneN}/${totalN} 张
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

async function loadImageStudioJobs() {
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

/* ==================== 板块 2.9：视频配音工坊（本地 Kokoro-82M + UVR5 保原声 + AI 写脚本） ==================== */
function getDubVoicesCatalog() {
  const list = state.dubStatus?.voices;
  if (Array.isArray(list) && list.length) return list;
  return [
    { id: "af_heart", label: "Heart（美式活力女声 · 带货首选）" },
    { id: "af_bella", label: "Bella（美式温暖亲切女声）" },
    { id: "af_nova", label: "Nova（美式清亮快节奏女声）" },
    { id: "af_sky", label: "Sky（美式元气年轻女声）" },
    { id: "am_michael", label: "Michael（美式稳重好物男声）" },
    { id: "am_fenrir", label: "Fenrir（美式激情反转男声）" },
    { id: "bf_emma", label: "Emma（英式精致女声）" },
    { id: "bm_george", label: "George（英式沉稳男声）" },
  ];
}

function renderDubEngineBadge() {
  const el = $("dubEngineBadge");
  if (!el || !state.dubStatus) return;
  const st = state.dubStatus;
  el.classList.remove("ready", "offline");
  if (st.kokoro_ready) {
    el.classList.add("ready");
    el.textContent = st.uvr_ready
      ? "本地 Kokoro-82M + UVR5 就绪（0显存）"
      : "本地 Kokoro-82M 就绪（0显存）";
  } else {
    el.classList.add("ready");
    el.textContent = "Edge Neural TTS 就绪";
  }
}

function syncDubSubtabUI() {
  const cur = state.dubSubtab === "gallery" ? "gallery" : "studio";
  document.querySelectorAll(".dub-subtab").forEach((btn) => {
    const isAct = btn.dataset.dubSubtab === cur;
    btn.classList.toggle("active", isAct);
    btn.setAttribute("aria-selected", isAct ? "true" : "false");
  });
  $("dubStudioPane")?.classList.toggle("hidden", cur !== "studio");
  $("dubGalleryPane")?.classList.toggle("hidden", cur !== "gallery");
}

function switchDubSubtab(tab) {
  state.dubSubtab = tab === "gallery" ? "gallery" : "studio";
  syncDubSubtabUI();
  if (state.dubSubtab === "gallery") {
    renderDubGallery();
  }
}

function renderDubRemakeJobOptions() {
  const sel = $("selDubRemakeJob");
  if (!sel) return;
  const doneJobs = getMyDoneJobsForFeedback();
  const prev = sel.value;
  const sig = doneJobs.map((j) => `${j.job_id}:${j.title}`).join("|");
  if (sel.dataset.optSig !== sig) {
    sel.dataset.optSig = sig;
    sel.innerHTML = [
      `<option value="">-- 选择成片库视频（优先纯净版方便叠英文字幕）--</option>`,
      ...doneJobs.map(
        (j) =>
          `<option value="${escapeHtml(j.job_id)}">${escapeHtml(j.title || j.job_id)}（${escapeHtml(j.submitter || "同事")} · ${formatTime(j.created_at)}）</option>`
      ),
    ].join("");
  }
  if (prev && doneJobs.some((j) => j.job_id === prev)) {
    sel.value = prev;
  }
}

function readDubLinesFromDom() {
  const list = $("dubLinesList");
  if (!list) return state.dubDraftLines || [];
  const rows = Array.from(list.querySelectorAll(".dub-line-row"));
  return rows.map((row, idx) => ({
    line_id: `L${String(idx + 1).padStart(2, "0")}`,
    speaker: row.querySelector(".dub-line-speaker")?.value.trim() || "Host",
    voice: row.querySelector(".dub-line-voice")?.value || "af_heart",
    start_sec: Math.max(0, Number(row.querySelector(".dub-line-start")?.value || 0)),
    speed: Math.max(0.75, Math.min(1.45, Number(row.querySelector(".dub-line-speed")?.value || 1.0))),
    volume: 1.0,
    text: row.querySelector(".dub-line-text")?.value.trim() || "",
  }));
}

function renderDubLinesEditor() {
  const list = $("dubLinesList");
  const empty = $("dubLinesEmpty");
  const cnt = $("dubLinesCount");
  if (!list || !empty) return;
  const lines = state.dubDraftLines || [];
  if (cnt) cnt.textContent = String(lines.length);
  if (!lines.length) {
    list.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");
  const voices = getDubVoicesCatalog();
  list.innerHTML = lines
    .map((ln, idx) => {
      const voiceOpts = voices
        .map(
          (v) =>
            `<option value="${escapeHtml(v.id)}" ${v.id === (ln.voice || "af_heart") ? "selected" : ""}>${escapeHtml(v.label)}</option>`
        )
        .join("");
      return `
        <div class="dub-line-row" data-line-idx="${idx}">
          <div class="dub-line-top">
            <span class="dub-line-num">L${String(idx + 1).padStart(2, "0")}</span>
            <input type="text" class="dub-line-speaker" maxlength="20" value="${escapeHtml(ln.speaker || "Host")}" placeholder="角色名" title="角色名称（如 Maya / Alex）" />
            <select class="dub-line-voice" aria-label="配音音色">${voiceOpts}</select>
            <label class="muted-small">开始(s)</label>
            <input type="number" class="dub-line-num-inp dub-line-start" min="0" step="0.1" value="${Number(ln.start_sec || 0).toFixed(1)}" title="开始说话秒数" />
            <label class="muted-small">语速</label>
            <input type="number" class="dub-line-num-inp dub-line-speed" min="0.75" max="1.45" step="0.05" value="${Number(ln.speed || 1.0).toFixed(2)}" title="语速 0.75~1.45" />
            <button type="button" class="btn-secondary btn-xs btn-dub-preview-line" data-line-idx="${idx}" title="0.5 秒本地试听本句真人声音">▶ 试听</button>
            <button type="button" class="text-action danger btn-dub-del-line" data-line-idx="${idx}" title="删除本句">×</button>
          </div>
          <div class="dub-line-bottom">
            <textarea class="dub-line-text" rows="2" maxlength="360" placeholder="输入地道英文带货台词...">${escapeHtml(ln.text || "")}</textarea>
          </div>
        </div>
      `;
    })
    .join("");
}

function syncDubPlayerVideo(job) {
  const vid = $("dubPreviewVideo");
  const btnOut = $("btnDubTrackOut");
  const outActions = $("dubOutputActions");
  if (!vid || !job) return;
  const hasOut = Boolean(job.output_video_rel && job.status === "done");
  if (btnOut) btnOut.disabled = !hasOut;
  if (!hasOut && state.dubActiveTrack === "out") {
    state.dubActiveTrack = "src";
  }
  document.querySelectorAll(".dub-track-btn").forEach((b) =>
    b.classList.toggle("active", b.dataset.dubTrack === state.dubActiveTrack)
  );
  const rel = state.dubActiveTrack === "out" && hasOut ? job.output_video_rel : job.source_video_rel;
  const ver = state.dubActiveTrack === "out" ? `?t=${encodeURIComponent(job.updated_at || "")}` : "";
  const url = rel ? `/dubbing-files/${job.dub_id}/${rel}${ver}` : "";
  if (vid.dataset.curUrl !== url) {
    vid.dataset.curUrl = url;
    if (url) {
      vid.src = url;
      vid.load();
    } else {
      vid.removeAttribute("src");
      vid.load();
    }
  }
  if (outActions) {
    outActions.classList.toggle("hidden", !hasOut);
    if (hasOut) {
      const safeName = (job.title || job.dub_id).replace(/[\\/:*?"<>|]/g, "_");
      if ($("btnDubDownloadVideo")) {
        $("btnDubDownloadVideo").href = `/dubbing-files/${job.dub_id}/${job.output_video_rel}?download=1&name=${encodeURIComponent(`${safeName}_配音成片.mp4`)}`;
      }
      if ($("btnDubDownloadAudio") && job.output_audio_rel) {
        $("btnDubDownloadAudio").href = `/dubbing-files/${job.dub_id}/${job.output_audio_rel}?download=1&name=${encodeURIComponent(`${safeName}_混音.wav`)}`;
      }
    }
  }
}

function openDubbingProjectInEditor(job, { forceReloadLines = false } = {}) {
  if (!job) return;
  const switched = state.dubActiveId !== job.dub_id;
  state.dubActiveId = job.dub_id;
  $("dubEditorWrap")?.classList.remove("hidden");
  if ($("dubActiveTitle")) $("dubActiveTitle").textContent = job.title || job.dub_id;
  if ($("dubActiveMeta")) {
    $("dubActiveMeta").textContent = `${job.submitter || "同事"} · 时长 ${Number(job.duration_sec || 0).toFixed(1)}s · ${job.width || 0}×${job.height || 0}`;
  }
  if ($("dubPeaksSummary")) $("dubPeaksSummary").textContent = job.audio_summary || "已完成原视频音频体检";
  const peaksChips = $("dubPeaksChips");
  if (peaksChips) {
    const peaks = Array.isArray(job.audio_peaks) ? job.audio_peaks : [];
    peaksChips.innerHTML = peaks.length
      ? peaks
          .map(
            (p) =>
              `<span class="dub-peak-chip" title="峰值 ${p.peak_db} dBFS，建议此段留白透出产品声">🔊 ${Number(p.start_sec).toFixed(1)}~${Number(p.end_sec).toFixed(1)}s</span>`
          )
          .join("")
      : `<span class="muted-small">无明显高能瞬态峰值，全段均可自然排布台词</span>`;
  }

  if (switched || forceReloadLines) {
    state.dubDraftLines = Array.isArray(job.lines) ? job.lines.map((x) => ({ ...x })) : [];
    state.dubDirty = false;
    state.dubActiveTrack = job.status === "done" && job.output_video_rel ? "out" : "src";
    if ($("selDubMixBgMode")) $("selDubMixBgMode").value = job.bg_mode || "keep_all";
    if ($("selDubDuckLevel")) $("selDubDuckLevel").value = job.duck_level || "medium";
    if ($("inpDubVoiceVol")) $("inpDubVoiceVol").value = String(job.voice_volume ?? 1.15);
    if ($("lblDubVoiceVol")) $("lblDubVoiceVol").textContent = Number(job.voice_volume ?? 1.15).toFixed(2);
    if ($("inpDubBgVol")) $("inpDubBgVol").value = String(job.bg_volume ?? 1.0);
    if ($("lblDubBgVol")) $("lblDubBgVol").textContent = Number(job.bg_volume ?? 1.0).toFixed(2);
    if ($("chkDubBurnSubs")) $("chkDubBurnSubs").checked = job.burn_subtitles !== false;
    if ($("selDubScriptStyle")) $("selDubScriptStyle").value = job.script_style || "solo_hook";
    renderDubLinesEditor();
  }

  // 同步 AI 脚本生成与合成进度横幅
  const aiBanner = $("dubAiStatusBanner");
  const aiTxt = $("dubAiStatusText");
  const btnAi = $("btnDubRunAiScript");
  if (job.script_status === "generating") {
    aiBanner?.classList.remove("hidden");
    if (aiTxt) aiTxt.textContent = job.script_progress_text || "AI 正在看视频撰写欧美带货英文对话...";
    if (btnAi) btnAi.disabled = true;
  } else {
    aiBanner?.classList.add("hidden");
    if (btnAi) btnAi.disabled = false;
  }

  const renBanner = $("dubRenderBanner");
  const renTxt = $("dubRenderBannerText");
  const renErr = $("dubRenderError");
  const btnRen = $("btnDubRender");
  if (job.status === "rendering") {
    renBanner?.classList.remove("hidden");
    if (renTxt) renTxt.textContent = job.progress_text || "正在本地合成配音与侧链混音...";
    if (btnRen) btnRen.disabled = true;
  } else {
    renBanner?.classList.add("hidden");
    if (btnRen) btnRen.disabled = false;
  }
  if (renErr) {
    const errMsg = job.error_text || (job.script_status === "failed" ? job.script_error_text : "");
    renErr.textContent = errMsg || "";
    renErr.classList.toggle("hidden", !errMsg);
  }
  syncDubPlayerVideo(job);
}

function renderDubGallery() {
  const list = $("dubJobList");
  const empty = $("dubEmpty");
  const cntTag = $("dubCountTag");
  const navBadge = $("navDubbingBadge");
  if (!list || !empty) return;

  const allJobs = state.dubJobs || [];
  const activeCount = allJobs.filter((j) => j.status === "rendering" || j.script_status === "generating").length;
  if (navBadge) {
    navBadge.textContent = String(activeCount);
    navBadge.classList.toggle("hidden", activeCount === 0);
  }

  // 未合成草稿只展示在「+ 配音制作台」暂存条中，绝不污染「配音成片库」
  const draftJobs = allJobs.filter((j) => j.status === "draft" && (!isAdmin() || j.owner_user_id === state.user?.user_id));
  const draftBar = $("dubDraftBar");
  if (draftBar) {
    if (!draftJobs.length) {
      draftBar.classList.add("hidden");
      draftBar.innerHTML = "";
    } else {
      draftBar.classList.remove("hidden");
      draftBar.innerHTML =
        `<span style="font-weight:600;color:#334155;">待合成草稿（${draftJobs.length}，仅制作台可见，点击合成后才进入成片库）：</span>` +
        draftJobs
          .slice(0, 8)
          .map(
            (d) =>
              `<span class="dub-draft-chip ${d.dub_id === state.dubActiveId ? "active" : ""}" data-dub-draft-open="${escapeHtml(d.dub_id)}" title="点击继续编辑话术并合成"><span>${escapeHtml(d.title || d.dub_id)} · ${(d.lines || []).length}句</span><button type="button" class="dub-draft-del" data-dub-draft-del="${escapeHtml(d.dub_id)}" title="删除草稿">×</button></span>`
          )
          .join("");
    }
  }

  // 「配音成片库」仅统计与展示已发起合成 / 已出片的作品（不含 draft 草稿）
  const galleryJobs = allJobs.filter((j) => j.status !== "draft");
  if ($("dubSubtabTotalCount")) $("dubSubtabTotalCount").textContent = String(galleryJobs.length);

  // 管理员按员工人员分类（仅统计已合成/合成中作品）
  const selOwner = $("selDubOwner");
  const chipsWrap = $("dubOwnerChips");
  if (isAdmin()) {
    const countMap = new Map();
    const nameMap = new Map();
    for (const u of state.users) {
      if (u.user_id) {
        nameMap.set(u.user_id, u.display_name || u.username);
        countMap.set(u.user_id, 0);
      }
    }
    for (const j of galleryJobs) {
      if (j.owner_user_id) {
        countMap.set(j.owner_user_id, (countMap.get(j.owner_user_id) || 0) + 1);
        if (!nameMap.has(j.owner_user_id)) nameMap.set(j.owner_user_id, j.submitter || "同事");
      }
    }
    const entries = Array.from(nameMap.entries())
      .map(([uid, name]) => ({ uid, name, count: countMap.get(uid) || 0 }))
      .sort((a, b) => b.count - a.count || a.name.localeCompare(b.name, "zh-CN"));
    if (selOwner) {
      selOwner.classList.remove("hidden");
      const opts = [
        { value: "", label: `全部员工 (${galleryJobs.length})` },
        ...entries.map((e) => ({ value: e.uid, label: `${e.name} (${e.count})` })),
      ];
      const sig = opts.map((o) => `${o.value}:${o.label}`).join("|");
      if (selOwner.dataset.optSig !== sig) {
        selOwner.dataset.optSig = sig;
        selOwner.innerHTML = opts.map((o) => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`).join("");
      }
      selOwner.value = state.dubOwnerFilter;
    }
    if (chipsWrap) {
      chipsWrap.classList.remove("hidden");
      const pills = [
        `<button type="button" class="img-owner-chip ${!state.dubOwnerFilter ? "active" : ""}" data-dub-owner=""><span>全部员工</span><span class="img-owner-chip-num">${galleryJobs.length}</span></button>`,
        ...entries
          .filter((e) => e.count > 0)
          .slice(0, 10)
          .map(
            (e) =>
              `<button type="button" class="img-owner-chip ${state.dubOwnerFilter === e.uid ? "active" : ""}" data-dub-owner="${escapeHtml(e.uid)}"><span>${escapeHtml(e.name)}</span><span class="img-owner-chip-num">${e.count}</span></button>`
          ),
      ];
      chipsWrap.innerHTML = pills.join("");
    }
  } else {
    selOwner?.classList.add("hidden");
    chipsWrap?.classList.add("hidden");
  }

  const q = (state.dubQuery || "").trim().toLowerCase();
  const filtered = galleryJobs.filter((j) => {
    if (isAdmin() && state.dubOwnerFilter && j.owner_user_id !== state.dubOwnerFilter) return false;
    if (state.dubStatusFilter && j.status !== state.dubStatusFilter) return false;
    if (q) {
      const linesTxt = (j.lines || []).map((x) => x.text || "").join(" ");
      if (!`${j.title || ""} ${j.submitter || ""} ${linesTxt}`.toLowerCase().includes(q)) return false;
    }
    return true;
  });

  if (cntTag) cntTag.textContent = String(filtered.length);
  if (state.view !== "dubbing" || state.dubSubtab !== "gallery") return;

  const totalItems = filtered.length;
  const pageSize = Math.max(6, Number(state.dubPageSize || 6));
  const totalPages = Math.max(1, Math.ceil(totalItems / pageSize));
  if (state.dubPage > totalPages) state.dubPage = totalPages;
  if (state.dubPage < 1) state.dubPage = 1;
  const startIdx = (state.dubPage - 1) * pageSize;
  const endIdx = Math.min(totalItems, startIdx + pageSize);
  const pageItems = filtered.slice(startIdx, endIdx);

  if ($("dubRangeInfo")) {
    $("dubRangeInfo").textContent = totalItems > 0 ? `第 ${startIdx + 1}~${endIdx} 条 · 共 ${totalItems} 条` : "共 0 条";
  }
  const pagWrap = $("dubPagination");
  if (pagWrap) {
    if (totalItems === 0 || totalPages <= 1) {
      pagWrap.classList.add("hidden");
      pagWrap.innerHTML = "";
    } else {
      const nums = buildPageNumbers(state.dubPage, totalPages);
      pagWrap.classList.remove("hidden");
      pagWrap.innerHTML = `
        <div class="page-info">共 <strong>${totalItems}</strong> 条配音作品 · 第 <strong>${state.dubPage}</strong> / ${totalPages} 页</div>
        <div class="page-controls">
          <button type="button" class="page-btn" data-dub-page="${state.dubPage - 1}" ${state.dubPage <= 1 ? "disabled" : ""}>上一页</button>
          ${nums.map((n) => (n === "..." ? `<span class="page-ellipsis">…</span>` : `<button type="button" class="page-btn ${n === state.dubPage ? "active" : ""}" data-dub-page="${n}">${n}</button>`)).join("")}
          <button type="button" class="page-btn" data-dub-page="${state.dubPage + 1}" ${state.dubPage >= totalPages ? "disabled" : ""}>下一页</button>
        </div>
      `;
    }
  }

  if (!pageItems.length) {
    list.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  const bgLabels = { keep_all: "保留全部原声", strip_vocals: "UVR5去人声留产品声", mute_bg: "静音原声" };
  list.innerHTML = pageItems
    .map((j) => {
      const hasOut = j.status === "done" && Boolean(j.output_video_rel);
      const vidRel = hasOut ? j.output_video_rel : j.source_video_rel;
      const vidUrl = vidRel ? `/dubbing-files/${j.dub_id}/${vidRel}?t=${encodeURIComponent(j.updated_at || "")}` : "";
      const safeName = (j.title || j.dub_id).replace(/[\\/:*?"<>|]/g, "_");
      const dlUrl = hasOut
        ? `/dubbing-files/${j.dub_id}/${j.output_video_rel}?download=1&name=${encodeURIComponent(`${safeName}_配音成片.mp4`)}`
        : "";
      return `
        <article class="done-card" data-dub-id="${escapeHtml(j.dub_id)}">
          <div class="done-video-wrap">
            <video ${vidUrl ? `src="${escapeHtml(vidUrl)}"` : ""} controls playsinline preload="metadata"></video>
          </div>
          <div class="done-body">
            <div class="done-title-row">
              <div style="min-width:0;">
                <div class="done-title" title="${escapeHtml(j.title)}">${escapeHtml(j.title)}</div>
                <div class="done-meta">${escapeHtml(j.submitter)} · ${formatTime(j.created_at)} · ${(j.lines || []).length}句 · ${bgLabels[j.bg_mode] || "保原声"}</div>
              </div>
              <div class="done-card-actions">
                <button type="button" class="text-action btn-dub-open" data-did="${escapeHtml(j.dub_id)}">编辑</button>
                <button type="button" class="text-action danger btn-dub-del" data-did="${escapeHtml(j.dub_id)}">删除</button>
              </div>
            </div>
            <div class="dl-row">
              ${dlUrl ? `<a class="btn-dl" href="${escapeHtml(dlUrl)}">下载配音成片</a>` : `<button type="button" class="btn-dl outline btn-dub-open" data-did="${escapeHtml(j.dub_id)}">${j.status === "rendering" ? "合成中..." : "继续配音编辑"}</button>`}
            </div>
          </div>
        </article>
      `;
    })
    .join("");
}

async function loadDubbingJobs() {
  if (!state.user) return;
  try {
    const prevActive = state.dubJobs.find((x) => x.dub_id === state.dubActiveId);
    const [jobs, st] = await Promise.all([
      fetchJson("/api/dubbing/jobs?limit=2000").catch(() => fetchJson("/api/dubbing/jobs?limit=500")),
      fetchJson("/api/dubbing/status"),
    ]);
    state.dubJobs = Array.isArray(jobs) ? jobs : [];
    state.dubStatus = st || null;
    renderDubEngineBadge();
    renderDubGallery();
    if (state.dubActiveId) {
      const cur = state.dubJobs.find((x) => x.dub_id === state.dubActiveId);
      if (cur) {
        const aiJustFinished = prevActive?.script_status === "generating" && cur.script_status === "ready";
        const renderJustFinished = prevActive?.status === "rendering" && cur.status === "done";
        if (aiJustFinished) {
          showToast(`AI 已写好 ${(cur.lines || []).length} 句欧美带货英文脚本，可逐句试听与修改！`);
        }
        if (renderJustFinished) {
          state.dubActiveTrack = "out";
          showToast("配音成片合成完成，已自动切换至配音版预览！");
        }
        openDubbingProjectInEditor(cur, { forceReloadLines: aiJustFinished || (!state.dubDirty && renderJustFinished) });
      }
    }
  } catch {
    // ignore transient poll error
  }
}

async function openDubbingForRemakeJob(remakeJobId) {
  switchView("dubbing");
  switchDubSubtab("studio");
  renderDubRemakeJobOptions();
  if ($("selDubRemakeJob")) $("selDubRemakeJob").value = remakeJobId || "";
  const rjob = state.jobs.find((x) => x.job_id === remakeJobId);
  if ($("inpDubProductBrief") && rjob) {
    const parts = [(rjob.product_size_spec || "").trim(), (rjob.note || "").trim()].filter(Boolean);
    $("inpDubProductBrief").value = parts.join("；");
  }
  showToast("已选中该成片，点击「导入视频并分析发声点」即可开始配音！");
}

/* ==================== 板块 3.5：问题反馈与 AI 质检 ==================== */
function getMyDoneJobsForFeedback() {
  const myUid = state.user?.user_id || "";
  const allDone = state.jobs.filter((j) => j.status === "done");
  if (!isAdmin()) return allDone;
  // 管理员优先把自己的作品排前面，也可反馈任意员工作品
  return [...allDone].sort((a, b) => {
    const aMine = a.owner_user_id === myUid ? 0 : 1;
    const bMine = b.owner_user_id === myUid ? 0 : 1;
    if (aMine !== bMine) return aMine - bMine;
    return String(b.created_at || "").localeCompare(String(a.created_at || ""));
  });
}

function renderFeedbackJobOptions() {
  const sel = $("selFeedbackJob");
  if (!sel) return;
  const doneJobs = getMyDoneJobsForFeedback();
  const sig = doneJobs.map((j) => `${j.job_id}:${j.title}`).join("|");
  if (sel.dataset.optSig !== sig) {
    sel.dataset.optSig = sig;
    const opts = [
      `<option value="">${doneJobs.length ? "请选择一条已生成的成片..." : "暂无已完成的成片可反馈"}</option>`,
      ...doneJobs.map(
        (j) =>
          `<option value="${escapeHtml(j.job_id)}">${escapeHtml(j.title || j.job_id)}（${escapeHtml(j.submitter || "同事")} · ${formatTime(j.created_at)}）</option>`
      ),
    ];
    sel.innerHTML = opts.join("");
  }
  if (state.feedbackSelectedJobId && doneJobs.some((j) => j.job_id === state.feedbackSelectedJobId)) {
    sel.value = state.feedbackSelectedJobId;
  } else if (state.feedbackSelectedJobId) {
    state.feedbackSelectedJobId = "";
    sel.value = "";
  }
  renderFeedbackJobPreview();
}

function renderFeedbackJobPreview() {
  const box = $("feedbackJobPreview");
  if (!box) return;
  const jid = state.feedbackSelectedJobId;
  const job = state.jobs.find((x) => x.job_id === jid);
  if (!job) {
    box.dataset.previewKey = "";
    box.innerHTML = `<div class="feedback-preview-empty">在左侧选择一条已生成的成片后，这里将自动展示视频回放与当时提交的备注/产品信息。</div>`;
    return;
  }
  let track = state.feedbackPreviewTrack || (job.output_subtitled_rel ? "sub" : "clean");
  if (track === "sub" && !job.output_subtitled_rel) track = "clean";
  if (track === "ref" && !job.reference_video_rel) track = "clean";
  const rel =
    track === "ref"
      ? job.reference_video_rel
      : track === "sub" && job.output_subtitled_rel
        ? job.output_subtitled_rel
        : job.output_clean_rel;
  const previewKey = `${job.job_id}|${track}|${rel}|${job.updated_at || ""}`;
  if (box.dataset.previewKey === previewKey) return;
  box.dataset.previewKey = previewKey;

  const videoUrl = rel ? `/remake-files/${job.job_id}/${rel}` : "";
  const prodUrl = job.product_image_rel ? `/remake-files/${job.job_id}/${job.product_image_rel}` : "";
  const modeText = job.mode === "remix" ? "去重二创" : "纯换品";
  const noteText = (job.note || "").trim();
  const sizeText = (job.product_size_spec || "").trim();

  box.innerHTML = `
    <div class="feedback-preview-video-box">
      <video ${videoUrl ? `src="${escapeHtml(videoUrl)}"` : ""} controls playsinline preload="metadata"></video>
      <div class="track-switch">
        ${job.output_subtitled_rel ? `<button type="button" class="track-btn fb-prev-track ${track === "sub" ? "active" : ""}" data-fb-track="sub">成片</button>` : ""}
        ${job.output_clean_rel ? `<button type="button" class="track-btn fb-prev-track ${track === "clean" ? "active" : ""}" data-fb-track="clean">纯净</button>` : ""}
        ${job.reference_video_rel ? `<button type="button" class="track-btn fb-prev-track ${track === "ref" ? "active" : ""}" data-fb-track="ref">原片</button>` : ""}
      </div>
    </div>
    <div class="feedback-preview-meta">
      <div class="feedback-preview-meta-row">
        ${prodUrl ? `<img class="feedback-preview-thumb" src="${escapeHtml(prodUrl)}" alt="产品图" />` : ""}
        <div style="min-width:0;">
          <div style="font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(job.title || job.job_id)}</div>
          <div class="muted-small">${modeText} · 共 ${job.shots_total || 0} 镜 · ${formatTime(job.created_at)}</div>
        </div>
      </div>
      ${sizeText ? `<div class="feedback-preview-note"><strong>产品尺寸：</strong>${escapeHtml(sizeText)}</div>` : ""}
      <div class="feedback-preview-note"><strong>当时填写备注（${noteText.length}字）：</strong>${escapeHtml(noteText || "（留空）")}</div>
    </div>
  `;
}

function openFeedbackForJob(jobId) {
  state.feedbackSelectedJobId = jobId || "";
  state.feedbackPreviewTrack = "sub";
  switchView("feedback");
  renderFeedbackJobOptions();
  $("feedbackForm")?.scrollIntoView({ behavior: "smooth", block: "start" });
}

function renderAutofixBar() {
  const bar = $("feedbackAutofixBar");
  if (!bar) return;
  if (!isAdmin() || !state.autofixStatus) {
    bar.classList.add("hidden");
    return;
  }
  const af = state.autofixStatus;
  const running = af.running_run;
  const latest = af.latest_run;
  const pending = Number(af.pending_count || 0);
  const modelTxt = af.worker_model
    ? `${af.worker_model}${af.worker_effort ? ` · ${af.worker_effort}` : ""}`
    : "默认模型";
  const schedTxt = af.schedule_time ? `每天 ${af.schedule_time} 自动批量巡检` : "仅手动触发";

  let chipHtml = `<span class="autofix-chip">待修 ${pending} 单</span>`;
  let subExtra = "";
  if (running) {
    chipHtml = `<span class="autofix-chip running">修复运行中</span>`;
    subExtra = ` · 正在处理 ${(running.target_feedback_ids || []).length} 单（${escapeHtml(running.run_id)}）`;
  } else if (latest) {
    const stMap = { succeeded: ["ok", "上次修复成功"], failed: ["err", "上次修复失败"], skipped: ["", "上次已跳过"] };
    const [cls, lbl] = stMap[latest.status] || ["", latest.status];
    const cm = latest.commit_sha ? ` (${latest.commit_sha})` : "";
    chipHtml += ` <span class="autofix-chip ${cls}">${escapeHtml(lbl)}${escapeHtml(cm)}</span>`;
    if (latest.summary || latest.error_text) {
      subExtra = ` · ${escapeHtml((latest.summary || latest.error_text || "").slice(0, 72))}`;
    }
  }
  if (af.git_dirty) {
    subExtra += ` · ⚠️ 仓库有 ${af.git_dirty_count} 个未提交改动（需先提交才能自动修）`;
  }

  const canRun = !running && pending > 0 && af.ready && !af.git_dirty;
  bar.classList.remove("hidden");
  bar.innerHTML = `
    <div class="autofix-bar-left">
      <div class="autofix-bar-title">
        <span>🤖 ${escapeHtml(af.bot_name || "自动修复运维员")}</span>
        ${chipHtml}
      </div>
      <div class="autofix-bar-sub">
        ${escapeHtml(schedTxt)} · 模型 ${escapeHtml(modelTxt)} · 测试全绿后${af.auto_push ? "自动提交推送" : "自动提交"}${af.auto_restart ? " + 空闲无损重启" : ""}${subExtra}
      </div>
    </div>
    <div class="autofix-bar-actions">
      <button type="button" id="btnCleanupStorage" class="btn-secondary btn-sm" title="无损清理已完成超 7 天任务的中间渲染切片（100% 保留最终双母版成片、原片与质检拼图）">释放历史切片缓存</button>
      <button type="button" id="btnRunAutofixNow" class="btn-primary btn-sm" ${canRun ? "" : "disabled"} title="${
        running
          ? "已有自动修复批次正在运行"
          : af.git_dirty
            ? "仓库存在未提交改动，请先提交或清理"
            : pending === 0
              ? "当前没有待系统修复工单"
              : "立即派发自动修复运维员批量修复全部待修工单"
      }">${running ? "自动修复运行中..." : pending > 0 ? `立即批量修复 (${pending})` : "暂无待修复"}</button>
    </div>
  `;
}

function renderFeedbackStats() {
  const bar = $("feedbackStatsBar");
  if (!bar) return;
  if (!isAdmin() || !state.feedbackStats) {
    bar.classList.add("hidden");
    return;
  }
  const st = state.feedbackStats;
  const byCat = st.by_category || {};
  const pills = [
    { kind: "all", key: "", label: "全部反馈", num: st.total || 0, cls: "" },
    { kind: "fix", key: "fixed", label: "✅ 已修复", num: st.fixed_count || 0, cls: "success" },
    { kind: "fix", key: "pending_fix", label: "待系统修复", num: st.pending_code_fix_count || 0, cls: "danger" },
    { kind: "cat", key: "user_note_overload", label: "用户备注过多/越界", num: byCat.user_note_overload || 0, cls: "warn" },
    { kind: "cat", key: "bad_product_asset", label: "产品图/尺寸不规范", num: byCat.bad_product_asset || 0, cls: "warn" },
    { kind: "cat", key: "bad_reference_video", label: "原片选片不适配", num: byCat.bad_reference_video || 0, cls: "" },
    { kind: "cat", key: "agent_plan_bug", label: "接单AI失误", num: byCat.agent_plan_bug || 0, cls: "danger" },
    { kind: "cat", key: "model_physics_limit", label: "H3模型波动", num: byCat.model_physics_limit || 0, cls: "" },
    { kind: "cat", key: "pipeline_bug", label: "工程合成缺陷", num: byCat.pipeline_bug || 0, cls: "danger" },
  ];
  bar.classList.remove("hidden");
  bar.innerHTML = pills
    .map((p) => {
      const isActive =
        p.kind === "all"
          ? !state.feedbackFilterCat && !state.feedbackFilterFixState
          : p.kind === "fix"
            ? state.feedbackFilterFixState === p.key && !state.feedbackFilterCat
            : state.feedbackFilterCat === p.key && !state.feedbackFilterFixState;
      return `
      <button type="button" class="fb-stat-pill ${p.cls} ${isActive ? "active" : ""}" data-fb-kind="${escapeHtml(p.kind)}" data-fb-key="${escapeHtml(p.key)}">
        <span>${escapeHtml(p.label)}</span>
        <span class="fb-stat-num">${p.num}</span>
      </button>
    `;
    })
    .join("");
}

function renderFeedbackList() {
  const list = $("feedbackList");
  const empty = $("feedbackEmpty");
  const countTag = $("feedbackCountTag");
  const navCnt = $("navFeedbackCount");
  if (!list || !empty) return;

  renderAutofixBar();
  renderFeedbackStats();
  if (navCnt) {
    navCnt.textContent = String(state.feedbacks.length);
  }
  if (countTag) {
    countTag.textContent = String(state.feedbacks.length);
  }

  if (!state.feedbacks.length) {
    list.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  const statusMap = {
    queued_qa: { text: "排队等质检员", cls: "waiting" },
    investigating: { text: "成片质检员排查中", cls: "running" },
    resolved: { text: "已出诊断报告", cls: "done" },
    failed: { text: "排查异常", cls: "failed" },
  };

  list.innerHTML = state.feedbacks
    .map((fb) => {
      const isFixed = Boolean(fb.is_fixed);
      const st = isFixed
        ? { text: "✅ 已修复", cls: "fixed" }
        : statusMap[fb.status] || { text: fb.status, cls: "running" };
      const tagsHtml = (fb.issue_tags || [])
        .map((t) => `<span class="fb-issue-pill">${escapeHtml(t)}</span>`)
        .join("");
      const canRetry = fb.status === "failed" || fb.status === "resolved";
      const canDel = fb.status !== "investigating";
      const cat = fb.root_cause_category || "";
      const catLabel = fb.root_cause_label || "质检结论";
      const catCls = isFixed
        ? "fixed"
        : cat === "user_note_overload" || fb.is_user_prompt_issue
          ? "user-prompt"
          : fb.needs_code_fix || cat === "agent_plan_bug" || cat === "pipeline_bug"
            ? "code-fix"
            : "";
      const outSheetUrl = fb.output_sheet_rel ? `/remake-files/${fb.job_id}/${fb.output_sheet_rel}` : "";
      const topPillStyle =
        st.cls === "fixed"
          ? 'style="background:#d1fae5;color:#065f46;font-weight:700;"'
          : st.cls === "done"
            ? 'style="background:#dcfce7;color:#15803d;"'
            : "";

      return `
        <article class="fb-card status-${escapeHtml(fb.status)} ${isFixed ? "is-fixed" : ""}" data-fid="${escapeHtml(fb.feedback_id)}">
          <div class="fb-card-top">
            <div style="min-width:0;">
              <div class="fb-card-title">${escapeHtml(fb.job_title || fb.job_id)}</div>
              <div class="fb-card-sub">
                ${escapeHtml(fb.submitter || "同事")} · 反馈于 ${formatTime(fb.created_at)}
                ${fb.affected_shots ? ` · 问题位置：${escapeHtml(fb.affected_shots)}` : ""}
              </div>
            </div>
            <div class="fb-card-actions">
              <span class="status-pill ${st.cls === "done" || st.cls === "fixed" ? "" : st.cls}" ${topPillStyle}>
                ${st.cls === "running" ? '<span class="pulse-dot"></span>' : ""}
                ${escapeHtml(st.text)}
              </span>
              <button type="button" class="text-action btn-view-detail" data-jid="${escapeHtml(fb.job_id)}">看原素材</button>
              ${
                isAdmin() && fb.status === "resolved"
                  ? isFixed
                    ? `<button type="button" class="text-action btn-unfix-fb" data-fid="${escapeHtml(fb.feedback_id)}">取消已修复</button>`
                    : `<button type="button" class="text-action btn-fix-fb" data-fid="${escapeHtml(fb.feedback_id)}">标记已修复</button>`
                  : ""
              }
              ${canRetry ? `<button type="button" class="text-action btn-retry-fb" data-fid="${escapeHtml(fb.feedback_id)}">重新排查</button>` : ""}
              ${canDel ? `<button type="button" class="text-action danger btn-del-fb" data-fid="${escapeHtml(fb.feedback_id)}">删除</button>` : ""}
            </div>
          </div>

          ${tagsHtml ? `<div class="fb-issue-row">${tagsHtml}</div>` : ""}
          ${fb.user_description ? `<div class="fb-user-desc">${escapeHtml(fb.user_description)}</div>` : ""}

          ${
            isFixed
              ? `
            <div class="fb-fix-box">
              <div class="fb-fix-box-head">
                <span>✅ 系统已修复并上线生效${isAdmin() && fb.fix_commit ? ` <span class="fb-commit-tag">${escapeHtml(fb.fix_commit)}</span>` : ""}</span>
                ${fb.fixed_at ? `<span class="fb-fix-time">修复于 ${formatTime(fb.fixed_at)}</span>` : ""}
              </div>
              <div>${escapeHtml(fb.fix_summary || "该问题已完成系统升级修复，重新提交新任务即可生效。")}</div>
            </div>
          `
              : ""
          }

          ${
            fb.status === "resolved"
              ? `
            <div class="fb-diag-box">
              <div class="fb-diag-head">
                <span class="fb-cat-badge ${catCls}">诊断归因：${escapeHtml(catLabel)}</span>
                ${fb.is_user_prompt_issue ? `<span class="fb-cat-badge user-prompt">与提单备注写法相关</span>` : ""}
                ${
                  isFixed
                    ? `<span class="fb-cat-badge fixed">已完成系统修复</span>`
                    : isAdmin() && fb.needs_code_fix
                      ? `<span class="fb-cat-badge code-fix">待系统/AI升级修复</span>`
                      : ""
                }
                ${isAdmin() && outSheetUrl ? `<a class="link-btn" href="${escapeHtml(outSheetUrl)}" target="_blank" rel="noopener">查看成片取证拼图 ↗</a>` : ""}
              </div>
              <div class="fb-diag-summary"><strong>原因解读：</strong>${escapeHtml(fb.diagnosis_summary || "已完成排查")}</div>
              ${fb.actionable_advice ? `<div class="fb-diag-advice"><strong>下次改进建议：</strong>${escapeHtml(fb.actionable_advice)}</div>` : ""}
              ${isAdmin() && fb.evidence_detail ? `<div class="fb-diag-evidence"><strong>管理员核查证据（plan.json / 分镜对照）：</strong>\n${escapeHtml(fb.evidence_detail)}</div>` : ""}
            </div>
          `
              : fb.status === "failed"
                ? `<div class="row-err">${escapeHtml(fb.error_text || "质检排查失败，请点击重新排查")}</div>`
                : `<div class="live-status-banner ${fb.status === "queued_qa" ? "waiting" : ""}">
                    <div class="live-status-left">
                      ${fb.status === "investigating" ? `<span class="live-spinner"></span>` : `<span class="pulse-dot amber"></span>`}
                      <span class="live-status-text">${escapeHtml(fb.progress_text || "正在排队等待成片质检员排查...")}</span>
                    </div>
                  </div>`
          }
        </article>
      `;
    })
    .join("");
}

async function loadFeedbacks() {
  if (!state.user) return;
  try {
    const params = new URLSearchParams();
    if (isAdmin() && state.feedbackFilterCat) {
      params.set("category", state.feedbackFilterCat);
    }
    if (isAdmin() && state.feedbackFilterFixState === "pending_fix") {
      params.set("needs_code_fix", "true");
      params.set("is_fixed", "false");
    } else if (isAdmin() && state.feedbackFilterFixState === "fixed") {
      params.set("is_fixed", "true");
    }
    const qs = params.toString();
    const res = await fetchJson(`/api/remake/feedbacks${qs ? `?${qs}` : ""}`);
    state.feedbacks = Array.isArray(res.items) ? res.items : [];
    state.feedbackStats = res.stats || null;
    if (isAdmin()) {
      try {
        state.autofixStatus = await fetchJson("/api/remake/autofix/status");
      } catch {
        // ignore transient autofix status error
      }
    } else {
      state.autofixStatus = null;
    }
    renderFeedbackList();
  } catch {
    // ignore transient poll error
  }
}

function renderDetailStatusHtml(job) {
  if (job.status === "done") {
    return `
      <span class="status-pill" style="background:#dcfce7;color:#15803d;">已完成</span>
      <span class="detail-status-text">${escapeHtml(job.progress_text || "成片已上架，可在下方成片库查看与下载")}</span>
    `;
  }
  const st = getStatusInfo(job);
  const dotCls = job.status === "failed" ? "red" : st.cls === "waiting" ? "amber" : "";
  return `
    <span class="status-pill ${st.cls}"><span class="pulse-dot ${dotCls}"></span>${st.text}</span>
    <span class="detail-status-text">${escapeHtml(job.error_text || job.progress_text || "处理中...")}</span>
    ${job.status !== "failed" ? `<span class="pct-big ${st.cls === "waiting" ? "waiting" : ""}">${st.pct}%</span>` : ""}
  `;
}

function syncOpenJobDetailModal() {
  if (!state.detailJobId) return;
  const modal = $("jobDetailModal");
  if (!modal || modal.classList.contains("hidden")) return;
  const job = state.jobs.find((x) => x.job_id === state.detailJobId);
  if (!job) {
    closeJobDetailModal();
    return;
  }
  $("detailStatusBar").innerHTML = renderDetailStatusHtml(job);
}

function openJobDetailModal(jobId) {
  const job = state.jobs.find((x) => x.job_id === jobId);
  if (!job) return;
  state.detailJobId = job.job_id;

  const modeText = job.mode === "remix" ? "去重二创" : "纯换品";
  const audioLabels = {
    auto: "智能保留原声",
    product_sfx: "融入产品音效",
    preserve_source: "强制保留原声",
    ai_generated: "AI 重做拟音",
  };
  const audioText = audioLabels[job.audio_mode] || "智能保留原声";
  const dedupeText = job.audio_mode !== "ai_generated" && job.audio_dedupe !== false ? "·原声防判重" : "";
  $("detailJobTitle").textContent = job.title || job.job_id;
  $("detailJobMeta").textContent = `${job.submitter || "同事"} · ${modeText} · ${audioText}${dedupeText} · 提交于 ${formatTime(job.created_at)}`;
  $("detailStatusBar").innerHTML = renderDetailStatusHtml(job);

  const noteBox = $("detailJobNote");
  if (job.note) {
    noteBox.textContent = `需求备注：${job.note}`;
    noteBox.classList.remove("hidden");
  } else {
    noteBox.classList.add("hidden");
  }

  // 参考视频
  const vid = $("detailRefVideo");
  const vidNotice = $("detailRefVideoNotice");
  const dlLink = $("detailRefDownload");
  vidNotice.classList.add("hidden");
  vidNotice.innerHTML = "";
  const refUrl = job.reference_video_rel ? `/remake-files/${job.job_id}/${job.reference_video_rel}` : "";
  if (refUrl) {
    const safeName = (job.title || job.job_id).replace(/[\\/:*?"<>|]/g, "_");
    dlLink.href = `${refUrl}?download=1&name=${encodeURIComponent(`${safeName}_参考原片.mp4`)}`;
    dlLink.classList.remove("hidden");
    vid.onerror = () => {
      vidNotice.innerHTML = `<strong>当前浏览器暂不支持直接播放该原视频编码</strong><span>如为 H.265/MOV 格式，可点击右上角「下载原视频」本地查看</span>`;
      vidNotice.classList.remove("hidden");
    };
    vid.onloadedmetadata = () => {
      if (vid.videoWidth === 0 || vid.videoHeight === 0) {
        vidNotice.innerHTML = `<strong>原视频为 H.265 等特殊编码（无画面）</strong><span>可点击右上角「下载原视频」查看，后端 FFmpeg 会自动正常解码处理</span>`;
        vidNotice.classList.remove("hidden");
      }
    };
    vid.src = refUrl;
    vid.load();
  } else {
    dlLink.classList.add("hidden");
    vid.removeAttribute("src");
    vid.load();
    vidNotice.innerHTML = `<strong>未找到参考视频</strong>`;
    vidNotice.classList.remove("hidden");
  }

  // 产品图
  const img = $("detailProductImg");
  const imgEmpty = $("detailProductEmpty");
  const imgOpen = $("detailProductOpen");
  const prodUrl = job.product_image_rel ? `/remake-files/${job.job_id}/${job.product_image_rel}` : "";
  if (prodUrl) {
    img.src = prodUrl;
    img.classList.remove("hidden");
    imgEmpty.classList.add("hidden");
    imgOpen.href = prodUrl;
    imgOpen.classList.remove("hidden");
  } else {
    img.removeAttribute("src");
    img.classList.add("hidden");
    imgEmpty.classList.remove("hidden");
    imgOpen.classList.add("hidden");
  }

  $("jobDetailModal").classList.remove("hidden");
}

function closeJobDetailModal() {
  state.detailJobId = null;
  const modal = $("jobDetailModal");
  if (modal) modal.classList.add("hidden");
  const vid = $("detailRefVideo");
  if (vid) {
    vid.onerror = null;
    vid.onloadedmetadata = null;
    vid.pause();
    vid.removeAttribute("src");
    vid.load();
  }
}

/* ==================== 板块 3：产品库 ==================== */
function renderProductLibrary() {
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
    return;
  }

  toolbar?.classList.remove("hidden");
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
            `<button type="button" class="cat-chip-btn warn ${state.libProdCat === "__missing_size__" ? "active" : ""}" data-cat="__missing_size__">⚠️ 待补尺寸 (${missingSizeCount})</button>`,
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
    return;
  }
  empty.classList.add("hidden");

  grid.innerHTML = visibleProducts
    .map(
      (p) => `
      <article class="lib-card">
        <div class="lib-img-box">
          <img src="/api/remake/products/${encodeURIComponent(p.product_id)}/image" alt="${escapeHtml(p.name)}" loading="lazy" />
        </div>
        <div class="lib-body">
          <div class="lib-name" title="${escapeHtml(p.name)}">${escapeHtml(p.name)}</div>
          ${
            p.size_spec
              ? `<div class="lib-size-line" title="${escapeHtml(p.size_spec)}">📐 ${escapeHtml(p.size_spec)}</div>`
              : `<div class="lib-quick-size-row">
                  <input type="text" class="lib-quick-size-inp" data-pid="${escapeHtml(p.product_id)}" maxlength="80" placeholder="⚠️ 补尺寸(回车即存)：如 直径5.5cm" />
                  <button type="button" class="btn-quick-save-size" data-pid="${escapeHtml(p.product_id)}">保存</button>
                </div>`
          }
          <div class="lib-footer">
            <span>
              ${p.category ? `<span class="cat-tag">${escapeHtml(p.category)}</span>` : ""}
              ${p.has_sfx ? `<span class="sfx-pill-badge" title="${escapeHtml(p.sfx_label || "专属音效")}">🔊 ${p.sfx_duration_sec ? `${p.sfx_duration_sec}s` : "音效"}</span>` : ""}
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

function revokeModalImageUrl() {
  if (state.modalImageUrl) {
    URL.revokeObjectURL(state.modalImageUrl);
    state.modalImageUrl = "";
  }
}

function revokeModalSfxUrl() {
  if (state.modalSfxUrl) {
    URL.revokeObjectURL(state.modalSfxUrl);
    state.modalSfxUrl = "";
  }
}

function syncModalSfxUi(existingProduct = null) {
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

function openProductModal(product = null) {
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

function closeProductModal() {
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

function syncIntakeUI() {
  const paused = Boolean(state.intake?.paused);
  const reason =
    (state.intake?.reason || "").trim() ||
    "当前排队任务较多，已临时暂停前端新任务接单；已有任务继续正常渲染，已完成成片可正常预览与下载。";
  const banner = $("intakePausedBanner");
  const reasonEl = $("intakePausedReason");
  const form = $("submitForm");
  const submitBtn = $("btnSubmit");
  if (banner) banner.classList.toggle("hidden", !paused);
  if (reasonEl) reasonEl.textContent = reason;
  if (form) form.classList.toggle("intake-paused", paused);
  if (submitBtn && !submitBtn.dataset.uploading) {
    submitBtn.disabled = paused;
    submitBtn.textContent = paused ? "已暂停接单" : "提交制作";
  }

  const toggleBtn = $("btnToggleIntake");
  const dot = $("intakeDot");
  const label = $("intakeToggleText");
  if (toggleBtn) {
    toggleBtn.classList.toggle("is-paused", paused);
  }
  if (dot) {
    dot.classList.remove("online", "paused", "offline");
    dot.classList.add(paused ? "paused" : "online");
  }
  if (label) {
    label.textContent = paused ? "已暂停接单 · 点击恢复" : "接单中 · 点击暂停";
  }
}

async function loadIntakeState() {
  try {
    const resp = await fetch(`/static/intake_state.json?t=${Date.now()}`, { cache: "no-store" });
    if (resp.ok) {
      const data = await resp.json();
      state.intake = {
        paused: Boolean(data?.paused),
        reason: String(data?.reason || ""),
      };
      syncIntakeUI();
      return state.intake;
    }
  } catch {
    // ignore
  }
  return state.intake;
}

async function loadVersionInfo(force = false) {
  try {
    const resp = await fetch(`/static/version.json?t=${Date.now()}`, { cache: "no-store" });
    if (!resp.ok) return null;
    const data = await resp.json();
    state.versionInfo = data;
    syncVersionBadge();
    return data;
  } catch {
    if (force) syncVersionBadge();
    return null;
  }
}

function syncVersionBadge() {
  const labelEl = $("frontendVersionText");
  const authVerEl = $("authVersionLabel");
  const pillEl = $("versionUpdateTag");
  const serverVer = state.versionInfo?.version || FRONTEND_VERSION;
  const hasNewer = Boolean(state.versionInfo?.version && state.versionInfo.version !== FRONTEND_VERSION);
  if (labelEl) {
    labelEl.textContent = `版本 v${FRONTEND_VERSION}`;
  }
  if (authVerEl) {
    authVerEl.textContent = `版本 v${FRONTEND_VERSION}`;
  }
  if (pillEl) {
    pillEl.textContent = hasNewer ? `新版本 v${serverVer}` : "更新日志";
    pillEl.classList.toggle("has-update", hasNewer);
  }
}

async function openChangelogModal() {
  await loadVersionInfo(true);
  const info = state.versionInfo || { version: FRONTEND_VERSION, releases: [] };
  const serverVer = info.version || FRONTEND_VERSION;
  const hasNewer = serverVer !== FRONTEND_VERSION;
  $("changelogSub").textContent = hasNewer
    ? `当前页面：v${FRONTEND_VERSION} · 最新可用：v${serverVer}`
    : `当前已加载最新版本：v${FRONTEND_VERSION}`;

  const blocks = [];
  if (hasNewer) {
    blocks.push(`
      <div class="release-refresh-bar">
        <span>检测到前端已升级到 <strong>v${escapeHtml(serverVer)}</strong>，刷新即可生效</span>
        <button type="button" class="btn-primary" id="btnReloadLatest" style="height:30px;padding:0 12px;font-size:12px;">立即刷新</button>
      </div>
    `);
  }

  const releases = Array.isArray(info.releases) ? info.releases : [];
  if (!releases.length) {
    blocks.push(`<div class="empty-card">暂无版本记录。</div>`);
  } else {
    releases.forEach((rel, idx) => {
      const isCurrent = rel.version === FRONTEND_VERSION;
      const isLatest = idx === 0;
      const items = (rel.changes || []).map((c) => `<li>${escapeHtml(c)}</li>`).join("");
      blocks.push(`
        <div class="release-item ${isLatest ? "latest" : ""}">
          <div class="release-head">
            <span class="release-ver">v${escapeHtml(rel.version)}</span>
            ${isLatest ? `<span class="release-badge">最新</span>` : ""}
            ${isCurrent ? `<span class="release-badge" style="background:#dcfce7;color:#15803d;">当前运行</span>` : ""}
            <span class="release-date">${escapeHtml(rel.date || "")}</span>
          </div>
          ${rel.title ? `<div class="release-title">${escapeHtml(rel.title)}</div>` : ""}
          ${items ? `<ul class="release-list">${items}</ul>` : ""}
        </div>
      `);
    });
  }

  $("changelogBody").innerHTML = blocks.join("");
  $("btnReloadLatest")?.addEventListener("click", () => window.location.reload());
  $("changelogModal").classList.remove("hidden");
}

function closeChangelogModal() {
  $("changelogModal").classList.add("hidden");
}

/* ==================== 板块 4：员工管理（管理员） ==================== */
function renderUsersList() {
  const wrap = $("usersTableWrap");
  if (!wrap) return;
  $("navUserCount").textContent = String(state.users.length);
  if (!state.users.length) {
    wrap.innerHTML = `<div class="empty-card">暂无员工账号。</div>`;
    return;
  }
  const myUid = state.user?.user_id || "";
  wrap.innerHTML = state.users
    .map((u) => {
      const isMe = u.user_id === myUid;
      const isAdm = u.role === "admin";
      return `
        <div class="user-row ${u.is_active ? "" : "disabled"}" data-uid="${escapeHtml(u.user_id)}">
          <div class="user-row-main">
            <div class="user-row-name">
              <span>${escapeHtml(u.display_name || u.username)}</span>
              <span class="user-tag ${isAdm ? "admin" : ""}">${isAdm ? "管理员" : "普通员工"}</span>
              <span class="user-tag ${u.is_active ? "active" : "disabled"}">${u.is_active ? "启用中" : "已停用"}</span>
              ${isMe ? `<span class="user-tag">当前账号</span>` : ""}
            </div>
            <div class="user-row-meta">账号：@${escapeHtml(u.username)} · 已生成 ${u.job_count || 0} 个项目 · 注册于 ${formatTime(u.created_at)}</div>
          </div>
          <div class="user-row-actions">
            <button type="button" class="text-action btn-user-reset-pw" data-uid="${escapeHtml(u.user_id)}">重置密码</button>
            ${!isMe ? `<button type="button" class="text-action btn-user-toggle-role" data-uid="${escapeHtml(u.user_id)}" data-role="${isAdm ? "member" : "admin"}">${isAdm ? "降为普通员工" : "设为管理员"}</button>` : ""}
            ${!isMe ? `<button type="button" class="text-action ${u.is_active ? "danger" : ""} btn-user-toggle-active" data-uid="${escapeHtml(u.user_id)}" data-active="${u.is_active ? "0" : "1"}">${u.is_active ? "停用账号" : "重新启用"}</button>` : ""}
          </div>
        </div>
      `;
    })
    .join("");
}

async function loadUsers() {
  if (!isAdmin()) return;
  try {
    state.users = await fetchJson("/api/auth/users");
    renderUsersList();
    syncDoneOwnerOptions();
    syncImgStudioOwnerControls(state.imgStudioJobs || []);
  } catch (err) {
    showToast(err.message);
  }
}

async function loadInfo() {
  try {
    const info = await fetchJson("/api/remake/info");
    state.lanUrl = info.lan_url || window.location.origin;
    if (typeof info.max_video_duration_sec === "number" && info.max_video_duration_sec >= 0) {
      state.maxVideoDurationSec = info.max_video_duration_sec;
    }
    $("lanUrlText").textContent = state.lanUrl.replace(/^https?:\/\//, "");
    state.hasUsers = Boolean(info.has_users);
    if (info.authenticated && info.user) {
      state.user = info.user;
      state.products = info.products || [];
      renderCreateProducts();
      renderProductLibrary();
      renderImageStudioProductOptions();
    }
    return info;
  } catch {
    return null;
  }
}

async function enterAuthenticatedWorkspace(user) {
  state.user = user;
  state.hasUsers = true;
  showWorkspace();
  await loadInfo();
  probeH3(false);
  await loadJobs();
  loadImageStudioJobs();
  loadDubbingJobs();
  loadFeedbacks();
  if (isAdmin()) {
    loadUsers();
  }
}

async function probeH3(notify = false) {
  const dot = $("h3Dot");
  const label = $("h3Label");
  const btn = $("btnProbeH3");
  try {
    const st = await fetchJson("/api/h3/status?probe=true");
    dot.classList.remove("online", "offline", "partial");
    const total = Number(st.nodes_total || 0);
    const onlineN = Number(st.nodes_online ?? (st.online ? 1 : 0));
    const nodeLines = Array.isArray(st.nodes)
      ? st.nodes.map((n) => `${n.name}: ${n.online && n.auth_ok ? `在线 ${n.latency_ms}ms` : `离线 (${n.error || "不可达"})`}`)
      : [];
    if (btn && nodeLines.length) {
      btn.title = `点击刷新算力状态\n${nodeLines.join("\n")}`;
    }
    if (onlineN > 0 && (total <= 1 || onlineN >= total)) {
      dot.classList.add("online");
      label.textContent = total > 1 ? `算力在线 (${onlineN}/${total})` : "副机在线";
    } else if (onlineN > 0) {
      dot.classList.add("partial");
      label.textContent = `算力部分在线 (${onlineN}/${total})`;
    } else {
      dot.classList.add("offline");
      label.textContent = total > 1 ? `算力离线 (0/${total})` : "副机离线";
    }
    if (notify) showToast(nodeLines.length ? `${label.textContent} · ${nodeLines.join(" / ")}` : label.textContent);
  } catch {
    dot.classList.remove("online", "partial");
    dot.classList.add("offline");
    label.textContent = "副机离线";
    if (notify) showToast("副机探测失败");
  }
}

async function loadJobs() {
  if (!state.user || state.isLoadingJobs) return;
  state.isLoadingJobs = true;
  try {
    let nextJobs;
    try {
      nextJobs = await fetchJson("/api/remake/jobs?limit=2000");
    } catch {
      nextJobs = await fetchJson("/api/remake/jobs?limit=500");
    }
    const hasPrev = Object.keys(state.prevStatuses).length > 0;
    for (const j of nextJobs) {
      const prev = state.prevStatuses[j.job_id];
      if (hasPrev && prev && prev !== "done" && j.status === "done") {
        state.justFinishedIds.add(j.job_id);
        showToast(`「${j.title || j.job_id}」制作完成，已上架成片库！`);
      }
      state.prevStatuses[j.job_id] = j.status;
    }
    state.jobs = nextJobs;
    renderTasksAndDone();
  } catch {
    // silent poll
  } finally {
    state.isLoadingJobs = false;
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
  $("btnNewFromDone")?.addEventListener("click", () => switchView("create"));
  $("btnGoDoneFromTasks")?.addEventListener("click", () => switchView("done"));
  $("btnEmptyGoDone")?.addEventListener("click", () => switchView("done"));
  $("btnEmptyNewTask")?.addEventListener("click", () => switchView("create"));
  $("sidebarProgressCard")?.addEventListener("click", () => {
    const targetTab = $("sidebarProgressCard")?.dataset.targetTab;
    if (targetTab) {
      state.taskTab = targetTab;
      state.taskTabUserPicked = true;
    }
    switchView("tasks");
    renderTasksAndDone();
  });

  // 任务状态标签页切换（进行中 / 排队中 / 异常失败）
  document.querySelectorAll(".task-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.taskTab = btn.dataset.taskTab || "running";
      state.taskTabUserPicked = true;
      renderTasksAndDone();
    });
  });
  $("taskTabEmpty")?.addEventListener("click", (e) => {
    const jumpBtn = e.target.closest(".task-empty-switch");
    if (!jumpBtn) return;
    state.taskTab = jumpBtn.dataset.jumpTab || "running";
    state.taskTabUserPicked = true;
    renderTasksAndDone();
  });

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

  // 填写前必看说明书弹窗
  const openGuideModal = () => {
    $("guideModal")?.classList.remove("hidden");
  };
  const closeGuideModal = () => {
    $("guideModal")?.classList.add("hidden");
  };
  const setCreateMode = (mode) => {
    state.mode = mode === "remix" ? "remix" : "swap";
    document.querySelectorAll(".mode-card").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === state.mode);
    });
  };
  const setAudioMode = (audioMode) => {
    const valid = ["auto", "preserve_source", "product_sfx", "ai_generated"].includes(audioMode) ? audioMode : "auto";
    state.audioMode = valid;
    document.querySelectorAll(".audio-mode-card").forEach((b) => {
      b.classList.toggle("active", b.dataset.audioMode === valid);
    });
    $("audioDedupeRow")?.classList.toggle("hidden", valid === "ai_generated");
    syncCreateProductSfxBar();
  };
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

  // 任务素材详情弹窗 & 全局 Esc 快捷关闭任意打开的弹窗
  $("btnCloseJobDetail")?.addEventListener("click", closeJobDetailModal);
  $("jobDetailModal")?.addEventListener("click", (e) => {
    if (e.target === $("jobDetailModal")) closeJobDetailModal();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (!$("guideModal")?.classList.contains("hidden")) {
      closeGuideModal();
    } else if (state.detailJobId) {
      closeJobDetailModal();
    } else if (!$("changelogModal")?.classList.contains("hidden")) {
      closeChangelogModal();
    } else if (!$("productModal")?.classList.contains("hidden")) {
      closeProductModal();
    } else if (!$("userModal")?.classList.contains("hidden")) {
      $("userModal").classList.add("hidden");
    } else if (!$("adminUserModal")?.classList.contains("hidden")) {
      $("adminUserModal").classList.add("hidden");
    }
  });

  // 版本与更新日志弹窗
  $("btnShowChangelog")?.addEventListener("click", openChangelogModal);
  $("btnAuthChangelog")?.addEventListener("click", openChangelogModal);
  $("btnCloseChangelog")?.addEventListener("click", closeChangelogModal);
  $("changelogModal")?.addEventListener("click", (e) => {
    if (e.target === $("changelogModal")) closeChangelogModal();
  });

  // 员工登录 / 注册门禁表单
  document.querySelectorAll(".auth-tab").forEach((btn) => {
    btn.addEventListener("click", () => setAuthTab(btn.dataset.authTab || "login"));
  });
  $("loginForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = $("loginError");
    errEl.classList.add("hidden");
    const btn = $("btnDoLogin");
    btn.disabled = true;
    btn.textContent = "登录中...";
    try {
      const res = await fetchJson("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: $("inpLoginUser").value.trim(),
          password: $("inpLoginPass").value,
        }),
      });
      $("loginForm").reset();
      await enterAuthenticatedWorkspace(res.user);
      showToast(`欢迎回来，${res.user.display_name || res.user.username}`);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    } finally {
      btn.disabled = false;
      btn.textContent = "登录工作台";
    }
  });
  $("registerForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = $("registerError");
    errEl.classList.add("hidden");
    const pw1 = $("inpRegPass").value;
    const pw2 = $("inpRegPass2").value;
    if (pw1 !== pw2) {
      errEl.textContent = "两次输入的密码不一致。";
      errEl.classList.remove("hidden");
      return;
    }
    const btn = $("btnDoRegister");
    btn.disabled = true;
    btn.textContent = "注册中...";
    try {
      const res = await fetchJson("/api/auth/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: $("inpRegUser").value.trim(),
          display_name: $("inpRegName").value.trim(),
          password: pw1,
        }),
      });
      $("registerForm").reset();
      await enterAuthenticatedWorkspace(res.user);
      showToast(
        res.user.role === "admin"
          ? `管理员账号「${res.user.display_name}」已创建并登录`
          : `欢迎加入，${res.user.display_name}`
      );
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    } finally {
      btn.disabled = false;
      btn.textContent = "注册并进入工作台";
    }
  });

  // 退出登录
  $("btnLogout").addEventListener("click", async () => {
    try {
      await fetch("/api/auth/logout", { method: "POST" });
    } catch {
      // ignore
    }
    state.user = null;
    clearWorkspaceMedia();
    showAuthGate(true);
    showToast("已退出登录");
  });

  // 个人账号设置弹窗（修改姓名 / 密码）
  $("btnEditUser").addEventListener("click", () => {
    if (!state.user) return;
    $("inpUserModalAccount").value = state.user.username || "";
    $("inpUserModalName").value = state.user.display_name || "";
    $("inpUserOldPass").value = "";
    $("inpUserNewPass").value = "";
    $("userModal").classList.remove("hidden");
    $("inpUserModalName").focus();
  });
  const closeUserModal = () => $("userModal").classList.add("hidden");
  $("btnCloseUserModal").addEventListener("click", closeUserModal);
  $("btnCancelUserModal").addEventListener("click", closeUserModal);
  $("userModal").addEventListener("click", (e) => {
    if (e.target === $("userModal")) closeUserModal();
  });
  $("userModalForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const saveBtn = $("btnSaveUserModal");
    saveBtn.disabled = true;
    try {
      const res = await fetchJson("/api/auth/me", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          display_name: $("inpUserModalName").value.trim(),
          old_password: $("inpUserOldPass").value,
          new_password: $("inpUserNewPass").value,
        }),
      });
      state.user = res.user;
      syncUserDisplay();
      closeUserModal();
      showToast("个人账号设置已保存");
    } catch (err) {
      showToast(err.message);
    } finally {
      saveBtn.disabled = false;
    }
  });

  // 管理员：新增与管理员工账号
  const closeAdminUserModal = () => $("adminUserModal").classList.add("hidden");
  $("btnAdminAddUser")?.addEventListener("click", () => {
    $("adminUserForm").reset();
    $("adminUserModal").classList.remove("hidden");
    $("inpAdminNewUsername").focus();
  });
  $("btnCloseAdminUserModal")?.addEventListener("click", closeAdminUserModal);
  $("btnCancelAdminUserModal")?.addEventListener("click", closeAdminUserModal);
  $("adminUserModal")?.addEventListener("click", (e) => {
    if (e.target === $("adminUserModal")) closeAdminUserModal();
  });
  $("adminUserForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("btnSaveAdminUser");
    btn.disabled = true;
    try {
      await fetchJson("/api/auth/users", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: $("inpAdminNewUsername").value.trim(),
          display_name: $("inpAdminNewDisplay").value.trim(),
          password: $("inpAdminNewPass").value,
          role: $("selAdminNewRole").value,
        }),
      });
      closeAdminUserModal();
      showToast("员工账号已创建");
      await loadUsers();
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  });
  $("usersTableWrap")?.addEventListener("click", async (e) => {
    const resetBtn = e.target.closest(".btn-user-reset-pw");
    if (resetBtn) {
      const uid = resetBtn.dataset.uid;
      const npw = window.prompt("请输入新的登录密码（至少 4 位）：");
      if (npw === null) return;
      try {
        await fetchJson(`/api/auth/users/${encodeURIComponent(uid)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ new_password: npw }),
        });
        showToast("已重置该员工密码");
        await loadUsers();
      } catch (err) {
        showToast(err.message);
      }
      return;
    }
    const roleBtn = e.target.closest(".btn-user-toggle-role");
    if (roleBtn) {
      const uid = roleBtn.dataset.uid;
      const nextRole = roleBtn.dataset.role;
      try {
        await fetchJson(`/api/auth/users/${encodeURIComponent(uid)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ role: nextRole }),
        });
        showToast("角色权限已更新");
        await loadUsers();
      } catch (err) {
        showToast(err.message);
      }
      return;
    }
    const actBtn = e.target.closest(".btn-user-toggle-active");
    if (actBtn) {
      const uid = actBtn.dataset.uid;
      const nextActive = actBtn.dataset.active === "1";
      if (!nextActive && !window.confirm("停用后该员工将立即下线且无法登录，确定停用？")) return;
      try {
        await fetchJson(`/api/auth/users/${encodeURIComponent(uid)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ is_active: nextActive }),
        });
        showToast(nextActive ? "已重新启用账号" : "已停用该账号");
        await loadUsers();
      } catch (err) {
        showToast(err.message);
      }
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
  $("inpSearchProducts")?.addEventListener("input", (e) => {
    state.libProdQuery = e.target.value;
    renderProductLibrary();
  });
  $("libraryCatChips")?.addEventListener("click", (e) => {
    const chip = e.target.closest(".cat-chip-btn");
    if (!chip) return;
    state.libProdCat = chip.dataset.cat || "";
    renderProductLibrary();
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
      if (saveTempToLib) {
        await loadProducts();
      } else {
        renderCreateProducts();
      }
      await loadJobs();
      switchView("tasks");
      showToast(saveTempToLib ? "任务已提交，且产品图已存入公司产品库" : "任务已提交，正在排队切镜");
    } catch (err) {
      showToast(`提交失败：${err.message}`);
    } finally {
      delete btn.dataset.uploading;
      progWrap?.classList.add("hidden");
      syncIntakeUI();
    }
  });

  // 成片库筛选、搜索与分页（管理员可切换全部员工 / 只看我的 / 指定员工）
  document.querySelectorAll("#doneScopeControl .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.doneScope = btn.dataset.scope || "all";
      state.donePage = 1;
      if (state.doneScope === "mine") {
        state.doneOwnerFilter = "";
        if ($("selDoneOwner")) $("selDoneOwner").value = "";
      }
      document.querySelectorAll("#doneScopeControl .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      renderDoneGrid(state.jobs.filter((j) => j.status === "done"));
    });
  });
  $("selDoneOwner")?.addEventListener("change", (e) => {
    state.doneOwnerFilter = e.target.value || "";
    state.donePage = 1;
    if (state.doneOwnerFilter) {
      state.doneScope = "all";
      document.querySelectorAll("#doneScopeControl .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.scope === "all"));
    }
    renderDoneGrid(state.jobs.filter((j) => j.status === "done"));
  });
  $("selDoneMode")?.addEventListener("change", (e) => {
    state.doneModeFilter = e.target.value || "";
    state.donePage = 1;
    renderDoneGrid(state.jobs.filter((j) => j.status === "done"));
  });
  $("inpSearchDone").addEventListener("input", (e) => {
    state.searchQuery = e.target.value;
    state.donePage = 1;
    renderDoneGrid(state.jobs.filter((j) => j.status === "done"));
  });
  $("selDonePageSize")?.addEventListener("change", (e) => {
    const val = Number(e.target.value || "12");
    if ([12, 24, 48].includes(val)) {
      state.donePageSize = val;
      state.donePage = 1;
      try {
        localStorage.setItem("remake_done_page_size", String(val));
      } catch {
        // ignore
      }
      renderDoneGrid(state.jobs.filter((j) => j.status === "done"));
    }
  });
  const jumpDonePage = (nextPage) => {
    const n = Number(nextPage);
    if (!Number.isFinite(n) || n < 1) return;
    state.donePage = Math.floor(n);
    renderDoneGrid(state.jobs.filter((j) => j.status === "done"));
    $("viewDone")?.scrollIntoView({ behavior: "smooth", block: "start" });
  };
  $("donePagination")?.addEventListener("click", (e) => {
    const jumpBtn = e.target.closest("#btnDonePageJump");
    if (jumpBtn) {
      jumpDonePage($("inpDonePageJump")?.value);
      return;
    }
    const pageBtn = e.target.closest(".page-btn[data-page]");
    if (!pageBtn || pageBtn.disabled) return;
    jumpDonePage(pageBtn.dataset.page);
  });
  $("donePagination")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target?.id === "inpDonePageJump") {
      e.preventDefault();
      jumpDonePage(e.target.value);
    }
  });

  // 任务区与成片区统一事件委托（避免每次轮询重复绑定监听器）
  const handleJobActionClick = async (e) => {
    const trackBtn = e.target.closest(".track-btn");
    if (trackBtn) {
      const jid = trackBtn.dataset.jid;
      const track = trackBtn.dataset.track;
      if (jid && track) {
        state.previewTrack[jid] = track;
        const job = state.jobs.find((x) => x.job_id === jid);
        const card = trackBtn.closest(".done-card");
        if (job && card) {
          updateDoneCard(card, job, buildDoneCardViewModel(job));
        }
      }
      return;
    }

    const analyzeBtn = e.target.closest(".btn-analyze");
    if (analyzeBtn) {
      const jid = analyzeBtn.dataset.jid;
      analyzeBtn.disabled = true;
      try {
        await fetchJson(`/api/remake/jobs/${encodeURIComponent(jid)}/analyze`, { method: "POST" });
        showToast("已唤起 Orca 智能体拉片写词");
        await loadJobs();
      } catch (err) {
        showToast(err.message);
      } finally {
        analyzeBtn.disabled = false;
      }
      return;
    }

    const retryBtn = e.target.closest(".btn-retry");
    if (retryBtn) {
      const jid = retryBtn.dataset.jid;
      try {
        await fetchJson(`/api/remake/jobs/${encodeURIComponent(jid)}/retry`, { method: "POST" });
        showToast("已重新排队");
        await loadJobs();
      } catch (err) {
        showToast(err.message);
      }
      return;
    }

    const delBtn = e.target.closest(".btn-del-job");
    if (delBtn) {
      const jid = delBtn.dataset.jid;
      if (!window.confirm("确定删除这条任务记录？")) return;
      try {
        await fetchJson(`/api/remake/jobs/${encodeURIComponent(jid)}`, { method: "DELETE" });
        showToast("已删除任务");
        await loadJobs();
      } catch (err) {
        showToast(err.message);
      }
      return;
    }

    const dubBtn = e.target.closest(".btn-dub-job");
    if (dubBtn) {
      openDubbingForRemakeJob(dubBtn.dataset.jid);
      return;
    }

    const feedbackBtn = e.target.closest(".btn-feedback-job");
    if (feedbackBtn) {
      openFeedbackForJob(feedbackBtn.dataset.jid);
      return;
    }

    const detailBtn = e.target.closest(".btn-view-detail");
    if (detailBtn) {
      openJobDetailModal(detailBtn.dataset.jid);
      return;
    }

    const activeRow = e.target.closest(".active-row");
    if (activeRow && !e.target.closest("button, a")) {
      openJobDetailModal(activeRow.dataset.jid);
    }
  };
  $("activeList").addEventListener("click", handleJobActionClick);
  $("doneGrid").addEventListener("click", handleJobActionClick);

  // 成片库播放互斥（开始播放一条视频时自动暂停其他视频，避免多路声音叠加和解码卡顿）
  $("doneGrid").addEventListener(
    "play",
    (e) => {
      if (e.target.tagName !== "VIDEO") return;
      $("doneGrid")
        .querySelectorAll("video")
        .forEach((v) => {
          if (v !== e.target && !v.paused) v.pause();
        });
    },
    true
  );

  // 成片库视频解码异常兜底（如 Windows 点击「原片」遇到 H.265/MOV）
  const showDoneVideoFallback = (videoEl) => {
    const card = videoEl.closest(".done-card");
    const notice = card?.querySelector(".done-video-notice");
    if (!card || !notice) return;
    const jid = card.dataset.jid;
    const job = state.jobs.find((x) => x.job_id === jid);
    const track = state.previewTrack[jid] || (job?.output_subtitled_rel ? "sub" : "clean");
    const src = card.dataset.videoSrc || "";
    const dlHref = src ? `${src}${src.includes("?") ? "&" : "?"}download=1` : "";
    const hint =
      track === "ref"
        ? "当前浏览器无法直接解码该原片（如 H.265/MOV）"
        : "视频加载失败，请切换轨道或下载查看";
    notice.innerHTML = `<span>${escapeHtml(hint)}</span>${dlHref ? `<a href="${escapeHtml(dlHref)}">下载该视频本地播放</a>` : ""}`;
    notice.classList.remove("hidden");
  };
  $("doneGrid").addEventListener(
    "error",
    (e) => {
      if (e.target.tagName === "VIDEO" && e.target.getAttribute("src")) {
        showDoneVideoFallback(e.target);
      }
    },
    true
  );
  $("doneGrid").addEventListener(
    "loadedmetadata",
    (e) => {
      if (e.target.tagName === "VIDEO" && (e.target.videoWidth === 0 || e.target.videoHeight === 0)) {
        showDoneVideoFallback(e.target);
      }
    },
    true
  );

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
  $("btnImgPresetOnlyMv")?.addEventListener("click", () => {
    state.imgStudioCats = new Set(["multiview"]);
    syncImgStudioCatUI();
  });
  $("btnImgPresetStd")?.addEventListener("click", () => {
    state.imgStudioCats = new Set(["main", "intro", "dimensions", "scenarios", "sku"]);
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
    const pid = $("selImgStudioProduct")?.value || "";
    const name = $("inpImgStudioName")?.value.trim() || "";
    if (!pid && !state.imgStudioFile) {
      showToast("请先从产品库选商品，或上传一张产品图");
      return;
    }
    if (!name) {
      showToast("请填写产品名称");
      return;
    }
    const fd = new FormData();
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

    const btn = $("btnSubmitImgStudio");
    btn.disabled = true;
    btn.textContent = "提交中...";
    try {
      const typedSize = $("inpImgStudioSize")?.value.trim() || "";
      if (pid && typedSize) {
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
      state.imgStudioPage = 1;
      state.imgStudioStatusFilter = "";
      if ($("selImgStudioStatus")) $("selImgStudioStatus").value = "";
      await loadImageStudioJobs();
      switchImgStudioSubtab("gallery");
      showToast("已提交至 Ego Lite · Google Flow 生图队列，正在实时跟踪出图！");
    } catch (err) {
      showToast(`提交失败：${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "开始生成产品套图";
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

  // 视频配音工坊交互事件
  document.querySelectorAll(".dub-subtab").forEach((btn) => {
    btn.addEventListener("click", () => switchDubSubtab(btn.dataset.dubSubtab || "studio"));
  });
  $("btnGoDubStudio")?.addEventListener("click", () => switchDubSubtab("studio"));
  $("btnPickDubVideo")?.addEventListener("click", () => $("inpDubVideoFile")?.click());
  $("inpDubVideoFile")?.addEventListener("change", (e) => {
    const f = e.target.files?.[0];
    if (!f) return;
    state.dubFile = f;
    if ($("selDubRemakeJob")) $("selDubRemakeJob").value = "";
    const hint = $("dubPickedFileHint");
    if (hint) {
      hint.textContent = `已选本地视频：${f.name} (${formatBytes(f.size)})`;
      hint.classList.remove("hidden");
    }
  });
  $("selDubRemakeJob")?.addEventListener("change", (e) => {
    if (e.target.value) {
      state.dubFile = null;
      if ($("inpDubVideoFile")) $("inpDubVideoFile").value = "";
      $("dubPickedFileHint")?.classList.add("hidden");
    }
  });
  $("dubCreateForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const rjid = $("selDubRemakeJob")?.value || "";
    if (!rjid && !state.dubFile) {
      showToast("请先从成片库选择一条视频，或上传本地 MP4/MOV 视频");
      return;
    }
    const fd = new FormData();
    if (state.dubFile) fd.append("video_file", state.dubFile);
    if (rjid) fd.append("remake_job_id", rjid);
    fd.append("bg_mode", $("selDubInitBgMode")?.value || "keep_all");
    fd.append("product_brief", $("inpDubProductBrief")?.value.trim() || "");
    const btn = $("btnCreateDubProject");
    btn.disabled = true;
    btn.textContent = "导入与分析中...";
    try {
      const created = await fetchJson("/api/dubbing/jobs", { method: "POST", body: fd });
      state.dubFile = null;
      if ($("inpDubVideoFile")) $("inpDubVideoFile").value = "";
      $("dubPickedFileHint")?.classList.add("hidden");
      await loadDubbingJobs();
      openDubbingProjectInEditor(created, { forceReloadLines: true });
      showToast("视频已导入并完成产品发声点体检，现在可点 AI 写脚本或手填台词！");
    } catch (err) {
      showToast(`导入失败：${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "导入视频并分析发声点";
    }
  });
  document.querySelectorAll(".dub-track-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (btn.disabled) return;
      state.dubActiveTrack = btn.dataset.dubTrack === "out" ? "out" : "src";
      const cur = state.dubJobs.find((x) => x.dub_id === state.dubActiveId);
      if (cur) syncDubPlayerVideo(cur);
    });
  });
  $("inpDubVoiceVol")?.addEventListener("input", (e) => {
    if ($("lblDubVoiceVol")) $("lblDubVoiceVol").textContent = Number(e.target.value || 1.15).toFixed(2);
  });
  $("inpDubBgVol")?.addEventListener("input", (e) => {
    if ($("lblDubBgVol")) $("lblDubBgVol").textContent = Number(e.target.value || 1.0).toFixed(2);
  });
  $("btnDubAddLine")?.addEventListener("click", () => {
    state.dubDraftLines = readDubLinesFromDom();
    const last = state.dubDraftLines[state.dubDraftLines.length - 1];
    const nextStart = last ? Number(last.start_sec || 0) + 2.5 : 0.2;
    state.dubDraftLines.push({
      line_id: `L${String(state.dubDraftLines.length + 1).padStart(2, "0")}`,
      speaker: last?.speaker || "Host",
      voice: last?.voice || "af_heart",
      start_sec: Number(nextStart.toFixed(1)),
      speed: 1.05,
      volume: 1.0,
      text: "",
    });
    state.dubDirty = true;
    renderDubLinesEditor();
  });
  $("btnDubAddDuoTpl")?.addEventListener("click", () => {
    state.dubDraftLines = [
      { line_id: "L01", speaker: "Maya", voice: "af_heart", start_sec: 0.2, speed: 1.05, volume: 1.0, text: "Wait, stop scrolling—have you seen what this thing actually does?" },
      { line_id: "L02", speaker: "Alex", voice: "am_michael", start_sec: 3.4, speed: 1.05, volume: 1.0, text: "No way! Listen to that sound—my pet would go totally crazy for this." },
      { line_id: "L03", speaker: "Maya", voice: "af_heart", start_sec: 7.2, speed: 1.05, volume: 1.0, text: "Right? Grab yours in the orange cart before it sells out!" },
    ];
    state.dubDirty = true;
    renderDubLinesEditor();
  });
  const buildDubSavePayload = () => ({
    lines: readDubLinesFromDom().filter((x) => x.text),
    bg_mode: $("selDubMixBgMode")?.value || "keep_all",
    duck_level: $("selDubDuckLevel")?.value || "medium",
    voice_volume: Number($("inpDubVoiceVol")?.value || 1.15),
    bg_volume: Number($("inpDubBgVol")?.value || 1.0),
    burn_subtitles: Boolean($("chkDubBurnSubs")?.checked),
    script_style: $("selDubScriptStyle")?.value || "solo_hook",
  });
  $("btnDubSaveDraft")?.addEventListener("click", async () => {
    if (!state.dubActiveId) return;
    try {
      const updated = await fetchJson(`/api/dubbing/jobs/${encodeURIComponent(state.dubActiveId)}/script`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(buildDubSavePayload()),
      });
      state.dubDirty = false;
      await loadDubbingJobs();
      openDubbingProjectInEditor(updated, { forceReloadLines: true });
      showToast("配音草稿已保存");
    } catch (err) {
      showToast(`保存失败：${err.message}`);
    }
  });
  $("btnDubRunAiScript")?.addEventListener("click", async () => {
    if (!state.dubActiveId) return;
    const btn = $("btnDubRunAiScript");
    btn.disabled = true;
    try {
      const updated = await fetchJson(`/api/dubbing/jobs/${encodeURIComponent(state.dubActiveId)}/ai-script`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          style: $("selDubScriptStyle")?.value || "solo_hook",
          product_brief: $("inpDubProductBrief")?.value.trim() || "",
          extra_instruction: $("inpDubAiHint")?.value.trim() || "",
        }),
      });
      state.dubDirty = false;
      openDubbingProjectInEditor(updated);
      showToast("已派发 AI 看视频写欧美带货英文脚本，约 15~30 秒自动回填！");
      await loadDubbingJobs();
    } catch (err) {
      btn.disabled = false;
      showToast(`AI 写脚本失败：${err.message}`);
    }
  });
  $("btnDubRender")?.addEventListener("click", async () => {
    if (!state.dubActiveId) return;
    const payload = buildDubSavePayload();
    if (!payload.lines.length) {
      showToast("请至少填写 1 句英文台词，或先点击 AI 看视频写英文脚本");
      return;
    }
    const btn = $("btnDubRender");
    btn.disabled = true;
    try {
      const started = await fetchJson(`/api/dubbing/jobs/${encodeURIComponent(state.dubActiveId)}/render`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      state.dubDirty = false;
      openDubbingProjectInEditor(started);
      showToast("已启动本地 CPU 配音与侧链混音（约 5~10 秒出片，0 显存占用）");
      await loadDubbingJobs();
    } catch (err) {
      btn.disabled = false;
      showToast(`合成失败：${err.message}`);
    }
  });
  $("dubLinesList")?.addEventListener("input", () => {
    state.dubDirty = true;
  });
  $("dubLinesList")?.addEventListener("click", async (e) => {
    const delBtn = e.target.closest(".btn-dub-del-line");
    if (delBtn) {
      state.dubDraftLines = readDubLinesFromDom();
      const idx = Number(delBtn.dataset.lineIdx);
      if (Number.isFinite(idx) && idx >= 0 && idx < state.dubDraftLines.length) {
        state.dubDraftLines.splice(idx, 1);
        state.dubDirty = true;
        renderDubLinesEditor();
      }
      return;
    }
    const prevBtn = e.target.closest(".btn-dub-preview-line");
    if (prevBtn && !prevBtn.disabled) {
      const row = prevBtn.closest(".dub-line-row");
      const text = row?.querySelector(".dub-line-text")?.value.trim() || "";
      const voice = row?.querySelector(".dub-line-voice")?.value || "af_heart";
      const speed = Number(row?.querySelector(".dub-line-speed")?.value || 1.0);
      if (!text) {
        showToast("请先输入这句英文台词再试听");
        return;
      }
      prevBtn.disabled = true;
      const origTxt = prevBtn.textContent;
      prevBtn.textContent = "合成中...";
      try {
        const resp = await fetch("/api/dubbing/preview-line", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text, voice, speed }),
        });
        if (!resp.ok) {
          const errData = await resp.json().catch(() => ({}));
          throw new Error(errData.detail || `试听失败 (${resp.status})`);
        }
        const blob = await resp.blob();
        const url = URL.createObjectURL(blob);
        if (state.dubPreviewAudio) {
          state.dubPreviewAudio.pause();
        }
        const audio = new Audio(url);
        state.dubPreviewAudio = audio;
        audio.onended = () => URL.revokeObjectURL(url);
        await audio.play();
      } catch (err) {
        showToast(err.message);
      } finally {
        prevBtn.disabled = false;
        prevBtn.textContent = origTxt;
      }
    }
  });
  $("dubDraftBar")?.addEventListener("click", async (e) => {
    const delBtn = e.target.closest("[data-dub-draft-del]");
    if (delBtn) {
      e.stopPropagation();
      const did = delBtn.dataset.dubDraftDel;
      if (!did) return;
      try {
        await fetchJson(`/api/dubbing/jobs/${encodeURIComponent(did)}`, { method: "DELETE" });
        if (state.dubActiveId === did) {
          state.dubActiveId = "";
          state.dubDraftLines = [];
          state.dubDirty = false;
          $("dubEditorWrap")?.classList.add("hidden");
        }
        await loadDubbingJobs();
        showToast("已删除该配音草稿");
      } catch (err) {
        showToast(`删除草稿失败：${err.message}`);
      }
      return;
    }
    const chip = e.target.closest("[data-dub-draft-open]");
    if (chip) {
      const did = chip.dataset.dubDraftOpen;
      const target = (state.dubJobs || []).find((x) => x.dub_id === did);
      if (target) {
        openDubbingProjectInEditor(target, { forceReloadLines: true });
        renderDubGallery();
      }
    }
  });
  $("dubOwnerChips")?.addEventListener("click", (e) => {
    const chip = e.target.closest(".img-owner-chip[data-dub-owner]");
    if (!chip) return;
    state.dubOwnerFilter = chip.dataset.dubOwner || "";
    state.dubPage = 1;
    renderDubGallery();
  });
  $("selDubOwner")?.addEventListener("change", (e) => {
    state.dubOwnerFilter = e.target.value || "";
    state.dubPage = 1;
    renderDubGallery();
  });
  $("selDubStatus")?.addEventListener("change", (e) => {
    state.dubStatusFilter = e.target.value || "";
    state.dubPage = 1;
    renderDubGallery();
  });
  $("inpSearchDub")?.addEventListener("input", (e) => {
    state.dubQuery = e.target.value || "";
    state.dubPage = 1;
    renderDubGallery();
  });
  $("dubPagination")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".page-btn[data-dub-page]");
    if (!btn || btn.disabled) return;
    const n = Number(btn.dataset.dubPage);
    if (Number.isFinite(n) && n >= 1) {
      state.dubPage = Math.floor(n);
      renderDubGallery();
    }
  });
  $("dubJobList")?.addEventListener("click", async (e) => {
    const openBtn = e.target.closest(".btn-dub-open");
    if (openBtn) {
      const job = state.dubJobs.find((x) => x.dub_id === openBtn.dataset.did);
      if (job) {
        switchDubSubtab("studio");
        openDubbingProjectInEditor(job, { forceReloadLines: true });
      }
      return;
    }
    const delBtn = e.target.closest(".btn-dub-del");
    if (delBtn) {
      if (!window.confirm("确定删除这条视频配音项目？")) return;
      try {
        await fetchJson(`/api/dubbing/jobs/${encodeURIComponent(delBtn.dataset.did)}`, { method: "DELETE" });
        if (state.dubActiveId === delBtn.dataset.did) {
          state.dubActiveId = "";
          $("dubEditorWrap")?.classList.add("hidden");
        }
        showToast("已删除配音项目");
        await loadDubbingJobs();
      } catch (err) {
        showToast(err.message);
      }
    }
  });

  // 问题反馈板块交互
  $("selFeedbackJob")?.addEventListener("change", (e) => {
    state.feedbackSelectedJobId = e.target.value || "";
    state.feedbackPreviewTrack = "sub";
    renderFeedbackJobPreview();
  });
  $("feedbackJobPreview")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".fb-prev-track");
    if (!btn) return;
    state.feedbackPreviewTrack = btn.dataset.fbTrack || "sub";
    renderFeedbackJobPreview();
  });
  $("feedbackTagChips")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".fb-tag-btn");
    if (!btn) return;
    const tag = btn.dataset.tag || "";
    if (!tag) return;
    if (state.feedbackSelectedTags.has(tag)) {
      state.feedbackSelectedTags.delete(tag);
      btn.classList.remove("active");
    } else {
      state.feedbackSelectedTags.add(tag);
      btn.classList.add("active");
    }
  });
  $("feedbackForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const jid = $("selFeedbackJob")?.value || state.feedbackSelectedJobId;
    if (!jid) {
      showToast("请先选择一条要反馈的成片作品");
      return;
    }
    const tags = Array.from(state.feedbackSelectedTags);
    const desc = $("inpFeedbackDesc")?.value.trim() || "";
    const shots = $("inpFeedbackShots")?.value.trim() || "";
    if (!tags.length && !desc) {
      showToast("请至少勾选一个问题类型，或填写具体现象说明");
      return;
    }
    const btn = $("btnSubmitFeedback");
    btn.disabled = true;
    btn.textContent = "提交中...";
    try {
      await fetchJson("/api/remake/feedbacks", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          job_id: jid,
          issue_tags: tags,
          user_description: desc,
          affected_shots: shots,
        }),
      });
      state.feedbackSelectedTags.clear();
      document.querySelectorAll(".fb-tag-btn.active").forEach((b) => b.classList.remove("active"));
      if ($("inpFeedbackDesc")) $("inpFeedbackDesc").value = "";
      if ($("inpFeedbackShots")) $("inpFeedbackShots").value = "";
      showToast("已提交给「成片质检员」，正在自动排查...");
      await loadFeedbacks();
    } catch (err) {
      showToast(`提交失败：${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "提交给质检员排查";
    }
  });
  $("feedbackAutofixBar")?.addEventListener("click", async (e) => {
    const cleanBtn = e.target.closest("#btnCleanupStorage");
    if (cleanBtn && !cleanBtn.disabled) {
      cleanBtn.disabled = true;
      try {
        const preview = await fetchJson("/api/remake/maintenance/cleanup", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ retention_days: 7, dry_run: true }),
        });
        if (!preview.jobs_cleaned) {
          showToast("当前没有超过 7 天的历史中间切片需要清理");
          return;
        }
        if (
          !window.confirm(
            `检测到 ${preview.jobs_cleaned} 单已完成超 7 天的历史任务，共可释放 ${preview.mb_freed} MB 中间切片缓存（100% 保留最终双母版成片、原片与质检拼图）。\n\n确定立即释放空间？`
          )
        ) {
          return;
        }
        const doneRes = await fetchJson("/api/remake/maintenance/cleanup", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ retention_days: 7, dry_run: false }),
        });
        showToast(`已无损释放 ${doneRes.mb_freed} MB 历史中间切片空间！`);
      } catch (err) {
        showToast(`清理失败：${err.message}`);
      } finally {
        cleanBtn.disabled = false;
      }
      return;
    }
    const btn = e.target.closest("#btnRunAutofixNow");
    if (!btn || btn.disabled) return;
    if (!window.confirm("立即派发「自动修复运维员」批量修复全部待系统修复工单？测试全绿后将自动提交推送并在队列空闲时热重启 8767。")) {
      return;
    }
    btn.disabled = true;
    btn.textContent = "派发中...";
    try {
      const res = await fetchJson("/api/remake/autofix/run", { method: "POST" });
      showToast(res.started ? "已派发「自动修复运维员」，正在后台修复与测试..." : res.message || "当前暂无待修复工单");
      await loadFeedbacks();
    } catch (err) {
      showToast(`派发失败：${err.message}`);
      await loadFeedbacks();
    }
  });
  $("feedbackStatsBar")?.addEventListener("click", (e) => {
    const pill = e.target.closest(".fb-stat-pill");
    if (!pill) return;
    const kind = pill.dataset.fbKind || "all";
    const key = pill.dataset.fbKey || "";
    if (kind === "fix") {
      state.feedbackFilterCat = "";
      state.feedbackFilterFixState = key;
    } else if (kind === "cat") {
      state.feedbackFilterCat = key;
      state.feedbackFilterFixState = "";
    } else {
      state.feedbackFilterCat = "";
      state.feedbackFilterFixState = "";
    }
    if ($("selFeedbackCat")) $("selFeedbackCat").value = state.feedbackFilterCat;
    if ($("selFeedbackFixState")) $("selFeedbackFixState").value = state.feedbackFilterFixState;
    loadFeedbacks();
  });
  $("selFeedbackCat")?.addEventListener("change", (e) => {
    state.feedbackFilterCat = e.target.value || "";
    loadFeedbacks();
  });
  $("selFeedbackFixState")?.addEventListener("change", (e) => {
    state.feedbackFilterFixState = e.target.value || "";
    loadFeedbacks();
  });
  $("feedbackList")?.addEventListener("click", async (e) => {
    const detailBtn = e.target.closest(".btn-view-detail");
    if (detailBtn) {
      openJobDetailModal(detailBtn.dataset.jid);
      return;
    }
    const fixBtn = e.target.closest(".btn-fix-fb");
    if (fixBtn) {
      const fid = fixBtn.dataset.fid;
      const summary = window.prompt("请输入已修复的内容说明（将展示给管理员与反馈员工）：", "");
      if (summary === null) return;
      const cleanSummary = summary.trim();
      if (!cleanSummary) {
        showToast("请填写修复说明");
        return;
      }
      try {
        await fetchJson(`/api/remake/feedbacks/${encodeURIComponent(fid)}/fix`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ is_fixed: true, fix_summary: cleanSummary }),
        });
        showToast("已标记为系统已修复");
        await loadFeedbacks();
      } catch (err) {
        showToast(err.message);
      }
      return;
    }
    const unfixBtn = e.target.closest(".btn-unfix-fb");
    if (unfixBtn) {
      if (!window.confirm("确定取消该条反馈的「已修复」标记？")) return;
      try {
        await fetchJson(`/api/remake/feedbacks/${encodeURIComponent(unfixBtn.dataset.fid)}/fix`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ is_fixed: false }),
        });
        showToast("已恢复为待修复状态");
        await loadFeedbacks();
      } catch (err) {
        showToast(err.message);
      }
      return;
    }
    const retryBtn = e.target.closest(".btn-retry-fb");
    if (retryBtn) {
      try {
        await fetchJson(`/api/remake/feedbacks/${encodeURIComponent(retryBtn.dataset.fid)}/retry`, { method: "POST" });
        showToast("已重新派发给「成片质检员」排查");
        await loadFeedbacks();
      } catch (err) {
        showToast(err.message);
      }
      return;
    }
    const delBtn = e.target.closest(".btn-del-fb");
    if (delBtn) {
      if (!window.confirm("确定删除这条问题反馈记录？")) return;
      try {
        await fetchJson(`/api/remake/feedbacks/${encodeURIComponent(delBtn.dataset.fid)}`, { method: "DELETE" });
        showToast("已删除反馈记录");
        await loadFeedbacks();
      } catch (err) {
        showToast(err.message);
      }
    }
  });

  // 页面切回前台时立即同步最新任务状态与公共产品库
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.user) {
      loadJobs();
      loadProducts();
      loadFeedbacks();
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

async function init() {
  syncVersionBadge();
  bindEvents();
  let authRes = { authenticated: false, user: null, has_users: true, backendNeedsRestart: false };
  try {
    const [resp] = await Promise.all([
      fetch("/api/auth/me", { cache: "no-store" }),
      loadVersionInfo(),
      loadIntakeState(),
    ]);
    if (resp.status === 404) {
      authRes.backendNeedsRestart = true;
    } else if (resp.ok) {
      authRes = await resp.json();
    }
  } catch {
    // fallback to login gate
  }

  if (authRes && authRes.authenticated && authRes.user) {
    await enterAuthenticatedWorkspace(authRes.user);
  } else {
    showAuthGate(Boolean(authRes?.has_users));
    if (authRes?.backendNeedsRestart) {
      const banner = $("firstAdminBanner");
      banner.innerHTML =
        "检测到当前后端服务尚未重启，员工登录接口尚未生效。请重启 <code>uv run drama-studio serve --lan</code> 后刷新本页。";
      banner.classList.remove("hidden");
    }
  }

  setInterval(() => {
    if (!document.hidden && state.user) {
      loadJobs();
      if (state.view === "imageStudio" || state.imgStudioJobs.some((j) => j.status === "queued" || j.status === "generating")) {
        loadImageStudioJobs();
      }
      if (
        state.view === "dubbing" ||
        state.dubJobs.some((j) => j.status === "rendering" || j.script_status === "generating")
      ) {
        loadDubbingJobs();
      }
      if (state.view === "feedback" || state.feedbacks.some((f) => f.status === "queued_qa" || f.status === "investigating")) {
        loadFeedbacks();
      }
    }
  }, 4000);
  // 每 15 秒静默同步一次前端接单开关状态
  setInterval(() => {
    if (!document.hidden) {
      loadIntakeState();
    }
  }, 15000);
  // 每 60 秒静默检查一次前端是否发布了新版本
  setInterval(() => {
    if (!document.hidden) {
      loadVersionInfo();
    }
  }, 60000);
}

init();
