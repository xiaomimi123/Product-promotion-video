import { $, state } from "./state.js?v=1.27.1";
import { bindAuthAndNavEvents, enterAuthenticatedWorkspace, loadIntakeState, loadVersionInfo, showAuthGate, syncVersionBadge } from "./auth.js?v=1.27.1";
import { bindCreateEvents } from "./create.js?v=1.27.1";
import { bindDubbingEvents, loadDubbingJobs } from "./dubbing.js?v=1.27.1";
import { bindFeedbackEvents, loadFeedbacks } from "./feedback.js?v=1.27.1";
import { bindImageStudioEvents, loadImageStudioJobs } from "./image_studio.js?v=1.27.1";
import { bindProductsEvents } from "./products.js?v=1.27.1";
import { bindTasksAndDoneEvents, loadJobs } from "./tasks_done.js?v=1.27.1";

/**
 * 8767 爆款复刻工作台前端主入口（原生 ES Module，零打包构建）。
 */

async function init() {
  syncVersionBadge();
  bindAuthAndNavEvents();
  bindCreateEvents();
  bindTasksAndDoneEvents();
  bindImageStudioEvents();
  bindDubbingEvents();
  bindFeedbackEvents();
  bindProductsEvents();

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
  setInterval(() => {
    if (!document.hidden) {
      loadIntakeState();
    }
  }, 15000);
  setInterval(() => {
    if (!document.hidden) {
      loadVersionInfo();
    }
  }, 30000);
}

init();
