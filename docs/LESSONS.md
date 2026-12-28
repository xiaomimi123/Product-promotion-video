# 踩坑与实战避坑记录（LESSONS.md）

### 2026-12-11 TikTok AI 带货视频消除“一眼 AI 感”与物理穿模的最佳链路（副机 MiniMax H3）
- **现象**：用 `r2v` 极速档（`draft` 480×864 + `dmad` 4步 Turbo + 4-bit 文本编码器）从零生成宠物带货视频时，画面出现过饱和（MeanSat 97~163 vs 真机 69）、暗部死黑、锐度暴跌 6~60 倍（狗毛/草地成油画磨皮），且从透明包装袋抽产品容易横向穿模；而用 Blender 手工 K 帧默认贝塞尔抛物线模拟弹跳再转 `rv2v` 时，球体显得像被轨道锁定、缺乏真实重力弹性脆感。
- **根因**：① 4 步 Turbo 蒸馏与低分辨率会抹平毛发/草叶高频细节并拉爆饱和度；② 纯 `r2v` 无视频动作参考，视频扩散模型缺乏 3D 拓扑碰撞概念导致拆袋穿模；③ 默认 Bezier 曲线在触地瞬间没有尖峰 V 形反弹与重力加速度。
- **避坑规则**：
  1. **主力出片链路**：优先走 **`rv2v`（真实爆款视频作 `source_video` 动作底片 + 纯净原厂模具产品图作 `reference_images`）+ INT8 文本编码器 + `736×1280` 25 步 HD 精绘（关 Turbo）**，完整继承真机物理弹跳、零穿模手势与低饱和自然光线；
  2. **平台去重二创**：在 `rv2v` 提示词与参考图中同步替换 **宠物定妆照 + 沙发颜色/客厅日常非节日布景 + 走廊地毯**，可做到 100% 保留真机物理动作的同时实现高原创度全年可投流；
  3. **成片光学后处理**：FFmpeg 渲染时统一叠加轻度手机锐化与微颗粒（`unsharp=5:5:0.55:3:3:0.0,noise=alls=4:allf=t+u,eq=saturation=0.97:contrast=1.01`）并保留 H3 原生逼真拟音 + 轻快低音量 BGM（`volume=0.16`），同时输出「无字幕纯净母版」与「TikTok 顶部白字黑边贴字终稿」双版本。

### 2026-12-14 Meta Muse Video 剧情对白片“人物闭嘴不动”与“后半段动作抢拍”踩坑
- **现象**：用 Meta Muse Video 1:1 复刻 22 秒古装第一视角剧情片（`ref_6a3a11`）时，虽然画面构图、人物、动作还原度极高，但出现三个问题：① 人物说话时嘴巴几乎不动（只微笑搓手）；② 要求 `6.3 秒` 的片段被网关按 `10 秒` 生成导致节拍拉散；③ 后半段才该入画的老伯和主角右手分别提早 `1.2s` 和 `2.3s` 抢跑入画。
- **根因**：① Muse 是音画联合扩散模型，唇部运动强绑定于音频分支是否生成说话人声，提示词里写“无长台词/不硬念”会直接锁死视觉分支人物闭嘴；② 小数时长（如 `6.3s`）易触发接口回退默认 `10s`；③ 未对中后段入画元素加前半段显式禁出约束。
- **避坑规则**：
  1. **剧情说话片必写完整双引号台词撬开嘴部**：绝不在声音层写“无对白/不硬念”，必须按秒数写清说话人语气与双引号中文台词（如 `Q235B` 转写为易读 `Q二三五B`），同时在动作里强调下颌与唇齿随台词大幅张合；即便后期计划静音贴原声，也能获得自然开口画面。
  2. **参数全落官方整秒档**：分段目标时长统一对齐 `5s / 6s / 8s / 10s`。
  3. **加前半段禁出锁**：对中后段入画的人物/手部，在前半段时间轴与否定清单显式写死「前 X.XX 秒严禁提前入画」。

