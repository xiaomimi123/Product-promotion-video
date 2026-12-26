/* 本地 Web 审查工作台交互脚本（零框架构建依赖） */

const FRONTEND_VERSION = "1.21.0";

const BEAT_LABELS = {
  hook: "黄金钩子",
  setup: "剧情铺垫",
  meme: "流行玩梗",
  twist: "神反转",
  soft_pitch: "丝滑软植入",
  cta: "引导转化",
};

const ASSET_LABELS = {
  character: "人物",
  product: "产品",
  scene: "场景",
  blender_blockout: "Blender白模",
};

let state = {
  projects: [],
  audioLibrary: { bgm: [], sfx: [] },
  ttsProviders: [],
  h3: { configured: false, presets: {} },
  currentProjectId: null,
  project: null,
};

const $ = (id) => document.getElementById(id);

function showToast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.add("hidden"), 2600);
}

async function api(url, opts = {}) {
  const resp = await fetch(url, opts);
  const text = await resp.text();
  let data = {};
  try { data = text ? JSON.parse(text) : {}; } catch { data = { detail: text }; }
  if (!resp.ok) {
    throw new Error(data.detail || `请求失败 (${resp.status})`);
  }
  return data;
}

function fileUrl(projectId, relPath) {
  if (!relPath) return "";
  return `/files/${encodeURIComponent(projectId)}/${relPath.split("/").map(encodeURIComponent).join("/")}`;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

async function copyText(text, label = "提示词") {
  if (!text) {
    showToast(`${label}为空`);
    return;
  }
  try {
    await navigator.clipboard.writeText(text);
    showToast(`已复制${label}`);
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
    showToast(`已复制${label}`);
  }
}

function openLightbox(src) {
  $("lightboxImg").src = src;
  $("modalLightbox").classList.remove("hidden");
}

function setTaskBanner(running, text) {
  const banner = $("taskBanner");
  if (!text) {
    banner.classList.add("hidden");
    return;
  }
  banner.classList.remove("hidden");
  $("taskSpinner").classList.toggle("hidden", !running);
  $("taskText").textContent = text;
}

async function pollTask(taskId, onDone) {
  while (true) {
    await new Promise((r) => setTimeout(r, 900));
    const t = await api(`/api/tasks/${taskId}`);
    setTaskBanner(t.status === "running", t.detail);
    if (t.status === "done") {
      showToast(t.detail);
      setTimeout(() => setTaskBanner(false, ""), 3500);
      if (onDone) await onDone(t);
      return;
    }
    if (t.status === "failed") {
      showToast(`失败：${t.detail}`);
      return;
    }
  }
}

async function loadMeta(preferProjectId = null) {
  const meta = await api("/api/meta");
  state.projects = meta.projects || [];
  state.audioLibrary = meta.audio_library || { bgm: [], sfx: [] };
  state.ttsProviders = meta.tts_providers || [];
  state.h3 = meta.h3 || { configured: false, presets: {} };

  const btnH3 = $("btnProbeH3");
  if (btnH3 && !btnH3.dataset.probed) {
    btnH3.textContent = state.h3.configured ? "探测副机 H3 状态" : "副机 H3：未配 Key";
  }

  const sel = $("projectSelect");
  sel.innerHTML = "";
  if (state.projects.length === 0) {
    sel.innerHTML = `<option value="">（暂无项目）</option>`;
    state.currentProjectId = null;
    state.project = null;
    $("emptyState").classList.remove("hidden");
    $("projectContent").classList.add("hidden");
    $("studioSidebar").classList.add("hidden");
    return;
  }

  for (const p of state.projects) {
    const opt = document.createElement("option");
    opt.value = p.project_id;
    opt.textContent = `${p.title} (${p.clips_ready}/${p.shot_count}镜)`;
    sel.appendChild(opt);
  }

  const chosen =
    preferProjectId && state.projects.some((p) => p.project_id === preferProjectId)
      ? preferProjectId
      : state.currentProjectId && state.projects.some((p) => p.project_id === state.currentProjectId)
        ? state.currentProjectId
        : state.projects[0].project_id;

  sel.value = chosen;
  await loadProject(chosen);
}

async function loadProject(projectId, { skipIfUnchanged = false } = {}) {
  if (!projectId) return;
  const proj = await api(`/api/projects/${encodeURIComponent(projectId)}`);
  if (
    skipIfUnchanged &&
    state.currentProjectId === projectId &&
    state.project &&
    JSON.stringify(state.project) === JSON.stringify(proj)
  ) {
    return;
  }
  state.currentProjectId = projectId;
  state.project = proj;

  $("emptyState").classList.add("hidden");
  $("projectContent").classList.remove("hidden");
  $("studioSidebar").classList.remove("hidden");

  renderProjectHeader(proj);
  renderAssets(proj);
  renderShots(proj);
  renderSidebar(proj);
}

function renderProjectHeader(proj) {
  $("badgeMode").textContent = proj.mode === "reference_remake" ? "爆款拉片二创" : "卖点原创";
  $("badgeAspect").textContent = proj.aspect_ratio === "16:9" ? "16:9 横屏" : "9:16 竖屏";
  $("projTitle").textContent = proj.title;

  const clipsReady = proj.shots.filter((s) => s.candidates && s.candidates.length > 0).length;
  const audioReady = proj.shots.filter((s) => s.audio_path || s.audio_mode === "keep_video_audio" || s.audio_mode === "mute").length;
  $("statShots").textContent = `${proj.shots.length} 镜`;
  $("statClips").textContent = `片段 ${clipsReady}/${proj.shots.length}`;
  $("statAudio").textContent = `音轨 ${audioReady}/${proj.shots.length}`;
  $("shotCountTitle").textContent = proj.shots.length;

  $("inpProductBrief").value = proj.product_brief || "";
  $("inpHookStrategy").value = proj.hook_strategy || "";
  $("inpCompliance").value = proj.compliance_notes || "";

  const refBox = $("refSummaryBox");
  if (proj.reference && proj.reference.source_video) {
    refBox.classList.remove("hidden");
    $("refMetaInfo").textContent = `${proj.reference.width}×${proj.reference.height} · ${proj.reference.duration_sec}s · 切出 ${proj.reference.shots.length} 个参考镜`;
    $("refTranscriptPreview").textContent = proj.reference.full_transcript || "（无语音转写）";
    const btnSheet = $("btnViewContactSheet");
    btnSheet.classList.toggle("hidden", !proj.reference.contact_sheet);
    btnSheet.onclick = () => openLightbox(fileUrl(proj.project_id, proj.reference.contact_sheet));
  } else {
    refBox.classList.add("hidden");
  }
}

function renderAssets(proj) {
  const grid = $("assetsGrid");
  if (!proj.assets || proj.assets.length === 0) {
    grid.innerHTML = `<p class="muted">暂无资产图。可点击右上角“+ 添加资产图”，或在对话里让我帮你生成主角定妆图与产品图。</p>`;
    return;
  }
  grid.innerHTML = proj.assets.map((a) => {
    const imgUrl = a.image_path ? fileUrl(proj.project_id, a.image_path) : "";
    return `
      <div class="asset-card">
        ${imgUrl ? `<img class="asset-thumb" src="${imgUrl}" alt="${escapeHtml(a.name)}" onclick="openLightbox('${imgUrl}')" />` : `<div class="asset-thumb" style="display:flex;align-items:center;justify-content:center;font-size:11px;color:#64748b;">无图</div>`}
        <div class="asset-info">
          <div>
            <span class="pill">${ASSET_LABELS[a.asset_type] || a.asset_type}</span>
            <h4>${escapeHtml(a.name)}</h4>
            <div class="asset-tags">${escapeHtml(a.prompt_tags || a.description || "")}</div>
          </div>
          <div class="asset-actions">
            ${a.prompt_tags ? `<button class="btn btn-xs btn-ghost" onclick='copyText(${JSON.stringify(a.prompt_tags)}, "资产特征词")'>复制词</button>` : ""}
            ${imgUrl ? `<a class="btn btn-xs btn-secondary" href="${imgUrl}" download>下载原图</a>` : ""}
          </div>
        </div>
      </div>
    `;
  }).join("");
}

function renderShots(proj) {
  const list = $("shotsList");
  const shots = [...(proj.shots || [])].sort((a, b) => a.order - b.order);
  if (shots.length === 0) {
    list.innerHTML = `<div class="panel"><p class="muted">当前项目还没有分镜。你可以在对话里告诉我产品卖点让我直接写出完整分镜，或点击上方“+ 新增分镜”。</p></div>`;
    return;
  }

  const sfxOptions = [
    `<option value="auto">音效：自动按节拍</option>`,
    `<option value="none">音效：无</option>`,
    ...(state.audioLibrary.sfx || []).map((f) => `<option value="${escapeHtml(f)}">${escapeHtml(f)}</option>`),
  ].join("");

  list.innerHTML = shots.map((s) => {
    const selectedClip = (s.candidates || []).find((c) => c.clip_id === s.selected_clip_id) || (s.candidates || []).slice(-1)[0];
    const hasClip = Boolean(selectedClip);
    const ffUrl = s.first_frame_image ? fileUrl(proj.project_id, s.first_frame_image) : "";
    const refUrl = s.reference_frame_path ? fileUrl(proj.project_id, s.reference_frame_path) : "";
    const blockoutUrl = s.blender_blockout_image ? fileUrl(proj.project_id, s.blender_blockout_image) : "";
    const audioUrl = s.audio_path ? fileUrl(proj.project_id, s.audio_path) : "";
    const clipUrl = selectedClip ? fileUrl(proj.project_id, selectedClip.file_path) : "";
    const isClipImage = selectedClip && /\.(png|jpg|jpeg|webp|bmp)$/i.test(selectedClip.file_path);

    return `
      <article class="shot-card ${hasClip ? "has-clip" : "missing-clip"}" data-shot-id="${escapeHtml(s.shot_id)}">
        <div class="shot-head">
          <div class="shot-head-left">
            <span class="shot-id">${escapeHtml(s.shot_id)}</span>
            <select class="select-input js-shot-field" data-field="beat" style="padding:3px 7px;font-size:12px;">
              ${Object.entries(BEAT_LABELS).map(([k, v]) => `<option value="${k}" ${s.beat === k ? "selected" : ""}>${v}</option>`).join("")}
            </select>
            <span class="beat-badge beat-${escapeHtml(s.beat)}">${BEAT_LABELS[s.beat] || s.beat}</span>
            <span class="pill">${s.shot_type === "real_asset" ? "实拍/产品素材" : "AI 生成镜头"}</span>
            <span class="muted">目标 ${s.audio_duration_sec > 0 ? `${(s.audio_duration_sec + 0.14).toFixed(1)}s（配音驱动）` : `${s.duration_sec}s`}</span>
          </div>
          <div class="shot-head-left">
            <button class="btn btn-xs btn-danger js-delete-shot">删除</button>
          </div>
        </div>

        <div class="shot-body">
          <!-- 左：首帧图 / 参考帧 / Blender白模 -->
          <div class="visual-col">
            <div class="frame-box">
              <div class="frame-label"><span>首帧图</span><span>${ffUrl ? "已就绪" : "待上传"}</span></div>
              ${ffUrl ? `<img src="${ffUrl}" alt="首帧图" onclick="openLightbox('${ffUrl}')" />` : `<div class="frame-placeholder">暂无首帧图</div>`}
              <div class="frame-actions">
                ${ffUrl ? `<a class="btn btn-xs btn-secondary" href="${ffUrl}" download="${escapeHtml(s.shot_id)}_first_frame.png">下载首帧</a>` : ""}
                <label class="btn btn-xs btn-ghost" style="cursor:pointer;">
                  传图<input type="file" accept="image/*" class="hidden js-upload-img" data-kind="first_frame" />
                </label>
              </div>
            </div>

            ${refUrl ? `
              <div class="frame-box">
                <div class="frame-label"><span>原参考帧</span><span>#${s.reference_shot_index || ""}</span></div>
                <img src="${refUrl}" alt="参考帧" style="aspect-ratio:16/10;" onclick="openLightbox('${refUrl}')" />
              </div>` : ""}

            ${blockoutUrl ? `
              <div class="frame-box">
                <div class="frame-label"><span>Blender 白模</span></div>
                <img src="${blockoutUrl}" alt="白模图" style="aspect-ratio:16/10;" onclick="openLightbox('${blockoutUrl}')" />
              </div>` : `
              <label class="btn btn-xs btn-ghost" style="cursor:pointer;">
                + 传 Blender 白模图<input type="file" accept="image/*" class="hidden js-upload-img" data-kind="blockout" />
              </label>`}
          </div>

          <!-- 中：运镜 / 台词 / 双提示词 / 审片批注 -->
          <div class="prompt-col">
            <div class="meta-inline">
              <input type="text" class="js-shot-field" data-field="camera_scale" value="${escapeHtml(s.camera_scale)}" placeholder="景别" title="景别" />
              <input type="text" class="js-shot-field" data-field="camera_movement" value="${escapeHtml(s.camera_movement)}" placeholder="运镜" title="运镜" />
              <input type="text" class="js-shot-field" data-field="speaker" value="${escapeHtml(s.speaker)}" placeholder="说话人" title="说话人" />
              <input type="text" class="js-shot-field" data-field="emotion" value="${escapeHtml(s.emotion)}" placeholder="配音情绪" title="情绪" />
            </div>

            <div>
              <div class="field-head">
                <label>口播台词 & 字幕（用【关键词】自动标亮）</label>
              </div>
              <textarea rows="2" class="js-shot-field" data-field="dialogue">${escapeHtml(s.dialogue)}</textarea>
            </div>

            <div>
              <div class="field-head">
                <label>图生视频提示词（动作 + 运镜 · 推荐喂 MiniMax H3 / Muse）</label>
                <button class="btn btn-xs btn-primary js-copy-field" data-field="i2v_prompt" data-label="图生视频词">一键复制</button>
              </div>
              <textarea rows="2" class="prompt-box i2v js-shot-field" data-field="i2v_prompt">${escapeHtml(s.i2v_prompt)}</textarea>
            </div>

            <div>
              <div class="field-head">
                <label>纯文生视频直出提示词</label>
                <button class="btn btn-xs btn-secondary js-copy-field" data-field="t2v_prompt" data-label="文生视频词">复制</button>
              </div>
              <textarea rows="2" class="prompt-box js-shot-field" data-field="t2v_prompt">${escapeHtml(s.t2v_prompt)}</textarea>
            </div>

            <div>
              <div class="field-head">
                <label>首帧生图提示词（Nano Banana 3 / Agent 生图）</label>
                <button class="btn btn-xs btn-ghost js-copy-field" data-field="first_frame_prompt" data-label="首帧生图词">复制</button>
              </div>
              <textarea rows="2" class="prompt-box js-shot-field" data-field="first_frame_prompt">${escapeHtml(s.first_frame_prompt)}</textarea>
            </div>

            <div>
              <div class="field-head"><label>审片修改批注（写完后在对话里让我按批注改）</label></div>
              <input type="text" class="full js-shot-field" data-field="review_note" value="${escapeHtml(s.review_note)}" placeholder="如：这句台词再夸张点 / 运镜改成急推..." />
            </div>
          </div>

          <!-- 右：副机 H3 一键生成 + 回传生成片段 + 选片裁剪 + 音轨/配音 -->
          <div class="media-col">
            <div class="h3-gen-box">
              <div class="h3-gen-head">
                <span>副机 MiniMax H3 一键生成</span>
                <span class="muted">${state.h3.configured ? "已配 Key" : "未配 .env"}</span>
              </div>
              <div class="h3-gen-grid">
                <select class="select-input js-h3-mode" title="生成模式">
                  <option value="i2v" ${ffUrl ? "selected" : ""}>首帧图生视频 (i2v)</option>
                  <option value="t2v" ${!ffUrl ? "selected" : ""}>纯文生视频 (t2v)</option>
                  <option value="r2v">多图参考主体 (r2v)</option>
                </select>
                <select class="select-input js-h3-frames" title="视频帧数(24fps)">
                  <option value="73">73 帧 (~3.0s)</option>
                  <option value="90">90 帧 (~3.8s)</option>
                  <option value="107">107 帧 (~4.5s)</option>
                  <option value="124" selected>124 帧 (~5.2s)</option>
                </select>
              </div>
              <select class="select-input full js-h3-preset" style="font-size:11px;padding:4px 6px;" title="画质与速度档位">
                <option value="draft">极速试跑 (480p Turbo 4步 · ~36s)</option>
                <option value="hd" selected>高清终稿 (736×1280 25步精绘)</option>
                <option value="fhd">超清精绘 (864×1536 25步)</option>
              </select>
              <button type="button" class="btn btn-xs btn-h3 full js-h3-run" ${!state.h3.configured ? "disabled" : ""}>
                发送到副机 H3 生成并自动挂靠
              </button>
            </div>

            <div class="dropzone js-clip-dropzone">
              <p>拖入生成的视频片段（MP4 / MOV）或实拍产品图</p>
              <label class="btn btn-xs btn-secondary" style="cursor:pointer;">
                选择文件上传<input type="file" accept="video/*,image/*" class="hidden js-upload-clip" />
              </label>
              ${clipUrl ? (isClipImage
                ? `<img class="clip-preview" style="object-fit:contain;" src="${clipUrl}" onclick="openLightbox('${clipUrl}')" />`
                : `<video class="clip-preview" src="${clipUrl}" controls muted playsinline></video>`
              ) : ""}
              ${(s.candidates && s.candidates.length > 0) ? `
                <div class="candidate-chips">
                  ${s.candidates.map((c) => `
                    <button type="button" class="cand-chip ${selectedClip && c.clip_id === selectedClip.clip_id ? "active" : ""} js-select-cand" data-clip-id="${escapeHtml(c.clip_id)}">
                      ${escapeHtml(c.label || c.clip_id)} (${c.duration_sec ? c.duration_sec + "s" : "静图"})
                    </button>
                  `).join("")}
                </div>` : ""}
            </div>

            <div class="audio-panel">
              <div class="mini-grid-2">
                <div>
                  <label>音轨策略</label>
                  <select class="js-shot-field" data-field="audio_mode">
                    <option value="tts_or_upload" ${s.audio_mode === "tts_or_upload" ? "selected" : ""}>使用配音(画面静音)</option>
                    <option value="keep_video_audio" ${s.audio_mode === "keep_video_audio" ? "selected" : ""}>保留视频原声</option>
                    <option value="mix" ${s.audio_mode === "mix" ? "selected" : ""}>配音+低音原声</option>
                    <option value="mute" ${s.audio_mode === "mute" ? "selected" : ""}>纯静音(仅BGM)</option>
                  </select>
                </div>
                <div style="display:flex;align-items:flex-end;">
                  <label class="btn btn-xs btn-secondary full" style="cursor:pointer;">
                    上传外部配音<input type="file" accept="audio/*" class="hidden js-upload-audio" />
                  </label>
                </div>
              </div>
              ${audioUrl ? `<audio src="${audioUrl}" controls preload="none"></audio>` : `<span class="muted">尚未挂靠配音文件</span>`}
            </div>

            <div class="mini-grid-2">
              <div>
                <label>裁开头废帧(秒)</label>
                <input type="number" step="0.1" min="0" class="js-shot-field" data-field="trim_start_sec" value="${s.trim_start_sec || 0}" />
              </div>
              <div>
                <label>裁结尾废帧(秒)</label>
                <input type="number" step="0.1" min="0" class="js-shot-field" data-field="trim_end_sec" value="${s.trim_end_sec || 0}" />
              </div>
              <div>
                <label>切下镜转场</label>
                <select class="js-shot-field" data-field="transition_out">
                  <option value="cut" ${s.transition_out === "cut" ? "selected" : ""}>干脆硬切</option>
                  <option value="flash_white" ${s.transition_out === "flash_white" ? "selected" : ""}>高能闪白</option>
                  <option value="fade" ${s.transition_out === "fade" ? "selected" : ""}>柔和叠化</option>
                </select>
              </div>
              <div>
                <label>节点音效 SFX</label>
                <select class="js-shot-field" data-field="sfx_name">${sfxOptions}</select>
              </div>
            </div>
          </div>
        </div>
      </article>
    `;
  }).join("");

  // 设置每个卡片的 sfx 下拉初始值并绑定事件
  list.querySelectorAll(".shot-card").forEach((card) => {
    const shotId = card.dataset.shotId;
    const shot = shots.find((x) => x.shot_id === shotId);
    const sfxSel = card.querySelector('[data-field="sfx_name"]');
    if (sfxSel && shot) sfxSel.value = shot.sfx_name || "auto";

    // 字段变更自动保存
    card.querySelectorAll(".js-shot-field").forEach((el) => {
      el.addEventListener("change", async () => {
        const field = el.dataset.field;
        let val = el.value;
        if (el.type === "number") val = parseFloat(val) || 0;
        try {
          await api(`/api/projects/${encodeURIComponent(proj.project_id)}/shots/${encodeURIComponent(shotId)}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ [field]: val }),
          });
          showToast(`已保存 ${shotId}`);
          if (field === "beat" || field === "audio_mode") {
            await loadProject(proj.project_id);
          }
        } catch (err) {
          showToast(err.message);
        }
      });
    });

    // 一键发送到副机 MiniMax H3 远程生成并自动挂靠
    const btnH3Run = card.querySelector(".js-h3-run");
    if (btnH3Run) {
      btnH3Run.addEventListener("click", async () => {
        const mode = card.querySelector(".js-h3-mode").value;
        const preset = card.querySelector(".js-h3-preset").value;
        const totalFrames = parseInt(card.querySelector(".js-h3-frames").value, 10) || 124;
        const promptField = mode === "i2v" ? "i2v_prompt" : "t2v_prompt";
        const promptEl = card.querySelector(`[data-field="${promptField}"]`);
        const promptOverride = promptEl ? promptEl.value.trim() : "";

        btnH3Run.disabled = true;
        setTaskBanner(true, `正在提交 ${shotId} 到副机 MiniMax H3 (${mode} · ${preset})...`);
        try {
          const task = await api(
            `/api/projects/${encodeURIComponent(proj.project_id)}/shots/${encodeURIComponent(shotId)}/h3-generate`,
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                mode,
                preset,
                total_frames: totalFrames,
                prompt_override: promptOverride,
              }),
            },
          );
          showToast(`已提交副机 H3 生成 ${shotId}`);
          await pollTask(task.task_id, async () => {
            await loadProject(proj.project_id);
          });
        } catch (err) {
          setTaskBanner(false, "");
          showToast(err.message);
        } finally {
          btnH3Run.disabled = false;
        }
      });
    }

    // 复制提示词
    card.querySelectorAll(".js-copy-field").forEach((btn) => {
      btn.addEventListener("click", () => {
        const field = btn.dataset.field;
        const ta = card.querySelector(`[data-field="${field}"]`);
        copyText(ta ? ta.value : "", btn.dataset.label);
      });
    });

    // 上传视频片段（点击 + 拖拽）
    const uploadClipFile = async (file) => {
      if (!file) return;
      const fd = new FormData();
      fd.append("file", file);
      setTaskBanner(true, `正在上传 ${shotId} 片段并探测画幅...`);
      try {
        await api(`/api/projects/${encodeURIComponent(proj.project_id)}/shots/${encodeURIComponent(shotId)}/clip`, {
          method: "POST",
          body: fd,
        });
        showToast(`${shotId} 片段已上传并选中`);
        await loadProject(proj.project_id);
      } catch (err) {
        showToast(err.message);
      } finally {
        setTaskBanner(false, "");
      }
    };

    const clipInput = card.querySelector(".js-upload-clip");
    clipInput.addEventListener("change", () => uploadClipFile(clipInput.files[0]));

    const dz = card.querySelector(".js-clip-dropzone");
    dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("dragover"); });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", (e) => {
      e.preventDefault();
      dz.classList.remove("dragover");
      if (e.dataTransfer.files && e.dataTransfer.files[0]) {
        uploadClipFile(e.dataTransfer.files[0]);
      }
    });

    // 切换候选片段
    card.querySelectorAll(".js-select-cand").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api(`/api/projects/${encodeURIComponent(proj.project_id)}/shots/${encodeURIComponent(shotId)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ selected_clip_id: btn.dataset.clipId }),
        });
        showToast(`${shotId} 已切换候选版本`);
        await loadProject(proj.project_id);
      });
    });

    // 上传外部配音
    const audioInput = card.querySelector(".js-upload-audio");
    audioInput.addEventListener("change", async () => {
      const file = audioInput.files[0];
      if (!file) return;
      const fd = new FormData();
      fd.append("file", file);
      try {
        await api(`/api/projects/${encodeURIComponent(proj.project_id)}/shots/${encodeURIComponent(shotId)}/audio`, {
          method: "POST",
          body: fd,
        });
        showToast(`${shotId} 配音已上传`);
        await loadProject(proj.project_id);
      } catch (err) {
        showToast(err.message);
      }
    });

    // 上传首帧图 / Blender 白模图
    card.querySelectorAll(".js-upload-img").forEach((inp) => {
      inp.addEventListener("change", async () => {
        const file = inp.files[0];
        if (!file) return;
        const fd = new FormData();
        fd.append("file", file);
        fd.append("kind", inp.dataset.kind);
        try {
          await api(`/api/projects/${encodeURIComponent(proj.project_id)}/shots/${encodeURIComponent(shotId)}/image`, {
            method: "POST",
            body: fd,
          });
          showToast(`${shotId} 图片已更新`);
          await loadProject(proj.project_id);
        } catch (err) {
          showToast(err.message);
        }
      });
    });

    // 删除分镜
    card.querySelector(".js-delete-shot").addEventListener("click", async () => {
      if (!confirm(`确定删除分镜 ${shotId} 吗？`)) return;
      await api(`/api/projects/${encodeURIComponent(proj.project_id)}/shots/${encodeURIComponent(shotId)}`, {
        method: "DELETE",
      });
      showToast(`已删除 ${shotId}`);
      await loadProject(proj.project_id);
    });
  });
}

