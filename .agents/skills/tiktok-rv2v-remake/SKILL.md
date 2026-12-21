---
name: tiktok-rv2v-remake
description: >-
  End-to-end TikTok e-commerce video remake, product swap, and originality-remix
  workflow using the self-hosted MiniMax H3 rv2v endpoint (INT8 + 736x1280 25-step HD)
  plus FFmpeg iPhone-style optical grading. Use when the user provides reference
  TikTok product videos and product photos to generate photorealistic, non-AI-looking
  product-swap or anti-duplicate remixed ad videos.
---

# TikTok 爆款 `rv2v` 精准换品与去重二创工作流

本 Skill 沉淀了经真机实测验证的欧美 TikTok 带货视频生产链路：用真实爆款视频提供 100% 真实的物理弹跳、手势与手持运镜，用副机 MiniMax H3（INT8 文本编码器）`rv2v` 25 步 HD 精绘完成原厂模具换品与高原创度去重，再经 FFmpeg iPhone 光学微颗粒精修输出双母版。

## 适用场景与核心铁律
- **首选本流程**：已有爆款参考视频 + 自有产品图（特别是涉及拆包装、弹跳/重力物理、活体宠物/手部真实互动的带货短视频）。
- **禁止捷径**：不要用 `draft`（480×864 + `dmad` 4 步 Turbo）作为最终投放成片；不要用手工 Bezier K 帧的 Blender 动画替代真实重力弹跳。

## 标准 5 步执行 SOP

### 第 1 步：参考视频切镜与帧网格对齐
1. 用 `uv run drama-studio ingest <project_id> <ref.mp4> --skip-asr`（或 PySceneDetect）找出物理切点。
2. 按切点将每镜裁切并标准化为 `736×1280 @ 24fps` 的 `source_video`，每镜时长对齐 H3 的 `17k+5` 帧网格（`39 / 56 / 73 / 90 / 107 / 124` 帧，对应 `1.625s / 2.33s / 3.04s / 3.75s / 4.46s / 5.17s`）：
   ```bash
   ffmpeg -y -v error -ss <START> -t <DUR> -i <REF_MP4> \
     -vf "scale=736:1280:force_original_aspect_ratio=increase,crop=736:1280,fps=24" \
     -c:v libx264 -preset fast -crf 16 -pix_fmt yuv420p -c:a aac -b:a 128k <SRC_SHOT_MP4>
   ```

### 第 2 步：准备纯净无水印资产图（锁死原厂模具 + 一致主角）
1. **产品纯净图（必须去文字/箭头/杂乱背景）**：
   - 将电商详情图去字去水印，保留 100% 原始模具结构、灯窗/纹理与双形态（如球态+飞碟态），置入纯净浅灰/纯白棚拍底（1024×1024）。
   - 同模具多色 SKU 可在纯净图上做平滑 HSV 色彩重映射（比文生图更能 100% 保真模具细节）。
2. **去重主角定妆图（做去重二创版时准备）**：
   - 用副机 `t2i`（`1024×1024, steps=9, cfg=1.0`）生成纯浅灰棚拍底的替换宠物/角色定妆照，供跨镜头锁定同一外观。

### 第 3 步：调用副机 `/api/v1/generate/rv2v`（25 步 HD · 关 Turbo）
1. **请求体规范**：
   - `source_video`: `{"filename": ..., "data_base64": ...}`（裁好的 24fps 动作底片）
   - `reference_images`: `[enc(product_clean)]`（纯换品版）或 `[enc(product_clean), enc(new_pet_clean)]`（去重二创版）
   - `width: 736, height: 1280, total_frames: <aligned_grid>, frame_rate: 24, ref_max_size: 1280, steps: 25`（**不传 `speed_lora`、不开 `use_turbo`**）
   - **必须加容错与断点续传**：轮询 `/api/v1/jobs/{job_id}?wait=15` 遇到偶发 `HTTP 500` 或网络抖动时等待 5 秒重试；已落盘文件自动跳过。
