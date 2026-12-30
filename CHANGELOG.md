# Changelog

## 2026-12-30（前端 v1.29.0 · 升级产品生图大队列调度：Google 验证自动熔断保护、小单优先与多员工公平轮转、实时排队时长预估）
- **Google 登录/人机验证自动熔断与一键恢复续跑（`drama_studio/image_studio.py`、`web/routes/image_studio.py`、`static/{remake.html,remake.css,js/image_studio.js}`）**：
  - 当 `run_image_studio_job()` 检测到 `phase == "needs_login"`（Google 登录过期或可见验证码弹窗）时，自动开启全局队列熔断锁（`queue_state.json`），立即暂停后续 `queued` 任务认领，彻底杜绝大量排队单在 1 分钟内连环撞墙刷成报错；
  - 前端顶部新增醒目「队列已熔断保护」告警横幅与 `POST /api/image-studio/queue/resume` 一键恢复按钮，在主机 Ego Lite 完成验证后点一次即可解除熔断并自动将受阻 `needs_login` 工单放回队列断点续跑。
- **极速小单优先、多员工公平轮转（Round-Robin）与动态自适应超时（`drama_studio/image_studio.py`）**：
  - 升级 `claim_next_image_studio_job()` 优先级调度器：① 排队满 10 分钟防饥饿兜底最优先；② 待生成 `≤2` 张的极速小单（如单张白底主图、单张改词重抽）享快速通道免受大单阻塞；③ 多员工同时排队时按一人一单公平轮转，防止单人连提几十张霸占队列；
  - 升级 `compute_image_job_timeout_sec()` 按实际待跑张数（`180 + N × 135s`，上限 `3600s`）动态扩展超时窗口，避免 1688 超长详情条漫多段切分单在末尾误判 15 分钟超时。
- **实时排队单数、待生张数与预计等待分钟数可视化（`image_studio.py`、`static/js/image_studio.js`、`tests/test_image_studio.py`）**：
  - 新增 `enrich_image_jobs_queue_eta()` 与 `/api/image-studio/status` 全队列张数/耗时统计，在新建页提交栏、顶部状态胶囊及画廊每张任务卡实时展示 `前方 N 单（M 张图）· 预计约 X 分钟` 与 `小单优先` 胶囊，并新增 `test_image_studio_circuit_breaker_fair_round_robin_express_and_eta` 端到端回归测试。

## 2026-12-30（前端 v1.28.1 · 根治成片库与视频配音库新增视频黑屏及卡片 9:16 比例高低错位）
- **根治新增视频封面缺失导致 `<video>` 黑屏（`drama_studio/web/static/js/{state,tasks_done,dubbing,feedback}.js`、`drama_studio/dubbing.py`、`drama_studio/web/media_cache.py`）**：
  - 新增 `attachSafeVideoPoster()` 独立图片预探测机制：封面可用时挂载 `22KB` 海报秒开，若封面尚未生成或 `404` 则自动移除 `poster` 锁并回退 `preload="metadata"` + `#t=0.05` 渲染真实视频首帧，彻底杜绝浏览器因失效 `poster` 属性锁死黑底；
  - 补齐 `dubbing.py` 导入与合成完成期的 `posters/dub_src.jpg`、`posters/dub_out.jpg` 自动预生成，并将封面抽帧偏移点优化至 `0.25s` 避开片头黑场帧。
- **校准全站视频卡片与配音预览窗为标准 `9:16` 等高画框（`drama_studio/web/static/remake.css`）**：
  - 将 `.done-video-wrap` 与 `.dub-video-stage` 从旧 `9:14` 统一校准为标准 `9:16` 竖屏比例，补齐 `overflow: hidden`、绝对定位内嵌 `<video>`（`object-fit: contain` 不裁切顶部字幕）与 `.done-meta` 单行对齐，彻底解决同一排卡片因有无封面而高低不一的问题。

## 2026-12-29（前端 v1.28.0 · 全站响应速度与视频打开/本地缓存 100 倍极速加速升级）
- **成片库与配音库「首帧海报秒开 + 悬停智能预热」流媒体架构（`drama_studio/web/media_cache.py`、`web/routes/{remake,dubbing}.py`、`remake_worker.py`、`static/js/{state,tasks_done,dubbing}.js`）**：
  - 新增 `/api/remake/jobs/{id}/poster` 与 `/api/dubbing/jobs/{id}/poster`（新成片合成完即预生成 `~22 KB` JPEG 首帧封面，历史成片首次访问毫秒级提取落盘并永久强缓存，单卡首屏体积从 `38.8 MB` 降至 `22 KB`，缩小 **1,700+ 倍**）；
  - 列表页 12 张视频卡片默认 `preload="none" + poster` 秒出整页封面、**0 视频流抢占 HTTP/1.1 的 6 并发连接上限**；员工鼠标移入/触碰卡片时自动触发 `warmVideoOnIntent`（上限 3 路）提前缓冲该视频头部帧，点击播放 0 延迟秒开。
- **全站媒体 `immutable` 本地磁盘强缓存 + 产品库 WebP 极速缩略图（`media_cache.py`、`web/routes/{products,image_studio,remake,dubbing}.py`、`web/app.py`、`static/js/{create,products,feedback}.js`）**：
  - 为所有带 `?v=` 版本戳的视频流（100% 保留 `206 Partial Content` Range 拖动进度条）、封面、生图与静态 ES 模块注入 `Cache-Control: public, max-age=31536000, immutable` 及 `ETag / 304`，看过一次的视频和图片二次打开直接 `0ms` 读浏览器本地磁盘缓存；
  - `/api/remake/products/{id}/image?thumb=1` 自动生成并缓存 `280px` WebP 缩略图（单图从 `1.7 MB` 降至 `~14 KB`，新建页与产品库首屏图片体积从 `25 MB+` 降至 `~180 KB`，缩小 **130+ 倍**）。
- **API 轮询 `ETag / 304` 零字节短路、JSON GZip 16 倍压缩与 SQLite 鉴权加速（`remake_store.py`、`web/app.py`、`web/routes/remake.py`、`tests/test_performance_caching.py`）**：
  - 消除 `init_remake_db()` 每次请求重复执行的 DDL/PRAGMA 查询，新增会话与任务归属进程内微缓存（Range 分片鉴权 `<0.01ms`）及 `created_at` 复合索引；
  - `/api/remake/jobs` 新增 `0.3ms` 索引聚合 `ETag` 指纹与序列化双缓存 + JSON GZip 压缩（首次加载 `850.9 KB -> 52.5 KB` 缩小 **16.2 倍**；4 秒轮询无变化时直接 `304 Not Modified` 传输 **`0 字节`**、前端跳过全量重算重绘），并补齐 `test_performance_caching.py` 专项回归测试。

## 2026-12-29（前端 v1.27.3 · 重绘左侧边栏底部「账号与工作台状态」一体化信息卡片）
- **侧边栏底部一体化卡片设计（`drama_studio/web/static/{remake.html,remake.css,js/auth.js}`）**：
  - 将侧边栏底部原先松散纵向排列的 6 行文字项，重构为一张层次清晰的三段式圆角信息卡（`.side-info-card`）：顶层合并员工动态首字头像、姓名与角色标签及右侧独立 `28×28px` 退出图标按钮（省去整行退出栏）；中层以内嵌浅灰面板收纳双机算力探活与管理员接单状态开关；底层紧凑对齐局域网地址一键复制与版本更新日志入口。

## 2026-12-29（前端 v1.27.2 · 重构「问题反馈」双子页签极简布局：分离提交表单、顶部筛选去重、卡片摘要折叠与标准分页）
- **双子页签分离（`drama_studio/web/static/{remake.html,js/feedback.js,js/auth.js,js/state.js}`）**：
  - 将「反馈与诊断记录」与「+ 提交问题反馈」拆分为两个独立子页签，进入页面默认直接查看质检结论与修复进度，彻底告别 500px 空表单霸占首屏；从成片库点「反馈问题」自动切入提交子页签并带入作品，提交成功后自动跳回记录列表首条。
- **顶部运维栏压缩与筛选去重（`feedback.js`、`remake.css`）**：
  - 自动修复运维员横幅压缩为紧凑单行状态条；移除原先占满两行且与下拉框重复的 9 枚统计胶囊，精简为 `全部 / 排查中 / 待系统修复 / 已修复` 4 个高频快捷胶囊 + 右侧归因分类下拉与实时搜索框。
- **反馈卡片瘦身 60% 与标准分页（`feedback.js`、`remake.css`、`scripts/smoke_check_8767.mjs`）**：
  - 每张反馈卡片默认仅展示作品信息、问题标签、单行修复状态条及 2 行核心诊断归因摘要；长篇下次改进建议、成片取证拼图与管理员 `plan.json` 分镜核查证据统一收进「展开完整诊断」折叠区（轮询期间保持展开状态不闪合）；
  - 新增每页 `8 / 16 / 32` 条标准分页与页码跳转（偏好持久化），并纳入 `smoke-web` 双子页签自动化冒烟门禁。

## 2026-12-29（前端 v1.27.1 · 全面升级接单 AI 稳定架构：显式产品处理开关、Prompt 动态裁剪与跨镜锚点代码化、备注红线预警及质检去重）
- **显式产品处理方式 3 段开关（`drama_studio/remake_store.py`、`web/routes/remake.py`、`web/static/{remake.html,remake.css,js/state.js,js/create.js}`）**：
  - 数据库与建单接口新增显式 `product_action`（`swap_product` / `keep_ref_product` / `transforming_swap`）；选择「沿用原片产品」时前端免选/免传产品图、后端直接锁定原生 `v2v`，彻底替代脆弱的中文正则猜测；
  - 新建页补充常用产品尺寸一键填充胶囊（缓解 81% 尺寸留空问题）及备注框物理红线实时提醒（改机位/落地窗前、跨体型大型犬种、误选换品一键切换）。
