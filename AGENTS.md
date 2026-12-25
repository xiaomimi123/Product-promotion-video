# AI 短剧带货创业广告流水线 · AI 大脑工作规范（AGENTS.md）

本仓库是一个**人机协同（Agent-Driven）AI 短剧带货创业广告生产工作台**。

- **AI（你）= 创作与多模态大脑**：负责爆款视频拉片拆镜分析、反推提示词、反转热梗剧本创作、镜头语言/运镜设计、人物/产品/首帧图生成，以及必要时调用本机 Blender MCP 出白模机位参考图。
- **本地 Python 底座（`drama_studio`）= 媒体处理手脚**：负责物理切镜抽帧、本地 Whisper 转写、商业 TTS 适配与纯 FFmpeg 全自动剪辑成片。
- **Web 审查台（`http://127.0.0.1:8765`）= 人类审查与素材回传窗口**：用户在此看分镜、一键复制提示词去 MiniMax H3 / Muse 生成片段、拖回视频和配音、写审片批注、点一键合成成片。

---

## 一、单源数据协议（Single Source of Truth）

所有项目位于 `projects/<project_id>/`，核心工程文件为 `projects/<project_id>/storyboard.json`（严格遵循 `drama_studio/models.py` 中的 `StoryboardProject` Pydantic Schema）。

- 修改 `storyboard.json` 后，用户只需在 Web 页面点「刷新同步」或切回标签页即可立即看到更新。
- 常用 CLI 命令（在仓库根目录用 `uv run drama-studio ...` 运行）：
  - 新建项目：`uv run drama-studio init -t "标题" --mode original|reference_remake`
  - 参考视频拉片预处理：`uv run drama-studio ingest <project_id> <video.mp4> [--url "..."] [--skip-asr]`
  - 挂靠生成片段 / 配音：`uv run drama-studio attach-clip` / `attach-audio`
  - 批量商业 TTS：`uv run drama-studio tts <project_id> --provider minimax|doubao|fish_audio`
  - FFmpeg 一键出片：`uv run drama-studio render <project_id> [--allow-placeholder]`
  - 启动 Web 审查台：`uv run drama-studio serve`

---

## 二、两条标准工作流 SOP

### 流程 A：爆款参考视频拉片复刻二创
1. 如果用户发来抖音/小红书链接，优先使用本机 `ego-browser` 获取视频文件到 `projects/<project_id>/reference/`；如果用户已在 Web 上传或给出本地 MP4，直接进入下一步。
2. 运行 `uv run drama-studio ingest <project_id> <video.mp4>` 自动完成物理切镜、关键帧抽取、拼图接触表（`reference/contact_sheet.jpg`）与 `faster-whisper` 语音转写。
3. **多模态拉片分析**：读取 `projects/<project_id>/reference/analysis_brief.md` 与 `contact_sheet.jpg`（必要时查看单镜 `start/mid/end` 帧），逐镜分析：
   - 景别、运镜、情绪节奏、前 3 秒钩子手法、反转节点与转场；
   - 将分析结论写入 `reference.shots[i].analysis_notes` 与 `reverse_prompt`。
4. **换品二创**：保留爆款节奏骨架，结合用户的产品/创业卖点，按第三节规范重写 `assets` 与 `shots`，并把对应原片参考帧绑定到 `shot.reference_frame_path` 方便用户对照审查。

### 流程 B：卖点原创（2 分钟内流行梗强反转带货短剧）
1. 明确用户的产品/创业项目、核心卖点、目标人群与期望梗方向。
2. 先建轻量 **资产库（`assets`）**：定死 1～3 个核心人物（固定年龄、发型、服装颜色与质感）、核心产品外形特征（或让用户传真实产品实拍图）与固定场景。
3. 编写完整分镜 `shots`，总时长控制在 **30 秒～2 分钟**（典型 8～28 镜，单镜 2～5 秒保持高密度节奏）。
4. 审查通过后，可按需协助用户生成角色定妆图和关键镜头首帧图，存入 `projects/<id>/assets/` 和 `projects/<id>/first_frames/` 并更新 JSON 路径。

---

## 三、内容调性与提示词编写铁律

