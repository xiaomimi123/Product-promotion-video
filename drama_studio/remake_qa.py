"""成片问题反馈专属质检模块（成片质检员）：自动生成对比拼图取证包、派发受管 Worker 排查并自动释放关窗。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from drama_studio import config
from drama_studio.remake_agent import (
    RemakeAgentError,
    _extract_orca_error_detail,
    _extract_residual_dispatch_id,
    _extract_worker_start_receipt,
    _is_transient_worker_start_error,
    _parse_orca_json,
    _resolve_worktree_selector,
    _run_orca_cli,
    _save_coordinator_state,
    _wait_worker_start_cooldown,
    close_orca_agent_session,
    close_orca_worker_dispatch,
    ensure_orca_coordinator,
    inspect_orca_agent_session,
    is_closable_orca_session,
    is_orca_worker_dispatch_id,
    resolve_orca_bin,
)
from drama_studio.remake_store import (
    FEEDBACK_CATEGORY_LABELS,
    claim_next_feedback,
    count_feedbacks_in_status,
    fail_stale_investigating_feedbacks,
    get_remake_feedback,
    get_remake_job,
    list_finished_feedbacks_with_open_sessions,
    list_remake_feedbacks,
    mark_feedback_failed,
    remake_job_dir,
    update_remake_feedback,
    utc_now_iso,
)
from drama_studio.storage import probe_media


def get_qa_agent_status() -> dict[str, Any]:
    orca_bin = resolve_orca_bin()
    return {
        "enabled": bool(config.REMAKE_QA_AGENT_ENABLED),
        "ready": bool(orca_bin),
        "active": bool(config.REMAKE_QA_AGENT_ENABLED and orca_bin),
        "bot_name": config.REMAKE_QA_BOT_NAME,
        "worker_model": config.REMAKE_QA_WORKER_MODEL,
        "worker_effort": config.REMAKE_QA_WORKER_EFFORT if config.REMAKE_QA_WORKER_MODEL else "",
    }


def _extract_frame_to_jpeg(video_path: Path, timestamp_sec: float, out_jpg: Path) -> bool:
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-ss",
        f"{max(0.0, timestamp_sec):.2f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-vf",
        "scale=270:-2",
        "-q:v",
        "4",
        str(out_jpg),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=20)
    return proc.returncode == 0 and out_jpg.exists() and out_jpg.stat().st_size > 200


def _build_output_contact_sheet(job_root: Path, out_path: Path) -> bool:
    """从生成分镜（或纯净母版）抽中帧拼成一张轻量对比接触表，避免质检 Bot 读整条 mp4 烧 Token。"""
    tiles: list[tuple[str, Path]] = []
    with tempfile.TemporaryDirectory(prefix="ds_qa_frames_") as td:
        tmp = Path(td)
        gen_shots = sorted((job_root / "generated_shots").glob("S*.mp4"))
        if gen_shots:
            for idx, sp in enumerate(gen_shots[:16], start=1):
                try:
                    dur = float(probe_media(sp).get("duration_sec") or 1.5)
                except Exception:
                    dur = 1.5
                jpg = tmp / f"out_{idx:02d}.jpg"
                if _extract_frame_to_jpeg(sp, dur * 0.5, jpg):
                    tiles.append((sp.stem, jpg))
        else:
            candidates = [
                job_root / "output" / "master_clean.mp4",
                job_root / "output" / "master_subtitled.mp4",
            ]
            master = next((p for p in candidates if p.exists()), None)
            if master is not None:
                try:
                    dur = max(1.0, float(probe_media(master).get("duration_sec") or 6.0))
                except Exception:
                    dur = 6.0
                sample_n = min(9, max(3, int(round(dur / 2.5))))
                for i in range(sample_n):
                    t = dur * (i + 0.5) / sample_n
                    jpg = tmp / f"out_{i + 1:02d}.jpg"
                    if _extract_frame_to_jpeg(master, t, jpg):
                        tiles.append((f"{t:.1f}s", jpg))

        if not tiles:
            return False

        cols = min(4, max(1, len(tiles)))
        rows = (len(tiles) + cols - 1) // cols
        cell_w, cell_h, pad, label_h = 270, 480, 10, 26
        canvas_w = cols * cell_w + (cols + 1) * pad
        canvas_h = rows * (cell_h + label_h) + (rows + 1) * pad
        sheet = Image.new("RGB", (canvas_w, canvas_h), (245, 247, 250))
        draw = ImageDraw.Draw(sheet)

        for idx, (label, img_path) in enumerate(tiles):
            r = idx // cols
            c = idx % cols
            x = pad + c * (cell_w + pad)
            y = pad + r * (cell_h + label_h + pad)
            draw.rectangle([x, y, x + cell_w, y + label_h], fill=(30, 41, 59))
            draw.text((x + 8, y + 6), f"OUT {label}", fill=(255, 255, 255))
            try:
                with Image.open(img_path) as im:
                    im_rgb = im.convert("RGB")
                    im_rgb.thumbnail((cell_w, cell_h), Image.Resampling.LANCZOS)
                    ox = x + (cell_w - im_rgb.width) // 2
                    oy = y + label_h + (cell_h - im_rgb.height) // 2
                    sheet.paste(im_rgb, (ox, oy))
            except Exception:
                continue

        out_path.parent.mkdir(parents=True, exist_ok=True)
        sheet.save(out_path, format="JPEG", quality=86)
        return True


def build_feedback_evidence_pack(feedback_id: str) -> dict[str, Any]:
    """为反馈单生成轻量取证包：成片对比拼图 + qa_brief.md（纯 CPU，耗时 < 2s）。"""
    fb = get_remake_feedback(feedback_id)
    job = get_remake_job(fb["job_id"])
    job_root = remake_job_dir(job["job_id"])
    fb_dir = job_root / "feedback" / feedback_id
    fb_dir.mkdir(parents=True, exist_ok=True)

    output_sheet = fb_dir / "output_contact_sheet.jpg"
    has_out_sheet = _build_output_contact_sheet(job_root, output_sheet)
    output_sheet_rel = f"feedback/{feedback_id}/output_contact_sheet.jpg" if has_out_sheet else ""

    note_text = str(job.get("note") or "").strip()
    size_spec = str(job.get("product_size_spec") or "").strip()
    clean_candidates = list((job_root / "assets").glob("product_clean.*"))
    prod_path = clean_candidates[0] if clean_candidates else (job_root / (job.get("product_image_rel") or "input/product.png"))
    ref_sheet_path = job_root / (job.get("contact_sheet_rel") or "contact_sheet.jpg")
    plan_path = job_root / "plan.json"
    brief_path = job_root / (job.get("analysis_brief_rel") or "analysis_brief.md")

    tags_display = "、".join(fb.get("issue_tags") or []) or "未勾选标签"
    lines = [
        f"# 成片问题质检取证简报 (`{feedback_id}`)",
        "",
        "## 一、员工反馈信息",
        f"- **反馈工单 ID**：`{feedback_id}`",
        f"- **关联复刻任务**：`{job['job_id']}`（{job.get('title', '')}）",
        f"- **反馈人**：{fb.get('submitter', '同事')}",
        f"- **问题类型标签**：{tags_display}",
        f"- **问题镜头/秒数**：{fb.get('affected_shots') or '未指定（全片核查）'}",
        f"- **具体现象描述**：{fb.get('user_description') or '（无额外文字描述）'}",
        "",
        "## 二、原始提单参数快照",
        f"- **复刻模式**：`{job.get('mode', 'swap')}`",
        f"- **音频模式**：`{job.get('audio_mode', 'auto')}` | **防判重微调**：`{bool(job.get('audio_dedupe', True))}`",
        f"- **镜头总数**：{job.get('shots_total', 0)}",
        f"- **产品真实尺寸锚点**：{size_spec or '（未填写）'}",
        f"- **员工提单备注（共 {len(note_text)} 字）**：{note_text or '（留空）'}",
        "",
        "## 三、本地取证文件路径（严禁读取整条 mp4 或项目源码）",
        f"- 产品参考图：`{prod_path.resolve()}`",
        f"- 原片总览拼图：`{ref_sheet_path.resolve()}`" + ("" if ref_sheet_path.exists() else "（不存在）"),
        f"- 成片总览拼图：`{output_sheet.resolve()}`" if has_out_sheet else "- 成片总览拼图：未生成",
        f"- 实际执行方案 `plan.json`：`{plan_path.resolve()}`" + ("" if plan_path.exists() else "（不存在）"),
        f"- 原拉片简报 `analysis_brief.md`：`{brief_path.resolve()}`" + ("" if brief_path.exists() else "（不存在）"),
    ]
    qa_brief_path = fb_dir / "qa_brief.md"
    qa_brief_path.write_text("\n".join(lines), encoding="utf-8")
    qa_brief_rel = f"feedback/{feedback_id}/qa_brief.md"

    return update_remake_feedback(
        feedback_id,
        output_sheet_rel=output_sheet_rel,
        qa_brief_rel=qa_brief_rel,
    )


def build_feedback_qa_prompt(fb: dict[str, Any], job: dict[str, Any], job_root: Path) -> str:
    """构造交给专属「成片质检员」受管 Worker 执行的低耗精准排查指令（2~3 轮完结）。"""
    fid = fb["feedback_id"]
    jid = job["job_id"]
    repo_root = config.ROOT_DIR.resolve().as_posix()

    qa_brief_path = (job_root / (fb.get("qa_brief_rel") or f"feedback/{fid}/qa_brief.md")).resolve()
    plan_path = (job_root / "plan.json").resolve()
    clean_candidates = list((job_root / "assets").glob("product_clean.*"))
    prod_path = (clean_candidates[0] if clean_candidates else (job_root / (job.get("product_image_rel") or "input/product.png"))).resolve()
    ref_sheet_path = (job_root / (job.get("contact_sheet_rel") or "contact_sheet.jpg")).resolve()
    out_sheet_rel = str(fb.get("output_sheet_rel") or "").strip()
    out_sheet_path = (job_root / out_sheet_rel).resolve() if out_sheet_rel else None

    read_targets = [f"`{qa_brief_path}`"]
    if plan_path.exists():
        read_targets.append(f"`{plan_path}`")
    if prod_path.exists():
        read_targets.append(f"`{prod_path}`")
    if ref_sheet_path.exists():
        read_targets.append(f"`{ref_sheet_path}`")
    if out_sheet_path is not None and out_sheet_path.exists():
        read_targets.append(f"`{out_sheet_path}`")

    cat_guide = "\n".join(
        [
            "  * `user_note_overload`：用户备注过多/字数过长/要求互相冲突，或踩了 rv2v 禁区（要求改原片物理动作、跨体型换宠、画中加字等）；",
            "  * `bad_product_asset`：上传的产品图不规范（4 色合集图/多图拼接、带促销文字水印、模糊、或未填真实尺寸锚点）；",
            "  * `bad_reference_video`：参考原片选片不适配（原片道具与自有产品尺寸/形态差异过大、切镜极碎、暗光强模糊、中文人声盖死产品音）；",
            "  * `agent_plan_bug`：员工输入本身合理规范，但接单 AI 写的 `plan.json` 漏看备注、漏写尺寸锁死、选错 `audio_source` 或跨镜背景锚定不一致（需标记 `--needs-code-fix`）；",
            "  * `model_physics_limit`：输入素材与 `plan.json` 均合理，属于副机 MiniMax H3 视频模型在快动作/复杂手部遮挡处的物理局限或偶发抽卡波动；",
            "  * `pipeline_bug`：FFmpeg 切镜错位、音画不同步、字幕遮挡或本地合成代码缺陷（需标记 `--needs-code-fix`）；",
            "  * `unknown`：证据不足无法唯一确定。",
        ]
    )

    lines = [
        f"【成片质检员】{fid} | 关联任务 {jid}（{job.get('title', '')}）",
        f"你是专属「{config.REMAKE_QA_BOT_NAME}」，负责客观核查员工反馈的成片质量问题，精准区分「用户填写过多/越界备注」「产品图/选片问题」「接单 AI 写词失误」「H3 模型抽卡波动」或「本地工程 Bug」，并将结构化诊断报告回写到工作台。全程自主执行，不要反问。",
        "",
        "## 极速省流铁律（严禁违背）",
        "- **严禁翻查项目源码与扫仓**：禁止读取任何 `.py` / `SKILL.md` / `AGENTS.md`，禁止执行 `Get-ChildItem` / `Select-String` / `rg` 扫描仓库。",
        "- **严禁读取任何 `.mp4` 视频或批量单帧**：仅通过下方拼图与 JSON 核查，**目标 2~3 轮完结**。",
        "",
        "## 执行步骤",
        f"1. **第 1 轮并行读取全部证据**：一次性并行调用 `read_file` 读取 {'、'.join(read_targets)}。",
        "2. **多模态对照核查与根因归因**（必须从以下 7 个标准枚举中选出最核心的 1 个 `--category`）：",
        cat_guide,
        "   - 重点回答：**是否为「用户提单备注填写过多/越界/冲突」导致**（`--user-prompt-issue` 或 `--no-user-prompt-issue`）；",
        "   - 面向员工的 `summary` 与 `advice` 语气要**温和、客观、可直接照做**（不说教、不甩锅）；`evidence` 写清具体哪一镜（如 S03）、哪句备注或 `plan.json` 哪个字段作为铁证（供管理员与后续自动修复 Bot 使用）。",
        "3. **回写结构化诊断报告（写入 JSON 文件并执行回写命令，避免 PowerShell 引号转义）**：",
        f"   - 先用 `write_file` 将诊断 JSON 写入 `{(job_root / 'feedback' / fid / 'diagnosis.json').resolve()}`，格式：",
        '     `{"category": "...", "confidence": "high|medium|low", "is_user_prompt_issue": true/false, "needs_code_fix": true/false, "summary": "直白中文核心结论（1~3句）", "evidence": "具体核查证据（哪镜/哪句备注/哪个plan字段）", "advice": "下次如何避免或如何重跑的具体建议"}`',
        "   - 立即运行回写命令并确认退出码为 0：",
        f'     `uv --directory "{repo_root}" run drama-studio remake-feedback-report {fid} --file "{(job_root / "feedback" / fid / "diagnosis.json").resolve()}"`',
        "4. **汇报完单以自动关窗**：命令退出码为 0 后，立即按系统提示执行 `worker_done`（`--outcome succeeded`）结束本轮，让 Orca 自动释放关闭窗口。",
    ]
    return "\n".join(lines)


def trigger_qa_worker_for_feedback(
    feedback_id: str,
    *,
    orca_bin: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    timeout_sec: float = 45.0,
) -> dict[str, Any]:
    """以 Orca 受管 Worker 模式派发「成片质检员」任务（完单自动关窗，0 历史窗口积压）。"""
    exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
    if not exe:
        raise RemakeAgentError("未找到本机 Orca CLI，无法唤起成片质检员。")

    fb = build_feedback_evidence_pack(feedback_id)
    job = get_remake_job(fb["job_id"])
    job_root = remake_job_dir(job["job_id"])
    fb_dir = job_root / "feedback" / feedback_id
    prompt = build_feedback_qa_prompt(fb, job, job_root)
    prompt_file = fb_dir / "qa_prompt.md"
    prompt_file.write_text(prompt, encoding="utf-8")

    chosen_agent = (config.REMAKE_AGENT_ID or "antigravity").strip()
    chosen_worktree = _resolve_worktree_selector().strip()
    chosen_model = (model if model is not None else config.REMAKE_QA_WORKER_MODEL).strip()
    chosen_effort = (effort if effort is not None else config.REMAKE_QA_WORKER_EFFORT).strip()
    effective_effort = chosen_effort if chosen_model else ""
    task_title = f"{config.REMAKE_QA_BOT_NAME} {feedback_id}"

    coord = ensure_orca_coordinator(
        chosen_worktree,
        orca_bin=exe,
        force_recreate=False,
        timeout_sec=min(timeout_sec, 15.0),
    )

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
            raise RemakeAgentError(f"唤起成片质检员超时（>{timeout_sec:.0f}s）") from exc
        except OSError as exc:
            raise RemakeAgentError(f"执行 Orca CLI 失败 ({exe}): {exc}") from exc
        return proc, _parse_orca_json(proc.stdout or "")

    max_retries = max(0, int(config.REMAKE_AGENT_WORKER_START_RETRIES))
    base_delay = max(0.0, float(config.REMAKE_AGENT_WORKER_RETRY_DELAY_SEC))
    attempt = 0
    coord_recreated = False

    while True:
        _wait_worker_start_cooldown()
        proc, parsed = _run_start(coord["coordinator_handle"], coord.get("run_id", ""))
        res_state = str((parsed.get("result") or {}).get("state") or "").strip().lower() if isinstance(parsed, dict) else ""
        is_failed = proc.returncode != 0 or (bool(parsed) and parsed.get("ok") is False) or res_state == "start_failed"
        if not is_failed:
            break

        err_code, err_detail = _extract_orca_error_detail(proc, parsed)
        residual_did = _extract_residual_dispatch_id(parsed, proc.stdout or "", proc.stderr or "", err_detail)
        if residual_did:
            close_orca_worker_dispatch(residual_did, force_stop=True, orca_bin=exe, timeout_sec=min(timeout_sec, 15.0))

        if not coord_recreated and err_code in ("invalid_argument", "not_found", "unknown_terminal", "terminal_not_found", "run_not_found") and not config.REMAKE_AGENT_COORDINATOR_HANDLE.strip():
            coord_recreated = True
            coord = ensure_orca_coordinator(chosen_worktree, orca_bin=exe, force_recreate=True, timeout_sec=min(timeout_sec, 15.0))
            continue

        raw_combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
        if _is_transient_worker_start_error(err_code, err_detail, parsed, raw_combined) and attempt < max_retries:
            import time

            if base_delay > 0:
                time.sleep(base_delay * (2**attempt))
            attempt += 1
            continue
        raise RemakeAgentError(f"成片质检员启动失败：{err_detail[:400]}")

    receipt = _extract_worker_start_receipt(parsed)
    dispatch_id = receipt["dispatch_id"]
    if not dispatch_id:
        raise RemakeAgentError("成片质检员启动成功但未返回 dispatchId。")

    actual_run_id = receipt["run_id"] or coord.get("run_id", "")
    if actual_run_id and actual_run_id != coord.get("run_id", "") and not config.REMAKE_AGENT_COORDINATOR_HANDLE.strip():
        _save_coordinator_state(coord["coordinator_handle"], actual_run_id, chosen_worktree)

    record = {
        "feedback_id": feedback_id,
        "job_id": job["job_id"],
        "dispatched_at": utc_now_iso(),
        "bot_name": config.REMAKE_QA_BOT_NAME,
        "dispatch_id": dispatch_id,
        "task_id": receipt["task_id"],
        "run_id": actual_run_id,
        "terminal": receipt["terminal"],
        "worker_model": chosen_model,
        "worker_effort": effective_effort,
        "session_id": dispatch_id,
    }
    (fb_dir / "qa_dispatch.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def dispatch_qa_for_feedback(feedback_id: str) -> dict[str, Any]:
    """唤起「成片质检员」受管 Worker 执行单条反馈排查。"""
    try:
        prev = get_remake_feedback(feedback_id)
        prev_sid = str(prev.get("qa_session_id") or "").strip()
        if is_closable_orca_session(prev_sid):
            close_orca_agent_session(prev_sid, force_stop=True)
    except Exception:
        pass
    update_remake_feedback(
        feedback_id,
        status="investigating",
        progress_text=f"正在生成对比取证包并唤起「{config.REMAKE_QA_BOT_NAME}」...",
        error_text="",
    )
    receipt = trigger_qa_worker_for_feedback(feedback_id)
    sid = str(receipt.get("session_id") or "")
    return update_remake_feedback(
        feedback_id,
        status="investigating",
        qa_session_id=sid,
        progress_text=f"「{config.REMAKE_QA_BOT_NAME}」正在对照原片、成片与提示词排查根因...",
        error_text="",
    )


def dispatch_next_queued_feedback() -> dict[str, Any] | None:
    """独立低优先级质检派单：单并发依次排查 queued_qa 反馈，不阻塞接单与显卡渲染。"""
    status = get_qa_agent_status()
    if not status["active"]:
        return None
    if count_feedbacks_in_status("investigating") >= 1:
        return None
    claimed = claim_next_feedback(
        "queued_qa",
        "investigating",
        f"正在准备取证包并唤起「{config.REMAKE_QA_BOT_NAME}」...",
    )
    if claimed is None:
        return None
    fid = claimed["feedback_id"]
    try:
        return dispatch_qa_for_feedback(fid)
    except Exception as exc:
        mark_feedback_failed(fid, f"唤起成片质检员失败：{exc}")
        return None


def check_investigating_feedbacks_fast(
    *,
    grace_sec: float = 25.0,
    terminal_hits: dict[str, int] | None = None,
) -> int:
    """快检 investigating 质检 Worker，提前退出或限流时及时释放窗口并回显失败。"""
    investigating = list_remake_feedbacks(status="investigating", limit=10)
    if not investigating:
        if terminal_hits is not None:
            terminal_hits.clear()
        return 0
    now_dt = datetime.now(timezone.utc)
    failed_count = 0
    for fb in investigating:
        fid = fb["feedback_id"]
        sid = str(fb.get("qa_session_id") or "").strip()
        if not sid:
            continue
        try:
            upd = datetime.fromisoformat(str(fb["updated_at"]))
            if upd.tzinfo is None:
                upd = upd.replace(tzinfo=timezone.utc)
            if (now_dt - upd).total_seconds() < grace_sec:
                continue
        except ValueError:
            pass

        info = inspect_orca_agent_session(sid)
        if not info.get("reachable") or not info.get("is_finished"):
            if terminal_hits is not None:
                terminal_hits.pop(fid, None)
            continue

        latest = get_remake_feedback(fid)
        if latest["status"] != "investigating":
            if terminal_hits is not None:
                terminal_hits.pop(fid, None)
            continue

        is_immediate = bool(info.get("is_quota_error")) or info.get("state") in ("error", "failed")
        if not is_immediate and terminal_hits is not None:
            hits = terminal_hits.get(fid, 0) + 1
            terminal_hits[fid] = hits
            if hits < 2:
                continue

        summary = str(info.get("summary") or "").strip()
        detail_tail = f"：{summary}" if summary else ""
        mark_feedback_failed(
            fid,
            f"成片质检员已退出（state={info.get('state')}）但未回写诊断报告{detail_tail}",
        )
        if terminal_hits is not None:
            terminal_hits.pop(fid, None)
        failed_count += 1
    return failed_count


def cleanup_finished_qa_sessions(*, min_age_sec: float = 3.0) -> int:
    """自动释放已完单/失败/超时质检单的受管 Worker 窗口，彻底做到 0 窗口残留。"""
    candidates = list_finished_feedbacks_with_open_sessions(limit=50)
    if not candidates:
        return 0
    now_dt = datetime.now(timezone.utc)
    worker_stop_grace = max(float(min_age_sec), float(config.REMAKE_AGENT_WORKER_STOP_GRACE_SEC))
    closed_count = 0
    for fb in candidates:
        fid = fb["feedback_id"]
        sid = str(fb.get("qa_session_id") or "").strip()
        if not is_closable_orca_session(sid):
            continue
        elapsed_sec = float("inf")
        try:
            upd = datetime.fromisoformat(str(fb["updated_at"]))
            if upd.tzinfo is None:
                upd = upd.replace(tzinfo=timezone.utc)
            elapsed_sec = (now_dt - upd).total_seconds()
        except ValueError:
            pass
        if min_age_sec > 0 and elapsed_sec < min_age_sec:
            continue
        force_stop = True
        if is_orca_worker_dispatch_id(sid):
            force_stop = (fb.get("status") == "failed") or (elapsed_sec >= worker_stop_grace)
        if close_orca_agent_session(sid, force_stop=force_stop):
            update_remake_feedback(fid, qa_session_id=f"closed:{sid}")
            closed_count += 1
    return closed_count


def release_qa_worker_if_external(feedback_id: str, *, orca_bin: str | None = None) -> bool:
    """外部手工回写诊断报告时立即释放对应质检 Worker（防 Worker 自杀）。"""
    try:
        fb = get_remake_feedback(feedback_id)
    except Exception:
        return False
    sid = str(fb.get("qa_session_id") or "").strip()
    if not is_closable_orca_session(sid):
        return False
    cur_handle = os.getenv("ORCA_TERMINAL_HANDLE", "").strip()
    if cur_handle:
        if cur_handle == sid:
            return False
        dispatch_file = remake_job_dir(fb["job_id"]) / "feedback" / feedback_id / "qa_dispatch.json"
        if dispatch_file.exists():
            try:
                meta = json.loads(dispatch_file.read_text(encoding="utf-8"))
                if meta.get("terminal") and cur_handle == str(meta["terminal"]).strip():
                    return False
            except (OSError, json.JSONDecodeError):
                pass
    if close_orca_agent_session(sid, force_stop=True, orca_bin=orca_bin):
        update_remake_feedback(feedback_id, qa_session_id=f"closed:{sid}")
        return True
    return False