- **接单 AI 瘦身、代码级跨镜锚点装配与复杂单自动升档（`drama_studio/remake_agent.py`、`drama_studio/remake_worker.py`、`drama_studio/remake_store.py`）**：
  - 消除 `analysis_brief.md` 与 `agent_prompt.md` 大段双份重复规则，并按 `keep_ref_product` / `swap_product` / `transforming_swap` 动态裁剪无关约束；
  - `RemakePlan` 新增顶层 `product_anchor` 字段，由 `save_remake_plan` 代码级跨镜同步 `<Subject 1>` 模具特征并自动为结构化单品镜头注入单实例防重影句（`zero duplicate foreground copies`）；
  - 复杂长单（`≥8` 镜）与变形/多形态单自动升级 Worker 推理档位至 `high`。
- **问题反馈去重与质检归因校准（`drama_studio/remake_store.py`、`drama_studio/remake_qa.py`）**：
  - 同一任务已有排队/排查中工单或 30 分钟内提交相同标签与描述时自动拦截去重；
  - 质检取证简报自动识别并显式标出上游输入隐患（尺寸留空、改拍摄角度、大型犬种替换、极端宽幅海报图），并校准客观归因口径。

## 2026-12-29（前端 v1.27.0 · 产品生图与视频配音极简上手升级、产品库标准分页补齐及全站按钮/下拉栏 UI 像素级校准）
- **产品生图极简 2~3 步上手流程（`drama_studio/web/static/{remake.html,remake.css,js/image_studio.js}`）**：
  - 「1688 / 中文图直转英文版」简化为「拖图 -> 一键生成」1 步直出，将公英制双标、去水印、比例与清晰度收拢进底部「高级参数微调」动态摘要条；
  - 「全新生成电商套图」简化为「标准全套5项 / 仅生纯净白底主图 / 3D多角度四视图」3 大直白套餐单选（按需可点开自定义勾选细项），并将多 SKU、文案语言、比例与清晰度收拢进高级折叠抽屉。
- **视频配音工作台极简瘦身与自动保存（`remake.html`、`remake.css`、`static/js/dubbing.js`）**：
  - 已有在编项目时自动将顶部导入大表单收拢为单行切换栏（含 `+ 导入其他视频` 开关），新增「主音色」全局统一切换下拉；
  - 每句台词行默认仅保留「序号秒数标签 + 台词输入框 + 试听 + 删除」（单句角色/秒数/语速收进「时间/角色微调」按需展开），移除冗余手动按钮并支持台词修改 0.8s 自动保存，底部混音滑块区收拢为单行动态摘要 + 右侧主合成按钮。
- **产品库补齐标准分页与全站按钮/下拉框样式统一（`static/js/products.js`、`remake.css`）**：
  - 产品库新增每页 `16 / 32 / 48` 款分页、范围计数与跳页（偏好持久化且快捷补尺寸不跳页）；
  - 补齐 `.btn-sm` / `.btn-xs` 高度定义，统一全站 `<select>` 自定义 SVG 下拉箭头、30px 右侧防遮挡留白及同行按钮/输入框像素级等高对齐。

## 2026-12-29（前端 v1.26.0 · 新建复刻左右双栏「一屏免滚」重构、3 页签完整说明书同步与全站无 Emoji 极简视觉升级）
- **新建复刻左右双栏一屏布局（`drama_studio/web/static/{remake.html,remake.css,js/create.js,js/state.js}`）**：
  - 左栏整合「上传参考视频 + 紧凑选品」（38+ 款产品默认展示 2 排 8 格并支持一键展开内滚与即时搜索，已选产品自动前置，彻底消除 8 排商品撑长页面的问题）；
  - 右栏将高频「复刻方式 + 需求备注」前置，紧接「出片自动送配音工作台」折叠开关，并将低频 4 项音频卡片收拢为单行动态摘要条（点开即改），合并重复说明书入口，桌面端一屏免滚即可提交。
- **使用说明书同步升级为 3 大分栏页签（`remake.html`、`create.js`）**：新增「原声保护与视频配音联动」与「产品生图与 1688 中文图转英文」专章，修正旧版过时的后期配音描述。
- **全站清除 Emoji 图标并纳入静态门禁（`remake.html`、`static/js/*.js`、`scripts/check_frontend_static.mjs`、`AGENTS.md`）**：全面移除前端页面中的 Emoji 装饰符号，统一替换为极简 SVG 线条图标与语义胶囊标签，并在静态检查器中永久固化零 Emoji 校验规则。

## 2026-12-29（前端 v1.25.1 · 新增全员浏览器顶部「🚀 新版本已推送」实时刷新横幅与全量更新必推前端机制）
- **实时前端更新推送横幅（`drama_studio/web/static/{remake.html,remake.css,js/auth.js,js/main.js}`）**：服务端每次发布新版本后，员工已打开的浏览器标签页在 30 秒内或切回前台时自动在主工作区顶部弹出「🚀 新版本已推送」通知条（显示最新更新标题，支持一键查看更新内容与立即刷新启用）。
- **一键版本同步脚本与全量更新必推前端铁律（`scripts/bump_frontend_version.py`、`AGENTS.md`、`.agents/skills/remake-autofix-engineer/SKILL.md`）**：确立无论前端、后端、AI 提示词还是自动修复工单变更，一律同步递增 `version.json` 更新日志并主动执行 `remake-safe-restart` 推送至 8767 在线前端。

## 2026-12-29（前端 v1.25.0 · 新增「新建复刻 × 视频配音工作台」自动联动与「1688/中文图批量直转英文版」生图模式）
- **新建复刻一键联动配音工作台（`drama_studio/{remake_store,remake_worker,dubbing}.py`、`web/routes/remake.py`、`static/js/{create,dubbing,tasks_done}.js`）**：
  - 「新建复刻」第 3 步新增「🎙️ 出片后自动送入视频配音工作台」开关（可选口播/双人对话/痛点反转风格与原声保护方式）：复刻排队/双卡渲染期间在配音工作台顶部实时展示 `⏳ 已联动等待复刻出片` 进度条，成片合成完成瞬间自动将无字幕纯净母版载入配音工作台、完成 `🔊` 产品发声峰值分析并自动派单生成英文对话脚本初稿，员工进入配音工作台即可直接试听修改台词并点击「一键合成配音成片」出片入库。
- **产品生图新增「1688 / 国内中文图批量直转英文版」独立模式（`drama_studio/image_studio.py`、`web/routes/image_studio.py`、`scripts/ego_flow_image_runner.mjs`、`static/js/image_studio.js`）**：
  - 支持一次拖拽或多选上传 `1 ~ 10` 张阿里巴巴/1688/淘宝中文主图与详情图，`ego_flow_image_runner.mjs` 升级支持同批次逐张切换独立原图参考并清空上一张残留防串图；
  - 每张中文图自动读取真实分辨率匹配 Google Flow 画幅比例，遇到高宽比 `>2.35` 的 1688 超长拼接详情长条图自动按行间留白无损切分为多段 `3:4` 单屏图逐段英文化；
  - 支持自动抹除 1688/阿里水印与“包邮/厂家直销/爆款”等国内促销贴纸、公英制（`cm / in`）双标换算，并在画廊卡片新增一键「对比原图」左右高清对照弹窗。

## 2026-12-29（前端 v1.24.1 · 打磨「视频配音工坊」5 项交互体验与服务重启自愈保护）
- **进入制作台自动展开最近待合成草稿（`drama_studio/web/static/js/{dubbing,auth,state}.js`）**：进入「视频配音 -> + 配音制作台」且当前未打开项目时，自动挂载最近一条 `draft` 草稿（立即展示左侧视频预览、产品发声峰值与右侧台词编辑器），同时保留从「成片库」点「配音」跳转时的干净新建流程。
- **产品发声峰值胶囊一键跳转试听（`drama_studio/web/static/js/dubbing.js`、`remake.css`）**：点击 `🔊 X.X~Y.Ys` 发声峰值胶囊即可将左侧视频自动定位至峰值前 `0.15s` 并播放，方便核对留白点位。
- **多草稿切换时卖点输入框同步与持久化（`drama_studio/web/static/js/dubbing.js`）**：打开或切换不同配音草稿时自动回填对应的 `product_brief`，并在「保存草稿 / 一键合成」时一并持久化，杜绝跨单卖点串味。
- **服务重启孤儿合成单自愈与轮询减负（`drama_studio/dubbing.py`、`drama_studio/web/app.py`、`static/js/{dubbing,auth}.js`）**：新增启动期 `recover_interrupted_dubbing_jobs()` 自动将服务重启中断的孤儿 `rendering` 配音单置为可重试 `failed`；前端缓存引擎就绪状态消除每 4 秒重复请求 `/api/dubbing/status`，并在浏览器切回前台（`visibilitychange`）时即时同步配音与生图进度。