function renderSidebar(proj) {
  const rs = proj.render_settings;
  $("chkTopBanner").checked = Boolean(rs.top_banner_enabled);
  $("inpTopBanner").value = rs.top_banner_text || "";
  $("chkSubtitle").checked = Boolean(rs.subtitle_enabled);
  $("inpFontSize").value = rs.subtitle_font_size || 62;

  const selBgm = $("selBgm");
  selBgm.innerHTML = `<option value="">（无 BGM）</option>` +
    (state.audioLibrary.bgm || []).map((b) => `<option value="${escapeHtml(b)}">${escapeHtml(b)}</option>`).join("");
  selBgm.value = rs.bgm_path || "";

  $("inpBgmVol").value = rs.bgm_volume ?? 0.22;
  $("lblBgmVol").textContent = `${Math.round((rs.bgm_volume ?? 0.22) * 100)}%`;
  $("chkDucking").checked = Boolean(rs.bgm_ducking);

  const selTts = $("selTtsProvider");
  selTts.innerHTML = (state.ttsProviders || []).map((p) => {
    const tag = p.configured ? "✓" : "未配Key";
    return `<option value="${p.id}">${escapeHtml(p.name)} [${tag}]</option>`;
  }).join("");
  selTts.value = rs.tts_provider || "none";
  updateTtsHint();

  const outWrap = $("outputPreviewWrap");
  const dl = $("btnDownloadOutput");
  if (proj.last_output_video) {
    const ver = proj.updated_at ? `?v=${encodeURIComponent(proj.updated_at)}` : "";
    const url = `${fileUrl(proj.project_id, proj.last_output_video)}${ver}`;
    const existingVideo = outWrap.querySelector("video");
    if (!existingVideo || existingVideo.dataset.srcUrl !== url) {
      outWrap.innerHTML = `<video data-src-url="${escapeHtml(url)}" src="${escapeHtml(url)}" controls playsinline preload="metadata"></video>`;
    }
    dl.href = url;
    dl.classList.remove("hidden");
  } else {
    outWrap.innerHTML = `<p class="muted">尚未合成成片，点击上方按钮一键剪辑。</p>`;
    dl.classList.add("hidden");
  }
}