### 2026-12-21 多卡长流水线渲染「静默掉卡、长期退化为单卡慢跑」根因
- **现象**：双 RTX 5080 集群两台节点均在线（`h3-status` 显示 `2/2`），但长队列连续跑多个任务后，其中一台显卡（`节点1`）长期处于 `0运行/0排队` 空闲状态，所有镜头仅由另一台显卡单卡串行渲染，进度条仍误显「2机并发生成」。
- **根因**：① 任务切换间隙两张卡同时触发 `_try_prefetch_next_job()`，先抢到 `claim_lock` 的卡正在准备新任务时，后抢锁的卡因 `acquire(blocking=False)` 返回 `False` 而看到 `_total_gpu_in_flight() == 0 and not _ordered_gpu_jobs()`，直接 `return` 退出并将自己永久移出 `alive_node_ids`；② 节点中途连续失败 2 次被 `alive_node_ids.discard()` 后从未回放进 `_rejoin_monitor` 探活表，且 `rejoin_thread` 仅在启动时存在初始离线节点才创建，导致该卡在整个长批次内永不重连。
- **避坑规则**：
  1. 跨任务预取必须用 `prefetch_in_flight` 计数器与 `"fetched" / "busy" / "empty"` 三态区分「其他卡正在预取」与「队列真为空」，任一卡在 `prefetch_in_flight > 0` 时绝不退出；
  2. 多卡集群只要配置节点数 > 1 就必须常驻 `_rejoin_monitor`，中途被隔离节点统一进入带冷却时间的 `standby_map`，探活恢复后立即热重连补回并发槽。

### 2026-12-21 自动接单 Bot 单任务暴烧 Token（每单 12~26 轮 LLM）根因与护栏
- **现象**：接单 Bot（`复刻接单员`）在短时间内消耗大量 Token，单条 5~9 镜视频的拉片写词任务往往持续 12~26 轮工具调用。
- **根因**：① `.env` 未指定思考档位，`antigravity` 默认落到 `gemini-4-neon` 的 `high` 档；② 派单指令未内联 `RemakePlan` 精简 Schema 反而让 Bot 去读 `SKILL.md`，导致 40% 任务每单都用 `Get-ChildItem`/`Select-String` 扫仓库并整文件读取 `remake_store.py`/`remake_worker.py`/`cli.py`；③ 85% 任务把整条 `reference.mp4` 视频、音频和 20~47 张单帧 JPG 全塞进上下文，后续 12~26 轮工具调用每轮重发巨量多模态上下文。
- **避坑规则**：
  1. 自动化接单 Prompt 必须**自包含精简 Schema 与 CLI 命令**，并显式禁止翻源码、扫仓库、读整条 `reference.mp4` 及全量单帧图；
  2. 多模态输入按需极简：默认单轮并行读 `analysis_brief.md` + `plan_draft.json` + `contact_sheet.jpg` + 产品图，仅 `auto`/`product_sfx` 听 1 次音频，目标 3~4 轮完结；
  3. 明确通过 `orca bot set` 与 `.env` 为后台自动化 Bot 锁定 `medium` 思考档位，避免继承默认 `high` 档；
  4. **杜绝百个旧对话重启误唤醒**：`--surface chat` 会留下永久打开的 Bot 标签页（Orca 仅在凌晨 03:00 自动收起 >3 天对话，重启时可能向百个旧窗口群发 `Continue where you left off` 白烧 Token）；若本机 `agy` CLI 受网络/资格检查限制导致 `--surface terminal` 不稳，优先改用 **Orca 受管 Worker（`orca orchestration worker-start --spec-file`）**，既以稳定 Structured Chat 运行又可通过 `worker_done` + `worker-release` / `worker-stop` 完单自动关窗。

### 2026-12-21 独立后台 Python 进程调用 `orca orchestration worker-start` 的身份与关窗避坑
- **现象**：由 Windows 计划任务守护脚本（`workbench_watchdog.ps1`）启动的 8767 复刻工作台进程不含 `ORCA_TERMINAL_HANDLE`，直接执行 `orca orchestration worker-start` 或 `run-create` 会报 `no_active_sender_terminal`；传 `--from bot:<名称>` 报 `stable_pane_required`，传 `--from orca_session_id:<id>` 报 `session_caller_chat_not_declarable`；同时 `worker-release` 仅对已 `settled` 的 Worker 生效，若 Worker 忘记发 `worker_done` 会拒绝释放。
- **根因**：Orca 编排器要求 `run-create` / `worker-start` 的调用方拥有稳定的终端 pane 身份（`term_*`），而 `worker-show` / `worker-read` / `worker-release` / `worker-stop` 则无需调用方终端句柄即可执行。
- **避坑规则**：
  1. **单一持久协调器终端复用**：独立后台进程通过 `ensure_orca_coordinator()` 维护全机唯一标题为 `remake-workbench-coordinator` 的复用 `term_*` 终端与 `Run`（落盘 `.orca_coordinator.json`，失效时自动重建重试 1 次），绝不为每单新建协调器标签页。
  2. **双保险关窗**：派单不传 `--keep-open` 并在 `--spec-file` 中要求 Worker 完单立即发 `worker_done`（触发 Orca 原生 `autoReleaseAt`）；后台守护轮询到任务离开 `analyzing` 后先调 `worker-release` 秒关已 settled 窗口，超时/无额度/超宽限期仍未 settled 则调 `worker-stop` 强制兜底关窗；CLI `remake-submit-plan` / `remake-fail` 仅在非 Worker 本人进程调用时主动释放，防止 Worker 自杀。

