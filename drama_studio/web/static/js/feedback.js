import { $, attachSafeVideoPoster, buildPageNumbers, debounce, escapeHtml, fetchJson, formatTime, isAdmin, showToast, state } from "./state.js?v=1.29.0";
import { switchView } from "./auth.js?v=1.29.0";
import { openJobDetailModal } from "./tasks_done.js?v=1.29.0";

/**
 * 板块 3.5：成片问题反馈、AI 质检归因统计与自动修复运维看板（双子页签分离 + 卡片摘要按需展开 + 标准分页）。
 */

export function syncFeedbackSubtabUI() {
  const tab = state.feedbackSubtab === "create" ? "create" : "list";
  document.querySelectorAll(".fb-subtab").forEach((b) => {
    b.classList.toggle("active", b.dataset.fbSubtab === tab);
  });
  $("feedbackListPane")?.classList.toggle("hidden", tab !== "list");
  $("feedbackCreatePane")?.classList.toggle("hidden", tab !== "create");
  if (tab !== "create") {
    $("feedbackJobPreview")
      ?.querySelectorAll("video")
      .forEach((v) => {
        if (!v.paused) v.pause();
      });
  } else {
    renderFeedbackJobOptions();
  }
}

export function setFeedbackSubtab(tab) {
  state.feedbackSubtab = tab === "create" ? "create" : "list";
  syncFeedbackSubtabUI();
}

