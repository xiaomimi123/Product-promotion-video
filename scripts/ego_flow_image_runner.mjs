/**
 * Ego Lite 自动化操作 Google Flow (https://flow.google.com/) 批量生成电商产品套图脚本。
 *
 * 调用方式（由 Python 后台通过临时入口 .mjs 注入 specPath）：
 *   import { runFlowImageBatch } from "file:///.../scripts/ego_flow_image_runner.mjs";
 *   await runFlowImageBatch("C:/.../flow_run_spec.json", { taskSpace, listTaskSpaces });
 *
 * 严格遵循 ego-browser v2.2.1 API：
 * - 单一 TaskSpace + 单标签页 p1 复用，完单 finish({ keep: [] }) 零窗口遗留；
 * - 遇到登录过期或人机验证立刻写回 needs_login 并 handOff()，绝不尝试绕过验证码；
 * - 每张图完成后实时落盘 flow_progress.json，前端可逐张即时看到高清预览。
 */

import fs from "node:fs/promises";
import path from "node:path";

const FLOW_HOME_URL = "https://flow.google.com/";

async function writeProgress(progressPath, data) {
  const tmp = `${progressPath}.tmp`;
  await fs.writeFile(tmp, JSON.stringify({ ...data, updated_at: new Date().toISOString() }, null, 2), "utf8");
  await fs.rename(tmp, progressPath);
}

async function normalizeDownloadedImagePath(filePath) {
  const fh = await fs.open(filePath, "r");
  const buf = Buffer.alloc(12);
  let bytesRead = 0;
  try {
    const res = await fh.read(buf, 0, 12, 0);
    bytesRead = res.bytesRead;
  } finally {
    await fh.close();
  }
  let realExt = "";
  if (bytesRead >= 3 && buf[0] === 0xff && buf[1] === 0xd8 && buf[2] === 0xff) {
    realExt = ".jpg";
  } else if (bytesRead >= 8 && buf[0] === 0x89 && buf[1] === 0x50 && buf[2] === 0x4e && buf[3] === 0x47) {
    realExt = ".png";
  } else if (
    bytesRead >= 12 &&
    buf.toString("ascii", 0, 4) === "RIFF" &&
    buf.toString("ascii", 8, 12) === "WEBP"
  ) {
    realExt = ".webp";
  }
  if (!realExt) return filePath;
  const parsed = path.parse(filePath);
  if (parsed.ext.toLowerCase() === realExt) return filePath;
  const nextPath = path.join(parsed.dir, `${parsed.name}${realExt}`);
  try {
    await fs.unlink(nextPath);
  } catch {
    // ignore if target does not exist
  }
  await fs.rename(filePath, nextPath);
  return nextPath;
}

async function detectAuthOrCaptcha(page) {
  const url = await page.url();
  if (/accounts\.google\.com/i.test(url)) {
    return { blocked: true, reason: "Google 账号未登录或登录态已过期，请在 Ego Lite 中完成登录后重试。" };
  }
  const check = await page.evaluate(() => {
    const txt = (document.body?.innerText || "").slice(0, 3000);
    // 仅检测真实可见的人机挑战弹窗（排除 Google Flow 页面自带的隐藏式 reCAPTCHA v3 后台 iframe）
    const visibleChallenge = [...document.querySelectorAll('iframe[src*="bframe"], iframe[src*="challenge"]')].some(
      (fr) => {
        const r = fr.getBoundingClientRect();
        const cs = getComputedStyle(fr);
        return r.width >= 160 && r.height >= 160 && cs.visibility !== "hidden" && cs.display !== "none" && cs.opacity !== "0";
      },
    );
    const hasCaptcha =
      visibleChallenge ||
      /verify you are human|unusual traffic|人机身份验证|异常流量/i.test(txt);
    const needsSignIn =
      Boolean(document.querySelector('a[href*="accounts.google.com/ServiceLogin"]')) &&
      !document.querySelector('[aria-label*="Google 账号"], [aria-label*="Google Account"]');
    return { hasCaptcha, needsSignIn };
  });
  if (check.hasCaptcha) {
    return { blocked: true, reason: "Google Flow 触发人机验证，请在 Ego Lite 浏览器中手动完成验证后重试。" };
  }
  if (check.needsSignIn) {
    return { blocked: true, reason: "Google Flow 需要登录 Google 账号，请在 Ego Lite 中登录后重试。" };
  }
  return { blocked: false, reason: "" };
}

