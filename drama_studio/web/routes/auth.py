"""员工账号认证、登录防爆破限流与管理员人员管理路由。"""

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
from drama_studio.remake_store import (
    authenticate_user,
    count_users,
    create_session,
    delete_session,
    list_users,
    register_user,
    update_own_profile,
    update_user_by_admin,
)

router = APIRouter()

LOGIN_RATE_WINDOW_SEC = 300.0
LOGIN_MAX_FAILURES = 8
_LOGIN_FAILURES: dict[str, list[float]] = {}
_LOGIN_RATE_LOCK = threading.Lock()


def _login_rate_key(request: Request, username: str) -> str:
    host = request.client.host if request.client else "unknown"
    return f"{host}:{(username or '').strip().lower()}"


def _check_login_rate_limit(key: str) -> None:
    now = time.monotonic()
    with _LOGIN_RATE_LOCK:
        stamps = [t for t in _LOGIN_FAILURES.get(key, []) if now - t < LOGIN_RATE_WINDOW_SEC]
        if stamps:
            _LOGIN_FAILURES[key] = stamps
        else:
            _LOGIN_FAILURES.pop(key, None)
        if len(stamps) >= LOGIN_MAX_FAILURES:
            retry_after = max(1, int(LOGIN_RATE_WINDOW_SEC - (now - stamps[0])))
            raise HTTPException(
                status_code=429,
                detail=f"登录失败次数过多，请 {retry_after} 秒后再试。",
            )


def _record_login_failure(key: str) -> None:
    now = time.monotonic()
    with _LOGIN_RATE_LOCK:
        stamps = [t for t in _LOGIN_FAILURES.get(key, []) if now - t < LOGIN_RATE_WINDOW_SEC]
        stamps.append(now)
        _LOGIN_FAILURES[key] = stamps


def _clear_login_failures(key: str) -> None:
    with _LOGIN_RATE_LOCK:
        _LOGIN_FAILURES.pop(key, None)


class RegisterReq(BaseModel):
    username: str
    password: str
    display_name: str = ""


class LoginReq(BaseModel):
    username: str
    password: str


class UpdateProfileReq(BaseModel):
    display_name: str | None = None
    old_password: str = ""
    new_password: str = ""


class AdminCreateUserReq(BaseModel):
    username: str
    password: str
    display_name: str = ""
    role: str = "member"


class AdminUpdateUserReq(BaseModel):
    display_name: str | None = None
    role: str | None = None
    is_active: bool | None = None
    new_password: str | None = None


@router.get("/api/auth/me")
def api_auth_me(request: Request) -> dict[str, Any]:
    user = _get_optional_user(request)
    return {
        "authenticated": user is not None,
        "user": user,
        "has_users": count_users() > 0,
    }


@router.post("/api/auth/register")
def api_auth_register(req: RegisterReq) -> JSONResponse:
    try:
        user = register_user(
            username=req.username,
            password=req.password,
            display_name=req.display_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    token = create_session(user["user_id"])
    return _attach_session_cookie(JSONResponse({"user": user}), token)


@router.post("/api/auth/login")
def api_auth_login(req: LoginReq, request: Request) -> JSONResponse:
    rate_key = _login_rate_key(request, req.username)
    _check_login_rate_limit(rate_key)
    try:
        user = authenticate_user(username=req.username, password=req.password)
    except ValueError as exc:
        _record_login_failure(rate_key)
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    _clear_login_failures(rate_key)
    token = create_session(user["user_id"])
    return _attach_session_cookie(JSONResponse({"user": user}), token)


@router.post("/api/auth/logout")
def api_auth_logout(request: Request) -> JSONResponse:
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if token:
        delete_session(token)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return resp


@router.patch("/api/auth/me")
def api_auth_update_me(
    req: UpdateProfileReq,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    try:
        updated = update_own_profile(
            user["user_id"],
            display_name=req.display_name,
            old_password=req.old_password,
            new_password=req.new_password,
        )
        return {"user": updated}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/auth/users")
def api_admin_list_users(_admin: dict[str, Any] = Depends(_require_admin)) -> list[dict[str, Any]]:
    return list_users()


@router.post("/api/auth/users")
def api_admin_create_user(
    req: AdminCreateUserReq,
    _admin: dict[str, Any] = Depends(_require_admin),
) -> dict[str, Any]:
    role = "admin" if req.role == "admin" else "member"
    try:
        return register_user(
            username=req.username,
            password=req.password,
            display_name=req.display_name,
            role=role,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/api/auth/users/{user_id}")
def api_admin_update_user(
    user_id: str,
    req: AdminUpdateUserReq,
    _admin: dict[str, Any] = Depends(_require_admin),
) -> dict[str, Any]:
    try:
        return update_user_by_admin(
            user_id,
            display_name=req.display_name,
            role="admin" if req.role == "admin" else ("member" if req.role == "member" else None),
            is_active=req.is_active,
            new_password=req.new_password,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