function updateTtsHint() {
  const curId = $("selTtsProvider").value;
  const info = (state.ttsProviders || []).find((p) => p.id === curId);
  if (!info) return;
  if (curId === "none") {
    $("ttsHint").textContent = "当前为手动上传外部配音模式；配好 .env 后可在此切换 MiniMax / 豆包 / Fish Audio。";
  } else if (info.configured) {
    $("ttsHint").textContent = `${info.name} 已就绪，点击下方按钮即可为未配音分镜批量生成高情感配音。`;
  } else {
    $("ttsHint").textContent = `尚未配置 Key，请在 .env 中填入：${info.missing_env.join(", ")}`;
  }
}

async function saveProjectSettings() {
  if (!state.project) return;
  const rs = {
    ...state.project.render_settings,
    top_banner_enabled: $("chkTopBanner").checked,
    top_banner_text: $("inpTopBanner").value,
    subtitle_enabled: $("chkSubtitle").checked,
    subtitle_font_size: parseInt($("inpFontSize").value, 10) || 62,
    bgm_path: $("selBgm").value,
    bgm_volume: parseFloat($("inpBgmVol").value) || 0.2,
    bgm_ducking: $("chkDucking").checked,
    tts_provider: $("selTtsProvider").value,
  };
  await api(`/api/projects/${encodeURIComponent(state.project.project_id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      product_brief: $("inpProductBrief").value,
      hook_strategy: $("inpHookStrategy").value,
      compliance_notes: $("inpCompliance").value,
      render_settings: rs,
    }),
  });
  state.project.render_settings = rs;
  showToast("项目配置已保存");
}

async function triggerRender() {
  if (!state.project) return;
  await saveProjectSettings();
  const allowPlaceholder = $("chkPlaceholder").checked;
  setTaskBanner(true, "FFmpeg 正在自动对齐剪辑、烧录高亮字幕与混音...");
  try {
    const task = await api(`/api/projects/${encodeURIComponent(state.project.project_id)}/render`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ allow_placeholder: allowPlaceholder }),
    });
    await pollTask(task.task_id, async () => {
      await loadProject(state.project.project_id);
    });
  } catch (err) {
    setTaskBanner(false, "");
    showToast(err.message);
  }
}

async function openStudioChangelog() {
  let info = { version: FRONTEND_VERSION, releases: [] };
  try {
    const resp = await fetch(`/static/version.json?t=${Date.now()}`, { cache: "no-store" });
    if (resp.ok) info = await resp.json();
  } catch {
    // ignore
  }
  const serverVer = info.version || FRONTEND_VERSION;
  const sub = $("studioChangelogSub");
  if (sub) {
    sub.textContent = serverVer !== FRONTEND_VERSION
      ? `当前页面：v${FRONTEND_VERSION} · 最新可用：v${serverVer}（刷新页面生效）`
      : `当前已加载最新版本：v${FRONTEND_VERSION}`;
  }
  const body = $("studioChangelogBody");
  const releases = Array.isArray(info.releases) ? info.releases : [];
  if (body) {
    body.innerHTML = releases.map((rel, idx) => `
      <div class="studio-rel-item">
        <div class="studio-rel-head">
          <strong>v${escapeHtml(rel.version)}</strong>
          ${idx === 0 ? `<span class="pill">最新</span>` : ""}
          ${rel.version === FRONTEND_VERSION ? `<span class="pill pill-mode">当前运行</span>` : ""}
          <span class="studio-rel-date">${escapeHtml(rel.date || "")}</span>
        </div>
        ${rel.title ? `<div class="studio-rel-title">${escapeHtml(rel.title)}</div>` : ""}
        <ul class="studio-rel-list">
          ${(rel.changes || []).map((c) => `<li>${escapeHtml(c)}</li>`).join("")}
        </ul>
      </div>
    `).join("") || `<p class="muted">暂无版本记录。</p>`;
  }
  $("modalChangelog")?.classList.remove("hidden");
}

// ---- 全局事件绑定 ----
function initEvents() {
  const btnVer = $("btnStudioVersion");
  if (btnVer) {
    btnVer.textContent = `v${FRONTEND_VERSION}`;
    btnVer.addEventListener("click", openStudioChangelog);
  }
  $("projectSelect").addEventListener("change", (e) => loadProject(e.target.value));
  $("btnProbeH3").addEventListener("click", async () => {
    const btn = $("btnProbeH3");
    btn.textContent = "探测副机中...";
    btn.classList.remove("btn-h3-online", "btn-h3-offline");
    try {
      const st = await api("/api/h3/status?probe=true");
      btn.dataset.probed = "1";
      if (st.online) {
        const q = (st.queue_running || 0) + (st.queue_pending || 0);
        btn.textContent = `副机 H3 在线(${st.route} ${st.latency_ms}ms · 队列${q})`;
        btn.classList.add("btn-h3-online");
        showToast(`副机 H3 连通：${st.route} · 鉴权${st.auth_ok ? "通过" : "未通过"} · 排队 ${q}`);
      } else {
        btn.textContent = "副机 H3 离线";
        btn.classList.add("btn-h3-offline");
        showToast(st.error || "副机 H3 当前离线或正在升级");
      }
    } catch (err) {
      btn.textContent = "副机 H3 探测失败";
      btn.classList.add("btn-h3-offline");
      showToast(err.message);
    }
  });
  $("btnRefresh").addEventListener("click", () => loadMeta(state.currentProjectId).then(() => showToast("已同步最新本地工程")));

  // 切回浏览器标签时静默同步（仅数据变更时才重绘，避免打断正在播放的视频）
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.currentProjectId) {
      loadProject(state.currentProjectId, { skipIfUnchanged: true }).catch(() => {});
    }
  });

  // 弹窗开关
  $("btnNewProject").addEventListener("click", () => $("modalNewProject").classList.remove("hidden"));
  $("btnIngestRef").addEventListener("click", () => {
    if (!state.currentProjectId) {
      showToast("请先新建或选择一个项目");
      return;
    }
    $("modalIngest").classList.remove("hidden");
  });
  document.querySelectorAll("[data-close]").forEach((el) => {
    el.addEventListener("click", (e) => {
      if (e.target === el || el.tagName === "BUTTON") {
        $(el.dataset.close).classList.add("hidden");
      }
    });
  });

  // 新建项目提交
  $("formNewProject").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      const created = await api("/api/projects", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(Object.fromEntries(fd.entries())),
      });
      $("modalNewProject").classList.add("hidden");
      e.target.reset();
      showToast(`已创建项目：${created.title}`);
      await loadMeta(created.project_id);
    } catch (err) {
      showToast(err.message);
    }
  });

  // 生成示例 Demo
  $("btnCreateDemo").addEventListener("click", async () => {
    setTaskBanner(true, "正在生成 4 镜反转带货完整 Demo 项目...");
    try {
      const demo = await api("/api/projects/demo", { method: "POST" });
      showToast("示例 Demo 已生成，可直接点击“一键合成成片”体验！");
      await loadMeta(demo.project_id);
    } catch (err) {
      showToast(err.message);
    } finally {
      setTaskBanner(false, "");
    }
  });

  // 导入参考视频拉片
  $("formIngest").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.currentProjectId) return;
    const fd = new FormData(e.target);
    fd.set("skip_asr", e.target.skip_asr.checked ? "true" : "false");
    $("modalIngest").classList.add("hidden");
    setTaskBanner(true, "正在上传参考视频并执行物理切镜抽帧...");
    try {
      const task = await api(`/api/projects/${encodeURIComponent(state.currentProjectId)}/reference`, {
        method: "POST",
        body: fd,
      });
      e.target.reset();
      await pollTask(task.task_id, async () => {
        await loadMeta(state.currentProjectId);
      });
    } catch (err) {
      setTaskBanner(false, "");
      showToast(err.message);
    }
  });

  // 资产表单
  $("btnToggleAddAsset").addEventListener("click", () => $("addAssetForm").classList.toggle("hidden"));
  $("addAssetForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.currentProjectId) return;
    const fd = new FormData(e.target);
    try {
      await api(`/api/projects/${encodeURIComponent(state.currentProjectId)}/assets`, {
        method: "POST",
        body: fd,
      });
      e.target.reset();
      $("addAssetForm").classList.add("hidden");
      showToast("资产已添加");
      await loadProject(state.currentProjectId);
    } catch (err) {
      showToast(err.message);
    }
  });

  // 新增分镜
  $("btnAddShot").addEventListener("click", async () => {
    if (!state.currentProjectId) return;
    await api(`/api/projects/${encodeURIComponent(state.currentProjectId)}/shots`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ beat: "setup", dialogue: "新分镜台词" }),
    });
    showToast("已新增分镜");
    await loadProject(state.currentProjectId);
  });

  // 项目摘要 & 包装配置自动保存
  ["inpProductBrief", "inpHookStrategy", "inpCompliance", "chkTopBanner", "inpTopBanner", "chkSubtitle", "inpFontSize", "selBgm", "chkDucking"].forEach((id) => {
    $(id).addEventListener("change", saveProjectSettings);
  });
  $("inpBgmVol").addEventListener("input", () => {
    $("lblBgmVol").textContent = `${Math.round(parseFloat($("inpBgmVol").value) * 100)}%`;
  });
  $("inpBgmVol").addEventListener("change", saveProjectSettings);
  $("selTtsProvider").addEventListener("change", () => {
    updateTtsHint();
    saveProjectSettings();
  });

  // 批量 TTS
  $("btnRunTts").addEventListener("click", async () => {
    if (!state.currentProjectId) return;
    await saveProjectSettings();
    setTaskBanner(true, "正在调用商业 TTS 生成分镜配音...");
    try {
      const res = await api(`/api/projects/${encodeURIComponent(state.currentProjectId)}/tts`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ provider: $("selTtsProvider").value }),
      });
      showToast(`TTS 完成：新生成 ${res.generated.length} 镜`);
      await loadProject(state.currentProjectId);
    } catch (err) {
      showToast(err.message);
    } finally {
      setTaskBanner(false, "");
    }
  });

  // 渲染按钮
  $("btnRenderMain").addEventListener("click", triggerRender);
  $("btnRenderSide").addEventListener("click", triggerRender);
}

window.openLightbox = openLightbox;
window.copyText = copyText;

initEvents();
loadMeta().catch((err) => showToast(err.message));