async function openOrCreateFlowProject(page, preferredProjectUrl = "") {
  if (preferredProjectUrl && /flow\.google\.com\/project\/[a-z0-9-]+/i.test(preferredProjectUrl)) {
    const cleanUrl = preferredProjectUrl.replace(/\/chat\/.*$/i, "");
    await page.goto(cleanUrl, { timeout: 35_000 });
    await page.waitForTimeout(2500);
    const auth = await detectAuthOrCaptcha(page);
    if (auth.blocked) return { ok: false, authBlocked: true, reason: auth.reason };
    const cur = await page.url();
    if (/flow\.google\.com\/project\/[a-z0-9-]+/i.test(cur)) {
      if (/\/chat\//i.test(cur)) {
        await page.goto(cur.replace(/\/chat\/.*$/i, ""), { timeout: 30_000 });
        await page.waitForTimeout(2000);
      }
      return { ok: true, projectUrl: (await page.url()).replace(/\/chat\/.*$/i, "") };
    }
  }
  return await createFreshFlowProject(page);
}

async function createFreshFlowProject(page) {
  await page.goto(FLOW_HOME_URL, { timeout: 35_000 });
  try {
    await page.waitForSelector('[role="tablist"], [role="tabpanel"], a[href*="/project/"]', { state: "visible", timeout: 15_000 });
  } catch {
    await page.waitForTimeout(3000);
  }
  await page.waitForTimeout(800);
  const auth = await detectAuthOrCaptcha(page);
  if (auth.blocked) return { ok: false, authBlocked: true, reason: auth.reason };

  // 确保切到「项目 / Projects」标签页（首页有时默认停在「快速流程」）
  const projTabSel = await page.evaluate(() => {
    const tabs = [...document.querySelectorAll('[role="tab"]')];
    const t = tabs.find((x) => /项目|projects/i.test(x.innerText || ""));
    if (t && t.getAttribute("aria-selected") !== "true") {
      t.setAttribute("data-ego-proj-tab", "1");
      return '[data-ego-proj-tab="1"]';
    }
    return "";
  });
  if (projTabSel) {
    await page.click(projTabSel, { label: "switch to Projects tab" });
    await page.waitForTimeout(800);
  }

  // 用受信任点击触发「新建项目」按钮（首页项目网格首颗无标签按钮或带新建标签按钮）
  const beforeUrl = await page.url();
  const newBtnSel = await page.evaluate(() => {
    const panels = [...document.querySelectorAll('[role="tabpanel"]')];
    for (const panel of panels) {
      const btns = [...panel.querySelectorAll("button")];
      const labeled = btns.find((b) => {
        const aria = (b.getAttribute("aria-label") || "").toLowerCase();
        const txt = (b.innerText || "").trim().toLowerCase();
        return (
          aria.includes("new project") ||
          aria.includes("新建项目") ||
          aria.includes("创建项目") ||
          txt === "add" ||
          txt.includes("新建项目") ||
          txt.includes("new project")
        );
      });
      const target = labeled || btns.find((b) => !(b.getAttribute("aria-label") || "").trim());
      if (target) {
        target.setAttribute("data-ego-new-proj", "1");
        return 'button[data-ego-new-proj="1"]';
      }
    }
    return "";
  });

  if (newBtnSel) {
    await page.click(newBtnSel, { label: "create new Flow project" });
    try {
      await page.waitForFunction(
        (prev) => location.href !== prev && /\/project\/[a-z0-9-]+/i.test(location.href),
        beforeUrl,
        { timeout: 20_000 },
      );
      // 等待 Flow 路由稳定（新建项目约 1 秒后会自动跳转 /project/<uuid>/chat/new）
      await page.waitForTimeout(2500);
      const rawUrl = await page.url();
      const cleanProjectUrl = rawUrl.replace(/\/chat\/.*$/i, "");
      if (cleanProjectUrl !== rawUrl) {
        await page.goto(cleanProjectUrl, { timeout: 30_000 });
        await page.waitForTimeout(2000);
      }
      return { ok: true, projectUrl: await page.url() };
    } catch {
      // fall through to check existing project
    }
  }

  // 兜底：若主页找不到新建按钮，退而复用列表里第一个已有项目
  const fallbackHref = await page.evaluate(() => {
    const a = document.querySelector('a[href*="/project/"]');
    return a ? a.href : "";
  });
  if (fallbackHref) {
    const cleanFallback = fallbackHref.replace(/\/chat\/.*$/i, "");
    await page.goto(cleanFallback, { timeout: 30_000 });
    await page.waitForTimeout(2500);
    return { ok: true, projectUrl: await page.url() };
  }
  return { ok: false, authBlocked: false, reason: `未能在 Google Flow 首页创建或打开项目页面（当前 URL: ${await page.url()}）` };
}

