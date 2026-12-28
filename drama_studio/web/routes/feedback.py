"""成片问题反馈、AI 质检排查与自动修复运维路由。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

from drama_studio import config as ds_config
from drama_studio.config import BGM_DIR, PORT, SFX_DIR
from drama_studio.web.deps import (
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE_SEC,
    STATIC_DIR,
    _assert_job_access,
    _attach_session_cookie,
    _get_optional_user,
    _load_frontend_version,
    _load_intake_state,
    _require_admin,
    _require_user,
    _save_intake_state,
    _save_upload_to_temp,
)
from drama_studio.remake_agent import (
    RemakeAgentError,
    close_orca_agent_session,
    is_closable_orca_session,
)
from drama_studio.remake_autofix import dispatch_autofix_batch, get_autofix_status
from drama_studio.remake_store import (
    FEEDBACK_CATEGORY_LABELS,
    create_remake_feedback,
    delete_remake_feedback,
    get_feedback_stats,
    get_remake_feedback,
    get_remake_job,
    list_remake_feedbacks,
    mark_feedback_fixed,
    retry_remake_feedback,
)
from drama_studio.remake_worker import worker_manager

router = APIRouter()


class CreateFeedbackReq(BaseModel):
    job_id: str
    issue_tags: list[str] = []
    user_description: str = ""
    affected_shots: str = ""


class MarkFeedbackFixedReq(BaseModel):
    is_fixed: bool = True
    fix_summary: str = ""
    fix_commit: str = ""


def _serialize_feedback_for_user(fb: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """按角色视图序列化反馈记录：管理员看全量归因证据与提交号，普通员工也能看到「系统已修复」状态与通俗修复说明。"""
    out = dict(fb)
    if user.get("role") != "admin":
        out["evidence_detail"] = ""
        out["qa_session_id"] = ""
        out["needs_code_fix"] = False
        out["fix_commit"] = ""
    return out


def _assert_feedback_access(fb: dict[str, Any], user: dict[str, Any]) -> None:
    if user.get("role") == "admin":
        return
    if fb.get("owner_user_id") != user.get("user_id"):
        raise HTTPException(status_code=403, detail="无权访问其他员工提交的问题反馈。")


@router.get("/api/remake/feedbacks")
def api_remake_list_feedbacks(
    status: str | None = Query(default=None),
    category: str | None = Query(default=None),
    owner_user_id: str | None = Query(default=None),
    needs_code_fix: bool | None = Query(default=None),
    is_fixed: bool | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    is_adm = user.get("role") == "admin"
    effective_owner = None if is_adm else user["user_id"]
    if is_adm and owner_user_id:
        effective_owner = owner_user_id
    items = list_remake_feedbacks(
        owner_user_id=effective_owner,
        status=status or None,
        category=(category or None) if is_adm else None,
        needs_code_fix=needs_code_fix if is_adm else None,
        is_fixed=is_fixed,
        limit=limit,
    )
    stats = get_feedback_stats(owner_user_id=None if is_adm else user["user_id"])
    return {
        "items": [_serialize_feedback_for_user(it, user) for it in items],
        "stats": stats,
        "category_labels": FEEDBACK_CATEGORY_LABELS,
    }


@router.post("/api/remake/feedbacks")
def api_remake_create_feedback(
    req: CreateFeedbackReq,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        job = get_remake_job(req.job_id)
        _assert_job_access(job, user)
        if job.get("status") != "done":
            raise HTTPException(status_code=400, detail="仅支持对已生成的成片作品提交问题反馈。")
        submitter = user.get("display_name") or user.get("username") or "同事"
        created = create_remake_feedback(
            req.job_id,
            owner_user_id=user["user_id"],
            submitter=submitter,
            issue_tags=req.issue_tags,
            user_description=req.user_description,
            affected_shots=req.affected_shots,
        )
        worker_manager.trigger()
        return _serialize_feedback_for_user(created, user)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/remake/feedbacks/{feedback_id}/retry")
def api_remake_retry_feedback(
    feedback_id: str,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        fb = get_remake_feedback(feedback_id)
        _assert_feedback_access(fb, user)
        prev_sid = str(fb.get("qa_session_id") or "").strip()
        if is_closable_orca_session(prev_sid):
            close_orca_agent_session(prev_sid, force_stop=True)
        updated = retry_remake_feedback(feedback_id)
        worker_manager.trigger()
        return _serialize_feedback_for_user(updated, user)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/remake/feedbacks/{feedback_id}/fix")
def api_remake_mark_feedback_fixed(
    feedback_id: str,
    req: MarkFeedbackFixedReq,
    user: dict[str, Any] = Depends(_require_admin),
) -> dict[str, Any]:
    """管理员标记或取消标记反馈工单为「系统已修复」（同步展示修复说明与提交号）。"""
    try:
        updated = mark_feedback_fixed(
            feedback_id,
            fix_summary=req.fix_summary,
            fix_commit=req.fix_commit,
            is_fixed=req.is_fixed,
        )
        return _serialize_feedback_for_user(updated, user)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/remake/autofix/status")
def api_remake_autofix_status(
    _admin: dict[str, Any] = Depends(_require_admin),
) -> dict[str, Any]:
    """管理员查看「自动修复运维员」定时配置、待修工单数与最近执行记录。"""
    return get_autofix_status()


@router.post("/api/remake/autofix/run")
def api_remake_autofix_run(
    _admin: dict[str, Any] = Depends(_require_admin),
) -> dict[str, Any]:
    """管理员一键手动触发「自动修复运维员」批量修复全部待修复反馈工单。"""
    try:
        res = dispatch_autofix_batch(trigger_source="manual")
        if res is None:
            return {"started": False, "message": "当前没有待系统修复的问题反馈，无需启动自动修复。"}
        return {"started": True, "run": res}
    except RemakeAgentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/remake/feedbacks/{feedback_id}")
def api_remake_delete_feedback(
    feedback_id: str,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        fb = get_remake_feedback(feedback_id)
        _assert_feedback_access(fb, user)
        prev_sid = str(fb.get("qa_session_id") or "").strip()
        if is_closable_orca_session(prev_sid):
            close_orca_agent_session(prev_sid, force_stop=True)
        delete_remake_feedback(feedback_id)
        return {"ok": True, "feedback_id": feedback_id}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
