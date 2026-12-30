/**
 * 全局响应式状态树、版本号单源与通用 DOM/网络工具函数（无上层业务依赖）。
 */

export const FRONTEND_VERSION = "1.29.0";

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

function loadSavedLibProdPageSize() {
  try {
    const raw = Number(localStorage.getItem("remake_lib_prod_page_size") || "16");
    if ([16, 32, 48].includes(raw)) return raw;
  } catch {
    // ignore storage error
  }
  return 16;
}

function loadSavedFeedbackPageSize() {
  try {
    const raw = Number(localStorage.getItem("remake_feedback_page_size") || "8");
    if ([8, 16, 32].includes(raw)) return raw;
  } catch {
    // ignore storage error
  }
  return 8;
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
  productAction: "swap_product", // swap_product | keep_ref_product | transforming_swap
  mode: "swap",
  audioMode: "auto",
  createProdExpanded: false,
  createAudioExpanded: false,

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
  libProdPage: 1,
  libProdPageSize: loadSavedLibProdPageSize(),
  editingProductId: null,
  modalImageFile: null,
  modalImageUrl: "",
  modalSfxFile: null,
  modalSfxUrl: "",
  modalSfxRemoved: false,
  modalHasExistingSfx: false,

  // 产品生图工坊状态
  imgStudioMode: "suite", // suite | zh_to_en
  imgStudioSubtab: "create", // create | gallery
  imgStudioJobs: [],
  imgStudioStatus: null,
  imgStudioFile: null,
  imgStudioFileUrl: "",
  imgStudioExtraFiles: [],
  imgStudioExtraUrls: [],
  imgZhFiles: [], // [{ file, url, width, height, aspect, isTall }]
  imgStudioCats: new Set(["main", "intro", "dimensions", "scenarios", "sku"]),
  imgCustomCatsOpen: false,
  imgAdvOpen: false,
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
  dubDismissedAutoOpen: false,
  dubActiveTrack: "src", // src | out
  dubDraftLines: [],
  dubDirty: false,
  dubImportExpanded: false,
  dubLineAdvOpen: false,
  dubMixExpanded: false,
  dubAutoSaveTimer: null,
  dubPreviewAudio: null,
  dubOwnerFilter: "",
  dubStatusFilter: "",
  dubQuery: "",
  dubPage: 1,
  dubPageSize: 6,

  // 问题反馈与 AI 质检状态
  feedbackSubtab: "list", // list | create
  feedbacks: [],
  feedbackStats: null,
  autofixStatus: null,
  feedbackSelectedJobId: "",
  feedbackPreviewTrack: "sub",
  feedbackSelectedTags: new Set(),
  feedbackFilterCat: "",
  feedbackFilterFixState: "", // "" | "active_qa" | "pending_fix" | "fixed"
  feedbackQuery: "",
  feedbackPage: 1,
  feedbackPageSize: loadSavedFeedbackPageSize(),
  feedbackExpandedIds: new Set(),
};

export { state };

export const $ = (id) => document.getElementById(id);

let _onAuthExpired = null;
export function setAuthExpiredHandler(fn) {
  _onAuthExpired = fn;
}

let toastTimer = null;
export function showToast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 2600);
}

