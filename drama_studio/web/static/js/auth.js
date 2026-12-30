import { $, FRONTEND_VERSION, clearApiEtagCache, escapeHtml, fetchJson, formatTime, isAdmin, setAuthExpiredHandler, showToast, state } from "./state.js?v=1.29.0";
import { clearTempProduct, clearVideoFile, renderCreateProducts } from "./create.js?v=1.29.0";
import { loadDubbingJobs, renderDubLinkedPendingBar, renderDubRemakeJobOptions, syncDubSubtabUI } from "./dubbing.js?v=1.29.0";
import { loadFeedbacks, renderFeedbackJobOptions, syncFeedbackSubtabUI } from "./feedback.js?v=1.29.0";
import { clearImgStudioExtraFiles, clearImgZhFiles, closeImgCompareModal, loadImageStudioJobs, renderImageStudioProductOptions, syncImgStudioModeUI, syncImgStudioOwnerControls, syncImgStudioSubtabUI } from "./image_studio.js?v=1.29.0";
import { closeProductModal, loadProducts, renderProductLibrary } from "./products.js?v=1.29.0";
import { closeJobDetailModal, loadJobs, releaseCardMedia, renderDoneGrid, renderTasksAndDone, syncDoneOwnerOptions } from "./tasks_done.js?v=1.29.0";

/**
 * 页面导航切换、员工登录/注册门禁、管理员人员管理、接单开关、算力探活与版本更新日志。
 */

export function setAuthTab(tab) {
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

export function showAuthGate(hasUsers = true) {
  state.hasUsers = hasUsers;
  $("appShell").classList.add("hidden");
  $("authGate").classList.remove("hidden");
  $("firstAdminBanner").classList.toggle("hidden", hasUsers);
  setAuthTab(hasUsers ? "login" : "register");
}

export function showWorkspace() {
  $("authGate").classList.add("hidden");
  $("appShell").classList.remove("hidden");
  syncUserDisplay();
}

export function clearWorkspaceMedia() {
  clearApiEtagCache();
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
  state.feedbackSubtab = "list";
  state.feedbacks = [];
  state.feedbackStats = null;
  state.autofixStatus = null;
  state.feedbackSelectedJobId = "";
  state.feedbackSelectedTags = new Set();
  state.feedbackFilterCat = "";
  state.feedbackFilterFixState = "";
  state.feedbackQuery = "";
  state.feedbackPage = 1;
  state.feedbackExpandedIds = new Set();
  state.imgStudioJobs = [];
  state.imgStudioSubtab = "create";
  clearImgStudioExtraFiles();
  clearImgZhFiles();
  closeImgCompareModal();
  state.imgStudioScope = "all";
  state.imgStudioOwnerFilter = "";
  state.imgStudioStatusFilter = "";
  state.imgStudioLangFilter = "";
  state.imgStudioQuery = "";
  state.imgStudioPage = 1;
  state.dubJobs = [];
  state.dubActiveId = "";
  state.dubDismissedAutoOpen = false;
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

export function handleAuthExpired() {
  if (!state.user) return;
  state.user = null;
  clearWorkspaceMedia();
  showAuthGate(true);
  showToast("登录状态已失效，请重新登录");
}

export function switchView(view, opts = {}) {
  if (view === "users" && !isAdmin()) {
    view = "create";
  }
  if (view === "dubbing" && !opts.preserveDubDismiss) {
    state.dubDismissedAutoOpen = false;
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
    $("dubJobList")
      ?.querySelectorAll("video")
      .forEach((v) => {
        if (!v.paused) v.pause();
      });
  }
  if (prevView === "feedback" && view !== "feedback") {
    $("feedbackJobPreview")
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
    syncImgStudioModeUI();
    renderImageStudioProductOptions();
    if (isAdmin() && !state.users.length) {
      loadUsers();
    }
    loadImageStudioJobs();
  }
  if (view === "dubbing" && state.user) {
    syncDubSubtabUI();
    renderDubRemakeJobOptions();
    renderDubLinkedPendingBar();
    if (isAdmin() && !state.users.length) {
      loadUsers();
    }
    loadDubbingJobs();
  }
  if ((view === "create" || view === "products") && state.user) {
    loadProducts();
  }
  if (view === "feedback" && state.user) {
    syncFeedbackSubtabUI();
    renderFeedbackJobOptions();
    loadFeedbacks();
  }
  if (view === "users" && isAdmin()) {
    loadUsers();
  }
}

export function syncUserDisplay() {
  const user = state.user;
  const admin = isAdmin();
  const displayName = user ? user.display_name || user.username : "";
  $("sidebarUserText").textContent = user ? displayName : "未登录";
  const avatarEl = $("sidebarUserAvatar");
  if (avatarEl) {
    const firstChar = (displayName || "用").trim().slice(0, 1).toUpperCase();
    avatarEl.textContent = firstChar || "用";
    avatarEl.classList.toggle("admin", Boolean(user && admin));
  }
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
  $("selFeedbackCat")?.classList.toggle("hidden", !admin);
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

export function syncIntakeUI() {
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

export async function loadIntakeState() {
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

export async function loadVersionInfo(force = false) {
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

export function syncVersionBadge() {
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
  const pushBar = $("liveUpdatePushBar");
  const pushTxt = $("liveUpdatePushText");
  if (pushBar) {
    pushBar.classList.toggle("hidden", !hasNewer);
    if (hasNewer && pushTxt) {
      const latestRel = Array.isArray(state.versionInfo?.releases) ? state.versionInfo.releases[0] : null;
      const summary = latestRel?.title ? `：${latestRel.title}` : "";
      pushTxt.textContent = `工作台已更新至 v${serverVer}${summary}`;
    }
  }
}

export async function openChangelogModal() {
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

export function closeChangelogModal() {
  $("changelogModal").classList.add("hidden");
}

/* ==================== 板块 4：员工管理（管理员） ==================== */
export function renderUsersList() {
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

export async function loadUsers() {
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

export async function loadInfo() {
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

export async function enterAuthenticatedWorkspace(user) {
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

export async function probeH3(notify = false) {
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

export function openGuideModal() {
  $("guideModal")?.classList.remove("hidden");
}

export function closeGuideModal() {
  $("guideModal")?.classList.add("hidden");
}

export function bindAuthAndNavEvents() {
  setAuthExpiredHandler(handleAuthExpired);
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

  // 页面切回前台时立即同步最新任务状态、前端版本推送与公共产品库
  $("btnPushBarChangelog")?.addEventListener("click", () => openChangelogModal());
  $("btnPushBarReload")?.addEventListener("click", () => window.location.reload());
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      loadVersionInfo();
    }
    if (!document.hidden && state.user) {
      loadJobs();
      loadProducts();
      loadFeedbacks();
      if (
        state.view === "dubbing" ||
        state.dubJobs.some((j) => j.status === "rendering" || j.script_status === "generating")
      ) {
        loadDubbingJobs();
      }
      if (
        state.view === "imageStudio" ||
        state.imgStudioJobs.some((j) => j.status === "queued" || j.status === "generating")
      ) {
        loadImageStudioJobs();
      }
    }
  });
}