async function isSettingsTriggerVisible(page) {
  return await page.evaluate(() => {
    const b = document.querySelector('button[aria-label="设置触发器"], button[aria-label*="Settings trigger"]');
    if (!b || b.disabled || b.closest("[inert]")) return false;
    const r = b.getBoundingClientRect();
    const cs = getComputedStyle(b);
    return r.width > 10 && r.height > 10 && cs.visibility !== "hidden" && cs.display !== "none" && cs.pointerEvents !== "none" && Number(cs.opacity || "1") > 0.1;
  });
}

async function ensureDirectImageMode(page) {
  // 只有当「设置触发器」真实可见且非 inert 时，才算已进入 /image 直接生图模式（默认模式下该按钮隐藏在 DOM 中处于 inert 状态！）
  if (await isSettingsTriggerVisible(page)) return true;

  // 聚焦提示框并输入 "/" 唤起直接生成菜单
  const boxSelector = 'div[role="textbox"], [contenteditable="true"][role="textbox"]';
  await page.waitForSelector(boxSelector, { state: "visible", timeout: 15_000 });
  await page.click(boxSelector, { label: "focus Flow prompt box" });
  await page.waitForTimeout(250);
  await page.keyboard.type("/");
  await page.waitForTimeout(700);

  // 用受信任点击选择 /image 选项（避免 evaluate().click() 残留 Radix 弹层 inert 锁）
  const imgOptSel = await page.evaluate(() => {
    const opts = [...document.querySelectorAll('[role="option"], [role="menuitem"]')];
    const target = opts.find((el) => /\/image\b|直接生成图片/i.test(el.innerText || ""));
    if (!target) return "";
    target.setAttribute("data-ego-cmd-image", "1");
    return '[data-ego-cmd-image="1"]';
  });
  if (imgOptSel) {
    await page.click(imgOptSel, { label: "select /image direct mode" });
  } else {
    await page.keyboard.press("Enter");
  }
  await page.waitForTimeout(700);

  return await isSettingsTriggerVisible(page);
}

