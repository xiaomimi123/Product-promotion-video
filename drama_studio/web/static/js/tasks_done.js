import { $, attachSafeVideoPoster, buildPageNumbers, debounce, escapeHtml, fetchJson, fetchJsonCached, formatTime, isAdmin, showToast, state, warmVideoOnIntent } from "./state.js?v=1.29.0";
import { loadDubbingJobs, openDubbingForRemakeJob, renderDubLinkedPendingBar, renderDubRemakeJobOptions } from "./dubbing.js?v=1.29.0";
import { openFeedbackForJob, renderFeedbackJobOptions } from "./feedback.js?v=1.29.0";

/**
 * 板块 2：任务队列实时进度与倒计时、成片库多维筛选分页、任务详情弹窗。
 */

export function formatDurationSec(totalSec) {
  const sec = Math.max(0, Math.floor(Number(totalSec) || 0));
  if (sec < 60) return `${sec}秒`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  if (m < 60) return `${m}分${String(s).padStart(2, "0")}秒`;
  const h = Math.floor(m / 60);
  return `${h}小时${m % 60}分`;
}

export function formatElapsed(iso) {
  if (!iso) return "";
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return "";
  return formatDurationSec(Math.floor((Date.now() - t) / 1000));
}

export function buildLiveStatusMeta(j, elapsedStr, agoStr, aheadN) {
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

export function formatAgo(iso) {
  if (!iso) return "";
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return "";
  const sec = Math.max(0, Math.floor((Date.now() - t) / 1000));
  if (sec < 5) return "刚刚更新";
  if (sec < 60) return `${sec}秒前更新`;
  const m = Math.floor(sec / 60);
  return `${m}分钟前更新`;
}

export function getStatusInfo(job) {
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

export function renderStageStepper(job, st) {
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
            icon = `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>`;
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

export function renderShotChips(job) {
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

export function formatEtaMinutes(minutes) {
  const m = Math.max(0, Math.round(Number(minutes) || 0));
  if (m <= 0) return "";
  if (m < 60) return `${m} 分钟`;
  const h = Math.floor(m / 60);
  const rem = m % 60;
  return rem > 0 ? `${h}小时${String(rem).padStart(2, "0")}分` : `${h}小时`;
}

export function formatEtaClock(minutes) {
  const m = Math.max(1, Math.round(Number(minutes) || 0));
  const d = new Date(Date.now() + m * 60000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function isRunningJobStatus(status) {
  return ["compositing", "generating", "analyzing", "preprocessing"].includes(status);
}

export function splitActiveJobs(jobs) {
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

export function renderSidebarProgress(runningJobs, queuedJobs, failedJobs) {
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

export function buildDoneCardViewModel(j) {
  const defaultTrack = j.output_subtitled_rel ? "sub" : "clean";
  let track = state.previewTrack[j.job_id] || defaultTrack;
  if (track === "sub" && !j.output_subtitled_rel) track = "clean";
  if (track === "ref" && !j.reference_video_rel) track = defaultTrack;

  let srcRel = j.output_clean_rel;
  if (track === "sub" && j.output_subtitled_rel) srcRel = j.output_subtitled_rel;
  if (track === "ref" && j.reference_video_rel) srcRel = j.reference_video_rel;

  const verKey = encodeURIComponent(j.updated_at || j.created_at || "1");
  const ver = `?v=${verKey}`;
  const videoSrc = srcRel ? `/remake-files/${j.job_id}/${srcRel}${ver}` : "";
  const posterSrc = srcRel ? `/remake-files/${j.job_id}/posters/track_${encodeURIComponent(track)}.jpg${ver}` : "";

  const safeName = (j.title || j.job_id).replace(/[\\/:*?"<>|]/g, "_");
  const subUrl = j.output_subtitled_rel
    ? `/remake-files/${j.job_id}/${j.output_subtitled_rel}?download=1&name=${encodeURIComponent(`${safeName}_贴字版.mp4`)}`
    : "";
  const cleanUrl = j.output_clean_rel
    ? `/remake-files/${j.job_id}/${j.output_clean_rel}?download=1&name=${encodeURIComponent(`${safeName}_纯净版.mp4`)}`
    : "";

  const isNew = state.justFinishedIds.has(j.job_id);
  const trackSig = `${track}|${Boolean(j.output_subtitled_rel)}|${Boolean(j.reference_video_rel)}`;
  const bodySig = JSON.stringify([
    j.title || "",
    j.submitter || "",
    j.created_at || "",
    isNew,
    subUrl,
    cleanUrl,
    j.linked_dub_id || "",
    Boolean(j.auto_dubbing),
  ]);

  return { track, videoSrc, posterSrc, subUrl, cleanUrl, isNew, trackSig, bodySig };
}

export function renderTrackSwitchHtml(j, track) {
  return `
    ${j.output_subtitled_rel ? `<button type="button" class="track-btn ${track === "sub" ? "active" : ""}" data-jid="${escapeHtml(j.job_id)}" data-track="sub">贴字</button>` : ""}
    <button type="button" class="track-btn ${track === "clean" ? "active" : ""}" data-jid="${escapeHtml(j.job_id)}" data-track="clean">纯净</button>
    ${j.reference_video_rel ? `<button type="button" class="track-btn ${track === "ref" ? "active" : ""}" data-jid="${escapeHtml(j.job_id)}" data-track="ref">原片</button>` : ""}
  `;
}

export function renderDoneBodyHtml(j, vm) {
  const hasLinkedDub = Boolean(j.linked_dub_id);
  return `
    <div class="done-title-row">
      <div style="min-width:0;">
        <div class="done-title" title="${escapeHtml(j.title)}">${escapeHtml(j.title)}${vm.isNew ? `<span class="new-done-badge">刚刚完成</span>` : ""}</div>
        <div class="done-meta">${escapeHtml(j.submitter)} · ${formatTime(j.created_at)}</div>
      </div>
      <div class="done-card-actions">
        <button type="button" class="text-action btn-dub-job" data-jid="${escapeHtml(j.job_id)}" data-dub-id="${escapeHtml(j.linked_dub_id || "")}" style="color:#1d4ed8;font-weight:600;" title="${hasLinkedDub ? "已自动送入视频配音工作台，点击直接修改英文脚本并合成" : "为该成片配欧美真人英文口播或多人对话（保留原产品声）"}">${hasLinkedDub ? "去配音台" : "配音"}</button>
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

export function createDoneCard(j, vm) {
  const card = document.createElement("article");
  card.className = "done-card";
  card.dataset.jid = j.job_id;
  card.dataset.videoSrc = vm.videoSrc;
  card.dataset.posterSrc = vm.posterSrc || "";
  card.dataset.trackSig = vm.trackSig;
  card.dataset.bodySig = vm.bodySig;
  card.innerHTML = `
    <div class="done-video-wrap">
      <video ${vm.videoSrc ? `src="${escapeHtml(vm.videoSrc)}"` : ""} controls playsinline preload="none"></video>
      <div class="done-video-notice hidden"></div>
      <div class="track-switch">${renderTrackSwitchHtml(j, vm.track)}</div>
    </div>
    <div class="done-body">${renderDoneBodyHtml(j, vm)}</div>
  `;
  const vid = card.querySelector("video");
  if (vid) attachSafeVideoPoster(vid, vm.posterSrc || "");
  return card;
}

export function updateDoneCard(card, j, vm, { warmNow = false } = {}) {
  // 仅当视频地址实际变化（如手动切换贴字/纯净/原片，或任务重跑后更新）时才更新 <video>，绝不中断正在播放的视频
  if (card.dataset.videoSrc !== vm.videoSrc) {
    const video = card.querySelector("video");
    const notice = card.querySelector(".done-video-notice");
    if (notice) {
      notice.classList.add("hidden");
      notice.innerHTML = "";
    }
    card.dataset.videoSrc = vm.videoSrc;
    card.dataset.posterSrc = vm.posterSrc || "";
    if (video) {
      const wasPlaying = !video.paused && !video.ended;
      video.removeAttribute("poster");
      if (vm.videoSrc) {
        video.preload = wasPlaying || warmNow ? "auto" : "none";
        video.src = vm.videoSrc;
        attachSafeVideoPoster(video, vm.posterSrc || "");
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

export function releaseCardMedia(card) {
  const video = card.querySelector("video");
  if (video) {
    video.pause();
    video.removeAttribute("src");
    video.load();
  }
}

export function syncDoneOwnerOptions() {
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

export function renderDonePagination(totalItems, totalPages, startIdx, endIdx) {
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

export function renderDoneGrid(allDone) {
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

export function buildActiveRowParts(j, bucket = "running") {
  const st = getStatusInfo(j);
  const modeText = j.mode === "remix" ? "去重二创" : "纯换品";
  const thumbVer = encodeURIComponent(j.updated_at || j.created_at || "1");
  const thumb = j.product_image_rel
    ? `<img class="mini-thumb" src="/remake-files/${j.job_id}/${j.product_image_rel}?v=${thumbVer}" alt="" decoding="async" loading="lazy" />`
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
        ${j.auto_dubbing ? `<span class="dub-linked-badge" title="成片合成完成后将自动导入视频配音工作台">出片送配音台</span>` : ""}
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

  const topSig = JSON.stringify([j.title, j.mode, j.submitter, j.note, j.status, st.text, st.pct, j.product_image_rel, aheadN, etaMin, bucket, queueMetaText, Boolean(j.auto_dubbing)]);
  return { rowStateCls, topHtml, progressHtml, topSig };
}

export function renderActiveListIncremental(runningJobs, queuedJobs, failedJobs) {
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

export function renderTasksAndDone() {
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
  renderDubLinkedPendingBar();
  // 若正在查看某个任务的素材详情弹窗，仅同步状态文字，不打断视频播放
  syncOpenJobDetailModal();
}

export function renderDetailStatusHtml(job) {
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

export function syncOpenJobDetailModal() {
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

export function openJobDetailModal(jobId) {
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
  const detailVer = encodeURIComponent(job.updated_at || job.created_at || "1");
  const refBaseUrl = job.reference_video_rel ? `/remake-files/${job.job_id}/${job.reference_video_rel}` : "";
  const refUrl = refBaseUrl ? `${refBaseUrl}?v=${detailVer}` : "";
  if (refUrl) {
    const safeName = (job.title || job.job_id).replace(/[\\/:*?"<>|]/g, "_");
    dlLink.href = `${refBaseUrl}?download=1&name=${encodeURIComponent(`${safeName}_参考原片.mp4`)}`;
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
  const prodUrl = job.product_image_rel ? `/remake-files/${job.job_id}/${job.product_image_rel}?v=${detailVer}` : "";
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

export function closeJobDetailModal() {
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

export async function loadJobs() {
  if (!state.user || state.isLoadingJobs) return;
  state.isLoadingJobs = true;
  try {
    let fetched;
    try {
      fetched = await fetchJsonCached("/api/remake/jobs?limit=2000");
    } catch {
      const fallback = await fetchJson("/api/remake/jobs?limit=500");
      fetched = { notModified: false, data: fallback };
    }
    if (fetched.notModified) {
      // ETag 304 零字节短路：后台数据无任何变动时免除 500+ 条列表重算与下拉框重绘；仅在任务队列页刷新耗时秒表
      if (state.view === "tasks" && state.jobs.some((j) => j.status !== "done")) {
        const { runningJobs, queuedJobs, failedJobs } = splitActiveJobs(state.jobs);
        renderActiveListIncremental(runningJobs, queuedJobs, failedJobs);
      }
      return;
    }
    const nextJobs = fetched.data;
    const hasPrev = Object.keys(state.prevStatuses).length > 0;
    let needReloadDubbing = false;
    for (const j of nextJobs) {
      const prev = state.prevStatuses[j.job_id];
      if (hasPrev && prev && prev !== "done" && j.status === "done") {
        state.justFinishedIds.add(j.job_id);
        if (j.auto_dubbing) {
          needReloadDubbing = true;
          showToast(`「${j.title || j.job_id}」制作完成，已自动载入「视频配音」工作台！`);
        } else {
          showToast(`「${j.title || j.job_id}」制作完成，已上架成片库！`);
        }
      }
      state.prevStatuses[j.job_id] = j.status;
    }
    state.jobs = nextJobs;
    renderTasksAndDone();
    if (needReloadDubbing) {
      loadDubbingJobs();
    }
  } catch {
    // silent poll
  } finally {
    state.isLoadingJobs = false;
  }
}

export function bindTasksAndDoneEvents() {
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
  const debouncedDoneSearch = debounce(() => {
    renderDoneGrid(state.jobs.filter((j) => j.status === "done"));
  }, 80);
  $("inpSearchDone").addEventListener("input", (e) => {
    state.searchQuery = e.target.value;
    state.donePage = 1;
    debouncedDoneSearch();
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
          updateDoneCard(card, job, buildDoneCardViewModel(job), { warmNow: true });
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
      openDubbingForRemakeJob(dubBtn.dataset.jid, dubBtn.dataset.dubId || "");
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

  // 鼠标移入或手指触碰视频卡片时立即智能预热当前单条视频流（点击播放 0 延迟秒开，且不挤占整页 12 条连接）
  const handleDoneVideoWarmup = (e) => {
    const card = e.target?.closest?.(".done-card");
    if (!card) return;
    const vid = card.querySelector("video");
    if (vid) warmVideoOnIntent(vid);
  };
  $("doneGrid").addEventListener("pointerover", handleDoneVideoWarmup);
  $("doneGrid").addEventListener("focusin", handleDoneVideoWarmup);
  $("doneGrid").addEventListener("touchstart", handleDoneVideoWarmup, { passive: true });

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
}
