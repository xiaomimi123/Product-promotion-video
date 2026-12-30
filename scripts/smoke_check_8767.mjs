/**
 * 8767 爆款复刻工作台真浏览器冒烟验收脚本（由 `uv run --no-sync drama-studio smoke-web` 通过 ego-browser 调用）。
 *
 * 验收覆盖：
 * 1. 页面打开前通过 CDP `Page.addScriptToEvaluateOnNewDocument` 注入零盲区探针，捕获全生命周期：
 *    - window `error`（同步 ReferenceError / SyntaxError 及 <script>/<link>/<img> 资源加载 404）
 *    - `unhandledrejection`（异步 Promise 未捕获异常，如 `loadDubbingStatus is not defined`）
 *    - `console.error`
 *    - 所有 `window.fetch` 返回 `status >= 400` 或网络异常的请求
 * 2. 注入由 CLI 临时签发的短效会话 Cookie（完单即销毁），直达登录态工作区；
 * 3. 依次点击切换左侧全部业务板块（新建复刻 / 任务队列 / 成片库 / 产品生图双子页签 / 视频配音双子页签 / 产品库 / 问题反馈 / 员工管理）及更新日志弹窗；
 * 4. 完单自动调用 `task.finish({ keep: [] })` 关闭临时空间，不留任何多余标签页。
 */

import fs from "node:fs/promises";

const EARLY_PROBE_SCRIPT = `
(() => {
  const report = {
    pageErrors: [],
    unhandledRejections: [],
    consoleErrors: [],
    resourceErrors: [],
    badFetches: [],
  };
  window.__SMOKE_REPORT__ = report;

  window.addEventListener("error", (ev) => {
    if (ev && ev.target && ev.target !== window) {
      const tag = ev.target.tagName || "RESOURCE";
      const url = ev.target.src || ev.target.href || "";
      // 忽略空的 <video>/<img class="hidden"> 占位节点
      if (url && !url.endsWith("/remake") && !url.endsWith("/")) {
        report.resourceErrors.push(\`\${tag}: \${url}\`);
      }
      return;
    }
    const msg = ev?.error?.stack || ev?.message || String(ev);
    report.pageErrors.push(String(msg).slice(0, 500));
  }, true);

  window.addEventListener("unhandledrejection", (ev) => {
    const reason = ev?.reason?.stack || ev?.reason?.message || String(ev?.reason || "Unhandled rejection");
    report.unhandledRejections.push(String(reason).slice(0, 500));
  });

  const origConsoleError = console.error.bind(console);
  console.error = (...args) => {
    try {
      const txt = args.map((a) => (typeof a === "object" ? (a?.stack || JSON.stringify(a)) : String(a))).join(" ");
      report.consoleErrors.push(txt.slice(0, 500));
    } catch {
      report.consoleErrors.push("console.error invoked");
    }
    origConsoleError(...args);
  };

  const origFetch = window.fetch.bind(window);
  window.fetch = async (input, init) => {
    const reqUrl = typeof input === "string" ? input : (input?.url || String(input));
    const method = (init?.method || (typeof input === "object" && input?.method) || "GET").toUpperCase();
    try {
      const resp = await origFetch(input, init);
      if (resp.status >= 400) {
        let detail = "";
        try {
          detail = (await resp.clone().text()).slice(0, 200);
        } catch {}
        report.badFetches.push(\`\${method} \${reqUrl} -> \${resp.status} \${detail}\`);
      }
      return resp;
    } catch (err) {
      if (err?.name !== "AbortError") {
        report.badFetches.push(\`\${method} \${reqUrl} -> NETWORK_ERROR: \${err?.message || err}\`);
      }
      throw err;
    }
  };
})();
`;

