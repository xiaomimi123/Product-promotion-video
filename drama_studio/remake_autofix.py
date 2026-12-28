"""问题反馈自动修复与回归测试模块（自动修复运维员）：
- 每天按固定时间（默认凌晨 02:30）批量巡检所有「待系统修复」反馈工单（无待修单 0 消耗跳过），亦支持管理员一键手动触发；
- 使用 Orca 受管 Worker（默认 gemini-4-carbon + high 档）自动定位根因、手术刀改代码、补单测并跑通 pytest；
- 测试全绿后按策略自动 commit + push + 标记工单「已修复」+ 队列空闲时无损热重启 8767；失败自动回滚不污染线上。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from drama_studio import config
from drama_studio.orca_worker import (
    release_external_worker_session,
    should_close_settled_worker_session,
    start_managed_orca_worker,
)
from drama_studio.remake_agent import (
    RemakeAgentError,
    _resolve_worktree_selector,
    _run_orca_cli,
    _wait_worker_start_cooldown,
    close_orca_agent_session,
    ensure_orca_coordinator,
    inspect_orca_agent_session,
    is_closable_orca_session,
    resolve_orca_bin,
)
from drama_studio.remake_store import (
    create_autofix_run,
    fail_stale_autofix_runs,
    finish_autofix_run,
    get_autofix_run,
    get_remake_meta,
    list_autofix_runs,
    list_finished_autofix_runs_with_open_sessions,
    list_remake_feedbacks,
    list_remake_jobs,
    remake_job_dir,
    set_remake_meta,
    update_autofix_run,
    utc_now_iso,
)

_META_LAST_SCHEDULED_DATE = "autofix_last_scheduled_date"
_SCHEDULE_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_ACTIVE_JOB_STATUSES = {"preprocessing", "analyzing", "generating", "compositing"}


def _autofix_runs_dir() -> Path:
    d = config.REMAKE_JOBS_DIR / "autofix_runs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def parse_schedule_hm(raw: str) -> tuple[int, int] | None:
    """解析 HH:MM（24 小时制）；非法或留空返回 None（表示仅手动触发）。"""
    m = _SCHEDULE_TIME_RE.match((raw or "").strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return hh, mm


def list_pending_autofix_feedbacks(limit: int = 50) -> list[dict[str, Any]]:
    """列出所有已质检归因、需系统修复且尚未修复的工单。"""
    return list_remake_feedbacks(
        status="resolved",
        needs_code_fix=True,
        is_fixed=False,
        limit=limit,
    )


def get_git_dirty_files(repo_root: Path | None = None) -> list[str]:
    """返回仓库中未提交的改动文件列表（排除未跟踪临时目录外的所有脏变更），防止自动修复误混入人工未提交代码。"""
    root = (repo_root or config.ROOT_DIR).resolve()
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if proc.returncode != 0:
        return []
    dirty: list[str] = []
    for raw_line in (proc.stdout or "").splitlines():
        line = raw_line.rstrip()
        if not line:
            continue
        path_part = line[3:].strip() if len(line) > 3 else line.strip()
        if path_part:
            dirty.append(path_part)
    return dirty


def get_autofix_status() -> dict[str, Any]:
    """返回自动修复运维员的配置、待修工单数、当前运行状态与最近批次记录（供前端管理员看板与 CLI 展示）。"""
    orca_bin = resolve_orca_bin()
    pending = list_pending_autofix_feedbacks(limit=100)
    runs = list_autofix_runs(limit=10)
    running_run = next((r for r in runs if r.get("status") == "running"), None)
    latest_run = runs[0] if runs else None
    dirty = get_git_dirty_files()
    sched = config.REMAKE_AUTOFIX_SCHEDULE_TIME
    return {
        "enabled": bool(config.REMAKE_AUTOFIX_ENABLED),
        "ready": bool(orca_bin),
        "active": bool(config.REMAKE_AUTOFIX_ENABLED and orca_bin),
        "bot_name": config.REMAKE_AUTOFIX_BOT_NAME,
        "worker_model": config.REMAKE_AUTOFIX_WORKER_MODEL,
        "worker_effort": config.REMAKE_AUTOFIX_WORKER_EFFORT if config.REMAKE_AUTOFIX_WORKER_MODEL else "",
        "schedule_time": sched if parse_schedule_hm(sched) else "",
        "last_scheduled_date": get_remake_meta(_META_LAST_SCHEDULED_DATE, ""),
        "auto_push": bool(config.REMAKE_AUTOFIX_AUTO_PUSH),
        "auto_restart": bool(config.REMAKE_AUTOFIX_AUTO_RESTART),
        "pending_count": len(pending),
        "pending_feedback_ids": [f["feedback_id"] for f in pending],
        "running_run": running_run,
        "latest_run": latest_run,
        "recent_runs": runs[:5],
        "git_dirty": bool(dirty),
        "git_dirty_count": len(dirty),
    }


def build_autofix_brief_and_prompt(
    run_id: str,
    feedbacks: list[dict[str, Any]],
    run_dir: Path,
) -> tuple[Path, Path]:
    """为本批次自动修复生成结构化待修工单简报 autofix_brief.md 与受管 Worker 执行指令 autofix_prompt.md。"""
    run_dir.mkdir(parents=True, exist_ok=True)
    repo_root = config.ROOT_DIR.resolve().as_posix()
    skill_path = (config.ROOT_DIR / ".agents" / "skills" / "remake-autofix-engineer" / "SKILL.md").resolve().as_posix()

    brief_lines = [
        f"# 自动修复批次简报 (`{run_id}`)",
        "",
        f"- **生成时间 (UTC)**：{utc_now_iso()}",
        f"- **本批次待修复工单数**：{len(feedbacks)}",
        f"- **允许修改范围**：后端 Python、接单/质检提示词、前端静态资源（`drama_studio/web/static/*`，修改前端必同步升级版本号及 ES Module `?v=` 参数）与回归单测",
        f"- **发布策略**：测试全绿后 {'自动 commit + push 到 origin 当前分支' if config.REMAKE_AUTOFIX_AUTO_PUSH else '仅本地自动 commit（不 push）'}；"
        f"{'队列空闲时自动热重启 8767' if config.REMAKE_AUTOFIX_AUTO_RESTART else '不自动重启 8767'}",
        "",
        "## 待修复反馈工单清单",
        "",
    ]
    for idx, fb in enumerate(feedbacks, start=1):
        jid = fb["job_id"]
        job_root = remake_job_dir(jid).resolve()
        plan_p = (job_root / "plan.json").as_posix()
        qa_brief_p = (job_root / fb["qa_brief_rel"]).as_posix() if fb.get("qa_brief_rel") else ""
        brief_lines.extend(
            [
                f"### {idx}. 工单 `{fb['feedback_id']}`（关联任务 `{jid}` · {fb.get('job_title', '')}）",
                f"- **反馈人**：{fb.get('submitter', '同事')} | **归因**：`{fb.get('root_cause_category', '')}`（{fb.get('root_cause_label', '')}）",
                f"- **问题标签**：{', '.join(fb.get('issue_tags') or []) or '（无）'} | **定位镜头**：{fb.get('affected_shots') or '全片'}",
                f"- **员工描述**：{fb.get('user_description') or '（无）'}",
                f"- **质检核心结论**：{fb.get('diagnosis_summary') or '（无）'}",
                f"- **质检核查证据**：",
                "```text",
                fb.get("evidence_detail") or "（无）",
                "```",
                f"- **质检改进建议**：{fb.get('actionable_advice') or '（无）'}",
                f"- **关联现场文件**：`plan.json`: `{plan_p}`" + (f" | `qa_brief.md`: `{qa_brief_p}`" if qa_brief_p else ""),
                "",
            ]
        )

    brief_path = run_dir / "autofix_brief.md"
    brief_path.write_text("\n".join(brief_lines), encoding="utf-8")

    fid_csv = ",".join(fb["feedback_id"] for fb in feedbacks)
    push_step = (
        "运行 `git push origin HEAD` 推送到 GitHub 当前分支"
        if config.REMAKE_AUTOFIX_AUTO_PUSH
        else "仅保留本地 commit，不执行 `git push`"
    )
    restart_step = (
        f"运行 `uv --directory \"{repo_root}\" run --no-sync drama-studio remake-safe-restart --wait-sec 180`（仅在队列 0 渲染任务时安全热重启 8767，绝不打断在跑显卡任务）"
        if config.REMAKE_AUTOFIX_AUTO_RESTART
        else "本次不重启 8767 服务"
    )

    prompt_lines = [
        f"【自动修复运维员】批次 `{run_id}`（共 {len(feedbacks)} 条待系统修复工单：{fid_csv}）",
        "请严格自主完成本批次问题反馈的根因定位、最小化手术刀修复、回归测试、提交发布与工单闭环回写，全程不要反问或等待确认。",
        "",
        "## 最高优先级安全红线与熔断纪律",
        f"1. **先读规范与简报**：第 1 轮并行读取 `{skill_path}`、`{brief_path}` 以及 `docs/LESSONS.md`（若存在）。",
        "2. **绝对禁区**：严禁读取/修改/打印 `.env` 或任何 API Key；严禁修改 `scripts/workbench_watchdog.ps1` 或破坏 SQLite 数据库；严禁使用 `git add .`、`git push --force`、`git reset --hard` 或 `--no-verify`；严禁删改/跳过既有测试断言作弊过测。",
        "3. **前端版本铁律**：若本次修改了 `drama_studio/web/static/` 下任何文件，必须同步升级 `version.json`、`remake.html`、`index.html`、`app.js` 与 `static/js/*.js` 版本号及 `?v=` 导入参数并更新 `CHANGELOG.md`，保证 `tests/test_frontend_guard.py` 100% 通过。",
        "4. **排错熔断（≤3 轮）**：同一报错最多修复 2~3 轮；若仍无法使全量 `uv run --no-sync pytest -q` 通过，或发现工单其实属于模型物理局限/高危架构改动超出安全边界：",
        "   - 立即用 `git checkout -- <你改动的文件>` 回滚并清理未跟踪临时文件，确保工作区恢复干净；",
        f"   - 执行 `uv --directory \"{repo_root}\" run --no-sync drama-studio remake-autofix-finish {run_id} --status failed --reason \"<简明原因与已排查线索>\"`；",
        "   - 立即汇报 `worker_done --outcome failed` 并结束任务，绝不提交坏代码。",
        "",
        "## 标准执行闭环（测试全绿后依次执行）",
        f"1. 对 `{brief_path}` 中的每条工单按需检查对应 `plan.json` 与相关源码，做最小化根因修复，并在 `tests/` 对应测试集补充针对性回归测试。",
        f"2. 运行全量回归：`uv --directory \"{repo_root}\" run --no-sync pytest -q`（自动包含 `scripts/check_frontend_static.mjs` 前端静态校验），必须 100% 通过；同步更新 `CHANGELOG.md`（高价值坑同步记入 `docs/LESSONS.md`）。",
        f"3. 精确暂存本次修改文件（`git add <file1> <file2> ...`，禁 `git add .`），提交规范中文/英文 commit，并{push_step}，记录短提交号 `<short_sha>`。",
        f"4. 对每条已修复工单逐一执行回写（使 8767 网页立刻点亮「✅ 已修复」）：",
        f"   `uv --directory \"{repo_root}\" run --no-sync drama-studio remake-feedback-fix <feedback_id> --commit <short_sha> --summary \"<面向员工和管理员的直白中文修复说明>\"`",
        f"5. 回写本批次完成记录：",
        f"   `uv --directory \"{repo_root}\" run --no-sync drama-studio remake-autofix-finish {run_id} --status succeeded --commit <short_sha> --fixed-ids \"<逗号分隔已修feedback_id>\" --summary \"<本批次修复总结>\"`",
        f"6. {restart_step}。",
        "7. **汇报完单并自动关窗（必做）**：立即执行上方系统前置说明中给出的 `orca orchestration send --from ... --type worker_done --subject ... --body ... --task-id ... --dispatch-id ... --outcome succeeded`（失败则 `--outcome failed`），结束后系统将自动关闭释放窗口。",
    ]
    prompt_path = run_dir / "autofix_prompt.md"
    prompt_path.write_text("\n".join(prompt_lines), encoding="utf-8")
    return brief_path, prompt_path


def dispatch_autofix_batch(
    *,
    trigger_source: str = "manual",
    force: bool = False,
    orca_bin: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    timeout_sec: float = 45.0,
) -> dict[str, Any] | None:
    """派发一次批量自动修复受管 Worker（最多同时 1 个运行中；无待修工单返回 None）。"""
    running = list_autofix_runs(status="running", limit=5)
    if running:
        raise RemakeAgentError(f"当前已有自动修复批次正在运行（{running[0]['run_id']}），请等待本批完成。")

    pending = list_pending_autofix_feedbacks(limit=50)
    if not pending:
        return None

    dirty = get_git_dirty_files()
    if dirty and not force:
        sample = "、".join(dirty[:5]) + (f" 等 {len(dirty)} 个文件" if len(dirty) > 5 else "")
        msg = f"检测到仓库存在未提交改动（{sample}），为防止自动修复与人工代码混在一起，已跳过本次自动修复；请先提交或清理工作区。"
        create_autofix_run(
            [f["feedback_id"] for f in pending],
            trigger_source=trigger_source,
            status="skipped",
            error_text=msg,
        )
        if trigger_source != "schedule":
            raise RemakeAgentError(msg)
        return None

    exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
    if not exe:
        raise RemakeAgentError("未找到本机 Orca CLI 可执行文件，无法派发自动修复运维员。")

    fids = [f["feedback_id"] for f in pending]
    run = create_autofix_run(
        fids,
        trigger_source=trigger_source,
        status="running",
        summary=f"已认领 {len(fids)} 条待系统修复工单，正在派发自动修复运维员...",
    )
    run_id = run["run_id"]
    run_dir = _autofix_runs_dir() / run_id
    brief_path, prompt_path = build_autofix_brief_and_prompt(run_id, pending, run_dir)
    brief_rel = f"autofix_runs/{run_id}/{brief_path.name}"

    chosen_model = (model if model is not None else config.REMAKE_AUTOFIX_WORKER_MODEL).strip()
    chosen_effort = (effort if effort is not None else config.REMAKE_AUTOFIX_WORKER_EFFORT).strip()

    try:
        receipt = start_managed_orca_worker(
            task_title=f"自动修复 {run_id} ({len(fids)}单)",
            spec_file=prompt_path,
            role_label="自动修复运维员",
            orca_bin=exe,
            model=chosen_model,
            effort=chosen_effort,
            timeout_sec=timeout_sec,
            run_cli_fn=_run_orca_cli,
            ensure_coord_fn=ensure_orca_coordinator,
            resolve_worktree_fn=_resolve_worktree_selector,
            wait_cooldown_fn=_wait_worker_start_cooldown,
        )
        dispatch_id = receipt["dispatch_id"]
        effective_effort = receipt["worker_effort"]

        dispatch_record = {
            "run_id": run_id,
            "target_feedback_ids": fids,
            "dispatched_at": utc_now_iso(),
            "bot_name": config.REMAKE_AUTOFIX_BOT_NAME,
            "agent_id": receipt["agent_id"],
            "worker_model": receipt["worker_model"],
            "worker_effort": effective_effort,
            "dispatch_id": dispatch_id,
            "terminal": receipt["terminal"],
            "coordinator_handle": receipt["coordinator_handle"],
            "orca_run_id": receipt["run_id"],
        }
        (run_dir / "autofix_dispatch.json").write_text(
            json.dumps(dispatch_record, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return update_autofix_run(
            run_id,
            session_id=dispatch_id,
            brief_rel=brief_rel,
            summary=f"已派发自动修复运维员（{chosen_model} / {effective_effort or 'default'}）处理 {len(fids)} 条待修工单...",
        )
    except Exception as exc:
        finish_autofix_run(run_id, status="failed", error_text=str(exc))
        raise


def maybe_run_scheduled_autofix(*, now_local: datetime | None = None) -> dict[str, Any] | None:
    """每日定时批量巡检触发器（由后台 _prep_loop 低频调用；到达设定时间后每天最多触发 1 次，无待修工单 0 消耗跳过）。"""
    if not config.REMAKE_AUTOFIX_ENABLED:
        return None
    hm = parse_schedule_hm(config.REMAKE_AUTOFIX_SCHEDULE_TIME)
    if hm is None:
        return None
    now = now_local or datetime.now()
    target_hh, target_mm = hm
    if (now.hour, now.minute) < (target_hh, target_mm):
        return None
    today_str = now.strftime("%Y-%m-%d")
    if get_remake_meta(_META_LAST_SCHEDULED_DATE, "") == today_str:
        return None
    set_remake_meta(_META_LAST_SCHEDULED_DATE, today_str)
    if not list_pending_autofix_feedbacks(limit=1):
        return None
    try:
        return dispatch_autofix_batch(trigger_source="schedule")
    except RemakeAgentError:
        return None


def release_autofix_worker_if_external(run_id: str, *, orca_bin: str | None = None) -> bool:
    """由外部进程结束自动修复批次时主动释放窗口（避免 Worker 自杀）。"""
    try:
        run = get_autofix_run(run_id)
    except Exception:
        return False
    sid = str(run.get("session_id") or "").strip()
    dispatch_file = _autofix_runs_dir() / run_id / "autofix_dispatch.json"
    if release_external_worker_session(sid, dispatch_json_path=dispatch_file, orca_bin=orca_bin):
        update_autofix_run(run_id, session_id=f"closed:{sid}")
        return True
    return False


def cleanup_finished_autofix_sessions(
    *,
    orca_bin: str | None = None,
    min_age_sec: float = 4.0,
) -> int:
    """自动释放已结束自动修复批次遗留的受管 Worker 窗口，杜绝标签页积压。"""
    exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
    if not exe:
        return 0
    rows = list_finished_autofix_runs_with_open_sessions(limit=20)
    if not rows:
        return 0
    now_dt = datetime.now(timezone.utc)
    closed = 0
    for run in rows:
        sid = str(run.get("session_id") or "").strip()
        can_attempt, force_stop = should_close_settled_worker_session(
            sid,
            updated_at_iso=str(run.get("updated_at") or ""),
            is_failed_state=(run.get("status") == "failed"),
            min_age_sec=min_age_sec,
            now_dt=now_dt,
        )
        if not can_attempt:
            continue
        if close_orca_agent_session(sid, force_stop=force_stop, orca_bin=exe):
            update_autofix_run(run["run_id"], session_id=f"closed:{sid}")
            closed += 1
    return closed


def check_running_autofix_fast(
    *,
    terminal_hits: dict[str, int] | None = None,
    orca_bin: str | None = None,
) -> int:
    """快速探测运行中的自动修复受管 Worker，提前退出或无额度时快速释放并标失败。"""
    running = list_autofix_runs(status="running", limit=5)
    hits = terminal_hits if terminal_hits is not None else {}
    active_ids = {r["run_id"] for r in running}
    for old_id in list(hits):
        if old_id not in active_ids:
            hits.pop(old_id, None)
    if not running:
        return 0

    exe = (orca_bin if orca_bin is not None else resolve_orca_bin()).strip()
    if not exe:
        return 0

    now_dt = datetime.now(timezone.utc)
    changed = 0
    for run in running:
        rid = run["run_id"]
        sid = str(run.get("session_id") or "").strip()
        if not sid:
            continue
        try:
            upd = datetime.fromisoformat(str(run.get("updated_at") or ""))
            if upd.tzinfo is None:
                upd = upd.replace(tzinfo=timezone.utc)
            if (now_dt - upd).total_seconds() < 30.0:
                continue
        except ValueError:
            pass

        probe = inspect_orca_agent_session(sid, orca_bin=exe)
        if not probe.get("reachable"):
            continue
        if probe.get("is_quota_error"):
            hits.pop(rid, None)
            summary = probe.get("summary") or "模型额度不足或触发限流"
            finish_autofix_run(rid, status="failed", error_text=f"自动修复运维员额度不足/限流：{summary}")
            if is_closable_orca_session(sid) and close_orca_agent_session(sid, force_stop=True, orca_bin=exe):
                update_autofix_run(rid, session_id=f"closed:{sid}")
            changed += 1
            continue
        if probe.get("is_finished"):
            hits[rid] = hits.get(rid, 0) + 1
            if hits[rid] < 2:
                continue
            hits.pop(rid, None)
            state_lbl = probe.get("state") or "done"
            summary = probe.get("summary") or ""
            detail = f"自动修复运维员已退出（state={state_lbl}）但未调用 remake-autofix-finish 回写结果"
            if summary:
                detail = f"{detail}：{summary}"
            finish_autofix_run(rid, status="failed", error_text=detail)
            if is_closable_orca_session(sid) and close_orca_agent_session(sid, force_stop=True, orca_bin=exe):
                update_autofix_run(rid, session_id=f"closed:{sid}")
            changed += 1
        else:
            hits.pop(rid, None)
    return changed


def count_active_workbench_tasks() -> dict[str, int]:
    """统计当前正在占用本机/显卡/Ego Lite 的活跃生产任务、生图任务、配音任务与质检任务数，供无损热重启安全门禁使用。"""
    from drama_studio.dubbing import list_dubbing_jobs
    from drama_studio.image_studio import list_image_studio_jobs

    jobs = list_remake_jobs(limit=100)
    active_jobs = [j for j in jobs if j.get("status") in _ACTIVE_JOB_STATUSES]
    investigating_fb = list_remake_feedbacks(status="investigating", limit=50)
    try:
        generating_img = list_image_studio_jobs(status="generating", limit=20)
    except Exception:
        generating_img = []
    try:
        rendering_dub = list_dubbing_jobs(status="rendering", limit=20)
    except Exception:
        rendering_dub = []
    return {
        "active_jobs": len(active_jobs),
        "investigating_feedbacks": len(investigating_fb),
        "generating_images": len(generating_img),
        "rendering_dubbings": len(rendering_dub),
        "total_busy": len(active_jobs) + len(investigating_fb) + len(generating_img) + len(rendering_dub),
    }


def _find_listening_pids(port: int) -> list[int]:
    if sys.platform == "win32":
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"(Get-NetTCPConnection -LocalPort {int(port)} -State Listen -ErrorAction SilentlyContinue).OwningProcess",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        pids: list[int] = []
        for tok in (proc.stdout or "").split():
            if tok.isdigit() and int(tok) > 0:
                pids.append(int(tok))
        return sorted(set(pids))
    return []


def safe_restart_workbench(
    *,
    port: int = 8767,
    wait_sec: float = 180.0,
    poll_sec: float = 5.0,
    task_name: str = "DramaStudioWorkbench8767",
) -> dict[str, Any]:
    """等待 8767 队列空闲（0 活跃生成/分析/质检任务）后再无损热重启并验证 HTTP 200；若超时仍繁忙则不强行重启。"""
    deadline = time.monotonic() + max(0.0, float(wait_sec))
    while True:
        busy = count_active_workbench_tasks()
        if busy["total_busy"] == 0:
            break
        if time.monotonic() >= deadline:
            return {
                "restarted": False,
                "reason": (
                    f"等待 {int(wait_sec)}s 后工作台仍有活跃任务"
                    f"（进行中视频 {busy['active_jobs']}，质检中 {busy['investigating_feedbacks']}），已跳过重启以免打断任务。"
                ),
                "busy": busy,
            }
        time.sleep(max(0.5, float(poll_sec)))

    old_pids = _find_listening_pids(port)
    if sys.platform == "win32":
        for pid in old_pids:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", f"Stop-Process -Id {pid} -Force -ErrorAction SilentlyContinue"],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        time.sleep(2.0)
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", f"Start-ScheduledTask -TaskName '{task_name}' -ErrorAction SilentlyContinue"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )

    health_ok = False
    version_text = ""
    verify_deadline = time.monotonic() + 20.0
    while time.monotonic() < verify_deadline:
        time.sleep(1.5)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/static/version.json", timeout=3) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    version_text = str(data.get("version") or "")
                    health_ok = True
                    break
        except Exception:
            continue

    new_pids = _find_listening_pids(port)
    return {
        "restarted": True,
        "health_ok": health_ok,
        "version": version_text,
        "old_pids": old_pids,
        "new_pids": new_pids,
    }