## 2026-12-29（自动修复批次 `af_20261229_023001_a351f6` · 根治仅换鞋衣配饰诉求误走 `rv2v` 与同款多色同框展开/折叠错位串色问题）
- **根治质检工单 `fb_20261228_091432_01b1ce`（关联任务 `rm_20261226_143012_58c85d`，员工备注「换一个鞋子，其他都保持不变」，原片红/绿/玫粉 3 个同款异色飞碟球同框时 S01 脚踩红色展开飞碟被单张玫粉色展开态参考图错染成玫粉色、S02/S04 又变回红色）**：
  - **仅换鞋衣配饰且其他不变自动路由原生 `v2v`（`drama_studio/remake_store.py`）**：扩充 `note_keeps_reference_product()` 精准识别「换一个鞋子/衣服/字幕，其他都保持不变」及「保留原片三个球各自颜色 / 勿改玩具颜色」等局部非产品修改诉求（严格排除「只换产品/按上传产品图」等正常换品备注零误伤），预处理生成 `plan_draft.json` 时自动默认 `reference_images: []` 走 H3 原生 `v2v` 完整保留原片各色玩具原貌。
  - **同款异色多件同框 & 折叠/展开错位防串色双层护栏（`drama_studio/remake_store.py`、`drama_studio/remake_agent.py`、`drama_studio/remake_worker.py`）**：升级接单提示词与拉片简报规则，并在 `save_remake_plan()` 新增两项静态硬校验——① 拦截提示词写 `Swap only the person's footwear/clothing...`（不换产品）却仍挂载静态产品参考图的矛盾方案；② 拦截同款异色双形态玩具同框时，目标色 `<Subject 1>` 在本镜处于折叠圆球态而同框存在另一颜色展开飞碟却强挂单色展开态参考图的串色高危方案。
  - 新增针对性回归测试 `test_multicolor_cooccurrence_and_wardrobe_only_v2v_guard`（`tests/test_remake_workbench.py`），并将根因避坑规则记入 `docs/LESSONS.md`。

## 2026-12-28（前端 v1.24.0 · 全栈架构规范化升级：P0~P3 静态/真浏览器双门禁 + Orca 统一派单器 + 前后端与单测模块化 + SQLite 热备份）
- **P0 前端静态硬门禁与真浏览器冒烟验收（`scripts/check_frontend_static.mjs`、`scripts/smoke_check_8767.mjs`、`drama_studio/cli.py` `smoke-web`、`AGENTS.md`）**：
  - 新增零依赖 JS 静态检查器，在 `pytest` 阶段自动拦截语法错误、ES Module 导入符号/版本号不一致、未定义裸函数调用以及 HTML/JS 间拼错的 `$("id")`（首轮即揪出并修复 `remake.js` 切离配音页时的 `dubGalleryList -> dubJobList` 拼写偏差）。
  - 新增 `uv run --no-sync drama-studio smoke-web`，通过 `ego-browser` 注入早期 CDP 探针、挂载临时会话依次走查 8767 全部页签，零容忍拦截任何 `pageerror`、`unhandledrejection`、`console.error`、静态资源 404 与 `>=400` 接口异常。
- **P1 统一收口 Orca 受管 Worker 派单器 + 拆分 5200 行单测集（`drama_studio/orca_worker.py`、`tests/test_*.py`）**：
  - 抽取统一受管 Worker 派单与完单自动关窗底座 `orca_worker.py`，供复刻接单、成片质检、自动修复与配音脚本共同调用；按业务域拆分测试文件，日常单模块回归提速至数秒。
- **P2 后端路由模块化与前端原生 ES Modules 拆分（`drama_studio/web/routes/*.py`、`drama_studio/web/static/js/*.js`）**：
  - 保持全部对外 API URL 与前端交互 100% 兼容，按业务板块拆薄 `app.py` 与 `remake.js`。
- **P3 SQLite 每日自动在线热备份与配音中间文件清理（`drama_studio/remake_store.py`、`drama_studio/dubbing.py`、`drama_studio/remake_worker.py`）**：
  - 基于 `sqlite3.Connection.backup()` 实现每日在线无锁快照（`projects/backups/` 保留最近 7 天），并自动清理超过保留天数的已完成配音中间 `.wav` 与长期废弃草稿（永久保留最终配音成片 `.mp4`）。

## 2026-12-28（前端 v1.23.3 · 优化「视频配音」草稿与成片库隔离：仅点击合成后才进入「配音成片库」）
- **草稿与成片库严格分离（`drama_studio/web/static/remake.{html,css,js}`）**：在「+ 配音制作台」导入视频并分析发声点创建的 `draft` 项目不再展示或计入「配音成片库」，改为在制作台第 1 步下方提供轻量「待合成草稿」快捷恢复/删除胶囊；仅在确认英文话术并点击「一键合成配音成片」进入 `rendering`/`done` 后才出现在「配音成片库」中。

## 2026-12-28（前端 v1.23.2 · 修复 AI 配音脚本派单参数 `--task-title` 并补齐 `/favicon.ico` 图标）
- **修复 AI 配音脚本员启动参数（`drama_studio/dubbing.py`）**：将 `orca orchestration worker-start` 误写的 `--title` 修正为 `--task-title`，`--spec-file` 改为与复刻接单员一致的 Markdown 任务规范文件（`dubbing_worker_prompt.md`），实测 AI 看视频自动写出 6 句地道带货英文脚本并回写成功。
- **补齐页面 Favicon（`drama_studio/web/static/{remake,index}.html`、`drama_studio/web/app.py`）**：添加内联 SVG 图标与 `/favicon.ico` 路由，彻底消除试听语音播放时浏览器自动请求 `/favicon.ico` 导致的 404 报错。

## 2026-12-28（前端 v1.23.1 · 修复「视频配音」AI 看视频写脚本 500 报错与前端初始化 ReferenceError）
- **修复 AI 自动写配音脚本派单 500（`drama_studio/dubbing.py`）**：修正 `dispatch_dubbing_script_agent()` 错误向无参函数 `_resolve_worktree_selector()` 传参导致的 `TypeError: 500`，并将 worktree 解析与协调器准备纳入 `try/except` 自动回写 `script_status=failed` 防卡死，同时脚本提交命令改用 `uv --directory "<repo>" run --no-sync` 避免 Windows `drama-studio.exe` 锁文件。
- **修复登录后初始化异常（`drama_studio/web/static/remake.js`）**：移除 `enterAuthenticatedWorkspace()` 中不存在的 `loadDubbingStatus()` 调用（状态已在 `loadDubbingJobs()` 中并发拉取），防止阻断后续 `loadFeedbacks()` / `loadUsers()` 及 `init()` 自动轮询注册。

## 2026-12-28（前端 v1.23.0 · 上线「视频配音工坊」：本地 Kokoro-82M 真人英文口播/多人对话 + UVR5 去人声留产品声 + AI 看视频自动写脚本）
- **新增全本地 CPU ONNX 视频配音与声源保护流水线（`drama_studio/dubbing.py`、`drama_studio/config.py`、`drama_studio/web/app.py`、`drama_studio/cli.py`、`drama_studio/remake_worker.py`、`drama_studio/remake_autofix.py`）**：
  - **本地真人欧美英文 TTS（0 显存）**：集成 `kokoro-onnx`（`Kokoro-82M` 本地 ONNX，自动兼容 Windows 中文工作区路径的纯 ASCII `espeak-ng-data` 镜像），提供 12 款美式/英式男女真人音色与 `edge-tts` 备用，支持单句 0.5 秒实时试听、多角色时间轴防撞句自适应微调语速。
  - **原视频产品独立声音保护**：纯 `onnxruntime` CPU + `scipy` 实现 UVR5 `Kim_Vocal_2.onnx`（39.6 dB 实测去人声抑制、0 PyTorch 依赖、0 显卡占用），结合产品发声能量峰值自动扫描与 FFmpeg `sidechaincompress` 侧链智能闪避混音，完整保住原视频产品声音，并支持可选烧录双色角色区分 TikTok 英文字幕。
  - **AI 看视频自动写带货对话脚本**：复用 Orca 受管 Worker（`配音脚本员`，完单自动关窗）读取时间轴拼图与产品发声保护段，一键生成单人口播/双人情景对话/痛点反转英文脚本，经 `dubbing-submit-script` CLI 回写并自动填入前端可编辑列表。
- **前端「视频配音」完整工作区（`drama_studio/web/static/remake.{html,css,js}`，`v1.23.0`）**：
  - 左侧栏新增「视频配音」板块，成片库每张成片卡片新增一键「配音」入口；内置「配音制作台」与「配音成片库」双子页签，支持管理员按员工人员分类筛选、状态筛选与分页浏览。

## 2026-12-27（自动修复批次 `af_20261227_023001_5ce734` · 根治变形玩具单图开头坍缩与超短碎切镜 39 帧膨胀重复问题）
- **根治质检工单 `fb_20261226_094256_74c7d0` & `fb_20261226_092752_f025fd`（关联任务 `rm_20261225_174536_bc3e23`，变形机器人开头球体过渡镜被单张站立机器人图锁死坍缩 + 24 段 `<1.15s` 快切短镜强拉 39 帧导致画面重复膨胀）**：
  - **沿用原片产品模式与变形闭合镜防坍缩护栏（`drama_studio/remake_store.py`、`drama_studio/remake_agent.py`、`drama_studio/remake_worker.py`）**：新增 `note_keeps_reference_product()` 精准识别「沿用参考/原片产品、不换产品」语义（不误伤「保留原声/保留原片宠物/运镜沿用原片」），预处理生成 `plan_draft.json` 时自动默认 `reference_images: []` 走 H3 原生 `v2v` 完整保留原片全阶段物理变形过程；同步升级接单提示词与 `save_remake_plan()` 代码级硬校验，自动拦截「沿用原片产品却强挂静态产品图」以及「变形玩具闭合球壳过渡镜同时强挂展开态机器人图并堆砌头盔/四肢词」的矛盾方案。
  - **快切短镜 `22` 帧网格对齐 + 合成期无引导尾帧精准裁切（`drama_studio/remake_worker.py`）**：`H3_GRID_FRAMES` 补齐 `22` 帧（`0.92s`）档位供 `<1.15s` 短切镜使用（省去 43% 冗余算力并保持 `≥1.2s` 原有网格不变）；`composite_remake_masters()` 在生成镜头长于源切镜底片（如 `0.5s~0.8s` 快切镜）时自动执行 `trim=0:<src_dur>` 音画同步裁掉无底片动作引导的尾帧停滞微动，1:1 还原原片紧凑节奏。
  - 新增针对性回归测试 `test_transforming_product_v2v_guard_and_micro_shot_pacing`（`tests/test_remake_workbench.py`），并将根因避坑规则记入 `docs/LESSONS.md`。

