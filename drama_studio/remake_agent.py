"""局域网复刻工作台 · 第 2 步自动唤起本机 Orca 智能体完成拉片、清洗产品图、写 plan.json 并推入渲染队列。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from drama_studio import config
from drama_studio.remake_store import (
    get_remake_job,
    note_keeps_reference_product,
    remake_job_dir,
    utc_now_iso,
)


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


COORDINATOR_TERMINAL_TITLE = "remake-workbench-coordinator"
_COORDINATOR_RETRYABLE_CODES = {
    "no_active_sender_terminal",
    "stable_pane_required",
    "consumer_fenced",
    "run_not_found",
    "terminal_not_found",
    "not_found",
}
_WORKER_SETTLED_STATES = {"succeeded", "failed", "stopped", "abandoned", "cancelled", "canceled"}
_WORKER_IDLE_ACTIVITIES = {"idle", "done", "error", "failed", "stopped", "exited"}
_WORKER_START_TRANSIENT_CODES = {
    "start_failed",
    "dispatch_input",
    "worker_start_failed",
    "startup_failed",
    "launch_failed",
    "bootstrap_failed",
}
_WORKER_START_TRANSIENT_PATTERNS = (
    "start_failed",
    "dispatch_input",
    "lost track of its models",
    "antigravity couldn't start",
    "couldn't start",
    "could not start",
    "send your message to try again",
    "send your message again to restart",
    "residualresources",
    "failed to start",
    "startup timed out",
    "start timed out",
)
_DISPATCH_ID_ASSIGN_RE = re.compile(r"dispatch[_]?id\s*[=:]\s*[\"']?(ctx_[A-Za-z0-9_-]+)", re.IGNORECASE)
_DISPATCH_ID_TOKEN_RE = re.compile(r"\b(ctx_[A-Za-z0-9_-]+)\b")
_WORKER_START_LOCK = threading.Lock()
_LAST_WORKER_START_MONO: float = 0.0


def reset_worker_start_cooldown() -> None:
    """重置受管 Worker 启动错峰冷却计时器（主要用于单元测试隔离）。"""
    global _LAST_WORKER_START_MONO
    with _WORKER_START_LOCK:
        _LAST_WORKER_START_MONO = 0.0


def _wait_worker_start_cooldown(cooldown_sec: float | None = None) -> float:
    """确保同一进程内相邻两次受管 Worker 启动之间至少间隔冷却秒数，避免并发撞击 Antigravity 后台。"""
    global _LAST_WORKER_START_MONO
    cooldown = max(
        0.0,
        float(config.REMAKE_AGENT_WORKER_START_COOLDOWN_SEC if cooldown_sec is None else cooldown_sec),
    )
    waited = 0.0
    with _WORKER_START_LOCK:
        now = time.monotonic()
        if cooldown > 0 and _LAST_WORKER_START_MONO > 0:
            remain = cooldown - (now - _LAST_WORKER_START_MONO)
            if remain > 0:
                time.sleep(remain)
                waited = remain
        _LAST_WORKER_START_MONO = time.monotonic()
    return waited


def _mark_worker_start_now() -> None:
    global _LAST_WORKER_START_MONO
    with _WORKER_START_LOCK:
        _LAST_WORKER_START_MONO = time.monotonic()


def _extract_residual_dispatch_id(parsed: dict[str, Any], *raw_texts: str) -> str:
    """从 worker-start 失败输出（JSON 或文本）中提取残余 dispatch_id（ctx_*），用于立即释放红点窗。"""

    def _walk_key(obj: Any) -> str:
        if isinstance(obj, dict):
            for key in ("dispatchId", "dispatch_id"):
                val = obj.get(key)
                if isinstance(val, str) and is_orca_worker_dispatch_id(val):
                    return val.strip()
            for v in obj.values():
                found = _walk_key(v)
                if found:
                    return found
        elif isinstance(obj, list):
            for item in obj:
                found = _walk_key(item)
                if found:
                    return found
        return ""

    found_key = _walk_key(parsed)
    if found_key:
        return found_key

    candidates: list[str] = [t for t in raw_texts if t]
    if parsed:
        try:
            candidates.append(json.dumps(parsed, ensure_ascii=False))
        except TypeError:
            pass

    for text in candidates:
        m = _DISPATCH_ID_ASSIGN_RE.search(text)
        if m and is_orca_worker_dispatch_id(m.group(1)):
            return m.group(1).strip()

    for text in candidates:
        m = _DISPATCH_ID_TOKEN_RE.search(text)
        if m and is_orca_worker_dispatch_id(m.group(1)):
            return m.group(1).strip()

    return ""


def _is_transient_worker_start_error(
    err_code: str,
    err_detail: str,
    parsed: dict[str, Any],
    raw_text: str,
) -> bool:
    """判断 worker-start 报错是否属于可自动重试的瞬态启动失败（排除明确额度耗尽错误）。"""
    parts = [err_code or "", err_detail or "", raw_text or ""]
    if parsed:
        try:
            parts.append(json.dumps(parsed, ensure_ascii=False))
        except TypeError:
            pass
    combined = " ".join(p for p in parts if p)
    if _looks_like_quota_error(combined):
        return False
    if (err_code or "").strip().lower() in _WORKER_START_TRANSIENT_CODES:
        return True
    low = combined.lower()
    return any(pat in low for pat in _WORKER_START_TRANSIENT_PATTERNS)


def _resolve_dispatch_mode(dispatch_mode: str | None = None) -> str:
    raw = (dispatch_mode if dispatch_mode is not None else config.REMAKE_AGENT_DISPATCH_MODE).strip().lower()
    if raw in ("launch", "legacy", "agent_launch"):
        return "launch"
    return "worker"


def get_auto_agent_status() -> dict[str, Any]:
    """返回自动智能体拉片功能的配置与可用状态（供前端展示）。"""
    orca_bin = resolve_orca_bin()
    bot_name = config.REMAKE_AGENT_BOT_NAME
    mode = _resolve_dispatch_mode()
    effective_dispatch_mode = "worker" if mode == "worker" else ("bot" if bot_name else "worktree")
    return {
        "enabled": bool(config.REMAKE_AUTO_AGENT_ENABLED),
        "ready": bool(orca_bin),
        "active": bool(config.REMAKE_AUTO_AGENT_ENABLED and orca_bin),
        "agent_id": config.REMAKE_AGENT_ID,
        "worker_model": config.REMAKE_AGENT_WORKER_MODEL if mode == "worker" else "",
        "worker_effort": (
            config.REMAKE_AGENT_WORKER_EFFORT
            if (mode == "worker" and config.REMAKE_AGENT_WORKER_MODEL)
            else ""
        ),
        "worker_max_concurrent": max(1, int(config.REMAKE_AGENT_WORKER_MAX_CONCURRENT)) if mode == "worker" else 1,
        "worker_start_cooldown_sec": max(0.0, float(config.REMAKE_AGENT_WORKER_START_COOLDOWN_SEC)) if mode == "worker" else 0.0,
        "worker_start_retries": max(0, int(config.REMAKE_AGENT_WORKER_START_RETRIES)) if mode == "worker" else 0,
        "surface": "worker" if mode == "worker" else (config.REMAKE_AGENT_SURFACE or "default"),
        "bot_name": "" if mode == "worker" else bot_name,
        "dispatch_mode": effective_dispatch_mode,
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


def build_remake_analysis_prompt(
    job: dict[str, Any],
    root: Path,
    *,
    dispatch_mode: str | None = None,
) -> str:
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
    raw_note = (job.get("note") or "").strip()
    note = raw_note or "无额外备注"
    keep_ref_product = note_keeps_reference_product(raw_note)
    product_size_spec = str(job.get("product_size_spec") or "").strip()
    size_anchor_display = product_size_spec or "未单独填写（请严格按原片中物体与成年人手掌/宠物的真实比例锁死尺寸）"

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
        f"- 产品真实尺寸锚点: {size_anchor_display}",
        f"- 提单备注: {note}",
        *(
            [
                "- 原片产品保留模式: **已开启**（备注明确要求沿用原片产品/不换产品 → 无替换角色镜必须设 `reference_images: []` 走原生 `v2v`，严禁把单张静态产品图挂入 `reference_images` 锁死原片连续变形或互动过程）"
            ]
            if keep_ref_product
            else []
        ),
        "",
        "## 极速 4 步执行流程",
        f"1. **单轮并行读取**：一次性并行调用 `read_file` 读取 {read_list}。",
        (
            "2. **原片产品直留判定**：当前提单备注明确要求沿用参考原片中的产品本体（不换产品），**无需清洗或挂靠静态产品图**，直接进入下一步编写 `plan.json`。"
            if keep_ref_product
            else f"2. **产品图洁净判定**：若 `{product_path}` 已干净（无中英文水印、促销文字、价格角标、箭头或杂乱背景），**直接复用** `{clean_prod_rel}`，不要重绘、不要拉起子智能体、不要重复读图；仅当存在明显文字水印或杂乱背景时，去字去杂底并保持原模具外形与配色 100% 一致，保存到 `{clean_prod_target_path}` 并将各镜产品图引用改为 `assets/product_clean.png`。"
        ),
        f"3. **一次性写入 `{plan_path}`**（严格遵循下方精简 `RemakePlan` Schema 与 6 段 `Ref2VA` 规则，保留 `plan_draft.json` 中每个镜头的 `shot_id` / `source_video` / `total_frames`——尤其 `<1.15s` 快切短镜必须保持 `total_frames: 22` 贴合原片节奏，严禁擅自改大到 `39` 帧导致画面重复拖沓，严禁残留 `TODO`）：",
        "   - **6 段纯英文 `Ref2VA` 提示词结构（按序）**：`subject_definitions` → `summary` → `retention_analysis` → `detailed_description` → `overall_soundscape` → `non_diegetic_music: N/A`；",
        "   - `<Picture 1>` 严格对应产品图（原生 `v2v` 无图镜除外）；`remix` 模式仅当需要替换宠物/人物主角时填写 `character_t2i`（浅灰 `#E6E6E6` 纯净棚拍底角色/宠物定妆照，`output_path: \"assets/character_clean.png\"`, `width: 1024, height: 1024, steps: 9, cfg: 1.0`），并在出现主角/宠物的镜头 `reference_images` 中加入 `assets/character_clean.png`；**所有镜头（包括近景与手持特写镜）必须 100% 统一应用新背景、不得漏改原片背景**，替换原片中带卡通眼/人脸/贴纸的背景道具时须显式写 `plain unbranded minimalist props with zero cartoon eyes, zero faces, zero decals`；**替换宠物/主角体型必须与原片同量级（禁止跨体型换宠拉偏产品比例）**；",
        "   - **沿用原片产品 & 多形态/变形玩具防开头坍缩铁律（严禁单张展开态参考图锁死变形过程）**：① **沿用原片产品模式**：若提单备注明确要求沿用参考原片中的产品/不换产品（仅换背景/人物/加钩子），**严禁**将 `assets/product_clean.*` 或 `input/product.*` 挂入任何镜头的 `reference_images`（否则 `remake-submit-plan` 会直接拦截报错，且 H3 `rv2v` 会用静态单图把开头闭合球体直接覆盖成站立机器人）；无替换角色镜必须设 `reference_images: []` 自动走 H3 原生 `v2v`（有替换角色镜仅挂 `[\"assets/character_clean.png\"]`），提示词不写 `<Picture 1>` 产品引用，改为在 `retention_analysis` 与 `detailed_description` 中锁定保留原片前景手部与原物体在当前镜头的精确变形阶段、几何形态、配色纹理与动作（`strictly preserve the original foreground hands and the exact current transformation stage, geometry, color, and motion of the object from the source video`），仅彻底替换背景环境；② **变形/折叠/拆封多形态玩具换品**：即便需换新产品，若产品具有闭合/展开双形态（如篮球变形机器人、蛋形变形恐龙、折叠展开玩具）且单张 `product_clean` 仅展示**完全展开形态**（如站立机器人），逐镜核对 `contact_sheet.jpg`——凡原片处于**闭合球体/外壳初始或收拢过渡阶段**（尚未露出展开后的机器人头部与四肢内部结构）的镜头，**必须**从该镜 `reference_images` 移除展开态产品图（设 `[]` 走 `v2v` 或仅挂角色图），且提示词**严禁**提前堆砌头盔/护目镜/手臂/大腿/脚掌等展开态肢体词（否则 `remake-submit-plan` 会直接拦截），仅按目标产品外壳主色与纹理描述当前可见闭合外壳与分缝动作并显式加锁 `remains in its closed shell form with zero robot head or limbs exposed yet`；仅在原片已展开露出对应主体结构的镜头才挂靠展开态 `product_clean` 图并复用完整 `<Subject 1>` 定义；",
        "   - **产品尺寸与景别细节分级铁律（严防小件中远景膨胀 2 倍，同时严防产品退化为无纹理光面纯色剪影）**：① **跨镜 `<Subject 1>` 模具与尺寸 100% 恒定**：所有挂靠了产品图（含 `<Picture 1>`）的镜头在 `subject_definitions` 的 `<Subject 1>` 中必须**逐字复用完全一致的完整定义 = 英文物理尺寸锚点 + 产品标志性模具结构/表面凹槽纹理/花瓣棱面/发光灯环特征**（优先忠实转译上方「产品真实尺寸锚点」；对于 ≤8cm 小件如 5.5cm 弹力球，**严禁**用「半张猫脸/大半手掌」等宽泛易放大类比，必须用紧凑参照物如 `ping-pong-ball sized, smaller than a cat's paw, fits easily inside a closed fist`；**严禁**只在特写镜写模具纹理/灯环而在中远景镜的 `<Subject 1>` 中删减模具外观特征）；② **景别细节分级**：近景/手持特写与宠物低头贴近嗅闻的中近景，自然呈现产品的模具凹槽、纹理与灯环特征；中远景与远景快速运动镜保持与 `<Picture 1>` 一致的模具表面结构与远距自然柔和质感（如 `retaining its signature molded surface pattern and subtle LED accent naturally at distance without artificial zoom`），**严禁**写 `clearly visible` / `crisp macro detail` 强迫模型为画清微细节把小件放大 2 倍，同时**绝对严禁**写 `sphere silhouette` / `purely as a ... silhouette` / `strictly as a ... silhouette` / `plain smooth featureless` 等纯轮廓无纹理剪影词（否则会直接抹除 `<Picture 1>` 模具特征退化成光面纯色假球，`remake-submit-plan` 会直接拦截报错）；③ 每镜 `detailed_description` 显式写死 `strictly match the exact physical scale and screen footprint of the original object in the source video, keeping rigid consistent product proportions across every frame and shot without shrinking or enlarging`；",
        "   - **空镜/产品出画镜防脑补铁律**：逐镜核对 `contact_sheet.jpg`，若某镜原片中**产品已完全出画或从未出现**（如纯空地板过渡、纯环境镜、纯宠物/人物反应镜），① 必须将产品图从该镜 `reference_images` 移除（若该镜也无替换主角/宠物，直接设 `reference_images: []`，后端自动路由至 H3 原生无图 `v2v` 模式）；② 该镜 `prompt` 中**严禁**出现 `<Picture 1>`、`<Subject 1>`、产品名或「弹飞/出画后飞碟」等词汇，仅描述真实在画场景并显式写 `empty floor with no toy or product visible in frame`；",
        "   - 每镜固定 `steps: 25, width: 736, height: 1280, enabled: true`，忠实还原原片动作节奏与手部交互，末尾加去 AI 质感后缀：`Authentic raw unedited iPhone natural low-saturation tones, crisp realistic texture, subtle smartphone camera grain, zero over-saturated AI look, zero text, zero watermarks.`；",
        f"   - {audio_rule_line}",
        "   - 补全 `subtitle`（欧美 TikTok 风格简短英文 `hook_text` 与 `cta_text`，`cta_duration_sec: 2.0`；若备注要求不加字则设 `enabled: false`）。",
        "   - **精简 `RemakePlan` 字段清单**：`{job_id, mode(\"swap\"|\"remix\"), audio_source(\"generated\"|\"source\"|\"mix\"|\"product_sfx\"), audio_dedupe(bool), product_sfx_path(str), product_sfx_volume(0.9), character_t2i(null|{prompt,output_path,width,height,steps,cfg,seed}), shots:[{shot_id,source_video,total_frames,prompt,reference_images,seed:0,steps:25,width:736,height:1280,enabled:true,audio_source(\"inherit\"|\"source\"|\"generated\"|\"mix\"|\"product_sfx\"),source_audio_volume:1.0,generated_audio_volume,product_sfx_volume:0.9,product_sfx_align:\"energy_gate\"}], subtitle:{enabled,hook_text,cta_text,cta_duration_sec:2.0,bgm_path:\"\",bgm_volume,native_audio_volume}, notes}`。",
        f"4. **校验并入队**：执行 `uv --directory \"{repo_root}\" run drama-studio remake-submit-plan {job_id}`，确认退出码为 0 即完成（若校验报错，立即修正 `plan.json` 并重试）。若遇无法修复的素材损坏，运行 `uv --directory \"{repo_root}\" run drama-studio remake-fail {job_id} --reason \"<简明原因>\"`。",
    ]
    if _resolve_dispatch_mode(dispatch_mode) == "worker":
        lines.append(
            "5. **汇报完单并自动关窗（必做）**：上一步命令退出码为 0 后，立即执行上方系统前置说明中给出的 "
            "`orca orchestration send --from ... --type worker_done --subject ... --body ... --task-id ... --dispatch-id ... --outcome succeeded`"
            "（若调用了 `remake-fail` 则用 `--outcome failed`），汇报完成后立即结束本轮，系统将自动关闭释放本窗口。"
        )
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


def is_orca_worker_dispatch_id(session_id: str) -> bool:
    """判断会话标识是否为 Orca 受管 Worker Dispatch ID（ctx_*，支持 worker-release/worker-stop 自动关窗）。"""
    return (session_id or "").strip().startswith("ctx_")


def is_orca_terminal_handle(session_id: str) -> bool:
    """判断会话标识是否为 Orca 终端句柄（--surface terminal 派发，支持完单自动销毁标签页）。"""
    return (session_id or "").strip().startswith("term_")


def is_closable_orca_session(session_id: str) -> bool:
    """判断会话标识是否支持通过 Orca CLI 自动释放/关闭窗口（受管 Worker 或终端句柄）。"""
    return is_orca_worker_dispatch_id(session_id) or is_orca_terminal_handle(session_id)


def _coordinator_state_path() -> Path:
    return config.REMAKE_JOBS_DIR / ".orca_coordinator.json"


def _load_coordinator_state() -> dict[str, str]:
    p = _coordinator_state_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "coordinator_handle": str(data.get("coordinator_handle") or "").strip(),
                "run_id": str(data.get("run_id") or "").strip(),
                "worktree": str(data.get("worktree") or "").strip(),
            }
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_coordinator_state(coordinator_handle: str, run_id: str, worktree: str) -> None:
    p = _coordinator_state_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps(
                {
                    "coordinator_handle": coordinator_handle,
                    "run_id": run_id,
                    "worktree": worktree,
                    "updated_at": utc_now_iso(),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass


def _extract_orca_error_detail(proc: subprocess.CompletedProcess[str], parsed: dict[str, Any]) -> tuple[str, str]:
    err_obj = parsed.get("error") if isinstance(parsed, dict) else None
    if isinstance(err_obj, dict):
        code = str(err_obj.get("code") or "error").strip()
        msg = str(err_obj.get("message") or "").strip()
        return code, f"{code}: {msg}" if msg else code
    detail = (proc.stderr or proc.stdout or "").strip() or f"exit code {proc.returncode}"
    return "", detail


def _create_orca_run(exe: str, coordinator_handle: str, timeout_sec: float = 15.0) -> str:
    try:
        proc = _run_orca_cli(
            [
                exe,
                "orchestration",
                "run-create",
                "--objective",
                "8767 复刻工作台自动接单",
                "--from",
                coordinator_handle,
                "--json",
            ],
            timeout_sec=timeout_sec,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise RemakeAgentError(f"创建 Orca 编排 Run 失败：{exc}") from exc
    parsed = _parse_orca_json(proc.stdout or "")
    if proc.returncode != 0 or parsed.get("ok") is False:
        _, detail = _extract_orca_error_detail(proc, parsed)
        raise RemakeAgentError(f"创建 Orca 编排 Run 失败：{detail[:300]}")
    res = parsed.get("result") or {}
    run_obj = res.get("run") if isinstance(res.get("run"), dict) else {}
    run_id = str(res.get("runId") or run_obj.get("id") or "").strip()
    return run_id


def ensure_orca_coordinator(
    worktree: str,
    *,
    orca_bin: str | None = None,
    force_recreate: bool = False,
    timeout_sec: float = 15.0,
) -> dict[str, str]:
    """确保存在可复用的 Orca 编排协调器终端与 Run，供独立后台进程稳定调用 `worker-start`。"""
    exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
    if not exe:
        raise RemakeAgentError("未找到本机 Orca CLI 可执行文件，无法初始化受管 Worker 协调器。")

    configured_handle = config.REMAKE_AGENT_COORDINATOR_HANDLE.strip()
    configured_run = config.REMAKE_AGENT_RUN_ID.strip()
    if configured_handle and not force_recreate:
        return {"coordinator_handle": configured_handle, "run_id": configured_run}

    env_handle = os.getenv("ORCA_TERMINAL_HANDLE", "").strip()
    if not force_recreate and is_orca_terminal_handle(env_handle):
        return {"coordinator_handle": env_handle, "run_id": configured_run}

    cached = {} if force_recreate else _load_coordinator_state()
    cached_handle = cached.get("coordinator_handle", "")
    cached_run = cached.get("run_id", "") or configured_run

    # 1. 先检查当前存活的 Orca 终端，优先复用缓存句柄或已有同名协调器终端（全机最多 1 个）
    if not force_recreate:
        try:
            list_proc = _run_orca_cli([exe, "terminal", "list", "--json"], timeout_sec=timeout_sec)
            list_parsed = _parse_orca_json(list_proc.stdout or "")
            if list_proc.returncode == 0 and list_parsed.get("ok") is not False:
                terminals = (list_parsed.get("result") or {}).get("terminals") or []
                alive_by_handle: dict[str, dict[str, Any]] = {}
                reusable_by_title = ""
                for t in terminals:
                    if not isinstance(t, dict):
                        continue
                    h = str(t.get("handle") or "").strip()
                    if not is_orca_terminal_handle(h):
                        continue
                    if not bool(t.get("connected", True)) or bool(t.get("orphaned", False)):
                        continue
                    alive_by_handle[h] = t
                    if not reusable_by_title and str(t.get("title") or "").strip() == COORDINATOR_TERMINAL_TITLE:
                        reusable_by_title = h

                if cached_handle and cached_handle in alive_by_handle:
                    run_id = cached_run or _create_orca_run(exe, cached_handle, timeout_sec=timeout_sec)
                    if run_id != cached_run:
                        _save_coordinator_state(cached_handle, run_id, worktree)
                    return {"coordinator_handle": cached_handle, "run_id": run_id}

                if reusable_by_title:
                    run_id = configured_run or _create_orca_run(exe, reusable_by_title, timeout_sec=timeout_sec)
                    _save_coordinator_state(reusable_by_title, run_id, worktree)
                    return {"coordinator_handle": reusable_by_title, "run_id": run_id}
        except (subprocess.TimeoutExpired, OSError):
            pass

    # 2. 不存在存活协调器终端时，按需创建 1 个持久复用协调器终端并绑定新 Run
    create_cmd = [
        exe,
        "terminal",
        "create",
        "--worktree",
        worktree,
        "--title",
        COORDINATOR_TERMINAL_TITLE,
        "--keep-open",
        "--json",
    ]
    try:
        c_proc = _run_orca_cli(create_cmd, timeout_sec=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        raise RemakeAgentError(f"创建 Orca 协调器终端超时（>{timeout_sec:.0f}s）") from exc
    except OSError as exc:
        raise RemakeAgentError(f"执行 Orca CLI 失败 ({exe}): {exc}") from exc

    c_parsed = _parse_orca_json(c_proc.stdout or "")
    if c_proc.returncode != 0 or c_parsed.get("ok") is False:
        _, detail = _extract_orca_error_detail(c_proc, c_parsed)
        raise RemakeAgentError(f"创建 Orca 协调器终端失败：{detail[:300]}")

    term_obj = (c_parsed.get("result") or {}).get("terminal") or {}
    new_handle = str(term_obj.get("handle") or "").strip()
    if not new_handle:
        raise RemakeAgentError("创建 Orca 协调器终端未返回有效 handle。")

    run_id = _create_orca_run(exe, new_handle, timeout_sec=timeout_sec)
    _save_coordinator_state(new_handle, run_id, worktree)
    return {"coordinator_handle": new_handle, "run_id": run_id}


def close_orca_worker_dispatch(
    dispatch_id: str,
    *,
    force_stop: bool = False,
    orca_bin: str | None = None,
    timeout_sec: float = 15.0,
) -> bool:
    """释放/关闭受管 Worker 窗口：优先 `worker-release`（已 settled 秒关），按需 `worker-stop` 强关兜底。"""
    did = (dispatch_id or "").strip()
    if not is_orca_worker_dispatch_id(did):
        return False
    exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
    if not exe:
        return False

    try:
        rel_proc = _run_orca_cli(
            [exe, "orchestration", "worker-release", "--dispatch", did, "--json"],
            timeout_sec=timeout_sec,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False

    rel_parsed = _parse_orca_json(rel_proc.stdout or "")
    rel_state = str((rel_parsed.get("result") or {}).get("state") or "").strip().lower()
    if rel_proc.returncode == 0 and rel_parsed.get("ok") is not False and rel_state != "release_unknown":
        return True

    rel_err = f"{rel_proc.stdout or ''} {rel_proc.stderr or ''}".lower()
    if any(tok in rel_err for tok in ("dispatch_not_found", "already_released", "not found", "no such")):
        return True

    if not force_stop:
        return False

    try:
        stop_proc = _run_orca_cli(
            [exe, "orchestration", "worker-stop", "--dispatch", did, "--json"],
            timeout_sec=timeout_sec,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False

    stop_parsed = _parse_orca_json(stop_proc.stdout or "")
    if stop_proc.returncode == 0 and stop_parsed.get("ok") is not False:
        return True
    stop_err = f"{stop_proc.stdout or ''} {stop_proc.stderr or ''}".lower()
    if any(tok in stop_err for tok in ("dispatch_not_found", "already_stopped", "already_released", "not found")):
        return True
    return False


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


def close_orca_agent_session(
    session_id: str,
    *,
    force_stop: bool = True,
    orca_bin: str | None = None,
    timeout_sec: float = 15.0,
) -> bool:
    """统一释放/关闭 Orca 受管 Worker（ctx_*）或终端句柄（term_*）的窗口。"""
    sid = (session_id or "").strip()
    if is_orca_worker_dispatch_id(sid):
        return close_orca_worker_dispatch(sid, force_stop=force_stop, orca_bin=orca_bin, timeout_sec=timeout_sec)
    if is_orca_terminal_handle(sid):
        return close_orca_agent_terminal(sid, orca_bin=orca_bin, timeout_sec=timeout_sec)
    return False


def release_worker_for_job_if_external(job_id: str, *, orca_bin: str | None = None) -> bool:
    """当由外部进程手动执行 remake-submit-plan/remake-fail 时主动释放对应 Worker 窗口（避免 Worker 自杀）。"""
    try:
        job = get_remake_job(job_id)
    except Exception:
        return False
    sid = str(job.get("agent_session_id") or "").strip()
    if not is_closable_orca_session(sid):
        return False

    cur_handle = os.getenv("ORCA_TERMINAL_HANDLE", "").strip()
    if cur_handle:
        if cur_handle == sid:
            return False
        dispatch_file = remake_job_dir(job_id) / "agent_dispatch.json"
        if dispatch_file.exists():
            try:
                meta = json.loads(dispatch_file.read_text(encoding="utf-8"))
                worker_term = str(meta.get("terminal") or "").strip()
                if worker_term and cur_handle == worker_term:
                    # 当前命令正由该 Worker 自己执行，不在此处自杀，交由 worker_done 与后台守护关窗
                    return False
            except (OSError, json.JSONDecodeError):
                pass

    if close_orca_agent_session(sid, force_stop=True, orca_bin=orca_bin):
        from drama_studio.remake_store import update_remake_job

        update_remake_job(job_id, agent_session_id=f"closed:{sid}")
        return True
    return False


def _extract_worker_read_text(payload: dict[str, Any]) -> str:
    """从 `worker-read --json` 的 transcript 或 terminal 输出中提取最新可读文本/报错。"""
    res = payload.get("result") or {}
    transcript = res.get("transcript") if isinstance(res.get("transcript"), dict) else {}
    messages = transcript.get("messages") if isinstance(transcript.get("messages"), list) else []
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        if role == "user":
            continue
        blocks = msg.get("blocks") if isinstance(msg.get("blocks"), list) else []
        for blk in reversed(blocks):
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "").strip().lower()
            if btype == "text":
                txt = str(blk.get("text") or "").strip()
                if txt:
                    return txt
            if btype == "tool-result" and blk.get("isError"):
                txt = str(blk.get("output") or "").strip()
                if txt:
                    return txt
        txt = str(msg.get("text") or msg.get("error") or msg.get("message") or "").strip()
        if txt:
            return txt

    terminal = res.get("terminal") if isinstance(res.get("terminal"), dict) else {}
    lines = terminal.get("lines") or terminal.get("tail") or []
    if isinstance(lines, list) and lines:
        return "\n".join(str(x) for x in lines[-10:]).strip()
    return ""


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

    # 受管 Worker Dispatch（ctx_...）走 `orca orchestration worker-show --dispatch <id> --json`
    if is_orca_worker_dispatch_id(sid):
        try:
            proc = _run_orca_cli(
                [exe, "orchestration", "worker-show", "--dispatch", sid, "--json"],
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
            if any(tok in err_text for tok in ("dispatch_not_found", "not_found", "not found", "no such")):
                return {
                    "reachable": True,
                    "state": "closed",
                    "is_finished": True,
                    "is_quota_error": False,
                    "summary": "受管 Worker 记录已关闭或不存在",
                }
            return {
                "reachable": False,
                "state": "unknown",
                "is_finished": False,
                "is_quota_error": False,
                "summary": "",
            }

        res = parsed.get("result") or {}
        w_state = str(res.get("state") or "").strip().lower()
        w_stage = str(res.get("stage") or "").strip().lower()
        liveness = str(res.get("liveness") or "").strip().lower()
        activity = str(res.get("activity") or "").strip().lower()
        term_state = str(res.get("terminalState") or "").strip().lower()
        auto_release_at = str(res.get("autoReleaseAt") or "").strip()

        settled_or_exited = (
            w_state in _WORKER_SETTLED_STATES
            or w_stage == "settled"
            or liveness == "exited"
            or term_state in ("reclaimable", "released")
        )
        idle_or_err = activity in _WORKER_IDLE_ACTIVITIES

        last_text = ""
        if settled_or_exited or idle_or_err:
            try:
                rd = _run_orca_cli(
                    [exe, "orchestration", "worker-read", "--dispatch", sid, "--limit", "6", "--json"],
                    timeout_sec=timeout_sec,
                )
                rd_parsed = _parse_orca_json(rd.stdout or "")
                if rd.returncode == 0 and rd_parsed.get("ok") is not False:
                    last_text = _extract_worker_read_text(rd_parsed)
            except (subprocess.TimeoutExpired, OSError):
                pass

        summary = re.sub(r"\s+", " ", last_text).strip()[:180] if last_text else ""
        is_quota = _looks_like_quota_error(f"{w_state} {activity} {summary}")
        is_finished = settled_or_exited or idle_or_err or is_quota
        effective_state = "error" if is_quota else (w_state or activity or "unknown")
        if not settled_or_exited and idle_or_err and not is_quota and effective_state == "ready":
            effective_state = activity or "idle"
        return {
            "reachable": True,
            "state": effective_state,
            "stage": w_stage,
            "liveness": liveness,
            "activity": activity,
            "terminal_state": term_state,
            "auto_release_at": auto_release_at,
            "is_finished": is_finished,
            "is_quota_error": is_quota,
            "summary": summary,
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
        fatal_start = any(tok in scan_text.lower() for tok in ("couldn't start", "eligibility check failed"))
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


def _extract_worker_start_receipt(payload: dict[str, Any]) -> dict[str, str]:
    """提取 `orca orchestration worker-start --json` 回执中的核心标识。"""
    res = payload.get("result") or {}
    dispatch_obj = res.get("dispatch") if isinstance(res.get("dispatch"), dict) else {}
    task_obj = res.get("task") if isinstance(res.get("task"), dict) else {}
    run_obj = res.get("run") if isinstance(res.get("run"), dict) else {}

    dispatch_id = str(res.get("dispatchId") or dispatch_obj.get("id") or "").strip()
    task_id = str(res.get("taskId") or task_obj.get("id") or "").strip()
    run_id = str(res.get("runId") or run_obj.get("id") or "").strip()
    terminal = str(res.get("terminal") or res.get("agentTerminalHandle") or "").strip()
    state = str(res.get("state") or res.get("workerState") or "ready").strip()
    worker_mode = str(res.get("mode") or "").strip()
    workspace = str(res.get("workspace") or "").strip()
    return {
        "dispatch_id": dispatch_id,
        "task_id": task_id,
        "run_id": run_id,
        "terminal": terminal,
        "state": state,
        "worker_mode": worker_mode,
        "workspace": workspace,
    }


def _trigger_orca_worker_for_job(
    job_id: str,
    job: dict[str, Any],
    root: Path,
    prompt_file: Path,
    *,
    exe: str,
    agent_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    worktree: str | None = None,
    timeout_sec: float = 45.0,
) -> dict[str, Any]:
    """通过 `orca orchestration worker-start --spec-file` 启动受管 Worker（完单自动关窗，零窗口积压）。"""
    chosen_agent = (agent_id or config.REMAKE_AGENT_ID or "antigravity").strip()
    chosen_worktree = (worktree or _resolve_worktree_selector()).strip()
    chosen_model = (model if model is not None else config.REMAKE_AGENT_WORKER_MODEL).strip()
    chosen_effort = (effort if effort is not None else config.REMAKE_AGENT_WORKER_EFFORT).strip()
    effective_effort = chosen_effort if chosen_model else ""
    task_title = f"复刻接单 {job_id}"

    def _run_start(coord_handle: str, run_id: str) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
        cmd: list[str] = [
            exe,
            "orchestration",
            "worker-start",
            "--from",
            coord_handle,
            "--spec-file",
            str(prompt_file.resolve()),
            "--task-title",
            task_title,
            "--worktree",
            chosen_worktree,
            "--agent",
            chosen_agent,
            "--json",
        ]
        if run_id:
            cmd.extend(["--run", run_id])
        if chosen_model:
            cmd.extend(["--model", chosen_model])
            if effective_effort:
                cmd.extend(["--effort", effective_effort])
        try:
            proc = _run_orca_cli(cmd, timeout_sec=timeout_sec)
        except subprocess.TimeoutExpired as exc:
            raise RemakeAgentError(f"唤起 Orca 受管 Worker 超时（>{timeout_sec:.0f}s）") from exc
        except OSError as exc:
            raise RemakeAgentError(f"执行 Orca CLI 失败 ({exe}): {exc}") from exc
        return proc, _parse_orca_json(proc.stdout or "")

    coord = ensure_orca_coordinator(
        chosen_worktree,
        orca_bin=exe,
        force_recreate=False,
        timeout_sec=min(timeout_sec, 15.0),
    )

    max_retries = max(0, int(config.REMAKE_AGENT_WORKER_START_RETRIES))
    base_retry_delay = max(0.0, float(config.REMAKE_AGENT_WORKER_RETRY_DELAY_SEC))
    coord_recreated = False
    attempt = 0
    released_residuals: list[str] = []

    while True:
        if attempt == 0 and not coord_recreated:
            _wait_worker_start_cooldown()
        else:
            _mark_worker_start_now()

        proc, parsed = _run_start(coord["coordinator_handle"], coord.get("run_id", ""))
        result_state = str((parsed.get("result") or {}).get("state") or "").strip().lower() if isinstance(parsed, dict) else ""
        is_failed = (
            proc.returncode != 0
            or (bool(parsed) and parsed.get("ok") is False)
            or result_state == "start_failed"
        )
        if not is_failed:
            break

        err_code, err_detail = _extract_orca_error_detail(proc, parsed)
        if not err_code and result_state == "start_failed":
            err_code = "start_failed"
        if not err_detail and result_state == "start_failed":
            err_detail = "start_failed"

        # 无论何种启动失败，只要返回里带有残余 dispatch_id，立刻释放红点窗避免挂在标签栏
        residual_did = _extract_residual_dispatch_id(
            parsed,
            proc.stdout or "",
            proc.stderr or "",
            err_detail,
        )
        if residual_did:
            close_orca_worker_dispatch(
                residual_did,
                force_stop=True,
                orca_bin=exe,
                timeout_sec=min(timeout_sec, 15.0),
            )
            released_residuals.append(residual_did)

        # 若缓存的协调器终端恰好刚被外部关闭，自动重建一次协调器终端 + Run 并重试 1 次
        if (
            not coord_recreated
            and err_code in _COORDINATOR_RETRYABLE_CODES
            and not config.REMAKE_AGENT_COORDINATOR_HANDLE.strip()
        ):
            coord_recreated = True
            coord = ensure_orca_coordinator(
                chosen_worktree,
                orca_bin=exe,
                force_recreate=True,
                timeout_sec=min(timeout_sec, 15.0),
            )
            continue

        raw_combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
        if _is_transient_worker_start_error(err_code, err_detail, parsed, raw_combined) and attempt < max_retries:
            delay_sec = base_retry_delay * (2**attempt)
            if delay_sec > 0:
                time.sleep(delay_sec)
            attempt += 1
            continue

        retry_note = f"（已重试 {attempt} 次，共 {attempt + 1} 次尝试）" if attempt > 0 else ""
        cleanup_note = f"；已释放 {len(released_residuals)} 个残余窗口" if released_residuals else ""
        raise RemakeAgentError(
            f"Orca 受管 Worker 启动失败{retry_note}{cleanup_note}：{err_detail[:400]}"
        )

    receipt = _extract_worker_start_receipt(parsed)
    dispatch_id = receipt["dispatch_id"]
    if not dispatch_id:
        raise RemakeAgentError("Orca 受管 Worker 启动成功但未返回 dispatchId。")

    actual_run_id = receipt["run_id"] or coord.get("run_id", "")
    if actual_run_id and actual_run_id != coord.get("run_id", "") and not config.REMAKE_AGENT_COORDINATOR_HANDLE.strip():
        _save_coordinator_state(coord["coordinator_handle"], actual_run_id, chosen_worktree)

    dispatch_record = {
        "job_id": job_id,
        "dispatched_at": utc_now_iso(),
        "dispatch_mode": "worker",
        "bot_name": "",
        "agent_id": chosen_agent,
        "model": chosen_model,
        "effort": effective_effort,
        "worker_model": chosen_model,
        "worker_effort": effective_effort,
        "worktree": chosen_worktree,
        "workspace": receipt["workspace"] or chosen_worktree,
        "surface": "worker",
        "worker_mode": receipt["worker_mode"],
        "coordinator_handle": coord["coordinator_handle"],
        "run_id": actual_run_id,
        "task_id": receipt["task_id"],
        "dispatch_id": dispatch_id,
        "terminal": receipt["terminal"],
        "session_id": dispatch_id,
        "outcome_kind": receipt["state"],
        "prompt_outcome": "spec_file",
    }
    (root / "agent_dispatch.json").write_text(
        json.dumps(dispatch_record, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return dispatch_record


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
    dispatch_mode: str | None = None,
    timeout_sec: float = 45.0,
) -> dict[str, Any]:
    """唤起本机 Orca 受管 Worker（默认，完单自动关窗）或旧版 `agent launch` 接单分析并写词入队。"""
    exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
    if not exe:
        raise RemakeAgentError(
            "未找到本机 Orca CLI 可执行文件，请在 .env 中配置 REMAKE_AGENT_ORCA_BIN。"
        )

    chosen_mode = _resolve_dispatch_mode(dispatch_mode)
    job = get_remake_job(job_id)
    root = remake_job_dir(job_id)
    prompt = build_remake_analysis_prompt(job, root, dispatch_mode=chosen_mode)
    prompt_file = root / "agent_prompt.md"
    prompt_file.write_text(prompt, encoding="utf-8")

    if chosen_mode == "worker":
        return _trigger_orca_worker_for_job(
            job_id,
            job,
            root,
            prompt_file,
            exe=exe,
            agent_id=agent_id,
            model=model,
            effort=effort,
            worktree=worktree,
            timeout_sec=timeout_sec,
        )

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