1. **拒绝生硬硬广，主打“强反转 + 热梗 + 丝滑神转折”**：
   - 每个分镜必须标记清晰节拍 `beat`：`hook`（前3秒冲突/反差）→ `setup`（快速铺垫）→ `meme`（流行玩梗）→ `twist`（神反转）→ `soft_pitch`（顺理成章丝滑植入）→ `cta`（低压力高转化引导）。
   - 反转节点（`twist`）与玩梗节点（`meme`）优先配 `sfx_name: "auto"`，强情绪切换配 `transition_out: "flash_white"`。
2. **字幕关键词高亮约定**：
   - 在 `shot.dialogue` 中，把每句最抓眼球的 1～2 个短词用 `【】` 包裹（例如：`老板放话：【三天卖不空】直接卷铺盖走人！`）。
   - FFmpeg 渲染 ASS 字幕时会自动去掉 `【】` 并将关键词渲染为高亮大字；TTS 适配器会自动剥离 `【】` 不影响朗读。
3. **双轨提示词规范（适配 MiniMax H3 / Muse / Nano Banana 3）**：
   - `first_frame_prompt`（首帧生图词）：静态构图、景别、光影、人物外貌/服装一致性词、产品外观细节、9:16 竖屏电影感。
   - `i2v_prompt`（图生视频动作+运镜词，**主力推荐**）：不要重复堆砌静态外貌，专注写**画面中什么在动、人物微表情变化、具体运镜方式（急推/环绕/手持晃动/升格慢动作）与物理光影反馈**，中文为主、简洁精准。
   - `t2v_prompt`（纯文生视频直出词）：完整包含人物特征 + 场景 + 动作 + 运镜 + 氛围，方便空镜或无首帧图时直接复制生成。
4. **广告合规红线**：
   - 严格规避“最/第一/顶级/100%/绝对/稳赚/包赚/日入过万/躺赚”等平台审核违禁词，用具体场景、体验反差和轻创业视角替代，并在 `compliance_notes` 中标注已规避项。

---

## 四、高阶可选外挂：Blender 白模机位参考

- 日常快节奏反转短剧默认走轻快的「资产图 → 首帧图 → 图生视频」，不强制走 Blender。
- 仅当遇到**同一固定空间需要多机位连拍不穿帮**（如同一办公室/店面 10+ 机位）或**实体产品 3D 精准视角特写**时，调用本机 `blender` MCP 搭建简易场景白模并渲染多机位构图参考图，保存至 `projects/<id>/blockouts/`，写入 `shot.blender_blockout_image` 与 `assets`（`asset_type: "blender_blockout"`），再基于白模构图重绘首帧图。
- **副机 MiniMax H3 零 PPT 感、原生音画同出中文对白黄金生产公式（已真机验证）**：
  - 避免把“结果定格照”送进单段 `i2v`（容易变成原地扭动的动态 PPT），也避免单段 10 秒 `chain` 塞太多陌生人物（中途易脸部漂移）。
  - **推荐打法**：先用 Blender 渲染纯净 3D 产品多视角图 + 用副机 `t2i` 生成纯灰棚拍底的角色高清定妆照；再按 **3～6 秒（73 / 124 / 141 帧，满足 `17k+5` 网格）单镜强动势** 调用副机 `r2v`（`736×1280`，`ref_max_size=1280`，25 步精绘）。
  - **原生中文对白与音效协议（严格遵循官方 `MiniMax-AI/MiniMax-H3` `Ref2VA` 6 段结构）**：
    1. 按顺序输出 6 段纯英文结构：`subject_definitions` → `summary` → `retention_analysis` → `detailed_description` → `overall_soundscape` → `non_diegetic_music`；
    2. 按 `asset_refs` 顺序用 `<Picture 1>` / `<Picture 2>` 映射 `<Subject 1>` / `<Subject 2>`，并给发言角色绑定 `(S1)`；
    3. **台词必须原样中文写在特殊标签内**：`<d>[Chinese] 精确中文台词！</d>`（数字优先写汉字如「一百四十年」，使用单个干净标点，不要连写 `？！`）；画外音旁白使用 `says in an off-screen voiceover` 并注明背景人物保持沉默；
    4. `non_diegetic_music: N/A` 显式关闭模型自带配乐，把音频带宽全留给人声对白与环境拟音（脚步/人群/倒水/耳语）；
    5. 渲染时将对白镜头设为 `audio_mode: "keep_video_audio"`，前段有走位/空镜的对白镜用 `subtitle_start_offset_sec` 精准延迟出字幕，仅叠轻量 BGM 闪避即可达到电影级原生音画一体成片。