2. **Ref2VA 6 段提示词写法要点**：
   - 按顺序写 `subject_definitions` → `summary` → `retention_analysis` → `detailed_description` → `overall_soundscape` → `non_diegetic_music: N/A`；
   - `<Picture 1>` 严格对应产品图，`<Picture 2>` 对应替换宠物图；
   - **去重二创一致性锚定**：跨镜头必须在 `detailed_description` 统一写死新环境（例如：沙发材质与颜色、纯色抱枕、日常窗边绿植、明确写 `NO Christmas tree, NO holiday decorations`；走廊同步替换地毯花纹并去除节日装饰）；
   - **去 AI 质感强制后缀**：每镜均明确要求 `Authentic raw unedited iPhone natural low-saturation tones, crisp realistic fur strands and fabric weave, subtle smartphone camera grain, zero over-saturated AI look, zero text, zero watermarks`。

### 第 4 步：逐镜肉眼审片验收（不可跳过）
- 每镜生成后必须用 `read_file` 直接看原片检查 4 项：
  1. 产品模具（花瓣数/纹路/灯窗颜色）是否 100% 忠于原图；
  2. 拆袋/接触/弹起瞬间是否存在穿模；
  3. 肤色/毛发/草地饱和度是否克制自然；
  4. 去重版跨镜头宠物长相、沙发颜色与背景去节日化是否统一。

### 第 5 步：FFmpeg iPhone 光学精修 + 双母版压制
统一使用以下已验证滤镜与混音参数，一次输出 **无字幕纯净母版**（方便进 TikTok App 自行加字或换多语种）和 **欧美 TikTok 贴字终稿**（顶部安全区 `MarginV=310`，`Arial Rounded MT Bold` 64px 白色粗体 + 6px 黑描边，结尾 2 秒切换 `Comment "关键词"` CTA）：
- **视频光学滤镜链**：
  `scale=1080:1920:flags=lanczos:force_original_aspect_ratio=increase,crop=1080:1920,fps=30,setsar=1,unsharp=5:5:0.55:3:3:0.0,noise=alls=4:allf=t+u,eq=saturation=0.97:contrast=1.01`
- **音频路由与保护产品专属音效（防发声产品原声被替代）**：
  - 预处理阶段已自动导出 `audio/reference_audio.wav` 并在 `analysis_brief.md` 标出各镜响度与活跃度，**拉片时务必用多模态读文件听取 `audio/reference_audio.wav`**，禁止仅看静态拼图盲写音频；
  - MiniMax H3 `rv2v` 会按提示词从零重生成音轨，不会自动保留原片里的产品发声（如拳击手偶李小龙叫声、发声球、音乐玩具、ASMR 等）；
  - 必须在 `plan.json` 中显式配置全局 `audio_source`（`generated | source | mix | product_sfx`）、`audio_dedupe`（无感知声学防判重微调）、`product_sfx_path`（若产品库已绑定专属干声则自动落盘为 `assets/product_sfx.wav`）及单镜 `shots[i].audio_source`（`inherit | source | generated | mix | product_sfx`）：
    - 若提单选择 `product_sfx`，或 `auto` 下已绑定 `assets/product_sfx.wav` 且原片产品声音里混有中文对话/中式 BGM：设 `plan.product_sfx_path = "assets/product_sfx.wav"`、产品发声镜头设 `audio_source = "product_sfx"`（系统将按原片能量包络自动把纯净产品干声融入 H3 轻环境拟音中，彻底杜绝原片中文对话穿帮）、`subtitle.bgm_volume = 0.0`、`subtitle.native_audio_volume = 1.0`；非发声纯过渡镜头可单镜设 `audio_source = "generated"`；
    - 若提单选择 `preserve_source`：设 `plan.audio_source = "source"`、`subtitle.bgm_volume = 0.0`、`subtitle.native_audio_volume = 1.0`；
    - 若提单选择 `auto`（未绑定专属干声）：含产品专属发声且无冲突中文口播的镜头设 `audio_source = "source"`（并设 `subtitle.bgm_volume = 0.0` 避免内置 BGM 盖掉产品声），仅对含冲突中文解说且需替换为英文解说的镜头设 `audio_source = "generated"` 或 `"mix"`；
    - 若提单选择 `ai_generated` 或全片无特色产品发声：沿用 H3 原生逼真拟音 `volume=1.20` + 轻快背景 BGM `volume=0.16`（结尾 0.8s 淡出）+ `alimiter=limit=0.95`。