async function configureImageSettings(page, { aspectRatio = "1:1", resolution = "2K", thinking = "中", count = 1 }) {
  const triggerSel = 'loc=css:button[aria-label="设置触发器"]';
  const triggerExists = await page.evaluate(() => Boolean(document.querySelector('button[aria-label="设置触发器"]')));
  await page.click(triggerExists ? triggerSel : 'loc=css:button[aria-label*="Settings trigger"]', {
    label: "open Flow image settings",
  });
  await page.waitForTimeout(600);

  // 1. 宽高比
  const ratioNorm = String(aspectRatio || "1:1").trim();
  const needRatioChange = await page.evaluate((want) => {
    const btn = document.querySelector('button[aria-label^="宽高比"], button[aria-label^="Aspect ratio"]');
    if (!btn) return false;
    return !(btn.innerText || "").includes(want);
  }, ratioNorm);

  if (needRatioChange) {
    await page.click('button[aria-label^="宽高比"], button[aria-label^="Aspect ratio"]', {
      label: "open aspect ratio menu",
    });
    await page.waitForTimeout(500);
    const ratioClicked = await page.evaluate((want) => {
      const items = [...document.querySelectorAll('[role="menuitemradio"], [role="option"], button')];
      const match = items.find((el) => {
        const txt = (el.innerText || "").trim();
        const aria = (el.getAttribute("aria-label") || "").trim();
        return txt.startsWith(want) || aria.startsWith(want);
      });
      if (match) {
        match.click();
        return true;
      }
      return false;
    }, ratioNorm);
    await page.waitForTimeout(400);
    if (!ratioClicked) {
      await page.keyboard.press("Escape");
      await page.waitForTimeout(300);
    }
  }

  // 2. 分辨率 (1K / 2K)、思考等级 (低/中/高)、输出数量 (x1..x4)
  const countLabel = `x${Math.max(1, Math.min(4, Number(count) || 1))}`;
  const resLabel = String(resolution || "2K").toUpperCase() === "1K" ? "1K" : "2K";
  const thinkMap = { low: "低", medium: "中", high: "高", 低: "低", 中: "中", 高: "高" };
  const thinkLabel = thinkMap[String(thinking || "中").toLowerCase()] || thinkMap[thinking] || "中";

  await page.evaluate(
    ({ resLabel, thinkLabel, countLabel }) => {
      const clickRadio = (names) => {
        const radios = [...document.querySelectorAll('[role="radio"]')];
        const target = radios.find((r) => {
          const t = (r.innerText || "").trim();
          const a = (r.getAttribute("aria-label") || "").trim();
          return names.includes(t) || names.includes(a);
        });
        if (target && target.getAttribute("aria-checked") !== "true") {
          target.click();
        }
      };
      clickRadio([resLabel]);
      clickRadio([thinkLabel, thinkLabel === "中" ? "Medium" : thinkLabel === "高" ? "High" : "Low"]);
      clickRadio([countLabel]);
    },
    { resLabel, thinkLabel, countLabel },
  );
  await page.waitForTimeout(350);

  // 关闭设置浮层
  await page.keyboard.press("Escape");
  await page.waitForTimeout(350);
}