export function escapeHtml(s) {
  return String(s || "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

export function formatTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

const _apiEtagCache = new Map();

export function clearApiEtagCache() {
  _apiEtagCache.clear();
}

export async function fetchJson(url, opts = {}) {
  const resp = await fetch(url, opts);
  const data = await resp.json().catch(() => ({}));
  if (resp.status === 401 && !url.startsWith("/api/auth/login") && !url.startsWith("/api/auth/register")) {
    if (typeof _onAuthExpired === "function") _onAuthExpired();
  }
  if (!resp.ok) throw new Error(data.detail || `请求失败 (${resp.status})`);
  return data;
}

export async function fetchJsonCached(url) {
  const cached = _apiEtagCache.get(url);
  const headers = {};
  if (cached?.etag) {
    headers["If-None-Match"] = cached.etag;
  }
  const resp = await fetch(url, { headers, cache: "no-store" });
  if (resp.status === 304 && cached) {
    return { notModified: true, data: cached.data };
  }
  const data = await resp.json().catch(() => ({}));
  if (resp.status === 401) {
    if (typeof _onAuthExpired === "function") _onAuthExpired();
  }
  if (!resp.ok) throw new Error(data.detail || `请求失败 (${resp.status})`);
  const etag = resp.headers.get("ETag") || "";
  if (etag) {
    _apiEtagCache.set(url, { etag, data });
  }
  return { notModified: false, data };
}

export function debounce(fn, waitMs = 80) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), waitMs);
  };
}

const _warmedVideos = [];
const _posterProbeCache = new Map(); // posterUrl -> "ok" | "fail"

function _fallbackVideoToFirstFrame(videoEl) {
  if (!videoEl || videoEl.tagName !== "VIDEO") return;
  videoEl.removeAttribute("poster");
  videoEl.dataset.posterFailed = "1";
  if (videoEl.preload === "none") {
    videoEl.preload = "metadata";
  }
  const curSrc = videoEl.getAttribute("src") || "";
  if (curSrc && !curSrc.includes("#t=")) {
    videoEl.setAttribute("src", `${curSrc}#t=0.05`);
  }
  if (videoEl.readyState === 0) {
    try {
      videoEl.load();
    } catch {
      // ignore
    }
  }
}

export function attachSafeVideoPoster(videoEl, posterUrl) {
  if (!videoEl || videoEl.tagName !== "VIDEO") return;
  if (!posterUrl) {
    _fallbackVideoToFirstFrame(videoEl);
    return;
  }
  videoEl.dataset.targetPoster = posterUrl;
  const cached = _posterProbeCache.get(posterUrl);
  if (cached === "ok") {
    delete videoEl.dataset.posterFailed;
    videoEl.poster = posterUrl;
    return;
  }
  if (cached === "fail") {
    _fallbackVideoToFirstFrame(videoEl);
    return;
  }
  const probe = new Image();
  probe.onload = () => {
    _posterProbeCache.set(posterUrl, "ok");
    if (videoEl.dataset.targetPoster === posterUrl) {
      delete videoEl.dataset.posterFailed;
      videoEl.poster = posterUrl;
    }
  };
  probe.onerror = () => {
    _posterProbeCache.set(posterUrl, "fail");
    if (videoEl.dataset.targetPoster === posterUrl) {
      _fallbackVideoToFirstFrame(videoEl);
    }
  };
  probe.src = posterUrl;
}

export function warmVideoOnIntent(videoEl) {
  if (!videoEl || videoEl.tagName !== "VIDEO") return;
  if (!videoEl.getAttribute("src")) return;
  if (videoEl.preload === "auto" || videoEl.readyState >= 2) return;
  videoEl.preload = "auto";
  if (videoEl.readyState === 0 && videoEl.dataset.posterFailed === "1") {
    try {
      videoEl.load();
    } catch {
      // ignore
    }
  }
  const existingIdx = _warmedVideos.indexOf(videoEl);
  if (existingIdx >= 0) {
    _warmedVideos.splice(existingIdx, 1);
  }
  _warmedVideos.push(videoEl);
  // 最多同时保持 3 路悬停预缓冲，绝不挤占 HTTP/1.1 的 6 并发连接上限
  while (_warmedVideos.length > 3) {
    const oldest = _warmedVideos.shift();
    if (oldest && oldest !== videoEl && oldest.paused && oldest.currentTime === 0 && oldest.dataset.posterFailed !== "1") {
      oldest.preload = "none";
    }
  }
}

export function isAdmin() {
  return Boolean(state.user && state.user.role === "admin");
}

export function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

export function buildPageNumbers(current, total) {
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