### 2026-12-24 质检首轮根因复盘：小件产品中远景放大 2 倍与空镜脑补出飞碟
- **现象**：① `直径5.5cm` 弹力球仅手持近景尺寸正常，其余中远景互动镜被放大 1.5×～2.5×；② 原片产品弹飞出画后的纯空地板镜（`S04`）生成出一只悬浮变形的半透明黄色飞碟，且 `S03` 背景玩具车继承了原片卡通飞机的眼睛。
- **根因**：① `normalize_product_reference_image()` 原本只处理透明底 RGBA，不透明白底紧贴构图（主体占 78.3%）未补留白，叠加接单 AI 在中远景镜里写 `glowing LED ring clearly visible` 与「半张猫脸」类比，迫使 H3 放大产品去画清微细节；② `save_remake_plan()` 与 `generate_rv2v()` 原本强要求每镜至少 1 张 `reference_images`，把产品图硬塞进空地板镜，同时接单 AI 提示词仍保留 `<Subject 1>` 和 `flying disc`。
- **避坑规则**：
  1. **白底紧贴商品图按尺寸自动补留白**：对均匀浅色棚拍底 RGB 图自动按 `size_spec` 压占比（`≤7cm` 压至 `50%`、`7~12cm` 压至 `60%`），从视觉先验压住 H3 放大；
  2. **景别细节分级**：仅近景/手持特写镜写微纹理/LED 灯环/沟槽，中远景镜严禁写 `clearly visible` 细节要求；
  3. **空镜/出画镜走原生 `v2v`**：`rv2v` 服务端强校验 `reference_images` 非空，但副机原生提供 `/api/v1/generate/v2v`（仅需 `source_video` + `prompt`）；产品出画镜设 `reference_images: []` 并清除 `<Picture N>`/`<Subject 1>` 即可由客户端自动路由 `v2v` 彻底零脑补。

### 2026-12-25 防小件放大规则矫枉过正导致中远景产品退化为光面纯色剪影（模具保真与尺寸平衡）
- **现象**：`5.5cm` 蓝色几何凹槽发光弹力球任务（`rm_20261224_160849_2d9fb6`）中，`S01` 特写准确还原了六边形/三角形凹槽与青色发光环，但 `S02~S08` 共 7 个中远景镜头里球体全部退化为无纹路、无灯环的光面纯蓝小球，看起来与产品图完全不同。
- **根因**：此前防小件放大的提示词写了“仅近景描写微纹理/LED 灯环/凹槽，中远景只写概括轮廓与主色”，诱发接单 AI 做出了两个矫枉过正动作：① 在 `S02~S08` 的 `subject_definitions` `<Subject 1>` 中直接删光了模具凹槽与青色 LED 灯环定义；② 在 `detailed_description` 中反复写入 `reads purely as a compact matte royal-blue 5.5 cm sphere silhouette` 等纯轮廓剪影词，用文本强行覆盖并抹除了 `<Picture 1>` 参考图的模具特征。
- **避坑规则**：
  1. **`<Subject 1>` 模具结构跨镜 100% 恒定**：所有含产品的镜头在 `subject_definitions` 的 `<Subject 1>` 中必须逐字复用完整的「尺寸锚点 + 模具凹槽/花瓣/发光灯环特征」，绝不跨镜删减；
  2. **中远景“禁强求放大特写”而非“禁模具特征”**：中远景禁写 `clearly visible / crisp macro detail`，但必须保持自然远距模具质感，严禁写 `sphere silhouette`、`purely/strictly as a ... silhouette`、`plain smooth featureless` 等纯轮廓词，并由 `save_remake_plan()` 静态硬校验拦截。