- **欧美 TikTok 爆款带货复刻/去重护栏（实测固化，完整 SOP 见 `.agents/skills/tiktok-rv2v-remake/SKILL.md`）**：
  - **主力出片选 `rv2v` 25 步 HD，绝不拿 `draft` 4 步直出交付**：有爆款参考视频时，优先以原片作 `source_video` + 纯净无水印模具图（及去重宠物定妆图）走副机 INT8 `rv2v`（`736×1280`，25 步精绘，关 Turbo），兼顾 100% 真实物理零穿模与低饱和真机质感；
  - **Blender 边界约束**：Blender 仅用于静态/刚体透视白模与固定机位产品精准视角，**不要用手工 Bezier K 帧模拟自由落体弹跳动画**（易产生“轨道锁定感”）；
  - **出片前强制核验与双母版交付**：每镜必须逐条肉眼审片排查穿模与跨镜一致性；合成时统一叠轻度 iPhone 锐化与传感器微颗粒滤镜（消除柔焦 AI 味），并默认同时交付「无字幕纯净母版」与「TikTok 顶部英文贴字终稿」。

---

## 五、审片迭代协作约定

当用户说“按我在网页上写的批注改一下”时：
1. 读取 `projects/<project_id>/storyboard.json`，筛选所有 `review_note` 非空的分镜。
2. 按逐条批注精准修改对应台词、运镜、提示词或节奏参数，并将处理完的 `review_note` 清空（或标为已处理），向用户简要汇报改了哪些镜头。

---

## 六、局域网复刻工作台接单 SOP（方式 B）

当用户说“处理待分析的复刻任务”或“接一下同事交的单”时：
1. 运行 `uv run drama-studio remake-list --status waiting_analysis` 查看所有已完成本机自动切镜、等待分析写词的任务。
2. 对每条任务，读取 `projects/remake_jobs/<job_id>/analysis_brief.md`、`contact_sheet.jpg`（必要时查看单镜 `frames/S*_mid.jpg`）以及 `input/product.*`。
3. 严格按照 `.agents/skills/tiktok-rv2v-remake/SKILL.md`：
   - 若上传的产品图带水印/文字/杂乱背景，清洗后覆盖保存到 `projects/remake_jobs/<job_id>/assets/product_clean.png`；
   - 参考 `plan_draft.json` 编写最终 `projects/remake_jobs/<job_id>/plan.json`（补全每镜 6 段英文 `Ref2VA` 提示词；若为 `remix` 模式填写 `character_t2i` 让副机自动先出浅灰底宠物/主角定妆照；按需填 `subtitle.hook_text` / `cta_text`）。
4. 运行 `uv run drama-studio remake-submit-plan <job_id>` 校验并推入副机串行渲染队列；后台 Worker 会自动串行调副机 `t2i` + `rv2v`（25 步 HD）并用 FFmpeg 光学精修输出双母版上架前端供同事下载。

---

## 七、Meta Muse Video 1:1 复刻与原创剧情工作流

当用户要求“拆解视频写 Meta Muse Video 1:1 复刻提示词”、“按爆款骨架仿写二创”或“扩写同类原创剧情脚本（目标 Meta Muse Video）”时，必须先读取并严格遵循 `.agents/skills/meta-muse-video-studio/SKILL.md`：

1. **有参考视频（模式 A 1:1 复刻 / 模式 B 骨架仿写）**：
   - 先运行自动化取证脚本量死硬参数，禁止凭肉眼估时长、猜节拍：
     `uv run python .agents/skills/meta-muse-video-studio/scripts/muse_forensics.py analyze "<video.mp4>" --name "<ascii_slug>"`
   - 逐张核验生成的 `forensics_report.md`、`first_frame_clean.png`、`contact_sheet.jpg` 与 10% 百分比坐标网格图 `grid_*.png`，排掉水印/黑边与眨眼废帧；
   - 按景别分流套用「微生理档（1,200–3,500 字）」或「强动词档（500–1,200 字/段）」，单段严格 ≤10.0 秒，首帧文件名纯 ASCII 且严守「图在前、文在后」。
2. **纯原创同类剧情脚本（模式 C）**：
   - 先出「角色/产品/场景恒定锚点表 + 逐镜节拍大纲（单镜 4–8 秒，中文长口播默认走无声强演戏 + 逼真拟音 + 后期配音）」交用户拍板，再逐镜交付英文干净首帧生图词与双档位 Muse I2V/T2V 提示词。
