"""Web 层公共依赖、会话鉴权辅助、临时上传流与前端版本/接单开关读取。"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from fastapi import Depends, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

from drama_studio.remake_store import get_user_by_session

STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_INTAKE_PAUSE_REASON = (
    "当前排队任务较多，已临时暂停前端新任务接单；已有任务继续正常渲染，已完成成片可正常预览与下载。"
)
SESSION_COOKIE_NAME = "remake_session"
SESSION_MAX_AGE_SEC = 30 * 24 * 3600


def _resolve_intake_state_file() -> Path:
    from drama_studio.web import app as web_app_mod

    return getattr(web_app_mod, "INTAKE_STATE_FILE", STATIC_DIR / "intake_state.json")


def _load_intake_state() -> dict[str, Any]:
    """读取单源前端接单开关（兼容单测 monkeypatch web_app_module.INTAKE_STATE_FILE）。"""
    state_file = _resolve_intake_state_file()
    if not state_file.exists():
        return {"paused": False, "reason": "", "updated_at": ""}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "paused": bool(data.get("paused", False)),
                "reason": str(data.get("reason") or ""),
                "updated_at": str(data.get("updated_at") or ""),
            }
    except Exception:
        pass
    return {"paused": False, "reason": "", "updated_at": ""}


def _save_intake_state(paused: bool, reason: str = "") -> dict[str, Any]:
    """原子更新前端接单开关，前后端即时生效。"""
    from datetime import datetime, timezone

    state_file = _resolve_intake_state_file()
    state = {
        "paused": bool(paused),
        "reason": (reason or "").strip() or (DEFAULT_INTAKE_PAUSE_REASON if paused else ""),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    tmp = state_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(state_file)
    return state


def _load_frontend_version() -> dict[str, Any]:
    """读取单源前端版本与更新日志（drama_studio/web/static/version.json）。"""
    path = STATIC_DIR / "version.json"
    if not path.exists():
        return {"version": "0.0.0", "updated_at": "", "releases": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version"):
            return data
    except Exception:
        pass
    return {"version": "0.0.0", "updated_at": "", "releases": []}


def _get_optional_user(request: Request) -> dict[str, Any] | None:
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    return get_user_by_session(token)


def _require_user(request: Request) -> dict[str, Any]:
    user = _get_optional_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录员工账号。")
    return user


def _require_admin(user: dict[str, Any] = Depends(_require_user)) -> dict[str, Any]:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可执行该操作。")
    return user


def _assert_job_access(job: dict[str, Any], user: dict[str, Any]) -> None:
    if user.get("role") == "admin":
        return
    if job.get("owner_user_id") != user.get("user_id"):
        raise HTTPException(status_code=403, detail="无权访问其他员工的复刻任务。")


def _attach_session_cookie(resp: JSONResponse, token: str) -> JSONResponse:
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_MAX_AGE_SEC,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return resp


async def _save_upload_to_temp(upload: UploadFile) -> Path:
    suffix = Path(upload.filename or "upload.bin").suffix
    fd, tmp_name = tempfile.mkstemp(prefix="ds_up_", suffix=suffix)
    tmp_path = Path(tmp_name)
    with open(fd, "wb") as f:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
    return tmp_path