## 2026-12-26（前端 v1.22.0 · 产品生图新增选配「3D多角度四视图」+ 侧/背面参考图补传 + 一键无损切分4单视角）
- **产品生图工坊新增选配 3D 多角度四视图全链路能力（`drama_studio/image_studio.py`、`scripts/ego_flow_image_runner.mjs`、`drama_studio/web/app.py`、`drama_studio/web/static/remake.{html,css,js}`）**：
  - **按需选配零打扰**：新增 `multiview`（「3D多角度四视图（选配）」，默认不勾选，常规商品保持原有 5 项；支持点「仅生 3D 四视图」一键单出），勾选时按需展开四视图样式选择（`ortho_4` 正/左/背/右标准正交四视图 vs `iso_4` 含 45° 立体斜视四视图）、侧面/背面结构文字补充说明与最多 2 张侧/背面参考图补传。
  - **多参考图按子项智能路由**：`ego_flow_image_runner.mjs` 支持按文件名追踪并同时附着多张参考图（`multiview` 挂全量正+侧/背参考图还原真实背面，其余常规主图/SKU 仅挂主正面参考图防正反混淆）。
  - **一键无损切分 4 张单视角白底图**：新增 `POST /api/image-studio/jobs/{job_id}/items/{item_id}/split-views` 与卡片「切分4视角」按钮，本地将 `2×2` 四视图母图无损裁切居中为 4 张独立纯白底正方形高清图，支持单张下载、整套 ZIP 打包与一键存入产品库。

## 2026-12-26（前端 v1.21.0 · 产品生图双子页签分栏 + 管理员按员工人员分类筛选 + 2000 批海量跳页分页）
- **产品生图工坊多人海量排版升级（`drama_studio/web/static/remake.{html,css,js}`、`drama_studio/web/app.py`、`drama_studio/image_studio.py`）**：
  - **内部双子页签分栏**：将「新建产品套图」表单与「套图队列与画廊」拆为独立子页签（新建页顶部同步显示活跃出图快捷入口，提交后自动切入画廊，且 `generating / queued` 活跃或重抽批次自动置顶第 1 页）。
  - **管理员人员分类筛选与多维过滤**：`GET /api/image-studio/jobs` 新增 `owner_user_id` 与 `status` 参数（严格保留普通员工本人隔离）；前端为管理员新增「按员工分类快捷胶囊（显示每人生成批数）」与员工下拉框联动，并新增状态（排队与生图中 / 已完成 / 异常）及文案语言筛选。
  - **海量分页扩容**：接口与存储层查询上限由 `100 / 500` 扩容至 `2000` 批，分页栏新增输入页码一键直跳与 `localStorage` 每页批数偏好记忆，同时修复 `#doneScopeControl .seg-btn` 选择器作用域防止与生图分栏按钮互相干扰。

## 2026-12-25（前端 v1.20.0 · 全项目深度体检升级：产品生图项目隔离/提示词精修/零闪烁分页 + 产品库尺寸快填 + 后台线程自愈与历史切片归档）
- **产品生图工坊专项加固（`drama_studio/image_studio.py`、`drama_studio/config.py`、`scripts/ego_flow_image_runner.mjs`、`drama_studio/web/static/remake.{html,css,js}`）**：
  - **单任务独立 Flow 项目与防串图**：移除跨任务共用的全局 Flow 项目 URL 默认值，每条新任务在 Google Flow 自动新建独立项目并以 `ref_<job_id>.jpg` 唯一命名参考图（仅单任务内重试/单张改词重抽复用本任务项目 URL），根绝多同事上传不同商品时的同名参考图串图隐患。
  - **英文尺寸自动翻译 + 反原图标尺/底字残留**：新增 `format_size_spec_for_language()` 将英文模式下的中文尺寸词（如 `直径5.5cm`）自动转为标准英文（`Diameter 5.5cm`），全局锁模指令与 SKU 图升级为仅保留 3D 物理产品本体、彻底剥离原参考图自带的尺寸标尺与底部文字。
  - **真实格式后缀落盘 + 零闪烁增量刷新 + 分页筛选**：下载后按魔数与 `PIL` 真实编码校准 `.jpg` / `.png` / `.webp` 后缀并启动自动修复历史记录；`_sync_progress_file_into_db()` 仅在状态真实变化时写库并记录单图 `completed_at`，前端改为 `job_id + item_id` 双层增量 DOM 更新，彻底消除每 4 秒全量重下 2K 大图与闪屏；补齐员工筛选、搜索、分页与排队取消。
- **产品库与新建页极速补尺寸（`drama_studio/web/static/remake.{html,css,js}`）**：
  - 产品库顶部新增「⚠️ 待补尺寸 (N)」一键筛选芯片，未填尺寸卡片直接在卡片内渲染单行快填框（回车即存）；新建复刻与产品生图选中缺尺寸旧产品时支持就地填写并自动同步回写共享产品库。
- **后台线程防崩自愈、日志降噪与磁盘无损归档（`drama_studio/remake_worker.py`、`drama_studio/remake_store.py`、`drama_studio/remake_autofix.py`、`drama_studio/web/app.py`、`drama_studio/cli.py`）**：
  - 修复员工删单与后台派单并发时的 `FileNotFoundError` 撞死 `remake-prep-agent-worker` 线程隐患：三大后台循环全量补齐顶层异常护栏、`FileNotFoundError` 静默收尾与 `trigger()` 线程自愈重拉起；`count_active_workbench_tasks()` 纳入活跃生图任务保护热重启。
  - 启动时挂载 Windows Proactor `WinError 10054/10053` 静默异常过滤器，消除视频流拖动断连堆栈刷屏。
  - 新增 `cleanup_old_remake_intermediates()`、`cleanup_expired_sessions()`、CLI `remake-cleanup`、管理员接口 `POST /api/remake/maintenance/cleanup` 及每日自动维护：对已完成超 7 天且无未结反馈的任务无损清理 `source_shots/`、`generated_shots/` 与单帧抽帧，100% 保留最终双母版成片、原片与质检拼图。

## 2026-12-25（前端 v1.19.1 · 修复产品生图未出图卡片误显裂图/虚假已完成及多张连出稳定性）
- **修复批量生图进度同步误写 `output_rel` 导致裂图（`scripts/ego_flow_image_runner.mjs`、`drama_studio/image_studio.py`、`drama_studio/web/static/remake.js`）**：
  - `ego_flow_image_runner.mjs` 修正初始化逻辑：未跳过的 `pending` 子项 `output_path` 置空，避免被后端误写为已完成；多张连出时增强切张前残留提示词清空与「上传的内容」按文件名精准复用。
  - `image_studio.py` 的 `_sync_progress_file_into_db()` 与 `retry_image_studio_job()` 强校验目标图片文件真实存在且体积 `≥1KB` 才允许记为 `done` 与写入 `output_rel`，彻底杜绝虚假完成与裂图；前端仅对 `status === "done"` 卡片展示图片与下载按钮。

## 2026-12-25（前端 v1.19.0 · 上线「产品生图工坊」：Ego Lite × Google Flow Nano Banana 3 电商套图自动化）
- **新增电商产品套图生成系统（`drama_studio/image_studio.py`、`scripts/ego_flow_image_runner.mjs`、`drama_studio/web/app.py`、`drama_studio/config.py`、`drama_studio/web/static/remake.{html,css,js}`）**：
  - **5 大电商套图智能规划**：支持基于产品库已有商品或上传产品图，按需勾选并生成「电商主图」「产品介绍 / 卖点图」「产品尺寸详情图」「适用场景实拍（2 张）」「SKU 规格变体图（按规格批量生成）」，支持英文（默认，适配 TikTok Shop / Amazon）、简体中文与纯无字底图 3 种文案模式，及智能/自定义画幅与 2K/1K 清晰度。
  - **Ego Lite 确定性操作 Google Flow**：新增 `scripts/ego_flow_image_runner.mjs` 驱动本机已登录 Ego Lite 直入 Google Flow `/image`（Nano Banana 3）直出模式，自动将上传参考图压缩为轻量 JPEG（≤1536px）加速上传、设置比例与分辨率、生成后直拉高清原图落盘并实时同步进度；遇登录过期或可见人机验证自动暂停并 `handOff()` 移交人工。
  - **独立串行队列与工作台闭环**：新增 SQLite `image_studio_jobs` 表与独立后台线程 `ImageStudioWorkerManager`（完全不占双 5080 视频渲染队列）；支持员工账号隔离、单张改词重抽、整套打包 ZIP 下载与任意成图一键「存入公司产品库」。