export function getMyDoneJobsForFeedback() {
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

export function renderFeedbackJobOptions() {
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

export function renderFeedbackJobPreview() {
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

  const verKey = encodeURIComponent(job.updated_at || job.created_at || "1");
  const videoUrl = rel ? `/remake-files/${job.job_id}/${rel}?v=${verKey}` : "";
  const posterUrl = rel ? `/remake-files/${job.job_id}/posters/track_${encodeURIComponent(track)}.jpg?v=${verKey}` : "";
  const prodUrl = job.product_image_rel ? `/remake-files/${job.job_id}/${job.product_image_rel}?v=${verKey}` : "";
  const modeText = job.mode === "remix" ? "去重二创" : "纯换品";
  const noteText = (job.note || "").trim();
  const sizeText = (job.product_size_spec || "").trim();

  box.innerHTML = `
    <div class="feedback-preview-video-box">
      <video ${videoUrl ? `src="${escapeHtml(videoUrl)}#t=0.05"` : ""} controls playsinline preload="metadata"></video>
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
  const prevVid = box.querySelector("video");
  if (prevVid) attachSafeVideoPoster(prevVid, posterUrl);
}

export function openFeedbackForJob(jobId) {
  state.feedbackSelectedJobId = jobId || "";
  state.feedbackPreviewTrack = "sub";
  state.feedbackSubtab = "create";
  switchView("feedback");
  syncFeedbackSubtabUI();
  renderFeedbackJobOptions();
  $("feedbackForm")?.scrollIntoView({ behavior: "smooth", block: "start" });
}

export function renderAutofixBar() {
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
  const schedTxt = af.schedule_time ? `每日 ${af.schedule_time} 自动巡检` : "手动触发";

  let chipHtml = `<span class="autofix-chip">待修 ${pending} 单</span>`;
  let detailTip = "";
  if (running) {
    chipHtml = `<span class="autofix-chip running">修复运行中 (${(running.target_feedback_ids || []).length}单)</span>`;
    detailTip = `正在执行批次 ${running.run_id || ""}`;
  } else if (latest) {
    const stMap = { succeeded: ["ok", "上次修复成功"], failed: ["err", "上次修复失败"], skipped: ["", "上次已跳过"] };
    const [cls, lbl] = stMap[latest.status] || ["", latest.status];
    const cm = latest.commit_sha ? ` ${latest.commit_sha}` : "";
    chipHtml += ` <span class="autofix-chip ${cls}">${escapeHtml(lbl + cm)}</span>`;
    detailTip = String(latest.summary || latest.error_text || "").trim();
  }
  const dirtyHint = af.git_dirty ? ` · 工作区有 ${af.git_dirty_count} 个未提交改动` : "";

  const canRun = !running && pending > 0 && af.ready && !af.git_dirty;
  bar.classList.remove("hidden");
  bar.innerHTML = `
    <div class="autofix-compact-left" ${detailTip ? `title="${escapeHtml(detailTip)}"` : ""}>
      <strong class="autofix-compact-name">${escapeHtml(af.bot_name || "自动修复运维员")}</strong>
      ${chipHtml}
      <span class="autofix-compact-meta">${escapeHtml(schedTxt + dirtyHint)}</span>
    </div>
    <div class="autofix-bar-actions">
      <button type="button" id="btnCleanupStorage" class="btn-secondary btn-xs" title="无损清理已完成超 7 天任务的中间渲染切片（100% 保留最终双母版成片、原片与质检拼图）">释放切片缓存</button>
      <button type="button" id="btnRunAutofixNow" class="btn-primary btn-xs" ${canRun ? "" : "disabled"} title="${
        running
          ? "已有自动修复批次正在运行"
          : af.git_dirty
            ? "仓库存在未提交改动，请先提交或清理"
            : pending === 0
              ? "当前没有待系统修复工单"
              : "立即派发自动修复运维员批量修复全部待修工单"
      }">${running ? "修复运行中..." : pending > 0 ? `立即批量修复 (${pending})` : "暂无待修复"}</button>
    </div>
  `;
}

export function renderFeedbackStats() {
  const bar = $("feedbackStatsBar");
  if (!bar) return;
  const all = Array.isArray(state.feedbacks) ? state.feedbacks : [];
  const total = all.length;
  const activeQaCount = all.filter((fb) => !fb.is_fixed && (fb.status === "queued_qa" || fb.status === "investigating" || fb.status === "failed")).length;
  const fixedCount = all.filter((fb) => Boolean(fb.is_fixed)).length;
  const pendingFixCount = all.filter((fb) => !fb.is_fixed && Boolean(fb.needs_code_fix)).length;

  const pills = [
    { key: "", label: "全部", num: total, cls: "" },
    { key: "active_qa", label: "排查中", num: activeQaCount, cls: activeQaCount > 0 ? "warn" : "" },
    ...(isAdmin()
      ? [{ key: "pending_fix", label: "待系统修复", num: pendingFixCount, cls: pendingFixCount > 0 ? "danger" : "" }]
      : []),
    { key: "fixed", label: "已修复", num: fixedCount, cls: "success" },
  ];

  bar.innerHTML = pills
    .map((p) => {
      const isActive = state.feedbackFilterFixState === p.key;
      return `
        <button type="button" class="fb-stat-pill ${p.cls} ${isActive ? "active" : ""}" data-fb-state="${escapeHtml(p.key)}">
          <span>${escapeHtml(p.label)}</span>
          <span class="fb-stat-num">${p.num}</span>
        </button>
      `;
    })
    .join("");
}

export function getFilteredFeedbacks() {
  const all = Array.isArray(state.feedbacks) ? state.feedbacks : [];
  const fixState = state.feedbackFilterFixState || "";
  const cat = isAdmin() ? state.feedbackFilterCat || "" : "";
  const q = (state.feedbackQuery || "").trim().toLowerCase();

  return all.filter((fb) => {
    const isFixed = Boolean(fb.is_fixed);
    if (fixState === "fixed" && !isFixed) return false;
    if (fixState === "pending_fix" && (isFixed || !fb.needs_code_fix)) return false;
    if (fixState === "active_qa" && (isFixed || !["queued_qa", "investigating", "failed"].includes(fb.status))) {
      return false;
    }
    if (cat && (fb.root_cause_category || "") !== cat) {
      return false;
    }
    if (q) {
      const hay = [
        fb.job_title,
        fb.job_id,
        fb.submitter,
        fb.affected_shots,
        fb.user_description,
        fb.root_cause_label,
        fb.diagnosis_summary,
        fb.fix_summary,
        ...(Array.isArray(fb.issue_tags) ? fb.issue_tags : []),
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

export function renderFeedbackPagination(totalItems, totalPages, startIdx, endIdx) {
  const wrap = $("feedbackPagination");
  const rangeEl = $("feedbackRangeInfo");
  if (rangeEl) {
    rangeEl.textContent = totalItems > 0 ? `第 ${startIdx + 1}~${endIdx} 条 · 共 ${totalItems} 条` : "共 0 条";
  }
  if (!wrap) return;
  if (totalItems === 0 || totalPages <= 1) {
    wrap.classList.add("hidden");
    wrap.innerHTML = "";
    return;
  }
  const nums = buildPageNumbers(state.feedbackPage, totalPages);
  const btnsHtml = nums
    .map((item) =>
      item === "..."
        ? `<span class="page-ellipsis">…</span>`
        : `<button type="button" class="page-btn ${item === state.feedbackPage ? "active" : ""}" data-fb-page="${item}">${item}</button>`
    )
    .join("");
  wrap.classList.remove("hidden");
  wrap.innerHTML = `
    <div class="page-info">共 <strong>${totalItems}</strong> 条反馈 · 第 <strong>${state.feedbackPage}</strong> / ${totalPages} 页</div>
    <div class="page-controls">
      <button type="button" class="page-btn" data-fb-page="${state.feedbackPage - 1}" ${state.feedbackPage <= 1 ? "disabled" : ""}>上一页</button>
      ${btnsHtml}
      <button type="button" class="page-btn" data-fb-page="${state.feedbackPage + 1}" ${state.feedbackPage >= totalPages ? "disabled" : ""}>下一页</button>
      <span class="page-jump">
        <span>跳至</span>
        <input id="inpFeedbackPageJump" class="page-jump-input" type="number" min="1" max="${totalPages}" value="${state.feedbackPage}" aria-label="反馈记录跳转页码" />
        <button type="button" id="btnFeedbackPageJump" class="page-btn">跳转</button>
      </span>
    </div>
  `;
}

export function renderFeedbackList() {
  const list = $("feedbackList");
  const empty = $("feedbackEmpty");
  const countTag = $("feedbackCountTag");
  const subtabCnt = $("fbSubtabListCount");
  const navCnt = $("navFeedbackCount");
  if (!list || !empty) return;

  renderAutofixBar();
  renderFeedbackStats();

  const totalAll = state.feedbacks.length;
  if (navCnt) navCnt.textContent = String(totalAll);
  if (countTag) countTag.textContent = String(totalAll);
  if (subtabCnt) subtabCnt.textContent = String(totalAll);

  const pageSizeSel = $("selFeedbackPageSize");
  if (pageSizeSel && String(pageSizeSel.value) !== String(state.feedbackPageSize)) {
    pageSizeSel.value = String(state.feedbackPageSize);
  }
  const catSel = $("selFeedbackCat");
  if (catSel) {
    catSel.classList.toggle("hidden", !isAdmin());
    if (catSel.value !== (state.feedbackFilterCat || "")) {
      catSel.value = state.feedbackFilterCat || "";
    }
  }

  const filtered = getFilteredFeedbacks();
  if (!filtered.length) {
    list.innerHTML = "";
    list.dataset.renderSig = "";
    empty.textContent =
      totalAll === 0
        ? "暂无问题反馈记录。若成片出现比例、穿模或换景异常，可点击右上角「+ 提交反馈」交由成片质检员排查。"
        : "当前筛选条件下没有匹配的反馈记录，可点击左上角「全部」或清空搜索词查看全部工单。";
    empty.classList.remove("hidden");
    renderFeedbackPagination(0, 1, 0, 0);
    return;
  }
  empty.classList.add("hidden");

  const pageSize = Math.max(1, Number(state.feedbackPageSize || 8));
  const totalPages = Math.max(1, Math.ceil(filtered.length / pageSize));
  if (state.feedbackPage > totalPages) state.feedbackPage = totalPages;
  if (state.feedbackPage < 1) state.feedbackPage = 1;
  const startIdx = (state.feedbackPage - 1) * pageSize;
  const endIdx = Math.min(startIdx + pageSize, filtered.length);
  const pageItems = filtered.slice(startIdx, endIdx);

  renderFeedbackPagination(filtered.length, totalPages, startIdx, endIdx);

  const expandedKey = Array.from(state.feedbackExpandedIds).sort().join(",");
  const sig = `${isAdmin() ? "adm" : "usr"}|${state.feedbackPage}|${pageSize}|${filtered.length}|${expandedKey}|${pageItems
    .map((f) => `${f.feedback_id}:${f.status}:${f.is_fixed ? 1 : 0}:${f.updated_at || ""}:${f.fixed_at || ""}`)
    .join(";")}`;
  if (list.dataset.renderSig === sig) {
    return;
  }
  list.dataset.renderSig = sig;

  const statusMap = {
    queued_qa: { text: "排队等质检", cls: "waiting" },
    investigating: { text: "质检排查中", cls: "running" },
    resolved: { text: "已出诊断", cls: "done" },
    failed: { text: "排查异常", cls: "failed" },
  };

  list.innerHTML = pageItems
    .map((fb) => {
      const fid = fb.feedback_id || "";
      const isFixed = Boolean(fb.is_fixed);
      const isExpanded = state.feedbackExpandedIds.has(fid);
      const st = isFixed
        ? { text: "已修复", cls: "fixed" }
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

      const diagSummary = String(fb.diagnosis_summary || "已完成排查").trim();
      const adviceText = String(fb.actionable_advice || "").trim();
      const evidenceText = isAdmin() ? String(fb.evidence_detail || "").trim() : "";
      const hasDetailDrawer =
        fb.status === "resolved" &&
        Boolean(adviceText || evidenceText || (isAdmin() && outSheetUrl) || diagSummary.length > 95);

      return `
        <article class="fb-card fb-card-compact status-${escapeHtml(fb.status)} ${isFixed ? "is-fixed" : ""}" data-fid="${escapeHtml(fid)}">
          <div class="fb-card-top">
            <div class="fb-card-head-main">
              <div class="fb-card-title-row">
                <span class="fb-card-title">${escapeHtml(fb.job_title || fb.job_id)}</span>
                ${tagsHtml}
              </div>
              <div class="fb-card-sub">
                ${escapeHtml(fb.submitter || "同事")} · ${formatTime(fb.created_at)}
                ${fb.affected_shots ? ` · 位置：${escapeHtml(fb.affected_shots)}` : ""}
                ${fb.user_description ? ` · 描述：${escapeHtml(fb.user_description)}` : ""}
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
                    ? `<button type="button" class="text-action btn-unfix-fb" data-fid="${escapeHtml(fid)}">取消已修复</button>`
                    : `<button type="button" class="text-action btn-fix-fb" data-fid="${escapeHtml(fid)}">标记已修复</button>`
                  : ""
              }
              ${canRetry ? `<button type="button" class="text-action btn-retry-fb" data-fid="${escapeHtml(fid)}">重新排查</button>` : ""}
              ${canDel ? `<button type="button" class="text-action danger btn-del-fb" data-fid="${escapeHtml(fid)}">删除</button>` : ""}
            </div>
          </div>

          ${
            isFixed
              ? `
            <div class="fb-fix-strip">
              <div class="fb-fix-strip-main">
                <strong>已修复上线</strong>
                ${isAdmin() && fb.fix_commit ? `<span class="fb-commit-tag">${escapeHtml(fb.fix_commit)}</span>` : ""}
                <span class="fb-fix-strip-text">${escapeHtml(fb.fix_summary || "已完成系统升级修复，重新提交新任务即可生效。")}</span>
              </div>
              ${fb.fixed_at ? `<span class="fb-fix-time">${formatTime(fb.fixed_at)}</span>` : ""}
            </div>
          `
              : ""
          }

          ${
            fb.status === "resolved"
              ? `
            <div class="fb-diag-box fb-diag-compact">
              <div class="fb-diag-summary-row">
                <div class="fb-diag-summary-left">
                  <div class="fb-diag-badges-inline">
                    <span class="fb-cat-badge ${catCls}">归因：${escapeHtml(catLabel)}</span>
                    ${fb.is_user_prompt_issue ? `<span class="fb-cat-badge user-prompt">与提单备注相关</span>` : ""}
                    ${
                      !isFixed && isAdmin() && fb.needs_code_fix
                        ? `<span class="fb-cat-badge code-fix">待系统修复</span>`
                        : ""
                    }
                  </div>
                  <div class="fb-diag-summary ${isExpanded ? "" : "fb-summary-clamp"}">
                    <strong>结论：</strong>${escapeHtml(diagSummary)}
                  </div>
                </div>
                ${
                  hasDetailDrawer
                    ? `<button type="button" class="btn-secondary btn-xs btn-toggle-fb-detail" data-fid="${escapeHtml(fid)}" aria-expanded="${isExpanded ? "true" : "false"}">${isExpanded ? "收起详情" : "展开完整诊断"}</button>`
                    : ""
                }
              </div>

              ${
                hasDetailDrawer
                  ? `
                <div class="fb-detail-drawer ${isExpanded ? "" : "hidden"}">
                  ${adviceText ? `<div class="fb-diag-advice"><strong>下次改进建议：</strong>${escapeHtml(adviceText)}</div>` : ""}
                  ${
                    isAdmin() && outSheetUrl
                      ? `<div class="fb-sheet-link-row"><a class="link-btn" href="${escapeHtml(outSheetUrl)}" target="_blank" rel="noopener">打开成片取证对比拼图（新窗口）</a></div>`
                      : ""
                  }
                  ${evidenceText ? `<div class="fb-diag-evidence"><strong>管理员核查证据（plan.json / 分镜对照）：</strong>\n${escapeHtml(evidenceText)}</div>` : ""}
                </div>
              `
                  : ""
              }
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

export async function loadFeedbacks() {
  if (!state.user) return;
  try {
    const res = await fetchJson("/api/remake/feedbacks?limit=300");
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

export function bindFeedbackEvents() {
  // 顶部子页签切换（记录列表 vs 提交表单）
  document.querySelectorAll(".fb-subtab").forEach((btn) => {
    btn.addEventListener("click", () => {
      setFeedbackSubtab(btn.dataset.fbSubtab || "list");
    });
  });
  $("btnGoFeedbackCreate")?.addEventListener("click", () => {
    setFeedbackSubtab("create");
  });
  $("btnBackFeedbackList")?.addEventListener("click", () => {
    setFeedbackSubtab("list");
  });

  // 提交反馈表单交互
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
      document.querySelectorAll("#feedbackTagChips .fb-tag-btn.active").forEach((b) => b.classList.remove("active"));
      if ($("inpFeedbackDesc")) $("inpFeedbackDesc").value = "";
      if ($("inpFeedbackShots")) $("inpFeedbackShots").value = "";
      state.feedbackFilterFixState = "";
      state.feedbackFilterCat = "";
      state.feedbackQuery = "";
      if ($("inpSearchFeedback")) $("inpSearchFeedback").value = "";
      state.feedbackPage = 1;
      setFeedbackSubtab("list");
      showToast("已提交给「成片质检员」，正在自动排查...");
      await loadFeedbacks();
    } catch (err) {
      showToast(`提交失败：${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "提交给质检员排查";
    }
  });

  // 自动修复运维栏按钮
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

  // 筛选、搜索与分页控制
  $("feedbackStatsBar")?.addEventListener("click", (e) => {
    const pill = e.target.closest(".fb-stat-pill");
    if (!pill) return;
    state.feedbackFilterFixState = pill.dataset.fbState || "";
    state.feedbackPage = 1;
    renderFeedbackList();
  });
  $("selFeedbackCat")?.addEventListener("change", (e) => {
    state.feedbackFilterCat = e.target.value || "";
    state.feedbackPage = 1;
    renderFeedbackList();
  });
  const debouncedFbSearch = debounce(() => renderFeedbackList(), 80);
  $("inpSearchFeedback")?.addEventListener("input", (e) => {
    state.feedbackQuery = e.target.value || "";
    state.feedbackPage = 1;
    debouncedFbSearch();
  });
  $("selFeedbackPageSize")?.addEventListener("change", (e) => {
    const val = Number(e.target.value || "8");
    if ([8, 16, 32].includes(val)) {
      state.feedbackPageSize = val;
      state.feedbackPage = 1;
      try {
        localStorage.setItem("remake_feedback_page_size", String(val));
      } catch {
        // ignore
      }
      renderFeedbackList();
    }
  });
  const jumpFeedbackPage = (nextPage) => {
    const n = Number(nextPage);
    if (!Number.isFinite(n) || n < 1) return;
    state.feedbackPage = Math.floor(n);
    renderFeedbackList();
    $("viewFeedback")?.scrollIntoView({ behavior: "smooth", block: "start" });
  };
  $("feedbackPagination")?.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-fb-page]");
    if (btn && !btn.disabled) {
      jumpFeedbackPage(btn.dataset.fbPage);
      return;
    }
    if (e.target.closest("#btnFeedbackPageJump")) {
      const inp = $("inpFeedbackPageJump");
      if (inp) jumpFeedbackPage(inp.value);
    }
  });
  $("feedbackPagination")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target.id === "inpFeedbackPageJump") {
      e.preventDefault();
      jumpFeedbackPage(e.target.value);
    }
  });

  // 反馈卡片操作（展开/收起详情、看素材、标记修复、重试、删除）
  $("feedbackList")?.addEventListener("click", async (e) => {
    const toggleBtn = e.target.closest(".btn-toggle-fb-detail");
    if (toggleBtn) {
      const fid = toggleBtn.dataset.fid || "";
      if (fid) {
        if (state.feedbackExpandedIds.has(fid)) {
          state.feedbackExpandedIds.delete(fid);
        } else {
          state.feedbackExpandedIds.add(fid);
        }
        renderFeedbackList();
      }
      return;
    }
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
}