async function attachReferenceImage(page, absImagePath, { isFirstUpload = true, uploadedFilename = "" }) {
  const addSel = 'button[aria-label="在提示框中添加素材"], button[aria-label*="Add media"], button[aria-label*="Add asset"]';
  await page.click(addSel, { label: "open media attachment dialog" });
  await page.waitForTimeout(700);

  let alreadyUploadedInList = false;
  if (!isFirstUpload) {
    // 复用同项目里已经上传过的产品参考图（切到「上传的内容」标签并精确匹配文件名）
    const switched = await page.evaluate(() => {
      const tabs = [...document.querySelectorAll('[role="tab"]')];
      const upTab = tabs.find((t) => /上传的内容|uploads/i.test(t.innerText || ""));
      if (upTab) {
        upTab.click();
        return true;
      }
      return false;
    });
    if (switched) {
      await page.waitForTimeout(900);
      alreadyUploadedInList = await page.evaluate((fname) => {
        const opts = [...document.querySelectorAll('[role="listbox"] [role="option"]')];
        if (!opts.length) return false;
        const exact = fname
          ? opts.find((o) => (o.innerText || "").includes(fname) || (o.getAttribute("aria-label") || "").includes(fname))
          : null;
        if (!exact) return false;
        exact.click();
        return true;
      }, uploadedFilename);
    }
  }

  if (!alreadyUploadedInList) {
    // 首次上传：用受信任点击触发「上传媒体」原生 FileChooser
    const chooserPromise = page.waitForFileChooser({ timeout: 12_000 });
    const uploadSel = await page.evaluate(() => {
      const btns = [...document.querySelectorAll("button")];
      const target = btns.find((b) =>
        /上传媒体|upload media/i.test((b.innerText || "") + " " + (b.getAttribute("aria-label") || "")),
      );
      if (!target) return "";
      target.setAttribute("data-ego-upload-btn", "1");
      return 'button[data-ego-upload-btn="1"]';
    });
    if (!uploadSel) {
      await page.keyboard.press("Escape");
      throw new Error("未找到 Google Flow 的「上传媒体」按钮");
    }
    await page.click(uploadSel, { label: "click upload media button" });
    const chooser = await chooserPromise;
    await chooser.setFiles([absImagePath]);

    // 关键：等待上传完成（弹窗自动关闭，或列表里不再出现「正在上传」/进度条）
    await page.waitForTimeout(1500);
    await page.waitForFunction(
      () => {
        const lb = document.querySelector('[role="listbox"]');
        if (!lb) return true; // 弹窗已自动关闭并附着
        const opts = [...lb.querySelectorAll('[role="option"]')];
        if (!opts.length) return false;
        const uploading = opts.some((o) => {
          const txt = (o.innerText || "") + " " + (o.getAttribute("aria-label") || "");
          return /正在上传|uploading/i.test(txt) || Boolean(o.querySelector('[role="progressbar"]'));
        });
        return !uploading;
      },
      undefined,
      { timeout: 45_000 },
    );
    await page.waitForTimeout(400);

    // 若素材弹窗仍在，选中列表首项（即刚上传完成的最新图片）
    await page.evaluate((fname) => {
      const lb = document.querySelector('[role="listbox"]');
      if (!lb) return;
      const opts = [...lb.querySelectorAll('[role="option"]')];
      const exact = fname
        ? opts.find((o) => (o.innerText || "").includes(fname) || (o.getAttribute("aria-label") || "").includes(fname))
        : null;
      (exact || opts[0])?.click();
    }, uploadedFilename);
  }

  // 等待右下角「添加到提示」按钮可用并点击将选中的产品图挂入提示框
  await page.waitForTimeout(500);
  const addToPromptSel = await page.evaluate(() => {
    const btns = [...document.querySelectorAll("button")];
    const target = btns.find((b) =>
      /添加到提示|add to prompt/i.test((b.innerText || "") + " " + (b.getAttribute("aria-label") || "")),
    );
    if (!target) return "";
    target.setAttribute("data-ego-attach-btn", "1");
    return 'button[data-ego-attach-btn="1"]';
  });
  if (addToPromptSel) {
    try {
      await page.waitForFunction(
        () => {
          const b = document.querySelector('button[data-ego-attach-btn="1"]');
          return Boolean(b && !b.disabled && b.getAttribute("aria-disabled") !== "true");
        },
        undefined,
        { timeout: 10_000 },
      );
    } catch {
      // continue to click attempt
    }
    await page.click(addToPromptSel, { label: "click add to prompt" });
    await page.waitForTimeout(700);
  }

  // 若素材弹窗仍然打开（「在提示框中添加素材」按钮图标为 close），点击它或按 Escape 彻底关闭浮层
  for (let tries = 0; tries < 3; tries += 1) {
    const btnIcon = await page.evaluate(() => {
      const b = document.querySelector('button[aria-label="在提示框中添加素材"]');
      return (b?.innerText || "").trim().toLowerCase();
    });
    if (btnIcon === "close") {
      await page.click('button[aria-label="在提示框中添加素材"]', { label: "close media picker" });
      await page.waitForTimeout(450);
      continue;
    }
    const pickerOpen = await page.evaluate(() => Boolean(document.querySelector('[role="tablist"][aria-label="类别导航"]')));
    if (!pickerOpen) break;
    await page.keyboard.press("Escape");
    await page.waitForTimeout(450);
  }
  return true;
}