### 2026-12-25 Ego Lite 驱动 Google Flow 批量生图防串图/防缩略图/防标尺残留与后台删单竞态避坑
- **现象**：① Google Flow `/project/` 页面存在隐藏的 `inert` `设置触发器` 按钮与 `0×0` reCAPTCHA v3 后台 iframe，直接 `querySelector` 导致误判已切 `/image` 或误报验证码；② 网格 `<img>` 默认为 `=s512-rw` 缩略图，且 `=s0` 无损原图实为 `JPEG` 格式；③ 多单共用同一 Flow 项目 + 固定文件名 `product_flow.jpg` 易在「上传的内容」选错上一单商品；④ 参考原图自带中文尺寸标尺与底字时，英文模式尺寸图易照抄中文 `直径5.5cm` 且 SKU 图继承标尺；⑤ 员工在后台刚派单瞬间删除任务曾令 `except` 块内的 `update_remake_job()` 二次抛 `FileNotFoundError` 撞死后台线程。
- **根因**：① Radix/Flow 默认模式将工具栏置于 `inert` 隐藏态，程序化 `.click()` 无法触发原生 `FileChooser`；② `Ctrl+A + Backspace` 在挂完参考图后执行会连带删掉提示框内的参考图 chip；③ 未按单任务隔离 Flow 项目且进度同步每 2 秒无条件刷新 `updated_at` 触发前端每 4 秒重下 2K 大图；④ 后台常驻循环缺少顶层异常兜底与 `FileNotFoundError` 静默收尾。
- **避坑规则**：
  1. **Ego Lite 操作 Google Flow 四铁律**：必须校验可见性且 `!closest('[inert]')` 判定 `/image` 模式；上传按钮用受信任 `page.click()` 触发 `waitForFileChooser`；必须**先清框、再挂参考图、后 `End + insertText` 追加提示词**；下载统一替换 CDN 后缀为 `=s0` 并按文件魔数校准 `.jpg/.png` 后缀；
  2. **单任务项目隔离与反标注提示词**：每条新任务在 Flow 新建独立项目并以 `ref_<job_id>.jpg` 唯一命名参考图；英文模式预先翻译中文尺寸词并在锁模条款中显式剥离原参考图的标尺线、箭头与底字；
  3. **常驻后台线程不死铁律**：所有后台轮询循环每轮必须包顶层 `try/except` 并在 `trigger()` 中自愈重拉起，`except` 分支回写任务失败时必须捕获 `FileNotFoundError` 兼容并发删单。

### 2026-12-27 变形/双形态玩具单张展开态参考图开头坍缩与超短碎切镜 39 帧膨胀重复避坑
- **现象**：篮球变形机器人任务（`rm_20261225_174536_bc3e23`，备注「换卧室背景，沿用参考变形机器人、外观颜色不变」，原片 `24.03s` 含 24 段 `0.50~1.10s` 同机位快切）生成的成片前 1~4s（`OUT S01~S03`）直接跳过闭合篮球态坍缩为完整站立机器人，且成片总长膨胀至 `43.67s`，多镜反复原地微动重复。
- **根因**：① 员工备注要求沿用原片变形机器人，但 `plan_draft.json` 与接单提示词仍强制全片 25 镜（含 `S01~S05` 闭合球壳过渡镜）一律挂靠单张站立机器人成品图并在 `<Subject 1>` 堆砌头盔/护目镜/四肢结构词，迫使 H3 `rv2v` 从首帧直接将闭合球覆盖成站立机器人；② `H3_GRID_FRAMES` 缺少 `22` 帧（`0.92s`）档位，令 `<1.15s` 快切短镜全部按 `39` 帧（`1.625s`）生成，且 `composite_remake_masters()` 未按源底片真实时长裁掉超出部分的无引导自由漂移尾帧。
- **避坑规则**：
  1. **沿用原片产品模式走原生 `v2v`**：当备注明确要求「沿用参考/原片产品、不换产品」（仅换背景/人物）时，禁止将静态产品图挂入 `reference_images`（无替换角色镜设 `[]` 自动走 H3 原生 `v2v`），完整保留原片全阶段物理变形与手部互动；
  2. **双形态/变形玩具分阶段挂图与静态硬校验**：单张展开态参考图禁止挂入闭合球体/外壳过渡镜，也严禁在闭合阶段提示词中提前堆砌展开后的头盔/四肢词，由 `save_remake_plan()` 静态拦截矛盾方案；
  3. **快切短镜 `22` 帧网格 + 合成期源时长对齐裁切**：`<1.15s` 短镜统一对齐 `22` 帧（`0.92s`），且 `composite_remake_masters()` 在生成片段长于源切镜底片时自动 `trim=0:<src_dur>` 剥离无动作引导尾帧，1:1 还原原片快节奏。

