# 爆款带货视频复刻与电商多媒体工作台 · AI 工程与创作规范（AGENTS.md）

本仓库的主力生产系统是常驻在 **`http://192.168.0.41:8767`**（Windows 计划任务 `DramaStudioWorkbench8767` + `scripts/workbench_watchdog.ps1` 守护）的**局域网多人协同 AI 电商带货工作台**，同时兼容保留 `/studio`（`8765` 短剧分镜审查台）。

---

## 一、8767 主力工作台架构地图（修改前先对号入座）

| 业务板块 | 后端核心模块 | Web 路由模块 | 前端脚本模块 | 数据与产物目录 |
| --- | --- | --- | --- | --- |
| **员工登录与共享产品库** | `drama_studio/remake_store.py` | `drama_studio/web/routes/auth.py`、`products.py` | `static/js/auth.js`、`products.js` | `projects/remake_jobs/remake_workbench.sqlite3`、`assets/products/` |
| **爆款视频复刻（双 5080 集群）** | `drama_studio/remake_worker.py`、`remake_agent.py`、`h3_client.py` | `drama_studio/web/routes/remake.py` | `static/js/create.js`、`tasks_done.js` | `projects/remake_jobs/<job_id>/` |
| **产品生图工坊（Ego Lite + Flow）** | `drama_studio/image_studio.py`、`scripts/ego_flow_image_runner.mjs` | `drama_studio/web/routes/image_studio.py` | `static/js/image_studio.js` | `projects/image_studio_jobs/<img_job_id>/` |
| **视频配音工坊（本地 CPU 0显存）** | `drama_studio/dubbing.py`（Kokoro-82M + UVR5 ONNX） | `drama_studio/web/routes/dubbing.py` | `static/js/dubbing.js` | `projects/dubbing_jobs/<dub_id>/`、`assets/models/` |
| **成片质检 & 自动修复运维** | `drama_studio/remake_qa.py`、`remake_autofix.py` | `drama_studio/web/routes/feedback.py` | `static/js/feedback.js` | `projects/remake_jobs/autofix_runs/` |
| **Orca 受管 Worker 公共底座** | `drama_studio/orca_worker.py`（**唯一派单与自动关窗入口**） | — | — | `projects/remake_jobs/.orca_coordinator.json` |

### 本机 Windows 开发与命令执行铁律（必读）
1. **防 `drama-studio.exe` 文件锁死**：8767 常驻进程运行期间会锁定 `.venv\Scripts\drama-studio.exe`。在终端或 Worker 中执行 `pytest`、脚本或 CLI 时，**统一加 `--no-sync`**：
   - 跑单测：`uv run --no-sync pytest -q`（日常按板块秒测如 `uv run --no-sync pytest -q tests/test_dubbing.py tests/test_frontend_guard.py`）
   - 装新依赖：`uv pip install <pkg>` 并同步写入 `pyproject.toml`
2. **禁止重复手拼 `orca orchestration worker-start`**：新增或修改任何后台 AI 角色（接单员 / 质检员 / 自动修复员 / 配音脚本员）**必须统一调用 `drama_studio/orca_worker.py`**，严禁在业务模块里另起炉灶拼接 CLI 参数。
3. **交付前强制双门禁（未过红灯严禁报“已完成”）**：
   - **静态硬门禁**：运行 `node scripts/check_frontend_static.mjs`（已内置于 `tests/test_frontend_guard.py`），0.2 秒拦截语法错误、未定义函数调用、ES Module 导入符号/版本号漏升以及拼错的 `$("domId")`；
   - **真浏览器零报错冒烟验收**：凡涉及 `drama_studio/web/` 前后端页面交互改动，交付前必须运行 `uv run --no-sync drama-studio smoke-web`（8767 未重启测静态改动时可加 `--skip-version-check`），确保全页签 `pageErrors / unhandledRejections / consoleErrors / badFetches` 全部为 0；
   - **每次更新必推前端铁律（版本日志 + 在线热重启）**：**任何实质功能升级、优化或缺陷修复（不论改了前端还是仅改后端/提示词/自动修复工单）**，都必须同步递增 `version.json` 并写入前端更新日志（可一键运行 `uv run --no-sync python scripts/bump_frontend_version.py --version <X.Y.Z> --title "..." --change "..."`），且在测试通过后**主动推送到 8767 在线前端**——执行 `uv run --no-sync drama-studio remake-safe-restart --port 8767 --wait-sec 180`（0 活跃任务时立即无损热重启；若有双卡活跃渲染任务则等待空闲自动重启或提示用户，绝不强杀正在渲染的显卡任务）。