async function collectGridAsbImages(page, { minLongEdge = 256 } = {}) {
  return await page.evaluate((minEdge) => {
    const seen = new Set();
    const out = [];
    for (const im of document.querySelectorAll("img")) {
      const src = im.src || "";
      if (!src.includes("/asb/")) continue;
      if (!im.complete || im.naturalWidth < 128 || im.naturalHeight < 128) continue;
      if (Math.max(im.naturalWidth, im.naturalHeight) < minEdge) continue;
      const base = src.replace(/=[^=/]+$/, "");
      if (seen.has(base)) continue;
      seen.add(base);
      out.push({ base, src, fullUrl: `${base}=s0`, w: im.naturalWidth, h: im.naturalHeight, alt: im.alt || "" });
    }
    return out;
  }, minLongEdge);
}

async function clearPromptTextOnly(page) {
  const clearBtn = await page.evaluate(() => Boolean(document.querySelector('button[aria-label="清除提示"], button[aria-label*="Clear prompt"]')));
  if (clearBtn) {
    await page.click('button[aria-label="清除提示"], button[aria-label*="Clear prompt"]', { label: "clear previous prompt" });
    await page.waitForTimeout(450);
  }
  // 若上一张提交后文本框仍有残留文字或上一张附着的参考图 chip，在挂本张专属参考图前彻底清空（防多张 1688 中文图批量转英文时串图）
  const hasResidue = await page.evaluate(() => {
    const box = document.querySelector('div[role="textbox"], [contenteditable="true"][role="textbox"]');
    if (!box) return false;
    if ((box.innerText || "").trim().length > 0) return true;
    return Boolean(box.querySelector('img, [data-chip], button[aria-label*="移除"], button[aria-label*="Remove"], button[aria-label*="删除"]'));
  });
  if (hasResidue) {
    await page.click('div[role="textbox"], [contenteditable="true"][role="textbox"]', { label: "focus prompt to clear" });
    await page.waitForTimeout(150);
    await page.keyboard.press("ControlOrMeta+a");
    await page.keyboard.press("Backspace");
    await page.waitForTimeout(150);
    await page.keyboard.press("Backspace");
    await page.waitForTimeout(250);
  }
}

async function fillPromptAndGenerate(page, promptText) {
  const boxSelector = 'div[role="textbox"], [contenteditable="true"][role="textbox"]';
  await page.click(boxSelector, { label: "focus image prompt input" });
  await page.waitForTimeout(250);
  // 严禁在附着参考图后执行 Ctrl+A + Backspace（会连带删掉提示框里刚挂上的产品参考图 chip！）
  await page.keyboard.press("End");
  await page.waitForTimeout(100);
  await page.keyboard.insertText(` ${promptText}`);
  await page.waitForTimeout(600);

  const genSel = 'button[aria-label="开始生成"], button[aria-label="Generate"], button[aria-label*="Create"]';
  await page.waitForSelector(genSel, { state: "visible", timeout: 10_000 });
  await page.waitForFunction(
    () => {
      const b = document.querySelector('button[aria-label="开始生成"], button[aria-label="Generate"]');
      return Boolean(b && !b.disabled && b.getAttribute("aria-disabled") !== "true");
    },
    undefined,
    { timeout: 10_000 },
  );
  await page.click(genSel, { label: "click Flow generate button" });
}