3. **成片局部偏差定向返工**：
   - 运行 `muse_forensics.py compare "<原片.mp4>" "<muse成片.mp4>"` 生成同秒数 10% 网格并排对比图，只改造成偏差的 1–2 个段落，绝不推倒重写。

---

## 八、前端版本管理与更新日志铁律

**凡是修改 `drama_studio/web/static/` 下任何前端文件（HTML / CSS / JS），必须同步升级前端版本号并写清本次升级内容**，确保同事和开发者随时可知当前页面版本与升级明细：

1. **升级单源版本文件** `drama_studio/web/static/version.json`：
   - 按 SemVer（`X.Y.Z`）递增 `version`（修 Bug 升修订号 `Z`，加功能升次版本号 `Y`，大改版升主版本号 `X`）并更新 `updated_at`；
   - 在 `releases` 顶部新增对应版本条目（`version` / `date` / `title` / `changes[]`），用简洁中文列出面向用户的功能新增与问题修复。
2. **同步前端版本号引用**（由 `tests/test_remake_workbench.py::test_frontend_version_consistency` 自动强校验）：
   - 更新 `drama_studio/web/static/remake.html` 中 `remake.css?v=<X.Y.Z>`、`remake.js?v=<X.Y.Z>` 及默认显示文本；
   - 更新 `drama_studio/web/static/index.html` 中 `styles.css?v=<X.Y.Z>`、`app.js?v=<X.Y.Z>` 及默认显示文本；
   - 更新 `drama_studio/web/static/remake.js` 与 `drama_studio/web/static/app.js` 顶部的 `const FRONTEND_VERSION = "<X.Y.Z>";`。
3. **同步仓库变更记录**：将本次升级要点追加到根目录 `CHANGELOG.md`，并运行 `uv run pytest -q` 验证版本号一致性测试通过。

---

## 九、成片质检员（QA Bot）问题反馈排查规范

当用户要求复盘 8767 工作台「问题反馈」工单、排查单条成片缺陷原因或筛选待系统修复的缺陷清单时，遵循 `.agents/skills/remake-qa-inspector/SKILL.md`：
1. **单票排查省流铁律**：严禁读取整条 `.mp4` 视频或扫描项目源码，单轮并行只读 `qa_brief.md`、`plan.json`、产品图、`contact_sheet.jpg` 与成片对比拼图 `output_contact_sheet.jpg`（2～3 轮完结）；
2. **6 大标准归因**：必须归入 `user_note_overload` / `bad_product_asset` / `bad_reference_video` / `agent_plan_bug` / `model_physics_limit` / `pipeline_bug` / `unknown`，明确标记 `is_user_prompt_issue` 与 `needs_code_fix`（`agent_plan_bug` 与 `pipeline_bug` 默认 `true`，供后续自动修复 Bot 巡检）；
3. **CLI 协议**：使用 `uv run drama-studio remake-feedback-list [--needs-code-fix]` 查询统计，使用 `uv run drama-studio remake-feedback-report <feedback_id> --file <diagnosis.json>` 回写报告。

---

## 十、自动修复运维员（Auto-Fix Bot）日常巡检与发布规范

系统已内置「自动修复运维员」（`drama_studio/remake_autofix.py`，默认模型 `gemini-4-carbon` + `high` 档，Orca 受管 Worker 完单自动关窗，完整 SOP 见 `.agents/skills/remake-autofix-engineer/SKILL.md`）：
1. **每日定时批量巡检**：默认每天凌晨 `02:30`（`REMAKE_AUTOFIX_SCHEDULE_TIME`）在后台低优先级自动巡检全部 `needs_code_fix=true` 且 `is_fixed=false` 工单（无待修单 0 消耗跳过；仓库存在未提交改动时自动安全跳过）；亦支持管理员在 8767 网页点「立即批量修复」或执行 `uv run drama-studio remake-autofix-run`。
2. **测试全绿闭环发布 + 熔断回滚**：必须补单测并跑通全量 `uv run pytest -q`（改前端须同步升级版本号与 `node --check`），全绿后精确 `git add` 提交推送、调用 `remake-feedback-fix` 点亮网页「✅ 已修复」、调用 `remake-autofix-finish` 回写批次，并用 `remake-safe-restart` 在队列 0 活跃任务时无损热重启 8767；若 2～3 轮熔断失败则自动 `git checkout` 回滚并标 `failed`，绝不污染线上。

