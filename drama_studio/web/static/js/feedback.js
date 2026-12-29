import { $, escapeHtml, fetchJson, formatTime, isAdmin, showToast, state } from "./state.js?v=1.25.1";
import { switchView } from "./auth.js?v=1.25.1";
import { openJobDetailModal } from "./tasks_done.js?v=1.25.1";

/**
 * 板块 3.5：成片问题反馈、AI 质检归因统计与自动修复运维看板。
 */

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

export function openFeedbackForJob(jobId) {
  state.feedbackSelectedJobId = jobId || "";
  state.feedbackPreviewTrack = "sub";
  switchView("feedback");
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

export function renderFeedbackStats() {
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

export function renderFeedbackList() {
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

export async function loadFeedbacks() {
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

export function bindFeedbackEvents() {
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
}