## 2026-12-25（前端 v1.18.0 · 拆分为独立「任务队列」与「成片库」双页签 + 成片库分页与加载优化）
- **导航与视图解耦（`drama_studio/web/static/remake.{html,css,js}`、`drama_studio/web/app.py`、`drama_studio/remake_store.py`）**：
  - 将原「任务与成片」拆分为侧边栏两个独立页签：**「任务队列」**（`#viewTasks`，专注进行中/排队中/异常失败与出片倒计时，清空时提供直达「成片库」入口）与 **「成片库」**（`#viewDone`，独立浏览全部已完成视频，角标实时显示成片总数）。
  - **成片库完整分页 + 性能优化**：将 `GET /api/remake/jobs` 与 `list_remake_jobs()` 上限提升至 `2000`（解决超过 100 条后旧成片被截断的问题）；前端新增每页 `12 / 24 / 48` 条分页切换（持久化到 `localStorage`）、智能页码与页码直跳、以及「纯换品 / 去重二创」模式筛选；非成片库页签不挂载 `<video>`，翻页自动释放上一页媒体缓冲，彻底消除数百条视频同页卡顿。

## 2026-12-25（自动修复批次 `af_20261225_113548_515cb6` · 根治中远景产品模具纹理丢失退化为光面纯色球问题）
- **根治质检工单 `fb_20261224_173338_ac182a`（关联任务 `rm_20261224_160849_2d9fb6`，中远景省略产品几何凹槽与发光灯环并写成纯色轮廓剪影导致成片变成光面小球）**：
  - `drama_studio/remake_agent.py`（`build_remake_analysis_prompt`）与 `drama_studio/remake_worker.py`（`_write_analysis_brief`）升级**产品尺寸与景别细节分级平衡铁律**：强制所有含产品的镜头在 `subject_definitions` 的 `<Subject 1>` 中逐字复用完整的「尺寸锚点 + 模具凹槽/花瓣/纹理/发光灯环特征」（严禁只在特写镜写模具结构而在中远景删减）；中远景 `detailed_description` 在禁用 `clearly visible` 防放大的同时，显式禁止 `sphere silhouette`、`purely/strictly as a ... silhouette`、`plain smooth featureless` 等抹除产品外观细节的纯轮廓剪影写法，改用自然远距模具质感描述。
  - `drama_studio/remake_store.py` 在 `save_remake_plan()` 中新增 `_validate_product_appearance_consistency()` 代码级硬校验护栏：自动拦截含产品镜头将产品写成纯轮廓/无纹理剪影（如 `purely as a ... sphere silhouette`）或跨镜头阉割 `<Subject 1>` 模具/LED 结构特征词的 `plan.json`（兼容纯角色反应镜、空镜 `v2v` 与双形态花瓣轮廓描述零误伤）。
  - 新增针对性回归测试 `test_product_mold_fidelity_guard_blocks_silhouette_and_feature_drop`（`tests/test_remake_workbench.py`），并将根因避坑规则记入 `docs/LESSONS.md`。

## 2026-12-25（前端 v1.17.0 · 上线「自动修复运维员」Bot：每日定时批量修复、回归测试与无损热更新闭环）
- **新增问题反馈全自动修复、测试与发布闭环（`drama_studio/remake_autofix.py`、`drama_studio/remake_store.py`、`drama_studio/remake_worker.py`、`drama_studio/cli.py`、`drama_studio/web/app.py`、`drama_studio/config.py`、`.agents/skills/remake-autofix-engineer/SKILL.md`）**：
  - **定时巡检 + 零浪费调度**：后台 `_prep_loop()` 新增最低优先级每日定时触发器（默认 `02:30`，由 `REMAKE_AUTOFIX_SCHEDULE_TIME` 配置，`remake_meta` 持久化防当日重复触发）；无待修工单 0 Token 跳过；运行前自动检测 `git status --porcelain`，存在未提交人工改动时安全跳过不混代码。
  - **高智商受管 Worker 自动关窗**：默认使用 `gemini-4-carbon` + `high` 档位通过 Orca 受管 Worker（`worker-start` / `worker-release` / `worker-stop`）运行，完单、超时或无额度自动释放关闭窗口；内置 3 轮排错熔断与自动回滚纪律。
  - **无损空闲热重启与全链路 CLI**：新增 `remake-autofix-status`、`remake-autofix-run`、`remake-autofix-finish` 与 `remake-safe-restart`（等待 0 活跃视频渲染/分析/质检任务后再经 Watchdog 重启并验证 200 健康）。
  - **管理员前端看板（`v1.17.0`）**：新增 `GET /api/remake/autofix/status`、`POST /api/remake/autofix/run` 及「问题反馈」顶部「自动修复运维员」实时状态条与一键「立即批量修复」按钮。

## 2026-12-24（前端 v1.16.0 · 问题反馈新增「已修复」状态追踪与修复说明展示）
- **成片问题反馈增加系统修复闭环追踪（`drama_studio/remake_store.py`、`drama_studio/web/app.py`、`drama_studio/cli.py`、`drama_studio/web/static/remake.{html,css,js}`）**：
  - `remake_feedbacks` 表自动迁移新增 `is_fixed`、`fix_summary`、`fix_commit`、`fixed_at` 字段；`get_feedback_stats()` 新增 `pending_code_fix_count` 与 `fixed_count` 统计；`list_remake_feedbacks()` 支持 `is_fixed` 筛选。
  - 新增 `POST /api/remake/feedbacks/{feedback_id}/fix`（管理员标记/取消已修复）与 CLI 命令 `remake-feedback-fix <feedback_id> --summary "..." [--commit <sha>] [--undo]`，以及 `remake-feedback-list --unfixed-only / --fixed-only`。
  - 前端「问题反馈与 AI 质检」升级为 `v1.16.0`：已修复反馈卡展示醒目绿色「✅ 已修复」状态与「系统已修复并上线生效」修复说明区（员工可见通俗修复内容，管理员额外可见 commit 号并支持网页一键标记/取消），管理员统计栏新增「✅ 已修复 / 待系统修复」快捷筛选胶囊与修复状态下拉框。

## 2026-12-24（8767 质检反馈首轮系统级修复 · 小件尺寸防放大留白 + 空镜自动原生 `v2v` 防脑补）
- **根治质检工单 `fb_20261224_091943_1de8a2`（小件产品中远景放大 1.5×～2.5× 失真 + 近景漏改背景）**：
  - `drama_studio/remake_store.py` 增强 `normalize_product_reference_image()`：新增 `_infer_product_canvas_occupancy()` 与 `_detect_uniform_light_studio_bg()`，除透明底 RGBA 外，对不透明白底/浅灰底紧贴构图商品图按 `size_spec` 自动重排至 `1024×1024` 居中棚拍画布（`≤7cm` 小件压至 `50%` 占比、`7~12cm` 压至 `60%`、其余保持 `72%`；实景非纯底图原样保护不误裁）。
  - `drama_studio/remake_agent.py`（`build_remake_analysis_prompt`）与 `drama_studio/remake_worker.py`（`analysis_brief.md`）新增**景别细节分级铁律**（中/远景严禁写 `clearly visible` 微纹理/LED 灯环/沟槽等细节词，避免模型为画清细节强行放大产品）、**小件紧凑类比铁律**（`≤8cm` 小件禁用半张猫脸等宽泛类比，改用 `ping-pong-ball sized / smaller than a cat's paw`）及**全镜（含近景特写）100% 统一换背景铁律**。
- **根治质检工单 `fb_20261223_171115_df23b3`（空镜/产品出画镜脑补出飞碟 + 背景道具残留卡通眼）**：
  - `drama_studio/h3_client.py` 升级 `generate_rv2v()`：当 `reference_images` 为空列表时自动路由至副机原生 `/api/v1/generate/v2v`（零参考图，保留原视频动作底片与提示词），彻底杜绝给空地板镜强塞产品图导致模型脑补变形玩具。
  - `drama_studio/remake_store.py` 放开 `save_remake_plan()` 允许空镜/产品出画镜使用 `reference_images: []`，并新增硬校验拦截空镜提示词中误残留 `<Picture N>`；同步补全非空 `reference_images` 路径合法性与存在性校验。
  - `drama_studio/remake_agent.py` 新增**空镜/产品出画镜防脑补铁律**与**背景道具防原片卡通眼/人脸/贴纸残留铁律**（`plain unbranded minimalist props with zero cartoon eyes, zero faces, zero decals`）。
- 补充 2 组回归测试 `test_small_product_white_bg_margin_normalization` 与 `test_empty_shot_v2v_routing_and_plan_validation`（`tests/test_remake_workbench.py`）。

## 2026-12-23（前端 v1.15.0 · 左侧栏「问题反馈与 AI 质检」+ 专属「成片质检员」受管 Worker）
- **新增成片问题反馈与 AI 自动质检排查闭环（`drama_studio/remake_qa.py`、`drama_studio/remake_store.py`、`drama_studio/remake_worker.py`、`drama_studio/web/app.py`、`drama_studio/cli.py`、`drama_studio/web/static/remake.{html,css,js}`）**：
  - **SQLite 反馈表与 6 大归因体系**：新增 `remake_feedbacks` 表，支持 `user_note_overload`（用户备注过多/越界/冲突）、`bad_product_asset`（产品图/尺寸不规范）、`bad_reference_video`（原片不适配）、`agent_plan_bug`（接单 AI 失误）、`model_physics_limit`（H3 模型波动）、`pipeline_bug`（工程合成缺陷）六大归因，并持久化 `is_user_prompt_issue` 与 `needs_code_fix`（为下一阶段全自动 AI 修复升级 Bot 预留标准巡检工单）。
  - **专属「成片质检员」受管 Worker（自动关窗、不占显卡）**：收到反馈后后台纯 CPU <2 秒自动从成片抽帧生成 `output_contact_sheet.jpg` + `qa_brief.md`，独立低优先级派发 Orca 受管 Worker（`gemini-helium` + `medium`，2~3 轮省流完结），完单/失败/超时自动 `worker-release` / `worker-stop` 释放关闭窗口；新增 CLI 命令 `remake-feedback-list`、`remake-feedback-report`、`remake-feedback-fail`、`remake-feedback-qa`。
  - **前端「问题反馈」板块与角色分层视图（`v1.15.0`）**：左侧栏新增「问题反馈」（成片库卡片支持一键「反馈」带入当前作品）；员工仅可选本人作品且看到温和建设性的原因解读与改进建议；管理员可看全员 6 大归因统计看板、原始 `plan.json` 核查证据、成片对比拼图及「只看需系统/AI修复」筛选。
  - 新增端到端回归测试 `test_feedback_qa_lifecycle_and_role_isolation`（`tests/test_remake_workbench.py`）。