export async function runWorkbenchSmokeCheck(specPath, { taskSpace }) {
  const rawSpec = await fs.readFile(specPath, "utf8");
  const spec = JSON.parse(rawSpec);
  const baseUrl = String(spec.base_url || "http://127.0.0.1:8767").replace(/\/+$/, "");
  const reportPath = spec.report_path;
  const cookieName = spec.session_cookie_name || "remake_session";
  const cookieToken = spec.session_token || "";
  const expectedVersion = spec.expected_version || "";

  const task = await taskSpace(`smoke-8767-${Date.now()}`);
  const visitedViews = [];
  try {
    const page = task.page("p1");
    await page.cdp("Network.enable");
    await page.cdp("Page.enable");
    await page.cdp("Page.addScriptToEvaluateOnNewDocument", { source: EARLY_PROBE_SCRIPT });

    if (cookieToken) {
      await page.cdp("Network.setCookie", {
        url: baseUrl,
        name: cookieName,
        value: cookieToken,
        path: "/",
        httpOnly: true,
        sameSite: "Lax",
      });
    }

    await page.goto(`${baseUrl}/`, { timeout: 20_000 });
    await page.waitForLoadState();

    // 若 CDP Network.setCookie 在空页面尚未落入同源上下文，通过同源响应或再次注入并 reload 一次
    if (cookieToken) {
      const authedNow = await page.evaluate(async () => {
        try {
          const r = await fetch("/api/auth/me", { cache: "no-store" });
          const d = await r.json();
          return Boolean(d && d.authenticated);
        } catch {
          return false;
        }
      });
      if (!authedNow) {
        await page.cdp("Network.setCookie", {
          url: `${baseUrl}/`,
          name: cookieName,
          value: cookieToken,
          path: "/",
          httpOnly: true,
          sameSite: "Lax",
        });
        await page.reload({ timeout: 20_000 });
        await page.waitForLoadState();
      }
      await page.waitForSelector("#appShell:not(.hidden)", { state: "visible", timeout: 10_000 });

      const viewsToCheck = [
        { view: "create", paneId: "viewCreate" },
        { view: "tasks", paneId: "viewTasks" },
        { view: "done", paneId: "viewDone" },
        {
          view: "imageStudio",
          paneId: "viewImageStudio",
          subtabs: ['.img-subtab[data-img-subtab="gallery"]', '.img-subtab[data-img-subtab="create"]'],
        },
        {
          view: "dubbing",
          paneId: "viewDubbing",
          subtabs: ['.dub-subtab[data-dub-subtab="gallery"]', '.dub-subtab[data-dub-subtab="studio"]'],
        },
        { view: "products", paneId: "viewProducts" },
        {
          view: "feedback",
          paneId: "viewFeedback",
          subtabs: ['.fb-subtab[data-fb-subtab="create"]', '.fb-subtab[data-fb-subtab="list"]'],
        },
      ];

      for (const item of viewsToCheck) {
        await page.click(`.nav-item[data-view="${item.view}"]`, { label: `Switch to ${item.view}` });
        await page.waitForFunction(
          (pid) => {
            const el = document.getElementById(pid);
            return Boolean(el && !el.classList.contains("hidden"));
          },
          item.paneId,
          { timeout: 5_000 },
        );
        if (Array.isArray(item.subtabs)) {
          for (const subSel of item.subtabs) {
            await page.click(subSel, { label: "Toggle subtab" });
          }
        }
        visitedViews.push(item.view);
      }

      // 若当前账号为管理员，顺带检验员工管理页
      const hasUsersNav = await page.evaluate(() => {
        const btn = document.getElementById("navUsersBtn");
        return Boolean(btn && !btn.classList.contains("hidden"));
      });
      if (hasUsersNav) {
        await page.click('#navUsersBtn', { label: "Switch to users view" });
        await page.waitForFunction(
          () => {
            const el = document.getElementById("viewUsers");
            return Boolean(el && !el.classList.contains("hidden"));
          },
          undefined,
          { timeout: 5_000 },
        );
        visitedViews.push("users");
      }

      // 检验更新日志弹窗开关
      await page.click("#btnShowChangelog", { label: "Open changelog modal" });
      await page.waitForSelector("#changelogModal:not(.hidden)", { state: "visible", timeout: 5_000 });
      await page.click("#btnCloseChangelog", { label: "Close changelog modal" });
    } else {
      await page.waitForSelector("#authGate:not(.hidden)", { state: "visible", timeout: 10_000 });
      visitedViews.push("authGate");
    }

    await page.waitForTimeout(600);

    const pageSummary = await page.evaluate(() => ({
      versionText: (document.getElementById("frontendVersionText")?.textContent || "").trim(),
      authVersionText: (document.getElementById("authVersionLabel")?.textContent || "").trim(),
      smoke: window.__SMOKE_REPORT__ || {
        pageErrors: ["__SMOKE_REPORT__ missing"],
        unhandledRejections: [],
        consoleErrors: [],
        resourceErrors: [],
        badFetches: [],
      },
    }));

    const smoke = pageSummary.smoke;
    const versionMismatch =
      expectedVersion &&
      !pageSummary.versionText.includes(expectedVersion) &&
      !pageSummary.authVersionText.includes(expectedVersion)
        ? [`页面显示版本号 (${pageSummary.versionText}) 与期望版本 (${expectedVersion}) 不一致`]
        : [];

    const totalErrors =
      smoke.pageErrors.length +
      smoke.unhandledRejections.length +
      smoke.consoleErrors.length +
      smoke.resourceErrors.length +
      smoke.badFetches.length +
      versionMismatch.length;

    const finalReport = {
      ok: totalErrors === 0,
      base_url: baseUrl,
      expected_version: expectedVersion,
      rendered_version: pageSummary.versionText,
      visited_views: visitedViews,
      version_mismatch: versionMismatch,
      ...smoke,
    };

    await fs.writeFile(reportPath, JSON.stringify(finalReport, null, 2), "utf8");
    return finalReport;
  } catch (err) {
    let diag = {};
    try {
      const page = task.page("p1");
      diag = await page.evaluate(() => ({
        url: location.href,
        authHidden: document.getElementById("authGate")?.classList.contains("hidden"),
        shellHidden: document.getElementById("appShell")?.classList.contains("hidden"),
        smoke: window.__SMOKE_REPORT__ || null,
      }));
    } catch {}
    const errReport = {
      ok: false,
      base_url: baseUrl,
      visited_views: visitedViews,
      pageErrors: [`Smoke navigation/assertion failed: ${err?.message || err} | diag=${JSON.stringify(diag)}`],
      unhandledRejections: diag?.smoke?.unhandledRejections || [],
      consoleErrors: diag?.smoke?.consoleErrors || [],
      resourceErrors: diag?.smoke?.resourceErrors || [],
      badFetches: diag?.smoke?.badFetches || [],
      version_mismatch: [],
    };
    await fs.writeFile(reportPath, JSON.stringify(errReport, null, 2), "utf8");
    return errReport;
  } finally {
    try {
      await task.finish({ keep: [] });
    } catch {
      // ignore cleanup error
    }
  }
}