export async function runFlowImageBatch(specPath, egoCtx) {
  const { taskSpace } = egoCtx;
  const spec = JSON.parse(await fs.readFile(specPath, "utf8"));
  const progressPath = spec.progress_path;
  const outputDir = spec.output_dir;
  const refImages = Array.isArray(spec.reference_images) ? spec.reference_images.filter(Boolean) : [];
  const primaryRef = refImages[0] || "";
  const items = Array.isArray(spec.items) ? spec.items : [];

  await fs.mkdir(outputDir, { recursive: true });
  const results = {};
  for (const it of items) {
    const alreadyDone = Boolean(it.skip_existing && it.output_abs);
    results[it.item_id] = {
      status: alreadyDone ? "done" : "pending",
      output_path: alreadyDone ? it.output_abs : "",
      error: "",
    };
  }

  const spaceSuffix = Date.now().toString(36).slice(-5);
  const task = await taskSpace(`Flow 产品生图 ${spec.job_id || "batch"} ${spaceSuffix}`.trim());
  const page = task.page("p1");
  let handedOff = false;

  try {
    await writeProgress(progressPath, {
      phase: "opening_flow",
      message: "正在通过 Ego Lite 打开 Google Flow 并新建独立项目...",
      results,
    });

    const proj = await openOrCreateFlowProject(page, spec.project_url || "");
    if (!proj.ok) {
      if (proj.authBlocked) {
        handedOff = true;
        await writeProgress(progressPath, {
          phase: "needs_login",
          message: proj.reason,
          results,
        });
        await task.handOff();
        return { ok: false, needs_login: true, reason: proj.reason };
      }
      throw new Error(proj.reason || "无法进入 Google Flow 项目页");
    }
    const activeProjectUrl = proj.projectUrl || "";

    const modeOk = await ensureDirectImageMode(page);
    if (!modeOk) {
      throw new Error("未能切换到 Google Flow 的 /image 直接生图模式，请确认页面未改版或已登录。");
    }

    const uploadedFiles = new Set();
    const uploadedUrls = new Set();

    for (let i = 0; i < items.length; i += 1) {
      const it = items[i];
      if (it.skip_existing && it.output_abs) {
        try {
          const st = await fs.stat(it.output_abs);
          if (st.size > 4096) {
            results[it.item_id] = { status: "done", output_path: it.output_abs, error: "" };
            continue;
          }
        } catch {
          // need to generate
        }
      }

      results[it.item_id] = { status: "generating", output_path: "", error: "" };
      await writeProgress(progressPath, {
        phase: "generating",
        project_url: activeProjectUrl,
        current_item_id: it.item_id,
        message: `正在 Google Flow 生成第 ${i + 1}/${items.length} 张：${it.title}（${it.aspect_ratio} · ${it.resolution}）...`,
        results,
      });

      try {
        await clearPromptTextOnly(page);
        await ensureDirectImageMode(page);

        // 先配置画幅、分辨率与输出数量（此时主工具栏 100% 可交互，不受素材弹窗干扰）
        await configureImageSettings(page, {
          aspectRatio: it.aspect_ratio || "1:1",
          resolution: it.resolution || spec.resolution || "2K",
          thinking: it.thinking || "中",
          count: 1,
        });

        // 按子项策略附着参考图：优先使用单子项专属参考图（如 1688 批量中文图逐张转英文版），其次 3D 四视图多参考图，最后常规主参考图
        const itemRefs =
          Array.isArray(it.reference_images) && it.reference_images.length > 0
            ? it.reference_images
            : it.use_all_refs
              ? refImages
              : primaryRef
                ? [primaryRef]
                : [];
        if (itemRefs.length > 0) {
          const preAttachImgs = await collectGridAsbImages(page, { minLongEdge: 256 });
          for (const refPath of itemRefs) {
            const refName = path.basename(refPath);
            const firstTime = !uploadedFiles.has(refName);
            await attachReferenceImage(page, refPath, {
              isFirstUpload: firstTime,
              uploadedFilename: refName,
            });
            uploadedFiles.add(refName);
          }
          await page.waitForTimeout(3000);
          const postAttachImgs = await collectGridAsbImages(page, { minLongEdge: 256 });
          const preSet = new Set(preAttachImgs.map((x) => x.base));
          for (const im of postAttachImgs) {
            if (!preSet.has(im.base)) uploadedUrls.add(im.base);
          }
        }

        const beforeImgs = await collectGridAsbImages(page, { minLongEdge: 256 });
        const beforeSet = new Set([...beforeImgs.map((x) => x.base), ...uploadedUrls]);

        await fillPromptAndGenerate(page, it.prompt);

        // 轮询等待新生成图片出现在网格中（最长等 180 秒；网格缩略图通常为 =s512-rw，下载时改拉 =s0 无损原图！）
        const deadline = Date.now() + 180_000;
        let newImg = null;
        while (Date.now() < deadline) {
          await page.waitForTimeout(2500);
          const authCheck = await detectAuthOrCaptcha(page);
          if (authCheck.blocked) {
            handedOff = true;
            await writeProgress(progressPath, {
              phase: "needs_login",
              message: authCheck.reason,
              results,
            });
            await task.handOff();
            return { ok: false, needs_login: true, reason: authCheck.reason };
          }
          const curImgs = await collectGridAsbImages(page, { minLongEdge: 256 });
          const fresh = curImgs.filter((im) => !beforeSet.has(im.base));
          if (fresh.length > 0) {
            newImg = fresh[0];
            break;
          }
        }

        if (!newImg) {
          throw new Error("等待 Google Flow 出图超时（>180s），未检测到新生成的图片。");
        }

        // 优先使用 Google CDN =s0 参数直拉 1K/2K 原始无损高清图（非 512px 网格缩略图），并按真实魔数校准 .jpg/.png 后缀
        const rawOutPath = it.output_abs || path.join(outputDir, `${it.item_id}.jpg`);
        let dlRes = await page.fetch(newImg.fullUrl, { saveAs: rawOutPath, timeout: 45_000 });
        if (!dlRes.ok) {
          dlRes = await page.fetch(newImg.src, { saveAs: rawOutPath, timeout: 45_000 });
        }
        const stat = await fs.stat(rawOutPath);
        if (stat.size < 4096) {
          throw new Error(`下载图片体积异常（${stat.size} bytes）`);
        }
        const outPath = await normalizeDownloadedImagePath(rawOutPath);

        results[it.item_id] = {
          status: "done",
          output_path: outPath,
          width: newImg.w,
          height: newImg.h,
          error: "",
        };
        await writeProgress(progressPath, {
          phase: "generating",
          project_url: activeProjectUrl,
          current_item_id: it.item_id,
          message: `已完成 ${i + 1}/${items.length}：${it.title}`,
          results,
        });
      } catch (itemErr) {
        results[it.item_id] = {
          status: "failed",
          output_path: "",
          error: String(itemErr?.message || itemErr),
        };
        await writeProgress(progressPath, {
          phase: "generating",
          project_url: activeProjectUrl,
          current_item_id: it.item_id,
          message: `第 ${i + 1}/${items.length} 张失败：${String(itemErr?.message || itemErr).slice(0, 120)}`,
          results,
        });
      }
    }

    const doneCount = Object.values(results).filter((r) => r.status === "done").length;
    await writeProgress(progressPath, {
      phase: doneCount > 0 ? "done" : "failed",
      project_url: activeProjectUrl,
      message: `Google Flow 批量生图结束：成功 ${doneCount}/${items.length} 张`,
      results,
    });
    return { ok: doneCount > 0, doneCount, total: items.length, project_url: activeProjectUrl, results };
  } catch (err) {
    await writeProgress(progressPath, {
      phase: "failed",
      message: String(err?.message || err),
      results,
    });
    throw err;
  } finally {
    if (!handedOff) {
      try {
        await task.finish({ keep: [] });
      } catch {
        // ignore close error
      }
    }
  }
}
