"""Orca 受管 Worker（`orca orchestration worker-start`）唯一公共派单、探活与自动关窗底座。

所有后台 AI 角色（复刻接单员、成片质检员、自动修复运维员、配音脚本员）必须统一调用本模块，
严禁在业务模块中重复手拼 `orca orchestration worker-start` CLI 参数。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from drama_studio import config, remake_agent
from drama_studio.remake_agent import RemakeAgentError

_COORDINATOR_RETRYABLE_ERRORS = {
    "no_active_sender_terminal",
    "stable_pane_required",
    "consumer_fenced",
    "run_not_found",
    "terminal_not_found",
    "unknown_terminal",
    "not_found",
    "invalid_argument",
}


def start_managed_orca_worker(
    *,
    task_title: str,
    spec_file: Path,
    role_label: str = "Orca 受管 Worker",
    orca_bin: str | None = None,
    agent_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    worktree: str | None = None,
    timeout_sec: float = 45.0,
    # 可选注入钩子：保持与现有单测 monkeypatch 100% 兼容
    run_cli_fn: Callable[[list[str], float], subprocess.CompletedProcess[str]] | None = None,
    ensure_coord_fn: Callable[..., dict[str, str]] | None = None,
    resolve_worktree_fn: Callable[[], str] | None = None,
    wait_cooldown_fn: Callable[..., float] | None = None,
    mark_start_now_fn: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """统一启动受管 Orca Worker（`--spec-file` + `--task-title`，自动协调器自愈、退避重试与残余窗口回收）。"""
    exe = (orca_bin if orca_bin is not None else remake_agent.resolve_orca_bin()).strip()
    if not exe:
        raise RemakeAgentError(f"未找到本机 Orca CLI，无法唤起{role_label}。")

    _run_cli = run_cli_fn or remake_agent._run_orca_cli
    _ensure_coord = ensure_coord_fn or remake_agent.ensure_orca_coordinator
    _resolve_wt = resolve_worktree_fn or remake_agent._resolve_worktree_selector
    _wait_cd = wait_cooldown_fn or remake_agent._wait_worker_start_cooldown
    _mark_now = mark_start_now_fn or getattr(remake_agent, "_mark_worker_start_now", lambda: None)

    chosen_agent = (agent_id or config.REMAKE_AGENT_ID or "antigravity").strip()
    chosen_worktree = (worktree or _resolve_wt()).strip()
    chosen_model = (model or "").strip()
    chosen_effort = (effort or "").strip()
    effective_effort = chosen_effort if chosen_model else ""
    clean_spec = spec_file.resolve()

    def _invoke_once(coord_handle: str, run_id: str) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
        cmd: list[str] = [
            exe,
            "orchestration",
            "worker-start",
            "--from",
            coord_handle,
            "--spec-file",
            str(clean_spec),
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
            proc = _run_cli(cmd, timeout_sec=timeout_sec)
        except subprocess.TimeoutExpired as exc:
            raise RemakeAgentError(f"唤起{role_label}超时（>{timeout_sec:.0f}s）") from exc
        except OSError as exc:
            raise RemakeAgentError(f"执行 Orca CLI 失败 ({exe}): {exc}") from exc
        return proc, remake_agent._parse_orca_json(proc.stdout or "")

    coord = _ensure_coord(
        chosen_worktree,
        orca_bin=exe,
        force_recreate=False,
        timeout_sec=min(timeout_sec, 15.0),
    )

    max_retries = max(0, int(config.REMAKE_AGENT_WORKER_START_RETRIES))
    base_delay = max(0.0, float(config.REMAKE_AGENT_WORKER_RETRY_DELAY_SEC))
    coord_recreated = False
    attempt = 0
    released_residuals: list[str] = []

    while True:
        if attempt == 0 and not coord_recreated:
            _wait_cd()
        else:
            _mark_now()

        proc, parsed = _invoke_once(coord["coordinator_handle"], coord.get("run_id", ""))
        result_state = (
            str((parsed.get("result") or {}).get("state") or "").strip().lower()
            if isinstance(parsed, dict)
            else ""
        )
        is_failed = (
            proc.returncode != 0
            or (bool(parsed) and parsed.get("ok") is False)
            or result_state == "start_failed"
        )
        if not is_failed:
            break

        err_code, err_detail = remake_agent._extract_orca_error_detail(proc, parsed)
        if not err_code and result_state == "start_failed":
            err_code = "start_failed"
        if not err_detail and result_state == "start_failed":
            err_detail = "start_failed"

        residual_did = remake_agent._extract_residual_dispatch_id(
            parsed,
            proc.stdout or "",
            proc.stderr or "",
            err_detail,
        )
        if residual_did:
            remake_agent.close_orca_worker_dispatch(
                residual_did,
                force_stop=True,
                orca_bin=exe,
                timeout_sec=min(timeout_sec, 15.0),
            )
            released_residuals.append(residual_did)

        if (
            not coord_recreated
            and err_code in _COORDINATOR_RETRYABLE_ERRORS
            and not config.REMAKE_AGENT_COORDINATOR_HANDLE.strip()
        ):
            coord_recreated = True
            coord = _ensure_coord(
                chosen_worktree,
                orca_bin=exe,
                force_recreate=True,
                timeout_sec=min(timeout_sec, 15.0),
            )
            continue

        raw_combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
        if remake_agent._is_transient_worker_start_error(err_code, err_detail, parsed, raw_combined) and attempt < max_retries:
            delay_sec = base_delay * (2**attempt)
            if delay_sec > 0:
                time.sleep(delay_sec)
            attempt += 1
            continue

        retry_note = f"（已重试 {attempt} 次，共 {attempt + 1} 次尝试）" if attempt > 0 else ""
        cleanup_note = f"；已释放 {len(released_residuals)} 个残余窗口" if released_residuals else ""
        raise RemakeAgentError(f"{role_label}启动失败{retry_note}{cleanup_note}：{err_detail[:400]}")

    receipt = remake_agent._extract_worker_start_receipt(parsed)
    dispatch_id = receipt["dispatch_id"]
    if not dispatch_id:
        raise RemakeAgentError(f"{role_label}启动成功但未返回 dispatchId。")

    actual_run_id = receipt["run_id"] or coord.get("run_id", "")
    if (
        actual_run_id
        and actual_run_id != coord.get("run_id", "")
        and not config.REMAKE_AGENT_COORDINATOR_HANDLE.strip()
    ):
        remake_agent._save_coordinator_state(coord["coordinator_handle"], actual_run_id, chosen_worktree)

    return {
        "dispatch_id": dispatch_id,
        "task_id": receipt["task_id"],
        "run_id": actual_run_id,
        "terminal": receipt["terminal"],
        "state": receipt["state"],
        "worker_mode": receipt["worker_mode"],
        "workspace": receipt["workspace"],
        "coordinator_handle": coord["coordinator_handle"],
        "worktree": chosen_worktree,
        "agent_id": chosen_agent,
        "worker_model": chosen_model,
        "worker_effort": effective_effort,
        "released_residuals": released_residuals,
    }


def release_external_worker_session(
    session_id: str,
    *,
    dispatch_json_path: Path | None = None,
    orca_bin: str | None = None,
) -> bool:
    """外部 CLI 手动回写完成时主动释放受管 Worker 窗口（识别自身 ORCA_TERMINAL_HANDLE 防 Worker 自杀）。"""
    sid = (session_id or "").strip()
    if not remake_agent.is_closable_orca_session(sid):
        return False
    cur_handle = os.getenv("ORCA_TERMINAL_HANDLE", "").strip()
    if cur_handle:
        if cur_handle == sid:
            return False
        if dispatch_json_path is not None and dispatch_json_path.exists():
            try:
                meta = json.loads(dispatch_json_path.read_text(encoding="utf-8"))
                if meta.get("terminal") and cur_handle == str(meta["terminal"]).strip():
                    return False
            except (OSError, json.JSONDecodeError):
                pass
    return remake_agent.close_orca_agent_session(sid, force_stop=True, orca_bin=orca_bin)


def should_close_settled_worker_session(
    session_id: str,
    *,
    updated_at_iso: str,
    is_failed_state: bool,
    min_age_sec: float = 3.0,
    now_dt: datetime | None = None,
) -> tuple[bool, bool]:
    """判定已完单/失败任务的受管 Worker 会话是否已过宽限期可关闭，返回 `(can_attempt, force_stop)`。"""
    sid = (session_id or "").strip()
    if not remake_agent.is_closable_orca_session(sid):
        return False, False
    now = now_dt or datetime.now(timezone.utc)
    worker_stop_grace = max(float(min_age_sec), float(config.REMAKE_AGENT_WORKER_STOP_GRACE_SEC))
    elapsed_sec = float("inf")
    try:
        upd = datetime.fromisoformat(str(updated_at_iso or ""))
        if upd.tzinfo is None:
            upd = upd.replace(tzinfo=timezone.utc)
        elapsed_sec = (now - upd).total_seconds()
    except ValueError:
        pass
    if min_age_sec > 0 and elapsed_sec < min_age_sec:
        return False, False
    force_stop = True
    if remake_agent.is_orca_worker_dispatch_id(sid):
        force_stop = bool(is_failed_state) or (elapsed_sec >= worker_stop_grace)
    return True, force_stop