## 2026-12-23（前端 v1.14.0 · 产品库单品纯图规范 + 真实尺寸锚点锁死跨镜比例）
- **系统根治生成视频中产品忽大忽小问题（`drama_studio/remake_store.py`、`drama_studio/web/app.py`、`drama_studio/remake_agent.py`、`drama_studio/remake_worker.py`、`drama_studio/web/static/remake.{html,css,js}`）**：
  - **产品库尺寸锚点持久化**：`remake_products` 新增 `size_spec`、`remake_jobs` 新增 `product_size_spec`（SQLite 自动迁移）；选产品库商品提单时自动继承该产品的真实尺寸锚点，并同步写入 `analysis_brief.md` 与接单派发 Prompt。
  - **前端强规范与引导**：产品库新增/编辑弹窗加入单品单色纯图强提醒（严禁 4 色合集图/拼图）、必填「产品真实尺寸/比例说明」与快捷模板按钮、入库单品勾选确认；产品卡片直观展示尺寸或「待补尺寸」标识；新建页选产品时展示关联尺寸（历史旧产品支持一键补充），临时上传同步必填尺寸。
  - **RGBA 透明底自动棚拍标准化**：新增 `normalize_product_reference_image()`，建单生成 `assets/product_clean.png` 时自动把 RGBA 透明底产品图转为 `1024×1024` 浅灰棚拍底（`#F4F4F4`）+ 72% 居中留白 RGB 图，消除透明边缘与爆框比例偏差。
  - **派单 Prompt 强制尺寸锁死铁律**：`build_remake_analysis_prompt()` 要求每镜 `<Subject 1>` 复用统一英文物理尺寸锚点、每镜 `detailed_description` 显式贴合原片物体轮廓尺寸，且 `remix` 替换宠物必须与原片同体型量级。
  - 补充端到端回归测试 `test_product_size_spec_and_rgba_normalization`（`tests/test_remake_workbench.py`）。

## 2026-12-22（8767 受管 Worker 启动自愈与派单错峰优化）
- **受管 Worker 启动失败自动释放残余红点窗 + 指数退避重试（`drama_studio/remake_agent.py`、`drama_studio/config.py`、`.env.example`）**：
  - 新增 `REMAKE_AGENT_WORKER_START_RETRIES`（默认 `2`，即最多 3 次尝试）与 `REMAKE_AGENT_WORKER_RETRY_DELAY_SEC`（默认 `4.0` 秒，指数退避 `4s`、`8s`）。
  - `worker-start` 失败时（覆盖 `start_failed`、`dispatch_input`、`lost track of its models`、`Antigravity couldn't start` 等），自动从 JSON（含 `residualResources`/`details`）或文本中提取残余 `dispatchId`（`ctx_*`），立刻调用 `worker-release`（必要时 `worker-stop` 兜底）清理残余红点标签页；瞬态启动失败自动退避重试（排除明确额度耗尽错误），重试耗尽后仍确保最后一次残余窗口已释放并给出清晰报错。
- **派单并发上限 + 启动错峰冷却（`drama_studio/remake_agent.py`、`drama_studio/remake_worker.py`、`drama_studio/remake_store.py`、`drama_studio/config.py`）**：
  - 新增 `REMAKE_AGENT_WORKER_START_COOLDOWN_SEC`（默认 `4.0` 秒）进程级启动错峰锁，确保相邻两次 `worker-start` 至少间隔冷却时长，避免瞬时并发撞击 Antigravity 后台。
  - 新增 `REMAKE_AGENT_WORKER_MAX_CONCURRENT`（默认 `1`，需要时可通过 `.env` 调大）与 `count_jobs_in_status()` / `dispatch_next_waiting_analysis_job()`，明确约束第 2 阶段同时运行的受管 Worker 并发数。
  - 在 `tests/test_remake_workbench.py` 补齐 3 组单元测试，覆盖残余红点窗自动释放与重试成功、重试耗尽全量释放与清晰报错、以及启动错峰冷却与并发上限控制。

## 2026-12-22（前端 v1.13.0 · 新建复刻参考视频 30 秒时长上限前后端双校验）
- **新增参考视频 30 秒时长上限拦截（`drama_studio/config.py`、`drama_studio/web/app.py`、`drama_studio/web/static/remake.{html,css,js}`）**：
  - 后端新增 `REMAKE_MAX_VIDEO_DURATION_SEC`（默认 `30` 秒，含 0.5 秒封装容差）与 `_validate_reference_video_duration()`，在 `POST /api/remake/jobs` 和 `POST /api/remake/preview-video` 中用 `ffprobe` 硬拦截超长视频（返回 `400` 明确提示）。
  - 前端在选视频阶段即时读取元数据时长（并在预览文件名旁展示精确秒数），超过 30 秒立刻清空并展示醒目红框提示；Windows H.265/MOV 走服务端兼容预览时也会即时触发 400 超长拦截。
  - 新增端到端回归测试 `test_remake_video_duration_limit`（`tests/test_remake_workbench.py`）。

## 2026-12-21（受管 Worker 新增专属模型与思考档位配置）
- **新增受管 Worker 模型与思考档位环境变量（`drama_studio/config.py`、`.env.example`、`drama_studio/remake_agent.py`）**：
  - 新增 `REMAKE_AGENT_WORKER_MODEL`（默认 `gemini-helium`）与 `REMAKE_AGENT_WORKER_EFFORT`（默认 `medium`），与旧版 `launch` 模式的 `REMAKE_AGENT_MODEL` / `REMAKE_AGENT_EFFORT` 解耦；设为空字符串时回退 Orca 默认配置。
  - `worker-start` 拼装命令时，只要 `REMAKE_AGENT_WORKER_MODEL` 非空即显式传入 `--model <id>`，若同时配置了 `REMAKE_AGENT_WORKER_EFFORT` 则显式传入 `--effort <level>`；并将实际生效的 `worker_model` / `worker_effort` 同步写入 `agent_dispatch.json` 便于排查。
  - 补充单元测试 `test_managed_worker_model_and_effort_config_variants`（`tests/test_remake_workbench.py`）并完成真机冒烟验证（`model=gemini-helium`、`effort=medium` 与完单自动释放至 `terminalState=released`）。

## 2026-12-21（8767 复刻工作台改用 Orca 受管 Worker 自动接单与自动关窗）
- **第 2 阶段自动派单升级为 Orca 受管 Worker（方案 A：`orca orchestration worker-start` + 自动释放关窗）**：
  - `drama_studio/config.py` 与 `.env.example` 新增 `REMAKE_AGENT_DISPATCH_MODE`（默认 `worker`，向下兼容旧版 `launch`）、`REMAKE_AGENT_COORDINATOR_HANDLE`、`REMAKE_AGENT_RUN_ID` 与 `REMAKE_AGENT_WORKER_STOP_GRACE_SEC`（默认 20 秒）。
  - `drama_studio/remake_agent.py` 新增 `ensure_orca_coordinator()`：面向无 `ORCA_TERMINAL_HANDLE` 的独立后台进程（如 `workbench_watchdog.ps1`），自动复用并持久化全机唯一的轻量协调器终端（`remake-workbench-coordinator`）与编排 `Run`（`projects/remake_jobs/.orca_coordinator.json`），协调器失效时自动重建重试；派单改走 `orca orchestration worker-start --spec-file agent_prompt.md`（不传 `--keep-open`，避免 PowerShell 引号转义，原生以 Structured Chat 模式稳定运行且支持 `--model` / `--effort`），并在 `agent_dispatch.json` 完整落盘 `dispatch_id` / `task_id` / `run_id` / `coordinator_handle` / `terminal`。
  - `drama_studio/remake_agent.py`、`drama_studio/remake_store.py`、`drama_studio/remake_worker.py`、`drama_studio/cli.py` 与 `drama_studio/web/app.py` 贯通 `ctx_*` 受管 Worker 生命周期：任务指令新增完单 `worker_done` 汇报指引；后台快检兼容 `worker-show` + `worker-read`（含 transcript 额度/异常捕获）；任务提交 `plan.json`、失败、无额度、超时、重试或删除时自动通过 `worker-release`（已 settled 秒关）与 `worker-stop`（超时/忘发 `worker_done` 兜底强关）即时关闭窗口并标为 `closed:ctx_*`，外部手工执行 `remake-submit-plan` / `remake-fail` 亦自动释放窗口且内置防 Worker 自杀保护。
  - 补充 2 组受管 Worker 回归测试（`tests/test_remake_workbench.py`），全部 30 项测试通过并完成独立后台环境真机自动开窗 + 自动关窗验证。

