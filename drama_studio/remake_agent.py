"""局域网复刻工作台 · 第 2 步自动唤起本机 Orca 智能体完成拉片、清洗产品图、写 plan.json 并推入渲染队列。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from drama_studio import config
from drama_studio.remake_store import get_remake_job, remake_job_dir, utc_now_iso


class RemakeAgentError(RuntimeError):
    """无法找到 Orca CLI 或唤起智能体失败时抛出。"""


def resolve_orca_bin() -> str:
    """按优先级解析本机 Orca CLI 可执行文件路径。"""
    candidates: list[str] = []
    if config.REMAKE_AGENT_ORCA_BIN:
        candidates.append(config.REMAKE_AGENT_ORCA_BIN)
    env_cmd = os.getenv("ORCA_CLI_COMMAND", "").strip()
    if env_cmd:
        candidates.append(env_cmd)

    for cand in candidates:
        p = Path(cand)
        if p.exists() and p.is_file():
            return str(p)
        found = shutil.which(cand)
        if found:
            return found

    found_default = shutil.which("orca")
    if found_default:
        return found_default

    # Windows 默认安装路径兜底（服务在非 Orca 终端启动时也能自动找到）
    local_app = os.getenv("LOCALAPPDATA", "")
    if local_app:
        win_default = Path(local_app) / "Programs" / "orca" / "resources" / "bin" / "orca.exe"
        if win_default.exists():
            return str(win_default)

    return ""


def get_auto_agent_status() -> dict[str, Any]:
    """返回自动智能体拉片功能的配置与可用状态（供前端展示）。"""
    orca_bin = resolve_orca_bin()
    bot_name = config.REMAKE_AGENT_BOT_NAME
    return {
        "enabled": bool(config.REMAKE_AUTO_AGENT_ENABLED),
        "ready": bool(orca_bin),
        "active": bool(config.REMAKE_AUTO_AGENT_ENABLED and orca_bin),
        "agent_id": config.REMAKE_AGENT_ID,
        "surface": config.REMAKE_AGENT_SURFACE or "default",
        "bot_name": bot_name,
        "dispatch_mode": "bot" if bot_name else "worktree",
        "orca_bin": orca_bin,
    }


def resolve_orca_bot_target(
    bot_name: str,
    *,
    orca_bin: str | None = None,
    timeout_sec: float = 12.0,
) -> dict[str, Any]:
    """根据 Bot 名称实时解析其 Orca 专属 folder-workspace 与配置，供独立后台进程稳定派单。"""
    target = (bot_name or "").strip()
    if not target:
        raise RemakeAgentError("未指定 Orca Bot 名称。")
    exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
    if not exe:
        raise RemakeAgentError("未找到本机 Orca CLI 可执行文件，无法解析 Bot 工作空间。")

    # 1. 先检查 bot list 获取状态（是否暂停）与默认引擎
    bot_id = ""
    bot_agent = ""
    matched_name = target
    try:
        list_proc = _run_orca_cli([exe, "bot", "list", "--json"], timeout_sec=timeout_sec)
        list_parsed = _parse_orca_json(list_proc.stdout or "")
        if list_proc.returncode == 0 and list_parsed.get("ok") is not False:
            bots = (list_parsed.get("result") or {}).get("bots") or []
            for item in bots:
                if not isinstance(item, dict):
                    continue
                if target in (str(item.get("name") or "").strip(), str(item.get("id") or "").strip()):
                    matched_name = str(item.get("name") or target).strip()
                    bot_id = str(item.get("id") or "").strip()
                    bot_agent = str(item.get("agent") or "").strip()
                    if item.get("paused") is True:
                        raise RemakeAgentError(
                            f"Orca Bot「{matched_name}」当前已暂停，请先在 Orca 中恢复后再接单。"
                        )
                    break
    except (subprocess.TimeoutExpired, OSError):
        pass

    # 2. 通过 worktree ps 解析该 Bot 的专属 folder-workspace（folder:<id>）
    try:
        ps_proc = _run_orca_cli([exe, "worktree", "ps", "--json"], timeout_sec=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        raise RemakeAgentError(f"查询 Orca Bot「{target}」工作空间超时（>{timeout_sec:.0f}s）") from exc
    except OSError as exc:
        raise RemakeAgentError(f"执行 Orca CLI 失败 ({exe}): {exc}") from exc

    ps_parsed = _parse_orca_json(ps_proc.stdout or "")
    if ps_proc.returncode != 0 or ps_parsed.get("ok") is False:
        err_obj = ps_parsed.get("error") if isinstance(ps_parsed, dict) else None
        detail = (
            f"{err_obj.get('code', 'error')}: {err_obj.get('message', '')}"
            if isinstance(err_obj, dict)
            else ((ps_proc.stderr or ps_proc.stdout or "").strip() or f"exit code {ps_proc.returncode}")
        )
        raise RemakeAgentError(f"查询 Orca Bot 工作空间失败：{detail[:300]}")

    worktrees = (ps_parsed.get("result") or {}).get("worktrees") or []
    worktree_id = ""
    for wt in worktrees:
        if not isinstance(wt, dict):
            continue
        wt_bot = str(wt.get("bot") or "").strip()
        wt_name = str(wt.get("displayName") or "").strip()
        if wt_bot in (target, matched_name) or (wt.get("botHome") is True and wt_name in (target, matched_name)):
            worktree_id = str(wt.get("worktreeId") or "").strip()
            if not worktree_id and isinstance(wt.get("address"), dict):
                worktree_id = str(wt["address"].get("worktree") or "").strip()
            if worktree_id:
                break

    if not worktree_id:
        raise RemakeAgentError(
            f"未找到 Orca Bot「{target}」的工作空间，请确认 Bot 名称正确或清空 REMAKE_AGENT_BOT_NAME 退回普通工作树模式。"
        )

    return {
        "bot_name": matched_name,
        "bot_id": bot_id,
        "worktree": worktree_id,
        "agent_id": bot_agent,
    }


def _resolve_worktree_selector() -> str:
    if config.REMAKE_AGENT_WORKTREE:
        return config.REMAKE_AGENT_WORKTREE
    return f"path:{config.ROOT_DIR.resolve().as_posix()}"


def build_remake_analysis_prompt(job: dict[str, Any], root: Path) -> str:
    """构造交给 Orca 智能体全自动执行第 2 步的极简低耗、高保真任务指令（3~4 轮完结）。"""
    job_id = job["job_id"]
    mode = job.get("mode", "swap")
    mode_desc = "去重二创版 (remix：换产品 + 换主角/宠物与背景)" if mode == "remix" else "纯换品版 (swap：只换产品，保留原视频场景与主角/宠物)"
    audio_mode = str(job.get("audio_mode") or "auto")
    audio_dedupe = bool(job.get("audio_dedupe", True))
    product_sfx_rel = str(job.get("product_sfx_rel") or "").strip()
    product_sfx_path = (root / product_sfx_rel).resolve() if product_sfx_rel else (root / "assets" / "product_sfx.wav").resolve()
    has_product_sfx = product_sfx_path.exists()
    audio_mode_map = {
        "auto": "智能保留原声 (auto：听 1 次原片音频区分产品专属音效 vs 中文口播；若已绑定产品专属干声且原片含中文人声，优先使用 product_sfx 零中文融入)",
        "preserve_source": "强制保留产品原声 (preserve_source：全片逐镜保留原视频原声，不强叠内置 BGM)",
        "product_sfx": "融入产品专属音效 (product_sfx：剔除原片中文人声，按原片动作节拍自动融入绑定干声 assets/product_sfx.wav)",
        "ai_generated": "AI 全新拟音+轻BGM (ai_generated：全片采用 H3 生成拟音 + 轻 BGM)",
    }
    audio_desc = audio_mode_map.get(audio_mode, audio_mode)
    note = (job.get("note") or "").strip() or "无额外备注"

    brief_path = (root / (job.get("analysis_brief_rel") or "analysis_brief.md")).resolve()
    contact_path = (root / (job.get("contact_sheet_rel") or "contact_sheet.jpg")).resolve()
    ref_audio_rel = str(job.get("reference_audio_rel") or "").strip()
    ref_audio_path = (root / ref_audio_rel).resolve() if ref_audio_rel else (root / "audio" / "reference_audio.wav").resolve()
    has_ref_audio = ref_audio_path.exists()
    needs_audio_listen = has_ref_audio and audio_mode in ("auto", "product_sfx")
    product_path = (root / (job.get("product_image_rel") or "input/product.png")).resolve()
    draft_path = (root / "plan_draft.json").resolve()
    plan_path = (root / "plan.json").resolve()

    clean_candidates = list((root / "assets").glob("product_clean.*"))
    if clean_candidates:
        clean_prod_rel = f"assets/{clean_candidates[0].name}"
    else:
        clean_prod_rel = job.get("product_image_rel") or "assets/product_clean.png"
    clean_prod_target_path = (root / "assets" / "product_clean.png").resolve()
    repo_root = config.ROOT_DIR.resolve().as_posix()
    title_label = (job.get("title") or "").strip() or "未命名任务"
    mode_short = "去重二创" if mode == "remix" else "纯换品"

    if needs_audio_listen:
        read_list = (
            f"`{brief_path}`、`{draft_path}`、`{contact_path}`、`{product_path}`、`{ref_audio_path}`（仅听这 1 次，用于分辨产品专属音效与中文口播）"
        )
        audio_budget_rule = f"原片音频 `{ref_audio_path}` 仅在第 1 轮读取 **1 次**即可。"
    elif has_ref_audio:
        read_list = f"`{brief_path}`、`{draft_path}`、`{contact_path}`、`{product_path}`"
        audio_budget_rule = (
            f"当前音频模式为 `{audio_mode}`（策略已确定，原片音轨 `{ref_audio_path}` 将由后端自动处理），**无需读取** `{ref_audio_path}`。"
        )
    else:
        read_list = f"`{brief_path}`、`{draft_path}`、`{contact_path}`、`{product_path}`"
        audio_budget_rule = "原视频无音轨，无需读取音频文件。"

    if audio_mode == "product_sfx":
        audio_rule_line = (
            '音频落盘：`plan.audio_source = "product_sfx"`、`plan.product_sfx_path = "assets/product_sfx.wav"`、'
            f"`plan.audio_dedupe = {str(audio_dedupe).lower()}`、`subtitle.bgm_volume = 0.0`、`subtitle.native_audio_volume = 1.0`；"
            '产品发声镜保持 `audio_source = "inherit"`（或 `"product_sfx"`，`generated_audio_volume: 0.25~0.35`），非产品发声纯过渡镜可设 `audio_source = "generated"`。'
        )
    elif audio_mode == "preserve_source":
        audio_rule_line = (
            '音频落盘：`plan.audio_source = "source"`、'
            f"`plan.audio_dedupe = {str(audio_dedupe).lower()}`、`subtitle.bgm_volume = 0.0`、`subtitle.native_audio_volume = 1.0`，各镜 `audio_source = \"inherit\"`。"
        )
    elif audio_mode == "ai_generated":
        audio_rule_line = (
            '音频落盘：`plan.audio_source = "generated"`、`plan.audio_dedupe = false`、`subtitle.bgm_volume = 0.16`、`subtitle.native_audio_volume = 1.20`，各镜 `audio_source = "inherit"`。'
        )
    else:
        audio_rule_line = (
            "音频落盘（`auto`）：根据刚听到的原片音频决策——"
            "① 若已绑定 `assets/product_sfx.wav` 且原片混有中文对话/中式 BGM：设 `plan.audio_source = \"product_sfx\"`、`plan.product_sfx_path = \"assets/product_sfx.wav\"`、`subtitle.bgm_volume = 0.0`、`subtitle.native_audio_volume = 1.0`；"
            "② 若原片含纯净产品专属声效且无冲突中文解说：对应镜设 `audio_source = \"source\"` 并设 `subtitle.bgm_volume = 0.0`、`subtitle.native_audio_volume = 1.0`；"
            "③ 含中文口播需去人声/换英文解说的镜头设 `audio_source = \"generated\"`；"
            "④ 全片无特色产品发声则设 `plan.audio_source = \"generated\"`、`subtitle.bgm_volume = 0.16`、`subtitle.native_audio_volume = 1.20`；"
            f"`plan.audio_dedupe = {str(audio_dedupe).lower()}`。"
        )

    lines = [
        f"【复刻接单】{job_id} | {title_label}（{mode_short}）",
        f"请立即自主完成复刻任务 `{job_id}` 的第 2 步（拉片写词、必要时清洗产品图、写入 `plan.json` 并入队）。全程自主执行，不要反问或等待确认。",
        "",
        "## 硬性提速与省流铁律（严禁违背）",
        "- **禁止翻查源码与扫仓**：本指令已含完整字段规范与命令，**严禁**读取 `SKILL.md`、`AGENTS.md` 或任何 `.py` 源码（`remake_store.py` / `remake_worker.py` / `cli.py` 等），**严禁**执行 `Get-ChildItem` / `Select-String` / `rg` 扫描仓库。",
        "- **禁止读整条视频与批量读单帧**：本链路为 `rv2v` 视频驱动视频，动作与运镜由原片底片自动提供；**严禁**读取 `reference.mp4`，**严禁**逐镜批量读取 `S*_start/mid/end.jpg`。默认仅看总览拼图 `contact_sheet.jpg`，仅对拼图极模糊看不清的特写镜最多补看 1~2 张 `S*_mid.jpg`。",
        f"- **音频读取边界**：{audio_budget_rule}",
        "- **目标 3~4 轮完结**：第 1 轮并行读完所有必需文件 → 仅当产品图确有水印/杂底时清洗 1 次 → 一次性写入 `plan.json` → 运行入队命令确认退出码 0。",
        "",
        "## 任务信息",
        f"- job_id: `{job_id}` | 仓库路径: `{repo_root}` | 镜头总数: {job.get('shots_total', 0)}",
        f"- 标题: {title_label} | 提单人: {job.get('submitter', '同事')}",
        f"- 复刻模式: {mode_desc}",
        f"- 音频策略: {audio_desc} | 原声防判重微调: {'开启（true）' if audio_dedupe else '关闭（false）'}",
        f"- 产品专属音效干声: `{product_sfx_path}`（已绑定，相对路径 `assets/product_sfx.wav`）" if has_product_sfx else "- 产品专属音效干声: 未绑定",
        f"- 提单备注: {note}",
        "",
        "## 极速 4 步执行流程",
        f"1. **单轮并行读取**：一次性并行调用 `read_file` 读取 {read_list}。",
        f"2. **产品图洁净判定**：若 `{product_path}` 已干净（无中英文水印、促销文字、价格角标、箭头或杂乱背景），**直接复用** `{clean_prod_rel}`，不要重绘、不要拉起子智能体、不要重复读图；仅当存在明显文字水印或杂乱背景时，去字去杂底并保持原模具外形与配色 100% 一致，保存到 `{clean_prod_target_path}` 并将各镜产品图引用改为 `assets/product_clean.png`。",
        f"3. **一次性写入 `{plan_path}`**（严格遵循下方精简 `RemakePlan` Schema 与 6 段 `Ref2VA` 规则，保留 `plan_draft.json` 中每个镜头的 `shot_id` / `source_video` / `total_frames`，严禁残留 `TODO`）：",
        "   - **6 段纯英文 `Ref2VA` 提示词结构（按序）**：`subject_definitions` → `summary` → `retention_analysis` → `detailed_description` → `overall_soundscape` → `non_diegetic_music: N/A`；",
        "   - `<Picture 1>` 严格对应产品图；`remix` 模式填写 `character_t2i`（浅灰 `#E6E6E6` 纯净棚拍底角色/宠物定妆照，`output_path: \"assets/character_clean.png\"`, `width: 1024, height: 1024, steps: 9, cfg: 1.0`），并在出现主角/宠物的镜头 `reference_images` 中加入 `assets/character_clean.png` 作为 `<Picture 2>`，跨镜头统一新背景并去节日元素；",
        "   - 每镜固定 `steps: 25, width: 736, height: 1280, enabled: true`，忠实还原原片动作节奏与手部交互，末尾加去 AI 质感后缀：`Authentic raw unedited iPhone natural low-saturation tones, crisp realistic texture, subtle smartphone camera grain, zero over-saturated AI look, zero text, zero watermarks.`；",
        f"   - {audio_rule_line}",
        "   - 补全 `subtitle`（欧美 TikTok 风格简短英文 `hook_text` 与 `cta_text`，`cta_duration_sec: 2.0`；若备注要求不加字则设 `enabled: false`）。",
        "   - **精简 `RemakePlan` 字段清单**：`{job_id, mode(\"swap\"|\"remix\"), audio_source(\"generated\"|\"source\"|\"mix\"|\"product_sfx\"), audio_dedupe(bool), product_sfx_path(str), product_sfx_volume(0.9), character_t2i(null|{prompt,output_path,width,height,steps,cfg,seed}), shots:[{shot_id,source_video,total_frames,prompt,reference_images,seed:0,steps:25,width:736,height:1280,enabled:true,audio_source(\"inherit\"|\"source\"|\"generated\"|\"mix\"|\"product_sfx\"),source_audio_volume:1.0,generated_audio_volume,product_sfx_volume:0.9,product_sfx_align:\"energy_gate\"}], subtitle:{enabled,hook_text,cta_text,cta_duration_sec:2.0,bgm_path:\"\",bgm_volume,native_audio_volume}, notes}`。",
        f"4. **校验并入队**：执行 `uv --directory \"{repo_root}\" run drama-studio remake-submit-plan {job_id}`，确认退出码为 0 即完成（若校验报错，立即修正 `plan.json` 并重试）。若遇无法修复的素材损坏，运行 `uv --directory \"{repo_root}\" run drama-studio remake-fail {job_id} --reason \"<简明原因>\"`。",
    ]
    return "\n".join(lines)


_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_QUOTA_ERROR_PATTERNS = (
    "quota",
    "rate limit",
    "rate_limit",
    "too many requests",
    "429",
    "insufficient_quota",
    "resource_exhausted",
    "usage limit",
    "limit reached",
    "out of usage",
    "exhausted",
    "billing",
    "credit",
    "额度",
    "配额",
    "余额不足",
    "限流",
    "已用完",
)
_TERMINAL_AGENT_STATES = {"done", "error", "failed", "stopped", "exited", "cancelled", "canceled", "idle"}


def _find_session_id_recursive(obj: Any) -> str:
    """递归兜底提取 Orca CLI 返回 JSON 中的 orca_session_id 或 sessionId 字段。"""
    if isinstance(obj, dict):
        for key in ("handle", "orcaSessionId", "sessionId", "chatSessionId", "agentTerminalHandle"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for v in obj.values():
            found = _find_session_id_recursive(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_session_id_recursive(item)
            if found:
                return found
    elif isinstance(obj, str) and obj.startswith("orca_session_id:"):
        return obj.strip()
    return ""


def _normalize_orca_session_id(raw_id: str) -> str:
    sid = (raw_id or "").strip()
    if not sid:
        return ""
    if sid.startswith("orca_session_id:"):
        return sid
    if sid.startswith("structured-agent-session-"):
        tail = sid[len("structured-agent-session-") :].split(":", 1)[0].strip()
        if _UUID_RE.match(tail):
            return f"orca_session_id:{tail}"
    if _UUID_RE.match(sid):
        return f"orca_session_id:{sid}"
    return sid


def _parse_orca_json(stdout: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        idx = text.find("{")
        if idx != -1:
            try:
                parsed = json.loads(text[idx:])
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                return {}
    return {}


def _extract_launch_receipt(payload: dict[str, Any]) -> dict[str, Any]:
    """兼容提取 Orca `agent launch --json` 返回的会话标识与投递状态。"""
    result = payload.get("result") or {}
    launch = result.get("launch") if isinstance(result.get("launch"), dict) else result
    outcome = launch.get("outcome") if isinstance(launch.get("outcome"), dict) else {}
    prompt_info = launch.get("prompt") if isinstance(launch.get("prompt"), dict) else {}

    session_id = (
        outcome.get("handle")
        or result.get("orcaSessionId")
        or result.get("sessionId")
        or result.get("chatSessionId")
        or result.get("agentTerminalHandle")
        or _find_session_id_recursive(result)
        or ""
    )
    return {
        "session_id": _normalize_orca_session_id(str(session_id)),
        "outcome_kind": str(outcome.get("kind") or result.get("kind") or ""),
        "prompt_outcome": str(prompt_info.get("outcome") or ""),
        "raw": payload,
    }


def _looks_like_quota_error(text: str) -> bool:
    low = (text or "").lower()
    return any(pat in low for pat in _QUOTA_ERROR_PATTERNS)


def is_quota_error_text(text: str) -> bool:
    """判断报错或会话消息是否属于 Orca 模型额度不足 / 限流。"""
    return _looks_like_quota_error(text)


def is_orca_terminal_handle(session_id: str) -> bool:
    """判断会话标识是否为 Orca 终端句柄（--surface terminal 派发，支持完单自动销毁标签页）。"""
    return (session_id or "").strip().startswith("term_")


def close_orca_agent_terminal(
    handle: str,
    *,
    orca_bin: str | None = None,
    timeout_sec: float = 12.0,
) -> bool:
    """关闭已完成的 Orca 终端会话及其整个标签页，彻底杜绝历史窗口积压与重启误唤醒。"""
    tid = (handle or "").strip()
    if not is_orca_terminal_handle(tid):
        return False
    exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
    if not exe:
        return False
    try:
        proc = _run_orca_cli(
            [exe, "terminal", "close", "--terminal", tid, "--tab", "--json"],
            timeout_sec=timeout_sec,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    parsed = _parse_orca_json(proc.stdout or "")
    if proc.returncode == 0 and parsed.get("ok") is not False:
        return True
    err_text = f"{proc.stdout or ''} {proc.stderr or ''}".lower()
    if any(tok in err_text for tok in ("not_found", "not found", "no such", "unknown terminal", "already closed")):
        return True
    return False


def inspect_orca_agent_session(
    session_id: str,
    *,
    orca_bin: str | None = None,
    timeout_sec: float = 12.0,
) -> dict[str, Any]:
    """快速探测已派发 Orca 智能体会话状态（兼容 chat 与 terminal），用于秒级识别无额度/提前退出。"""
    sid = _normalize_orca_session_id(session_id)
    exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
    if not sid or not exe:
        return {
            "reachable": False,
            "state": "unknown",
            "is_finished": False,
            "is_quota_error": False,
            "summary": "",
        }

    # 终端句柄（term_...）走 `orca terminal show --terminal <handle> --json`
    if is_orca_terminal_handle(sid):
        try:
            proc = _run_orca_cli(
                [exe, "terminal", "show", "--terminal", sid, "--json"],
                timeout_sec=timeout_sec,
            )
        except (subprocess.TimeoutExpired, OSError):
            return {
                "reachable": False,
                "state": "unknown",
                "is_finished": False,
                "is_quota_error": False,
                "summary": "",
            }
        parsed = _parse_orca_json(proc.stdout or "")
        if proc.returncode != 0 or parsed.get("ok") is False:
            err_text = f"{proc.stdout or ''} {proc.stderr or ''}".lower()
            if any(tok in err_text for tok in ("not_found", "not found", "no such", "unknown terminal")):
                return {
                    "reachable": True,
                    "state": "closed",
                    "is_finished": True,
                    "is_quota_error": False,
                    "summary": "终端会话已关闭",
                }
            return {
                "reachable": False,
                "state": "unknown",
                "is_finished": False,
                "is_quota_error": False,
                "summary": "",
            }

        term = (parsed.get("result") or {}).get("terminal") or {}
        connected = bool(term.get("connected", True))
        orphaned = bool(term.get("orphaned", False))
        preview = str(term.get("preview") or "").strip()
        scan_text = preview

        # terminal show 的 preview 仅保留末尾数行，容易被输入框底栏顶掉报错；额外读取 tail 末 15 行兜底捕获额度/启动异常
        if connected and not orphaned and not _looks_like_quota_error(preview):
            try:
                rd = _run_orca_cli(
                    [exe, "terminal", "read", "--terminal", sid, "--json"],
                    timeout_sec=timeout_sec,
                )
                rd_parsed = _parse_orca_json(rd.stdout or "")
                if rd.returncode == 0 and rd_parsed.get("ok") is not False:
                    tail = ((rd_parsed.get("result") or {}).get("terminal") or {}).get("tail") or []
                    if isinstance(tail, list) and tail:
                        tail_lines = [str(line) for line in tail[-15:] if "agy '" not in str(line)]
                        tail_joined = "\n".join(tail_lines).strip()
                        if tail_joined:
                            scan_text = f"{preview}\n{tail_joined}".strip()
            except (subprocess.TimeoutExpired, OSError):
                pass

        summary = re.sub(r"\s+", " ", scan_text).strip()[-180:] if scan_text else ""
        is_quota = _looks_like_quota_error(scan_text)
        fatal_start = "couldn't start" in scan_text.lower()
        is_finished = (not connected) or orphaned or is_quota or fatal_start
        state = "error" if (is_quota or fatal_start) else ("closed" if (not connected or orphaned) else "running")
        return {
            "reachable": True,
            "state": state,
            "is_finished": is_finished,
            "is_quota_error": is_quota,
            "summary": summary,
        }

    try:
        proc = _run_orca_cli([exe, "agent", "show", sid, "--json"], timeout_sec=timeout_sec)
    except (subprocess.TimeoutExpired, OSError):
        return {
            "reachable": False,
            "state": "unknown",
            "is_finished": False,
            "is_quota_error": False,
            "summary": "",
        }

    parsed = _parse_orca_json(proc.stdout or "")
    if proc.returncode != 0 or parsed.get("ok") is False:
        return {
            "reachable": False,
            "state": "unknown",
            "is_finished": False,
            "is_quota_error": False,
            "summary": "",
        }

    result = parsed.get("result") or {}
    places = result.get("places") if isinstance(result.get("places"), list) else []
    state = ""
    last_msg = ""
    if places and isinstance(places[0], dict):
        state = str(places[0].get("state") or "").strip().lower()
        last_msg = str(places[0].get("lastAssistantMessage") or "").strip()

    # 若 show 无活跃 place 或已进入终态且缺少最后消息，再补拉最近 5 条对话用于提取真实报错/额度信息
    if (not state or state in _TERMINAL_AGENT_STATES) and (not state or not last_msg):
        try:
            r_proc = _run_orca_cli(
                [exe, "agent", "read", sid, "--limit", "5", "--json"],
                timeout_sec=timeout_sec,
            )
            r_parsed = _parse_orca_json(r_proc.stdout or "")
            if r_proc.returncode == 0 and r_parsed.get("ok") is not False:
                r_res = r_parsed.get("result") or {}
                if not state:
                    state = str(r_res.get("state") or "").strip().lower()
                entries = r_res.get("entries") if isinstance(r_res.get("entries"), list) else []
                for entry in reversed(entries):
                    if not isinstance(entry, dict):
                        continue
                    txt = str(entry.get("text") or entry.get("error") or entry.get("message") or "").strip()
                    if txt:
                        last_msg = txt
                        break
        except (subprocess.TimeoutExpired, OSError):
            pass

    is_finished = state in _TERMINAL_AGENT_STATES
    summary = re.sub(r"\s+", " ", last_msg).strip()[:180]
    is_quota = _looks_like_quota_error(f"{state} {summary}")
    return {
        "reachable": True,
        "state": state or "unknown",
        "is_finished": is_finished,
        "is_quota_error": is_quota,
        "summary": summary,
    }


def _run_orca_cli(cmd: list[str], timeout_sec: float) -> subprocess.CompletedProcess[str]:
    """执行本机 Orca CLI 命令（独立封装便于离线单元测试隔离）。"""
    return subprocess.run(
        cmd,
        cwd=str(config.ROOT_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        check=False,
    )


def trigger_orca_agent_for_job(
    job_id: str,
    *,
    orca_bin: str | None = None,
    agent_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    surface: str | None = None,
    worktree: str | None = None,
    bot_name: str | None = None,
    timeout_sec: float = 45.0,
) -> dict[str, Any]:
    """通过 `orca agent launch` 唤起本机 Orca 智能体（或专属 Bot）接单分析并写词入队。"""
    exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
    if not exe:
        raise RemakeAgentError(
            "未找到本机 Orca CLI 可执行文件，请在 .env 中配置 REMAKE_AGENT_ORCA_BIN。"
        )

    job = get_remake_job(job_id)
    root = remake_job_dir(job_id)
    prompt = build_remake_analysis_prompt(job, root)
    prompt_file = root / "agent_prompt.md"
    prompt_file.write_text(prompt, encoding="utf-8")

    chosen_bot = (bot_name if bot_name is not None else config.REMAKE_AGENT_BOT_NAME).strip()
    bot_target: dict[str, Any] | None = None
    if chosen_bot and not (worktree or "").strip():
        bot_target = resolve_orca_bot_target(
            chosen_bot,
            orca_bin=exe,
            timeout_sec=min(timeout_sec, 15.0),
        )
        chosen_bot = bot_target["bot_name"]

    chosen_agent = (
        agent_id
        or (bot_target.get("agent_id") if bot_target else "")
        or config.REMAKE_AGENT_ID
        or "antigravity"
    ).strip()
    chosen_worktree = (
        worktree
        or (bot_target["worktree"] if bot_target else "")
        or _resolve_worktree_selector()
    ).strip()
    chosen_surface = (surface if surface is not None else config.REMAKE_AGENT_SURFACE).strip()
    chosen_model = (model if model is not None else config.REMAKE_AGENT_MODEL).strip()
    chosen_effort = (effort if effort is not None else config.REMAKE_AGENT_EFFORT).strip()

    # terminal 模式下通过 PowerShell 传参给 CLI，改用无引号/无反引号的单行引导词指向 agent_prompt.md，避免转义与命令行长度截断
    if chosen_surface == "terminal":
        title_clean = re.sub(r'["`$\\\r\n]+', " ", (job.get("title") or "").strip() or "未命名任务").strip()
        mode_short = "去重二创" if job.get("mode") == "remix" else "纯换品"
        brief_path = (root / (job.get("analysis_brief_rel") or "analysis_brief.md")).resolve().as_posix()
        draft_path = (root / "plan_draft.json").resolve().as_posix()
        contact_path = (root / (job.get("contact_sheet_rel") or "contact_sheet.jpg")).resolve().as_posix()
        product_path = (root / (job.get("product_image_rel") or "input/product.png")).resolve().as_posix()
        cli_prompt = (
            f"【复刻接单】{job_id} | {title_clean}（{mode_short}）"
            f" 请在第1轮一次性并行 read_file 读取 "
            f"{prompt_file.resolve().as_posix()} 、 {brief_path} 、 {draft_path} 、 {contact_path} 、 {product_path} "
            f"（若任务指令要求听原片音频则同时读取），严格遵循任务指令自主完成写词与入队，严禁翻查项目源码或读取整条mp4，不要反问。"
        )
    else:
        cli_prompt = prompt

    cmd: list[str] = [
        exe,
        "agent",
        "launch",
        "--agent",
        chosen_agent,
        "--worktree",
        chosen_worktree,
        "--prompt",
        cli_prompt,
        "--json",
    ]
    if chosen_surface in ("chat", "terminal"):
        cmd.extend(["--surface", chosen_surface])
    if chosen_model:
        cmd.extend(["--model", chosen_model])
        if chosen_effort:
            cmd.extend(["--effort", chosen_effort])

    try:
        proc = _run_orca_cli(cmd, timeout_sec=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        raise RemakeAgentError(f"唤起 Orca 智能体超时（>{timeout_sec:.0f}s）") from exc
    except OSError as exc:
        raise RemakeAgentError(f"执行 Orca CLI 失败 ({exe}): {exc}") from exc

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()

    parsed: dict[str, Any] = {}
    if stdout:
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError:
            # 偶尔有前导日志时尝试提取最后一个 JSON 对象
            idx = stdout.find("{")
            if idx != -1:
                try:
                    parsed = json.loads(stdout[idx:])
                except json.JSONDecodeError:
                    parsed = {}

    if proc.returncode != 0 or (parsed and parsed.get("ok") is False):
        err_obj = parsed.get("error") if isinstance(parsed, dict) else None
        if isinstance(err_obj, dict):
            detail = f"{err_obj.get('code', 'error')}: {err_obj.get('message', '')}"
        else:
            detail = stderr or stdout or f"exit code {proc.returncode}"
        raise RemakeAgentError(f"Orca 智能体唤起失败：{detail[:400]}")

    receipt = _extract_launch_receipt(parsed)
    dispatch_record = {
        "job_id": job_id,
        "dispatched_at": utc_now_iso(),
        "dispatch_mode": "bot" if chosen_bot else "worktree",
        "bot_name": chosen_bot,
        "agent_id": chosen_agent,
        "worktree": chosen_worktree,
        "surface": chosen_surface,
        "session_id": receipt["session_id"],
        "outcome_kind": receipt["outcome_kind"],
        "prompt_outcome": receipt["prompt_outcome"],
    }
    (root / "agent_dispatch.json").write_text(
        json.dumps(dispatch_record, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return dispatch_record
