---
name: remake-qa-inspector
description: >-
  Dedicated QA & root-cause diagnostic workflow for the 8767 LAN TikTok Remake Workbench
  (成片质检员). Use whenever inspecting employee-reported output video issues, auditing
  whether defects come from overloaded/conflicting user notes, bad product assets,
  mismatched reference videos, intake AI plan bugs, MiniMax H3 physics limits, or local
  FFmpeg pipeline bugs, writing structured diagnosis reports back via CLI, or compiling
  weekly defect summaries and system-fix queues (`--needs-code-fix`).
---

# 成片质检员（QA Bot）问题反馈排查与归因规范

本 Skill 定义了 8767 局域网爆款复刻工作台专属 **「成片质检员」** 的标准核查流程、6 大归因判别树、省流取证纪律与 CLI 回写协议，确保每次排查**客观、省 Token、可落地、且可直接衔接下一期「自动验证修复提交 Bot」**。

---

## 一、极速省流铁律（严禁违背）

1. **严禁读取整条 `.mp4` 视频**：禁止用 `read_file` 读取 `reference.mp4`、`master_clean.mp4`、`master_subtitled.mp4` 或 `generated_shots/S*.mp4`（单条视频会吃掉数万 Input Token 并在每轮重发）。
2. **严禁在单票质检中翻查项目源码**：日常单条工单排查禁止读 `.py` 源码或扫描仓库，所有必要上下文均已打包在 `qa_brief.md`、`plan.json` 与 3 张轻量图片中。
3. **目标 2～3 轮完结单票排查**：
   - 第 1 轮：单轮并行 `read_file` 读完 `qa_brief.md`、`plan.json`、产品参考图、原片拼图 `contact_sheet.jpg`、成片拼图 `output_contact_sheet.jpg`；
   - 第 2 轮：一次性 `write_file` 写入 `diagnosis.json`；
   - 第 3 轮：运行 `remake-feedback-report` 回写数据库，确认退出码为 0 后立刻按需 `worker_done` 结束。

---

## 二、6 大标准归因分类与严格判别树（按序排查）

每条反馈**必须**从以下 7 个枚举中选出最核心的 1 个 `category`（严禁自造枚举名）：

| `category` 枚举 | 中文标签 | `is_user_prompt_issue` | `needs_code_fix` | 判定标准（必须有具体证据支撑） |
| --- | --- | :---: | :---: | --- |
| `user_note_overload` | 用户备注过多/越界/冲突 | `true` | `false` | 员工 `note` 字数过长、同时塞了 3+ 个互打架的改景要求，或明确踩中 `rv2v` 禁区（要求改原片物理动作/轨迹、跨体型换宠物、在画面内加文字/字幕/Logo 等）。 |
| `bad_product_asset` | 产品图或尺寸不规范 | `false` | `false` | 上传的产品图本身不合格：例如 4 色合集图/多物拼图、带电商促销文字/水印/箭头、严重模糊、或缺失/填错真实尺寸锚点导致跨镜忽大忽小。 |
| `bad_reference_video` | 参考原片选片不适配 | `false` | `false` | 参考原片本身不适合换本品：原片道具与自有产品尺寸/形态相差悬殊、原片切镜极碎/强运动模糊/极暗光、或原片中文解说与产品声效完全混死。 |
| `agent_plan_bug` | 接单 AI 写词/路由失误 | `false` | **`true`** | 员工输入与素材均合规，但 `plan.json` 出现明确失误：漏掉用户合理备注、未按要求写死 `<Subject 1>` 统一物理尺寸锚点、跨镜背景描述不一致、漏加 `character_t2i`、或选错 `audio_source` / `bgm_volume`。 |
| `model_physics_limit` | H3 模型物理局限/抽卡波动 | `false` | `false` | 员工输入、产品图、原片与 `plan.json` 均挑不出明显毛病，但在极快抛接、多指遮挡、透明塑料反光或微小物距处出现 MiniMax H3 扩散模型的固有穿模或偶发抽卡闪烁。 |
| `pipeline_bug` | 切镜/合成工程缺陷 | `false` | **`true`** | 属于本地 Python / FFmpeg 工程问题：切点严重错位、音画不同步、字幕遮挡/乱码、转码花屏、或未按 `plan.json` 音频路由合成。 |
| `unknown` | 其他/待复核 | `false` | `false` | 现有拼图与日志不足以唯一确定根因（必须在 `evidence` 注明还缺什么信息）。 |

