# Changelog

## 2026-12-12
- **沉淀 Meta Muse Video 1:1 复刻、爆款骨架仿写与原创剧情工作流 Skill 及自动化取证脚本**：
  - 新增 `.agents/skills/meta-muse-video-studio/SKILL.md`：固化 Meta Muse Video 官方能力边界、实拆四步工程法、5 组空洞词物理翻译表、微生理档/强动词档双模板、5 个实测硬坑、4 类不硬磕边界、纯原创剧情脚本扩展规则及定向返工 SOP。
  - 新增 `.agents/skills/meta-muse-video-studio/scripts/muse_forensics.py`：提供 `analyze`（自动 `ffprobe` 量硬数、PySceneDetect 切镜、≤10s 智能分段、跳黑屏纯英文首帧、带时间戳接触表、10% 百分比坐标网格图、16k WAV 能量峰值与 BPM 估算）和 `compare`（原片 vs Muse 成片同秒 10% 网格并排对比图）。
  - 在 `AGENTS.md` 新增第七节入口规范，统一接入工作区流程。
- **新增局域网极简爆款复刻工作台（交单 / 本机分析接单 / 副机串行渲染 / 自动上架下载）**：
  - 扩展 `drama_studio/h3_client.py`：新增 `generate_rv2v`（锁定 `736×1280` 25 步 HD，关 Turbo，带 5xx 退避重试）与 `generate_t2i`（`1024×1024` 9 步定妆图生成）。
  - 新增 `drama_studio/remake_store.py`：基于 SQLite WAL 模式的任务队列与 `RemakePlan` 协议，自动扫描团队常用产品图库，支持崩溃恢复与断点续跑。
  - 新增 `drama_studio/remake_worker.py`：单线程串行后台调度器，优先执行本机自动切镜与 `17k+5` 帧网格裁片（生成 `contact_sheet.jpg` / `analysis_brief.md` / `plan_draft.json`），再严格串行调副机渲染并用 FFmpeg iPhone 光学滤镜导出「无字幕纯净母版」与「TikTok 顶部贴字终稿」。
  - 升级 `drama_studio/web/app.py` 与新增 `drama_studio/web/static/remake.{html,css,js}`：首页 `/` 为局域网极简交单与取片工作台（原短剧审查台保留在 `/studio`）；CLI 新增 `serve --lan`、`remake-list`、`remake-submit-plan`、`remake-run`。
  - 新增 `tests/test_remake_workbench.py` 端到端回归测试覆盖完整交单→切镜→写词入队→副机生成→断点续跑→双母版合成下载闭环。

## 2026-12-11
- **打通副机 MiniMax H3 官方 6 段 `Ref2VA` + `<d>[Chinese]` 原生音画同出中文对白流水线**：
  - 修复 `drama_studio/renderer.py` 中 `_split_subtitle_chunks` 将 `【】` 高亮标记内部标点（如 `【夫君~！】`）劈断导致画面漏出残留括号的 Bug，并补充单元测试（`tests/test_pipeline.py`）。
  - 在 `drama_studio/models.py` 与 `drama_studio/renderer.py` 新增分镜级 `subtitle_start_offset_sec` 字段，支持原生音画镜头前段走位/甩镜后再精准延迟弹出字幕。
  - 加固 `drama_studio/h3_client.py` 长轮询容错：对副机偶发 5xx 或网络抖动自动退避重试，避免中断正在 GPU 渲染的远程任务。
  - 在 `AGENTS.md` 沉淀 MiniMax H3 官方 6 段 `Ref2VA` 原生中文对白与音效协议；完成 `starhouse_pov_emperor` 全片 6 镜原生音画升级并导出终版成片。

## 2026-12-10
- **集成副机 MiniMax H3 远程视频生成网关与 Web 单镜一键生成**：
  - 新增 `drama_studio/h3_client.py`：支持内网优先 + 公网 HTTPS 自动回退、32 倍数分辨率与 `17k+5` 帧数网格自动对齐、`draft(480p Turbo)` / `hd(736×1280 25步)` / `fhd(864×1536 25步)` 三档画质预设、`i2v`/`t2v`/`r2v` 模式提交、长轮询等待与自动下载挂靠分镜候选。
  - 扩展 CLI（`drama-studio h3-status` / `h3-gen`）与 FastAPI 异步任务接口（`/api/h3/status`、`/api/projects/{id}/shots/{shot_id}/h3-generate`）。
  - 升级 Web 审查工作台（`drama_studio/web/static/`）：顶部栏新增副机在线/排队探测按钮，每个分镜卡片新增「副机 MiniMax H3 一键生成」操作面板。
  - 新增全离线 Mock 端到端回归测试覆盖 H3 网关切换、提交、轮询与挂靠。
- **修复拉片本地转写与 Blender 3D 资产落地**：
  - 修复 `drama_studio/analyzer.py` 在 PyAV 19+ 下 `faster-whisper` 传文件路径触发 `metadata_errors` 兼容报错，改为直接传入 16kHz float32 numpy 数组。
  - 建立 `STARHOUSE` 三色冻干咖啡罐 Blender 5.3.0 Cycles 光追 3D 模型与多机位渲染流程。

## 2026-12-09
- **首次搭建 AI 短剧带货创业广告全自动制作流水线（v0.1.0）**：
  - 建立单源工程数据结构与本地存储层（`drama_studio/models.py`、`drama_studio/storage.py`）。
  - 实现爆款参考视频自动拉片预处理（`drama_studio/analyzer.py`：PySceneDetect 切镜 + 首中尾帧与总览接触表 + `faster-whisper` 本地转写）。
  - 实现可插拔商业高情感 TTS 适配器框架（`drama_studio/tts/`：预留 MiniMax Speech / 豆包语音 / Fish Audio 接口）并支持单镜手动上传外部配音与保留原声切换。
  - 实现内置短剧音效库合成器（`drama_studio/sfx_gen.py`）与纯 FFmpeg 全自动剪辑引擎（`drama_studio/renderer.py`：跨模型画幅归一化、静态产品图推镜、配音驱动时长与倍速对齐、硬切/闪白/叠化转场、安全区 `【关键词】` 高亮 ASS 字幕与顶部悬念条、BGM 人声闪避与节点 SFX 混音）。
  - 实现本地零大模型 API 依赖的 FastAPI Web 审查工作台（`drama_studio/web/`）与 CLI（`drama_studio/cli.py`）。
  - 编写 AI 大脑协作操作规范 `AGENTS.md`（及 `CLAUDE.md`）与 `README.md`。