### 2026-12-28 本地 CPU 零显存配音（Kokoro-82M + UVR5 ONNX）Windows 中文路径与 STFT 缩放避坑
- **现象**：① 在含中文路径的仓库（`ai带货视频\tk-remake\.venv`）下运行 `kokoro-onnx` 时，`espeak-ng.dll` 报错 `Error processing file 'D:/a/espeakng-loader/.../phontab'` 导致全部英文音素化失败；② 用纯 `scipy.signal.stft/istft` + `onnxruntime` CPU 跑 `UVR5 Kim_Vocal_2.onnx`（零 PyTorch 依赖）时，若直接送入未补偿窗函数增益的 STFT 频谱，人声剥离大幅衰减。
- **根因**：① `espeakng-loader` 内置的 C 版 `espeak-ng.dll` 在 Windows 下用窄字符 `fopen()` 打开 `espeak-ng-data/phontab`，遇到 UTF-8/GBK 中文目录即打不开而回退到编译机路径 `D:/a/...`；② `scipy.signal.stft` 默认按 `window.sum()` 归一化（与 `torch.stft` 未归一化相差 ~3072 倍），导致 `Kim_Vocal_2.onnx` 内部阈值门控失效。
- **避坑规则**：
  1. **espeak 数据纯 ASCII 镜像**：初始化 `Kokoro` 前将 `espeak-ng-data` 与 `espeak-ng.dll` 同步到纯 ASCII 目录 `%LOCALAPPDATA%\drama_studio_espeak\`，并将 `EspeakConfig(data_path=..., lib_path=...)` 注入 `Kokoro(..., espeak_config=...)`；
  2. **零 PyTorch 运行 UVR5 MDX-Net**：前向 `scipy.signal.stft` 乘以 `win.sum()` 对齐 `torch.stft` 量纲，模型输出 `spec_pred` 反变换前除以 `win.sum()`，即可在纯 CPU 零显存下实现 `~39.6 dB` 人声剥离且完整保留产品独立声音（5 秒音频仅耗时 ~1.2 秒）。

### 2026-12-29 仅换鞋衣配饰诉求与同款异色多件同框（折叠球态 vs 异色展开态）串色避坑
- **现象**：红、绿、玫粉 3 个同款异色六瓣变形飞碟球同框任务（`rm_20261226_143012_58c85d`，员工备注「换一个鞋子，其他都保持不变」，产品图为玫粉色展开态六瓣飞碟）生成的成片 `OUT S01`（1-3s）中，原本脚下踩着的**红色展开飞碟**被错染成了**玫粉色**，到 `OUT S02 / S04` 又变回红色，看起来像产品自己变色。
- **根因**：① `note_keeps_reference_product()` 原本未覆盖「换一个鞋子，其他都保持不变」这类“仅改局部服饰配件、其余全保留”的表达，导致 `plan_draft.json` 仍默认全镜挂载单张玫粉色展开态 `product_clean.jpg`；② 原片 `S01` 中玫粉色球处于**折叠圆球态**，而画面里唯一处于**六瓣展开飞碟态**的是脚下的红色飞碟，H3 `rv2v` 按 2D 展开花瓣几何轮廓做跨图注意力绑定时，直接将展开态参考图的玫粉色套染到了红色展开飞碟上。
- **避坑规则**：
  1. **局部换装/换配饰且其他不变一律走原生 `v2v`**：当备注仅要求更换鞋子/衣服/字幕且明确「其他保持不变」（或明确「勿改玩具颜色 / 保留原片各色球」），无新增角色定妆图的镜头必须设 `reference_images: []` 走 H3 原生 `v2v`，严禁挂载单张静态产品图；
  2. **同款异色双形态同框防串色硬校验**：同框出现多个同款异色双形态产品时，若与单色展开态参考图同色的主体在当前镜处于折叠球态、而另一颜色同款正处于展开飞碟态，必须从该镜 `reference_images` 移除展开态产品图并由 `save_remake_plan()` 静态拦截，杜绝跨色形状绑定串色。

