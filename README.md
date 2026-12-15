# AI 短剧带货创业广告流水线（Drama Studio）

一套专为 **2 分钟以内、强反转、流行热梗、丝滑软植入** AI 短剧带货/创业广告打造的人机协同制作流水线。

- **零大模型 API 依赖**：由对话中的多模态 AI Agent 作为“创作大脑”（拉片分析、剧本、运镜、反推提示词、生图、按需 Blender 白模）。
- **本地 Python 媒体引擎**：自动完成参考视频物理切镜抽帧、本地 Whisper 转写、商业高情感 TTS 适配与纯 FFmpeg 全自动剪辑成片。
- **本地 Web 审查工作台**：可视化审查分镜、一键下载首帧图与复制双轨提示词（适配 MiniMax H3 / Muse 等）、拖拽回传多版本视频片段选片与配音、一键合成 9:16 竖屏成片 MP4。

---

## 核心能力

1. **双创作入口**
   - **爆款拉片二创**：上传本地 MP4（或在对话里发抖音/小红书链接给 AI 下载）→ PySceneDetect 自动切镜 + 抽首中尾帧 + 生成全片总览拼图 + `faster-whisper` 本地转写 → AI 深度拉片反推提示词并换品二创。
   - **卖点原创**：给出产品/创业项目卖点，直接生成反转剧本、资产卡、分镜运镜与双轨提示词。
2. **人物 / 产品一致性与双轨提示词**
   - 轻量资产库（人物定妆卡 / 产品实拍图 / 场景卡 / 可选 Blender 白模图）。
   - 每镜同时输出 **首帧生图词** + **图生视频（动作+运镜）词** + **纯文生视频直出词**，支持一键复制与首帧图下载。
3. **混合音轨 + 高情感商业 TTS 可插拔接口**
   - 预留 **MiniMax Speech / 豆包语音 / Fish Audio** 三个标准商业 TTS 适配器（配置 `.env` 即可一键开启）。
   - 未配 Key 时直接支持每镜拖拽上传外部配音，并支持分镜级切换「使用配音 / 保留视频原声 / 混合 / 静音」。
4. **纯 FFmpeg 全自动剪辑引擎（无剪映草稿依赖）**
   - 自动归一化不同模型（MiniMax H3 / Muse / 实拍图）的分辨率与帧率差异，等比居中裁切不拉变形。
   - 静态产品图/首帧占位图自动加缓慢推镜动效（Ken Burns）。
   - 以配音时长驱动画面裁剪/自然范围变速对齐，支持首尾去废帧微调与多版本候选选片。
   - 抖音安全区粗黑描边字幕（`【关键词】` 自动高亮变色、自动短句断行）+ 顶部悬念大标题条 + 硬切/闪白/叠化转场 + BGM 人声自动闪避（Sidechain Ducking）+ 反转/玩梗节点自动配音效（SFX）。

---

## 环境要求

- macOS / Linux，已安装 `ffmpeg`（带 `libass` 滤镜）与 `uv`
- Python 3.12（由 `uv` 自动管理）

---

## 快速开始

### 1. 安装依赖
```bash
uv sync --extra dev
```

### 2. 生成示例 Demo 并验证 FFmpeg 出片
```bash
uv run drama-studio demo
```
会在 `projects/demo_coffee_twist/output/` 下生成一条完整的 9:16 竖屏 4 镜反转带货成片 MP4。

### 3. 启动本地 / 局域网复刻工作台
```bash
# 仅本机访问（默认 127.0.0.1:8765）
uv run drama-studio serve

# 局域网同事共享（监听 0.0.0.0:8765，并打印内网访问网址）
uv run drama-studio serve --lan
```
- 首页 `/`：极简**局域网爆款复刻交单与取片台**（同事上传参考视频 + 选择/上传产品图 → 本机自动切镜 → 本机 AI 分析写词 → 副机 H3 串行 25 步 HD 生成 → FFmpeg 光学精修出双母版自动上架下载）。
- `/studio`：原 **AI 短剧带货分镜审查工作台**。

局域网复刻任务接单常用 CLI：
```bash
# 查看待分析的同事交单
uv run drama-studio remake-list --status waiting_analysis

# 写好 plan.json 后校验并推入副机串行队列
uv run drama-studio remake-submit-plan <job_id>
```

---

## 可选：开启商业高情感 TTS

复制配置模板并填入任一平台的 API 密钥（`.env` 已被 `.gitignore` 忽略，不会提交到 Git）：

```bash
cp .env.example .env
```

查看各引擎配置状态：
```bash
uv run drama-studio tts-status
```

---

## 常用 CLI 命令

```bash
# 列出所有项目与进度
uv run drama-studio list

# 新建项目
uv run drama-studio init -t "咖啡轻创业反转第1条" --mode original --aspect 9:16

# 导入参考视频自动拉片切镜与转写
uv run drama-studio ingest <project_id> ./ref.mp4

# 命令行挂靠视频片段 / 配音
uv run drama-studio attach-clip <project_id> S01 ./shot01.mp4
uv run drama-studio attach-audio <project_id> S01 ./shot01.wav

# 查看副机 MiniMax H3 网关状态与排队人数
uv run drama-studio h3-status

# 远程调用副机 MiniMax H3 生成单镜视频并自动挂靠（preset: draft | hd | fhd）
uv run drama-studio h3-gen <project_id> S01 --mode i2v --preset hd --frames 124

# 一键 FFmpeg 剪辑导出成片（加 --allow-placeholder 可在未传视频时用首帧图推镜预演）
uv run drama-studio render <project_id>
```

---

## 目录结构

```text
├── AGENTS.md                 # AI 大脑创作/拉片/运镜/提示词/Blender 外挂操作规范
├── CLAUDE.md                 # 指向 @AGENTS.md
├── assets/
│   ├── bgm/                  # 本地 BGM 音乐库（放入 MP3/WAV 即可在网页选择）
│   └── sfx/                  # 内置短剧反转/玩梗音效库（自动生成，可自由替换）
├── drama_studio/
│   ├── models.py             # 单源分镜工程数据结构
│   ├── storage.py            # 项目文件管理与 ffprobe 媒体探测
│   ├── analyzer.py           # PySceneDetect 切镜 + 抽帧接触表 + faster-whisper 转写
│   ├── tts/                  # MiniMax / 豆包 / Fish Audio 商业 TTS 适配器
│   ├── sfx_gen.py            # 内置短剧音效与示例 BGM 合成器
│   ├── h3_client.py          # 副机 MiniMax H3 远程视频生成网关客户端（内网/公网自动切换）
│   ├── renderer.py           # FFmpeg 全自动成片剪辑引擎
│   ├── cli.py                # 命令行工具
│   └── web/                  # FastAPI + 本地轻量暗色审查工作台
├── projects/                 # 各短剧工程目录（单源 storyboard.json + 素材 + 成片）
└── tests/                    # 自动化测试套件
```
