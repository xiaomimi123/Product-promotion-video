import { $, attachSafeVideoPoster, buildPageNumbers, debounce, escapeHtml, fetchJson, formatBytes, formatTime, isAdmin, showToast, state, warmVideoOnIntent } from "./state.js?v=1.29.0";
import { switchView } from "./auth.js?v=1.29.0";
import { getMyDoneJobsForFeedback } from "./feedback.js?v=1.29.0";

/**
 * 板块 2.9：视频配音工坊（本地 Kokoro-82M 真人英文 TTS + UVR5 保原产品声 + AI 看视频写脚本）。
 */

export function getDubVoicesCatalog() {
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

export function renderDubEngineBadge() {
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

export function syncDubSubtabUI() {
  const cur = state.dubSubtab === "gallery" ? "gallery" : "studio";
  document.querySelectorAll(".dub-subtab").forEach((btn) => {
    const isAct = btn.dataset.dubSubtab === cur;
    btn.classList.toggle("active", isAct);
    btn.setAttribute("aria-selected", isAct ? "true" : "false");
  });
  $("dubStudioPane")?.classList.toggle("hidden", cur !== "studio");
  $("dubGalleryPane")?.classList.toggle("hidden", cur !== "gallery");
}

export function switchDubSubtab(tab) {
  state.dubSubtab = tab === "gallery" ? "gallery" : "studio";
  syncDubSubtabUI();
  if (state.dubSubtab === "gallery") {
    renderDubGallery();
  }
}

export function renderDubRemakeJobOptions() {
  const sel = $("selDubRemakeJob");
  if (!sel) return;
  const doneJobs = getMyDoneJobsForFeedback();
  const prev = sel.value;
  const sig = doneJobs.map((j) => `${j.job_id}:${j.title}`).join("|");
  if (sel.dataset.optSig !== sig) {
    sel.dataset.optSig = sig;
    sel.innerHTML = [
      `<option value="">点击选择成片库视频（优先纯净版方便叠英文字幕）</option>`,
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

export function readDubLinesFromDom() {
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

export function renderDubGlobalVoiceSelect() {
  const sel = $("selDubGlobalVoice");
  if (!sel) return;
  const voices = getDubVoicesCatalog();
  const sig = voices.map((v) => `${v.id}:${v.label}`).join("|");
  if (sel.dataset.optSig !== sig) {
    sel.dataset.optSig = sig;
    sel.innerHTML = voices
      .map((v) => `<option value="${escapeHtml(v.id)}">主音色：${escapeHtml(v.label)}</option>`)
      .join("");
  }
  const firstVoice = state.dubDraftLines?.[0]?.voice || "af_heart";
  if (voices.some((v) => v.id === firstVoice)) {
    sel.value = firstVoice;
  }
}

export function syncDubImportCardVisibility() {
  const form = $("dubCreateForm");
  const topBar = $("dubTopProjectBar");
  const btnToggle = $("btnToggleDubImport");
  const hasActive = Boolean(state.dubActiveId);
  const myDrafts = (state.dubJobs || []).filter(
    (j) => j.status === "draft" && (!isAdmin() || j.owner_user_id === state.user?.user_id)
  );
  const showTopBar = hasActive || myDrafts.length > 0;
  topBar?.classList.toggle("hidden", !showTopBar);
  const showImportForm = !hasActive || Boolean(state.dubImportExpanded);
  form?.classList.toggle("hidden", !showImportForm);
  if (btnToggle) {
    btnToggle.textContent = showImportForm && hasActive ? "收起导入面板" : "+ 导入其他视频";
  }
}

export function syncDubMixSummaryUI() {
  const sumEl = $("dubMixSummaryText");
  const detailEl = $("dubMixDetail");
  const toggleLbl = $("dubMixToggleLabel");
  const toggleBtn = $("btnToggleDubMix");
  const bgVal = $("selDubMixBgMode")?.value || "keep_all";
  const duckVal = $("selDubDuckLevel")?.value || "medium";
  const burn = $("chkDubBurnSubs")?.checked !== false;
  const bgMap = {
    keep_all: "保留原产品声",
    strip_vocals: "UVR5 去旧人声留产品声",
    mute_bg: "静音原声",
  };
  const duckMap = {
    light: "轻度闪避",
    medium: "柔和闪避",
    strong: "强力闪避",
    none: "不闪避",
  };
  if (sumEl) {
    const duckPart = bgVal === "mute_bg" ? "" : `（${duckMap[duckVal] || "柔和闪避"}）`;
    sumEl.textContent = `${bgMap[bgVal] || "保留原产品声"}${duckPart} · ${burn ? "烧录英文字幕" : "不烧录字幕"}`;
  }
  const open = Boolean(state.dubMixExpanded);
  detailEl?.classList.toggle("hidden", !open);
  if (toggleLbl) toggleLbl.textContent = open ? "收起" : "展开微调";
  if (toggleBtn) toggleBtn.setAttribute("aria-expanded", open ? "true" : "false");
}

export function renderDubLinesEditor() {
  const list = $("dubLinesList");
  const empty = $("dubLinesEmpty");
  const cnt = $("dubLinesCount");
  if (!list || !empty) return;
  const lines = state.dubDraftLines || [];
  if (cnt) cnt.textContent = String(lines.length);
  renderDubGlobalVoiceSelect();
  if ($("btnToggleDubLineAdv")) {
    $("btnToggleDubLineAdv").textContent = state.dubLineAdvOpen ? "收起时间/角色微调" : "时间/角色微调";
  }
  if (!lines.length) {
    list.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");
  const voices = getDubVoicesCatalog();
  const distinctSpeakers = new Set(lines.map((l) => (l.speaker || "Host").trim()));
  const multiSpeaker = distinctSpeakers.size > 1;
  const advCls = state.dubLineAdvOpen ? "" : "hidden";

  list.innerHTML = lines
    .map((ln, idx) => {
      const voiceOpts = voices
        .map(
          (v) =>
            `<option value="${escapeHtml(v.id)}" ${v.id === (ln.voice || "af_heart") ? "selected" : ""}>${escapeHtml(v.label)}</option>`
        )
        .join("");
      const spTag = multiSpeaker ? ` · ${escapeHtml(ln.speaker || "Host")}` : "";
      const timeTag = `${Number(ln.start_sec || 0).toFixed(1)}s`;
      return `
        <div class="dub-line-row" data-line-idx="${idx}">
          <div class="dub-line-adv-row ${advCls}">
            <label class="muted-small">角色</label>
            <input type="text" class="dub-line-speaker" maxlength="20" value="${escapeHtml(ln.speaker || "Host")}" placeholder="角色名" />
            <select class="dub-line-voice" aria-label="单句配音音色">${voiceOpts}</select>
            <label class="muted-small">开始(s)</label>
            <input type="number" class="dub-line-num-inp dub-line-start" min="0" step="0.1" value="${Number(ln.start_sec || 0).toFixed(1)}" />
            <label class="muted-small">语速</label>
            <input type="number" class="dub-line-num-inp dub-line-speed" min="0.75" max="1.45" step="0.05" value="${Number(ln.speed || 1.0).toFixed(2)}" />
          </div>
          <div class="dub-line-simple-row">
            <span class="dub-line-badge" title="点击右上角「时间/角色微调」可单独调整本句秒数与角色">L${String(idx + 1).padStart(2, "0")} · ${timeTag}${spTag}</span>
            <textarea class="dub-line-text" rows="1" maxlength="360" placeholder="输入地道英文带货台词...">${escapeHtml(ln.text || "")}</textarea>
            <div class="dub-line-simple-actions">
              <button type="button" class="btn-secondary btn-xs btn-dub-preview-line" data-line-idx="${idx}" title="0.5 秒本地试听本句真人声音">试听</button>
              <button type="button" class="text-action danger btn-dub-del-line" data-line-idx="${idx}" title="删除本句">×</button>
            </div>
          </div>
        </div>
      `;
    })
    .join("");
}

export function syncDubPlayerVideo(job) {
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
  const ver = `?v=${encodeURIComponent(job.updated_at || job.created_at || "1")}`;
  const url = rel ? `/dubbing-files/${job.dub_id}/${rel}${ver}#t=0.05` : "";
  const posterUrl = rel ? `/dubbing-files/${job.dub_id}/posters/dub_${state.dubActiveTrack === "out" && hasOut ? "out" : "src"}.jpg${ver}` : "";
  if (vid.dataset.curUrl !== url) {
    vid.dataset.curUrl = url;
    vid.removeAttribute("poster");
    if (url) {
      vid.preload = "metadata";
      vid.src = url;
      attachSafeVideoPoster(vid, posterUrl);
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

export function openDubbingProjectInEditor(job, { forceReloadLines = false } = {}) {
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
              `<button type="button" class="dub-peak-chip" data-peak-start="${Number(p.start_sec).toFixed(2)}" title="点击跳至 ${Number(p.start_sec).toFixed(1)}s 试听此段产品原声（峰值 ${p.peak_db} dBFS，建议留白透出产品声）">峰值 ${Number(p.start_sec).toFixed(1)}~${Number(p.end_sec).toFixed(1)}s</button>`
          )
          .join("")
      : `<span class="muted-small">无明显高能瞬态峰值，全段均可自然排布台词</span>`;
  }

  if (switched) {
    state.dubImportExpanded = false;
  }
  if (switched || forceReloadLines) {
    state.dubDraftLines = Array.isArray(job.lines) ? job.lines.map((x) => ({ ...x })) : [];
    state.dubDirty = false;
    state.dubActiveTrack = job.status === "done" && job.output_video_rel ? "out" : "src";
    if ($("inpDubProductBrief")) $("inpDubProductBrief").value = job.product_brief || "";
    if ($("selDubMixBgMode")) $("selDubMixBgMode").value = job.bg_mode || "keep_all";
    if ($("selDubDuckLevel")) $("selDubDuckLevel").value = job.duck_level || "medium";
    if ($("inpDubVoiceVol")) $("inpDubVoiceVol").value = String(job.voice_volume ?? 1.15);
    if ($("lblDubVoiceVol")) $("lblDubVoiceVol").textContent = Number(job.voice_volume ?? 1.15).toFixed(2);
    if ($("inpDubBgVol")) $("inpDubBgVol").value = String(job.bg_volume ?? 1.0);
    if ($("lblDubBgVol")) $("lblDubBgVol").textContent = Number(job.bg_volume ?? 1.0).toFixed(2);
    if ($("chkDubBurnSubs")) $("chkDubBurnSubs").checked = job.burn_subtitles !== false;
    if ($("selDubScriptStyle")) $("selDubScriptStyle").value = job.script_style || "solo_hook";
    if ($("dubAutoSaveStatus")) $("dubAutoSaveStatus").textContent = "修改自动保存";
    renderDubLinesEditor();
  }
  syncDubMixSummaryUI();
  syncDubImportCardVisibility();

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

export function renderDubLinkedPendingBar() {
  const bar = $("dubLinkedPendingBar");
  const navBadge = $("navDubbingBadge");
  const myUid = state.user?.user_id || "";
  const pendingRemakes = (state.jobs || []).filter(
    (j) =>
      j.auto_dubbing &&
      j.status !== "done" &&
      j.status !== "failed" &&
      (!isAdmin() || !myUid || j.owner_user_id === myUid)
  );
  const allDubs = state.dubJobs || [];
  const activeDubCount = allDubs.filter((j) => j.status === "rendering" || j.script_status === "generating").length;
  const linkedDraftCount = allDubs.filter(
    (j) =>
      j.status === "draft" &&
      Boolean(j.source_remake_job_id) &&
      (!isAdmin() || !myUid || j.owner_user_id === myUid)
  ).length;
  const badgeTotal = activeDubCount + linkedDraftCount + pendingRemakes.length;
  if (navBadge) {
    navBadge.textContent = String(badgeTotal);
    navBadge.classList.toggle("hidden", badgeTotal === 0);
  }
  if (!bar) return;
  if (!pendingRemakes.length) {
    bar.classList.add("hidden");
    bar.innerHTML = "";
    return;
  }
  const statusLabels = {
    queued_preprocess: "排队切镜",
    preprocessing: "自动切镜中",
    waiting_analysis: "排队拉片",
    analyzing: "智能体拉片中",
    queued_render: "排队等渲染",
    generating: "双卡渲染中",
    compositing: "精修合成中",
  };
  const pills = pendingRemakes
    .slice(0, 5)
    .map((j) => {
      const stTxt = statusLabels[j.status] || j.status;
      const shotPct =
        j.shots_total > 0 ? ` ${j.shots_done || 0}/${j.shots_total}镜` : "";
      return `<span class="dub-pending-pill"><span class="live-spinner" style="width:11px;height:11px;border-width:1.8px;"></span><span>${escapeHtml(j.title || j.job_id)}（${escapeHtml(stTxt)}${escapeHtml(shotPct)}）</span></span>`;
    })
    .join("");
  bar.classList.remove("hidden");
  bar.innerHTML = `
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
      <strong>已联动等待复刻出片（${pendingRemakes.length}）：</strong>
      <div class="dub-pending-link-chips">${pills}</div>
      <span class="muted-small">出片后将自动载入下方工作台并写好英文脚本初稿，方便直接试听改词</span>
    </div>
    <button type="button" class="link-btn" data-go-remake-tasks="1">查看渲染进度 →</button>
  `;
}

export function renderDubGallery() {
  const list = $("dubJobList");
  const empty = $("dubEmpty");
  const cntTag = $("dubCountTag");
  if (!list || !empty) return;

  const allJobs = state.dubJobs || [];
  renderDubLinkedPendingBar();

  // 未合成草稿只展示在「+ 配音制作台」顶部切换条中，绝不污染「配音成片库」
  const draftJobs = allJobs.filter((j) => j.status === "draft" && (!isAdmin() || j.owner_user_id === state.user?.user_id));
  const draftBar = $("dubDraftBar");
  if (draftBar) {
    if (!draftJobs.length) {
      draftBar.innerHTML = `<span class="muted-small">当前正在编辑已合成项目</span>`;
    } else {
      draftBar.innerHTML =
        `<span style="font-weight:600;color:#334155;">待合成项目（${draftJobs.length}）：</span>` +
        draftJobs
          .slice(0, 8)
          .map((d) => {
            const linkedPrefix = d.source_remake_job_id ? "[联动] " : "";
            const lineBadge =
              d.script_status === "generating"
                ? "AI写词中..."
                : `${(d.lines || []).length}句`;
            return `<span class="dub-draft-chip ${d.dub_id === state.dubActiveId ? "active" : ""}" data-dub-draft-open="${escapeHtml(d.dub_id)}" title="点击切换编辑该视频的英文脚本"><span>${linkedPrefix}${escapeHtml(d.title || d.dub_id)} · ${lineBadge}</span><button type="button" class="dub-draft-del" data-dub-draft-del="${escapeHtml(d.dub_id)}" title="删除草稿">×</button></span>`;
          })
          .join("");
    }
  }
  syncDubImportCardVisibility();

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
    list.dataset.renderSig = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  const sig = `${state.dubPage}|${pageItems.map((j) => `${j.dub_id}:${j.status}:${j.updated_at || ""}:${(j.lines || []).length}`).join(";")}`;
  if (list.dataset.renderSig === sig) {
    return;
  }
  list.dataset.renderSig = sig;

  const bgLabels = { keep_all: "保留全部原声", strip_vocals: "UVR5去人声留产品声", mute_bg: "静音原声" };
  list.innerHTML = pageItems
    .map((j) => {
      const hasOut = j.status === "done" && Boolean(j.output_video_rel);
      const vidRel = hasOut ? j.output_video_rel : j.source_video_rel;
      const verKey = encodeURIComponent(j.updated_at || j.created_at || "1");
      const vidUrl = vidRel ? `/dubbing-files/${j.dub_id}/${vidRel}?v=${verKey}` : "";
      const posterUrl = vidRel ? `/dubbing-files/${j.dub_id}/posters/dub_${hasOut ? "out" : "src"}.jpg?v=${verKey}` : "";
      const safeName = (j.title || j.dub_id).replace(/[\\/:*?"<>|]/g, "_");
      const dlUrl = hasOut
        ? `/dubbing-files/${j.dub_id}/${j.output_video_rel}?download=1&name=${encodeURIComponent(`${safeName}_配音成片.mp4`)}`
        : "";
      return `
        <article class="done-card" data-dub-id="${escapeHtml(j.dub_id)}" data-poster-url="${escapeHtml(posterUrl)}">
          <div class="done-video-wrap">
            <video ${vidUrl ? `src="${escapeHtml(vidUrl)}"` : ""} controls playsinline preload="none"></video>
          </div>
          <div class="done-body">
            <div class="done-title-row">
              <div style="min-width:0;">
                <div class="done-title" title="${escapeHtml(j.title)}">${escapeHtml(j.title)}</div>
                <div class="done-meta" title="${escapeHtml(j.submitter)} · ${formatTime(j.created_at)} · ${(j.lines || []).length}句 · ${bgLabels[j.bg_mode] || "保原声"}">${escapeHtml(j.submitter)} · ${formatTime(j.created_at)} · ${(j.lines || []).length}句 · ${bgLabels[j.bg_mode] || "保原声"}</div>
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
  list.querySelectorAll(".done-card").forEach((card) => {
    const vid = card.querySelector("video");
    if (vid) attachSafeVideoPoster(vid, card.dataset.posterUrl || "");
  });
}

export async function loadDubbingJobs({ forceStatus = false } = {}) {
  if (!state.user) return;
  try {
    const prevActive = state.dubJobs.find((x) => x.dub_id === state.dubActiveId);
    const [jobs, st] = await Promise.all([
      fetchJson("/api/dubbing/jobs?limit=2000").catch(() => fetchJson("/api/dubbing/jobs?limit=500")),
      !state.dubStatus || forceStatus ? fetchJson("/api/dubbing/status") : Promise.resolve(state.dubStatus),
    ]);
    state.dubJobs = Array.isArray(jobs) ? jobs : [];
    state.dubStatus = st || null;
    renderDubEngineBadge();

    // 进入「配音制作台」且尚未选中项目时，自动展开本人最近一条待合成草稿，免去每次刷新后手动点选
    if (
      !state.dubActiveId &&
      !state.dubDismissedAutoOpen &&
      state.view === "dubbing" &&
      state.dubSubtab === "studio"
    ) {
      const myDrafts = state.dubJobs.filter(
        (j) => j.status === "draft" && (!isAdmin() || j.owner_user_id === state.user?.user_id)
      );
      if (myDrafts.length > 0) {
        openDubbingProjectInEditor(myDrafts[0], { forceReloadLines: true });
      }
    }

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

export async function openDubbingForRemakeJob(remakeJobId, linkedDubId = "") {
  let existingDub =
    (linkedDubId && state.dubJobs.find((x) => x.dub_id === linkedDubId)) ||
    (remakeJobId && state.dubJobs.find((x) => x.source_remake_job_id === remakeJobId)) ||
    null;
  if (!existingDub && linkedDubId) {
    await loadDubbingJobs();
    existingDub =
      state.dubJobs.find((x) => x.dub_id === linkedDubId) ||
      (remakeJobId && state.dubJobs.find((x) => x.source_remake_job_id === remakeJobId)) ||
      null;
  }
  if (existingDub) {
    state.dubDismissedAutoOpen = false;
    switchView("dubbing");
    switchDubSubtab("studio");
    openDubbingProjectInEditor(existingDub, { forceReloadLines: true });
    renderDubGallery();
    showToast("已进入该成片的配音工作台，可试听修改英文脚本后一键合成！");
    return;
  }

  state.dubActiveId = "";
  state.dubImportExpanded = true;
  state.dubDismissedAutoOpen = true;
  $("dubEditorWrap")?.classList.add("hidden");
  syncDubImportCardVisibility();
  switchView("dubbing", { preserveDubDismiss: true });
  switchDubSubtab("studio");
  renderDubRemakeJobOptions();
  if ($("selDubRemakeJob")) $("selDubRemakeJob").value = remakeJobId || "";
  const rjob = state.jobs.find((x) => x.job_id === remakeJobId);
  if ($("inpDubProductBrief")) {
    const parts = rjob ? [(rjob.product_size_spec || "").trim(), (rjob.note || "").trim()].filter(Boolean) : [];
    $("inpDubProductBrief").value = parts.join("；");
  }
  showToast("已选中该成片，点击「导入并进入配音台」即可开始配音！");
}

export function bindDubbingEvents() {
  // 视频配音工坊交互事件
  $("btnToggleDubImport")?.addEventListener("click", () => {
    state.dubImportExpanded = !state.dubImportExpanded;
    syncDubImportCardVisibility();
  });
  $("btnToggleDubLineAdv")?.addEventListener("click", () => {
    state.dubDraftLines = readDubLinesFromDom();
    state.dubLineAdvOpen = !state.dubLineAdvOpen;
    renderDubLinesEditor();
  });
  $("btnToggleDubMix")?.addEventListener("click", () => {
    state.dubMixExpanded = !state.dubMixExpanded;
    syncDubMixSummaryUI();
  });
  $("dubLinkedPendingBar")?.addEventListener("click", (e) => {
    if (e.target.closest("[data-go-remake-tasks]")) {
      switchView("tasks");
    }
  });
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
      state.dubImportExpanded = false;
      state.dubDismissedAutoOpen = false;
      if ($("inpDubVideoFile")) $("inpDubVideoFile").value = "";
      $("dubPickedFileHint")?.classList.add("hidden");
      await loadDubbingJobs();
      openDubbingProjectInEditor(created, { forceReloadLines: true });
      showToast("视频已进入配音台，可点 AI 写英文脚本或直接输入台词！");
    } catch (err) {
      showToast(`导入失败：${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "导入并进入配音台";
    }
  });
  $("dubPeaksChips")?.addEventListener("click", (e) => {
    const chip = e.target.closest(".dub-peak-chip[data-peak-start]");
    if (!chip) return;
    const startSec = Number(chip.dataset.peakStart);
    const vid = $("dubPreviewVideo");
    if (!vid || !Number.isFinite(startSec)) return;
    vid.currentTime = Math.max(0, startSec - 0.15);
    vid.play().catch(() => {});
    showToast(`已跳至 ${startSec.toFixed(1)}s 试听原视频产品发声段`);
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
  const buildDubSavePayload = () => ({
    lines: readDubLinesFromDom().filter((x) => x.text),
    bg_mode: $("selDubMixBgMode")?.value || "keep_all",
    duck_level: $("selDubDuckLevel")?.value || "medium",
    voice_volume: Number($("inpDubVoiceVol")?.value || 1.15),
    bg_volume: Number($("inpDubBgVol")?.value || 1.0),
    burn_subtitles: Boolean($("chkDubBurnSubs")?.checked),
    product_brief: $("inpDubProductBrief")?.value.trim() ?? "",
    script_style: $("selDubScriptStyle")?.value || "solo_hook",
  });

  const scheduleDubAutoSave = () => {
    if (!state.dubActiveId) return;
    state.dubDirty = true;
    const statusEl = $("dubAutoSaveStatus");
    if (statusEl) statusEl.textContent = "待自动保存...";
    clearTimeout(state.dubAutoSaveTimer);
    const targetId = state.dubActiveId;
    state.dubAutoSaveTimer = setTimeout(async () => {
      if (!state.dubActiveId || state.dubActiveId !== targetId) return;
      try {
        if (statusEl) statusEl.textContent = "自动保存中...";
        await fetchJson(`/api/dubbing/jobs/${encodeURIComponent(targetId)}/script`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(buildDubSavePayload()),
        });
        if (state.dubActiveId === targetId) {
          state.dubDirty = false;
          if (statusEl) statusEl.textContent = "已自动保存";
        }
      } catch {
        if (statusEl) statusEl.textContent = "自动保存稍后重试";
      }
    }, 850);
  };

  $("selDubGlobalVoice")?.addEventListener("change", (e) => {
    const pickedVoice = e.target.value || "af_heart";
    state.dubDraftLines = readDubLinesFromDom().map((ln) => ({ ...ln, voice: pickedVoice }));
    renderDubLinesEditor();
    scheduleDubAutoSave();
    showToast("已将全篇台词统一切换为新音色");
  });
  for (const id of ["selDubMixBgMode", "selDubDuckLevel", "chkDubBurnSubs"]) {
    $(id)?.addEventListener("change", () => {
      syncDubMixSummaryUI();
      scheduleDubAutoSave();
    });
  }
  $("inpDubVoiceVol")?.addEventListener("change", () => scheduleDubAutoSave());
  $("inpDubBgVol")?.addEventListener("change", () => scheduleDubAutoSave());

  $("btnDubAddLine")?.addEventListener("click", () => {
    state.dubDraftLines = readDubLinesFromDom();
    const last = state.dubDraftLines[state.dubDraftLines.length - 1];
    const nextStart = last ? Number(last.start_sec || 0) + 2.5 : 0.2;
    const globalVoice = $("selDubGlobalVoice")?.value || last?.voice || "af_heart";
    state.dubDraftLines.push({
      line_id: `L${String(state.dubDraftLines.length + 1).padStart(2, "0")}`,
      speaker: last?.speaker || "Host",
      voice: globalVoice,
      start_sec: Number(nextStart.toFixed(1)),
      speed: 1.05,
      volume: 1.0,
      text: "",
    });
    state.dubDirty = true;
    renderDubLinesEditor();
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
    scheduleDubAutoSave();
  });
  $("dubLinesList")?.addEventListener("change", () => {
    scheduleDubAutoSave();
  });
  $("dubLinesList")?.addEventListener("click", async (e) => {
    const delBtn = e.target.closest(".btn-dub-del-line");
    if (delBtn) {
      state.dubDraftLines = readDubLinesFromDom();
      const idx = Number(delBtn.dataset.lineIdx);
      if (Number.isFinite(idx) && idx >= 0 && idx < state.dubDraftLines.length) {
        state.dubDraftLines.splice(idx, 1);
        renderDubLinesEditor();
        scheduleDubAutoSave();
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
          state.dubDismissedAutoOpen = true;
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
  const debouncedDubSearch = debounce(() => renderDubGallery(), 80);
  $("inpSearchDub")?.addEventListener("input", (e) => {
    state.dubQuery = e.target.value || "";
    state.dubPage = 1;
    debouncedDubSearch();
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
  const handleDubVideoWarmup = (e) => {
    const card = e.target?.closest?.(".done-card");
    const vid = card?.querySelector("video");
    if (vid) warmVideoOnIntent(vid);
  };
  $("dubJobList")?.addEventListener("pointerover", handleDubVideoWarmup);
  $("dubJobList")?.addEventListener("focusin", handleDubVideoWarmup);
  $("dubJobList")?.addEventListener("touchstart", handleDubVideoWarmup, { passive: true });
  $("dubJobList")?.addEventListener(
    "play",
    (e) => {
      if (e.target.tagName !== "VIDEO") return;
      $("dubJobList")
        .querySelectorAll("video")
        .forEach((v) => {
          if (v !== e.target && !v.paused) v.pause();
        });
    },
    true
  );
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
}