## 2026-12-21（接单 Bot 极速低耗优化 + 前端 v1.12.0 任务状态页拆分）
- **接单 Bot 彻底根治历史窗口积压与重启误唤醒（方案 A：`--surface terminal` + 完单即销毁标签页）**：
  - 将默认派单表面切换为 `REMAKE_AGENT_SURFACE=terminal`（`drama_studio/config.py`、`.env.example`、`.env`），派单时自动将完整省流指令写入任务目录 `agent_prompt.md` 并以无引号/无换行单行引导词投递终端，杜绝 Windows PowerShell 转义风险。
  - `drama_studio/remake_agent.py` 新增 `is_orca_terminal_handle()`、`close_orca_agent_terminal()` 并让 `inspect_orca_agent_session()` 原生兼容 `orca terminal show`。
  - `drama_studio/remake_store.py` 与 `drama_studio/remake_worker.py` 新增 `cleanup_finished_agent_terminals()`：任务无论提交 `plan.json` 入队、失败、无额度还是超时，后台常驻守护线程都会在 3 秒宽限期后自动执行 `orca terminal close --terminal <handle> --tab` 销毁该终端与标签页并将句柄标为 `closed:<handle>`，彻底实现 0 残留窗口、无需等待凌晨 03:00 清理、重启 Orca 永不误唤醒旧单。
- **接单 Bot（`复刻接单员`）零降质 Token 瘦身优化（`drama_studio/remake_agent.py`、`drama_studio/remake_worker.py`、`.env`）**：
  - 派单指令与拉片简报内联精简 `RemakePlan` JSON 字段清单及 6 段 `Ref2VA` 提示词铁律，**显式禁止**接单 Bot 翻查 `SKILL.md` / `AGENTS.md` / 任何 `.py` 源码及扫仓命令，**显式禁止** `read_file` 整条 `reference.mp4` 和批量全读 `S*_start/mid/end.jpg`（默认仅看 `contact_sheet.jpg` + 产品图，特写模糊镜按需最多补看 1~2 张 `S*_mid.jpg`）。
  - 音频改为按需读取：`preserve_source` / `ai_generated` 模式不读 `reference_audio.wav`，仅 `auto` / `product_sfx` 听 1 次原片音频；干净产品图直接复用，不乱拉子智能体重复读图，将单任务 LLM 往返从 12~26 轮压缩至 3~4 轮。
  - 将 Orca Bot「复刻接单员」默认配置与 `.env` 同步锁定为 `gemini-4-neon` + `medium`（告别默认 `high` 深度思考过度消耗），新增回归测试 `test_remake_analysis_prompt_token_guardrails`。
- **「任务与成片」布局重构为「进行中 / 排队中 / 异常失败」状态标签页（前端 v1.12.0，`drama_studio/web/static/remake.{html,css,js}`）**：
  - 将原先混排在单个列表里的运行中、排队中与失败任务拆分为独立状态页：「进行中」只展示正在渲染/合成/拉片/切镜的任务并按最快出片顺序置顶，「排队中」按真实 FIFO 接单顺序展示等待队列，「异常失败」仅在存在失败任务时显示。
  - 「进行中」页面顶部摘要与任务卡片突出展示剩余出片时长与预计完成时间点（如 `预计约 8 分钟完成（约 14:22）`），超 60 分钟自动格式化为 `X小时XX分`；左侧跨页迷你进度卡同步改为优先锁定当前正在渲染的视频，点击直达对应状态页。

## 2026-12-21（v1.11.1 · 修复双卡长跑掉卡 + v1.11.0 暂停/恢复前端任务接单）
- **修复双 5080 并发渲染长跑中途掉卡、退化为单卡慢跑的根因（`drama_studio/remake_worker.py`）**：
  - **修复预取锁竞态导致副卡自杀**：新增 `prefetch_in_flight` 计数器与 `"fetched" / "busy" / "empty"` 三态返回，防止两张卡在任务切换瞬间并发抢 `claim_lock` 时，未抢到锁的那张卡误判全局空闲而退出并永久丢弃槽位。
  - **修复节点中途异常永久封禁不重连**：将连续失败 2 次的节点改为临时隔离写入 `standby_map`，且多卡集群始终常驻 `_rejoin_monitor` 探活线程，节点恢复在线后自动热重连回到双卡并发；状态摘要改为动态反映当前存活卡数。
  - 补充端到端防复发回归测试 `test_dual_gpu_prefetch_race_and_mid_pipeline_rejoin`（`tests/test_remake_workbench.py`）。
- **新增前端「暂停 / 恢复任务接单」开关（v1.11.0）**：
  - 新增单源状态文件 `drama_studio/web/static/intake_state.json`，当前已置为暂停接单状态；前端每 15 秒及提交前自动同步，暂停时在「新建复刻」顶部展示横幅并禁用提交按钮，已有队列渲染与成片库预览/下载不受影响。
  - 后端 `drama_studio/web/app.py` 新增 `GET/POST /api/remake/intake` 并在 `POST /api/remake/jobs` 增加 503 强拦截；管理员左下角新增一键切换按钮；CLI 新增 `drama-studio remake-intake --pause|--resume`。

## 2026-12-16（前端 v1.10.0 · 产品库专属纯净音效与按节拍自动融入）
- **上线「产品专属纯净音效库」与按原片动作能量节拍自动融入引擎（v1.10.0）**：
  - **产品库音效绑定**（`drama_studio/remake_store.py`、`drama_studio/web/app.py`）：`remake_products` 新增 `sfx_filename` / `sfx_label` / `sfx_duration_sec` 字段，新增 `POST/DELETE/GET /api/remake/products/{product_id}/sfx` 接口与 `normalize_audio_to_wav()`，支持直接上传 WAV/MP3 或纯发声短视频自动抽音并归一化为 44.1kHz stereo WAV；提单选中该产品时自动带入 `assets/product_sfx.wav`，亦支持单次任务临时上传/替换产品音效。
  - **按动作节拍自动融入引擎**（`drama_studio/remake_worker.py`）：新增 `audio_source = "product_sfx"` 与 `_build_beat_synced_product_sfx_wav()`，自动错位铺底 + 跟踪原片发声能量包络平滑门控 + 轻压 H3 环境拟音底噪 + 无感知声学去重，解决抖音爆款原片里“产品声效与中文对话混死在同一条音轨”导致欧美投放穿帮的难题。
  - **前端升级至 `v1.10.0`**（`drama_studio/web/static/remake.{html,css,js}`、`version.json`、`index.html`、`app.js`）：产品库卡片与编辑弹窗新增专属音效试听/上传/移除；新建复刻页新增「融入产品音效」模式与自动关联专属音效预览条；更新接单 Agent 提示词与 Skill 规范。

## 2026-12-16（前端 v1.9.0 · 产品原声保护、无感知防判重与智能体听音）
- **修复复刻视频丢失产品专属原声问题（v1.9.0）**：
  - **音频策略 Schema 与持久化**（`drama_studio/remake_store.py`、`drama_studio/web/app.py`）：任务表新增 `audio_mode`（`auto` / `preserve_source` / `ai_generated`）、`audio_dedupe` 与 `reference_audio_rel`；`RemakePlan` / `RemakeShotPlan` 新增全局及单镜粒度 `audio_source`（`inherit` / `generated` / `source` / `mix`）、`source_audio_volume`、`generated_audio_volume` 与 `audio_dedupe`。
  - **FFmpeg 逐镜原声对齐 + 无感知防判重微调**（`drama_studio/remake_worker.py`）：`composite_remake_masters` 支持逐镜按 `source_shots/S*.mp4` 精确对齐保留原声或与 H3 音频混音，开启 `audio_dedupe` 时自动施加无感知声学去重链（高通 + 柔和 EQ + `+0.8%` 音高/倍速精确补偿 + 极低粉噪底噪），在 100% 保真产品原声同时打散音频指纹；新增零显卡耗时 `recomposite_remake_job` 与 CLI 命令 `drama-studio remake-recomposite`。
  - **预处理听音提取与双模态接单**（`drama_studio/remake_worker.py`、`drama_studio/remake_agent.py`、`.agents/skills/tiktok-rv2v-remake/SKILL.md`）：预处理自动提取 16kHz 原片音频 `audio/reference_audio.wav` 并计算逐镜响度/峰值/活跃度写入 `analysis_brief.md`，自动接单指令强制要求 AI 听原片区分产品专属音效与冲突中文口播。
  - **前端提单页升级（v1.9.0）**（`drama_studio/web/static/remake.{html,css,js}`、`version.json`、`index.html`、`app.js`）：第 3 步新增「音频处理方式」三选一卡片与「原声防判重微调」勾选开关，同步更新填写说明书与任务素材详情弹窗。

## 2026-12-15（前端 v1.8.1）
- **区分排队等待时长与实际渲染耗时（v1.8.1）**：
  - 在 `drama_studio/web/static/remake.js` 中新增 `buildLiveStatusMeta()` 与 `formatDurationSec()`：排队任务明确显示「已排队 X小时Y分 · 前方 N 单处理中」，渲染中任务拆清「当前镜已画 X分Y秒 · 含排队共 Z小时」，尾隙预取待卡任务明确标为「已预取 · 等待空闲显卡」，彻底消除单条卡死误解。

## 2026-12-15（前端 v1.8.0）
- **新建复刻页内置「填写前必看说明书」与一键模板（v1.8.0）**：
  - 在 `drama_studio/web/static/remake.{html,css,js}` 的「新建复刻任务」页新增顶部按钮、暖色必看横幅、第 3 步说明入口、输入框精简防呆提示及 `#guideModal` 完整说明书弹窗，明确「纯换品 vs 去重二创」选型、留空默认策略、备注 4 大有效控制项与 6 大禁区，并支持 4 套高频备注模板一键套用。
  - 新增团队可转发文档 `docs/员工使用手册.md`。