---

## 二、全量更新必推前端与 ES 模块防缓存铁律

**凡是本项目的任何实质更新（包括前端交互、后端逻辑、AI 提示词护栏及自动修复运维工单），一律必须同步升级前端版本号并推送到前端更新日志**（由 `tests/test_frontend_guard.py` 与 `scripts/check_frontend_static.mjs` 自动强校验）：

1. **一键同步全套版本号与更新日志**：运行 `uv run --no-sync python scripts/bump_frontend_version.py --version <X.Y.Z> --title "<更新标题>" --change "<更新点1>"`（自动递增 `drama_studio/web/static/version.json`，并同步更新 `remake.html`、`index.html`、`app.js` 及 `static/js/*.js` 全部 `FRONTEND_VERSION` 与 ES Module `?v=<X.Y.Z>` 参数；员工已打开的浏览器页面会在 30 秒内或切回标签页时自动弹出顶部「新版本已推送」刷新横幅）。
2. **前端零 Emoji 视觉规范（硬门禁强校验）**：`remake.html` 与 `static/js/*.js` 页面界面严禁使用任何 Emoji 图形符号（如火箭、喇叭、麦克风、对错号等），统一使用纯文本语义胶囊、状态圆点或与侧边栏一致的极简 SVG 线条图标（由 `scripts/check_frontend_static.mjs` 自动拦截）。
3. **同步全部前端版本号与模块导入后缀**：
   - 更新 `drama_studio/web/static/remake.html` 中 `remake.css?v=<X.Y.Z>`、入口模块 `?v=<X.Y.Z>` 及默认显示文本；
   - 更新 `drama_studio/web/static/index.html` 中 `styles.css?v=<X.Y.Z>`、`app.js?v=<X.Y.Z>` 及默认显示文本；
   - 更新 `FRONTEND_VERSION = "<X.Y.Z>"`（`static/js/state.js` / `remake.js` 与 `app.js`）；
   - **所有原生 ES Module 内部相对导入必须携带当前版本参数**（如 `import { state } from "./state.js?v=<X.Y.Z>";`），彻底杜绝浏览器缓存旧子模块。
4. **同步仓库变更记录**：追加到根目录 `CHANGELOG.md`，并跑通 `uv run --no-sync pytest -q tests/test_frontend_guard.py`。

---

## 三、欧美 TikTok 爆款视频复刻与 MiniMax H3 护栏（完整 SOP 见 `.agents/skills/tiktok-rv2v-remake/SKILL.md`）

1. **主力出片选 `rv2v` 25 步 HD，绝不拿 `draft` 4 步直出交付**：
   - 有爆款参考视频时，以原片切片作 `source_video` + 纯净无水印单品模具图（及 `remix` 浅灰棚拍底 `#E6E6E6` 角色/宠物定妆图）走副机 INT8 `rv2v`（`736×1280`，25 步精绘，关 Turbo）；
   - 产品完全出画的空镜、或提单备注明确要求「沿用参考原片中的产品/不换产品」的镜头，设 `reference_images: []` 自动路由至 H3 原生 `v2v`；双形态/变形玩具在闭合外壳初始镜严禁强挂单张展开态成品图；`<1.15s` 超短快切镜对齐 `22` 帧网格并在合成期按源时长裁切无引导尾帧。
2. **产品比例锁死与跨镜模具 100% 恒定**：
   - 所有含 `<Picture 1>` 的镜头在 `subject_definitions` 的 `<Subject 1>` 中必须逐字复用完整的「英文物理尺寸锚点 + 标志性模具结构/纹理/灯环特征」；中远景禁写 `clearly visible` 强迫放大，也严禁写 `sphere silhouette / plain smooth featureless` 抹除模具细节。
3. **原生 `Ref2VA` 6 段英文提示词协议**：
   - 严格按顺序输出：`subject_definitions` → `summary` → `retention_analysis` → `detailed_description` → `overall_soundscape` → `non_diegetic_music: N/A`；
   - 若含原生中文对白，必须原样放入 `<d>[Chinese] 精确中文台词！</d>`；合成时统一叠加轻度 iPhone 锐化与传感器微颗粒滤镜，同时输出「无字幕纯净母版」与「TikTok 顶部英文贴字终稿」。