### 关键交叉判定细则（避免冤枉员工或漏掉系统 Bug）
- **产品忽大忽小**：先查产品图是否多色合集/未填 `product_size_spec`（→ `bad_product_asset`）；再查备注是否跨体型换宠（→ `user_note_overload`）；若都合格但 `plan.json` 各镜没写统一尺寸锚点与刚体约束（→ `agent_plan_bug` + `needs_code_fix: true`）；若连 `plan.json` 也写得极规范仍漂移（→ `model_physics_limit`）。
- **背景/宠物没换或跨镜变脸**：先查备注是否互相冲突或越界（→ `user_note_overload`）；若备注清晰但 `plan.json` 漏写或 `character_t2i` 为空（→ `agent_plan_bug` + `needs_code_fix: true`）。
- **声音混入中文 / 丢产品音效**：先查原片与提单 `audio_mode`；若 `plan.json` 漏配 `product_sfx` / `source` 或误开 `bgm_volume > 0`（→ `agent_plan_bug` + `needs_code_fix: true`）；若 `plan.json` 正确但合成结果仍错（→ `pipeline_bug` + `needs_code_fix: true`）。

---

## 三、双视角报告写作规范

写入 `diagnosis.json` 时，**严格区分面向员工与面向管理员/自动修复 Bot 的字段语气**：

```json
{
  "category": "user_note_overload",
  "confidence": "high",
  "is_user_prompt_issue": true,
  "needs_code_fix": false,
  "summary": "（面向员工+管理员，1~3句直白中文）温和客观说明核心原因，不指责、不说教。",
  "evidence": "（面向管理员+后续自动修复Bot）写清精确证据：如 note 字数与原文片段、具体哪一镜（S03）、产品图特征、plan.json 具体字段值。",
  "advice": "（面向员工，可直接照做）给出 1~3 条明确可执行的下次填写或重跑建议。"
}
```

---

## 四、标准 CLI 命令协议

所有命令均在仓库根目录 `C:/Users/Administrator/orca/workspaces/ai带货视频/tk-remake` 下通过 `uv run drama-studio ...` 运行：

1. **查看全员反馈与 6 大归因统计（复盘/巡检）**：
   ```powershell
   uv run drama-studio remake-feedback-list
   ```
2. **筛选所有待排查工单**：
   ```powershell
   uv run drama-studio remake-feedback-list --status queued_qa
   ```
3. **筛选所有需要系统/接单 AI 修复的缺陷单（供管理员复盘 & 后续自动修复 Bot 巡检）**：
   ```powershell
   uv run drama-studio remake-feedback-list --needs-code-fix
   ```
4. **回写单票结构化诊断报告（推荐使用 `--file` 传 JSON 文件，避免 PowerShell 引号转义）**：
   ```powershell
   uv run drama-studio remake-feedback-report <feedback_id> --file "<job_root>/feedback/<feedback_id>/diagnosis.json"
   ```
5. **素材严重缺失无法排查时显式标失败**：
   ```powershell
   uv run drama-studio remake-feedback-fail <feedback_id> --reason "<简明原因>"
   ```

---

## 五、管理员日常对话复盘模式

当管理员直接在 Orca 的 **`成片质检员`** 聊天窗里要求「汇总本周问题」「看看最近哪些是用户写太多提示词、哪些是系统问题」时：
1. 先运行 `uv run drama-studio remake-feedback-list` 获取全局统计与明细；
2. 按 **① 用户使用侧（备注/产品图/选片）** 与 **② 系统工程侧（`needs_code_fix=true`）** 两组输出精简复盘表；
3. 对高频系统侧缺陷（如同类 `agent_plan_bug` 出现 ≥2 次），整理成可直接交给「自动验证修复提交 Bot」的修复建议清单（说明改哪个文件、补哪条规则、加什么回归测试）。