## 2026-12-15（后端稳定性与专属 Orca Bot 接单）
- **无额度自动 30 分钟冷却重试（`REMAKE_AGENT_QUOTA_RETRY_SEC=1800`）**：
  - 在 `drama_studio/config.py`、`drama_studio/remake_agent.py` 与 `drama_studio/remake_worker.py` 新增 `get_quota_cooldown_remaining_sec` 与 `requeue_due_quota_failed_jobs`：当 Orca 触发无额度/限流错误时，系统在 30 分钟冷却期内暂停继续消耗后续 `waiting_analysis` 队列（防止整队雪崩失败），满 30 分钟后自动按 FIFO 每次放回 1 单试探恢复，额度恢复后全队列自动恢复流转；人工恢复额度后也可随时点「重试」立即解除冷却。
- **专属 Orca Bot 自动接单（`REMAKE_AGENT_BOT_NAME`）**：
  - 在 `drama_studio/config.py`、`drama_studio/remake_agent.py`、`drama_studio/remake_worker.py` 与 `.env.example` 新增 `REMAKE_AGENT_BOT_NAME` 配置（已绑定本机 `复刻接单员` Bot），自动实时解析 Bot 专属 `folder-workspace` 发起独立会话接单，不再刷屏主开发工作树标签栏；并显式通过 `uv --directory "<repo_root>"` 执行入队/报障命令。
- **第 2 阶段智能体会话第一层快速失败检测**：
  - 新增 `inspect_orca_agent_session` 与 `check_analyzing_jobs_fast`（20 秒周期 + 25 秒启动宽限期），可在约 20–45 秒内识别 Orca 模型额度耗尽/429 或异常提前结束，避免卡死 20 分钟超时；支持 `structured-agent-session-<uuid>` 与裸 UUID 归一化。
- **系统体检 P0/P1/P2 修复**：
  - 修复 `_seed_initial_products_once()` 重复拷贝自增漏洞并隔离测试产品目录；新增渲染批次内离线 GPU 节点每 30 秒自动探活热回切；补齐 `/studio` 与旧 API 登录鉴权、敏感字段脱敏及登录暴力破解限流。

## 2026-12-15（前端 v1.7.1）
- **任务标题改为系统自动生成并启用 8767 开机自启常驻服务（v1.7.1）**：
  - 移除 `drama_studio/web/static/remake.html` 中手动填写的「任务标题」输入框，改由系统在提交时自动生成「产品名 · 模式 · 月日-时分」可读标题。
  - 安装并启动 Windows 计划任务 `DramaStudioWorkbench8767`（与 `MiniMaxH3CacheCleanup`），将 8767 复刻工作台切换为独立开机自启、崩溃自动拉起的常驻守护进程。

## 2026-12-15（前端 v1.7.0）
- **跨任务双卡尾隙预取流水线、排队 ETA 展示与 8767 独立常驻守护（v1.7.0）**：
  - 调度引擎（`drama_studio/remake_worker.py`）：新增 `run_remake_render_pipeline` 跨任务全局多卡调度器，队首任务保持最高优先级，当进入尾镜或独立 CPU FFmpeg 合成阶段时，空闲 RTX 5080 自动预取下一条 `queued_render` 任务，彻底消除任务间 GPU 空闲间隙。
  - 排队位次与 ETA（`drama_studio/remake_store.py`、`drama_studio/web/app.py`）：基于实测 RTX 5080 单帧耗时与多卡槽位数自动计算每条任务的 `queue_jobs_ahead`、`queue_total_active` 与 `eta_minutes`（严格不泄露其他员工任务内容）。
  - 前端（`remake.{html,css,js}`、`version.json`）升级至 `v1.7.0`：进行中任务卡片顶部新增「前方 N 单排队 / 预计剩余 ~X 分钟」实时徽章。
  - 常驻守护与磁盘清理（`scripts/`）：新增 `workbench_watchdog.ps1`、`install_workbench_daemon.ps1` 与 `cleanup_comfy_cache.py`，通过 Windows 计划任务实现 8767 独立常驻、崩溃 3 秒自愈、开机自启及每日凌晨 4 点自动清理 7 天前 ComfyUI 缓存。

## 2026-12-15（前端 v1.6.0）
- **前端工作台 8 项综合体验与稳定性优化（v1.6.0）**：
  - 新建复刻支持 `XMLHttpRequest` 实时上传进度百分比进度条、自定义任务标题（自动回填文件名）及「临时产品图顺便存入公司产品库」开关。
  - 成片库卡片新增「素材」详情查看入口、多视频播放互斥暂停，以及 Windows 切「原片」遇到 H.265/MOV 编码的兜底提示与下载链接。
  - 产品库与新建选品区新增名称搜索与分类标签筛选；切页或切回前台时自动静默同步最新公共产品库。
  - 进行中任务列表改为按 `job_id` 增量更新顶部操作区与进度区，消除 4 秒轮询按钮闪烁与偶发吞点击。
  - 管理员成片库新增「按员工筛选」下拉框；全站弹窗统一支持 `Esc` 关闭，补齐产品弹窗 `ObjectURL` 释放与表单 `autocomplete` 属性。

## 2026-12-15（前端 v1.5.0）
- **进行中任务支持点击查看提交素材（v1.5.0）**：
  - 在 `drama_studio/web/static/remake.{html,css,js}` 新增 `#jobDetailModal` 素材详情弹窗：点击进行中任务卡片或「查看素材」按钮即可在线预览提交的参考视频与产品图，支持下载原视频与新窗口查看大图，后台轮询仅增量更新弹窗状态条不中断视频播放。

## 2026-12-15（前端 v1.4.0）
- **上线局域网多卡（双 RTX 5080）分镜级动态并发渲染与容灾调度（v1.4.0）**：
  - 配置与客户端层（`drama_studio/config.py`、`drama_studio/h3_client.py`）：新增 `H3_WORKERS` 多算力节点池解析、`H3WorkerNode` 与 `probe_h3_cluster` 并发集群探活，向下完全兼容原单节点配置；`drama-studio h3-status` 升级为多节点集群状态展示。
  - 并发调度层（`drama_studio/remake_worker.py`、`drama_studio/remake_store.py`）：新增分镜实时状态字段 `shot_states`，`run_remake_render_job` 升级为每卡 1 槽位动态抢单并行生成 `rv2v` 分镜（单节点异常自动转移至备用在线节点），`t2i` 角色定妆照仍先单次生成保证跨镜头一致性。
  - 前端（`remake.{html,css,js}`、`version.json`）升级至 `v1.4.0`：左下角支持多节点在线计数与悬停明细，分镜进度芯片可同时高亮多颗并行渲染中的镜头并标出对应算力节点；补充双机并发与容灾自动化回归测试。

## 2026-12-15（前端 v1.3.0）
- **新增员工账号登录系统、项目严格隔离与管理员员工管理（v1.3.0）**：
  - 数据库层（`drama_studio/remake_store.py`）新增 `remake_users`、`remake_sessions` 表及 `remake_jobs.owner_user_id` 字段；密码采用加盐 PBKDF2-SHA256 哈希存储，会话采用 30 天 `HttpOnly` Cookie 持久化。
  - 认证与权限层（`drama_studio/web/app.py`）：新增 `/api/auth/{me,register,login,logout,users}` 系列接口；首位注册员工自动成为管理员，后续员工自助注册为普通员工。
  - **严格按员工隔离**：普通员工仅能查看、操作与下载自己生成的任务及视频文件（包括 `/remake-files/{job_id}/...` 直链防越权校验）；管理员可查看全员项目并切换「全部员工 / 只看我的」。
  - **公共产品库全员共享**：所有已登录员工均可统一查看、点选、新增、改名与删除公司产品库。
  - 前端（`remake.{html,css,js}`）升级至 `v1.3.0`：新增登录/注册门禁页、左下角个人账号设置（改名/改密/退出登录）与管理员专属「员工管理」页面；补充端到端权限隔离回归测试 `test_employee_auth_and_strict_job_isolation`。

## 2026-12-15（前端 v1.2.1）
- **精简复刻工作台左下角入口（v1.2.1）**：
  - 移除 `drama_studio/web/static/remake.html` 左下角「切换到 AI 短剧带货工作台」跳转链接及冗余样式（`/studio` 路由仍保留可直访）。

## 2026-12-15（前端 v1.2.0）
- **新增前端版本号与「更新日志」弹窗机制（v1.2.0）**：
  - 新增单源版本清单 `drama_studio/web/static/version.json`，在首页（`/`）左下角与短剧工作台（`/studio`）顶部栏常驻展示当前版本号，点击可查看历次版本升级明细；支持自动探测服务端新版本并提示一键刷新。
  - 在 `AGENTS.md` 新增第八节规范，并在 `tests/test_remake_workbench.py` 新增 `test_frontend_version_consistency` 自动化强校验，确保每次前端变更必升级版本号、缓存参数与更新日志。
- **修复 Windows 电脑上传视频无法预览显示**：
  - 修复 `<input type="file">` 嵌套冒泡、重选同名文件不触发 `change` 与空 MIME / `.mov` 无法本地识别的问题。
  - 新增 `POST /api/remake/preview-video` 接口：当 Windows 浏览器无法本地解码 H.265/HEVC 或非常规编码时，自动调用 FFmpeg 生成轻量 H.264 兼容预览流（提交仍使用原始画质文件）。
- **修复成片播放自动刷新与卡顿**：
  - `drama_studio/web/static/remake.js` 改为按 `job_id` 增量复用成片库 DOM，彻底消除 4 秒轮询重建 `<video>` 导致的播放中断与卡顿；`/studio` 切回标签页时若工程未变也不再重载成片预览。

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