4. **局域网接单 CLI（方式 B / 受管 Worker）**：
   - 查看待分析单：`uv run --no-sync drama-studio remake-list --status waiting_analysis`
   - 校验并推入双机渲染队列：`uv run --no-sync drama-studio remake-submit-plan <job_id>`

---

## 四、产品生图工坊与视频配音工坊规范

1. **产品生图工坊（Ego Lite -> Google Flow）**：
   - 每条新任务在 Google Flow 自动新建独立项目并以 `ref_<job_id>.jpg` 命名参考图防串品；操作顺序严守「先清输入框 → 挂参考图 → `End + insertText` 追加提示词」，下载统一拉 `=s0` 原图并按文件魔数校准 `.jpg/.png` 后缀；支持选配 `multiview`（3D 多角度四视图 + 一键无损切分 4 单视角）。
2. **视频配音工坊（本地 CPU 0 显存）**：
   - **严禁占用 GPU 显存**：`Kokoro-82M`（12 款欧美真人音色，`espeak-ng-data` 自动镜像至 `%LOCALAPPDATA%\drama_studio_espeak\` 兼容中文路径）与 `UVR5 Kim_Vocal_2.onnx`（纯 `onnxruntime` CPU + `scipy` STFT 量纲补偿，零 PyTorch）全程仅走 `CPUExecutionProvider`，绝不干扰 RTX 5080 上的常驻 MiniMax H3；
   - **草稿与成片隔离**：「+ 配音制作台」导入视频创建的 `draft` 仅暂留制作台内，只有确认话术并点击合成（`rendering`/`done`）才进入「配音成片库」；AI 写词通过 `dubbing-submit-script` CLI 回写并自动避让 `🔊` 产品发声峰值段。

---

## 五、成片质检员（QA Bot）与自动修复运维员（Auto-Fix Bot）规范

1. **成片质检员（详见 `.agents/skills/remake-qa-inspector/SKILL.md`）**：
   - 单票省流铁律：严禁读整条 `.mp4` 或扫项目源码，单轮并行只读 `qa_brief.md`、`plan.json`、产品图、`contact_sheet.jpg` 与 `output_contact_sheet.jpg`；
   - 归入 6 大标准归因（`user_note_overload` / `bad_product_asset` / `bad_reference_video` / `agent_plan_bug` / `model_physics_limit` / `pipeline_bug` / `unknown`），通过 `remake-feedback-report <feedback_id> --file <diagnosis.json>` 回写。
2. **自动修复运维员（详见 `.agents/skills/remake-autofix-engineer/SKILL.md`）**：
   - 默认每日凌晨 `02:30` 自动巡检 `needs_code_fix=true` 且 `is_fixed=false` 工单（工作区有未提交改动自动跳过）；
   - 修复必须补单测并跑通全量 `pytest` + 前端静态检查，全绿后精确 `git add` 提交推送、`remake-feedback-fix` 点亮已修复、`remake-autofix-finish` 归档，并在队列空闲时 `remake-safe-restart`；连续 2~3 轮未绿立即熔断回滚。

---

## 六、Meta Muse Video 1:1 复刻与短剧审查台（`/studio`）附录

1. **Meta Muse Video 工作流（详见 `.agents/skills/meta-muse-video-studio/SKILL.md`）**：
   - 有参考视频必须先跑 `uv run --no-sync python .agents/skills/meta-muse-video-studio/scripts/muse_forensics.py analyze "<video.mp4>" --name "<ascii_slug>"` 量死硬参数，单段 ≤10.0s、整秒档位，剧情说话片必写双引号台词撬开嘴部动作。
2. **短剧分镜审查台（`/studio`，`projects/<project_id>/storyboard.json`）**：
   - 遵循 `drama_studio/models.py` `StoryboardProject` Schema；节拍 `hook → setup → meme → twist → soft_pitch → cta`；台词关键词用 `【】` 包裹高亮，严守广告合规红线（禁“最/第一/100%/稳赚/躺赚”）；仅固定空间多机位连拍或 3D 精准视角时按需调用 Blender MCP 白模参考。
